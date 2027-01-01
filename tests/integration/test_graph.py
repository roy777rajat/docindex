"""graph-service, rebuild and deletes against mocked AWS and a recording Neo4j driver (Cypher itself is checked on the live server)."""
import json
import sys
from pathlib import Path

import boto3
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

ROOT = Path(__file__).resolve().parents[2]
for p in ("services/graph-service", "scripts"):
    sys.path.insert(0, str(ROOT / p))

import backfill_owner_index as bf  # noqa: E402
import cleandocs_admin as adm  # noqa: E402
import graph_admin as ga  # noqa: E402
from cleandocs_shared.audit import AuditWriter  # noqa: E402
from cleandocs_shared.config import Settings  # noqa: E402
from cleandocs_shared.graph_store import GraphStore  # noqa: E402
from cleandocs_shared.pipeline import StageDeps  # noqa: E402
from cleandocs_shared.registry import Registry  # noqa: E402
from graph_service import main as graph  # noqa: E402

AUTH = {"Authorization": "Bearer s3cret"}
TEXT = ["Policy P-998877 of Dr. Meera Rao (meera@rao.example), PAN ABCDE1234F, premium Rs 4,500.",
        "Issued by HDFC  BANK Ltd on 2025-01-31. Payee Meera Rao Bank transfer. Rajat Kumar Ltd."]
ENRICHED = {"organizations": ["HDFC Bank Ltd", "Meera Rao Bank", "Ghost Insurance Ltd", "Rajat Kumar Ltd"], "people": ["Meera Rao", "Rajat Kumar"],
            "title": "Policy of Meera Rao", "tags": ["meera-rao"], "description": "Policy for Meera Rao"}
SECRETS = ["meera", "rao", "rajat", "abcde1234f", "998877", "4,500", "2025-01-31", "bob", "policy.pdf", "issued by", "s3://"]


class FakeDriver:
    """Records every statement with its parameters; `rows` answers reads."""
    def __init__(self, rows=(), fail=False):
        self.calls, self.rows, self.fail = [], list(rows), fail

    def session(self, database):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def run(self, q, **p):
        if self.fail:
            raise OSError("cannot resolve host secret-host")
        self.calls.append((q, p))
        return self

    def consume(self):
        return None

    def __iter__(self):
        return iter([type("R", (), {"data": lambda self, r=r: r})() for r in self.rows])

    def execute_write(self, fn):
        return fn(self)

    execute_read = execute_write


@pytest.fixture
def env(aws_env):
    reg = Registry(aws_env["registry_table"])
    reg.create_ingestion(ingestion_id="ing_1", trace_id="t", owner="bob")
    reg.create_document(document_id="d1", ingestion_id="ing_1", original_filename="policy.pdf", extension="pdf", size_bytes=1, owner="bob",
                        checksum_sha256="a" * 64, s3_uri_original="s3://b/x", parent_document_id="zip1", archive_entry_path="meera/policy.pdf")
    reg.update_document("d1", doc_type="insurance", language="en", file_kind="pdf", status="COMPLETED", title="Policy of Meera Rao", tags=["meera-rao"])
    reg.add_member(ingestion_id="ing_1", document_id="d1")

    def put(name, data):
        aws_env["s3"].put_object(Bucket=aws_env["bucket"], Key=f"processed/documents/d1/{name}", Body=json.dumps({"data": data}).encode())

    put("chunks/chunks.json", {"chunks": [{"chunk_id": f"c{i}", "index": i, "text": t, "page_start": i + 1, "page_end": i + 1, "section": "Meera Rao"}
                                          for i, t in enumerate(TEXT)]})
    put("metadata/enrichment.json", ENRICHED)

    def make(driver=None, **settings):
        st = Settings(service_name="graph-service", service_version="0.2.0", s3_bucket=aws_env["bucket"], service_auth_secret=SecretStr("s3cret"),
                      **{"neo4j_uri": "neo4j+s://x", "neo4j_password": "p", "graph_hash_key": "k" * 40, **settings})
        d = StageDeps(settings=st, s3=aws_env["s3"], registry=reg, audit=AuditWriter(aws_env["trail_table"], "graph-service", "0.2.0"),
                      graph=GraphStore(driver) if driver else None)
        return TestClient(graph.create_app(st, d), raise_server_exceptions=False), d

    return {"make": make, "reg": reg, "aws": aws_env, "put": put}


def post(c):
    return c.post("/api/v1/process", headers=AUTH, json={"context": {"document_id": "d1", "trace_id": "t"}})


def test_document_is_linked_and_no_personal_data_is_sent(env):
    drv = FakeDriver()
    r = post(env["make"](drv)[0]).json()
    assert r["status"] == "COMPLETED" and r["result"]["organizations"] == 1 and r["result"]["organizations_withheld"] == 2 and r["result"]["organizations_not_found"] == 1
    sent = json.dumps([p for _q, p in drv.calls]).lower()
    for s in SECRETS:
        assert s not in sent, s
    params = drv.calls[-1][1]
    assert params["organizations"][0]["name"] == "HDFC Bank Ltd" and params["organizations"][0]["chunk_keys"] == ["d1/c1"]   # only where it occurs
    assert params["parent_document_id"] == "zip1" and params["doc_type"] == "insurance" and len(params["chunks"]) == 2
    d = env["reg"].get_document("d1")
    assert d["graph_status"] == "COMPLETED" and d["status"] == "COMPLETED" and d["graph_organization_count"] == 1


def test_without_a_people_list_no_organisation_leaves_aws(env):
    env["put"]("metadata/enrichment.json", {"organizations": ["HDFC Bank Ltd"], "people": None})
    drv = FakeDriver()
    r = post(env["make"](drv)[0]).json()
    assert r["status"] == "COMPLETED" and r["result"]["privacy_screened"] == 0 and drv.calls[-1][1]["organizations"] == []


def test_not_configured_is_skipped_and_neo4j_down_never_touches_the_document(env):
    r = post(env["make"](neo4j_uri="")[0])
    assert r.status_code == 200 and r.json()["status"] == "SKIPPED" and env["reg"].get_document("d1")["graph_status"] == "NOT_CONFIGURED"
    r = post(env["make"](FakeDriver(fail=True))[0])
    assert r.status_code == 409 and r.json()["error_code"] == "GRAPH_UNAVAILABLE" and "secret-host" not in r.text   # 409: the workflow moves on at once
    d = env["reg"].get_document("d1")
    assert d["graph_status"] == "FAILED" and d["status"] == "COMPLETED"
    assert post(env["make"](FakeDriver(), graph_hash_key="short")[0]).json()["error_code"] == "GRAPH_HASH_KEY_MISSING"


def test_expand_needs_the_secret_and_returns_related_chunks(env):
    drv = FakeDriver(rows=[{"document_id": "d2", "chunk_id": "c9", "shared_organizations": ["HDFC Bank Ltd"]}])
    c, _ = env["make"](drv)
    body = {"seeds": [{"document_id": "d1", "chunk_id": "c1"}]}
    assert c.post("/api/v1/graph/expand", json=body).status_code == 401
    assert c.post("/api/v1/graph/expand", headers=AUTH, json=body).json()["related"][0]["document_id"] == "d2"
    assert drv.calls[-1][1] == {"seeds": ["d1/c1"], "seed_documents": ["d1"], "limit": 10}
    assert c.post("/api/v1/graph/expand", headers=AUTH, json={"seeds": []}).status_code == 422


def test_rebuild_uses_the_same_filter(env):
    drv = FakeDriver()
    _c, deps = env["make"](drv)
    assert ga.targets(adm.all_documents(env["aws"]["registry_table"])) == ["d1"]
    assert ga.rebuild(deps, ["d1", "missing"]) == (1, 1, 0)
    assert "meera" not in json.dumps([p for _q, p in drv.calls]).lower()


def test_admin_delete_removes_the_graph_first_or_refuses(env):
    aws = env["aws"]
    cfg = {"bucket": aws["bucket"], "registry": aws["registry_table"].name, "trail": aws["trail_table"].name}
    ddb = boto3.resource("dynamodb", region_name="eu-west-1")
    env["reg"].update_document("d1", graph_status="COMPLETED")
    with pytest.raises(SystemExit, match="Nothing was deleted"):
        adm.delete_documents(aws["s3"], ddb, cfg, ["d1"], False)
    broken = GraphStore(FakeDriver(fail=True))
    with pytest.raises(OSError):
        adm.delete_documents(aws["s3"], ddb, cfg, ["d1"], False, broken)
    assert env["reg"].get_document("d1")                       # still there after both
    drv = FakeDriver()
    assert adm.delete_documents(aws["s3"], ddb, cfg, ["d1"], False, GraphStore(drv)) == 1
    assert drv.calls[0][1] == {"ids": ["d1"]} and env["reg"].get_document("d1") is None


def test_backfill_gives_old_rows_their_keys_once(env):
    t = env["aws"]["registry_table"]
    t.update_item(Key={"PK": "DOC#d1", "SK": "META"}, UpdateExpression="REMOVE GSI1PK, GSI1SK")
    assert adm.owner_documents(t, "bob") == {}
    assert bf.backfill(t, False) == 1 and adm.owner_documents(t, "bob") == {}
    assert bf.backfill(t, True) == 1 and list(adm.owner_documents(t, "bob")) == ["d1"]
    assert bf.backfill(t, True) == 0


def test_a_name_split_by_ocr_links_to_the_same_name_in_another_order(env):
    """Seen live: a watermarked scan, and the model wrote the name in a different order than the other document."""
    env["put"]("metadata/enrichment.json", {"organizations": ["university of technology, west bengal", "west bengal university of technology"], "people": ["Rajat Kumar"]})
    env["put"]("chunks/chunks.json", {"chunks": [{"chunk_id": "c0", "index": 0, "text": "Utech\nWEST BENGAL\nOf\nUNIVERSITY OF TECHNOLOGY\nRAJAT KUMAR"}]})
    drv = FakeDriver()
    r = post(env["make"](drv)[0]).json()
    orgs = drv.calls[-1][1]["organizations"]
    assert r["result"]["organizations"] == 1 and orgs[0]["kind"] == "university" and orgs[0]["norm"] == "bengal technology university west" and orgs[0]["chunk_keys"] == ["d1/c0"]
    assert "kumar" not in json.dumps([p for _q, p in drv.calls]).lower()


def test_family_members_are_linked_by_code_and_name_and_strangers_never(env):
    from cleandocs_shared.people import FamilyRegister
    env["reg"].put_family(FamilyRegister(people=[{"code": "P1", "name": "Meera Rao", "role": "self"}, {"code": "P2", "name": "Anil Rao", "role": "spouse"}]))
    env["reg"].update_document("d1", doc_subtype="policy", doc_date="2025-01-31")
    env["put"]("metadata/enrichment.json", {**ENRICHED, "subjects": ["Meera Rao"]})
    drv = FakeDriver()
    r = post(env["make"](drv)[0]).json()
    p = drv.calls[-1][1]
    assert r["result"]["people"] == 1 and r["result"]["about"] == 1
    assert p["people"] == [{"code": "P1", "name": "Meera Rao", "role": "self", "about_role": "member", "chunk_keys": ["d1/c0", "d1/c1"]}]
    assert p["doc_subtype"] == "policy" and p["year"] == 2025 and p["organizations"][0]["kind"] == "bank"
    sent = json.dumps([x for _q, x in drv.calls]).lower()
    for secret in ("rajat", "abcde1234f", "998877", "4,500", "2025-01-31", "example", "policy.pdf", "bob"):
        assert secret not in sent, secret


def test_short_names_and_kinds_join_across_documents(env):
    env["put"]("metadata/enrichment.json", {"organizations": ["TCS", "Tata Consultancy Services Ltd"], "people": []})
    env["put"]("chunks/chunks.json", {"chunks": [{"chunk_id": "c0", "index": 0, "text": "TCS - Kolkata"}, {"chunk_id": "c1", "index": 1, "text": "Tata Consultancy Services Ltd."}]})
    drv = FakeDriver()
    post(env["make"](drv)[0])
    o = drv.calls[-1][1]["organizations"]
    assert len(o) == 1 and o[0]["name"] == "Tata Consultancy Services" and o[0]["kind"] == "company" and o[0]["chunk_keys"] == ["d1/c0", "d1/c1"]
