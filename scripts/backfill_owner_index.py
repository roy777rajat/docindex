"""One-time: give documents created before phase 10C their owner-index keys. Dry run unless you add --apply. Safe to repeat.

  uv run --python 3.12 --with "boto3>=1.40" python scripts\\backfill_owner_index.py [--apply]
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import boto3

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import _cfg  # noqa: E402
from cleandocs_admin import all_documents  # noqa: E402


def backfill(table, apply: bool) -> int:
    n = 0
    for d, v in sorted(all_documents(table).items()):
        keys = {"GSI1PK": f"OWNER#{v.get('owner') or 'ADMIN'}", "GSI1SK": f"{v.get('uploaded_at') or v['created_at']}#{d}"}
        if all(v.get(k) == x for k, x in keys.items()):
            continue
        n += 1
        print(f"  {d}  {keys['GSI1PK']}")
        if apply:
            table.update_item(Key={"PK": v["PK"], "SK": v["SK"]}, UpdateExpression="SET GSI1PK = :p, GSI1SK = :s",
                              ConditionExpression="attribute_exists(PK)", ExpressionAttributeValues={":p": keys["GSI1PK"], ":s": keys["GSI1SK"]})
    print(f"{n} document(s) {'updated' if apply else 'need the keys (dry run, add --apply)'}")
    return n


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--region", default="eu-west-1")
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    backfill(boto3.Session(region_name=a.region).resource("dynamodb").Table(_cfg.load(a.region)["registry"]), a.apply)
