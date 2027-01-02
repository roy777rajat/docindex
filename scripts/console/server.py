"""Operations console for CleanDocs. TEMPORARY, and only for the PC it runs on.

It holds your admin AWS login, the Neo4j password and the service secret, and it can delete everything. So it listens on 127.0.0.1 only, refuses
other host names (DNS rebinding), and every API call needs a token that exists only in the page it served. Never deploy it.
Start it with  .\\scripts\\console.ps1
"""
from __future__ import annotations

import io
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

import boto3
import httpx
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for p in (ROOT / "workers" / "review", ROOT / "scripts", ROOT / "shared", HERE):
    sys.path.insert(0, str(p))

import _cfg  # noqa: E402
import clean_all  # noqa: E402
import cleandocs_admin as adm  # noqa: E402
import mail  # noqa: E402
import pipeline as pl  # noqa: E402
from cleandocs_shared import review as rv  # noqa: E402
from cleandocs_shared import utils  # noqa: E402
from cleandocs_shared.filetypes import ALLOWED_EXTENSIONS, extension_of  # noqa: E402
from cleandocs_shared.graph_store import open_admin_store  # noqa: E402
from cleandocs_shared.registry import Registry  # noqa: E402

SERVICES = ["upload", "validation", "archive", "manifest", "normalization", "cleaning", "duplicate", "extraction", "metadata", "enrichment",
            "chunking", "embedding", "vector-indexing", "reconciliation", "entity-extraction", "graph"]
EXTENSIONS = sorted(e for e, kind in ALLOWED_EXTENSIONS.items() if kind != "ole2")     # old .doc/.xls are refused by the pipeline
MAX_MB, MAX_ATTEMPT = 25, 5
REVIEW_FN, BY_CONSOLE = "cleandocs-review", "the operations console"
ID_RE = re.compile(r"^(doc|ing)_[0-9a-f]{32}$")


class Job:
    """Something the page started and can watch: an upload, a wake-up, a restart or a delete."""

    def __init__(self, kind: str, title: str, ref: str | None = None) -> None:
        self.id, self.kind, self.title, self.ref = uuid.uuid4().hex[:12], kind, title, ref
        self.state, self.log, self.data, self.started = "RUNNING", [], {}, time.time()

    def say(self, line: str) -> None:
        self.log.append({"t": utils.iso(), "text": line.rstrip()[:400]})

    def view(self) -> dict[str, Any]:
        return {"id": self.id, "kind": self.kind, "title": self.title, "ref": self.ref, "state": self.state, "log": self.log[-200:], "data": self.data}


class Console:
    def __init__(self, region: str = "eu-west-1", *, cfg: dict[str, Any] | None = None, session: Any = None, urls: dict[str, str] | None = None,
                 secret: str | None = None, http: Any = None, graph: Any = None) -> None:
        self.cfg = cfg or _cfg.load(region)
        s = session or boto3.Session(region_name=region)
        self.s3, self.sfn, self.sqs, self.lam = (s.client(n) for n in ("s3", "stepfunctions", "sqs", "lambda"))
        self.ddb, self.agent, self.events = s.resource("dynamodb"), s.client("bedrock-agent"), s.client("events")
        self.ses = s.client("sesv2")
        self.reg_t, self.trail_t = self.ddb.Table(self.cfg["registry"]), self.ddb.Table(self.cfg["trail"])
        self.reg = Registry(self.reg_t)
        base = f"{region}:{self.cfg['account']}"
        self.sm = {n: f"arn:aws:states:{base}:stateMachine:cleandocs-{n}" for n in ("ingestion", "file")}
        self.queue = f"https://sqs.{region}.amazonaws.com/{self.cfg['account']}/cleandocs-file-queue"
        self.urls = urls or self._urls()
        self.secret = secret if secret is not None else os.environ.get("SERVICE_AUTH_SECRET", "")
        self.http = http or httpx.Client(timeout=75, follow_redirects=False)
        self._graph, self._graph_tried = graph, graph is not None
        self.jobs: dict[str, Job] = {}
        self._done: dict[str, tuple[str, list]] = {}          # finished executions never change, so read them once
        self._pause: tuple[float, bool] = (0.0, False)
        self._danger = threading.Lock()                       # one delete or restart at a time
        self.health: dict[str, Any] = {"checked": None, "items": []}

    @staticmethod
    def _urls() -> dict[str, str]:
        out = {n: f"https://cleandocs-{n}-service.onrender.com" for n in SERVICES}
        f = ROOT / "render-urls.json"
        if f.exists():
            out.update({k: v.rstrip("/") for k, v in json.loads(f.read_text(encoding="utf-8-sig")).items() if k in out})
        return out

    def graph(self) -> Any:
        if not self._graph_tried:
            self._graph_tried = True
            self._graph = open_admin_store(ROOT)
        return self._graph

    def start(self, job: Job, fn: Any) -> Job:
        self.jobs[job.id] = job
        for old in sorted((j for j in self.jobs.values() if j.state != "RUNNING"), key=lambda j: j.started)[:-30]:
            self.jobs.pop(old.id, None)

        def work() -> None:
            try:
                fn(job)
                if job.state == "RUNNING":
                    job.state = "COMPLETED"
            except BaseException as exc:  # noqa: BLE001 - SystemExit from the admin tools carries the explanation
                job.say(str(exc) if isinstance(exc, (SystemExit, RuntimeError)) else f"{type(exc).__name__}: {exc}"[:300])
                job.state = "FAILED"

        threading.Thread(target=work, daemon=True).start()
        return job

    # ------------------------------------------------------------------ service calls
    def call(self, service: str, method: str, path: str, **kw: Any) -> Any:
        r = self.http.request(method, self.urls[service] + path, headers={"Authorization": f"Bearer {self.secret}", **kw.pop("headers", {})}, **kw)
        if r.status_code == 401:
            raise RuntimeError("the services refused the secret: restart the console and enter the right SERVICE_AUTH_SECRET")
        return r

    # ------------------------------------------------------------------ readiness
    def _wake_one(self, name: str, budget: int) -> dict[str, Any]:
        t0, detail = time.time(), "no answer"
        while True:
            try:
                r = self.http.get(f"{self.urls[name]}/health/ready")
                if r.status_code == 200:
                    return {"ok": True, "detail": f"ready in {time.time() - t0:.0f} s"}
                detail = f"answered {r.status_code}"
                if r.status_code == 503 and r.headers.get("content-type", "").startswith("application/json"):
                    detail = "awake, but cannot reach: " + ", ".join(k for k, v in (r.json().get("checks") or {}).items() if not v)
            except httpx.HTTPError as exc:
                detail = type(exc).__name__
            if time.time() - t0 > budget:
                return {"ok": False, "detail": detail}
            time.sleep(4)

    def aws_checks(self) -> list[tuple[str, Any]]:
        c = self.cfg

        def attrs(q: str, *names: str) -> dict[str, str]:
            return self.sqs.get_queue_attributes(QueueUrl=q, AttributeNames=list(names))["Attributes"]

        def dlq() -> tuple[bool, str]:
            n = int(attrs(self.queue.replace("file-queue", "file-dlq"), "ApproximateNumberOfMessages")["ApproximateNumberOfMessages"])
            return True, "empty" if not n else f"{n} failed file(s) recorded"

        def active(v: str, want: str = "ACTIVE") -> tuple[bool, str]:
            return v == want, v.lower()

        return [
            ("S3 bucket", lambda: (bool(self.s3.head_bucket(Bucket=c["bucket"])), "reachable")),
            ("Registry table", lambda: active(self.ddb.meta.client.describe_table(TableName=c["registry"])["Table"]["TableStatus"])),
            ("Audit table", lambda: active(self.ddb.meta.client.describe_table(TableName=c["trail"])["Table"]["TableStatus"])),
            ("File queue", lambda: (True, attrs(self.queue, "ApproximateNumberOfMessages")["ApproximateNumberOfMessages"] + " waiting")),
            ("Failed-file queue", dlq),
            ("Ingestion workflow", lambda: active(self.sfn.describe_state_machine(stateMachineArn=self.sm["ingestion"])["status"])),
            ("File workflow", lambda: active(self.sfn.describe_state_machine(stateMachineArn=self.sm["file"])["status"])),
            ("Dispatcher", lambda: (self.lam.get_function_configuration(FunctionName="cleandocs-dispatcher")["State"] == "Active", "paused" if self.paused(True) else "active")),
            ("Approvals and email", lambda: (self.lam.get_function_configuration(FunctionName=REVIEW_FN)["State"] == "Active", "active")),
            ("5-minute schedule", lambda: active(self.events.describe_rule(Name="cleandocs-dispatcher-schedule")["State"], "ENABLED")),
            ("Service connection", lambda: active(self.events.describe_connection(Name="cleandocs-services")["ConnectionState"], "AUTHORIZED")),
            ("Knowledge Base", lambda: active(self.agent.get_knowledge_base(knowledgeBaseId=c["kb_id"])["knowledgeBase"]["status"])),
        ]

    def check(self, job: Job, budget: int = 240) -> bool:
        """Wakes and checks everything once. Nothing polls Render afterwards: that would burn the free hours."""
        items = [{"group": "Render services", "name": n, "state": "WAKING", "detail": "waking"} for n in SERVICES]
        aws = self.aws_checks()
        items += [{"group": "AWS", "name": n, "state": "RUNNING", "detail": "checking"} for n, _ in aws]
        items.append({"group": "Graph", "name": "Neo4j", "state": "RUNNING", "detail": "connecting"})
        items.append({"group": "Access", "name": "Service secret", "state": "RUNNING", "detail": "checking"})
        self.health = {"checked": None, "items": items}

        def safe(i: int, fn: Any) -> None:
            try:
                ok, detail = fn()
            except Exception as exc:  # noqa: BLE001
                code = exc.response["Error"]["Code"] if isinstance(exc, ClientError) else type(exc).__name__
                ok, detail = False, str(exc) if isinstance(exc, RuntimeError) else code
            items[i].update(state="COMPLETED" if ok else "FAILED", detail=detail)

        def render(n: str) -> Any:
            return lambda: tuple(self._wake_one(n, budget).values())

        def neo() -> tuple[bool, str]:
            g = self.graph()
            if g is None:
                self._graph_tried = False
                return False, "secrets\\neo4j.env is missing"
            c = g.counts()
            return True, f"{c['documents']} documents, {c['people']} people"

        def secret() -> tuple[bool, str]:
            if not self.secret:
                return False, "not entered"
            self._wake_one("manifest", budget)
            r = self.call("manifest", "GET", "/api/v1/ingestions/ing_" + "0" * 32)
            return r.status_code == 404, "accepted" if r.status_code == 404 else f"unexpected answer {r.status_code}"

        fns = [render(n) for n in SERVICES] + [f for _, f in aws] + [neo, secret]
        with ThreadPoolExecutor(20) as ex:
            list(ex.map(lambda a: safe(*a), enumerate(fns)))
        bad = [x["name"] for x in items if x["state"] == "FAILED"]
        self.health["checked"] = utils.iso()
        job.say("everything is ready" if not bad else "not ready: " + ", ".join(bad))
        return not bad

    # ------------------------------------------------------------------ pause
    def paused(self, fresh: bool = False) -> bool:
        if fresh or time.time() - self._pause[0] > 20:
            v = self.lam.get_function_concurrency(FunctionName="cleandocs-dispatcher").get("ReservedConcurrentExecutions")
            self._pause = (time.time(), v == 0)
        return self._pause[1]

    def set_paused(self, on: bool) -> None:
        """Step Functions cannot pause a running step. Pausing stops the dispatcher, so the current file finishes and no new one starts."""
        if on:
            self.lam.put_function_concurrency(FunctionName="cleandocs-dispatcher", ReservedConcurrentExecutions=0)
        else:
            self.lam.delete_function_concurrency(FunctionName="cleandocs-dispatcher")
        self._pause = (time.time(), on)
        if not on:
            self.nudge()

    def nudge(self) -> None:
        self.lam.invoke(FunctionName="cleandocs-dispatcher", InvocationType="Event", Payload=b'{"source":"console"}')

    # ------------------------------------------------------------------ reading a run
    def execution(self, arn: str | None) -> tuple[str | None, list[dict[str, Any]]]:
        if not arn:
            return None, []
        if arn in self._done:
            return self._done[arn]
        try:
            status = self.sfn.describe_execution(executionArn=arn)["status"]
            events, kw = [], {"executionArn": arn, "maxResults": 1000, "includeExecutionData": False}
            while True:
                r = self.sfn.get_execution_history(**kw)
                events += r["events"]
                if not r.get("nextToken"):
                    break
                kw["nextToken"] = r["nextToken"]
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ExecutionDoesNotExist":
                return None, []
            raise
        if status in pl.ENDED:
            self._done[arn] = (status, events)
        return status, events

    def trail(self, pk: str) -> dict[str, dict[str, Any]]:
        return pl.latest_trail([utils.from_dynamo(r) for r in adm.query_all(self.trail_t, pk)])

    def recent(self, n: int = 5) -> list[dict[str, Any]]:
        rows = adm.scan_all(self.reg_t, FilterExpression="begins_with(PK, :p)", ExpressionAttributeValues={":p": "INGEST#"})
        asked = {r["document_id"]: r for r in self.open_reviews()}
        ings = sorted((utils.from_dynamo(r) for r in rows if r["SK"] == "META"), key=lambda r: r["created_at"], reverse=True)[:n]
        out = []
        for i in ings:
            mem = [r for r in rows if r["PK"] == i["PK"] and r["SK"] != "META"]
            files = [m for m in mem if m.get("role", "FILE") == "FILE"]
            root = next((m for m in mem if m.get("role") == "ARCHIVE"), None) or next(iter(files), {})
            status = None
            if i.get("status") == "PROCESSING" or not i.get("reconciled_at"):
                status, _ = self.execution(i.get("workflow_execution_arn"))
            restart = self._restarting(i["ingestion_id"])
            states = ["REVIEW" if m["document_id"] in asked and m.get("status") == "PROCESSING" else self._member(m) for m in files]
            out.append({"id": i["ingestion_id"], "name": root.get("original_filename") or i["ingestion_id"], "created": i["created_at"],
                        "status": pl.run_status(i, status, [{"status": s} for s in states], self.paused(), restart, root.get("document_id") in asked), "files": states})
        return out

    # ------------------------------------------------------------------ questions to a person, and email
    def open_reviews(self) -> list[dict[str, Any]]:
        rows = adm.scan_all(self.reg_t, FilterExpression="begins_with(SK, :r) AND #s = :w", ExpressionAttributeNames={"#s": "status"}, ExpressionAttributeValues={":r": "REVIEW#", ":w": "WAITING"})
        return sorted((rv.public(utils.from_dynamo(r)) for r in rows), key=lambda r: r["created_at"])

    def decide(self, doc: str, rid: str, approve: bool) -> None:
        try:
            rv.decide(self.reg_t, self.sfn, doc, rid, approve, BY_CONSOLE)
        except rv.ReviewClosed as exc:
            raise HTTPException(409, str(exc)) from exc

    def _identities(self) -> dict[str, bool]:
        return {i["IdentityName"].lower(): i.get("VerificationStatus") == "SUCCESS" for i in self.ses.list_email_identities(PageSize=1000)["EmailIdentities"]}

    def settings(self) -> dict[str, Any]:
        s, known = rv.get_settings(self.reg_t), self._identities()
        need = list(dict.fromkeys([*s["emails"], *([s["sender"]] if s["sender"] else [])]))
        try:
            self.lam.get_function_configuration(FunctionName=REVIEW_FN)
            ready = True
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ResourceNotFoundException":
                raise
            ready = False
        return {"settings": s, "addresses": [{"email": e, "confirmed": known.get(e, False) or known.get(e.split("@")[1], False)} for e in need], "deployed": ready}

    def save_settings(self, new: dict[str, Any]) -> dict[str, Any]:
        """New addresses get a confirmation email from Amazon: SES only sends to confirmed addresses until the account leaves its sandbox."""
        try:
            s = rv.clean_settings(new)
        except (ValueError, TypeError, AttributeError) as exc:
            raise HTTPException(422, str(exc)) from exc
        known = self._identities()
        for e in dict.fromkeys([*s["emails"], *([s["sender"]] if s["sender"] else [])]):
            if e not in known and e.split("@")[1] not in known:
                self.ses.create_email_identity(EmailIdentity=e)
        rv.put_settings(self.reg_t, s)
        return self.settings()

    def test_email(self) -> dict[str, str]:
        s, out = rv.get_settings(self.reg_t), {}
        if not s["emails"]:
            raise HTTPException(409, "Save an email address first.")
        text = "Email from CleanDocs works. Questions about your documents and the ingestion reports arrive like this one."
        for to in s["emails"]:
            try:
                self.ses.send_email(FromEmailAddress=f"CleanDocs <{s['sender'] or s['emails'][0]}>", Destination={"ToAddresses": [to]}, Content={"Simple": {
                    "Subject": {"Data": "[CleanDocs] Test email"}, "Body": {"Html": {"Data": mail.web("Email is set up", f"<p>{text}</p>", mail.GOOD)}, "Text": {"Data": text}}}})
                out[to] = "SENT"
            except ClientError as exc:
                out[to] = exc.response["Error"]["Code"]
        return out

    @staticmethod
    def _member(m: dict[str, Any]) -> str:
        return "STOPPED" if m.get("error_code") == "STOPPED_BY_USER" and m.get("status") == "FAILED" else m.get("status", "PROCESSING")

    def _restarting(self, ing: str) -> bool:
        return any(j.kind == "restart" and j.ref == ing and j.state == "RUNNING" for j in self.jobs.values())

    def run(self, ing_id: str) -> dict[str, Any]:
        ing = self.reg.get_ingestion(ing_id)
        if not ing:
            raise HTTPException(404, "This ingestion no longer exists.")
        members, paused = self.reg.list_members(ing_id), self.paused()
        ex, events = self.execution(ing.get("workflow_execution_arn"))

        def one(m: dict[str, Any]) -> dict[str, Any]:
            d = self.reg.get_document(m["document_id"]) or m
            fx, fev = self.execution(d.get("workflow_execution_arn"))
            status = pl.file_status(d, fx, paused)
            arn = d.get("workflow_execution_arn") or ""
            asked = rv.get_review(self.reg_t, m["document_id"], d["review_id"]) if status == "REVIEW" and d.get("review_id") else None
            return {"id": m["document_id"], "name": d.get("original_filename"), "status": status, "attempt": int(arn.rsplit("-a", 1)[-1]) if "-a" in arn else 0,
                    "error": d.get("error_code") or d.get("rejection_code"), "type": d.get("doc_type"), "subtype": d.get("doc_subtype"), "about": d.get("about") or [],
                    "stages": pl.file_stages(fev, fx, self.trail(utils.doc_pk(m["document_id"])), {"PAUSED": "PAUSED", "QUEUED": "PENDING"}.get(status, "NOT_RUN" if status != "RUNNING" else "PENDING"), (asked or {}).get("stage")),
                    "review": rv.public(asked) if asked else None}

        files = [m for m in members if m.get("role", "FILE") == "FILE"]
        root = next((m for m in members if m.get("role") == "ARCHIVE"), None)
        with ThreadPoolExecutor(8) as pool:
            views = list(pool.map(one, files))
        views.sort(key=lambda f: f["name"] or "")
        root_id = (root or (files[0] if files else {})).get("document_id")
        trail = {**(self.trail(utils.doc_pk(root_id)) if root_id else {}), **self.trail(utils.ingestion_pk(ing_id))}
        restarting = self._restarting(ing_id)
        root_row = self.reg.get_document(root_id) if root_id else None
        asked = None
        if root_row and root_row.get("review_id") and ex == "RUNNING" and not any(f["status"] == "REVIEW" and f["id"] == root_id for f in views):
            asked = rv.get_review(self.reg_t, root_id, root_row["review_id"])           # a step of the whole upload waits
        stages = pl.run_stages(events, ex, trail, views, bool(root), bool(ing.get("restarted_at")), restarting, (asked or {}).get("stage"))
        status = pl.run_status(ing, ex, views, paused, restarting, bool(asked))
        return {"id": ing_id, "name": (root or (files[0] if files else {})).get("original_filename"), "created": ing["created_at"], "status": status, "paused": paused, "review": rv.public(asked) if asked else None,
                "stages": stages, "files": views, "active": ex == "RUNNING" or restarting, "root": root_id,
                "can_restart": not (ex == "RUNNING" or restarting) and (status == "TERMINATED" or any(f["status"] in ("FAILED", "STOPPED") for f in views) or (status == "FAILED")),
                "restarted": ing.get("restarted_at")}

    # ------------------------------------------------------------------ one circle
    PREVIEW = {"extraction": "extraction/extraction.json", "normalization": "normalized/normalized.json", "cleaning": "cleaned/cleaned.json",
               "metadata": "metadata/metadata.json", "enrichment": "metadata/enrichment.json", "chunking": "chunks/chunks.json",
               "embedding": "manifests/chunks.json", "entity-extraction": "graph-candidates/entities.json"}

    def _json(self, key: str) -> dict[str, Any] | None:
        try:
            return json.loads(self.s3.get_object(Bucket=self.cfg["bucket"], Key=key)["Body"].read())
        except (ClientError, ValueError):
            return None

    def detail(self, ref: str, stage: str, doc: bool) -> dict[str, Any]:
        if stage == "quality":
            why, facts = rv.assess(self._json(f"processed/documents/{ref}/extraction/extraction.json") or {}, rv.get_settings(self.reg_t))
            past = [f"{r['status'].capitalize()}{' by ' + r['decided_by'] if r.get('decided_by') else ''}" for r in rv.list_reviews(self.reg_t, ref) if r["stage"] == "quality" and r["status"] != "WAITING"]
            return {"calls": [], "metrics": {}, "texts": [], "facts": {k: v for k, v in {**facts, "found": why or ["no problem"], "answers": past}.items() if v not in (None, [])}}
        pk = utils.doc_pk(ref) if doc else utils.ingestion_pk(ref)
        rows = sorted((utils.from_dynamo(r) for r in adm.query_all(self.trail_t, pk)), key=lambda r: r["SK"])
        rows = [r for r in rows if r.get("service_name") == f"{stage}-service"]
        calls = [{"at": r["started_at"], "status": r["status"], "ms": r.get("duration_ms"), "error": r.get("error_code"), "message": r.get("error_message"),
                  "note": r.get("retry_reason"), "version": r.get("service_version")} for r in rows]
        last = next((r for r in reversed(rows) if r["status"] != "STARTED"), None)
        out: dict[str, Any] = {"calls": calls, "metrics": (last or {}).get("metrics") or {}, "facts": {}, "texts": []}
        if doc and last:
            uri = last.get("output_s3_uri") or ""
            prefix = f"s3://{self.cfg['bucket']}/processed/documents/{ref}/"
            key = uri.split("/", 3)[3] if uri.startswith(prefix) else None
            env = self._json(key or f"processed/documents/{ref}/{self.PREVIEW[stage]}") if key or stage in self.PREVIEW else None
            if env:
                out["facts"] = {k: v for k, v in (env.get("summary") or {}).items() if v not in (None, [], {}, "")}
                data = env.get("data") or {}
                if stage == "chunking":
                    out["texts"] = [{"title": f"Chunk {c['index'] + 1}, page {c.get('page_start') or '-'}", "text": c["text"][:900]} for c in data.get("chunks", [])[:12]]
                elif stage in ("extraction", "normalization", "cleaning"):
                    out["texts"] = [{"title": f"Page {p.get('page') or p.get('sheet') or n + 1}", "text": "\n".join(b["text"] for b in p.get("blocks", []))[:1500]}
                                    for n, p in enumerate(data.get("pages", [])[:5])]
                elif stage == "enrichment":
                    out["facts"].update({k: data[k] for k in ("organizations", "people", "subjects", "people_unmatched") if data.get(k)})
                elif stage == "entity-extraction":
                    out["texts"] = [{"title": e["type"], "text": e["text"]} for e in data.get("entities", [])[:25]]
            if stage == "graph" and self.graph():
                out["facts"] = self.graph().document_view(ref)
        if not doc and stage == "reconciliation":
            rep = self._json(f"processed/ingestions/{ref}/reconciliation.json") or {}
            out["facts"] = {k: rep[k] for k in ("status", "counts") if k in rep}
            out["texts"] = [{"title": d.get("document_id", ""), "text": f"{d.get('status')}  graph {d.get('graph_status')}"} for d in rep.get("documents", [])[:50]]
        return out

    # ------------------------------------------------------------------ actions
    def upload(self, job: Job, files: list[tuple[str, bytes]], owner: str) -> None:
        job.data = {"files": [{"name": n, "state": "PENDING", "ingestion": None, "error": None} for n, _ in files]}
        job.say("waking the services and checking AWS and Neo4j")
        if not self.check(job):
            must = {x["name"] for x in self.health["items"] if x["state"] == "FAILED"} - {"Neo4j", "graph", "entity-extraction", "enrichment"}
            if must:
                raise RuntimeError("upload not started, because these are not ready: " + ", ".join(sorted(must)))
            job.say("optional parts are down; the files are processed without them")
        for row, (name, body) in zip(job.data["files"], files):
            row["state"] = "RUNNING"
            key, last = f"console-{uuid.uuid4().hex}", ""
            for attempt in range(4):                       # same key, so a repeat never makes a second copy
                try:
                    r = self.call("upload", "POST", "/api/v1/uploads", headers={"Idempotency-Key": key}, files={"file": (name, body)}, data={"owner": owner}, timeout=180)
                    if r.status_code < 300:
                        row.update(state="COMPLETED", ingestion=r.json()["ingestion_id"])
                        job.say(f"{name}: accepted")
                        break
                    last = (r.json().get("message") if "json" in r.headers.get("content-type", "") else None) or f"answer {r.status_code}"
                    if r.status_code not in (429, 502, 503, 504):
                        break
                except httpx.HTTPError as exc:
                    last = type(exc).__name__
                row["state"] = "RETRYING"
                time.sleep(5 * (attempt + 1))
            if row["state"] != "COMPLETED":
                row.update(state="FAILED", error=last)
                job.say(f"{name}: {last}")
        if all(f["state"] == "FAILED" for f in job.data["files"]):
            job.state = "FAILED"

    def _mark_stopped(self, ing: str, doc: str) -> None:
        f = {"status": "FAILED", "error_code": "STOPPED_BY_USER"}
        self.reg.update_document(doc, **f)
        self.reg.update_member(ing, doc, **f)
        rv.cancel_open(self.reg_t, doc)

    def _abort(self, arn: str | None) -> bool:
        if not arn or self.execution(arn)[0] != "RUNNING":
            return False
        self.sfn.stop_execution(executionArn=arn, error="StoppedByUser", cause="stopped in the operations console")
        return True

    def stop_file(self, doc_id: str) -> None:
        d = self.reg.get_document(doc_id)
        if not d or d.get("status") != "PROCESSING" or d.get("stage") in ("INDEX_READY", "INDEXED"):
            raise HTTPException(409, "This file is no longer running or waiting.")
        self._abort(d.get("workflow_execution_arn"))
        self._mark_stopped(d["ingestion_id"], doc_id)
        self.nudge()                                      # the dispatcher frees the lock and starts the next file

    def terminate(self, ing_id: str) -> None:
        ing = self.reg.get_ingestion(ing_id)
        if not ing or not self._abort(ing.get("workflow_execution_arn")):
            raise HTTPException(409, "This ingestion is not running.")
        for m in self.reg.list_members(ing_id):
            d = self.reg.get_document(m["document_id"]) or {}
            self._abort(d.get("workflow_execution_arn"))
            rv.cancel_open(self.reg_t, m["document_id"])
            if d.get("status") == "PROCESSING":
                self._mark_stopped(ing_id, m["document_id"])
        self.reg.update_ingestion(ing_id, status="FAILED", terminated_at=utils.iso())
        self.nudge()

    def _reset(self, ing: str, doc: str) -> None:
        for k in ({"PK": f"DOC#{doc}", "SK": "META"}, {"PK": f"INGEST#{ing}", "SK": f"DOC#{doc}"}):
            self.reg_t.update_item(Key=k, UpdateExpression="SET #s = :p REMOVE error_code, error_message", ConditionExpression="attribute_exists(PK)",
                                   ExpressionAttributeNames={"#s": "status"}, ExpressionAttributeValues={":p": "PROCESSING"})

    def restart(self, job: Job, ing_id: str, wait: float = 10) -> None:
        """Runs only what failed or was stopped. Finished stages are skipped by the services themselves."""
        if not self._danger.acquire(blocking=False):
            raise RuntimeError("a delete or restart is already running; wait for it to finish")
        try:
            ing = self.reg.get_ingestion(ing_id) or {}
            arn = ing.get("workflow_execution_arn")
            if self.execution(arn)[0] == "RUNNING":
                raise RuntimeError("this ingestion is still running")
            if self.paused(True):
                raise RuntimeError("the pipeline is paused; resume it first")
            members = self.reg.list_members(ing_id)
            docs = {m["document_id"]: self.reg.get_document(m["document_id"]) or {} for m in members}
            todo = [m["document_id"] for m in members if docs[m["document_id"]].get("status") == "FAILED"]
            files = [d for d in todo if next(m for m in members if m["document_id"] == d).get("role", "FILE") == "FILE"]
            started = [d for d in files if docs[d].get("workflow_execution_arn")]
            if not todo:
                raise RuntimeError("nothing to restart: no file failed or was stopped")
            self.check(job)
            for d in todo:
                self._reset(ing_id, d)
            self.reg_t.update_item(Key={"PK": f"INGEST#{ing_id}", "SK": "META"}, UpdateExpression="SET #s = :p, restarted_at = :t REMOVE reconciled_at, terminated_at",
                                   ExpressionAttributeNames={"#s": "status"}, ExpressionAttributeValues={":p": "PROCESSING", ":t": utils.iso()})
            if not started:                                # stopped before any file ran: run the whole workflow again
                n = int(m.group(1)) + 1 if (m := re.search(r"-r(\d+)$", arn or "")) else 2
                new = self.sfn.start_execution(stateMachineArn=self.sm["ingestion"], name=f"{ing_id}-r{n}", input=self.sfn.describe_execution(executionArn=arn)["input"])["executionArn"]
                self.reg_t.update_item(Key={"PK": f"INGEST#{ing_id}", "SK": "META"}, UpdateExpression="SET workflow_execution_arn = :a REMOVE restarted_at",
                                       ExpressionAttributeValues={":a": new})
                job.say("the whole ingestion was started again")
                return
            for d in files:
                a = docs[d].get("workflow_execution_arn") or "-a0"
                attempt = int(a.rsplit("-a", 1)[-1]) + 1
                if attempt > MAX_ATTEMPT:
                    self._mark_stopped(ing_id, d)
                    job.say(f"{docs[d]['original_filename']}: already tried {attempt - 1} times, left alone")
                    continue
                msg = {"document_id": d, "ingestion_id": ing_id, "parent_document_id": docs[d].get("parent_document_id"), "s3_uri": docs[d]["s3_uri_original"],
                       "checksum": docs[d]["checksum_sha256"], "attempt": attempt, "trace_id": ing.get("trace_id") or "restart"}
                self.sqs.send_message(QueueUrl=self.queue, MessageBody=json.dumps({k: v for k, v in msg.items() if v is not None}))
                job.say(f"{docs[d]['original_filename']}: attempt {attempt} queued")
            self.nudge()
            until = time.time() + 3600
            while True:
                now = [self.reg.get_document(d) or {} for d in files]
                if all(x.get("status") != "PROCESSING" or x.get("stage") == "INDEX_READY" for x in now):
                    break
                if any(x.get("review_status") == "WAITING" for x in now):
                    until = time.time() + 3600                 # a person decides; that may take a day
                if time.time() > until:
                    raise RuntimeError("the files did not finish within an hour")
                time.sleep(wait)
            ctx = {"context": {"ingestion_id": ing_id, "trace_id": "restart"}}
            if any(x.get("stage") == "INDEX_READY" and x.get("status") == "PROCESSING" for x in now):
                job.say("adding the files to the search index")
                self._ok(self.call("vector-indexing", "POST", "/api/v1/process", json=ctx))
                while self._ok(self.call("vector-indexing", "POST", f"/api/v1/ingestions/{ing_id}/index/poll")).get("state") == "RUNNING":
                    time.sleep(wait)
            job.say("verifying the result")
            while not self._ok(self.call("reconciliation", "POST", "/api/v1/process", json={**ctx, "parameters": {"force": True}}))["result"].get("complete", True):
                pass
            final = self._ok(self.call("manifest", "GET", f"/api/v1/ingestions/{ing_id}"))
            job.say(f"finished: {final['status']}")
            try:                                               # the workflow sends the first report, a restart sends its own
                self.lam.invoke(FunctionName=REVIEW_FN, InvocationType="Event", Payload=json.dumps({"action": "report", "ingestion_id": ing_id, "outcome": "finished"}).encode())
            except ClientError:
                job.say("no email report: the review Lambda is not deployed")
        finally:
            self._danger.release()

    @staticmethod
    def _ok(r: Any) -> dict[str, Any]:
        if r.status_code >= 300:
            raise RuntimeError(f"a service answered {r.status_code}: {(r.json().get('error_code') if 'json' in r.headers.get('content-type', '') else '') or 'no details'}")
        return r.json()

    # ------------------------------------------------------------------ documents and deleting
    def documents(self) -> list[dict[str, Any]]:
        docs = adm.all_documents(self.reg_t).values()
        return [{"id": d["document_id"], "name": d.get("original_filename"), "parent": d.get("parent_document_id"), "ingestion": d.get("ingestion_id"),
                 "status": self._member(d), "kind": d.get("file_kind"), "type": d.get("doc_type"), "subtype": d.get("doc_subtype"), "about": d.get("about") or [],
                 "size": int(d.get("size_bytes") or 0), "uploaded": d.get("uploaded_at"), "graph": d.get("graph_status")}
                for d in sorted(docs, key=lambda d: d.get("uploaded_at") or "", reverse=True)]

    def _tool(self, job: Job, fn: Any) -> Any:
        class Tee(io.TextIOBase):
            def write(self, s: str) -> int:
                for ln in s.splitlines():
                    if ln.strip():
                        job.say(ln)
                return len(s)

        with redirect_stdout(Tee()):
            return fn()

    def delete(self, job: Job, ids: list[str], dry: bool) -> None:
        if not self._danger.acquire(blocking=False):
            raise RuntimeError("a delete or restart is already running; wait for it to finish")
        try:
            if not dry and clean_all.running_executions(self.sfn):
                raise RuntimeError("a file is being processed or waits for your decision. Finish or terminate that ingestion first. Nothing was deleted.")
            g = None if dry else self.graph()
            n = self._tool(job, lambda: adm.delete_documents(self.s3, self.ddb, self.cfg, ids, dry, g))
            job.data["documents"] = n
            if dry or not n:
                return
            job.say("removing their vectors from the search index")
            status, stats = clean_all.sync_kb(self.agent, self.cfg["kb_id"], self.cfg["ds_id"])
            if status != "COMPLETE":
                raise RuntimeError(f"the files are deleted, but the search index update ended as {status}. Delete again or sync the data source in the Bedrock console.")
            left = [i for i in ids if i.startswith("doc_") and self.reg.get_document(i)]
            job.say(f"done: {n} document(s) removed from S3, the tables, the graph and the search index ({stats.get('numberOfDocumentsDeleted', 0)} chunks)")
            if left:
                raise RuntimeError(f"{len(left)} document(s) are still registered")
        finally:
            self._danger.release()

    def delete_all(self, job: Job) -> None:
        if not self._danger.acquire(blocking=False):
            raise RuntimeError("a delete or restart is already running; wait for it to finish")
        try:
            cmd = [sys.executable, str(ROOT / "scripts" / "clean_all.py"), "--region", self.cfg["region"], "--yes", f"DELETE-ALL-{self.cfg['account']}"]
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
            for ln in p.stdout:                            # type: ignore[union-attr]
                if ln.strip() and "ClientNotification" not in ln:
                    job.say(ln)
            if p.wait():
                raise RuntimeError("delete-all did not finish cleanly; read the lines above")
        finally:
            self._danger.release()


class Ids(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=500)
    dry_run: bool = True


class Answer(BaseModel):
    approve: bool


class Notify(BaseModel):
    ask_on_failure: bool = False
    ask_on_quality: bool = False
    email_report: bool = False
    emails: list[str] = Field(default=[], max_length=20)
    sender: str = Field(default="", max_length=200)
    min_confidence: int = 80
    min_chars: int = 50
    wait_hours: int = 24


class Confirm(BaseModel):
    phrase: str


def create_app(con: Console, token: str | None = None) -> FastAPI:
    token = token or secrets.token_urlsafe(32)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.token = token

    @app.middleware("http")
    async def only_this_pc(request: Request, call_next: Any) -> Any:
        if (request.headers.get("host") or "").rsplit(":", 1)[0] not in ("127.0.0.1", "localhost"):
            return JSONResponse({"detail": "This console only answers on this PC."}, 403)
        r = await call_next(request)
        r.headers.update({"Cache-Control": "no-store", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff"})
        return r

    def auth(x_console_token: str = Header("")) -> None:
        if not secrets.compare_digest(x_console_token.encode(), token.encode()):
            raise HTTPException(401, "Reload the page.")

    def check_id(ref: str, kind: str) -> str:
        if not ID_RE.match(ref) or not ref.startswith(kind):
            raise HTTPException(422, "That is not a valid id.")
        return ref

    @app.exception_handler(ClientError)
    async def aws_error(_r: Request, exc: ClientError) -> JSONResponse:
        return JSONResponse({"detail": f"AWS refused {exc.operation_name}: {exc.response['Error']['Code']}"}, 502)

    @app.get("/")
    def page() -> HTMLResponse:
        return HTMLResponse((HERE / "index.html").read_text(encoding="utf-8").replace("__TOKEN__", token))

    api = [Depends(auth)]

    @app.get("/api/start", dependencies=api)
    def start() -> dict[str, Any]:
        return {"extensions": EXTENSIONS, "max_mb": MAX_MB, "secret": bool(con.secret), "account": con.cfg["account"][-4:], "region": con.cfg["region"]}

    @app.get("/api/recent", dependencies=api)
    def recent() -> dict[str, Any]:
        return {"runs": con.recent(), "paused": con.paused(), "reviews": con.open_reviews(), "jobs": [j.view() for j in sorted(con.jobs.values(), key=lambda j: -j.started)[:10]], "health": con.health}

    @app.get("/api/runs/{ing}", dependencies=api)
    def run(ing: str) -> dict[str, Any]:
        return con.run(check_id(ing, "ing_"))

    @app.get("/api/detail/{ref}/{stage}", dependencies=api)
    def detail(ref: str, stage: str) -> dict[str, Any]:
        if stage not in [*SERVICES, "quality"] or not ID_RE.match(ref):
            raise HTTPException(422, "Unknown stage.")
        return con.detail(ref, stage, ref.startswith("doc_"))

    @app.get("/api/documents", dependencies=api)
    def documents() -> dict[str, Any]:
        return {"documents": con.documents()}

    @app.get("/api/jobs/{jid}", dependencies=api)
    def job(jid: str) -> dict[str, Any]:
        if jid not in con.jobs:
            raise HTTPException(404, "This task is no longer known.")
        return con.jobs[jid].view()

    @app.post("/api/check", dependencies=api)
    def check() -> dict[str, Any]:
        busy = next((j for j in con.jobs.values() if j.kind == "check" and j.state == "RUNNING"), None)
        return (busy or con.start(Job("check", "Readiness check"), con.check)).view()

    @app.post("/api/upload", dependencies=api)
    def upload(files: list[UploadFile] = File(...), owner: str = Form("")) -> dict[str, Any]:
        if not con.secret:
            raise HTTPException(409, "No service secret: restart the console and enter SERVICE_AUTH_SECRET.")
        try:
            owner = utils.normalize_owner(owner)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        ready: list[tuple[str, bytes]] = []
        for f in files[:50]:
            name = (f.filename or "file").replace("\\", "/").rsplit("/", 1)[-1]
            if extension_of(name) not in EXTENSIONS:
                raise HTTPException(422, f"{name}: this type is not supported. Use {', '.join(EXTENSIONS)}.")
            body = f.file.read(MAX_MB * 1024 * 1024 + 1)
            if len(body) > MAX_MB * 1024 * 1024:
                raise HTTPException(422, f"{name} is larger than {MAX_MB} MB.")
            if not body:
                raise HTTPException(422, f"{name} is empty.")
            ready.append((name, body))
        return con.start(Job("upload", f"Upload {len(ready)} file(s)"), lambda j: con.upload(j, ready, owner)).view()

    @app.post("/api/pause", dependencies=api)
    def pause() -> dict[str, bool]:
        con.set_paused(True)
        return {"paused": True}

    @app.post("/api/resume", dependencies=api)
    def resume() -> dict[str, bool]:
        con.set_paused(False)
        return {"paused": False}

    @app.post("/api/runs/{ing}/terminate", dependencies=api)
    def terminate(ing: str) -> dict[str, str]:
        con.terminate(check_id(ing, "ing_"))
        return {"status": "TERMINATED"}

    @app.post("/api/runs/{ing}/restart", dependencies=api)
    def restart(ing: str) -> dict[str, Any]:
        check_id(ing, "ing_")
        if con._restarting(ing):
            raise HTTPException(409, "This ingestion is already being restarted.")
        return con.start(Job("restart", "Restart", ing), lambda j: con.restart(j, ing)).view()

    @app.post("/api/files/{doc}/stop", dependencies=api)
    def stop(doc: str) -> dict[str, str]:
        con.stop_file(check_id(doc, "doc_"))
        return {"status": "STOPPED"}

    @app.post("/api/reviews/{doc}/{rid}", dependencies=api)
    def answer(doc: str, rid: str, body: Answer) -> dict[str, str]:
        if not re.match(r"^[a-z0-9-]{1,60}$", rid):
            raise HTTPException(422, "That is not a valid id.")
        con.decide(check_id(doc, "doc_"), rid, body.approve)
        return {"status": "APPROVED" if body.approve else "DECLINED"}

    @app.get("/api/settings", dependencies=api)
    def settings() -> dict[str, Any]:
        return con.settings()

    @app.post("/api/settings", dependencies=api)
    def save_settings(body: Notify) -> dict[str, Any]:
        return con.save_settings(body.model_dump())

    @app.post("/api/test-email", dependencies=api)
    def test_email() -> dict[str, Any]:
        return {"sent": con.test_email()}

    @app.post("/api/delete", dependencies=api)
    def delete(body: Ids) -> dict[str, Any]:
        for i in body.ids:
            if not ID_RE.match(i):
                raise HTTPException(422, "That is not a valid id.")
        return con.start(Job("preview" if body.dry_run else "delete", f"{'Preview' if body.dry_run else 'Delete'} {len(body.ids)} selected"),
                         lambda j: con.delete(j, body.ids, body.dry_run)).view()

    @app.post("/api/delete-all", dependencies=api)
    def delete_all(body: Confirm) -> dict[str, Any]:
        if body.phrase != "DELETE ALL":
            raise HTTPException(422, "Type DELETE ALL to confirm.")
        return con.start(Job("delete", "Delete everything"), con.delete_all).view()

    return app


def main() -> None:
    import argparse

    import uvicorn

    ap = argparse.ArgumentParser()
    ap.add_argument("--region", default="eu-west-1")
    ap.add_argument("--port", type=int, default=8800)
    a = ap.parse_args()
    app = create_app(Console(a.region))
    print(f"\nCleanDocs console: http://127.0.0.1:{a.port}   (Ctrl+C stops it)\n")
    uvicorn.run(app, host="127.0.0.1", port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
