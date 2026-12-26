import copy
import time
import unittest
from unittest.mock import Mock, patch
from datetime import datetime, timezone

import numpy as np
import process_goes19 as worker


class FeedHealthTest(unittest.TestCase):
    def setUp(self):
        self.now = int(time.time() * 1000)
        self.empty = (np.array([]), np.array([]), np.array([], dtype=np.int64))
        self.db = Mock()

    def read_feed(self, keys, read):
        with patch.object(worker, "list_recent_keys", return_value=keys), \
                patch.object(worker, "fetch_nc_bytes", return_value=b"sample"), \
                patch.object(worker, "read_glm_flashes", side_effect=read):
            return worker.build_weather_feed()

    def test_failure_and_empty_listing_are_not_observations(self):
        for files in ([], [(self.now, "unreadable")]):
            result = self.read_feed(files, OSError())
            self.assertFalse(result["feed"]["glmAvailable"])
            self.assertTrue(result["feed"]["partial"])
            self.assertEqual(result["feed"]["updatedAt"], 0)

    def test_last_successful_file_not_last_listed(self):
        def read(_, ts):
            if ts == self.now:
                raise OSError()
            return self.empty
        result = self.read_feed([(self.now - 20_000, "ok"), (self.now, "bad")], read)
        self.assertEqual(result["feed"]["updatedAt"], self.now - 20_000)
        self.assertTrue(result["feed"]["partial"])
        self.assertEqual(result["diagnostics"]["glmFilesRead"], 1)

    def test_complete_empty_sequence_and_gap(self):
        files = [(self.now - i * 20000, str(i)) for i in range(87, 0, -1)]
        result = self.read_feed(files, lambda *_: self.empty)
        self.assertTrue(result["feed"]["glmAvailable"])
        self.assertFalse(result["feed"]["partial"])
        self.assertEqual(result["feed"]["cells"], [])
        del files[30]
        self.assertTrue(self.read_feed(files, lambda *_: self.empty)["feed"]["partial"])

    def test_excludes_future_files_and_duplicates(self):
        keys = ["a_s20260010100000_e.nc", "b_s20260010100000_e.nc", "c_s20260010100200_e.nc"]
        with patch.object(worker, "list_s3_keys", return_value=keys):
            rows = worker.list_recent_keys(None, "GLM", datetime(2026, 1, 1, 1, tzinfo=timezone.utc), 30)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1], keys[1])

    def test_checkpoint_keeps_measured_flashes_without_abi_or_motion_over_gaps(self):
        snapshots = []
        files = [(self.now - 800000, "a"), (self.now - 20000, "b")]
        def reading(_, ts):
            return np.array([-33.0]), np.array([-66.2]), np.array([ts])
        with patch.object(worker, "list_recent_keys", side_effect=[files, [], []]), \
                patch.object(worker, "fetch_nc_bytes", return_value=b"sample"), \
                patch.object(worker, "read_glm_flashes", side_effect=reading):
            result = worker.build_weather_feed(checkpoint=lambda r: snapshots.append(copy.deepcopy(r)))
        self.assertEqual(len(snapshots), 1)
        for r in [snapshots[0], result]:
            self.assertTrue(r["feed"]["partial"])
            self.assertTrue(r["feed"]["glmAvailable"])
            cell = r["feed"]["cells"][0]
            self.assertEqual(cell["flashes"], 1)
            self.assertIsNone(cell["speed"])
            self.assertEqual(cell["trend"], "unknown")
            self.assertEqual(cell["quality"], "low")

    @patch("fcm_notifier.dispatch_fcm_alerts")
    def test_satellite_failure_keeps_other_sources(self, dispatch):
        result = worker.unavailable("timeout")
        dispatch.return_value = {"partial": False, "smnStatus": "ok"}
        worker.publish(self.db, result, {"*"})
        self.assertEqual(dispatch.call_args.kwargs["cells"], [])
        self.assertTrue(result["feed"]["pushActive"])
        self.assertTrue(result["feed"]["pushPartial"])
        self.assertGreater(result["feed"]["pushCheckedAt"], 0)
        self.assertEqual(result["feed"]["updatedAt"], 0)
        self.db.document.assert_called_with("weatherFeed/latest")

    @patch("fcm_notifier.dispatch_fcm_alerts")
    def test_push_error_keeps_observation_and_no_raw_error(self, dispatch):
        result = worker.unavailable("test")
        result["feed"].update(updatedAt=self.now, glmAvailable=True, partial=False)
        dispatch.side_effect = ValueError("private")
        worker.publish(self.db, result, {"*"})
        self.assertNotIn("private", str(result))
        self.assertFalse(result["feed"]["pushActive"])
        self.assertEqual(result["feed"]["pushCheckedAt"], 0)
        self.assertEqual(result["feed"]["updatedAt"], self.now)
        self.db.document.return_value.set.assert_called_once()

    @patch("fcm_notifier.dispatch_fcm_alerts")
    def test_no_allowlist_no_sends(self, dispatch):
        result = worker.unavailable("test")
        worker.publish(self.db, result, set())
        dispatch.assert_not_called()
        self.assertFalse(result["feed"]["pushActive"])

    @patch("fcm_notifier.dispatch_fcm_alerts")
    def test_old_cells_never_sent(self, dispatch):
        result = worker.unavailable("test")
        result["feed"].update(updatedAt=self.now - 960000, glmAvailable=True, partial=False, cells=[{}])
        dispatch.return_value = {"smnStatus": "partial", "partial": True}
        worker.publish(self.db, result, {"*"})
        self.assertEqual(dispatch.call_args.kwargs["cells"], [])
        self.assertEqual(result["feed"]["smnStatus"], "partial")
        self.assertTrue(result["feed"]["pushPartial"])
