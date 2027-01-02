"""Turns Step Functions history and the audit trail into the circles on the page. Pure functions: no AWS calls here."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

# key, label on the page, Step Functions state, audit-trail service
FILE_STAGES = [
    ("validation", "Validate", "Validation"), ("normalization", "Convert", "Normalization"), ("cleaning", "Clean", "Cleaning"),
    ("duplicate", "Duplicate", "Duplicate"), ("extraction", "Read text", "Extraction"), ("metadata", "Basics", "Metadata"),
    ("enrichment", "Label", "Enrichment"), ("quality", "Check", "QualityCheck"), ("chunking", "Split", "Chunking"), ("embedding", "Publish", "Embedding"),
    ("entity-extraction", "Entities", "EntityExtraction"), ("graph", "Graph", "Graph"),
]
SOFT = {"enrichment", "quality", "entity-extraction", "graph"}   # a failure here never fails the file
RUN_STAGES = [("upload", "Upload"), ("validation", "Validate"), ("archive", "Unzip"), ("manifest", "List files"), ("files", "Process files"),
              ("vector-indexing", "Index"), ("reconciliation", "Verify")]
ENDED = {"SUCCEEDED", "FAILED", "TIMED_OUT", "ABORTED"}


def _iso(t: Any) -> str | None:
    if isinstance(t, datetime):
        return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return t


def walk(events: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """{state name: {entered, exited, tries, rounds, failed_last, error}} for every state that was entered."""
    out: dict[str, dict[str, Any]] = {}
    cur: str | None = None
    for e in events:
        kind = e["type"]
        if kind.endswith("StateEntered"):
            cur = e["stateEnteredEventDetails"]["name"]
            s = out.setdefault(cur, {"entered": _iso(e["timestamp"]), "tries": 0, "rounds": 0})
            s.update(exited=None, failed_last=False, error=None, rounds=s["rounds"] + 1, round_tries=0)
        elif kind.endswith("StateExited"):
            name = e["stateExitedEventDetails"]["name"]
            if name in out:
                out[name]["exited"] = _iso(e["timestamp"])
        elif cur and kind == "TaskScheduled":
            out[cur]["round_tries"] += 1
            if out[cur]["round_tries"] > 1:
                out[cur]["tries"] += 1          # retries, over all rounds
            out[cur]["failed_last"] = False
        elif cur and kind in ("TaskFailed", "TaskTimedOut", "TaskSubmitFailed"):
            out[cur]["failed_last"] = True
            d = e.get("taskFailedEventDetails") or e.get("taskTimedOutEventDetails") or {}
            out[cur]["error"] = d.get("error") or kind
    return out


def _from_states(ready: dict | None, work: dict | None, execution: str) -> tuple[str, int]:
    """(status, retries) of one stage from its '...Ready' state and its work state."""
    retries = (work or {}).get("tries", 0)
    if ready and work and ready["entered"] > work["entered"]:      # the step runs again after an approval
        work = None
    if work:
        if work["exited"]:
            return ("FAILED" if work["failed_last"] else "COMPLETED"), retries
        if execution in ENDED:
            return ("STOPPED" if execution == "ABORTED" else "FAILED"), retries
        return ("RETRYING" if work["failed_last"] or work["round_tries"] > 1 else "RUNNING"), retries
    if ready:
        if ready["exited"]:
            return ("FAILED" if ready["failed_last"] else "RUNNING" if execution not in ENDED else "STOPPED"), retries
        return ("WAKING" if execution not in ENDED else "STOPPED"), retries
    return ("PENDING" if execution not in ENDED else "NOT_RUN"), retries


def latest_trail(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Newest terminal audit row per service."""
    out: dict[str, dict[str, Any]] = {}
    for r in sorted(rows, key=lambda r: r["SK"]):
        if r.get("status") in ("COMPLETED", "FAILED", "SKIPPED", "NOT_IMPLEMENTED"):
            out[r["service_name"].removesuffix("-service")] = r
    return out


def _stage(key: str, label: str, status: str, retries: int = 0, row: dict | None = None, started: str | None = None,
           ended: str | None = None, error: str | None = None) -> dict[str, Any]:
    if row and status == "COMPLETED" and row["status"] == "SKIPPED":
        status = "SKIPPED"
    return {"key": key, "label": label, "status": status, "retries": retries, "started": started, "ended": ended,
            "ms": (row or {}).get("duration_ms"), "error": (row or {}).get("error_code") if status == "FAILED" and row else error if status == "FAILED" else None,
            "soft": key in SOFT}


def file_stages(events: list[dict[str, Any]], execution: str | None, trail: dict[str, dict[str, Any]], waiting: str = "PENDING",
                review_stage: str | None = None) -> list[dict[str, Any]]:
    """`review_stage`: the step that waits for a person right now."""
    states = walk(events)
    out = []
    for key, label, state in FILE_STAGES:
        ready, work = states.get(f"{state}Ready"), states.get(state)
        status, retries = _from_states(ready, work, execution) if execution else (waiting, 0)
        if key == review_stage:
            status = "REVIEW"
        out.append(_stage(key, label, status, retries, trail.get(key) if work else None, (ready or work or {}).get("entered"),
                          (work or ready or {}).get("exited"), (work or ready or {}).get("error")))
    return out


def file_status(doc: dict[str, Any], execution: str | None, paused: bool) -> str:
    s = doc.get("status", "PROCESSING")
    if doc.get("error_code") == "STOPPED_BY_USER" and s == "FAILED":
        return "STOPPED"
    if s != "PROCESSING":
        return s
    if execution == "RUNNING":
        return "REVIEW" if doc.get("review_status") == "WAITING" else "RUNNING"
    if doc.get("stage") in ("INDEX_READY", "INDEXED"):
        return "INDEXING"
    return "PAUSED" if paused else "QUEUED"


def run_stages(events: list[dict[str, Any]], execution: str | None, trail: dict[str, dict[str, Any]], files: list[dict[str, Any]],
               is_archive: bool, restarted: bool = False, restart_running: bool = False, review_stage: str | None = None) -> list[dict[str, Any]]:
    """The seven circles of a whole ingestion. After a restart the last three come from the audit trail, not from the old workflow."""
    st = walk(events)
    ex = execution or "PENDING"
    out = [_stage("upload", "Upload", "COMPLETED", 0, trail.get("upload"))]
    for key, label, state in (("validation", "Validate", "Validation"), ("archive", "Unzip", "Archive"), ("manifest", "List files", "Manifest")):
        status, n = _from_states(st.get(f"{state}Ready"), st.get(state), ex)
        if key == "archive" and not is_archive and st.get("Validation", {}).get("exited"):
            status = "NOT_RUN"
        w = st.get(state) or {}
        out.append(_stage(key, label, status, n, trail.get(key) if w else None, w.get("entered"), w.get("exited"), w.get("error")))
    done = [f for f in files if f["status"] in ("COMPLETED", "PARTIAL", "DUPLICATE", "REJECTED", "FAILED", "STOPPED", "INDEXING")]
    bad = [f for f in files if f["status"] in ("FAILED", "STOPPED", "REJECTED")]
    if not files:
        fs = "PENDING" if ex not in ENDED else "NOT_RUN"
    elif len(done) == len(files):
        fs = "FAILED" if len(bad) == len(files) else "PARTIAL" if bad else "COMPLETED"
    else:
        fs = next((s for s in ("RUNNING", "REVIEW", "PAUSED") if any(f["status"] == s for f in files)), "QUEUED")
    out.append({**_stage("files", "Process files", fs), "done": len(done), "total": len(files)})
    tail_ex = ex
    for key, label, ready, work_names in (("vector-indexing", "Index", "VectorIndexingReady", ("IndexStart", "IndexPoll")),
                                          ("reconciliation", "Verify", "ReconciliationReady", ("Reconcile",))):
        if restarted:
            row = trail.get(key)
            status = "PENDING" if restart_running and not row else (row or {}).get("status", "NOT_RUN")
            out.append(_stage(key, label, status, 0, row))
            continue
        first, last = st.get(work_names[0]), st.get(work_names[-1])
        status, n = _from_states(st.get(ready), first, tail_ex)
        later = "ReconcileAfterIndex" if key == "vector-indexing" else "RollUpReady"
        if status == "COMPLETED" and later not in st:      # started, but still polling
            status = "RUNNING" if tail_ex not in ENDED else "STOPPED" if tail_ex == "ABORTED" else "FAILED"
        if key == "vector-indexing" and status == "PENDING" and later in st:
            status = "NOT_RUN"
        out.append(_stage(key, label, status, n, trail.get(key) if first else None, (first or {}).get("entered"),
                          (last or {}).get("exited"), (first or {}).get("error")))
    for s in out:
        if s["key"] == review_stage or (review_stage in ("publish", "settle") and s["key"] == "files"):
            s["status"] = "REVIEW"
    return out


def run_status(ing: dict[str, Any], execution: str | None, files: list[dict[str, Any]], paused: bool, restart_running: bool, root_review: bool = False) -> str:
    if restart_running:
        return "RESTARTED"
    if execution == "RUNNING":
        if root_review or any(f["status"] == "REVIEW" for f in files):
            return "REVIEW"
        waiting = [f for f in files if f["status"] in ("PAUSED", "QUEUED")]
        return "PAUSED" if paused and waiting and not any(f["status"] == "RUNNING" for f in files) else "RUNNING"
    if execution == "ABORTED" and not ing.get("restarted_at"):
        return "TERMINATED"
    s = ing.get("status", "PROCESSING")
    if s == "PROCESSING":
        return {"TIMED_OUT": "FAILED", "FAILED": "FAILED"}.get(execution or "", "RUNNING" if execution is None else s)
    return s
