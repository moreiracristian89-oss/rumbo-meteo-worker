import unittest

from fcm_notifier import (
    DEDUPE_WINDOW_MS,
    build_data_payload,
    evaluate_place_event,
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
        # 1 reporte sin confirmaciones -> NO dispara aviso comunitario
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

        # 2 personas (autor + 1 confirmación) -> SÍ dispara nivel 2 urgente
        confirmed = dict(unconfirmed, confirmCount=1)
        ev = evaluate_place_event(self.place, [], [], [confirmed], self.now)
        self.assertIsNotNone(ev)
        self.assertEqual(ev["level"], 2)
        self.assertEqual(ev["eventKey"], "report")
        self.assertIn("2 usuarios", ev["body"])

    def test_smn_acp_is_level_2_and_alert_is_level_1(self):
        acp = {"id": "/avisocortoplazo/1", "kind": "acp", "polygons": [self.square]}
        alert = {"id": "/CAP/1", "kind": "alert", "polygons": [self.square]}

        ev_acp = evaluate_place_event(self.place, [], [acp], [], self.now)
        self.assertEqual(ev_acp["level"], 2)
        self.assertEqual(ev_acp["eventKey"], "smn_acp")

        ev_alert = evaluate_place_event(self.place, [], [alert], [], self.now)
        self.assertEqual(ev_alert["level"], 1)
        self.assertEqual(ev_alert["eventKey"], "smn_alert")

    def test_satellite_cold_rising_cell_is_level_1_and_respects_allowlist_blocked_and_dedupe(self):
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
            "u_other": {"email": "otro@example.com", "blocked": False},
            "u_blocked": {"email": "owner@example.com", "blocked": True},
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

        planned, dedupe = plan_notifications(
            users_by_uid=users,
            devices=devices,
            cells=[cell],
            smn_zones=[],
            reports=[],
            dedupe_map={},
            now_ms=self.now,
            allowlist_emails={"owner@example.com"},
        )
        # Solo u_owner (activo y en allowlist) recibe el aviso
        self.assertEqual(len(planned), 1)
        data = planned[0]["data"]
        self.assertEqual(data["uid"], "u_owner")
        self.assertEqual(data["deviceId"], "dev_owner_12345678")
        self.assertEqual(data["sound"], "1")
        self.assertTrue(int(data["expiresAt"]) > self.now)

        # Segunda ejecución 5 min después: deduplicado (0 envíos)
        planned2, _ = plan_notifications(
            users_by_uid=users,
            devices=devices,
            cells=[cell],
            smn_zones=[],
            reports=[],
            dedupe_map=dedupe,
            now_ms=self.now + 300_000,
            allowlist_emails={"owner@example.com"},
        )
        self.assertEqual(len(planned2), 0)

        # Tras vencer los 45 min de deduplicación, una nueva observación fresca vuelve a habilitarse
        later = self.now + DEDUPE_WINDOW_MS + 1_000
        fresh_cell = dict(cell, at=later - 60_000)
        planned3, _ = plan_notifications(
            users_by_uid=users,
            devices=devices,
            cells=[fresh_cell],
            smn_zones=[],
            reports=[],
            dedupe_map=dedupe,
            now_ms=later,
            allowlist_emails={"owner@example.com"},
        )
        self.assertEqual(len(planned3), 1)

        # minLevel = 2 filtra eventos de nivel 1
        devices[0]["minLevel"] = 2
        planned4, _ = plan_notifications(
            users_by_uid=users,
            devices=devices,
            cells=[cell],
            smn_zones=[],
            reports=[],
            dedupe_map={},
            now_ms=self.now,
            allowlist_emails={"owner@example.com"},
        )
        self.assertEqual(len(planned4), 0)

    def test_build_data_payload_matches_android_contract(self):
        p = build_data_payload(
            "uid1", "dev1", {"title": "Alerta", "body": "Detalle"}, sound=False, now_ms=self.now
        )
        self.assertEqual(set(p.keys()), {"title", "body", "uid", "deviceId", "sound", "expiresAt"})
        self.assertEqual(p["sound"], "0")


if __name__ == "__main__":
    unittest.main()
