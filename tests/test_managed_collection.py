"""Offline, synthetic tests of the scheduler's failure and persistence guards."""
import gzip
import json
import unittest
from unittest.mock import Mock, patch
import requests

from scripts import managed_collection as m


class ManagedCollectionTests(unittest.TestCase):
    def test_chunks_preserve_unrelated_settings_and_remove_stale_parts(self):
        first=m.chunked_update({"OTHER":"keep",m.SENTIMENT+"_001":"sentinel"},m.PRICE,b"x"*10000)
        self.assertGreater(int(first[m.PRICE+"_PARTS"]),1)
        second=m.chunked_update(first,m.PRICE,b"new")
        self.assertEqual(m.read_checkpoint(m.PRICE,second),b"new")
        self.assertEqual(second["OTHER"],"keep")
        self.assertEqual(second[m.SENTIMENT+"_001"],"sentinel")
        self.assertNotIn(m.PRICE+"_002",second)
        with self.assertRaises(m.SafeFailure):
            m.chunked_update(second,m.PRICE,b"x"*(m.PART_SIZE*m.MAX_PARTS))

    def test_existing_backfill_is_preserved_but_mock_rejected(self):
        good={"reports":{"2026-01-05":{"week_start":"2026-01-05","data_source":"backfill"}},
              "competitors":{}}
        self.assertEqual(m.parse_ledger(gzip.compress(json.dumps(good).encode())),good)
        good["reports"]["2026-01-05"]["data_source"]="mock"
        with self.assertRaises(m.SafeFailure):
            m.parse_ledger(gzip.compress(json.dumps(good).encode()))

    def test_reject_missing_history_or_new_gaps(self):
        prior={"tasks":{4:{"rows":5,"verified":2}},"gaps":{},"rows":5,"verified":2,"observed":2}
        status={"history_tasks":[{"task_id":4,"rows":5,"verified":2}],
                "missing_history_task_ids":[],"mismatched_history_task_ids":[],
                "history_row_gaps":{},"history_rows":5,"history_verified_rows":2,"verified_listings":2}
        m.check_price_history(status,prior,exact=True)
        with self.assertRaises(m.SafeFailure):
            m.check_price_history({**status,"history_tasks":[]},prior,exact=False)
        with self.assertRaises(m.SafeFailure):
            m.check_price_history({**status,"history_row_gaps":{"4":1}},prior,exact=False)
        future={**status,"history_tasks":status["history_tasks"]+[{"task_id":5,"rows":5,"verified":2}]}
        m.check_price_history(future,prior,exact=False)
        with self.assertRaises(m.SafeFailure):
            m.check_price_history(future,prior,exact=True)

    def test_uncertain_post_is_never_replayed(self):
        session=Mock()
        session.request.side_effect=requests.Timeout()
        with self.assertRaises(m.SafeFailure):
            m.request_json(session,"POST","https://example.invalid")
        self.assertEqual(session.request.call_count,1)

    def test_no_env_write_if_concurrent_configuration_change(self):
        api=m.RenderAPI("test")
        api.env=Mock(return_value={"other":"changed"})
        api.request=Mock()
        with self.assertRaises(m.SafeFailure):
            api.save_and_deploy({"other":"original"},{"other":"original","checkpoint":"new"},"dep-test")
        api.request.assert_not_called()

    @patch.object(m, "verify_price_details")
    @patch.object(m, "collect_ledger")
    @patch.object(m, "health",return_value=({"commit":"123456789012"},{"price":{}}))
    @patch.object(m, "check_price_history")
    @patch.object(m, "price_state",return_value={})
    @patch.object(m, "parse_ledger",return_value={})
    @patch.object(m, "read_checkpoint",return_value=b"test")
    @patch.object(m, "HubAPI")
    @patch.object(m, "RenderAPI")
    def test_preflight_cannot_collect_or_deploy(self,render,hub,*_):
        api=render.return_value
        api.latest_live.return_value={"commit":{"id":"12345678901234"}}
        api.env.return_value={"HUB_MODE":"managed","HUB_REQUIRE_CHECKPOINTS":"1"}
        with patch.dict(m.os.environ,{"RENDER_API_KEY":"test"}):
            m.main("preflight")
        hub.return_value.post.assert_not_called()
        api.save_and_deploy.assert_not_called()
