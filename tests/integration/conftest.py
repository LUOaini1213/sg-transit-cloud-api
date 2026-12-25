"""Integration tests against the stack deployed by terraform.

Needs STACK_OUTPUTS pointing at `terraform output -json`, and either LocalStack
on AWS_ENDPOINT_URL (default http://localhost:4566) or, with STACK_TARGET=aws,
the credentials of a real account (scripts/real_aws.sh test).

A real account is slower where LocalStack is instant: metrics, alarms and
counters follow minutes later. SLOW stretches those waits, nothing else.
"""
import gzip
import json
import os
import pathlib
import time

import boto3
import requests
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "fixtures" / "datamall"
REAL = os.environ.get("STACK_TARGET") == "aws"
SLOW = 4 if REAL else 1
if REAL:
    assert not os.environ.get("AWS_ENDPOINT_URL"), "STACK_TARGET=aws, but AWS_ENDPOINT_URL points somewhere else"
else:
    ENDPOINT = os.environ.setdefault("AWS_ENDPOINT_URL", "http://localhost:4566")
    os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
    os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("AWS_DEFAULT_REGION", "ap-southeast-1")


_outcomes = {}


def pytest_runtest_logreport(report):
    if report.when == "call" or report.outcome != "passed":  # a failed fixture never reaches "call"
        _outcomes[report.nodeid.split("::", 1)[1]] = {"outcome": report.outcome, "seconds": round(report.duration, 1)}


def pytest_sessionfinish():
    """TEST_REPORT names a file for test names and outcomes. No failure texts:
    they can quote addresses."""
    if os.environ.get("TEST_REPORT"):
        pathlib.Path(os.environ["TEST_REPORT"]).write_text(json.dumps({
            "passed": sum(o["outcome"] == "passed" for o in _outcomes.values()), "total": len(_outcomes),
            "tests": [{"test": name, **o} for name, o in _outcomes.items()]}, indent=2) + "\n")


@pytest.fixture(scope="session")
def out():
    raw = json.loads(pathlib.Path(os.environ["STACK_OUTPUTS"]).read_text())
    return {k: v["value"] for k, v in raw.items()}


@pytest.fixture(scope="session")
def base(out, ingested):
    url = out["invoke_url"] if REAL else f"{ENDPOINT}/_aws/execute-api/{out['api_id']}/{out['stage']}"
    # The first call after a long ingest can hit a Lambda cold start on
    # LocalStack (a new container), which takes longer than the 10 s request
    # timeout the tests use. Warm the function once with a generous timeout.
    requests.get(f"{url}/health", timeout=120)
    return url


@pytest.fixture(scope="session")
def manifest():
    return json.loads((FIXTURES / "manifest.json").read_text())


def fixture_no_reading(snapshot):
    """Count rows the API marks as 'no reading' straight from the fixture files
    (band 0 with empty speeds), independent of the validator under test."""
    n = 0
    for f in sorted((FIXTURES / "TrafficSpeedBands" / snapshot).glob("page-*.json.gz")):
        for r in json.loads(gzip.decompress(f.read_bytes()))["value"]:
            n += r["SpeedBand"] == 0 and r["MinimumSpeed"] == "" and r["MaximumSpeed"] == ""
    return n


def invoke(fn, payload):
    lam = boto3.client("lambda")
    r = lam.invoke(FunctionName=fn, Payload=json.dumps(payload).encode())
    body = json.loads(r["Payload"].read())
    assert "FunctionError" not in r, body
    return body


def queue_depth(url):
    a = boto3.client("sqs").get_queue_attributes(
        QueueUrl=url, AttributeNames=["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"])
    return int(a["Attributes"]["ApproximateNumberOfMessages"]) + int(a["Attributes"]["ApproximateNumberOfMessagesNotVisible"])


def wait_until(pred, timeout, step=2.0, what="condition"):
    t0 = time.time()
    while time.time() - t0 < timeout:
        v = pred()
        if v:
            return v
        time.sleep(step)
    raise AssertionError(f"timed out after {timeout}s waiting for {what}")


def drained(url):
    """Queue empty three times in a row. The depth is approximate on AWS and can
    read 0 for a moment while messages are still arriving."""
    return all(queue_depth(url) == 0 and (time.sleep(1) or True) for _ in range(3))


def pages_done(out, runs):
    """Page summaries written for these runs; process writes them after the data."""
    ddb = boto3.client("dynamodb")
    return sum(ddb.query(TableName=out["tables"]["meta"], Select="COUNT",
                         KeyConditionExpression="pk = :p AND begins_with(sk, :s)",
                         ExpressionAttributeValues={":p": {"S": f"{r['dataset']}#{r['snapshot']}"},
                                                    ":s": {"S": "page#"}})["Count"] for r in runs)


@pytest.fixture(scope="session")
def ingested(out, manifest):
    """Ingest bus stops and every speed snapshot once, wait for the queue to drain.
    LOAD_REPORT names the report of a load that has already done this."""
    if os.environ.get("LOAD_REPORT"):
        done = json.loads(pathlib.Path(os.environ["LOAD_REPORT"]).read_text())
        return {"runs": done["runs"], "seconds": done["seconds"] or 0.0}
    t0 = time.time()
    runs = [invoke(out["functions"]["ingest"], {"dataset": "BusStops"})]
    for snap in sorted(manifest["snapshots"]):
        runs.append(invoke(out["functions"]["ingest"], {"dataset": "TrafficSpeedBands", "snapshot": snap}))
    wait_until(lambda: queue_depth(out["queue_url"]) == 0 and pages_done(out, runs) == sum(r["pages"] for r in runs),
               600, 3, "every page to be processed")
    return {"runs": runs, "seconds": time.time() - t0}
