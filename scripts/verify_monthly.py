"""Monthly catalog gate: reject catalog drift, unverified changes and stale checks."""
import argparse
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import subprocess
import time

import requests
from apps.competitor_monitor.scripts.update_prices import catalog_index
from apps.competitor_monitor.scripts.verify_snapshot import verify_snapshot

PATH = "apps/competitor_monitor/data/prices.js"
URL = "https://moza-monitor-hub.onrender.com/competitor/data/prices.js"


def validate(before, after):
    old, new = catalog_index(before), catalog_index(after)
    report = verify_snapshot(after)
    if set(old) != set(new) or not report["verified_products"]:
        raise ValueError("Catalog identities changed or zero verified prices")
    if report["age_days"] is None or not -0.01 <= report["age_days"] <= 1:
        raise ValueError("Price verification timestamp is not current")
    verified = {(r["brand"],r["category"],r["name"]) for r in report["last_check"]["products"] if r["status"] == "verified"}
    for key in old:
        if old[key]["price"] != new[key]["price"] and key not in verified:
            raise ValueError("Unverified price change")
        if {k:v for k,v in old[key].items() if k != "price"} != {k:v for k,v in new[key].items() if k != "price"}:
            raise ValueError("Non-price catalog metadata changed")
    return report


def main(online):
    raw=Path(PATH).read_bytes()
    if online:
        for _ in range(24):
            try:
                r=requests.get(URL,timeout=(10,25),allow_redirects=False)
                if r.status_code == 200 and hashlib.sha256(r.content).digest() == hashlib.sha256(raw).digest():
                    print("Published competitor snapshot matches exactly.")
                    return
            except requests.RequestException:
                pass
            time.sleep(15)
        raise SystemExit("Public deployment not yet verified; inspect Render.")
    before=subprocess.check_output(["git","show","HEAD:"+PATH]).decode()
    report=validate(before,raw.decode())
    print(f"Verified {report['verified_products']}/{report['total_products']} public prices; {report['conflicts']} conflicts retained without unverified changes.")


if __name__ == "__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--online",action="store_true")
    main(parser.parse_args().online)
