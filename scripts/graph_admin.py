"""Neo4j graph tool for your PC. Uses your AWS admin credentials and secrets/neo4j.env (or NEO4J_* / GRAPH_HASH_KEY variables).

  python scripts\\graph_admin.py status             what is in the graph, and how many documents the registry says should be there
  python scripts\\graph_admin.py rebuild            dry run: which documents would be written
  python scripts\\graph_admin.py rebuild --apply    write every processed document again from S3 (repeatable; no model calls, no OCR)
  python scripts\\graph_admin.py rebuild --apply --fresh   empty the graph first (use after a lost database or a new GRAPH_HASH_KEY)
Simplest way to run it:  .\\scripts\\cleandocs.ps1 graph-status | graph-rebuild
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import boto3

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT / "scripts", ROOT / "shared", ROOT / "services" / "graph-service"):
    sys.path.insert(0, str(p))

import _cfg  # noqa: E402
from cleandocs_shared.graph_store import load_admin_env, open_admin_store  # noqa: E402


def targets(docs: dict[str, dict]) -> list[str]:
    """Real files that reached the index. ZIP containers appear in the graph through their children."""
    return sorted(d for d, v in docs.items() if v.get("status") in ("COMPLETED", "PARTIAL") and v.get("file_kind") != "zip")


def rebuild(deps, ids: list[str]) -> tuple[int, int, int]:
    """Runs the service's own code, so the privacy filter and the audit trail are exactly the same. -> (ok, failed, unscreened)"""
    from cleandocs_shared.models import ProcessRequest, TraceContext
    from graph_service.logic import run

    ok = failed = unscreened = 0
    for d in ids:
        try:
            r = run(deps, ProcessRequest(context=TraceContext(document_id=d, trace_id="graph-rebuild"))).result
            ok += 1
            unscreened += not r.get("privacy_screened")
            print(f"  {d}  chunks {r['chunks']}, people {r['people']}, organisations {r['organizations']}, withheld {r['organizations_withheld']}, not found in text {r['organizations_not_found']}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  {d}  FAILED {getattr(exc, 'code', type(exc).__name__)}")
    return ok, failed, unscreened


def main() -> int:
    from cleandocs_admin import all_documents

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--region", default="eu-west-1")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    r = sub.add_parser("rebuild")
    r.add_argument("--apply", action="store_true")
    r.add_argument("--fresh", action="store_true")
    a = ap.parse_args()

    store = open_admin_store(ROOT)
    if store is None:
        raise SystemExit("Neo4j is not set up here: create secrets\\neo4j.env (docs/graph.md)")
    cfg, sess = _cfg.load(a.region), boto3.Session(region_name=a.region)
    reg_table = sess.resource("dynamodb").Table(cfg["registry"])
    ids = targets(all_documents(reg_table))
    print(f"graph now: {store.counts()}   registry: {len(ids)} indexed file(s)")
    if a.cmd == "status":
        return 0
    if not a.apply:
        print("DRY RUN. Would write:\n  " + "\n  ".join(ids or ["nothing"]) + "\nAdd --apply to do it.")
        return 0

    from cleandocs_shared.audit import AuditWriter
    from cleandocs_shared.config import Settings
    from cleandocs_shared.pipeline import StageDeps
    from cleandocs_shared.registry import Registry
    from graph_service import VERSION

    e = load_admin_env(ROOT)
    st = Settings(service_name="graph-service", service_version=VERSION, aws_region=a.region, s3_bucket=cfg["bucket"],
                  neo4j_uri=e["NEO4J_URI"], neo4j_username=e.get("NEO4J_USERNAME", "neo4j"), neo4j_database=e.get("NEO4J_DATABASE", "neo4j"),
                  neo4j_password=e["NEO4J_PASSWORD"], graph_hash_key=e.get("GRAPH_HASH_KEY", ""))
    if len(e.get("GRAPH_HASH_KEY", "")) < 32:
        raise SystemExit("GRAPH_HASH_KEY is missing or shorter than 32 characters; use the same value as on Render")
    deps = StageDeps(settings=st, s3=sess.client("s3"), registry=Registry(reg_table), graph=store,
                     audit=AuditWriter(sess.resource("dynamodb").Table(cfg["trail"]), "graph-service", VERSION))
    if a.fresh:
        store.delete_all()
        print("graph emptied")
    ok, failed, unscreened = rebuild(deps, ids)
    print(f"written {ok}, failed {failed}. graph now: {store.counts()}")
    if unscreened:
        print(f"{unscreened} document(s) were enriched before organisations were collected, so they are in the graph without links. "
              "Delete and upload them again to link them.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
