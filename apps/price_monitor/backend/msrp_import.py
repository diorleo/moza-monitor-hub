"""Validate existing SKU MSRP changes without modifying historical observations."""
import csv
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import io
import json
import re
import zipfile

if __package__:
    from . import backup
else:
    import backup

MAX_IMPORT_ROWS = 1000
MAX_IMPORT_BYTES = 48 * 1024
HEADERS = {"code", "name", "msrp"}
CURRENCY = re.compile(r"\$?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d{1,2})?")

def parse_msrp(text):
    """Strict CSV/TSV, with one unambiguous repair for unquoted USD thousands."""
    if not isinstance(text,str) or not text.strip() or len(text.encode()) > MAX_IMPORT_BYTES:
        raise ValueError("Empty or oversized import")
    text = text.lstrip("\ufeff")
    delimiter = "\t" if "\t" in text.splitlines()[0] else ","
    rows = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
    headers = [h.strip().lower() for h in next(rows)]
    if len(headers) != len(set(headers)) or not HEADERS.issubset(headers) or not set(headers) <= HEADERS | {"catalog"}:
        raise ValueError("Required headers: code,name,msrp; catalog is optional")
    output = {}
    repaired = 0
    for row in rows:
        if not any(x.strip() for x in row):
            continue
        if len(row) > len(headers) and delimiter == "," and headers[-1] == "msrp":
            # Only merge extra columns at the last MSRP field, and require an
            # actual thousands-grouped currency (never swallow arbitrary text).
            candidate = ",".join(row[len(headers)-1:]).strip()
            if "," in candidate and CURRENCY.fullmatch(candidate):
                row = row[:len(headers)-1] + [candidate]
                repaired += 1
        if len(row) != len(headers):
            raise ValueError(f"Invalid column count at row {rows.line_num}")
        d = dict(zip(headers,(v.strip() for v in row)))
        code, amount = d["code"].upper(), d["msrp"]
        if not code or not d["name"] or code in output or not CURRENCY.fullmatch(amount):
            raise ValueError(f"Invalid SKU, duplicate SKU, name or USD MSRP at row {rows.line_num}")
        price = Decimal(amount.replace("$","").replace(",",""))
        if not 0 < price <= Decimal("1000000"):
            raise ValueError(f"MSRP out of range at row {rows.line_num}")
        output[code] = price
        if len(output) > MAX_IMPORT_ROWS:
            raise ValueError("Too many products")
    if not output:
        raise ValueError("No valid product rows")
    return output, repaired

def compare(products, proposed):
    index = {}
    for p in products:
        key = p["code"].strip().upper()
        if key in index:
            raise ValueError("Ambiguous existing SKU")
        index[key] = p
    if set(proposed) - set(index):
        raise ValueError("Unknown SKU; existing-product-only import was not applied")
    changes = {index[k]["code"]: float(price) for k,price in proposed.items()
               if Decimal(str(index[k]["msrp"])) != price}
    return changes

def prepare_archive(raw, text):
    """Rewrite the catalog member and its checksum only; preserve all snapshots."""
    proposed, repaired = parse_msrp(text)
    original = backup._validated_archive(io.BytesIO(raw))
    old_manifest, old_data, old_snapshots, latest, observed = original
    changes = compare(old_data["products.json"], proposed)
    stats = {"matched":len(proposed), "updated":len(changes),
             "unchanged":len(proposed)-len(changes), "repaired":repaired}
    if not changes:
        return raw, stats
    products = [dict(p) for p in old_data["products.json"]]
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    for p in products:
        if p["code"] in changes:
            p.update(msrp=changes[p["code"]], updated_at=stamp)
    def encode(v):
        return json.dumps(v,ensure_ascii=False,separators=(",",":")).encode()
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        members = {name:z.read(name) for name in z.namelist() if name!="manifest.json"}
    members["products.json"] = encode(products)
    manifest = dict(old_manifest, sha256={k:hashlib.sha256(v).hexdigest() for k,v in members.items()})
    out = io.BytesIO()
    with zipfile.ZipFile(out,"w",zipfile.ZIP_DEFLATED) as z:
        for name,data in members.items():
            z.writestr(name,data)
        z.writestr("manifest.json",encode(manifest))
    result = out.getvalue()
    _, new_data, snapshots, new_latest, new_observed = backup._validated_archive(io.BytesIO(result))
    if snapshots != old_snapshots or new_latest != latest or new_observed != observed or any(
            new_data[k]!=v for k,v in old_data.items() if k!="products.json"):
        raise ValueError("Historical observations changed; import rejected")
    return result, stats
