"""Generates the two Step Functions (Standard) definitions as JSON.

Why generated: every Render service call is the same two-state pattern (readiness GET with retries, then POST), and a
hand-written definition of ~100 states would drift. Account-specific values use ${Placeholders} that CloudFormation
fills via DefinitionSubstitutions; service URLs are literal and come from --url-template at build time.

Notes on limits (checked against AWS docs): an HTTP Task cannot run longer than 60 s, so every service call is bounded
(OCR is batched) and long waits are Wait+Choice loops; state input/output is capped at 256 KiB, so each stage keeps only
its small `status` and `result` summary.
"""
from __future__ import annotations

from typing import Any

HTTP = "arn:aws:states:::http:invoke"
BUSINESS = [f"States.Http.StatusCode.{c}" for c in (404, 409, 415, 422)]
TRANSIENT = ["States.Timeout"] + [f"States.Http.StatusCode.{c}" for c in (429, 502, 503, 504)]
CONN = {"ConnectionArn": "${ConnectionArn}"}
LAMBDA = "arn:aws:states:::lambda:invoke"
LAMBDA_RETRY = [{"ErrorEquals": ["Lambda.ServiceException", "Lambda.AWSLambdaException", "Lambda.SdkClientException", "Lambda.TooManyRequestsException"],
                 "IntervalSeconds": 2, "BackoffRate": 2.0, "MaxAttempts": 5, "JitterStrategy": "FULL"}]

FILE_STAGES = ["validation", "normalization", "cleaning", "duplicate", "extraction", "metadata", "chunking", "embedding"]
OPTIONAL_STAGES = ["entity-extraction", "graph"]
SOFT_BEFORE = {"chunking": "enrichment"}   # soft stage placed before this required stage: its failure never fails the document


def _retry(interval: int, backoff: float, attempts: int, errors: list[str] | None = None) -> dict[str, Any]:
    return {"ErrorEquals": errors or ["States.ALL"], "IntervalSeconds": interval, "BackoffRate": backoff,
            "MaxAttempts": attempts, "JitterStrategy": "FULL"}


def _label(service: str) -> str:
    return "".join(p.capitalize() for p in service.split("-"))


class Builder:
    def __init__(self, urls: dict[str, str]) -> None:
        self.urls = urls
        self.states: dict[str, Any] = {}

    def add(self, name: str, state: dict[str, Any]) -> str:
        assert name not in self.states, f"duplicate state {name}"
        self.states[name] = state
        return name

    # ---- Render service calls ----
    def ready(self, service: str, next_: str, catch_to: str | None, attempts: int = 8, name: str | None = None) -> str:
        name = name or f"{_label(service)}Ready"
        state: dict[str, Any] = {
            "Type": "Task", "Resource": HTTP, "TimeoutSeconds": 60, "ResultPath": None,
            "Parameters": {"ApiEndpoint": f"{self.urls[service]}/health/ready", "Method": "GET", "Authentication": CONN},
            # a sleeping free instance needs about a minute; this retry budget (~12 min at 8 attempts) absorbs it
            "Retry": [_retry(15, 1.5, attempts)], "Next": next_,
        }
        if catch_to:
            state["Catch"] = [{"ErrorEquals": ["States.ALL"], "ResultPath": "$.error", "Next": catch_to}]
        return self.add(name, state)

    def call(self, service: str, stage: str, next_: str, *, context: dict[str, str], parameters: dict[str, Any] | None = None,
             on_business: str | None, on_error: str, path: str = "/api/v1/process", method: str = "POST",
             retry: dict[str, Any] | None = None, result_path: str | None = None, selector: dict[str, str] | None = None,
             name: str | None = None, endpoint_format: tuple[str, list[str]] | None = None, body: bool = True,
             key_path: str = "$.document_id") -> str:
        params: dict[str, Any] = {"Method": method, "Authentication": CONN,
                                  "Headers": {"Content-Type": "application/json", "X-Trace-Id.$": "$.trace_id",
                                              "Idempotency-Key.$": f"States.Format('{{}}-{stage}', {key_path})"}}
        if endpoint_format:
            fmt, args = endpoint_format
            params["ApiEndpoint.$"] = f"States.Format('{fmt}', {', '.join(args)})"
        else:
            params["ApiEndpoint"] = f"{self.urls[service]}{path}"
        if body and method == "POST":
            params["RequestBody"] = {"context": context, "parameters": parameters or {}}
        state: dict[str, Any] = {
            "Type": "Task", "Resource": HTTP, "TimeoutSeconds": 60, "Parameters": params,
            "ResultSelector": selector or {"status.$": "$.ResponseBody.status", "result.$": "$.ResponseBody.result"},
            "ResultPath": result_path or f"$.stages.{stage}",
            "Retry": [retry or _retry(10, 2.0, 5, TRANSIENT)], "Next": next_,
        }
        catch = []
        if on_business:
            catch.append({"ErrorEquals": BUSINESS, "ResultPath": "$.error", "Next": on_business})
        catch.append({"ErrorEquals": ["States.ALL"], "ResultPath": "$.error", "Next": on_error})
        state["Catch"] = catch
        return self.add(name or _label(stage), state)


    # ---- review Lambda ----
    def review(self, name: str, payload: dict[str, Any], next_: str, on_error: str, result_path: str | None, **more: Any) -> str:
        """One call of the review Lambda. It is never allowed to break a workflow: every error continues as if nobody was asked."""
        return self.add(name, {
            "Type": "Task", "Resource": LAMBDA, "TimeoutSeconds": 90, "Parameters": {"FunctionName": "${ReviewArn}", "Payload": payload},
            **({"ResultSelector": {"v.$": "$.Payload"}, "ResultPath": result_path} if result_path else {"ResultPath": None}),
            "Retry": LAMBDA_RETRY, "Catch": [{"ErrorEquals": ["States.ALL"], "ResultPath": "$.review_error", "Next": on_error}], "Next": next_, **more})

    def human_review(self, *, resume: dict[str, str], refused: str, failed: str, attempt: dict[str, Any], gate: bool) -> None:
        """Ask -> free the lock -> wait for a person -> apply the answer -> go back to the failed step, or stop.

        `resume`: step -> state to continue at after an approval. `refused` / `failed`: where a declined (or never asked) document goes.
        """
        doc = {"document_id.$": "$.document_id"}
        for name, rejected, otherwise in (("AskFailure", False, failed), ("AskRefusal", True, refused)):
            self.review(name, {"action": "ask", **doc, **attempt, "stage.$": "$.failed_stage", "rejected": rejected, "error.$": "$.error"},
                        "ReviewNeeded", otherwise, "$.review")
        self.add("ReviewNeeded", {"Type": "Choice", "Choices": [{"Variable": "$.review.v.needed", "BooleanEquals": True, "Next": "HoldRelease" if gate else "WaitForDecision"}],
                                  "Default": "NotApproved"})
        self.add("NotApproved", {"Type": "Choice", "Choices": [{"Variable": "$.review.v.rejected", "BooleanEquals": True, "Next": refused}], "Default": failed})
        if gate:                                              # other files run while this one waits
            for name, source, next_ in (("HoldRelease", "ReleaseGate", "HoldNudge"), ("HoldNudge", "NudgeDispatcher", "WaitForDecision")):
                self.add(name, {"Type": "Task", "Resource": self.states[source]["Resource"], "ResultPath": None, "Parameters": self.states[source]["Parameters"],
                                "Catch": [{"ErrorEquals": ["States.ALL"], "ResultPath": None, "Next": next_}], "Next": next_})
        who = {**doc, "id.$": "$.review.v.id"}
        self.add("WaitForDecision", {
            "Type": "Task", "Resource": LAMBDA + ".waitForTaskToken", "TimeoutSecondsPath": "$.review.v.wait_seconds",
            "Parameters": {"FunctionName": "${ReviewArn}", "Payload": {"action": "open", **who, "token.$": "$$.Task.Token"}},
            "ResultPath": "$.decision", "Retry": LAMBDA_RETRY,
            "Catch": [{"ErrorEquals": ["States.ALL"], "ResultPath": "$.review_error", "Next": "CloseUnanswered"}], "Next": "CloseReview"})
        self.review("CloseUnanswered", {"action": "close", **who, "approved": False}, "NotApproved", "NotApproved", None)
        self.review("CloseReview", {"action": "close", **who, "approved.$": "$.decision.approved"}, "Approved", "Approved", None)
        cont = "TakeGate" if gate else "ResumeAt"
        self.add("Approved", {"Type": "Choice", "Choices": [{"Variable": "$.decision.approved", "BooleanEquals": True, "Next": cont}], "Default": "NotApproved"})
        if gate:
            self.review("TakeGate", {"action": "take_gate", **doc, "execution.$": "$$.Execution.Id"}, "GateTaken", "GateWait", "$.gate")
            self.add("GateTaken", {"Type": "Choice", "Choices": [{"Variable": "$.gate.v.taken", "BooleanEquals": True, "Next": "ResumeAt"}], "Default": "GateWait"})
            self.add("GateWait", {"Type": "Wait", "Seconds": 30, "Next": "TakeGate"})
        self.add("ResumeAt", {"Type": "Choice", "Choices": [{"Variable": "$.review.v.resume", "StringEquals": k, "Next": v} for k, v in resume.items()], "Default": "NotApproved"})

    def failed(self, prefix: str, stage: str, label: str, to: str) -> str:
        return self.add(f"{prefix}{label}", {"Type": "Pass", "Result": stage, "ResultPath": "$.failed_stage", "Next": to})


def file_workflow(urls: dict[str, str], duplicate_policy_ref: str = "${DuplicatePolicy}") -> dict[str, Any]:
    b = Builder(urls)
    ctx = {"document_id.$": "$.document_id", "ingestion_id.$": "$.ingestion_id", "parent_document_id.$": "$.parent_document_id",
           "trace_id.$": "$.trace_id", "workflow_execution_id.$": "$$.Execution.Id"}

    # ---- terminal / cleanup states ----
    b.add("ReleaseGate", {
        "Type": "Task", "Resource": "arn:aws:states:::dynamodb:updateItem", "ResultPath": None,
        "Parameters": {"TableName": "${RegistryTable}", "Key": {"PK": {"S": "GATE#GLOBAL"}, "SK": {"S": "LOCK"}},
                       "UpdateExpression": "REMOVE holder_document_id, workflow_arn, lease_expires_at",
                       "ConditionExpression": "holder_document_id = :d",
                       "ExpressionAttributeValues": {":d": {"S.$": "$.document_id"}}},
        "Catch": [{"ErrorEquals": ["DynamoDB.ConditionalCheckFailedException"], "ResultPath": None, "Next": "NudgeDispatcher"},
                  {"ErrorEquals": ["States.ALL"], "ResultPath": None, "Next": "NudgeDispatcher"}],  # lease expiry is the backstop
        "Next": "NudgeDispatcher"})
    b.add("NudgeDispatcher", {
        "Type": "Task", "Resource": "arn:aws:states:::lambda:invoke", "ResultPath": None,
        "Parameters": {"FunctionName": "${DispatcherArn}", "InvocationType": "Event", "Payload": {"source": "file-workflow"}},
        "Catch": [{"ErrorEquals": ["States.ALL"], "ResultPath": None, "Next": "Done"}],  # the schedule is the fallback
        "Next": "Done"})
    b.add("Done", {"Type": "Succeed"})
    # expected rejections (4xx): the service already recorded the reason; free the gate and end quietly
    b.add("BusinessFailure", {"Type": "Pass", "Next": "ReleaseGate"})
    # unexpected failures: mark the member, leave a replay record in the DLQ, free the gate, fail the execution
    b.add("MarkDocFailed", {
        "Type": "Task", "Resource": HTTP, "TimeoutSeconds": 60, "ResultPath": None,
        "Parameters": {"ApiEndpoint.$": f"States.Format('{urls['manifest']}/api/v1/ingestions/{{}}/documents/{{}}/state', $.ingestion_id, $.document_id)",
                       "Method": "POST", "Authentication": CONN, "Headers": {"Content-Type": "application/json"},
                       "RequestBody": {"status": "FAILED", "error_code": "WORKFLOW_ERROR"}},
        "Retry": [_retry(15, 1.5, 6)], "Catch": [{"ErrorEquals": ["States.ALL"], "ResultPath": None, "Next": "WriteReplayRecord"}],
        "Next": "WriteReplayRecord"})
    b.add("WriteReplayRecord", {
        "Type": "Task", "Resource": "arn:aws:states:::sqs:sendMessage", "ResultPath": None,
        "Parameters": {"QueueUrl": "${DlqUrl}", "MessageBody": {
            "type": "workflow_failure", "document_id.$": "$.document_id", "ingestion_id.$": "$.ingestion_id",
            "failed_stage.$": "$.failed_stage", "attempt.$": "$.attempt", "execution_id.$": "$$.Execution.Id",
            "error.$": "$.error"}},
        "Catch": [{"ErrorEquals": ["States.ALL"], "ResultPath": None, "Next": "ReleaseGateAfterFailure"}],
        "Next": "ReleaseGateAfterFailure"})
    b.add("ReleaseGateAfterFailure", {
        "Type": "Task", "Resource": "arn:aws:states:::dynamodb:updateItem", "ResultPath": None,
        "Parameters": b.states["ReleaseGate"]["Parameters"],
        "Catch": [{"ErrorEquals": ["States.ALL"], "ResultPath": None, "Next": "NudgeAfterFailure"}], "Next": "NudgeAfterFailure"})
    b.add("NudgeAfterFailure", {
        "Type": "Task", "Resource": "arn:aws:states:::lambda:invoke", "ResultPath": None,
        "Parameters": b.states["NudgeDispatcher"]["Parameters"],
        "Catch": [{"ErrorEquals": ["States.ALL"], "ResultPath": None, "Next": "WorkflowFailed"}], "Next": "WorkflowFailed"})
    b.add("WorkflowFailed", {"Type": "Fail", "Error": "FileWorkflowFailed", "Cause": "a stage failed; see the audit trail and DLQ replay record"})

    # ---- a person may decide before a failed or badly read file is given up (all switches off: nobody is asked) ----
    b.human_review(resume={**{st: f"{_label(st)}Ready" for st in FILE_STAGES}, "quality": "ChunkingReady"}, refused="BusinessFailure", failed="MarkDocFailed",
                   attempt={"attempt.$": "$.attempt"}, gate=True)

    # ---- optional branch (never fails the document) ----
    nxt = "ReleaseGate"
    for stage in reversed(OPTIONAL_STAGES):
        proc = b.call(stage, stage, nxt, context=ctx, on_business=nxt, on_error=nxt)
        b.states[proc]["Catch"] = [{"ErrorEquals": ["States.ALL"], "ResultPath": "$.optional_error", "Next": nxt}]
        rdy = b.ready(stage, proc, None, attempts=5)
        b.states[rdy]["Catch"] = [{"ErrorEquals": ["States.ALL"], "ResultPath": "$.optional_error", "Next": nxt}]
        nxt = rdy
    optional_start = nxt

    # ---- required stages, built back to front ----
    nxt = optional_start
    for stage in reversed(FILE_STAGES):
        svc = stage
        params = {"duplicate_policy": duplicate_policy_ref} if stage == "duplicate" else None
        fail, refused = b.failed("Failed", stage, _label(stage), "AskFailure"), b.failed("Refused", stage, _label(stage), "AskRefusal")
        proc_next = nxt
        if stage == "duplicate":
            b.add("IsDuplicate", {"Type": "Choice", "Choices": [
                {"Variable": "$.stages.duplicate.result.skip_remaining", "BooleanEquals": True, "Next": "ReleaseGate"}],
                "Default": nxt})
            proc_next = "IsDuplicate"
        if stage == "extraction":
            b.add("ExtractionDone", {"Type": "Choice", "Choices": [
                {"And": [{"Variable": "$.stages.extraction.result.complete", "IsPresent": True},
                         {"Variable": "$.stages.extraction.result.complete", "BooleanEquals": False}], "Next": "Extraction"}],
                "Default": nxt})
            proc_next = "ExtractionDone"
        proc = b.call(svc, stage, proc_next, context=ctx, parameters=params, on_business=refused, on_error=fail)
        nxt = b.ready(svc, proc, fail)
        if stage == "chunking":                               # last stop before the text becomes searchable
            b.add("QualityOk", {"Type": "Choice", "Choices": [{"Variable": "$.review.v.needed", "BooleanEquals": True, "Next": "ReviewNeeded"}], "Default": nxt})
            nxt = b.review("QualityCheck", {"action": "check", "document_id.$": "$.document_id", "attempt.$": "$.attempt"}, "QualityOk", nxt, "$.review")
        if stage in SOFT_BEFORE:
            soft = SOFT_BEFORE[stage]
            sproc = b.call(soft, soft, nxt, context=ctx, on_business=nxt, on_error=nxt)
            b.states[sproc]["Catch"] = [{"ErrorEquals": ["States.ALL"], "ResultPath": "$.optional_error", "Next": nxt}]
            srdy = b.ready(soft, sproc, None, attempts=5)
            b.states[srdy]["Catch"] = [{"ErrorEquals": ["States.ALL"], "ResultPath": "$.optional_error", "Next": nxt}]
            nxt = srdy
    return {"Comment": "CleanDocs file workflow (one document at a time, guarded by the DynamoDB gate)",
            "StartAt": nxt, "States": b.states}


def ingestion_workflow(urls: dict[str, str], max_settle_polls: int = 240, max_index_polls: int = 120) -> dict[str, Any]:
    b = Builder(urls)
    ctx_ing = {"ingestion_id.$": "$.ingestion_id", "trace_id.$": "$.trace_id", "workflow_execution_id.$": "$$.Execution.Id"}
    ctx_doc = {"document_id.$": "$.document_id", **ctx_ing}
    status_selector = {"status.$": "$.ResponseBody.status", "all_settled.$": "$.ResponseBody.all_settled",
                       "index_ready_files.$": "$.ResponseBody.index_ready_files", "pending_files.$": "$.ResponseBody.pending_files",
                       "all_terminal.$": "$.ResponseBody.all_terminal", "counts.$": "$.ResponseBody.counts"}
    status_ep = (f"{urls['manifest']}/api/v1/ingestions/{{}}", ["$.ingestion_id"])

    b.add("IngestionDone", {"Type": "Succeed"})
    b.add("WorkflowFailed", {"Type": "Fail", "Error": "IngestionWorkflowFailed", "Cause": "a step failed; see the registry and audit trail"})
    b.add("WorkflowTimedOut", {"Type": "Fail", "Error": "IngestionTimedOut", "Cause": "documents did not settle or index within the polling cap"})
    for name, outcome, then in (("SendReport", "finished", "IngestionDone"), ("IngestionFailed", "failed", "WorkflowFailed"), ("TimedOut", "timeout", "WorkflowTimedOut")):
        b.review(name, {"action": "report", "ingestion_id.$": "$.ingestion_id", "outcome": outcome}, then, then, None)     # email report, when switched on
    # roll-up writes the ingestion (and archive) status; also used on every exit path
    rollup_call = b.call("manifest", "rollup", "SendReport", context=ctx_ing, method="GET", on_business=None, on_error="IngestionFailed",
                         result_path="$.final", selector=status_selector, endpoint_format=status_ep, name="RollUp", body=False,
                         key_path="$.ingestion_id")
    b.ready("manifest", rollup_call, "IngestionFailed", name="RollUpReady")  # every exit path rolls up first
    b.add("RollUpRejected", {"Type": "Pass", "Next": "RollUpReady"})
    b.add("MarkIngestionFailed", {
        "Type": "Task", "Resource": HTTP, "TimeoutSeconds": 60, "ResultPath": None,
        "Parameters": {"ApiEndpoint.$": f"States.Format('{urls['manifest']}/api/v1/ingestions/{{}}/documents/{{}}/state', $.ingestion_id, $.document_id)",
                       "Method": "POST", "Authentication": CONN, "Headers": {"Content-Type": "application/json"},
                       "RequestBody": {"status": "FAILED", "error_code": "WORKFLOW_ERROR"}},
        "Retry": [_retry(15, 1.5, 6)], "Catch": [{"ErrorEquals": ["States.ALL"], "ResultPath": None, "Next": "IngestionFailed"}],
        "Next": "IngestionFailed"})

    b.human_review(resume={"validation": "ValidationReady", "archive": "ArchiveReady", "manifest": "ManifestReady", "publish": "PublishFiles", "settle": "SettlePoll",
                           "vector-indexing": "VectorIndexingReady"}, refused="RollUpRejected", failed="MarkIngestionFailed", attempt={"attempt": 1}, gate=False)
    fail = {st: b.failed("Failed", st, _label(st), "AskFailure") for st in ("validation", "archive", "manifest", "publish", "settle", "vector-indexing")}
    refused = {st: b.failed("Refused", st, _label(st), "AskRefusal") for st in ("validation", "archive", "manifest")}

    # ---- index phase ----
    # ---- reconcile: evidence-based final statuses (time-budgeted; loops while the service reports complete=false) ----
    b.add("ReconcileAfterIndex", {"Type": "Pass", "Next": "ReconciliationReady"})
    b.add("ReconcileMore", {"Type": "Choice", "Choices": [
        {"Variable": "$.reconciliation.result.complete", "BooleanEquals": False, "Next": "Reconcile"}], "Default": "RollUpReady"})
    b.call("reconciliation", "reconcile", "ReconcileMore", context=ctx_ing, on_business="RollUpReady", on_error="RollUpReady",
           result_path="$.reconciliation", retry=_retry(10, 2.0, 5, TRANSIENT), name="Reconcile", key_path="$.ingestion_id")
    b.ready("reconciliation", "Reconcile", "RollUpReady", name="ReconciliationReady")  # a reconciliation outage must not hide the roll-up
    b.add("IndexWait", {"Type": "Wait", "Seconds": 60, "Next": "IndexPoll"})
    b.add("IndexCount", {"Type": "Pass", "Parameters": {"count.$": "States.MathAdd($.index.count, 1)"}, "ResultPath": "$.index", "Next": "IndexWait"})
    b.add("IndexRunning", {"Type": "Choice", "Choices": [
        {"Variable": "$.indexing.state", "StringEquals": "RUNNING", "Next": "IndexCapCheck"}], "Default": "ReconcileAfterIndex"})
    b.add("IndexCapCheck", {"Type": "Choice", "Choices": [
        {"Variable": "$.index.count", "NumericGreaterThanEquals": max_index_polls, "Next": "TimedOut"}], "Default": "IndexCount"})
    b.call("vector-indexing", "index-poll", "IndexRunning", context={}, method="POST", on_business=None, on_error=fail["vector-indexing"],
           result_path="$.indexing", selector={"state.$": "$.ResponseBody.state"}, name="IndexPoll", body=False, key_path="$.ingestion_id",
           endpoint_format=(f"{urls['vector-indexing']}/api/v1/ingestions/{{}}/index/poll", ["$.ingestion_id"]))
    b.add("IndexInit", {"Type": "Pass", "Result": {"count": 0}, "ResultPath": "$.index", "Next": "IndexWait"})
    idx_start = b.call("vector-indexing", "index-start", "IndexInit", context=ctx_ing, on_business=None, on_error=fail["vector-indexing"],
                       retry=_retry(30, 1.5, 10, TRANSIENT), name="IndexStart", key_path="$.ingestion_id")
    idx_ready = b.ready("vector-indexing", idx_start, fail["vector-indexing"])
    b.add("ShouldIndex", {"Type": "Choice", "Choices": [
        {"Variable": "$.settle.index_ready_files", "NumericGreaterThan": 0, "Next": idx_ready}], "Default": "ReconcileAfterIndex"})

    # ---- wait for files to settle ----
    b.add("SettleCapCheck", {"Type": "Choice", "Choices": [
        {"Variable": "$.settle_poll.count", "NumericGreaterThanEquals": max_settle_polls, "Next": "TimedOut"}], "Default": "SettleCount"})
    b.add("SettleCount", {"Type": "Pass", "Parameters": {"count.$": "States.MathAdd($.settle_poll.count, 1)"},
                          "ResultPath": "$.settle_poll", "Next": "SettleWait"})
    b.add("SettleWait", {"Type": "Wait", "Seconds": 60, "Next": "SettlePoll"})
    b.add("Settled", {"Type": "Choice", "Choices": [
        {"Variable": "$.settle.all_settled", "BooleanEquals": True, "Next": "ShouldIndex"}], "Default": "OpenQuestions"})
    # Only files that wait for a person are left: look every 5 minutes, without waking a Render service and without using up the polling cap.
    b.review("OpenQuestions", {"action": "holding", "ingestion_id.$": "$.ingestion_id"}, "OnlyReviews", "SettleCapCheck", "$.holding")
    b.add("OnlyReviews", {"Type": "Choice", "Choices": [{"Variable": "$.holding.v.only_reviews", "BooleanEquals": True, "Next": "ReviewWait"}], "Default": "SettleCapCheck"})
    b.add("ReviewWait", {"Type": "Wait", "Seconds": 300, "Next": "OpenQuestions"})
    b.call("manifest", "settle", "Settled", context=ctx_ing, method="GET", on_business=None, on_error=fail["settle"],
           result_path="$.settle", selector=status_selector, endpoint_format=status_ep, name="SettlePoll", body=False, key_path="$.ingestion_id")

    # ---- publish files to the queue ----
    b.add("SettleInit", {"Type": "Pass", "Result": {"count": 0}, "ResultPath": "$.settle_poll", "Next": "SettleWait"})
    b.add("NudgeDispatcher", {
        "Type": "Task", "Resource": "arn:aws:states:::lambda:invoke", "ResultPath": None,
        "Parameters": {"FunctionName": "${DispatcherArn}", "InvocationType": "Event", "Payload": {"source": "ingestion-workflow"}},
        "Catch": [{"ErrorEquals": ["States.ALL"], "ResultPath": None, "Next": "SettleInit"}], "Next": "SettleInit"})
    b.add("PublishFiles", {
        "Type": "Map", "ItemsPath": "$.stages.manifest.result.files", "MaxConcurrency": 1, "ResultPath": None,
        "ItemSelector": {"file.$": "$$.Map.Item.Value", "ingestion_id.$": "$.ingestion_id", "trace_id.$": "$.trace_id"},
        "ItemProcessor": {"ProcessorConfig": {"Mode": "INLINE"}, "StartAt": "SendFile", "States": {"SendFile": {
            "Type": "Task", "Resource": "arn:aws:states:::sqs:sendMessage", "End": True, "Parameters": {
                "QueueUrl": "${QueueUrl}", "MessageBody": {
                    "document_id.$": "$.file.document_id", "ingestion_id.$": "$.ingestion_id",
                    "parent_document_id.$": "$.file.parent_document_id", "s3_uri.$": "$.file.s3_uri",
                    "checksum.$": "$.file.checksum_sha256", "attempt": 1, "trace_id.$": "$.trace_id"}}}}},
        "Catch": [{"ErrorEquals": ["States.ALL"], "ResultPath": "$.error", "Next": fail["publish"]}],
        "Next": "NudgeDispatcher"})
    b.add("HasFiles", {"Type": "Choice", "Choices": [
        {"Variable": "$.stages.manifest.result.files[0]", "IsPresent": True, "Next": "PublishFiles"}], "Default": "RollUpReady"})
    man = b.call("manifest", "manifest", "HasFiles", context=ctx_ing, on_business=refused["manifest"], on_error=fail["manifest"],
                 key_path="$.ingestion_id")
    man_ready = b.ready("manifest", man, fail["manifest"])

    # ---- validate, optionally expand an archive ----
    arc = b.call("archive", "archive", man_ready, context=ctx_doc, on_business=refused["archive"], on_error=fail["archive"])
    arc_ready = b.ready("archive", arc, fail["archive"])
    b.add("IsArchive", {"Type": "Choice", "Choices": [
        {"Variable": "$.stages.validation.result.is_archive", "BooleanEquals": True, "Next": arc_ready}], "Default": man_ready})
    val = b.call("validation", "validation", "IsArchive", context=ctx_doc, on_business=refused["validation"], on_error=fail["validation"])
    start = b.ready("validation", val, fail["validation"])
    return {"Comment": "CleanDocs ingestion workflow: validate, expand, enqueue files, wait, index, roll up",
            "StartAt": start, "States": b.states}
