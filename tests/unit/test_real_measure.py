"""The parts of the real-run scripts that can be wrong without AWS noticing."""
import base64
import datetime as dt
import io
import json
import re
import sys
import types

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from conftest import ROOT

sys.path.insert(0, str(ROOT / "scripts"))
import bench_api  # noqa: E402
import real_checks  # noqa: E402
import real_common  # noqa: E402
import real_leftovers  # noqa: E402
import real_measure as rm  # noqa: E402

COLD = ("START RequestId: 7d1f0a52-8c3e-4b7a-9f10-2b6c5d4e3f21 Version: $LATEST\nEND RequestId: 7d1f0a52\n"
        "REPORT RequestId: 7d1f0a52-8c3e-4b7a-9f10-2b6c5d4e3f21\tDuration: 187.42 ms\tBilled Duration: 700 ms\t"
        "Memory Size: 256 MB\tMax Memory Used: 88 MB\tInit Duration: 511.90 ms\t\nXRAY TraceId: 1-x\n")
WARM = "REPORT RequestId: 7d1f0a52\tDuration: 6.05 ms\tBilled Duration: 7 ms\tMemory Size: 256 MB\tMax Memory Used: 88 MB\t\n"


@pytest.fixture
def account(monkeypatch):
    for k, v in {"AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test", "AWS_DEFAULT_REGION": "ap-southeast-1"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)
    with mock_aws():
        yield


def test_report_line_cold_and_warm():
    assert rm.parse_report(COLD) == {"duration_ms": 187.42, "init_ms": 511.9, "memory_used_mb": 88.0}
    assert rm.parse_report(WARM) == {"duration_ms": 6.05, "init_ms": None, "memory_used_mb": 88.0}
    assert rm.parse_report("START RequestId: x\n") is None


def test_a_warm_call_is_never_counted_as_cold():
    c = {"duration_ms": 100.0, "init_ms": 500.0, "memory_used_mb": 80.0, "client_ms": 700.0}
    w = {"duration_ms": 5.0, "init_ms": None, "memory_used_mb": 81.0, "client_ms": 20.0}
    s = rm.starts_summary([c, w], [w, w, c])
    assert s["asked_for"] == {"cold": 2, "warm": 3}
    assert (s["cold"]["init"]["n"], s["warm"]["call"]["n"], s["cold"]["init"]["p50_ms"]) == (1, 2, 500.0)
    assert rm.starts_summary([w], [])["cold"]["init"] == {"n": 0}


class FakeLambda:
    """Cold after every configuration change, as Lambda is."""

    def __init__(self, broken=False, description="as deployed"):
        self.descriptions, self.cold, self.broken, self.description = [], False, broken, description

    def get_function_configuration(self, FunctionName):
        return {"Description": self.description}

    def update_function_configuration(self, FunctionName, Description):
        self.descriptions.append(Description)
        self.cold = True

    def get_waiter(self, name):
        class W:
            def wait(self, **kw):
                pass
        return W()

    def invoke(self, **kw):
        if self.broken:
            raise RuntimeError("no answer")
        log, self.cold = (COLD if self.cold else WARM), False
        return {"Payload": io.BytesIO(b'{"statusCode": 200}'), "LogResult": base64.b64encode(log.encode()).decode()}


def test_cold_starts_are_forced_and_the_function_is_put_back():
    lam = FakeLambda()
    s = rm.cold({"functions": {"api": "f"}}, lam, runs=3, warm=2)
    assert (s["cold"]["init"]["n"], s["warm"]["call"]["n"]) == (3, 6)
    assert len(set(lam.descriptions[:-1])) == 3 and lam.descriptions[-1] == "as deployed"
    lam = FakeLambda(broken=True)
    with pytest.raises(RuntimeError):
        rm.cold({"functions": {"api": "f"}}, lam, runs=1)
    assert lam.descriptions[-1] == "as deployed"
    lam = FakeLambda(description="cold start measurement 4")  # a run was cut off here
    rm.cold({"functions": {"api": "f"}}, lam, runs=1)
    assert lam.descriptions[-1] == ""


def test_transitions_read_from_alarm_history():
    t = dt.datetime(2026, 1, 2, 3, 0, tzinfo=dt.timezone.utc)
    h = [{"Timestamp": t + dt.timedelta(minutes=9), "HistorySummary": "Alarm updated from ALARM to OK"},
         {"Timestamp": t, "HistorySummary": "Alarm updated from OK to ALARM"},
         {"Timestamp": t, "HistorySummary": 'Alarm "x" created'}]
    assert [(x["from"], x["to"]) for x in rm.transitions(h)] == [("OK", "ALARM"), ("ALARM", "OK")]


class FakeAlarm:
    """An alarm on p95 that is evaluated a few polls after each change."""

    def __init__(self, p95=40.0, stuck=False):
        self.alarm = {"AlarmName": "s-api-latency-p95", "MetricName": "Latency", "Namespace": "AWS/ApiGateway",
                      "ExtendedStatistic": "p95", "Threshold": 1000.0, "Period": 300, "EvaluationPeriods": 1,
                      "ComparisonOperator": "GreaterThanThreshold", "AlarmActions": ["topic"], "StateValue": "OK",
                      "AlarmArn": "arn", "StateReason": "x", "EvaluateLowSampleCountPercentile": ""}
        self.p95, self.stuck, self.polls, self.puts, self.log = p95, stuck, 0, [], []

    def describe_alarms(self, AlarmNames):
        self.polls += 1
        if self.polls % 4 == 0 and not self.stuck:
            new = "ALARM" if self.p95 > self.alarm["Threshold"] else "OK"
            if new != self.alarm["StateValue"]:
                self.log.append({"Timestamp": dt.datetime(2026, 1, 2, 3, self.polls), "HistorySummary":
                                 f"Alarm updated from {self.alarm['StateValue']} to {new}"})
                self.alarm["StateValue"] = new
        return {"MetricAlarms": [dict(self.alarm)]}

    def put_metric_alarm(self, **kw):
        assert set(kw) <= set(rm.PUT_FIELDS) and "" not in kw.values()  # AWS refuses the rest
        self.puts.append(kw["Threshold"])
        self.alarm.update(kw)

    def get_paginator(self, op):
        log = self.log

        class P:
            def paginate(self, **kw):
                return [{"AlarmHistoryItems": log}]
        return P()


P95 = {"name_prefix": "s", "latency_threshold_ms": 1000}


def test_p95_alarm_goes_up_and_comes_back_with_its_own_threshold():
    cw, hits = FakeAlarm(), []
    r = rm.p95_alarm(P95, cw, lambda: hits.append(1), timeout=2, step=0)
    assert [(t["from"], t["to"]) for t in r["transitions"]] == [("OK", "ALARM"), ("ALARM", "OK")]
    assert (r["threshold_ms"], r["threshold_during_test_ms"], cw.alarm["Threshold"]) == (1000.0, 1.0, 1000.0)
    assert hits and cw.alarm["AlarmActions"] == ["topic"]


def test_p95_alarm_restores_the_threshold_when_it_never_fires():
    cw = FakeAlarm(stuck=True)
    with pytest.raises(TimeoutError, match="no ALARM"):
        rm.p95_alarm(P95, cw, lambda: None, timeout=0, step=0)
    assert cw.puts == [1.0, 1000.0]


@pytest.mark.parametrize("left", [{"Threshold": 1.0, "StateValue": "ALARM"}, {"Threshold": 1.0}, {"StateValue": "ALARM"}])
def test_p95_alarm_after_a_run_that_was_cut_off(left):
    """The low threshold found in the alarm must not be taken for the real one."""
    cw = FakeAlarm()
    cw.alarm.update(left)
    r = rm.p95_alarm(P95, cw, lambda: None, timeout=2, step=0)
    assert cw.puts == [1000.0, 1.0, 1000.0]
    assert (cw.alarm["Threshold"], r["threshold_ms"], cw.alarm["StateValue"]) == (1000.0, 1000.0, "OK")
    assert [(t["from"], t["to"]) for t in r["transitions"]][-2:] == [("OK", "ALARM"), ("ALARM", "OK")]


def test_the_threshold_to_put_back_is_a_terraform_output():
    assert "latency_threshold_ms" in (ROOT / "infra" / "outputs.tf").read_text(encoding="utf-8")


def test_dlq_alarm_must_have_fired_before():
    with pytest.raises(RuntimeError, match="never fired"):
        rm.dlq_alarm({"name_prefix": "s", "dlq_url": "q"}, FakeAlarm(), None)


TEST_PAGE = json.dumps({"raw_key": rm.TEST_PAGE, "page": 0})
DATA_PAGE = json.dumps({"raw_key": "raw/TrafficSpeedBands/snapshot=1/page-000.json", "page": 0})


class Alarm:
    def __init__(self, *states):
        self.states = list(states)

    def describe_alarms(self, AlarmNames):
        return {"MetricAlarms": [{"StateValue": self.states.pop(0) if len(self.states) > 1 else self.states[0]}]}


def _queues(*dlq):
    sqs = boto3.client("sqs")
    out = {k: sqs.create_queue(QueueName=f"t-{k[:3]}")["QueueUrl"] for k in ("queue_url", "dlq_url")}
    for body in dlq:
        sqs.send_message(QueueUrl=out["dlq_url"], MessageBody=body)
    return sqs, {**out, "name_prefix": "s"}


def test_reset_clears_what_an_interrupted_test_left(account):
    sqs, out = _queues(TEST_PAGE, "permission-probe", TEST_PAGE)
    old = sqs.create_queue(QueueName=rm.TEST_QUEUE)["QueueUrl"]
    sqs.send_message(QueueUrl=old, MessageBody="the alarm message of the last run")
    cw = Alarm("ALARM", "ALARM", "OK")
    assert rm.reset(out, cw, sqs, timeout=5, step=0, wait=0) is None
    assert rm.depth(sqs, out["dlq_url"]) == 0 and rm.depth(sqs, old) == 0 and cw.states == ["OK"]
    sqs.delete_queue(QueueUrl=old)
    assert rm.reset(out, cw, sqs, timeout=0, step=0, wait=0) is None, "nothing left over is the usual case"


def test_reset_keeps_pages_that_really_failed(account):
    sqs, out = _queues(DATA_PAGE, TEST_PAGE, "not json")
    with pytest.raises(RuntimeError, match="2 page"):
        rm.reset(out, Alarm("OK"), sqs, timeout=0, step=0, wait=0)
    left = sqs.receive_message(QueueUrl=out["dlq_url"], MaxNumberOfMessages=10)["Messages"]
    assert sorted(m["Body"] for m in left) == ["not json", DATA_PAGE]


def test_reset_waits_for_a_page_that_is_still_on_its_way(account):
    sqs, out = _queues()
    sqs.send_message(QueueUrl=out["queue_url"], MessageBody=TEST_PAGE)
    with pytest.raises(TimeoutError, match="empty page queue"):
        rm.reset(out, Alarm("OK"), sqs, timeout=0, step=0, wait=0)
    with pytest.raises(TimeoutError, match="end of ALARM"):
        rm.reset(_queues()[1] | {"queue_url": out["dlq_url"]}, Alarm("ALARM"), sqs, timeout=0, step=0, wait=0)


def test_the_messages_to_clear_are_the_ones_the_tests_send():
    sent = (ROOT / "tests" / "integration" / "test_deployed.py").read_text(encoding="utf-8")
    probe = (ROOT / "infra" / "probe" / "probe.py").read_text(encoding="utf-8")
    script = (ROOT / "scripts" / "real_aws.sh").read_text(encoding="utf-8")
    assert f'"raw_key": "{rm.TEST_PAGE}"' in sent and f'QueueName="{rm.TEST_QUEUE}"' in sent
    assert f'KEY = "{rm.PROBE_MESSAGE}"' in probe and f"TEST_QUEUE={rm.TEST_QUEUE} " in script


def test_a_dlq_alarm_that_is_off_already_gives_no_time(account):
    class Off(FakeAlarm):
        def get_paginator(self, op):
            self.log = [{"Timestamp": dt.datetime(2026, 1, 2), "HistorySummary": "Alarm updated from OK to ALARM"}]
            return super().get_paginator(op)
    sqs, out = _queues()
    assert rm.dlq_alarm(out, Off(), sqs, timeout=0, step=0)["seconds_to_ok"] is None


# ---------- the public API's limit ----------
def test_the_latency_run_stays_below_the_projects_own_limit(monkeypatch, tmp_path):
    """The stage lets throttle_rate requests a second through per method; one
    more and the run would measure 429s."""
    rate = int(re.search(r"^throttle_rate\s*=\s*(\d+)", (ROOT / "infra" / "real.tfvars").read_text(encoding="utf-8"), re.M).group(1))
    clock, sent = [0.0], []

    def passes(seconds):
        clock[0] += seconds

    class Session:
        def get(self, url, timeout):
            sent.append(clock[0])
            passes(0.005)  # faster than any real answer
            return Resp(200)
    monkeypatch.setattr(bench_api, "requests", types.SimpleNamespace(Session=Session))
    monkeypatch.setattr(bench_api, "time", types.SimpleNamespace(perf_counter=lambda: clock[0], sleep=passes))
    monkeypatch.setattr(rm.rc, "REPORTS", tmp_path)
    assert rm.latency({"invoke_url": "http://x"}, n=50) is None
    assert len(sent) == 5 * 70 and (len(sent) - 1) / (sent[-1] - sent[0]) < 0.9 * rate
    p50 = json.loads((tmp_path / "latency-in-region.json").read_text())["health"]["p50_ms"]
    assert p50 == 5.0, "the pause is not part of the latency"
    assert f"latency-laptop.json {rm.rc.API_PAUSE_S}" in (ROOT / "scripts" / "real_aws.sh").read_text(encoding="utf-8")


def _event(name, role=None, via=None, error=None):
    who = {"type": "AssumedRole", "sessionContext": {"sessionIssuer": {"userName": role}}} if role else {"type": "AWSService"}
    if via:
        who["invokedBy"] = via
    return {"CloudTrailEvent": json.dumps({"eventName": name, "userIdentity": who, **({"errorCode": error} if error else {})})}


def test_kms_use_by_role_and_service():
    ddb = "dynamodb.amazonaws.com"
    rows = rm.kms_use([_event("Decrypt", "sgtc-dev-api", ddb), _event("Decrypt", "sgtc-dev-api", ddb),
                       _event("GenerateDataKey", "sgtc-dev-api", error="AccessDenied"),
                       _event("DescribeKey", "AWSReservedSSO_Admin_0123456789abcdef"),
                       _event("GenerateDataKey", via="sns.amazonaws.com")], "sgtc-dev")
    assert {(r["role"], r["action"], r["via"], r["result"]): r["events"] for r in rows} == {
        ("sgtc-dev-api", "Decrypt", ddb, "ok"): 2, ("sgtc-dev-api", "GenerateDataKey", "direct", "AccessDenied"): 1,
        ("operator", "DescribeKey", "direct", "ok"): 1, ("AWS service", "GenerateDataKey", "sns.amazonaws.com", "ok"): 1}


def test_trace_shape_keeps_names_and_times_only():
    seg = {"id": "a", "trace_id": "1-x", "name": "sgtc-dev-api", "origin": "AWS::Lambda::Function", "start_time": 10.0,
           "end_time": 10.5, "http": {"request": {"client_ip": "203.0.113.77"}},
           "subsegments": [{"name": "Initialization", "start_time": 10.0, "end_time": 10.4}, {"name": "open", "start_time": 1}]}
    assert rm.trace_shape({"Segments": [{"Document": json.dumps(seg)}]}) == [
        {"name": "sgtc-dev-api", "origin": "AWS::Lambda::Function", "depth": 0, "ms": 500.0},
        {"name": "Initialization", "origin": None, "depth": 1, "ms": 400.0}]


def test_load_waits_for_the_last_page_not_for_the_queue(account, manifest):
    """The queue is empty here from the start; only page summaries count."""
    ddb, sqs, written = boto3.client("dynamodb"), boto3.client("sqs"), []

    class Ingest:
        def invoke(self, FunctionName, Payload):
            p = json.loads(Payload)
            snap = p.get("snapshot", manifest["bus_stops_captured"])
            written.append((p["dataset"], snap))
            body = {"dataset": p["dataset"], "snapshot": snap, "pages": 2, "records": 700}
            ddb.put_item(TableName="t-late", Item={"pk": {"S": f"{p['dataset']}#{snap}"}, "sk": {"S": "page#000"}})
            return {"Payload": io.BytesIO(json.dumps(body).encode())}
    ddb.create_table(TableName="t-late", BillingMode="PAY_PER_REQUEST",
                     AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"} for a in ("pk", "sk")],
                     KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}])
    out = {"tables": {"meta": "t-late"}, "functions": {"ingest": "f"}, "dlq_url": sqs.create_queue(QueueName="t-dlq")["QueueUrl"]}
    with pytest.raises(TimeoutError, match="16 processed pages"):
        rm.load(out, manifest, Ingest(), ddb, sqs, timeout=0, step=0)
    for dataset, snap in set(written):
        ddb.put_item(TableName="t-late", Item={"pk": {"S": f"{dataset}#{snap}"}, "sk": {"S": "page#001"}})
    r = rm.load(out, manifest, Ingest(), ddb, sqs, timeout=0, step=0)
    assert (r["pages"], r["records"], r["dlq_messages"]) == (16, 5600, 0)
    assert r["first_load"] is False and r["records_per_second"] is None, "a second load must not be timed"


# ---------- real_checks ----------
class FakeS3:
    def __init__(self, error=None, message=""):
        self.error, self.message = error, message

    def list_objects_v2(self, **kw):
        if self.error:
            raise ClientError({"Error": {"Code": self.error, "Message": self.message}}, "ListObjectsV2")


BUCKETS = {"replay_bucket": "a", "lake_bucket": "b", "logs_bucket": "c"}


@pytest.mark.parametrize("https, http, ok", [
    (FakeS3(), FakeS3("AccessDenied", "with an explicit deny in a resource-based policy"), True),
    (FakeS3(), FakeS3(), False),                                   # plain HTTP works
    (FakeS3("AccessDenied"), FakeS3("AccessDenied"), False),       # nothing works, so nothing is shown
    (FakeS3(), FakeS3("NoSuchBucket"), False)])
def test_tls_needs_the_https_control(https, http, ok):
    rows = real_checks.tls(BUCKETS, https, http)
    assert [r["ok"] for r in rows] == [ok] * 3


class Resp:
    def __init__(self, status, headers=()):
        self.status_code, self.headers = status, dict(headers)


def test_gateway_wants_every_header_on_its_own_403():
    full = {**real_checks.GATEWAY_HEADERS, "Content-Security-Policy": "sandbox"}
    less = {k: v for k, v in full.items() if k != "Cache-Control"}

    def rows(headers, status=403):
        return real_checks.gateway("b", "sandbox", get=lambda u, timeout: Resp(200) if u.endswith("/health") else Resp(status, headers),
                                   post=lambda u, timeout: Resp(status, headers))
    assert all(r["ok"] for r in rows(full))
    assert [r["ok"] for r in rows(less)] == [False, False, True]
    assert rows(less)[0]["headers_wrong_or_missing"] == {"Cache-Control": None}
    assert not rows(full, status=502)[0]["ok"]


def test_a_probe_that_crashes_is_a_failure():
    class Lam:
        def invoke(self, **kw):
            return {"FunctionError": "Unhandled", "Payload": io.BytesIO(b'{"errorType": "ImportError"}')}
    rows = real_checks.permissions({"probes": {"api": "p"}}, Lam(), {"raw_key": "raw/x"})
    assert [(r["ok"], r["code"]) for r in rows] == [(False, "ImportError")]


def test_the_bytes_for_the_probe_are_known_to_decrypt():
    class Kms:
        plain = b"permission-probe"

        def encrypt(self, KeyId, Plaintext):
            return {"CiphertextBlob": b"locked"}

        def decrypt(self, KeyId, CiphertextBlob):
            assert (KeyId, CiphertextBlob) == ("key", b"locked")
            return {"Plaintext": self.plain}
    assert base64.b64decode(real_checks.ciphertext("key", Kms())) == b"locked"
    Kms.plain = b"other"
    with pytest.raises(RuntimeError):
        real_checks.ciphertext("key", Kms())


# ---------- real_leftovers ----------
class Aws:
    """moto where requirements.txt covers the service, empty answers elsewhere."""
    REAL = ("dynamodb", "sqs", "s3", "cloudwatch", "sns", "events", "logs", "iam")

    def __init__(self, tagged=(), key="PendingDeletion"):
        self.tagged, self.key = tagged, key

    def __call__(self, service):
        if service in self.REAL:
            return boto3.client(service)
        aws = self

        class Empty:
            def get_paginator(self, op):
                class P:
                    def paginate(self, **kw):
                        return [{"ResourceTagMappingList": [{"ResourceARN": a} for a in aws.tagged]}]
                return P()

            def describe_key(self, KeyId):
                return {"KeyMetadata": {"KeyState": aws.key, "DeletionDate": dt.datetime(2026, 1, 9)}}

            def list_work_groups(self):
                return {"WorkGroups": [{"Name": "primary"}]}  # every account has it
        return Empty()


KEY = "arn:aws:kms:ap-southeast-1:123456789012:key/0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"


def test_leftovers_empty_account(account):
    left, staying = real_leftovers.scan("sgtc-dev", "p", Aws([KEY]))
    assert left == [] and staying == [("KMS key", "deleted on 2026-01-09 by AWS, not billed while it waits")]


def test_leftovers_finds_what_has_no_tag(account):
    boto3.client("sqs").create_queue(QueueName="sgtc-dev-pages")
    boto3.client("sqs").create_queue(QueueName="other")
    boto3.client("logs").create_log_group(logGroupName="/aws/lambda/sgtc-dev-api")
    boto3.client("iam").create_role(RoleName="sgtc-dev-api", AssumeRolePolicyDocument="{}")
    left, _ = real_leftovers.scan("sgtc-dev", "p", Aws())
    assert set(left) == {("SQS queue", "sgtc-dev-pages"), ("log group", "/aws/lambda/sgtc-dev-api"), ("IAM role", "sgtc-dev-api")}


def test_leftovers_a_lookup_that_fails_is_not_an_empty_answer(account):
    class NoIam(Aws):
        def __call__(self, service):
            real = super().__call__(service)
            if service != "iam":
                return real

            class Denied:
                def get_paginator(self, op):
                    raise ClientError({"Error": {"Code": "AccessDenied", "Message": ""}}, "ListRoles")
            return Denied()
    left, staying = real_leftovers.scan("sgtc-dev", "p", NoIam())
    assert left == [("not checked", "IAM role: AccessDenied")] and staying == [("not checked", "ListRoles: AccessDenied")]


def test_leftovers_a_live_key_and_a_renamed_resource_count(account):
    left, staying = real_leftovers.scan("sgtc-dev", "p", Aws([KEY, "arn:aws:sns:ap-southeast-1:123456789012:odd"], key="Enabled"))
    assert left == [("KMS key", "state Enabled, US$1 a month"), ("tagged", "odd")] and staying == []


def test_by_hand_says_where_and_in_which_order():
    left = [("KMS alias", "alias/sgtc-dev-data"), ("S3 bucket", "sgtc-dev-lake"), ("IAM role", "sgtc-dev-api"),
            ("Lambda function", "sgtc-dev-api"), ("test queue", "itest-alarm-probe"), ("SQS queue", "sgtc-dev-pages"),
            ("REST API", "sgtc-dev-api"), ("tagged", "odd"), ("KMS key", "state Enabled")]
    lines = real_leftovers.by_hand(left)
    steps = [ln.split(". ")[1].split(" >")[0] for ln in lines if ln[0].isdigit()]
    assert steps == ["API Gateway", "Lambda", "SQS", "S3", "IAM", "KMS"]
    assert all(any(name in ln for ln in lines) for _, name in left)
    assert "Empty" in next(ln for ln in lines if "S3 >" in ln) and lines[-1].strip() == "tagged: odd"


def test_by_hand_covers_every_kind_the_search_reports(account):
    class Any:
        """Finds one of everything."""
        def __call__(self, service):
            return self

        def __getattr__(self, op):
            row = {k: "sgtc-dev-x" for k in ("Name", "TopicArn", "FunctionName", "name", "logGroupName", "AlarmName", "RoleName")}
            row = {**row, "TopicArn": "a:sgtc-dev-x", "AliasName": "alias/sgtc-dev-x"}
            return lambda **kw: {"QueueUrls": ["q/sgtc-dev-x"], "Buckets": [row], "Rules": [row], "WorkGroups": [row]}

        def get_paginator(self, op):
            row = self.__getattr__("x")()["Buckets"][0]
            keys = ("Topics", "Functions", "items", "logGroups", "MetricAlarms", "Roles", "Aliases", "stateMachines")
            return types.SimpleNamespace(paginate=lambda **kw: [{**{k: [row] for k in keys}, "TableNames": ["sgtc-dev-x"],
                                                                 "DatabaseList": [{"Name": "sgtc_dev"}]}])
    kinds = {k for k, _ in real_leftovers.by_name("sgtc-dev", Any())}
    assert len(kinds) == 15 and kinds <= {k for ks, _ in real_leftovers.BY_HAND for k in ks}


def test_wait_until_gives_up():
    clock = iter(range(100)).__next__
    assert real_common.wait_until(lambda: "x", 5, 1, "x", clock, lambda s: None)[0] == "x"
    with pytest.raises(TimeoutError, match="no thing after 5 s"):
        real_common.wait_until(lambda: None, 5, 1, "thing", clock, lambda s: None)
