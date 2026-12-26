import unittest

from fcm_notifier import (
    DEDUPE_WINDOW_MS,
    OUTLOOK_DEDUPE_MS,
    build_data_payload,
    evaluate_place_event,
    parse_model_consensus,
    plan_notifications,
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


if __name__ == "__main__":
    unittest.main()
