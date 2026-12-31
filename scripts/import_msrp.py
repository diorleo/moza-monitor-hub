"""Manual private existing-SKU import, serialized with the collection workflows."""
import argparse
import os
from pathlib import Path
import sys
import tempfile

from apps.price_monitor.backend.msrp_import import prepare_archive
from scripts.managed_collection import (RenderAPI, HubAPI, SafeFailure, require, health,
    check_price_history, verify_price_details, collect_ledger, price_state, parse_ledger,
    read_checkpoint, chunked_update, PRICE, SENTIMENT, backup)


def verify_catalog(hub,state):
    rows=hub.get("/price/api/products")
    require(sorted(rows,key=lambda p:p["id"])==sorted(state["data"]["products.json"],key=lambda p:p["id"]),
            "Live product directory differs from checkpoint")

def main(mode):
    text=os.environ.pop("PRICE_MSRP_IMPORT_CSV","")
    require(bool(text),"Private PRICE_MSRP_IMPORT_CSV secret is missing")
    api=RenderAPI(os.environ.pop("RENDER_API_KEY",""))
    hub=HubAPI()
    api.verify_service()
    deploy=api.latest_live()
    env=api.env()
    old_raw=read_checkpoint(PRICE,env)
    sentiment=read_checkpoint(SENTIMENT,env)
    require(old_raw and sentiment,"Required private checkpoints missing")
    state=price_state(old_raw)
    ledger=parse_ledger(sentiment)
    h,s=health(hub)
    require(h["commit"]==deploy["commit"]["id"][:12],"Live commit changed")
    require(not hub.get("/price/api/crawl/status")["running"] and not hub.get("/sentiment/api/refresh/status")["running"],
            "Collection already in progress")
    check_price_history(s["price"],state,exact=True)
    verify_catalog(hub,state)
    verify_price_details(hub,state)
    collect_ledger(hub,ledger,allow_new=False)
    candidate,stats=prepare_archive(old_raw,text)
    print("MSRP validation:", ", ".join(f"{k}={v}" for k,v in stats.items()),flush=True)
    if not stats["updated"] or mode=="preview":
        print("No changes written.",flush=True)
        return
    new_state=price_state(candidate)
    with tempfile.TemporaryDirectory(prefix="hub-msrp-") as directory:
        p=Path(directory)/"candidate.zip"
        p.write_bytes(candidate)
        info=backup.restore_api_archive(p,Path(directory)/"verify.db")
        require(info["history_rows"]==state["rows"] and info["history_observed"]==state["verified"],
                "Candidate history restore mismatch")
    # Prevent a deployment if another task changed history between preview and write.
    h2,s2=health(hub)
    require(h2==h,"Service changed while importing")
    check_price_history(s2["price"],state,exact=True)
    verify_catalog(hub,state)
    collect_ledger(hub,ledger,allow_new=False)
    updated=chunked_update(env,PRICE,candidate)
    d=api.save_and_deploy(env,updated,deploy["id"])
    h,s=health(hub)
    require(h["commit"]==d["commit"]["id"][:12],"Deployment commit mismatch")
    check_price_history(s["price"],new_state,exact=True)
    verify_catalog(hub,new_state)
    verify_price_details(hub,new_state)
    collect_ledger(hub,ledger,allow_new=False)
    print("Private MSRP import persisted and verified after restart.",flush=True)


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--mode",choices=("preview","apply"),default="preview")
    try:
        main(parser.parse_args().mode)
    except SafeFailure as e:
        print(f"ERROR: {e}",file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        # Deliberately do not print file content or credentials in public Actions logs.
        print(f"ERROR: {type(e).__name__}; import rejected or pending verification",file=sys.stderr)
        sys.exit(1)
