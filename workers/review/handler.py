"""Review Lambda: asks a person, waits for the answer, and sends the ingestion report.

Called by the two workflows with {"action": ...} and by the HTTP API behind the links in the email.
  check    was the text read well enough?           -> {needed, rejected, id, wait_seconds, resume}
  ask      a step failed: should a person decide?    -> the same
  open     (waits for a task token) stores the question and sends the emails
  close    applies the answer to the document        -> {approved}
  take_gate   the single-file lock, again            -> {taken}
  holding  are only open questions left in this run? -> {only_reviews}
  report   the result of the whole ingestion
"""
from __future__ import annotations

import base64
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import parse_qs, urlencode

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

import mail
from cleandocs_shared import review as rv
from cleandocs_shared.gate import Gate
from cleandocs_shared.utils import doc_pk, from_dynamo, iso, processed_key, registry_ingest_pk, to_dynamo

IST = timezone(timedelta(hours=5, minutes=30), "IST")
DOC_RE, RID_RE = re.compile(r"^doc_[0-9a-f]{32}$"), re.compile(r"^[a-z0-9-]{1,60}$")
SOFT = {"enrichment": "The AI labels are missing.", "graph": "The document is not in the graph.", "entity-extraction": "The entity list is missing."}


def local(ts: Any) -> str:
    """'2 January 2027, 12:08 IST'"""
    d = datetime.fromtimestamp(ts, timezone.utc) if isinstance(ts, (int, float)) else datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    d = d.astimezone(IST)
    return f"{d.day} {d:%B %Y, %H:%M} IST"


def span(seconds: float) -> str:
    s = int(seconds)
    return f"{s} s" if s < 60 else f"{s // 60} min {s % 60} s" if s < 3600 else f"{s // 3600} h {s % 3600 // 60} min"


def nice(v: Any) -> str:
    return str(v).replace("_", " ").capitalize() if v else ""


class Reviewer:
    def __init__(self, *, table: Any, trail: Any, s3: Any, sfn: Any, ses: Any, bucket: str, base_url: str = "", lease_seconds: int = 3600, clock: Any = time.time) -> None:
        self.t, self.trail, self.s3, self.sfn, self.ses = table, trail, s3, sfn, ses
        self.bucket, self.base_url, self.lease, self.clock = bucket, base_url.rstrip("/"), lease_seconds, clock

    @classmethod
    def from_env(cls) -> "Reviewer":
        ddb = boto3.resource("dynamodb")
        return cls(table=ddb.Table(os.environ["REGISTRY_TABLE"]), trail=ddb.Table(os.environ["TRAIL_TABLE"]), s3=boto3.client("s3"), sfn=boto3.client("stepfunctions"),
                   ses=boto3.client("sesv2"), bucket=os.environ["BUCKET"], base_url=os.environ.get("REVIEW_URL", ""), lease_seconds=int(os.environ.get("LEASE_SECONDS", "3600")))

    # ---- reading ----
    def _doc(self, doc: str) -> dict[str, Any]:
        return from_dynamo(self.t.get_item(Key={"PK": f"DOC#{doc}", "SK": "META"}, ConsistentRead=True).get("Item") or {})

    def _json(self, doc: str, stage: str, name: str) -> dict[str, Any]:
        try:
            return json.loads(self.s3.get_object(Bucket=self.bucket, Key=processed_key(doc, stage, name))["Body"].read())
        except (ClientError, ValueError):
            return {}

    def _query(self, table: Any, pk: str) -> list[dict[str, Any]]:
        out, kw = [], {"KeyConditionExpression": Key("PK").eq(pk), "ConsistentRead": True}
        while True:
            r = table.query(**kw)
            out += [from_dynamo(i) for i in r["Items"]]
            if "LastEvaluatedKey" not in r:
                return out
            kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]

    # ---- should somebody be asked? ----
    def _verdict(self, needed: bool, settings: dict[str, Any], *, rejected: bool, resume: str, rid: str = "-") -> dict[str, Any]:
        return {"needed": needed, "rejected": rejected, "resume": resume, "id": rid, "wait_seconds": settings["wait_hours"] * 3600}

    def _new(self, doc: dict[str, Any], kind: str, stage: str, attempt: int, s: dict[str, Any], **more: Any) -> str | None:
        """Creates the record. None when this step was asked about often enough: no endless loop."""
        old = [r for r in rv.list_reviews(self.t, doc["document_id"]) if r["stage"] == stage and r["attempt"] == attempt]
        if len(old) >= rv.MAX_ASKS:
            return None
        rid = f"{stage}-a{attempt}-{len(old) + 1}"
        self.t.put_item(Item=to_dynamo({**rv.review_key(doc["document_id"], rid), "review_id": rid, "document_id": doc["document_id"], "ingestion_id": doc["ingestion_id"],
                                        "filename": doc.get("original_filename") or doc["document_id"], "kind": kind, "stage": stage, "stage_name": rv.STAGE_NAMES.get(stage, stage),
                                        "attempt": attempt, "status": "PREPARED", "created_at": iso(), "expires_at": int(self.clock()) + s["wait_hours"] * 3600,
                                        "before": {k: doc.get(k) for k in rv._STATE}, **more}))
        return rid

    def check(self, ev: dict[str, Any]) -> dict[str, Any]:
        s = rv.get_settings(self.t)
        no = self._verdict(False, s, rejected=True, resume="quality")
        if not s["ask_on_quality"]:
            return no
        doc = self._doc(ev["document_id"])
        why, facts = rv.assess(self._json(ev["document_id"], "extraction", "extraction.json"), s)
        if not doc or not why:
            return no
        rid = self._new(doc, "quality", "quality", int(ev.get("attempt") or 1), s, reasons=why, facts=facts,
                        advice="Open the original file and compare. If it is hard to read, decline and upload a clearer scan.")
        return self._verdict(True, s, rejected=True, resume="quality", rid=rid) if rid else no

    def ask(self, ev: dict[str, Any]) -> dict[str, Any]:
        s, stage, rejected = rv.get_settings(self.t), ev["stage"], bool(ev["rejected"])
        no = self._verdict(False, s, rejected=rejected, resume=stage)
        doc = self._doc(ev["document_id"]) if s["ask_on_failure"] else {}
        if not doc:
            return no
        code = (doc.get("rejection_code") or doc.get("error_code") or "REFUSED") if rejected else "WORKFLOW_ERROR"
        words = doc.get("error_message") or doc.get("rejection_message") or ""
        if not rejected:
            words = str((ev.get("error") or {}).get("Error", "")).replace("States.Http.StatusCode.", "the service answered ")
        reason = f"The step “{rv.STAGE_NAMES.get(stage, stage)}” {'refused the file' if rejected else 'failed'}: {nice(code).lower()}{f' ({words[:200]})' if words else ''}."
        rid = self._new(doc, "failure", stage, int(ev.get("attempt") or 1), s, reasons=[reason], error_code=code, facts={},
                        advice=rv.ADVICE.get(code, "Approve to try the step again. If it fails again, decline and check the operations console."))
        return self._verdict(True, s, rejected=rejected, resume=stage, rid=rid) if rid else no

    # ---- the question ----
    def open(self, ev: dict[str, Any]) -> dict[str, Any]:
        doc_id, rid = ev["document_id"], ev["id"]
        r, doc, s = rv.get_review(self.t, doc_id, rid), self._doc(doc_id), rv.get_settings(self.t)
        if not r or not doc:
            raise RuntimeError("the review or the document no longer exists")
        plain, hashes = rv.new_links(s["emails"])
        rv.set_review(self.t, doc_id, rid, status="WAITING", token=ev["token"], links=hashes)
        rv.hold(self.t, doc, rid)
        facts = self._facts(doc, r)
        sent = {}
        for to, secret in plain.items():
            def url(a: str, k: str = secret) -> str:
                return f"{self.base_url}/review?" + urlencode({"d": doc_id, "r": rid, "k": k, "a": a})
            sent[to] = self._send(s, to, mail.decision(r, facts, url("approve"), url("decline"), local(r["expires_at"])))
        rv.set_review(self.t, doc_id, rid, email_result=sent)
        return {"sent": sent}

    def _facts(self, doc: dict[str, Any], r: dict[str, Any]) -> list[tuple[str, Any]]:
        f, ing = r.get("facts") or {}, from_dynamo(self.t.get_item(Key={"PK": registry_ingest_pk(doc["ingestion_id"]), "SK": "META"}).get("Item") or {})
        parent = self._doc(doc["parent_document_id"]) if doc.get("parent_document_id") else {}
        return [("File", doc.get("original_filename")), ("Part of", parent.get("original_filename")), ("Document type", self._type(doc)), ("Pages", f.get("pages")),
                ("Scanned pages", f.get("scanned_pages")), ("Average reading confidence", f"{f['average_confidence']}% (required: {f['required_confidence']}%)" if f.get("average_confidence") is not None else None),
                ("Characters read", f"{f['characters']:,}" if "characters" in f else None), ("Stopped at", r["stage_name"]), ("Error code", r.get("error_code")), ("Attempt", r["attempt"]),
                ("Uploaded by", doc.get("owner")), ("Uploaded", local(doc["uploaded_at"]) if doc.get("uploaded_at") else None), ("Ingestion", ing.get("ingestion_id")), ("Document id", doc["document_id"])]

    @staticmethod
    def _type(doc: dict[str, Any]) -> str:
        return ", ".join(x for x in (nice(doc.get("doc_type")), nice(doc.get("doc_subtype")).lower()) if x)

    def _send(self, s: dict[str, Any], to: str, message: tuple[str, str, str]) -> str:
        """One email per person: in the SES sandbox one unconfirmed address would block a shared one. A failed email never stops the workflow."""
        subject, html, text = message
        try:
            self.ses.send_email(FromEmailAddress=f"CleanDocs <{s['sender'] or s['emails'][0]}>", Destination={"ToAddresses": [to]},
                                Content={"Simple": {"Subject": {"Data": subject, "Charset": "UTF-8"}, "Body": {"Html": {"Data": html, "Charset": "UTF-8"}, "Text": {"Data": text, "Charset": "UTF-8"}}}})
            return "SENT"
        except ClientError as exc:
            print(json.dumps({"email_failed": exc.response["Error"]["Code"]}))
            return exc.response["Error"]["Code"]

    def close(self, ev: dict[str, Any]) -> dict[str, Any]:
        r = rv.get_review(self.t, ev["document_id"], ev["id"])
        approved = bool(ev.get("approved"))
        if r:
            if r["status"] in ("PREPARED", "WAITING"):                 # nobody answered
                try:
                    rv.set_review(self.t, ev["document_id"], ev["id"], status="EXPIRED", decided_at=iso())
                except ClientError:
                    pass
            rv.release(self.t, r, approved)
        return {"approved": approved}

    def take_gate(self, ev: dict[str, Any]) -> dict[str, Any]:
        g, doc, now = Gate(self.t), ev["document_id"], int(self.clock())
        item = g.read() or {}
        mine = item.get("holder_document_id") == doc and item.get("workflow_arn") in (None, ev["execution"])
        if not mine and g.acquire(doc, self.lease, now) is None:
            return {"taken": False}
        g.set_workflow(doc, ev["execution"])
        g.extend(doc, self.lease, now)
        return {"taken": True}

    def holding(self, ev: dict[str, Any]) -> dict[str, Any]:
        waiting = busy = 0
        for m in self._query(self.t, registry_ingest_pk(ev["ingestion_id"])):
            if not m["SK"].startswith("DOC#") or m.get("role", "FILE") != "FILE" or m.get("status") != "PROCESSING":
                continue
            d = self._doc(m["document_id"])
            if d.get("review_status") == "WAITING":
                waiting += 1
            elif d.get("stage") != "INDEX_READY":
                busy += 1
        return {"only_reviews": waiting > 0 and busy == 0}

    # ---- the report ----
    def report(self, ev: dict[str, Any]) -> dict[str, Any]:
        s = rv.get_settings(self.t)
        if not s["email_report"] or not s["emails"]:
            return {"sent": {}}
        rows = self._query(self.t, registry_ingest_pk(ev["ingestion_id"]))
        ing = next((r for r in rows if r["SK"] == "META"), {})
        members = [r for r in rows if r["SK"].startswith("DOC#")]
        files = [m for m in members if m.get("role", "FILE") == "FILE"]
        root = next((m for m in members if m.get("role") == "ARCHIVE"), None) or (files[0] if files else {})
        views = [self._file(m) for m in files]
        views.sort(key=lambda f: (f["status"] in ("COMPLETED", "DUPLICATE"), f["name"]))           # problems first
        status = ing.get("status", "PROCESSING")
        root_doc = self._doc(root["document_id"]) if root else {}
        if not files and root_doc.get("status"):
            status = root_doc["status"]
        if status == "PROCESSING":
            status = "TIMED_OUT" if ev.get("outcome") == "timeout" else "FAILED"
        started = ing.get("created_at")
        took = self.clock() - datetime.fromisoformat(started.replace("Z", "+00:00")).timestamp() if started else None
        code = root_doc.get("rejection_code") or root_doc.get("error_code")
        summary = [("Result", mail.WORD.get(status, nice(status))), ("Upload", root_doc.get("original_filename")), ("Documents", len(files)),
                   ("Problem", f"{nice(code)}. {rv.ADVICE.get(code, '')}".strip() if code and status not in ("COMPLETED", "PARTIAL") else None),
                   ("Uploaded by", ing.get("owner")), ("Started", local(started) if started else None), ("Finished", local(self.clock())), ("Total time", span(took) if took is not None else None),
                   ("Ingestion id", ev["ingestion_id"])]
        msg = mail.report({"status": status, "name": root_doc.get("original_filename") or ev["ingestion_id"]}, summary, views)
        return {"sent": {to: self._send(s, to, msg) for to in s["emails"]}}

    def _file(self, m: dict[str, Any]) -> dict[str, Any]:
        d, doc = self._doc(m["document_id"]), m["document_id"]
        last: dict[str, dict[str, Any]] = {}
        for r in sorted(self._query(self.trail, doc_pk(doc)), key=lambda r: r["SK"]):
            if r.get("status") in ("COMPLETED", "FAILED", "SKIPPED"):
                last[r["service_name"].removesuffix("-service")] = r
        ex, ch = self._json(doc, "extraction", "extraction.json").get("summary") or {}, self._json(doc, "chunks", "chunks.json").get("summary") or {}
        status = d.get("status") or m.get("status", "PROCESSING")
        code = d.get("rejection_code") or d.get("error_code")
        work = sum(float(r.get("duration_ms") or 0) for r in last.values()) / 1000
        conf = d.get("avg_ocr_confidence")
        asked = [r for r in rv.list_reviews(self.t, doc) if r["status"] in ("APPROVED", "DECLINED", "EXPIRED")]
        return {"name": d.get("original_filename") or m.get("original_filename") or doc, "status": status,
                "problem": f"{nice(code)}. {rv.ADVICE.get(code, '')}".strip() if code and status not in ("COMPLETED", "DUPLICATE") else None,
                "warnings": [text for svc, text in SOFT.items() if last.get(svc, {}).get("status") == "FAILED" and status in ("COMPLETED", "PARTIAL")],
                "decisions": [f"{r['stage_name']}: {mail.WORD[r['status']].lower()}" + (f" by {r['decided_by']}" if r.get("decided_by") else "") + (f", {local(r['decided_at'])}" if r.get("decided_at") else "") for r in asked],
                "facts": [("Type", self._type(d)), ("Title", d.get("title")), ("About", ", ".join(d.get("about") or [])), ("Pages", ex.get("pages")), ("Scanned pages", ex.get("ocr_pages") or None),
                          ("Reading confidence", f"{conf}%" if conf is not None else None), ("Characters read", f"{ex['chars']:,}" if ex.get("chars") else None),
                          ("Searchable passages", ch.get("chunk_count")), ("Linked in the graph", {"COMPLETED": "Yes", "FAILED": "No, the step failed"}.get(d.get("graph_status"))),
                          ("Processing time", span(work) if work else None), ("Document id", doc)]}

    # ---- links in the email ----
    def http(self, ev: dict[str, Any]) -> dict[str, Any]:
        """GET shows the question, POST answers it. Mail scanners open links by themselves, so a GET never decides anything."""
        method = ev["requestContext"]["http"]["method"]
        if method == "POST":
            raw = ev.get("body") or ""
            raw = base64.b64decode(raw).decode("utf-8", "replace") if ev.get("isBase64Encoded") else raw
            q = {k: v[0] for k, v in parse_qs(raw[:4000]).items()}
        else:
            q = ev.get("queryStringParameters") or {}
        doc, rid, secret, action = (q.get(k) or "" for k in "drka")
        r = rv.get_review(self.t, doc, rid) if DOC_RE.match(doc) and RID_RE.match(rid) else None
        who = rv.link_owner(r, secret) if r else None
        if not who or action not in ("approve", "decline"):
            return self._page(404, "This link is not valid", "<p>Open the newest email about this document, or use the operations console.</p>", mail.BAD)
        if r["status"] != "WAITING" or r["expires_at"] <= self.clock():
            return self._answered(r)
        if method != "POST":
            return self._html(200, mail.confirm_page(r, action == "approve", doc, rid, secret))
        try:
            rv.decide(self.t, self.sfn, doc, rid, action == "approve", who)
        except rv.ReviewClosed:
            return self._answered(rv.get_review(self.t, doc, rid) or r)
        text = ("Processing continues now. You get a report when the ingestion is finished, if reports are switched on." if action == "approve"
                else "The document is stopped. The original file stays stored, and you can restart it in the operations console.")
        return self._page(200, "Approved" if action == "approve" else "Declined", f"<p><b>{mail.e(r['filename'])}</b></p><p>{text}</p>", mail.GOOD if action == "approve" else mail.BAD)

    def _answered(self, r: dict[str, Any]) -> dict[str, Any]:
        what = {"APPROVED": "approved", "DECLINED": "declined", "CANCELLED": "stopped in the operations console"}.get(r["status"])
        text = f"This document was already {what}{' by ' + mail.e(r['decided_by']) if r.get('decided_by') else ''}." if what else "The time to answer is over, so the document was stopped."
        return self._page(200, "No answer is needed any more", f"<p><b>{mail.e(r['filename'])}</b></p><p>{text}</p>", mail.MUTED)

    def _page(self, code: int, title: str, body: str, color: str) -> dict[str, Any]:
        return self._html(code, mail.web(title, body, color))

    @staticmethod
    def _html(code: int, html: str) -> dict[str, Any]:
        return {"statusCode": code, "body": html, "headers": {
            "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff",
            "X-Robots-Tag": "noindex", "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'"}}


ACTIONS = ("check", "ask", "open", "close", "take_gate", "holding", "report")


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    r = Reviewer.from_env()
    if "requestContext" in event:
        return r.http(event)
    if event.get("action") not in ACTIONS:
        raise ValueError("unknown action")
    return getattr(r, event["action"])(event)
