"""Integrated three-module WSGI service. Separate DBs, independent URL namespaces."""
from __future__ import annotations

import os
import threading
import hmac
from datetime import datetime, timezone
from pathlib import Path
from flask import Flask, jsonify, render_template, redirect, request
from werkzeug.middleware.dispatcher import DispatcherMiddleware

BASE = Path(__file__).resolve().parent
MODE = os.environ.get("HUB_MODE", "standby")
if MODE not in {"standby", "managed", "active"}:
    raise RuntimeError("HUB_MODE must be standby, managed or active")
DATA_DIR = Path(os.environ.get("HUB_DATA_DIR") or BASE / "runtime-data")
DATA_DIR.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("PRICE_MONITOR_DB_PATH", str(DATA_DIR / "price.db"))
os.environ.setdefault("SENTIMENT_DB_PATH", str(DATA_DIR / "sentiment.db"))

# Parallel rollout is read-only: old services are still the primary collectors.
# Explicit active cutover enables both schedulers and the original guarded
# mutation endpoints. Require separate write credentials for the public service.
if MODE != "standby" and not all(os.environ.get(k) for k in ("PRICE_MONITOR_WRITE_TOKEN", "SENTIMENT_INGEST_TOKEN")):
    raise RuntimeError("Writable modes require both separately managed write credentials")
if MODE in {"standby", "managed"}:
    os.environ["PRICE_MONITOR_SKIP_SCHEDULER"] = "1"
    os.environ["SENTIMENT_SKIP_AUTOSEED"] = "1"
else:
    os.environ.pop("PRICE_MONITOR_SKIP_SCHEDULER", None)
    os.environ.pop("SENTIMENT_SKIP_AUTOSEED", None)
# Never permit fabricated reports in the unified deployment.
os.environ["SENTIMENT_ALLOW_DEMO"] = "0"

CHECKPOINTS_CONFIGURED = all(
    os.environ.get(name + suffix)
    for name in ("PRICE_MONITOR_CHECKPOINT", "SENTIMENT_CHECKPOINT")
    for suffix in ("_PARTS", "_SHA256", "_001")
)
if os.environ.get("HUB_REQUIRE_CHECKPOINTS") == "1" and not CHECKPOINTS_CONFIGURED:
    raise RuntimeError("A required private restoration checkpoint is missing")

from apps.price_monitor.backend.app import app as price_app
from apps.competitor_monitor.wsgi import app as competitor_app
from apps.sentiment_monitor import app as sentiment_module

sentiment_app = sentiment_module.app
if MODE in {"standby", "managed"}:
    # SKIP_AUTOSEED stops the crawler *and* initial restore in the original
    # module. Restore only, with no scheduler or public-source calls.
    sentiment_module._rehydrate_from_ledger()

# Managed refreshes are explicitly authorized, serialized and never triggered
# by a health probe or cold start. A valid completed week is left unchanged.
_refresh_lock = threading.Lock()
_refresh = {"running": False, "result": "not_started", "finished_at": None}

def _refresh_worker():
    try:
        sentiment_module.ensure_current_week_data()
        s = local_json("sentiment", "/api/operational-status")
        _refresh["result"] = s.get("status", "unavailable")
    except Exception:
        _refresh["result"] = "failed"
        sentiment_app.logger.exception("Managed sentiment refresh failed")
    finally:
        _refresh["finished_at"] = datetime.now(timezone.utc).isoformat()
        _refresh["running"] = False
        _refresh_lock.release()

@sentiment_app.post("/api/refresh")
def managed_refresh():
    if MODE != "managed":
        return jsonify(error="Managed mode is required"), 503
    if not _refresh_lock.acquire(blocking=False):
        return jsonify(error="Refresh already running"), 409
    _refresh.update(running=True, result="running", finished_at=None)
    try:
        threading.Thread(target=_refresh_worker, daemon=True).start()
    except Exception:
        _refresh.update(running=False, result="failed")
        _refresh_lock.release()
        return jsonify(error="Refresh could not start"), 500
    return jsonify(ok=True), 202

@sentiment_app.get("/api/refresh/status")
def managed_refresh_status():
    return jsonify(dict(_refresh))

app = Flask(__name__, template_folder=str(BASE / "templates"))
MODULES = {"price": price_app, "competitor": competitor_app, "sentiment": sentiment_app}


def local_json(service, path):
    try:
        with MODULES[service].test_client() as client:
            response = client.get(path)
        data = response.get_json(silent=True)
        if response.status_code == 200 and isinstance(data, dict):
            return data
    except Exception:
        app.logger.exception("Module %s status unavailable", service)
    return {"status": "unavailable"}


@app.get("/")
def index():
    return render_template("index.html", mode=MODE, checkpoints_configured=CHECKPOINTS_CONFIGURED)


@app.get("/healthz")
def health():
    results = {key: local_json(key, "/healthz") for key in MODULES}
    ready = all(value.get("status") == "ok" for value in results.values())
    return jsonify(status="ok" if ready else "degraded", mode=MODE,
                   commit=os.environ.get("RENDER_GIT_COMMIT", "")[:12],
                   modules={key: value.get("status", "unavailable") for key, value in results.items()}), 200 if ready else 503


@app.get("/api/hub/status")
def hub_status():
    return jsonify(mode=MODE, scheduler_policy="external" if MODE == "managed" else "disabled" if MODE == "standby" else "internal", history_checkpoint_configured=CHECKPOINTS_CONFIGURED,
                   commit=os.environ.get("RENDER_GIT_COMMIT", "")[:12],
                   price=local_json("price", "/api/operational-status"),
                   competitor=local_json("competitor", "/api/operational-status"),
                   sentiment=local_json("sentiment", "/api/operational-status"))


@app.get("/price")
@app.get("/competitor")
@app.get("/sentiment")
def normalize_mount():
    # DispatcherMiddleware normally sees mounted slash paths; this fallback
    # is useful if a WSGI client requests the unmounted root.
    from flask import request
    return redirect(request.path + "/", code=308)


class StandbyGuard:
    """No public mutation on an isolated checkpoint during parallel migration."""
    def __init__(self, wsgi):
        self.wsgi = wsgi

    def __call__(self, env, start):
        if MODE == "standby" and env["REQUEST_METHOD"] not in {"GET", "HEAD", "OPTIONS"}:
            body = b'{"error":"Migration validation mode: use the original service for updates until cutover."}'
            start("503 Service Unavailable", [("Content-Type", "application/json"), ("Content-Length", str(len(body)))])
            return [body]
        if MODE == "managed" and env["REQUEST_METHOD"] not in {"GET", "HEAD", "OPTIONS"}:
            allowed = {"/price/api/crawl": "PRICE_MONITOR_WRITE_TOKEN", "/sentiment/api/refresh": "SENTIMENT_INGEST_TOKEN"}
            key = allowed.get(env.get("PATH_INFO")) if env["REQUEST_METHOD"] == "POST" else None
            if not key:
                body = b'{"error":"Managed mode permits only controlled collection; changes to catalog or histories are locked."}'
                start("403 Forbidden", [("Content-Type", "application/json"), ("Content-Length", str(len(body)))])
                return [body]
            if not hmac.compare_digest(env.get("HTTP_AUTHORIZATION", ""), "Bearer " + os.environ[key]):
                body = b'{"error":"Authorization required"}'
                start("401 Unauthorized", [("Content-Type", "application/json"), ("Content-Length", str(len(body)))])
                return [body]
        return self.wsgi(env, start)


class MountSlash:
    """Ensure /price, /competitor, /sentiment redirects preserve relative URLs."""
    def __init__(self, wsgi):
        self.wsgi = wsgi

    def __call__(self, env, start):
        path = env.get("PATH_INFO")
        if path in {"/price", "/competitor", "/sentiment"}:
            start("308 Permanent Redirect", [("Location", path + "/"), ("Content-Length", "0")])
            return [b""]
        return self.wsgi(env, start)


application = MountSlash(StandbyGuard(DispatcherMiddleware(app, {"/" + k: v for k, v in MODULES.items()})))
