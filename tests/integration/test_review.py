"""Human review: the real workflow definitions run in a small interpreter against the real review Lambda on mocked AWS."""
import importlib.util
import json
import re
import sys
import zipfile
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

ROOT = Path(__file__).resolve().parents[2]
for p in ("workflows", "scripts", "workers/review"):
    sys.path.insert(0, str(ROOT / p))

from asl import file_workflow, ingestion_workflow  # noqa: E402
from build import urls_for  # noqa: E402
from cleandocs_shared import review as rv  # noqa: E402
from cleandocs_shared.gate import Gate  # noqa: E402
from cleandocs_shared.registry import Registry  # noqa: E402

spec = importlib.util.spec_from_file_location("review_handler", ROOT / "workers" / "review" / "handler.py")
rh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rh)

ING, DOC = "ing_" + "1" * 32, "doc_" + "a" * 32
URLS = urls_for("https://x-{service}.test")
ON = {"ask_on_failure": True, "ask_on_quality": True, "email_report": True, "emails": ["a@example.com", "b@example.com"]}


class Ses:
    def __init__(self):
        self.mails = []

    def send_email(self, FromEmailAddress, Destination, Content):  # noqa: N803
        to = Destination["ToAddresses"]
        if to == ["bad@example.com"]:
            raise ClientError({"Error": {"Code": "MessageRejected"}}, "SendEmail")
        self.mails.append({"to": to, "from": FromEmailAddress, "subject": Content["Simple"]["Subject"]["Data"], "html": Content["Simple"]["Body"]["Html"]["Data"], "text": Content["Simple"]["Body"]["Text"]["Data"]})


class Tokens:
    def __init__(self):
        self.done, self.dead = {}, False

    def send_task_success(self, taskToken, output):  # noqa: N803
        if self.dead:
            raise ClientError({"Error": {"Code": "TaskTimedOut"}}, "SendTaskSuccess")
        self.done[taskToken] = json.loads(output)


class TaskError(Exception):
    def __init__(self, name):
        self.name = name


class Machine:
    """Runs a state machine definition: enough JSONPath and state types for ours. HTTP answers and the person are callables."""

    def __init__(self, defn, reviewer, http, person=None, name="exec-1", on_wait=None):
        self.d, self.r, self.http, self.person, self.name, self.on_wait = defn["States"], reviewer, http, person, name, on_wait
        self.start, self.path, self.tokens = defn["StartAt"], [], 0

    def get(self, data, path):
        if path == "$$.Execution.Id":
            return self.name
        if path == "$$.Task.Token":
            return f"token-{self.tokens}"
        for part in re.findall(r"[^.\[\]]+", path[1:]):
            data = data[int(part)] if part.isdigit() else data[part]
        return data

    def fill(self, tpl, data):
        if isinstance(tpl, dict):
            return {(k[:-2] if k.endswith(".$") else k): (self.expr(v, data) if k.endswith(".$") else self.fill(v, data)) for k, v in tpl.items()}
        return tpl

    def expr(self, v, data):
        if v.startswith("States.Format"):
            fmt, *args = re.match(r"States\.Format\('(.*)', (.*)\)", v).groups()
            for a in args[0].split(", "):
                fmt = fmt.replace("{}", str(self.get(data, a)), 1)
            return fmt
        if v.startswith("States.MathAdd"):
            a, b = re.match(r"States\.MathAdd\((.*), (\d+)\)", v).groups()
            return self.get(data, a) + int(b)
        return self.get(data, v)

    def put(self, data, path, value):
        if path is None:
            return data
        keys = path[2:].split(".")
        node = data
        for k in keys[:-1]:
            node = node.setdefault(k, {})
        node[keys[-1]] = value
        return data

    def match(self, c, data):
        if "And" in c:
            return all(self.match(x, data) for x in c["And"])
        try:
            v = self.get(data, c["Variable"])
        except (KeyError, IndexError, TypeError):
            if "IsPresent" in c:
                return not c["IsPresent"]
            raise
        if "IsPresent" in c:
            return c["IsPresent"]
        op = next(k for k in c if k not in ("Variable", "Next"))
        return {"BooleanEquals": v is c[op], "StringEquals": v == c[op], "NumericGreaterThan": None, "NumericGreaterThanEquals": None}[op] if op in ("BooleanEquals", "StringEquals") \
            else v > c[op] if op == "NumericGreaterThan" else v >= c[op]

    def task(self, name, s, data):
        res, p = s["Resource"], self.fill(s["Parameters"], data)
        if res.endswith("http:invoke"):
            out = self.http(name, p)
        elif "waitForTaskToken" in res:
            self.tokens += 1
            p = self.fill(s["Parameters"], data)
            assert self.get(data, s["TimeoutSecondsPath"]) > 0
            self.r.handle(p["Payload"])
            self.person(self)
            token = p["Payload"]["token"]
            if token not in self.r.sfn.done:
                raise TaskError("States.Timeout")
            return self.r.sfn.done[token]
        elif res.endswith("lambda:invoke"):
            out = {"Payload": self.r.handle(p["Payload"])} if p["FunctionName"] == "${ReviewArn}" else {}
        elif res.endswith("updateItem"):
            doc = p["ExpressionAttributeValues"][":d"]["S"]
            if not Gate(self.r.t).release(doc):
                raise TaskError("DynamoDB.ConditionalCheckFailedException")
            out = {}
        else:
            out = {}
        return self.fill(s["ResultSelector"], out) if "ResultSelector" in s else out

    def run(self, data, limit=400):
        name = self.start
        for _ in range(limit):
            s = self.d[name]
            self.path.append(name)
            kind = s["Type"]
            if kind in ("Succeed", "Fail"):
                return kind
            if kind == "Choice":
                name = next((c["Next"] for c in s["Choices"] if self.match(c, data)), s.get("Default"))
                continue
            if kind == "Wait" and self.on_wait:
                self.on_wait(name)
            if kind == "Pass" and "ResultPath" in s:
                data = self.put(data, s["ResultPath"], s.get("Result") if "Result" in s else self.fill(s["Parameters"], data))
            if kind == "Task":
                try:
                    data = self.put(data, s.get("ResultPath", "$"), self.task(name, s, data))
                except TaskError as err:
                    c = next(c for c in s["Catch"] if "States.ALL" in c["ErrorEquals"] or err.name in c["ErrorEquals"])
                    data = self.put(data, c["ResultPath"], {"Error": err.name, "Cause": ""})
                    name = c["Next"]
                    continue
            name = s["Next"]
        raise AssertionError("the workflow did not end: " + " > ".join(self.path[-12:]))


class Lam(rh.Reviewer):
    def handle(self, payload):
        return json.loads(json.dumps(getattr(self, payload["action"])(json.loads(json.dumps(payload)))))


@pytest.fixture
def env(aws_env):
    reg = Registry(aws_env["registry_table"])
    r = Lam(table=aws_env["registry_table"], trail=aws_env["trail_table"], s3=aws_env["s3"], sfn=Tokens(), ses=Ses(), bucket=aws_env["bucket"], base_url="https://links.test")
    reg.create_ingestion(ingestion_id=ING, trace_id="t", owner="bob")
    reg.create_document(document_id=DOC, ingestion_id=ING, original_filename="<b>scan</b>.pdf", extension="pdf", size_bytes=5, checksum_sha256="a" * 64, s3_uri_original="s3://b/k", owner="bob")
    reg.add_member(ingestion_id=ING, document_id=DOC, original_filename="<b>scan</b>.pdf")
    return {"r": r, "reg": reg, "aws": aws_env, "t": aws_env["registry_table"]}


def extraction(env, *pages):
    body = {"summary": {"pages": len(pages), "chars": 99}, "data": {"pages": [{"page": i + 1, "ocr_confidence": c, "blocks": [{"text": t}]} for i, (c, t) in enumerate(pages)]}}
    env["aws"]["s3"].put_object(Bucket=env["aws"]["bucket"], Key=f"processed/documents/{DOC}/extraction/extraction.json", Body=json.dumps(body).encode())


def services(env, fail=None, times=99, refuse=None):
    """HTTP answers of the Render services. `fail` breaks `times` times; `refuse` = (state, code): the service records the refusal itself."""
    left = {"n": times}

    def http(name, p):
        if name == fail and left["n"] > 0:
            left["n"] -= 1
            raise TaskError("States.Http.StatusCode.500")
        if refuse and name == refuse[0] and left["n"] > 0:
            left["n"] -= 1
            env["reg"].update_document(DOC, status="FAILED", error_code=refuse[1])
            env["reg"].update_member(ING, DOC, status="FAILED", error_code=refuse[1])
            raise TaskError("States.Http.StatusCode.422")
        if name == "MarkDocFailed":
            assert env["reg"].get_document(DOC)["status"] == "PROCESSING"       # the manifest service refuses it otherwise
            env["reg"].update_document(DOC, status="FAILED", error_code="WORKFLOW_ERROR")
        return {"ResponseBody": {"status": "COMPLETED", "result": {"complete": True, "skip_remaining": False}}}
    return http


def file_run(env, http, person=None):
    Gate(env["t"]).acquire(DOC, 3600)
    Gate(env["t"]).set_workflow(DOC, "exec-1")
    m = Machine(file_workflow(URLS), env["r"], http, person)
    end = m.run({"document_id": DOC, "ingestion_id": ING, "parent_document_id": None, "trace_id": "t", "attempt": 1})
    return m, end


def click(env, n=0, action="approve", method="POST"):
    """Follows the link from the newest email of person n, like a browser."""
    from urllib.parse import parse_qs, urlencode, urlsplit
    mail = [m for m in env["r"].ses.mails if "Decision needed" in m["subject"]][-2:][n]
    url = next(u for u in re.findall(r"https://links\.test\S+", mail["text"]) if u.endswith("a=" + action))
    q = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
    ev = {"requestContext": {"http": {"method": method}}}
    return env["r"].http({**ev, "body": urlencode(q)} if method == "POST" else {**ev, "queryStringParameters": q})


def test_with_all_switches_off_nothing_changes(env):
    extraction(env, (10, "x"))
    m, end = file_run(env, services(env))
    assert end == "Succeed" and "WaitForDecision" not in m.path and "Graph" in m.path
    m, end = file_run(env, services(env, fail="Cleaning"))
    assert end == "Fail" and "WaitForDecision" not in m.path and env["r"].ses.mails == []


def test_bad_scan_waits_without_blocking_other_files_and_goes_on_after_approval(env):
    rv.put_settings(env["t"], ON)
    extraction(env, (95.0, "good text " * 20), (41.0, "gar ble " * 20))

    def person(m):
        assert Gate(env["t"]).read().get("holder_document_id") is None            # the lock is free: other files run
        d = env["reg"].get_document(DOC)
        assert d["status"] == "PROCESSING" and d["review_status"] == "WAITING"
        assert env["r"].holding({"ingestion_id": ING}) == {"only_reviews": True}
        assert click(env, method="GET")["statusCode"] == 200 and not env["r"].sfn.done     # a mail scanner opening the link decides nothing
        assert "Approved" in click(env)["body"]
        assert "already approved by a@example.com" in click(env, 1, "decline")["body"]     # only the first answer counts

    m, end = file_run(env, services(env), person)
    assert end == "Succeed" and m.path.index("CloseReview") < m.path.index("TakeGate") < m.path.index("Chunking") and m.path.count("Extraction") == 1
    mail = env["r"].ses.mails[0]
    assert len(env["r"].ses.mails) == 2 and mail["from"] == "CleanDocs <a@example.com>" and "page 2: 41%" in mail["html"]
    assert "<b>scan</b>" not in mail["html"] and "&lt;b&gt;scan" in mail["html"] and "gar ble" not in mail["html"]      # escaped, and no document text
    r = rv.list_reviews(env["t"], DOC)[0]
    assert r["status"] == "APPROVED" and r["decided_by"] == "a@example.com" and "review_status" not in env["reg"].get_document(DOC)
    stored = json.dumps(r, default=str)
    assert not any(k in stored for k in re.findall(r"k=([\w-]+)", mail["text"])) and "token" not in rv.public(r)


def test_declined_or_unanswered_quality_question_stops_the_file(env):
    rv.put_settings(env["t"], ON)
    extraction(env, (41.0, "gar ble " * 20))
    m, end = file_run(env, services(env), lambda m: click(env, action="decline"))
    d = env["reg"].get_document(DOC)
    assert end == "Succeed" and "Chunking" not in m.path and d["status"] == "FAILED" and d["error_code"] == "DECLINED_BY_REVIEWER"
    env["reg"].update_document(DOC, status="PROCESSING")
    env["r"].sfn.done.clear()
    m, _ = file_run(env, services(env), lambda m: None)
    assert "CloseUnanswered" in m.path and rv.list_reviews(env["t"], DOC)[-1]["status"] == "EXPIRED" and env["reg"].get_document(DOC)["status"] == "FAILED"


def test_failed_step_runs_again_after_approval_and_asks_at_most_three_times(env):
    rv.put_settings(env["t"], ON)
    extraction(env, (None, "good text " * 20))
    m, end = file_run(env, services(env, fail="Cleaning", times=1), lambda m: click(env))
    assert end == "Succeed" and m.path.count("Cleaning") == 2 and m.path.count("Normalization") == 1 and "Graph" in m.path
    m, end = file_run(env, services(env, fail="Embedding"), lambda m: click(env))
    assert end == "Fail" and m.path.count("WaitForDecision") == 3 and env["reg"].get_document(DOC)["error_code"] == "WORKFLOW_ERROR"


def test_refused_file_is_open_while_asked_and_gets_its_own_error_back(env):
    rv.put_settings(env["t"], ON)

    def person(m):
        assert env["reg"].get_document(DOC)["status"] == "PROCESSING" and env["reg"].list_members(ING)[0]["status"] == "PROCESSING"
        assert "clearer scan" in env["r"].ses.mails[-1]["text"]
        click(env, action="decline")
    m, end = file_run(env, services(env, refuse=("Extraction", "NO_TEXT_EXTRACTED")), person)
    d, mem = env["reg"].get_document(DOC), env["reg"].list_members(ING)[0]
    assert end == "Succeed" and (d["status"], d["error_code"]) == ("FAILED", "NO_TEXT_EXTRACTED") == (mem["status"], mem["error_code"])


def test_links_need_the_right_secret_and_a_living_workflow(env):
    rv.put_settings(env["t"], ON)
    extraction(env, (41.0, "gar ble " * 20))

    def person(m):
        q = {"d": DOC, "r": "quality-a1-1", "k": "guess", "a": "approve"}
        ev = {"requestContext": {"http": {"method": "GET"}}}
        assert env["r"].http({**ev, "queryStringParameters": q})["statusCode"] == 404
        assert env["r"].http(ev)["statusCode"] == 404 and env["r"].http({**ev, "queryStringParameters": {**q, "d": "../x"}})["statusCode"] == 404
        env["r"].sfn.dead = True
        assert "time to answer is over" in click(env)["body"]
    file_run(env, services(env), person)
    assert rv.list_reviews(env["t"], DOC)[0]["status"] == "EXPIRED"


def ingestion_run(env, settle, person=None, on_wait=None, fail=None):
    left = {"n": 1}

    def http(name, p):
        if name == fail and left["n"]:
            left["n"] -= 1
            raise TaskError("States.Http.StatusCode.500")
        body = {"status": "COMPLETED", "result": {"is_archive": False, "files": [], "complete": True}, "state": "COMPLETE", "all_terminal": True, "counts": {},
                "index_ready_files": 1, "pending_files": 0, "all_settled": settle()}
        if name == "Manifest":
            body["result"]["files"] = [{"document_id": DOC}]
        return {"ResponseBody": body}
    m = Machine(ingestion_workflow(URLS), env["r"], http, person, on_wait=on_wait)
    return m, m.run({"document_id": DOC, "ingestion_id": ING, "trace_id": "t"}, 2000)


def test_ingestion_waits_for_people_without_waking_render_and_then_reports(env):
    rv.put_settings(env["t"], ON)
    env["reg"].update_document(DOC, review_status="WAITING", doc_type="education", doc_subtype="marksheet", avg_ocr_confidence=91.5)
    waits = []

    def on_wait(name):
        waits.append(name)
        if waits.count("ReviewWait") == 300:                               # more than a day later
            env["reg"].update_document(DOC, review_status="DONE", status="COMPLETED")
            env["reg"].update_member(ING, DOC, status="COMPLETED")
            env["reg"].update_ingestion(ING, status="COMPLETED")
    m, end = ingestion_run(env, lambda: env["reg"].get_document(DOC)["status"] == "COMPLETED", on_wait=on_wait)
    assert end == "Succeed" and m.path.count("SettlePoll") == 2 and m.path[-2:] == ["SendReport", "IngestionDone"]
    mail = env["r"].ses.mails[0]
    assert mail["subject"] == "[CleanDocs] Completed: <b>scan</b>.pdf (1 of 1)" and "Education, marksheet" in mail["html"] and "91.5%" in mail["text"]


def test_failed_ingestion_step_can_be_approved_and_failures_are_reported(env):
    rv.put_settings(env["t"], ON)
    m, end = ingestion_run(env, lambda: True, lambda m: click(env), fail="IndexStart")
    assert end == "Succeed" and m.path.count("IndexStart") == 2
    m, end = ingestion_run(env, lambda: False)
    assert end == "Fail" and "TimedOut" in m.path and "Timed out" in env["r"].ses.mails[-1]["subject"]


def test_one_bad_address_does_not_stop_the_others_or_the_workflow(env):
    rv.put_settings(env["t"], {**ON, "emails": ["bad@example.com", "b@example.com"], "sender": "b@example.com"})
    assert env["r"].report({"ingestion_id": ING, "outcome": "failed"})["sent"] == {"bad@example.com": "MessageRejected", "b@example.com": "SENT"}


def test_settings_are_checked_and_quality_rules_are_exact():
    for bad in ({"emails": ["no"]}, {"email_report": True}, {**ON, "wait_hours": 500}, {"emails": ["a@example.com\nBcc: x@y.z"]}):
        with pytest.raises(ValueError):
            rv.clean_settings(bad)
    s = rv.DEFAULTS

    def why(*pages):
        return rv.assess({"data": {"pages": [{"page": n + 1, "ocr_confidence": c, "blocks": [{"text": t}]} for n, (c, t) in enumerate(pages)]}}, s)[0]
    assert why((None, "word " * 50)) == [] and why((80, "word " * 50), (None, "")) == []       # one blank back page is normal
    assert len(why((79, "word " * 50))) == 1 and "Only 2 characters" in why((99, "ab"))[0]
    assert "unreadable" in why((None, "\ufffd\ue001" * 40 + "x" * 60))[0] and "almost no text" in why((99, "word " * 50), (99, ""), (99, ""))[0]


def test_package_contains_everything_the_lambda_imports(tmp_path):
    from package_dispatcher import build
    with zipfile.ZipFile(build(tmp_path, "review")) as z:
        names = set(z.namelist())
        for n in names:
            for mod in re.findall(r"^\s*from \.(\w+) import", z.read(n).decode(), re.M):
                assert f"cleandocs_shared/{mod}.py" in names
    assert {"handler.py", "mail.py", "cleandocs_shared/review.py"} <= names
