"""The permission probe must not take a broken call for a refused one, nor a
refusal of something else for the one it is looking for."""
import base64
import importlib.util
import json

import pytest
from botocore.exceptions import ClientError

from conftest import ROOT


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


probe = _load("probe", "infra/probe/probe.py")
check_iam = _load("check_iam_for_probe", "scripts/check_iam.py")

ENV = {"STOPS_TABLE": "stops", "SPEEDS_TABLE": "speeds", "META_TABLE": "meta", "RAW_BUCKET": "lake",
       "REPLAY_BUCKET": "replay", "QUEUE_URL": "https://queue", "KMS_KEY_ID": "key"}
OPERATION = {"dynamodb:GetItem": "get_item", "dynamodb:PutItem": "put_item", "dynamodb:DeleteItem": "delete_item",
             "dynamodb:Scan": "scan", "s3:GetObject": "get_object", "s3:PutObject": "put_object",
             "s3:ListBucket": "list_objects_v2", "sqs:SendMessage": "send_message", "sqs:ReceiveMessage": "receive_message",
             "cloudwatch:PutMetricData": "put_metric_data", "kms:GenerateDataKey": "generate_data_key",
             "kms:Decrypt": "decrypt"}
ACTION = {(a.split(":")[0], op): a for a, op in OPERATION.items()}
EVENT = {"raw_key": "raw/x", "ciphertext": base64.b64encode(b"locked").decode()}


def denied(action, code="AccessDeniedException"):
    return ClientError({"Error": {"Code": code, "Message": f"User: arn:aws:sts::123456789012:assumed-role/x is not authorized to "
                        f"perform: {action} because no identity-based policy allows the {action} action"}}, action)


class FakeAws:
    """answer(service, operation, kwargs) returns a value or raises."""

    def __init__(self, answer):
        self.answer, self.calls = answer, []

    def __call__(self, service):
        aws = self

        class Client:
            def __getattr__(self, op):
                def call(**kw):
                    aws.calls.append((service, op, kw))
                    return aws.answer(service, op, kw)
                return call
        return Client()


@pytest.fixture(autouse=True)
def env(monkeypatch):
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)


@pytest.mark.parametrize("role", ["ingest", "process", "api"])
def test_each_row_calls_the_action_it_names(role):
    aws = FakeAws(lambda *a: {})
    rows = probe.run(role, EVENT, aws)
    assert [(s, op) for s, op, _ in aws.calls] == [(r["action"].split(":")[0], OPERATION[r["action"]]) for r in rows]
    assert [r["expect"] for r in rows].count("allow") == 1 and rows[0]["expect"] == "allow"


@pytest.mark.parametrize("role", ["ingest", "process", "api"])
def test_nothing_forbidden_may_succeed(role):
    """If AWS lets everything through, only the control passes."""
    rows = probe.run(role, EVENT, FakeAws(lambda *a: {}))
    assert [r["ok"] for r in rows] == [True] + [False] * (len(rows) - 1)


@pytest.mark.parametrize("role", ["ingest", "process", "api"])
def test_refused_everywhere_fails_the_control(role):
    def answer(service, op, kw):  # SQS names its actions in lower case
        raise denied(ACTION[service, op].lower() if service == "sqs" else ACTION[service, op])
    rows = probe.run(role, EVENT, FakeAws(answer))
    assert [r["ok"] for r in rows] == [False] + [True] * (len(rows) - 1)
    assert {r["reason"] for r in rows} == {"no identity-based policy allows"}


def test_a_refusal_of_something_else_proves_nothing():
    """An API role that may read raw pages is still stopped by the key policy.
    The row must not pass for that."""
    def answer(service, op, kw):
        raise denied("kms:Decrypt" if service == "s3" else ACTION[service, op], "AccessDenied")
    row = next(r for r in probe.run("api", EVENT, FakeAws(answer)) if r["action"] == "s3:GetObject")
    assert (row["ok"], row["outcome"], row["refused_action"]) == (False, "refused for another reason", "kms:Decrypt")

    def silent(service, op, kw):
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "Access Denied"}}, op)
    rows = probe.run("api", EVENT, FakeAws(silent))
    assert {r["outcome"] for r in rows} == {"refused, action not named"} and not any(r["ok"] for r in rows)


def test_every_role_tries_the_key_with_an_action_it_has():
    """Only then is it the kms:ViaService condition that refuses."""
    for role in ("ingest", "process", "api"):
        aws = FakeAws(lambda *a: {})
        rows = [r for r in probe.run(role, EVENT, aws) if r["action"].startswith("kms:")]
        assert len(rows) == 1 and rows[0]["action"] in check_iam.EXPECTED[role]
        assert [kw["KeyId"] for s, _, kw in aws.calls if s == "kms"] == ["key"]
        assert all(kw["CiphertextBlob"] == b"locked" for _, op, kw in aws.calls if op == "decrypt")


@pytest.mark.parametrize("exc", [
    ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "no table"}}, "PutItem"),
    ClientError({"Error": {"Code": "NoSuchKey", "Message": "no key"}}, "GetObject"),
    ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow down"}}, "PutItem"), TimeoutError("no route")])
def test_other_errors_are_not_refusals(exc):
    def answer(*a):
        raise exc
    rows = probe.run("api", EVENT, FakeAws(answer))
    assert {r["outcome"] for r in rows} == {"error"} and not any(r["ok"] for r in rows)


def test_reason_names_the_policy_type_without_arns():
    assert probe.reason("User: arn:aws:iam::123456789012:user/x is not authorized to perform: s3:ListBucket on resource: "
                        '"arn:aws:s3:::b" with an explicit deny in a resource-based policy') == "explicit deny in a resource-based policy"
    assert probe.reason("Access Denied") is None


def test_forbidden_rows_are_outside_the_roles_policy():
    """A deny row either names an action the role does not have at all, or one it
    has only for another resource, prefix, namespace or service."""
    elsewhere = {("ingest", "s3:ListBucket"), ("ingest", "s3:GetObject"), ("ingest", "s3:PutObject"),
                 ("ingest", "dynamodb:PutItem"), ("ingest", "cloudwatch:PutMetricData"), ("ingest", "kms:GenerateDataKey"),
                 ("process", "s3:PutObject"), ("process", "s3:GetObject"), ("process", "kms:GenerateDataKey"),
                 ("api", "kms:Decrypt")}
    for role, rows in probe.CHECKS.items():
        for expect, action, _, _ in rows:
            has = action in check_iam.EXPECTED[role]
            assert has if expect == "allow" else has == ((role, action) in elsewhere), (role, action)


def test_the_docs_give_the_right_count():
    n = sum(expect == "deny" for rows in probe.CHECKS.values() for expect, *_ in rows)
    assert f"tries {n} things it must not do" in (ROOT / "docs" / "REAL_AWS.md").read_text(encoding="utf-8")


def test_handler_runs_the_role_from_its_environment(monkeypatch, capsys):
    monkeypatch.setenv("PROBE_ROLE", "api")
    monkeypatch.setattr(probe, "run", lambda role, event: [{"role": role, "raw": event["raw_key"]}])
    assert probe.handler({"raw_key": "raw/x"}, None) == {"results": [{"role": "api", "raw": "raw/x"}]}
    assert json.loads(capsys.readouterr().out)["event"] == "permission_probe"
