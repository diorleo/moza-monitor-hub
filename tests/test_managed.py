"""Managed mode isolated subprocess: never contact production or sources."""
import os
import subprocess
import sys
import unittest
from pathlib import Path

class ManagedMode(unittest.TestCase):
    def test_managed_guards_and_idle_schedulers(self):
        code = """
import os,tempfile,time
from unittest.mock import patch
from werkzeug.test import Client
from werkzeug.wrappers import Response
with tempfile.TemporaryDirectory() as d:
 os.environ.update(HUB_DATA_DIR=d,HUB_MODE='managed',PRICE_MONITOR_WRITE_TOKEN='test-only-price',SENTIMENT_INGEST_TOKEN='test-only-sentiment')
 os.environ.pop('HUB_REQUIRE_CHECKPOINTS',None)
 from hub import application, sentiment_module
 from apps.price_monitor.backend.app import scheduler
 c=Client(application,Response)
 assert not scheduler.running and sentiment_module.SKIP_AUTOSEED
 assert c.get('/healthz').json['mode']=='managed'
 assert c.get('/api/hub/status').json['scheduler_policy']=='external'
 assert c.post('/price/api/crawl',json={}).status_code==401
 assert c.post('/sentiment/api/refresh',json={}).status_code==401
 assert c.post('/price/api/products',json={},headers={'Authorization':'Bearer test-only-price'}).status_code==403
 assert c.post('/sentiment/api/history/sync',json={},headers={'Authorization':'Bearer test-only-sentiment'}).status_code==403
 with patch.object(sentiment_module,'ensure_current_week_data',return_value=None) as refresh:
  r=c.post('/sentiment/api/refresh',json={},headers={'Authorization':'Bearer test-only-sentiment'})
  assert r.status_code==202
  for _ in range(100):
   if not c.get('/sentiment/api/refresh/status').json['running']: break
   time.sleep(.01)
  assert refresh.call_count==1
  assert not c.get('/sentiment/api/refresh/status').json['running']
"""
        env = {k:v for k,v in os.environ.items() if not k.startswith(("PRICE_MONITOR_CHECKPOINT", "SENTIMENT_CHECKPOINT")) and k not in {"PRICE_MONITOR_DB_PATH", "SENTIMENT_DB_PATH", "PRICE_MONITOR_BOOTSTRAP_ARCHIVE", "SENTIMENT_LEDGER_PATH", "PRICE_MONITOR_WRITE_TOKEN", "SENTIMENT_INGEST_TOKEN"}}
        result = subprocess.run([sys.executable,"-c",code],cwd=Path(__file__).resolve().parents[1],env=env,capture_output=True,text=True,timeout=30)
        self.assertEqual(result.returncode,0,result.stderr)
