"""collector/handler.py: what is stored, what is refused, what counts as missing."""
import datetime as dt
import gzip
import importlib.util
import io
import json
import pathlib
import re
import urllib.error

import boto3
import pytest
from moto import mock_aws

ROOT = pathlib.Path(__file__).resolve().parents[2]
SGT = dt.timezone(dt.timedelta(hours=8))


@pytest.fixture
def c(monkeypatch):
    for k, v in {"AWS_DEFAULT_REGION": "ap-southeast-1", "AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x",
                 "BUCKET": "bucket", "MANIFEST": "manifest", "KEY_PARAMETER": "/k", "STOPS": "1,2,3"}.items():
        monkeypatch.setenv(k, v)
    with mock_aws():
        boto3.client("s3").create_bucket(Bucket="bucket", CreateBucketConfiguration={"LocationConstraint": "ap-southeast-1"})
        boto3.client("dynamodb").create_table(
            TableName="manifest", BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": k, "AttributeType": "S"} for k in ("pk", "sk")])
        spec = importlib.util.spec_from_file_location("collector_handler", ROOT / "collector" / "handler.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        monkeypatch.setattr(mod, "api_key", lambda: "secret")
        yield mod


def feed(n=1200, shift=0):
    def fetch(path, params, key):
        if path == "v3/BusArrival":
            return {"Services": [{"ServiceNo": "10", "NextBus": {"EstimatedArrival": f"t{shift}"}}]}
        s = params["$skip"]
        return {"value": [{"LinkID": str(i), "SpeedBand": (i + shift) % 8 + 1, "MinimumSpeed": "0", "MaximumSpeed": "9"}
                          for i in range(s, min(s + 500, n))]}
    return fetch


def at(text):
    return dt.datetime.fromisoformat(text).replace(tzinfo=SGT)


def go(c, slot, fetch, dataset="speedbands", late=3):
    utc = at(slot).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return c.collect({"dataset": dataset, "slot": utc}, fetch=fetch, now=at(slot) + dt.timedelta(seconds=late))


def test_a_slot_is_stored_whole_and_once(c):
    r = go(c, "2026-12-28T06:30", feed())
    assert (r["status"], r["rows"], r["distinct"], r["late_s"]) == ("stored", 1200, 1200, 3)
    assert r["key"] == "raw/speedbands/dt=2026-12-28/0630.csv.gz"
    lines = gzip.decompress(boto3.client("s3").get_object(Bucket="bucket", Key=r["key"])["Body"].read()).decode().split()
    assert lines[0] == "LinkID,SpeedBand,MinimumSpeed,MaximumSpeed" and len(lines) == 1201 and lines[1] == "0,1,0,9"

    def never(*a):
        raise AssertionError("asked DataMall again")
    assert go(c, "2026-12-28T06:30", never)["status"] == "already stored"


def test_a_full_last_page_is_not_the_end(c):
    assert go(c, "2026-12-28T06:30", feed(n=2000))["rows"] == 2000


def test_a_feed_that_stops_changing_is_marked(c):
    go(c, "2026-12-28T06:30", feed())
    assert not go(c, "2026-12-28T06:45", feed(shift=1))["frozen"]
    r = go(c, "2026-12-28T07:00", feed(shift=1))
    assert r["frozen"] and r["unchanged"] == "1.0"
    # hours apart, equal values prove nothing
    assert go(c, "2026-12-28T10:00", feed(shift=1))["unchanged"] == "n/a"


def test_a_late_retry_does_not_replace_the_newer_state(c):
    go(c, "2026-12-28T07:00", feed(shift=1))
    go(c, "2026-12-28T06:45", feed(shift=5))
    assert go(c, "2026-12-28T07:15", feed(shift=1))["frozen"]


def test_nothing_is_stored_from_an_empty_or_dead_feed(c):
    for dataset, fetch in (("speedbands", lambda *a: {"value": []}), ("busarrival", dead)):
        with pytest.raises(RuntimeError, match="nothing usable"):
            go(c, "2026-12-28T06:30", fetch, dataset)
    assert boto3.client("dynamodb").scan(TableName="manifest")["Count"] == 0


def dead(*a):
    raise RuntimeError("HTTP 500")


def test_one_dead_stop_does_not_lose_the_others(c):
    def fetch(path, params, key):
        return dead() if params["BusStopCode"] == "2" else feed()(path, params, key)
    r = go(c, "2026-12-28T06:30", fetch, "busarrival")
    assert (r["rows"], r["no_reading"], r["distinct"]) == (3, 1, 2)


def http(code, text):
    return urllib.error.HTTPError("https://x", code, "", {}, io.BytesIO(text.encode()))


def test_get_retries_faults_but_not_a_refused_key(c):
    waits, answers = [], [http(500, ""), http(500, "Rate limit quota violation"), io.BytesIO(b'{"value": []}')]

    def opener(req, timeout):
        assert req.get_header("Accountkey") == "secret"
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a
    assert c.get("p", {"$skip": 0}, "secret", sleep=waits.append, opener=opener) == {"value": []}
    assert waits == [2, 20]  # a quota fault needs a longer pause
    answers[:] = [http(401, "no")]
    with pytest.raises(RuntimeError, match="refused the key") as exc:
        c.get("p", {}, "secret", sleep=waits.append, opener=opener)
    assert "secret" not in str(exc.value)


def test_check_names_the_missing_slots(c):
    for t in ("06:30", "06:45", "07:15"):
        go(c, f"2026-12-28T{t}", feed())
    r = c.check({}, now=at("2026-12-28T07:40"))["speedbands"]
    # 07:30 is too fresh to be called missing; slots before the first stored one were never due
    assert r == {"planned": 4, "stored": 3, "missing": ["2026-12-28T07:00"], "frozen": ["2026-12-28T06:45"]}


def test_the_plan_is_the_schedule(c):
    """planned() and the cron lines in main.tf must mean the same slots."""
    def field(text, top):
        out = set()
        for part in text.split(","):
            span, _, step = part.partition("/")
            lo, _, hi = span.partition("-")
            lo = 0 if lo == "*" else int(lo)
            out |= set(range(lo, int(hi) + 1 if hi else (top if step else lo + 1), int(step or 1)))
        return out
    slots = {"speedbands": set(), "busarrival": set()}
    tf = (ROOT / "collector" / "main.tf").read_text(encoding="utf-8")
    for dataset, m, h in re.findall(r'dataset = "(\w+)", cron = "cron\((\S+) (\S+) \* \* \? \*\)"', tf):
        slots[dataset] |= {f"2026-12-28T{a:02d}:{b:02d}" for a in field(h, 24) for b in field(m, 60)}
    assert slots == c.planned("2026-12-28")
    assert len(slots["speedbands"]) == 15 + 8 and len(slots["busarrival"]) == 106
