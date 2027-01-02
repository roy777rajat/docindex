"""Operations console: stage states from real-shaped history, and uploads, stop, restart, pause and delete against mocked AWS."""
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import boto3
import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "console"))
sys.path.insert(0, str(ROOT / "scripts"))

import pipeline as pl  # noqa: E402
import server as sv  # noqa: E402
from cleandocs_shared.audit import AuditWriter  # noqa: E402
from cleandocs_shared.models import TraceContext  # noqa: E402
from cleandocs_shared.registry import Registry  # noqa: E402

ING, DOC, DOC2, ZIP = "ing_" + "1" * 32, "doc_" + "a" * 32, "doc_" + "b" * 32, "doc_" + "c" * 32
FILE_ARN = "arn:aws:states:eu-west-1:123456789012:execution:cleandocs-file:"
ING_ARN = f"arn:aws:states:eu-west-1:123456789012:execution:cleandocs-ingestion:{ING}"


def history(*steps):
    """Steps: 'Name' (fine), 'Name!' (failed, then left), 'Name~' (failed once, then fine), 'Name?' (still running)."""
    t, ev = datetime(2027, 1, 1, tzinfo=timezone.utc), [{"type": "ExecutionStarted", "timestamp": datetime(2027, 1, 1, tzinfo=timezone.utc)}]

    def add(kind, **k):
        nonlocal t
        t += timedelta(milliseconds=200)
        ev.append({"type": kind, "timestamp": t, **k})

    for s in steps:
        name, flag = s.rstrip("!~?"), s[-1]
        add("TaskStateEntered", stateEnteredEventDetails={"name": name})
        add("TaskScheduled")
        add("TaskStarted")
        if flag == "?":
            continue
        if flag in "!~":
            add("TaskFailed", taskFailedEventDetails={"error": "States.Http.StatusCode.503"})
        if flag == "~":
            add("TaskScheduled")
        if flag != "!":
            add("TaskSucceeded")
        add("TaskStateExited", stateExitedEventDetails={"name": name})
    return ev


def by_key(stages):
    return {s["key"]: s for s in stages}


def test_every_state_of_a_file_stage_is_told_apart():
    s = by_key(pl.file_stages(history("ValidationReady", "Validation", "NormalizationReady", "Normalization~", "CleaningReady", "Cleaning?"), "RUNNING", {}))
    assert [s[k]["status"] for k in ("validation", "normalization", "cleaning", "duplicate")] == ["COMPLETED", "COMPLETED", "RUNNING", "PENDING"]
    assert s["normalization"]["retries"] == 1
    assert by_key(pl.file_stages(history("ValidationReady?"), "RUNNING", {}))["validation"]["status"] == "WAKING"
    assert by_key(pl.file_stages(history("ValidationReady", "Validation?"), "ABORTED", {}))["validation"]["status"] == "STOPPED"
    f = by_key(pl.file_stages(history("ValidationReady", "Validation", "GraphReady", "Graph!"), "SUCCEEDED", {"graph": {"status": "FAILED", "error_code": "GRAPH_UNAVAILABLE"}}))
    assert f["graph"]["status"] == "FAILED" and f["graph"]["error"] == "GRAPH_UNAVAILABLE" and f["graph"]["soft"] and f["cleaning"]["status"] == "NOT_RUN"
    assert by_key(pl.file_stages(history("ValidationReady", "Validation"), "SUCCEEDED", {"validation": {"status": "SKIPPED"}}))["validation"]["status"] == "SKIPPED"
    assert {x["status"] for x in pl.file_stages([], None, {}, "PAUSED")} == {"PAUSED"}


def test_run_circles_follow_indexing_until_it_is_really_finished():
    base = ("ValidationReady", "Validation", "ArchiveReady", "Archive", "ManifestReady", "Manifest")
    files = [{"status": "COMPLETED"}, {"status": "RUNNING"}]
    s = by_key(pl.run_stages(history(*base), "RUNNING", {}, files, True))
    assert s["files"]["status"] == "RUNNING" and s["files"]["done"] == 1 and s["vector-indexing"]["status"] == "PENDING"
    idx = (*base, "VectorIndexingReady", "IndexStart~", "IndexPoll")
    assert by_key(pl.run_stages(history(*idx), "RUNNING", {}, [], True))["vector-indexing"]["status"] == "RUNNING"
    done = by_key(pl.run_stages(history(*idx, "ReconcileAfterIndex", "ReconciliationReady", "Reconcile", "RollUpReady", "RollUp"), "SUCCEEDED", {}, files[:1], True))
    assert done["vector-indexing"]["status"] == done["reconciliation"]["status"] == "COMPLETED" and done["vector-indexing"]["retries"] == 1
    assert by_key(pl.run_stages(history("ValidationReady", "Validation", "ManifestReady", "Manifest"), "RUNNING", {}, files, False))["archive"]["status"] == "NOT_RUN"


class Sfn:
    """Just enough Step Functions: status and history per ARN."""
    def __init__(self):
        self.ex, self.started, self.stopped = {}, [], []

    def _get(self, arn):
        if arn not in self.ex:
            raise ClientError({"Error": {"Code": "ExecutionDoesNotExist"}}, "DescribeExecution")
        return self.ex[arn]

    def describe_execution(self, executionArn):
        return {"status": self._get(executionArn)[0], "input": '{"ingestion_id": "x"}'}

    def get_execution_history(self, executionArn, **_k):
        return {"events": self._get(executionArn)[1]}

    def stop_execution(self, executionArn, **_k):
        self.stopped.append(executionArn)
        self.ex[executionArn] = ("ABORTED", self._get(executionArn)[1])

    def start_execution(self, stateMachineArn, name, input):  # noqa: A002
        self.started.append(name)
        return {"executionArn": stateMachineArn.replace("stateMachine", "execution") + ":" + name}

    def describe_state_machine(self, **_k):
        return {"status": "ACTIVE"}

    def list_state_machines(self):
        return {"stateMachines": [{"name": "cleandocs-file", "stateMachineArn": "f"}]}

    def list_executions(self, **_k):
        return {"executions": [{"executionArn": a} for a, (s, _e) in self.ex.items() if s == "RUNNING"]}


class Lam:
    def __init__(self):
        self.limit, self.nudges, self.on_nudge = None, 0, None

    def get_function_concurrency(self, **_k):
        return {} if self.limit is None else {"ReservedConcurrentExecutions": self.limit}

    def put_function_concurrency(self, ReservedConcurrentExecutions, **_k):  # noqa: N803
        self.limit = ReservedConcurrentExecutions

    def delete_function_concurrency(self, **_k):
        self.limit = None

    def invoke(self, **_k):
        self.nudges += 1
        if self.on_nudge:
            self.on_nudge()


class Resp:
    def __init__(self, code=200, body=None):
        self.status_code, self._b, self.headers = code, body or {}, {"content-type": "application/json"}

    def json(self):
        return self._b


class Http:
    """The Render services: health always fine, uploads scripted."""
    def __init__(self):
        self.calls, self.uploads = [], [Resp(503), Resp(201, {"ingestion_id": ING})]

    def get(self, url):
        return Resp()

    def request(self, method, url, **kw):
        path = url.split(".com", 1)[1]
        self.calls.append((method, path, kw))
        if path == "/api/v1/uploads":
            return self.uploads.pop(0)
        if path.endswith("/index/poll"):
            return Resp(200, {"state": "COMPLETE"})
        if path == "/api/v1/process":
            return Resp(200, {"result": {"complete": True}})
        return Resp(404) if path.endswith("0" * 32) else Resp(200, {"status": "COMPLETED"})


@pytest.fixture
def env(aws_env, monkeypatch):
    monkeypatch.setattr(sv.time, "sleep", lambda _s: None)
    sqs = boto3.client("sqs", region_name="eu-west-1")
    for q in ("cleandocs-file-queue", "cleandocs-file-dlq"):
        sqs.create_queue(QueueName=q)
    cfg = {"account": "123456789012", "region": "eu-west-1", "bucket": aws_env["bucket"], "registry": "cleandocs-registry", "trail": "document-ingest-trail", "kb_id": "K", "ds_id": "D"}
    con = sv.Console(cfg=cfg, session=boto3.Session(region_name="eu-west-1"), secret="s3cret", http=Http(), graph=type("G", (), {
        "counts": lambda s: {"documents": 0, "people": 0}, "deleted": [], "delete_documents": lambda s, ids: s.deleted.extend(ids), "document_view": lambda s, i: {"about": ["Mina"]}})())
    con.sfn, con.lam = Sfn(), Lam()
    monkeypatch.setattr(con, "aws_checks", lambda: [("S3 bucket", lambda: (True, "reachable"))])
    monkeypatch.setattr(sv.clean_all, "sync_kb", lambda *a: ("COMPLETE", {"numberOfDocumentsDeleted": 2}))
    reg = Registry(aws_env["registry_table"])
    reg.create_ingestion(ingestion_id=ING, trace_id="t", owner="bob")
    reg.update_ingestion(ING, workflow_execution_arn=ING_ARN)
    for d, n, parent, role in ((ZIP, "x.zip", None, "ARCHIVE"), (DOC, "a.pdf", ZIP, "FILE"), (DOC2, "b.pdf", ZIP, "FILE")):
        reg.create_document(document_id=d, ingestion_id=ING, original_filename=n, extension="pdf", size_bytes=5, checksum_sha256=d[-1] * 64, s3_uri_original="s3://b/k", parent_document_id=parent)
        reg.add_member(ingestion_id=ING, document_id=d, role=role, original_filename=n)
    con.sfn.ex[ING_ARN] = ("RUNNING", history("ValidationReady", "Validation", "ArchiveReady", "Archive", "ManifestReady", "Manifest"))
    con.sfn.ex[FILE_ARN + DOC + "-a1"] = ("RUNNING", history("ValidationReady", "Validation", "NormalizationReady", "Normalization?"))
    reg.update_document(DOC, workflow_execution_arn=FILE_ARN + DOC + "-a1")
    app = sv.create_app(con, "tok")
    c = TestClient(app, base_url="http://127.0.0.1:8800", headers={"X-Console-Token": "tok"})
    return {"con": con, "c": c, "reg": reg, "aws": aws_env, "sqs": sqs}


def wait(env, job):
    for _ in range(400):
        job = env["c"].get("/api/jobs/" + job["id"]).json()
        if job["state"] != "RUNNING":
            return job
        time.monotonic()
        import threading
        threading.Event().wait(0.02)
    raise AssertionError("job did not end: " + json.dumps(job["log"][-3:]))


def test_only_this_pc_with_the_page_token_can_use_it(env):
    c = env["c"]
    assert "tok" in c.get("/").text and "__TOKEN__" not in c.get("/").text
    assert c.get("/api/recent", headers={"X-Console-Token": "no"}).status_code == 401
    assert c.post("/api/delete-all", json={"phrase": "DELETE ALL"}, headers={"X-Console-Token": ""}).status_code == 401
    assert c.get("/", headers={"host": "evil.example"}).status_code == 403
    assert c.get("/api/runs/../../x").status_code in (404, 422) and c.get("/api/detail/doc_x/graph").status_code == 422


def test_live_run_shows_files_and_recent_list(env):
    r = env["c"].get(f"/api/runs/{ING}").json()
    f = {x["name"]: x for x in r["files"]}
    assert r["status"] == "RUNNING" and r["name"] == "x.zip" and f["a.pdf"]["status"] == "RUNNING" and f["b.pdf"]["status"] == "QUEUED"
    assert by_key(f["a.pdf"]["stages"])["normalization"]["status"] == "RUNNING" and by_key(r["stages"])["files"]["status"] == "RUNNING"
    top = env["c"].get("/api/recent").json()
    assert top["runs"][0]["name"] == "x.zip" and len(top["runs"][0]["files"]) == 2


def test_upload_wakes_everything_retries_with_the_same_key_and_refuses_bad_types(env):
    bad = env["c"].post("/api/upload", files=[("files", ("x.exe", b"1"))], data={"owner": "bob"})
    assert bad.status_code == 422 and "not supported" in bad.json()["detail"]
    j = wait(env, env["c"].post("/api/upload", files=[("files", ("a.pdf", b"%PDF"))], data={"owner": "bob"}).json())
    assert j["state"] == "COMPLETED" and j["data"]["files"][0]["ingestion"] == ING
    ups = [k for m, p, k in env["con"].http.calls if p == "/api/v1/uploads"]
    assert len(ups) == 2 and ups[0]["headers"]["Idempotency-Key"] == ups[1]["headers"]["Idempotency-Key"]
    assert all(i["state"] == "COMPLETED" for i in env["con"].health["items"])


def test_pause_shows_waiting_files_as_paused_and_resume_starts_the_dispatcher(env):
    env["c"].post("/api/pause")
    assert env["con"].lam.limit == 0
    r = env["c"].get(f"/api/runs/{ING}").json()
    b = next(f for f in r["files"] if f["name"] == "b.pdf")
    assert b["status"] == "PAUSED" and b["stages"][0]["status"] == "PAUSED" and r["status"] == "RUNNING"    # a.pdf still finishes
    env["c"].post("/api/resume")
    assert env["con"].lam.limit is None and env["con"].lam.nudges == 1


def test_stop_then_restart_runs_only_the_stopped_file(env):
    con, reg = env["con"], env["reg"]
    assert env["c"].post(f"/api/files/{DOC}/stop").json()["status"] == "STOPPED"
    assert con.sfn.stopped == [FILE_ARN + DOC + "-a1"] and reg.get_document(DOC)["error_code"] == "STOPPED_BY_USER"
    assert env["c"].post(f"/api/files/{DOC}/stop").status_code == 409
    for d in (DOC2, ZIP):
        reg.update_document(d, status="COMPLETED")
        reg.update_member(ING, d, status="COMPLETED")
    con.sfn.ex[ING_ARN] = ("SUCCEEDED", con.sfn.ex[ING_ARN][1])
    r = env["c"].get(f"/api/runs/{ING}").json()
    assert r["can_restart"] and next(f for f in r["files"] if f["id"] == DOC)["status"] == "STOPPED"
    con.lam.on_nudge = lambda: reg.update_document(DOC, stage="INDEX_READY")
    j = wait(env, env["c"].post(f"/api/runs/{ING}/restart").json())
    assert j["state"] == "COMPLETED", j["log"]
    msgs = env["sqs"].receive_message(QueueUrl=env["sqs"].get_queue_url(QueueName="cleandocs-file-queue")["QueueUrl"], MaxNumberOfMessages=10)["Messages"]
    assert len(msgs) == 1 and json.loads(msgs[0]["Body"])["attempt"] == 2 and json.loads(msgs[0]["Body"])["document_id"] == DOC
    paths = [p for _m, p, _k in con.http.calls]
    assert f"/api/v1/ingestions/{ING}/index/poll" in paths and paths.count("/api/v1/process") == 2
    assert "error_code" not in reg.get_document(DOC) and reg.get_ingestion(ING)["restarted_at"]


def test_terminate_stops_all_files_and_a_run_stopped_early_starts_again_as_a_whole(env):
    con, reg = env["con"], env["reg"]
    reg._t.update_item(Key={"PK": f"DOC#{DOC}", "SK": "META"}, UpdateExpression="REMOVE workflow_execution_arn")
    assert env["c"].post(f"/api/runs/{ING}/terminate").json()["status"] == "TERMINATED"
    r = env["c"].get(f"/api/runs/{ING}").json()
    assert r["status"] == "TERMINATED" and r["can_restart"] and {f["status"] for f in r["files"]} == {"STOPPED"}
    assert wait(env, env["c"].post(f"/api/runs/{ING}/restart").json())["state"] == "COMPLETED"
    assert con.sfn.started == [ING + "-r2"] and reg.get_document(DOC)["status"] == "PROCESSING"


def test_delete_previews_refuses_while_running_and_then_removes_everywhere(env):
    con, reg = env["con"], env["reg"]
    p = wait(env, env["c"].post("/api/delete", json={"ids": [ZIP]}).json())
    assert p["state"] == "COMPLETED" and p["data"]["documents"] == 3 and reg.get_document(DOC)
    busy = wait(env, env["c"].post("/api/delete", json={"ids": [ZIP], "dry_run": False}).json())
    assert busy["state"] == "FAILED" and "Nothing was deleted" in busy["log"][-1]["text"] and reg.get_document(DOC)
    con.sfn.ex.clear()
    d = wait(env, env["c"].post("/api/delete", json={"ids": [ZIP], "dry_run": False}).json())
    assert d["state"] == "COMPLETED" and reg.get_document(DOC) is None and set(con.graph().deleted) == {DOC, DOC2, ZIP}
    assert env["c"].get("/api/documents").json()["documents"] == []
    assert env["c"].post("/api/delete-all", json={"phrase": "delete all"}).status_code == 422


def test_a_circle_shows_calls_and_result(env):
    aws = env["aws"]
    key = f"processed/documents/{DOC}/chunks/chunks.json"
    aws["s3"].put_object(Bucket=aws["bucket"], Key=key, Body=json.dumps({"summary": {"chunk_count": 1}, "data": {"chunks": [{"index": 0, "page_start": 2, "text": "hello"}]}}).encode())
    for svc in ("chunking-service", "graph-service"):
        with AuditWriter(aws["trail_table"], svc, "0.1.0").execution(TraceContext(document_id=DOC, ingestion_id=ING)) as rec:
            rec.add_metric("chunks", 1)
            rec.set_output(f"s3://{aws['bucket']}/{key}") if svc == "chunking-service" else None
    d = env["c"].get(f"/api/detail/{DOC}/chunking").json()
    assert d["facts"] == {"chunk_count": 1} and d["texts"][0] == {"title": "Chunk 1, page 2", "text": "hello"} and [c["status"] for c in d["calls"]] == ["STARTED", "COMPLETED"]
    assert env["c"].get(f"/api/detail/{DOC}/graph").json()["facts"] == {"about": ["Mina"]}


def test_waiting_file_is_shown_answered_and_cancelled(env):
    from cleandocs_shared import review as rv
    con, reg, c = env["con"], env["reg"], env["c"]

    def waiting(n):
        reg._t.put_item(Item={**rv.review_key(DOC, f"quality-a1-{n}"), "review_id": f"quality-a1-{n}", "document_id": DOC, "ingestion_id": ING, "filename": "a.pdf", "kind": "quality", "stage": "quality",
                              "stage_name": "Quality check", "attempt": 1, "status": "WAITING", "created_at": "2027-01-01T00:00:00.000Z", "expires_at": int(time.time()) + 900, "reasons": ["page 2: 41%"],
                              "token": "tok-secret", "links": {"hash": "x@example.com"}})
        reg.update_document(DOC, review_status="WAITING", review_id=f"quality-a1-{n}")
    waiting(1)
    con.sfn.ex[FILE_ARN + DOC + "-a1"] = ("RUNNING", history("ValidationReady", "Validation", "QualityCheck"))
    con.sfn.send_task_success = lambda taskToken, output: con.sfn.started.append((taskToken, output))
    r, top = c.get(f"/api/runs/{ING}").json(), c.get("/api/recent").json()
    f = next(x for x in r["files"] if x["id"] == DOC)
    assert r["status"] == f["status"] == top["runs"][0]["status"] == "REVIEW" and by_key(f["stages"])["quality"]["status"] == "REVIEW" and f["review"]["reasons"] == ["page 2: 41%"]
    assert "tok-secret" not in json.dumps([r, top]) and "hash" not in json.dumps([r, top])
    assert c.post(f"/api/reviews/{DOC}/quality-a1-1", json={"approve": True}).json()["status"] == "APPROVED" and con.sfn.started == [("tok-secret", '{"approved": true}')]
    assert c.post(f"/api/reviews/{DOC}/quality-a1-1", json={"approve": False}).status_code == 409
    waiting(2)
    c.post(f"/api/files/{DOC}/stop")
    assert rv.get_review(reg._t, DOC, "quality-a1-2")["status"] == "CANCELLED" and "review_status" not in reg.get_document(DOC) and c.get("/api/recent").json()["reviews"] == []


def test_settings_confirm_new_addresses_and_refuse_bad_ones(env):
    con, c, made = env["con"], env["c"], []
    con.ses = type("S", (), {"list_email_identities": lambda s, **k: {"EmailIdentities": [{"IdentityName": "a@example.com", "VerificationStatus": "SUCCESS"}]},
                             "create_email_identity": lambda s, EmailIdentity: made.append(EmailIdentity)})()
    con.lam.get_function_configuration = lambda **k: {"State": "Active"}
    assert c.get("/api/settings").json()["settings"]["email_report"] is False
    assert c.post("/api/settings", json={"email_report": True}).status_code == 422 and made == []
    r = c.post("/api/settings", json={"email_report": True, "emails": ["A@example.com", "new@example.com"]}).json()
    assert made == ["new@example.com"] and [a["confirmed"] for a in r["addresses"]] == [True, False] and c.get("/api/settings").json()["settings"]["emails"] == ["a@example.com", "new@example.com"]
