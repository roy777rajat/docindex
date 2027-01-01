"""Family register: who and what the document graph may link to. You edit secrets/family.json; this loads it into DynamoDB.

  python scripts\\family_register.py init     create secrets/family.json from the example (never overwrites)
  python scripts\\family_register.py check    validate the file, change nothing
  python scripts\\family_register.py load     validate and store it (replaces the stored register)
  python scripts\\family_register.py show     what is stored now: codes, roles and counts, no names
  python scripts\\family_register.py review   documents that name somebody who is not on the register
Simplest way to run it:  .\\scripts\\cleandocs.ps1 family-init | family-check | family-load | family-show | family-review
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT / "scripts", ROOT / "shared"):
    sys.path.insert(0, str(p))

from cleandocs_shared.people import FamilyRegister  # noqa: E402

FILE = ROOT / "secrets" / "family.json"


def read(path: Path = FILE) -> FamilyRegister:
    from pydantic import ValidationError

    if not path.exists():
        raise SystemExit("secrets\\family.json does not exist; run family-init first")
    try:
        reg = FamilyRegister.model_validate(json.loads(path.read_text(encoding="utf-8-sig")))
    except json.JSONDecodeError as exc:
        raise SystemExit(f"family.json is not valid JSON: line {exc.lineno}, column {exc.colno}: {exc.msg}")
    except ValidationError as exc:
        raise SystemExit("family.json has problems:\n  " + "\n  ".join(f"{'.'.join(map(str, e['loc'])) or 'file'}: {e['msg']}" for e in exc.errors()))
    if any("Example" in m.name for m in reg.people):
        raise SystemExit("family.json still contains the example names; replace them first")
    return reg


def summary(reg: FamilyRegister) -> str:
    return "\n".join([*(f"  {m.code}  {m.role:<12} {len(m.spellings())} spelling(s)" for m in reg.people),
                      *(f"  {a.code}  {a.kind:<12} {len(a.recognise_by)} number(s) to recognise it by" for a in reg.assets)]) or "  empty"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--region", default="eu-west-1")
    ap.add_argument("cmd", choices=["init", "check", "load", "show", "review"])
    a = ap.parse_args()
    if a.cmd == "init":
        if FILE.exists():
            raise SystemExit("secrets\\family.json already exists; nothing changed")
        FILE.parent.mkdir(exist_ok=True)
        shutil.copyfile(ROOT / "scripts" / "family.example.json", FILE)
        print("created secrets\\family.json; replace the example entries with your family")
        return 0
    if a.cmd == "check":
        print("family.json is valid:\n" + summary(read()))
        return 0

    import boto3

    import _cfg
    from cleandocs_shared.registry import Registry

    table = boto3.Session(region_name=a.region).resource("dynamodb").Table(_cfg.load(a.region)["registry"])
    reg = Registry(table)
    if a.cmd == "load":
        family = read()
        reg.put_family(family)
        print("stored:\n" + summary(family) + "\nDocuments already processed: run graph-rebuild -Apply to link them")
    elif a.cmd == "show":
        stored = reg.get_family()
        print("stored register:\n" + summary(stored) if stored else "no register is stored yet; run family-load")
    else:
        from cleandocs_admin import all_documents
        rows = [v for v in all_documents(table).values() if v.get("people_unmatched")]
        for v in rows:
            print(f"  {v['document_id']}  {v.get('doc_type', '?'):<18} {v['original_filename']}: {', '.join(v['people_unmatched'])}")
        print(f"{len(rows)} document(s) are about somebody who is not on the register. Add the spelling or the person to family.json if it is family.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
