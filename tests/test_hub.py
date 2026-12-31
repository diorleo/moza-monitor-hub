import os
import tempfile
import unittest
from pathlib import Path
from werkzeug.test import Client
from werkzeug.wrappers import Response

TMP = tempfile.TemporaryDirectory()
os.environ["HUB_DATA_DIR"] = TMP.name
os.environ["HUB_MODE"] = "standby"
os.environ.pop("HUB_REQUIRE_CHECKPOINTS", None)
# Module initialization uses isolated DBs; no network routes are invoked.
from hub import application

class HubIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client=Client(application,Response)

    def test_health_and_home(self):
        self.assertEqual(self.client.get("/").status_code,200)
        self.assertIn("市场监控中心",self.client.get("/").get_data(as_text=True))
        self.assertEqual(self.client.get("/healthz").json["modules"],{
            "price":"ok","competitor":"ok","sentiment":"ok"})
        s=self.client.get("/api/hub/status").json
        self.assertEqual(s["mode"],"standby")
        self.assertFalse(s["history_checkpoint_configured"])
        self.assertIn("历史数据尚未迁移",self.client.get("/").get_data(as_text=True))
        self.assertIn("expected_listings",s["price"])
        self.assertEqual(s["competitor"]["expected_products"],148)
        self.assertEqual(s["sentiment"]["configured_brands"],15)

    def test_module_mounts(self):
        for prefix,asset,api in (
            ("price","vendor/chart.umd.min.js","api/products"),
            ("competitor","vendor/chart.umd.min.js","api/market-analysis"),
            ("sentiment","static/vendor/chart.umd.min.js","api/competitors/coverage")):
            with self.subTest(prefix=prefix):
                self.assertEqual(self.client.get("/"+prefix).status_code,308)
                html=self.client.get("/"+prefix+"/")
                self.assertEqual(html.status_code,200)
                self.assertIn('hub-navigation',html.get_data(as_text=True))
                html.close()
                response = self.client.get("/"+prefix+"/"+asset)
                self.assertEqual(response.status_code,200)
                response.close()
                self.assertEqual(self.client.get("/"+prefix+"/"+api).status_code,200)
        response = self.client.get("/competitor/data/prices.js")
        self.assertEqual(response.status_code,200)
        response.close()
        self.assertEqual(self.client.get("/api/products").status_code,404)

    def test_cannot_mutate_standby(self):
        for route in ["/price/api/crawl","/price/api/products","/sentiment/api/ingest","/sentiment/api/history/sync"]:
            self.assertEqual(self.client.post(route,json={}).status_code,503)
