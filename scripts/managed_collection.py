"""External, fail-closed scheduler for the one authorized Render service.

Reads private checkpoints only inside the ephemeral GitHub runner. Never emits
credentials, HTTP bodies, report contents, raw checkpoints or private artifacts.
Only an explicitly requested collect run mutates the service.
"""
from __future__ import annotations

import argparse
import base64
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sys
import subprocess
import tempfile
import time
import zipfile

import requests
from apps.price_monitor.backend import backup
from apps.price_monitor.backend.private_checkpoint import read_checkpoint, MAX_PARTS

SERVICE_ID = "srv-dcqsogd9el5s73a2vt6g"
WORKSPACE_ID = "tea-d8job8k2m8qs739b65bg"
REPO = "https://github.com/diorleo/moza-monitor-hub"
HUB = "https://moza-monitor-hub.onrender.com"
RENDER = f"https://api.render.com/v1/services/{SERVICE_ID}"
PRICE = "PRICE_MONITOR_CHECKPOINT"
SENTIMENT = "SENTIMENT_CHECKPOINT"
PART_SIZE = 4000
TIMEOUT = (15, 75)
REPORT_FIELDS = ("week_start", "week_end", "overall_summary", "mention_count",
                 "mention_change", "positive_pct", "neutral_pct", "negative_pct",
                 "data_source", "sources")
REPORT_LISTS = ("topics", "risks", "sentiments", "actions")
TERMINAL = {"build_failed", "update_failed", "pre_deploy_failed", "canceled", "deactivated"}


class SafeFailure(RuntimeError):
    """Errors contain only operation names, counts, or HTTP status codes."""


def require(ok, message):
    if not ok:
        raise SafeFailure(message)


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def request_json(session, method, url, *, params=None, body=None, headers=None):
    """Retry read requests only. Never replay an uncertain mutating request."""
    for attempt in range(3 if method == "GET" else 1):
        try:
            r = session.request(method, url, params=params, json=body,
                                headers=headers, timeout=TIMEOUT, allow_redirects=False)
            require(r.status_code in (200, 201, 202), f"{method} returned HTTP {r.status_code}")
            return r.json()
        except (requests.RequestException, ValueError, SafeFailure) as exc:
            if method != "GET" or attempt == 2:
                if isinstance(exc, SafeFailure):
                    raise
                raise SafeFailure(f"{method} response unavailable; do not automatically repeat mutations") from None
            time.sleep(2 * (attempt + 1))


class RenderAPI:
    def __init__(self, token):
        require(isinstance(token, str) and bool(token.strip()), "RENDER_API_KEY secret is missing")
        self.session = requests.Session()
        self.session.headers.update({"Authorization": "Bearer " + token, "Accept": "application/json"})

    def request(self, method, path="", **kwargs):
        return request_json(self.session, method, RENDER + path, **kwargs)

    def verify_service(self):
        d = self.request("GET")
        sd = d.get("serviceDetails", {})
        require(d.get("id") == SERVICE_ID and d.get("ownerId") == WORKSPACE_ID
                and d.get("repo", "").removesuffix(".git") == REPO
                and d.get("name") == "moza-monitor-hub" and d.get("branch") == "main"
                and d.get("suspended") == "not_suspended"
                and sd.get("plan") == "free" and sd.get("url") == HUB,
                "Incorrect Render service or non-Free plan; stopped")

    def env(self):
        values, cursor, seen = {}, None, set()
        for _ in range(20):
            page = self.request("GET", "/env-vars", params={"limit": 100, **({"cursor": cursor} if cursor else {})})
            require(isinstance(page, list), "Unexpected environment-variable response")
            for row in page:
                v = row.get("envVar", {})
                key, value = v.get("key"), v.get("value")
                require(isinstance(key, str) and isinstance(value, str) and key not in values,
                        "Environment variables incomplete or duplicate; stopped")
                values[key] = value
            if len(page) < 100:
                return values
            cursor = page[-1].get("cursor")
            require(cursor and cursor not in seen, "Environment pagination failed")
            seen.add(cursor)
        raise SafeFailure("Too many environment-variable pages")

    def latest_live(self):
        page = self.request("GET", "/deploys", params={"limit": 1})
        require(isinstance(page, list) and len(page) == 1, "Cannot check current deployment")
        d = page[0].get("deploy", page[0])
        require(d.get("status") == "live" and d.get("id"), "Another deploy is in progress or failed")
        return d

    def save_and_deploy(self, prior, updated, deploy_id):
        require(self.env() == prior, "Private settings changed while collecting; stopped before write")
        require(self.latest_live().get("id") == deploy_id, "Deployment changed while collecting; stopped before write")
        self.verify_service()
        # Render bulk PUT replaces the entire directly configured env collection.
        # Preserve every unrelated variable exactly and remove only obsolete checkpoint parts.
        self.request("PUT", "/env-vars",
                     body=[{"key": k, "value": v} for k, v in sorted(updated.items())])
        require(self.env() == updated, "Saved private settings could not be reverified")
        print("Private checkpoint saved and verified; triggering one deployment.", flush=True)
        new = self.request("POST", "/deploys", body={"clearCache": "do_not_clear"})
        identifier = new.get("id")
        require(isinstance(identifier, str) and identifier.startswith("dep-"), "Deployment ID missing; do not retry")
        for _ in range(60):
            d = self.request("GET", "/deploys/" + identifier)
            state = d.get("status")
            if state == "live":
                return d
            require(state not in TERMINAL, "Deployment failed after saving the checkpoint; investigate without recollecting")
            time.sleep(5)
        raise SafeFailure("Deployment not live within verification window; checkpoint is saved")


class HubAPI:
    def __init__(self):
        self.session = requests.Session()

    def fork(self):
        return HubAPI()

    def get(self, path, params=None):
        return request_json(self.session, "GET", HUB + path, params=params)

    def post(self, path, token):
        require(bool(token), "Required managed credential missing")
        return request_json(self.session, "POST", HUB + path, body={},
                            headers={"Authorization": "Bearer " + token})


def chunked_update(base, prefix, raw):
    """Preserve all unrelated values, remove only this prefix's prior parts."""
    encoded = base64.b64encode(raw).decode("ascii")
    parts = [encoded[i:i+PART_SIZE] for i in range(0, len(encoded), PART_SIZE)]
    require(0 < len(parts) <= MAX_PARTS, "Checkpoint exceeds supported size; retain prior data and alert")
    if len(parts) >= 110:
        print(f"WARNING: {prefix} uses {len(parts)}/{MAX_PARTS} parts; plan additional capacity.", flush=True)
    out = {k: v for k, v in base.items() if not re.fullmatch(re.escape(prefix)+r"_(?:PARTS|SHA256|[0-9]{3})", k)}
    out.update({prefix+"_PARTS": str(len(parts)), prefix+"_SHA256": hashlib.sha256(raw).hexdigest()})
    out.update({f"{prefix}_{i:03}": part for i, part in enumerate(parts, 1)})
    require(read_checkpoint(prefix, out) == raw, "Chunk encoding verification failed")
    return out


def price_state(raw):
    manifest, data, snapshots, latest, observed = backup._validated_archive(io.BytesIO(raw))
    tasks = {i: {"rows": len(s["rows"]), "verified": s["summary"]["non_null_prices"]}
             for i, s in snapshots.items()}
    gaps = {str(i): backup._reported_rows(s["summary"]["task"]) - len(s["rows"])
            for i,s in snapshots.items() if (backup._reported_rows(s["summary"]["task"]) or 0) > len(s["rows"])}
    return {"manifest": manifest, "data": data, "latest": latest, "observed": observed,
            "tasks": tasks, "gaps": gaps, "rows": sum(v["rows"] for v in tasks.values()),
            "verified": sum(v["verified"] for v in tasks.values()), "snapshots": snapshots}


def check_price_history(status, prior, *, exact):
    # Historical gaps already recorded are not fabricated as real or missing rows.
    actual = {int(r["task_id"]): {"rows": r["rows"], "verified": r["verified"]}
              for r in status["history_tasks"]}
    require(all(actual.get(i) == v for i, v in prior["tasks"].items()),
            "Persisted task history is missing or conflicting; stopped")
    require(not status["missing_history_task_ids"] and not status["mismatched_history_task_ids"]
            and status["history_row_gaps"] == prior["gaps"], "New history gaps or task inconsistency")
    if exact:
        require(actual == prior["tasks"] and status["history_rows"] == prior["rows"]
                and status["history_verified_rows"] == prior["verified"]
                and status["verified_listings"] == prior["observed"],
                "Live history differs from private checkpoint; stopped")


def price_archive(hub, previous, work):
    """Snapshot only one newly completed real task; retain all prior task rows."""
    before = hub.get("/price/api/crawl/status")
    task = before.get("last_task") or {}
    require(not before.get("running") and task.get("status") in {"success", "partial"}
            and task.get("products", 0) > 0, "Cannot checkpoint unfinished or all-failed price collection")
    pid = task["id"]
    status = hub.get("/price/api/operational-status")
    check_price_history(status, previous, exact=False)
    new_ids = {r["task_id"] for r in status["history_tasks"]} - set(previous["tasks"])
    require(new_ids == {pid}, "More than one uncheckpointed successful task, or no new task")
    data = {}
    for name in ("products", "channels", "settings"):
        data[name+".json"] = hub.get("/price/api/"+name)
    old_tasks = {t["id"]: t for t in previous["data"]["tasks.json"]}
    for current in hub.get("/price/api/tasks", {"limit": 100}):
        require(current["id"] not in old_tasks or old_tasks[current["id"]] == current,
                "Saved task log conflicts with live data")
        old_tasks[current["id"]] = current
    require(old_tasks.get(pid) == task, "Price task log inconsistent")
    data["tasks.json"] = [old_tasks[i] for i in sorted(old_tasks, reverse=True)]
    page = hub.get("/price/api/prices", {"page": 1, "page_size": 200})
    rows = list(page["data"])
    for n in range(2, page["pages"]+1):
        nxt = hub.get("/price/api/prices", {"page": n, "page_size": 200})
        require(nxt["total"] == page["total"], "Price page totals changed")
        rows.extend(nxt["data"])
    require(len(rows) == page["total"] == status["expected_listings"]
            == len({r["id"] for r in rows}) == len({(r["channel_id"],r["product_code"]) for r in rows}),
            "Price snapshot incomplete or duplicate")
    require(all(r["task_id"] == pid for r in rows), "Mixed price tasks")
    real = [r for r in rows if r["data_source"] == "real"]
    require(len(real) == task["products"] == status["verified_listings"] > 0,
            "Verified row count mismatch")
    require(hub.get("/price/api/crawl/status") == before, "Price task changed during capture")
    data["prices-all.json"] = rows
    files = {name: json_bytes(value) for name, value in data.items()}
    manifest = {"captured_at": datetime.now(timezone.utc).isoformat(),
                "task": task, "total_rows": len(rows), "unique_product_channel_pairs": len(rows),
                "non_null_prices": len(real), "status_counts": dict(Counter(r["status"] for r in rows)),
                "observed_by_channel": dict(Counter(r["channel"] for r in real)),
                "sha256": {name: hashlib.sha256(raw).hexdigest() for name, raw in files.items()}}
    latest = work/"latest.zip"
    with zipfile.ZipFile(latest, "w", zipfile.ZIP_DEFLATED) as z:
        for name, raw in files.items():
            z.writestr(name, raw)
        z.writestr("manifest.json", json_bytes(manifest))
    combined = work/"combined.zip"
    backup.combine_api_archives([work/"prior.zip", latest], combined)
    info = backup.restore_api_archive(combined, work/"verify-price.db")
    raw = combined.read_bytes()
    candidate = price_state(raw)
    require(info["history_observed"] == previous["verified"] + len(real) == status["history_verified_rows"]
            and info["history_rows"] == previous["rows"] + len(rows) == status["history_rows"]
            and info["history_row_gaps"] == previous["gaps"]
            and not info["missing_history_task_ids"], "Candidate price restore verification failed")
    print(f"Price task {pid}: {len(real)}/{len(rows)} verified; {candidate['verified']} historical verified.", flush=True)
    return raw, candidate


def as_counter(rows, ignored=()):
    return Counter(json.dumps({k:v for k,v in row.items() if k not in ignored},
                              sort_keys=True, ensure_ascii=False) for row in rows)


def normalize_items(rows):
    return as_counter([r if isinstance(r,dict) else {"action_text":r} for r in rows],
                      ("id","report_id","created_at"))


def parse_ledger(raw):
    with gzip.GzipFile(fileobj=io.BytesIO(raw), mode="rb") as z:
        content = z.read(8*1024*1024+1)
    require(len(content) <= 8*1024*1024, "Sentiment checkpoint too large")
    ledger = json.loads(content)
    require(isinstance(ledger, dict) and set(ledger) == {"reports","competitors"}
            and all(isinstance(v, dict) for v in ledger.values()), "Invalid sentiment checkpoint")
    require(all(r.get("week_start")==w and r.get("data_source") in {"real","backfill"}
                for section in ledger.values() for w,r in section.items()), "Unsupported provenance or invalid historical week")
    return ledger


def report_matches(old, detail):
    return all(detail["report"].get(k)==v for k,v in old.items() if k not in REPORT_LISTS) and all(
        normalize_items(detail[k])==normalize_items(old.get(k, [])) for k in REPORT_LISTS)


def collect_ledger(hub, old, *, allow_new):
    """Preserve exact old reports, sources, counts, and details. Only append verified new weeks."""
    reports = hub.get("/sentiment/api/history")
    competitors = hub.get("/sentiment/api/competitors/history")
    report_map = {r["week_start"]:r for r in reports if r.get("data_source") in {"real","backfill"}}
    comp_map = {r["week_start"]:r for r in competitors if r.get("data_source") in {"real","backfill"}}
    require(len(report_map)==len(reports) and len(comp_map)==len(competitors),
            "Unexpected duplicate or unsupported sentiment provenance")
    require(set(old["reports"]) <= set(report_map) and set(old["competitors"]) <= set(comp_map),
            "Persisted sentiment weeks are missing")
    if not allow_new:
        require(set(old["reports"])==set(report_map) and set(old["competitors"])==set(comp_map),
                "Uncheckpointed sentiment weeks; run collection to preserve them")
    out = {"reports": dict(old["reports"]), "competitors": dict(old["competitors"])}
    for week, row in report_map.items():
        detail = hub.get(f"/sentiment/api/reports/{int(row['id'])}")
        if week in old["reports"]:
            require(report_matches(old["reports"][week], detail), "Existing sentiment report conflicts with checkpoint")
        else:
            rep = {k:detail["report"].get(k) for k in REPORT_FIELDS}
            require(rep["week_start"]==week and rep["data_source"]=="real", "Invalid new report")
            for k in REPORT_LISTS:
                rep[k] = [{a:b for a,b in item.items() if a not in {"id","report_id","created_at"}}
                          for item in detail[k]]
            out["reports"][week] = rep
    for week, row in comp_map.items():
        details=hub.get("/sentiment/api/competitors", {"week": week})
        summary=hub.get("/sentiment/api/competitors/summary", {"week": week})
        updates={r["name"]:[[u[k] for k in ("category","content","source","sentiment")] for u in r["updates"]]
                 for r in details if r["updates"]}
        record={"week_start": week, "week_end": row["week_end"], "data_source":row["data_source"],
                "summary":summary["summary"], "counts":row["brands"], "data":updates}
        require(all(isinstance(n,int) and not isinstance(n,bool) and n>=len(updates.get(b,[]))
                    for b,n in record["counts"].items())
                and set(updates)<=set(record["counts"]), "Invalid competitor counts or details")
        if week in old["competitors"]:
            prev=old["competitors"][week]
            a={k:sorted(map(tuple,v)) for k,v in prev["data"].items() if v}
            b={k:sorted(map(tuple,v)) for k,v in record["data"].items() if v}
            require(a==b and all(prev[k]==record[k] for k in ("week_start","week_end","data_source","summary","counts")),
                    "Existing competitor report conflicts with checkpoint")
        else:
            require(summary.get("week_start")==week and row["brands"] and row["data_source"]=="real", "New competitor week has no verified brands or real provenance")
            out["competitors"][week]=record
    return out


def validate_ledger_restore(ledger, work):
    """Exercise the application's actual validation and restoration on a private temp DB."""
    target=work/"verify-sentiment.json"
    target.write_bytes(json_bytes(ledger))
    env={k:v for k,v in os.environ.items() if not k.startswith(("SENTIMENT_", "PRICE_MONITOR_"))}
    env.update(SENTIMENT_SKIP_AUTOSEED="1", SENTIMENT_ALLOW_DEMO="0",
               SENTIMENT_DB_PATH=str(work/"verify-sentiment.db"),
               SENTIMENT_LEDGER_PATH=str(target))
    program = """
from apps.sentiment_monitor import app as m
from scripts.managed_collection import collect_ledger
import json, os
from pathlib import Path
old=json.loads(Path(os.environ["SENTIMENT_LEDGER_PATH"]).read_text())
m._rehydrate_from_ledger()
class Local:
    def get(self,path,params=None):
        with m.app.test_client() as c:
            r=c.get(path.removeprefix("/sentiment"),query_string=params)
            assert r.status_code==200
            return r.json
assert collect_ledger(Local(),old,allow_new=False)==old
"""
    result=subprocess.run([sys.executable,"-c",program],env=env,capture_output=True,timeout=60)
    require(result.returncode==0,"Candidate sentiment checkpoint failed isolated restore")


def verify_price_details(hub, state):
    """Full verified rows from archive vs. online history, excluding only internal IDs."""
    fields = ("channel","listing_price","msrp","diff_pct","status","crawl_time","data_source")
    expected = {}
    for snap in state["snapshots"].values():
        day = backup._utc_date(snap["summary"]["task"]["end_time"])
        for r in snap["rows"]:
            if r["data_source"]=="real":
                expected.setdefault(r["product_code"],[]).append({"date":day, **{k:r[k] for k in fields}})
    # Include all current and historical SKU codes even when all their observations are unavailable.
    codes={p["code"] for p in state["data"]["products.json"]}
    codes.update(row["product_code"] for s in state["snapshots"].values() for row in s["rows"])
    cutoff=(datetime.now(timezone.utc).date().toordinal()-365)
    from datetime import date
    def check(code):
        keep=[r for r in expected.get(code,[]) if date.fromisoformat(r["date"]).toordinal()>=cutoff]
        session=hub.fork() if isinstance(hub, HubAPI) else hub
        return as_counter(session.get("/price/api/history",{"product_code":code,"days":365}))==as_counter(keep)
    # A bounded pool verifies legitimate business records without periodic keep-alive traffic.
    with ThreadPoolExecutor(max_workers=6 if isinstance(hub, HubAPI) else 1) as pool:
        require(all(pool.map(check, sorted(codes))), "Verified price history mismatch after restore")
    print(f"Verified history for {len(codes)} current and historical SKUs.", flush=True)


def wait_price(hub, expected):
    for _ in range(90):
        c = hub.get("/price/api/crawl/status")
        t = c.get("last_task") or {}
        require(t.get("id")==expected, "Unexpected price task; do not repeat")
        if not c["running"] and t["status"]!="running":
            return t
        time.sleep(5)
    raise SafeFailure("Timed out waiting for price collection; do not repeat automatically")


def wait_sentiment(hub):
    for _ in range(72):
        s=hub.get("/sentiment/api/refresh/status")
        if not s["running"]:
            require(s["result"] in {"current","partial","stale"}, "Sentiment refresh failed")
            return s
        time.sleep(5)
    raise SafeFailure("Timed out waiting for sentiment refresh; do not repeat automatically")


def health(hub):
    h=hub.get("/healthz")
    require(h.get("status")=="ok" and h.get("mode")=="managed"
            and set(h.get("modules",{}))=={"price","competitor","sentiment"}
            and all(v=="ok" for v in h["modules"].values()), "Hub readiness or managed mode failed")
    s=hub.get("/api/hub/status")
    require(s.get("history_checkpoint_configured") is True and s.get("scheduler_policy")=="external",
            "Managed checkpoint configuration unavailable")
    return h,s


def main(mode):
    api=RenderAPI(os.environ.pop("RENDER_API_KEY", ""))
    hub=HubAPI()
    api.verify_service()
    deployment=api.latest_live()
    original=api.env()
    require(original.get("HUB_MODE")=="managed" and original.get("HUB_REQUIRE_CHECKPOINTS")=="1",
            "Render is not in required managed mode")
    packed=read_checkpoint(PRICE, original)
    ledger_raw=read_checkpoint(SENTIMENT, original)
    require(packed and ledger_raw, "Required checkpoints missing")
    previous=price_state(packed)
    ledger=parse_ledger(ledger_raw)
    h,status=health(hub)
    require(h["commit"]==deployment["commit"]["id"][:12], "Live commit differs from Render deployment")
    if mode=="preflight":
        check_price_history(status["price"], previous, exact=True)
        verify_price_details(hub,previous)
        collect_ledger(hub,ledger,allow_new=False)
        print("Read-only preflight passed; no crawls, writes or deploys.", flush=True)
        return
    # Do not duplicate a successful daily collection or overwrite uncheckpointed history.
    check_price_history(status["price"], previous, exact=False)
    require(status["price"]["last_task"]["id"]>=previous["latest"]["id"], "Live price task has regressed")
    require(not hub.get("/price/api/crawl/status")["running"], "A price collection is already running; stopped")
    require(not hub.get("/sentiment/api/refresh/status")["running"], "A sentiment refresh is already running; stopped")
    existing_ledger=collect_ledger(hub,ledger,allow_new=True)
    # This also detects an uncheckpointed completed sentiment refresh after an interrupted run.
    updated=dict(original)
    price_candidate=previous
    errors=[]
    with tempfile.TemporaryDirectory(prefix="hub-private-") as directory:
        work=Path(directory)
        os.chmod(work,0o700)
        (work/"prior.zip").write_bytes(packed)
        try:
            last=status["price"]["last_task"]
            new_ids={r["task_id"] for r in status["price"]["history_tasks"]}-set(previous["tasks"])
            if new_ids:
                require(new_ids=={last["id"]}, "Multiple uncheckpointed successful tasks; manual recovery required")
                print("Recovering an existing completed task without starting another.", flush=True)
            else:
                today=datetime.now(timezone.utc).date().isoformat()
                last_date=(last.get("end_time") or last.get("start_time") or "")[:10]
                if last_date>=today:
                    if last["status"]=="failed":
                        raise SafeFailure("Price collection already failed today; no duplicate retry")
                    print("Today's price checkpoint already exists; skipping duplicate crawl.", flush=True)
                else:
                    expected=last["id"]+1
                    try:
                        response=hub.post("/price/api/crawl",original.get("PRICE_MONITOR_WRITE_TOKEN"))
                        require(response.get("ok") and response.get("task_id")==expected,"Price task not confirmed")
                    except SafeFailure:
                        # An uncertain POST may already have started. Observe, never replay it.
                        require(hub.get("/price/api/crawl/status")["last_task"]["id"]==expected,
                                "Price POST outcome unknown; do not repeat")
                    task=wait_price(hub,expected)
                    require(task["status"] in {"success","partial"} and task.get("products",0)>0,
                            "No verified price observations; prior checkpoint retained")
                    new_ids={expected}
            if new_ids:
                raw,price_candidate=price_archive(hub,previous,work)
                updated=chunked_update(updated,PRICE,raw)
        except (SafeFailure, ValueError, OSError, KeyError, TypeError):
            # Do not redeploy and lose uncheckpointed price data on a partial failure.
            raise SafeFailure("Price collection or checkpoint validation failed; no configuration writes") from None

        try:
            current=hub.get("/sentiment/api/operational-status")
            result={"result":current["status"]}
            if current["stale"]:
                refresh=hub.post("/sentiment/api/refresh",original.get("SENTIMENT_INGEST_TOKEN"))
                require(refresh.get("ok"),"Sentiment refresh not confirmed")
                result=wait_sentiment(hub)
            candidate=collect_ledger(hub,existing_ledger,allow_new=True)
            if candidate!=ledger:
                new_raw=gzip.compress(json_bytes(candidate),mtime=0)
                require(parse_ledger(new_raw)==candidate,"Sentiment checkpoint encoding verification failed")
                validate_ledger_restore(candidate,work)
                updated=chunked_update(updated,SENTIMENT,new_raw)
                ledger=candidate
            if result["result"]=="stale":
                errors.append("Latest completed sentiment week is incomplete")
            print(f"Sentiment: {len(ledger['reports'])} report weeks; {len(ledger['competitors'])} competitor weeks.",flush=True)
        except (SafeFailure, ValueError, OSError, KeyError, TypeError):
            # Saving prices is unsafe if a sentiment refresh may have written uncheckpointed data.
            raise SafeFailure("Sentiment collection or checkpoint validation failed; no configuration writes") from None

        if updated==original:
            print("No new verified data to save; no deployment.",flush=True)
        else:
            require(health(hub)[0]["commit"]==h["commit"],"Hub commit changed before save")
            d=api.save_and_deploy(original,updated,deployment["id"])
            after,summary=health(hub)
            require(after["commit"]==d["commit"]["id"][:12],"New deploy not reflected in live service")
            check_price_history(summary["price"],price_candidate,exact=True)
            verify_price_details(hub,price_candidate)
            collect_ledger(hub,ledger,allow_new=False)
            print("Post-deploy restore verified; no private data was written to repository.",flush=True)
        if errors:
            raise SafeFailure("; ".join(errors))


if __name__ == "__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--mode",choices=("preflight","collect"),default="preflight")
    args=parser.parse_args()
    try:
        main(args.mode)
    except SafeFailure as e:
        print(f"ERROR: {e}",file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        # Avoid displaying exception representations that could include data or token values.
        print(f"ERROR: unexpected {type(e).__name__}; no secrets or response bodies printed.",file=sys.stderr)
        sys.exit(1)
