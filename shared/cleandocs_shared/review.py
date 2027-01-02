"""Human review: settings, quality rules, review records and decisions. Used by the review Lambda and the operations console.

Depends on boto3 and utils only (it is packaged into the Lambda).
Rows in the registry table:
  SETTINGS#NOTIFY / META      switches and email addresses (kept by delete-all)
  DOC#<id> / REVIEW#<rid>     one question to a person; removed together with the document
While a question is open the document keeps status PROCESSING and carries review_status=WAITING, so no service needs to know about reviews.
"""
from __future__ import annotations

import hashlib
import re
import secrets
import time
from typing import Any

from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from .utils import from_dynamo, iso, registry_doc_pk, registry_ingest_pk, to_dynamo

SETTINGS_KEY = {"PK": "SETTINGS#NOTIFY", "SK": "META"}
DEFAULTS: dict[str, Any] = {
    "ask_on_failure": False,     # a step failed or refused the file
    "ask_on_quality": False,     # the text was read badly
    "email_report": False,       # result of every ingestion
    "emails": [],
    "sender": "",                # empty: the first address
    "min_confidence": 80,        # Textract confidence, 0-100
    "min_chars": 50,             # fewer characters in the whole file count as "nothing readable"
    "wait_hours": 24,            # no answer in this time counts as declined
}
SWITCHES = ("ask_on_failure", "ask_on_quality", "email_report")
LIMITS = {"min_confidence": (1, 100), "min_chars": (0, 5000), "wait_hours": (1, 72)}
MAX_EMAILS, MAX_ASKS = 10, 3
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")

STAGE_NAMES = {"validation": "Validate", "archive": "Unzip", "manifest": "List files", "publish": "Queue files", "settle": "Wait for files", "normalization": "Convert",
               "cleaning": "Clean", "duplicate": "Duplicate check", "extraction": "Read text", "metadata": "Basics", "enrichment": "Label", "quality": "Quality check",
               "chunking": "Split", "embedding": "Publish", "vector-indexing": "Index", "reconciliation": "Verify", "entity-extraction": "Entities", "graph": "Graph"}
# What a person can do about a known problem. Trying again alone does not repair a bad file, and the message says so.
NEW_FILE = "Trying again will give the same result. Decline, then upload a corrected copy."
ADVICE = {
    "NO_TEXT_EXTRACTED": "No readable text was found. Trying again will give the same result. Decline, then upload a clearer scan or photo.",
    "ENCRYPTED_DOCUMENT": "The file has a password. Decline, remove the password and upload it again.",
    "ENCRYPTED_ARCHIVE": "The ZIP has a password. Decline, remove the password and upload it again.",
    "LEGACY_OFFICE_UNSUPPORTED": "Old Word and Excel files are not supported. Decline, save the file as .docx or .xlsx and upload it again.",
    "TEXTRACT_BUDGET_EXCEEDED": "The monthly limit for reading scans is used up. Raise TEXTRACT_MONTHLY_PAGE_CAP on the extraction service, then approve to try again.",
    "OCR_DISABLED": "Reading scans is switched off on the extraction service. Switch it on, then approve to try again.",
    "DECLINED_BY_REVIEWER": "Upload a clearer scan, or restart the file in the operations console to be asked again.",
    "WORKFLOW_ERROR": "A service did not answer correctly, even after automatic retries. Approve to try the step again.",
    **{c: NEW_FILE for c in ("CORRUPT_FILE", "PARSE_FAILED", "SIGNATURE_MISMATCH", "MIME_MISMATCH", "EMPTY_FILE", "FILE_TOO_LARGE", "PDF_TOO_MANY_PAGES", "PAGE_LIMIT_EXCEEDED",
                             "IMAGE_TOO_LARGE", "NOT_TEXT", "INVALID_XML", "INVALID_JSON", "NO_SUPPORTED_FILES", "ARCHIVE_LIMIT_EXCEEDED", "BOMB_SUSPECTED", "NO_CHUNKS",
                             "EXTENSION_NOT_ALLOWED", "UNSAFE_XML", "UNSAFE_ENTRY_PATH", "NOT_AN_ARCHIVE")},
}


# ------------------------------------------------------------------ settings
def get_settings(table: Any) -> dict[str, Any]:
    item = from_dynamo(table.get_item(Key=SETTINGS_KEY, ConsistentRead=True).get("Item") or {})
    return {k: item.get(k, v) for k, v in DEFAULTS.items()}


def clean_settings(new: dict[str, Any]) -> dict[str, Any]:
    """Validated settings, or ValueError with a message for the person."""
    s = {**DEFAULTS, **{k: v for k, v in new.items() if k in DEFAULTS}}
    s.update({k: bool(s[k]) for k in SWITCHES})
    s["emails"] = list(dict.fromkeys(e.strip().lower() for e in s["emails"] if e.strip()))
    s["sender"] = s["sender"].strip().lower()
    for e in [*s["emails"], *([s["sender"]] if s["sender"] else [])]:
        if not EMAIL_RE.match(e):
            raise ValueError(f"{e[:80]} is not a valid email address.")
    if len(s["emails"]) > MAX_EMAILS:
        raise ValueError(f"Use at most {MAX_EMAILS} email addresses.")
    if any(s[k] for k in SWITCHES) and not s["emails"]:
        raise ValueError("Add at least one email address before you switch something on.")
    for k, (lo, hi) in LIMITS.items():
        s[k] = int(s[k])
        if not lo <= s[k] <= hi:
            raise ValueError(f"{k.replace('_', ' ')} must be between {lo} and {hi}.")
    return s


def put_settings(table: Any, new: dict[str, Any]) -> dict[str, Any]:
    s = clean_settings(new)
    table.put_item(Item=to_dynamo({**SETTINGS_KEY, **s, "updated_at": iso()}))
    return s


# ------------------------------------------------------------------ quality
_BROKEN = re.compile(r"[\ufffd\ue000-\uf8ff\x00-\x08\x0e-\x1f]|\(cid:\d+\)")


def assess(extraction: dict[str, Any], settings: dict[str, Any]) -> tuple[list[str], dict[str, Any]]:
    """(reasons to ask a person, facts). `extraction` is the envelope written by extraction-service."""
    pages = (extraction.get("data") or {}).get("pages") or []
    texts = ["\n".join(b.get("text") or "" for b in p.get("blocks") or []) for p in pages]
    limit, chars = settings["min_confidence"], sum(len(t.strip()) for t in texts)
    scanned = [(p.get("page") or n + 1, float(p["ocr_confidence"])) for n, p in enumerate(pages) if p.get("ocr_confidence") is not None]
    low = [(n, c) for n, c in scanned if c < limit]
    empty = [pages[n].get("page") or n + 1 for n, t in enumerate(texts) if len(t.strip()) < 20]
    broken = sum(len(m) for m in _BROKEN.findall("\n".join(texts)))
    average = round(sum(c for _, c in scanned) / len(scanned), 1) if scanned else None
    facts = {"pages": len(pages), "characters": chars, "scanned_pages": len(scanned), "average_confidence": average, "required_confidence": limit}
    why = []
    if low:
        shown = ", ".join(f"page {n}: {c:.0f}%" for n, c in low[:6]) + (f" and {len(low) - 6} more" if len(low) > 6 else "")
        why.append(f"{len(low)} of {len(pages)} page(s) were read with less than {limit}% confidence ({shown}).")
    if chars < settings["min_chars"]:
        why.append(f"Only {chars} characters of text were found in the whole file.")
    elif len(empty) * 2 > len(pages):
        why.append(f"{len(empty)} of {len(pages)} pages have almost no text.")
    if chars and broken / chars > 0.05:
        why.append("Many characters are unreadable. The PDF probably uses a font that hides its real text.")
    return why, facts


# ------------------------------------------------------------------ review records
def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def review_key(doc: str, rid: str) -> dict[str, str]:
    return {"PK": registry_doc_pk(doc), "SK": f"REVIEW#{rid}"}


def get_review(table: Any, doc: str, rid: str) -> dict[str, Any] | None:
    item = table.get_item(Key=review_key(doc, rid), ConsistentRead=True).get("Item")
    return from_dynamo(item) if item else None


def list_reviews(table: Any, doc: str) -> list[dict[str, Any]]:
    r = table.query(KeyConditionExpression=Key("PK").eq(registry_doc_pk(doc)) & Key("SK").begins_with("REVIEW#"), ConsistentRead=True)
    return sorted((from_dynamo(i) for i in r["Items"]), key=lambda i: i["created_at"])


def public(r: dict[str, Any]) -> dict[str, Any]:
    """What a page may show: never the workflow token or the link hashes."""
    return {k: v for k, v in r.items() if k not in ("PK", "SK", "token", "links", "before")}


def new_links(emails: list[str]) -> tuple[dict[str, str], dict[str, str]]:
    """({email: secret}, {hash: email}). Each person gets an own link, so the record shows who decided; only hashes are stored."""
    plain = {e: secrets.token_urlsafe(32) for e in emails}
    return plain, {_hash(s): e for e, s in plain.items()}


def link_owner(r: dict[str, Any], secret: str) -> str | None:
    return (r.get("links") or {}).get(_hash(secret))


class ReviewClosed(Exception):
    """Somebody answered already, or the time is over."""


def decide(table: Any, sfn: Any, doc: str, rid: str, approve: bool, by: str) -> dict[str, Any]:
    """Records the first answer and wakes the workflow. A second answer raises ReviewClosed."""
    status = "APPROVED" if approve else "DECLINED"
    try:
        r = from_dynamo(table.update_item(
            Key=review_key(doc, rid), UpdateExpression="SET #s = :n, decided_by = :b, decided_at = :t",
            ConditionExpression="#s = :w AND expires_at > :now", ExpressionAttributeNames={"#s": "status"}, ReturnValues="ALL_NEW",
            ExpressionAttributeValues={":n": status, ":b": by, ":t": iso(), ":w": "WAITING", ":now": int(time.time())})["Attributes"])
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            raise ReviewClosed("This question was already answered, or its time is over.") from exc
        raise
    try:
        sfn.send_task_success(taskToken=r["token"], output='{"approved": %s}' % ("true" if approve else "false"))
    except ClientError as exc:
        code = exc.response["Error"]["Code"]
        if code in ("TaskTimedOut", "TaskDoesNotExist", "InvalidToken"):
            set_review(table, doc, rid, status="EXPIRED")
            clear_flag(table, doc)
            raise ReviewClosed("The workflow is no longer waiting. It was stopped, or its time is over.") from exc
        table.update_item(Key=review_key(doc, rid), UpdateExpression="SET #s = :w REMOVE decided_by, decided_at",      # let the person try again
                          ExpressionAttributeNames={"#s": "status"}, ExpressionAttributeValues={":w": "WAITING"})
        raise
    return r


def set_review(table: Any, doc: str, rid: str, **fields: Any) -> None:
    table.update_item(Key=review_key(doc, rid), UpdateExpression="SET " + ", ".join(f"#{i} = :{i}" for i in range(len(fields))), ConditionExpression="attribute_exists(PK)",
                      ExpressionAttributeNames={f"#{i}": k for i, k in enumerate(fields)}, ExpressionAttributeValues={f":{i}": to_dynamo(v) for i, v in enumerate(fields.values())})


def clear_flag(table: Any, doc: str) -> None:
    table.update_item(Key={"PK": registry_doc_pk(doc), "SK": "META"}, UpdateExpression="REMOVE review_status, review_id", ConditionExpression="attribute_exists(PK)")


def cancel_open(table: Any, doc: str) -> None:
    """The file was stopped in the console: its open question is void."""
    for r in list_reviews(table, doc):
        if r["status"] == "WAITING":
            set_review(table, doc, r["review_id"], status="CANCELLED", decided_at=iso())
            clear_flag(table, doc)


# ------------------------------------------------------------------ document state around a review
_STATE = ("status", "error_code", "error_message", "rejection_code", "rejection_message")


def _write_state(table: Any, doc: str, ing: str, state: dict[str, Any], extra: dict[str, Any]) -> None:
    for key, more in (({"PK": registry_doc_pk(doc), "SK": "META"}, extra), ({"PK": registry_ingest_pk(ing), "SK": f"DOC#{doc}"}, {})):
        values = {**{k: state.get(k) for k in _STATE}, **more, "updated_at": iso()}
        put = {k: v for k, v in values.items() if v is not None}
        gone = [k for k, v in values.items() if v is None]
        names = {f"#{i}": k for i, k in enumerate([*put, *gone])}
        expr = "SET " + ", ".join(f"#{i} = :{i}" for i in range(len(put))) + (" REMOVE " + ", ".join(f"#{len(put) + i}" for i in range(len(gone))) if gone else "")
        try:
            table.update_item(Key=key, UpdateExpression=expr, ConditionExpression="attribute_exists(PK)", ExpressionAttributeNames=names,
                              ExpressionAttributeValues={f":{i}": to_dynamo(v) for i, v in enumerate(put.values())})
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise


def hold(table: Any, doc: dict[str, Any], rid: str) -> None:
    _write_state(table, doc["document_id"], doc["ingestion_id"], {"status": "PROCESSING"}, {"review_status": "WAITING", "review_id": rid})


def release(table: Any, r: dict[str, Any], approved: bool) -> None:
    """Approved: work goes on. Declined: a refused file gets its own error back, a badly read file is marked as declined."""
    state: dict[str, Any] = {"status": "PROCESSING"}
    if not approved:
        before = r.get("before") or {}
        if r["kind"] == "quality":
            state = {"status": "FAILED", "error_code": "DECLINED_BY_REVIEWER", "error_message": "the text quality was not accepted"}
        elif before.get("status") not in (None, "PROCESSING"):
            state = before
    _write_state(table, r["document_id"], r["ingestion_id"], state, {"review_status": None, "review_id": None})
