import unittest
from unittest.mock import MagicMock, patch

import requests
from firebase_admin import messaging, exceptions
from google.api_core.exceptions import FailedPrecondition

from fcm_notifier import (
    DEDUPE_WINDOW_MS,
    OUTLOOK_DEDUPE_MS,
    build_data_payload,
    dispatch_fcm_alerts,
    evaluate_place_event,
    parse_model_consensus,
    plan_notifications,
    send_test_push_for_email,
)


class FcmNotifierTest(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000_000
        self.place = {"name": "Casa", "lat": -33.30, "lon": -66.34}
        self.square = [
            [-33.5, -66.5],
            [-33.5, -66.0],
            [-33.0, -66.0],
            [-33.0, -66.5],
            [-33.5, -66.5],
        ]

    def test_confirmed_community_hail_report_triggers_urgent_level_2(self):
        unconfirmed = {
            "kind": "hail_large",
            "lat": -33.31,
            "lon": -66.34,
            "createdAt": self.now - 120_000,
            "expiresAt": self.now + 3_000_000,
            "confirmCount": 0,
            "hidden": False,
        }
        self.assertIsNone(evaluate_place_event(self.place, [], [], [unconfirmed], self.now))

        confirmed = dict(unconfirmed, confirmCount=1)
        ev = evaluate_place_event(self.place, [], [], [confirmed], self.now)
        self.assertIsNotNone(ev)
        self.assertEqual(ev["level"], 2)
        self.assertEqual(ev["eventKey"], "report")
        self.assertIn("2 usuarios", ev["body"])

    def test_smn_hail_and_strong_storm_zones_levels(self):
        acp_hail = {"id": "/avisocortoplazo/1", "kind": "acp", "hasHail": True, "polygons": [self.square]}
        acp_storm = {"id": "/avisocortoplazo/2", "kind": "acp", "hasHail": False, "polygons": [self.square]}
        alert_hail = {"id": "/CAP/1", "kind": "alert", "hasHail": True, "polygons": [self.square]}
        alert_storm = {"id": "/CAP/2", "kind": "alert", "hasHail": False, "polygons": [self.square]}

        self.assertEqual(evaluate_place_event(self.place, [], [acp_hail], [], self.now)["eventKey"], "smn_acp")
        ev_acp_s = evaluate_place_event(self.place, [], [acp_storm], [], self.now)
        self.assertEqual(ev_acp_s["level"], 2)
        self.assertEqual(ev_acp_s["eventKey"], "storm_smn_acp")

        self.assertEqual(evaluate_place_event(self.place, [], [alert_hail], [], self.now)["eventKey"], "smn_alert")
        ev_alert_s = evaluate_place_event(self.place, [], [alert_storm], [], self.now)
        self.assertEqual(ev_alert_s["level"], 1)
        self.assertEqual(ev_alert_s["eventKey"], "storm_smn_alert")

    def test_strong_storm_satellite_report_and_3model_consensus(self):
        # Célula intensa sin tope <= -65 °C -> tormenta fuerte cerca (nivel 1)
        storm_cell = {
            "id": "glm-s",
            "lat": -33.36,
            "lon": -66.34,
            "at": self.now - 60_000,
            "flashes": 30,
            "trend": "steady",
            "cold": False,
        }
        ev_sat = evaluate_place_event(self.place, [storm_cell], [], [], self.now)
        self.assertEqual(ev_sat["level"], 1)
        self.assertEqual(ev_sat["eventKey"], "storm_satellite")

        # Reporte confirmado de lluvia intensa -> nivel 1
        rain_rep = {
            "kind": "heavy_rain",
            "lat": -33.31,
            "lon": -66.34,
            "createdAt": self.now - 60_000,
            "expiresAt": self.now + 3_000_000,
            "confirmCount": 1,
            "hidden": False,
        }
        ev_rep = evaluate_place_event(self.place, [], [], [rain_rep], self.now)
        self.assertEqual(ev_rep["level"], 1)
        self.assertEqual(ev_rep["eventKey"], "storm_report")

        # Consenso de 3 modelos: 1/3 solo tormenta NO dispara; 2/3 tormenta SÍ dispara con dedupe 3 h
        self.assertIsNone(
            evaluate_place_event(self.place, [], [], [], self.now, model_outlook={"available": 3, "storms": 1, "hail": 0})
        )
        ev_mod = evaluate_place_event(
            self.place, [], [], [], self.now, model_outlook={"available": 3, "storms": 2, "hail": 0}
        )
        self.assertEqual(ev_mod["level"], 1)
        self.assertEqual(ev_mod["eventKey"], "storm_outlook")
        self.assertEqual(ev_mod["dedupeMs"], OUTLOOK_DEDUPE_MS)

        # Parseo real de hourly Open-Meteo
        t0 = self.now // 1000
        parsed = parse_model_consensus(
            {
                "time": [t0, t0 + 3600],
                "weather_code_gfs_seamless": [3, 95],
                "cape_gfs_seamless": [100, 1200],
                "precipitation_gfs_seamless": [0.0, 2.0],
                "weather_code_ecmwf_ifs025": [3, 99],
                "cape_ecmwf_ifs025": [100, 1800],
                "precipitation_ecmwf_ifs025": [0.0, 4.0],
                "weather_code_icon_seamless": [3, 3],
                "cape_icon_seamless": [100, 300],
                "precipitation_icon_seamless": [0.0, 0.0],
            },
            self.now,
        )
        self.assertEqual(parsed["available"], 3)
        self.assertEqual(parsed["storms"], 2)
        self.assertEqual(parsed["hail"], 1)

    def test_isolated_hail_model_does_not_hide_later_storm_consensus(self):
        t0 = self.now // 1000
        parsed = parse_model_consensus({
            "time": [t0, t0 + 3600],
            "weather_code_gfs_seamless": [99, 95],
            "weather_code_ecmwf_ifs025": [3, 95],
            "weather_code_icon_seamless": [3, 3],
        }, self.now)
        self.assertEqual((parsed["storms"], parsed["hail"]), (2, 0))
        self.assertIsNone(evaluate_place_event(
            self.place, [], [], [], self.now, model_outlook={"available": 3, "storms": 1, "hail": 1},
        ))

    def test_wildcard_allowlist_registers_any_active_user_and_excludes_blocked_and_dedupes(self):
        cell = {
            "id": "glm-1",
            "lat": -33.35,
            "lon": -66.34,
            "at": self.now - 60_000,
            "flashes": 12,
            "trend": "rising",
            "cold": True,
        }
        users = {
            "u_owner": {"email": "owner@example.com", "blocked": False},
            "u_other": {"email": "nuevo@example.com", "blocked": False},
            "u_blocked": {"email": "blocked@example.com", "blocked": True},
        }
        devices = [
            {
                "uid": "u_owner",
                "deviceId": "dev_owner_12345678",
                "token": "fcm_token_abcdefghijklmnopqrstuvwxyz_1",
                "platform": "android",
                "minLevel": 1,
                "sound": True,
                "places": [self.place],
            },
            {
                "uid": "u_other",
                "deviceId": "dev_other_12345678",
                "token": "fcm_token_abcdefghijklmnopqrstuvwxyz_2",
                "platform": "android",
                "minLevel": 1,
                "sound": True,
                "places": [self.place],
            },
            {
                "uid": "u_blocked",
                "deviceId": "dev_block_12345678",
                "token": "fcm_token_abcdefghijklmnopqrstuvwxyz_3",
                "platform": "android",
                "minLevel": 1,
                "sound": True,
                "places": [self.place],
            },
        ]

        # Con "*" ambos usuarios activos reciben automáticamente; el bloqueado NO
        planned_all, dedupe = plan_notifications(
            users_by_uid=users,
            devices=devices,
            cells=[cell],
            smn_zones=[],
            reports=[],
            dedupe_map={},
            now_ms=self.now,
            allowlist_emails={"*"},
        )
        self.assertEqual({p["uid"] for p in planned_all}, {"u_owner", "u_other"})

        # El plan aún no es una aceptación. Simular confirmación de FCM.
        self.assertEqual(dedupe, {})
        dedupe = {item["dedupeKey"]: self.now for item in planned_all}
        # Deduplicado 5 min después
        planned2, _ = plan_notifications(
            users_by_uid=users,
            devices=devices,
            cells=[cell],
            smn_zones=[],
            reports=[],
            dedupe_map=dedupe,
            now_ms=self.now + 300_000,
            allowlist_emails={"*"},
        )
        self.assertEqual(len(planned2), 0)

        # Deduplicación de pronóstico de modelos dura 3 h (no repite a los 60 min, sí a las 3 h)
        p_key = "-33.30,-66.34"
        plan_o1, dedupe_o = plan_notifications(
            users_by_uid=users,
            devices=[devices[0]],
            cells=[],
            smn_zones=[],
            reports=[],
            dedupe_map={},
            now_ms=self.now,
            allowlist_emails={"*"},
            model_outlooks={p_key: {"available": 3, "storms": 2, "hail": 0}},
        )
        self.assertEqual(len(plan_o1), 1)
        self.assertEqual(dedupe_o, {})
        dedupe_o = {plan_o1[0]["dedupeKey"]: self.now}
        plan_o2, _ = plan_notifications(
            users_by_uid=users,
            devices=[devices[0]],
            cells=[],
            smn_zones=[],
            reports=[],
            dedupe_map=dedupe_o,
            now_ms=self.now + 60 * 60_000,
            allowlist_emails={"*"},
            model_outlooks={p_key: {"available": 3, "storms": 2, "hail": 0}},
        )
        self.assertEqual(len(plan_o2), 0)
        plan_o3, _ = plan_notifications(
            users_by_uid=users,
            devices=[devices[0]],
            cells=[],
            smn_zones=[],
            reports=[],
            dedupe_map=dedupe_o,
            now_ms=self.now + OUTLOOK_DEDUPE_MS + 1_000,
            allowlist_emails={"*"},
            model_outlooks={p_key: {"available": 3, "storms": 2, "hail": 0}},
        )
        self.assertEqual(len(plan_o3), 1)

        # Tras vencer 45 min para satélite, nueva celda fresca vuelve a notificar
        later = self.now + DEDUPE_WINDOW_MS + 1_000
        fresh_cell = dict(cell, at=later - 60_000)
        planned3, _ = plan_notifications(
            users_by_uid=users,
            devices=[devices[0]],
            cells=[fresh_cell],
            smn_zones=[],
            reports=[],
            dedupe_map=dedupe,
            now_ms=later,
            allowlist_emails={"*"},
        )
        self.assertEqual(len(planned3), 1)

    def test_build_data_payload_matches_android_contract(self):
        p = build_data_payload(
            "uid1", "dev1", {"title": "Alerta", "body": "Detalle"}, sound=False, now_ms=self.now
        )
        self.assertEqual(set(p.keys()), {"title", "body", "uid", "deviceId", "sound", "expiresAt"})
        self.assertEqual(p["sound"], "0")


class FcmDispatchTest(unittest.TestCase):
    """Sin credenciales, red ni esperas reales. Firestore y el transporte FCM son dobles."""
    def setUp(self):
        self.now = 1_800_000_000_000
        self.user = {"email": "test@example.invalid", "blocked": False}
        self.zone = {
            "id": "/avisocortoplazo/1", "title": "Tormenta con granizo", "severity": "Moderate",
            "startsAt": self.now - 120_000, "expiresAt": self.now + 600_000,
            "polygons": [[[-34, -67], [-33, -67], [-33, -66], [-34, -66], [-34, -67]]],
        }
        self.page = {
            "checkedAt": self.now, "partial": False, "page": 0, "pages": 1,
            "revision": "a" * 32, "documents": [{"identifier": "A", "alerts": [self.zone]}],
        }
        self.session = MagicMock()
        self.session.get.return_value.json.return_value = self.page
        self.db = MagicMock()
        self.state = {}
        self.state_ref = self.db.document.return_value
        self.state_ref.get.return_value.to_dict.side_effect = lambda: self.state
        self.state_ref.set.side_effect = self.state.update
        self.db.collection.return_value.where.return_value.stream.return_value = []
        self.db.collection.return_value.document.return_value.get.return_value.to_dict.side_effect = lambda: self.user
        self.snapshot = MagicMock(id="my-private-installation", update_time=112)
        self.snapshot.reference.parent.parent.id = "user"
        self.snapshot.reference.parent.parent.get.return_value.to_dict.side_effect = lambda: self.user
        self.snapshot.reference.get.return_value = self.snapshot
        self.place = {"name": "Test", "lat": -33.3, "lon": -66.3}
        self.device = {"token": "fake-secret-device-token", "places": [self.place], "minLevel": 2}
        self.snapshot.to_dict.side_effect = self.device.copy
        self.db.collection_group.return_value.stream.return_value = [self.snapshot]
        self.elapsed = 0.0
        self.send = self.mock("firebase_admin.messaging.send")
        self.sleep = self.mock("fcm_notifier.time.sleep", side_effect=self.advance)
        self.mock("fcm_notifier.time.monotonic", side_effect=lambda: self.elapsed)
        self.mock("fcm_notifier.random.uniform", return_value=0.5)
        self.models = self.mock("fcm_notifier.fetch_model_outlooks", return_value={})

    def mock(self, target, **kwargs):
        patcher = patch(target, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def advance(self, seconds):
        self.elapsed += seconds

    def dispatch(self, minute=0, dry_run=False):
        now = self.now + minute * 60_000
        self.page["checkedAt"] = now
        return dispatch_fcm_alerts(self.db, self.session, [], now, {"*"}, dry_run=dry_run)

    def test_backoff_then_accepted_then_duplicate(self):
        self.send.side_effect = [TimeoutError(), exceptions.UnavailableError("x"), "id"]
        stats = self.dispatch()
        self.assertEqual((stats["retried"], stats["sent"], stats["failed"]), (2, 1, 0))
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [10.5, 20.5])
        self.assertEqual(list(self.state["sent"].values()), [self.now + 31_000])
        self.assertEqual(self.state["retryAt"], {})
        self.assertEqual(self.dispatch(5)["planned"], 0)
        self.assertEqual(self.send.call_count, 3)
        msg = self.send.call_args.args[0]
        self.assertEqual(msg.data["expiresAt"], str(self.zone["expiresAt"]))
        self.assertEqual(msg.webpush.headers["TTL"], "569")
        self.assertIsNone(msg.notification)

    def test_exhausted_retry_resends_in_next_cycle_without_exposing_token(self):
        self.send.side_effect = [TimeoutError(self.device["token"])] * 3 + ["ok"]
        stats = self.dispatch()
        self.assertEqual((stats["sent"], stats["retried"], stats["failed"]), (0, 2, 1))
        self.assertTrue(stats["partial"])
        self.assertEqual(self.state["sent"], {})
        self.assertNotIn(self.device["token"], str(stats))
        self.assertNotIn(self.snapshot.id[:8], str(stats))
        self.assertEqual(self.dispatch(5)["sent"], 1)

    def test_invalid_argument_is_not_retried_or_recorded(self):
        self.send.side_effect = exceptions.InvalidArgumentError("sensitive")
        stats = self.dispatch()
        self.assertEqual(stats["errors"], ["fcm_permanent: 1"])
        self.assertEqual(self.state["sent"], {})
        self.sleep.assert_not_called()
        self.send.assert_called_once()
        self.snapshot.reference.delete.assert_not_called()

    def test_quota_respects_retry_after_separate_from_sent_and_new_official_alert(self):
        response = requests.Response()
        response.status_code = 429
        response.headers["Retry-After"] = "450"
        self.send.side_effect = [messaging.QuotaExceededError("x", http_response=response), "ok"]
        self.assertEqual(self.dispatch()["failed"], 1)
        self.assertEqual(self.state["sent"], {})
        self.assertEqual(list(self.state["retryAt"].values()), [self.now + 450_000])
        self.assertEqual(self.dispatch(5)["deferred"], 1)
        self.zone["id"] = "/avisocortoplazo/2"
        self.assertEqual(self.dispatch(6)["sent"], 1)
        self.sleep.assert_not_called()

    def test_dropped_subscription_during_retry(self):
        self.send.side_effect = requests.ConnectionError("x")
        self.snapshot.reference.get.return_value = MagicMock(exists=False)
        stats = self.dispatch()
        self.assertEqual(stats["skipped"], 1)
        self.send.assert_called_once()
        self.assertEqual(self.state["sent"], {})

    def test_blocked_during_retry(self):
        self.send.side_effect = requests.Timeout()
        self.snapshot.reference.parent.parent.get.return_value.to_dict.side_effect = lambda: {"blocked": True}
        stats = self.dispatch()
        self.assertEqual(stats["skipped"], 1)
        self.send.assert_called_once()

    def test_precondition_guards_token_renewal(self):
        self.send.side_effect = messaging.UnregisteredError("x")
        self.snapshot.reference.delete.side_effect = FailedPrecondition("rotated")
        stats = self.dispatch()
        self.db.write_option.assert_called_once_with(last_update_time=112)
        self.snapshot.reference.delete.assert_called_once_with(option=self.db.write_option.return_value)
        self.assertEqual(stats["prunedTokens"], 0)
        self.assertEqual(self.state["sent"], {})
        self.sleep.assert_not_called()

    def test_revoked_token_pruned_once_for_all_places(self):
        self.device["places"].append(dict(self.place, lat=-33.4))
        self.send.side_effect = messaging.UnregisteredError("x")
        stats = self.dispatch()
        self.send.assert_called_once()
        self.assertEqual(stats["prunedTokens"], 1)
        self.assertEqual(self.state["sent"], {})

    def test_new_or_upgraded_bulletin_does_not_wait_for_previous_one(self):
        self.device["minLevel"] = 1
        self.zone["id"] = "/CAP/1"
        self.assertEqual(self.dispatch()["sent"], 1)
        self.zone["severity"] = "Severe"
        self.assertEqual(self.dispatch(1)["sent"], 1)
        self.page["documents"][0]["alerts"].append(dict(self.zone, id="/CAP/2"))
        self.assertEqual(self.dispatch(2)["sent"], 1)
        self.assertEqual(self.dispatch(3)["sent"], 0)
        self.zone["id"] = "/avisocortoplazo/2"
        self.assertEqual(self.dispatch(4)["sent"], 1)
        self.assertIn("inmediato", self.send.call_args.args[0].data["title"])

    def test_partial_smn_recovers_once_without_changing_revision(self):
        self.session.get.return_value.json.side_effect = [{**self.page, "partial": True}, self.page]
        self.assertEqual(self.dispatch()["smnStatus"], "ok")
        self.assertEqual(self.session.get.call_count, 2)
        self.assertIn("page=0&revision=" + self.page["revision"], self.session.get.call_args.args[0])

    def test_partial_smn_does_not_mix_revisions_on_retry(self):
        self.session.get.return_value.json.side_effect = [
            {**self.page, "partial": True}, {**self.page, "revision": "b" * 32},
        ]
        self.assertEqual(self.dispatch()["smnStatus"], "partial")
        self.send.assert_not_called()

    def test_partial_or_unavailable_smn_is_not_reported_as_normal(self):
        self.page["partial"] = True
        stats = self.dispatch()
        self.assertTrue(stats["partial"])
        self.assertEqual(stats["smnStatus"], "partial")
        self.session.get.side_effect = requests.Timeout("x")
        stats = self.dispatch()
        self.assertTrue(stats["partial"])
        self.assertEqual(stats["smnStatus"], "unavailable")
        self.send.assert_not_called()

    def test_insufficient_model_coverage_is_not_reported_as_normal(self):
        self.page["documents"] = []
        self.device["minLevel"] = 1
        for n in (1, 2, 3):
            self.models.return_value = {"-33.30,-66.30": {"available": n, "storms": 0, "hail": 0}}
            stats = self.dispatch()
            self.assertEqual(stats["partial"], n < 3)
            self.assertEqual(stats["modelPlacesUnavailable"], int(n < 2))
            self.assertEqual(stats["modelPlacesPartial"], int(n == 2))
        self.send.assert_not_called()

    def test_missing_smn_page_could_contain_cancellation(self):
        self.page["pages"] = 2
        self.session.get.side_effect = [self.session.get.return_value, requests.Timeout()]
        self.assertEqual(self.dispatch()["smnStatus"], "partial")
        self.send.assert_not_called()

    def test_slow_fetch_does_not_send_expired_bulletin(self):
        def slow_fetch(*args, **kwargs):
            self.advance(12)
            return self.session.get.return_value

        self.zone["expiresAt"] = self.now + 10_000
        self.session.get.side_effect = slow_fetch
        stats = self.dispatch()
        self.assertEqual((stats["smnZonesActive"], stats["planned"]), (0, 0))
        self.assertEqual(self.state["sent"], {})
        self.send.assert_not_called()

    def test_smn_acp_outranks_community_report_and_expires(self):
        report = MagicMock()
        report.to_dict.return_value = dict(
            self.place, createdAt=self.now, expiresAt=self.now + 120_000,
            kind="hail_small", confirmCount=1,
        )
        self.db.collection.return_value.where.return_value.stream.return_value = [report]
        self.assertEqual(self.dispatch()["sent"], 1)
        self.assertIn("inmediato", self.send.call_args.args[0].data["title"])
        self.assertEqual(self.dispatch(1)["sent"], 1)
        self.assertIn("Piedra", self.send.call_args.args[0].data["title"])
        self.assertEqual(self.dispatch(10)["planned"], 0)

    def test_dry_run_no_delivery_or_persistence(self):
        self.device["places"] = [self.place, self.place]
        stats = self.dispatch(dry_run=True)
        self.assertEqual(stats["planned"], 1)
        self.send.assert_not_called()
        self.state_ref.set.assert_not_called()

    def test_manual_test_sanitizes_errors_and_skips_production_state(self):
        user = MagicMock(id="user")
        user.to_dict.return_value = self.user
        user.reference.collection.return_value.stream.return_value = [self.snapshot]
        self.db.collection.return_value.where.return_value.stream.return_value = [user]
        self.send.side_effect = ValueError(self.device["token"])
        result = send_test_push_for_email(self.db, self.user["email"], {"*"}, self.now)
        self.assertEqual(result["errors"], ["fcm_permanent: 1"])
        self.state_ref.set.assert_not_called()


if __name__ == "__main__":
    unittest.main()
