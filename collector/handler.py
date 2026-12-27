"""Collects live LTA DataMall data on time, one Lambda invocation per slot.

EventBridge Scheduler starts it with {"dataset": ..., "slot": "<scheduled time>"}.
A slot is stored once: a second delivery of the same slot finds the manifest row
and does nothing. The manifest (DynamoDB) says for every slot how late the pull
started, how many rows came, and how many links still had the value of the slot
before, because a feed that answers but no longer changes looks healthy otherwise.

The DataMall key is read from SSM Parameter Store at run time. It is not in the
code, in Terraform's state or in the logs.
"""
import csv
import datetime as dt
import gzip
import hashlib
import io
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import boto3
from boto3.dynamodb.conditions import Key

BASE = "https://datamall2.mytransport.sg/ltaodataservice"
SGT = dt.timezone(dt.timedelta(hours=8))
PAGE = 500
WORKERS = 4
MAX_PAGES = 600  # twice what the network needs; stops a feed that never ends
FROZEN = 0.99    # normally about 63 % of the links keep their band for 15 minutes
_cache = {}


class QuotaExceeded(RuntimeError):
    """DataMall's rate-limit fault; asking again at once only spends more of it."""


def _client(name):
    return _cache.setdefault(name, boto3.client(name))


def _table():
    return _cache.setdefault("table", boto3.resource("dynamodb").Table(os.environ["MANIFEST"]))


def api_key():
    if "key" not in _cache:
        value = _client("ssm").get_parameter(Name=os.environ["KEY_PARAMETER"], WithDecryption=True)["Parameter"]["Value"]
        _cache["key"] = value.strip().strip('"')
    return _cache["key"]


def get(path, params, key, tries=4, sleep=time.sleep, opener=urllib.request.urlopen):
    """One GET as JSON. Retries short faults, waits longer after a quota fault."""
    req = urllib.request.Request(f"{BASE}/{path}?{urllib.parse.urlencode(params)}",
                                 headers={"AccountKey": key, "accept": "application/json"})
    for i in range(tries):
        try:
            with opener(req, timeout=20) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as exc:
            quota = exc.code == 429 or "quota" in exc.read().decode("utf-8", "replace").lower()
            if exc.code in (401, 403) and not quota:
                raise RuntimeError(f"DataMall refused the key (HTTP {exc.code})") from None
            if i == tries - 1:
                raise (QuotaExceeded if quota else RuntimeError)(f"{path}: HTTP {exc.code}") from None
            sleep(20 if quota else 2 * (i + 1))
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            if i == tries - 1:
                raise RuntimeError(f"{path}: {type(exc).__name__}") from None
            sleep(2 * (i + 1))


def fetch_links(key, fetch=get):
    """All speed bands, WORKERS pages at a time until a short page."""
    rows = []
    with ThreadPoolExecutor(WORKERS) as ex:
        for base in range(0, MAX_PAGES, WORKERS):
            for body in ex.map(lambda i: fetch("v4/TrafficSpeedBands", {"$skip": i * PAGE}, key), range(base, base + WORKERS)):
                rows += body["value"]
                if len(body["value"]) < PAGE:
                    return rows
    raise RuntimeError("the feed did not end")


def speedbands(key, fetch=get):
    rows = fetch_links(key, fetch)
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\n")
    w.writerow(["LinkID", "SpeedBand", "MinimumSpeed", "MaximumSpeed"])
    w.writerows([r["LinkID"], r["SpeedBand"], r["MinimumSpeed"], r["MaximumSpeed"]] for r in rows)
    bands = {str(r["LinkID"]): r["SpeedBand"] for r in rows}
    return out.getvalue().encode(), bands, {"rows": len(rows), "distinct": len(bands),
                                            "no_reading": sum(not r["SpeedBand"] for r in rows)}


def busarrival(key, fetch=get):
    """One call per stop. A stop that fails is kept with its error, the others are stored."""
    def one(stop):
        t = dt.datetime.now(SGT).isoformat(timespec="milliseconds")
        try:
            return {"stop": stop, "t": t, "status": "ok", "services": fetch("v3/BusArrival", {"BusStopCode": stop}, key).get("Services", [])}
        except QuotaExceeded:
            raise
        except RuntimeError as exc:
            return {"stop": stop, "t": t, "status": str(exc), "services": []}
    with ThreadPoolExecutor(WORKERS) as ex:
        rows = list(ex.map(one, os.environ["STOPS"].split(",")))
    seen = {f"{r['stop']}/{s['ServiceNo']}": s["NextBus"].get("EstimatedArrival", "") for r in rows for s in r["services"]}
    body = "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows).encode()
    return body, seen, {"rows": len(rows), "distinct": len(seen), "no_reading": sum(r["status"] != "ok" for r in rows)}


DATASETS = {"speedbands": (speedbands, "csv"), "busarrival": (busarrival, "jsonl")}


def unchanged(now, before):
    """Share of the entries present in both slots that kept their value."""
    both = now.keys() & before.keys()
    return round(sum(now[k] == before[k] for k in both) / len(both), 4) if both else None


def parse_slot(text):
    """Scheduler sends the planned time in UTC, for example 2026-12-28T22:30:00Z."""
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(SGT).replace(second=0, microsecond=0)


def metrics(dataset, **values):
    _client("cloudwatch").put_metric_data(Namespace="SgCollector", MetricData=[
        {"MetricName": k, "Value": float(v), "Dimensions": [{"Name": "Dataset", "Value": dataset}]}
        for k, v in values.items() if v is not None])


def collect(event, context=None, fetch=get, now=None):
    dataset = event["dataset"]
    read, kind = DATASETS[dataset]
    slot, began = parse_slot(event["slot"]), now or dt.datetime.now(SGT)
    row = {"pk": dataset, "sk": slot.strftime("%Y-%m-%dT%H:%M")}
    if _table().get_item(Key=row, ConsistentRead=True).get("Item"):
        return {**row, "status": "already stored"}
    t0 = time.monotonic()
    body, values, facts = read(api_key(), fetch)
    if not facts["rows"] or facts["no_reading"] == facts["rows"]:
        raise RuntimeError(f"{dataset}: nothing usable in {facts['rows']} rows")
    took = round(time.monotonic() - t0, 1)
    s3, bucket, state = _client("s3"), os.environ["BUCKET"], f"state/{dataset}.json.gz"
    try:
        last = json.loads(gzip.decompress(s3.get_object(Bucket=bucket, Key=state)["Body"].read()))
    except s3.exceptions.NoSuchKey:
        last = {"slot": None, "values": {}}
    gap = (slot - dt.datetime.fromisoformat(last["slot"])).total_seconds() / 60 if last["slot"] else None
    same = unchanged(values, last["values"]) if gap and 0 < gap <= 20 else None
    key = f"raw/{dataset}/dt={slot:%Y-%m-%d}/{slot:%H%M}.{kind}.gz"
    s3.put_object(Bucket=bucket, Key=key, Body=gzip.compress(body, mtime=0))
    if gap is None or gap > 0:
        s3.put_object(Bucket=bucket, Key=state, Body=gzip.compress(json.dumps({"slot": slot.isoformat(), "values": values}).encode(), mtime=0))
    late = max(0, round((began - slot).total_seconds()))
    row.update(key=key, sha256=hashlib.sha256(body).hexdigest(), late_s=late, pull_s=str(took),
               unchanged=str(same) if same is not None else "n/a", frozen=bool(same is not None and same >= FROZEN), **facts)
    _table().put_item(Item=row)  # last, so that a manifest row means the file is there
    metrics(dataset, SlotsStored=1, LateSeconds=late, Rows=facts["rows"], UnchangedShare=same)
    print(json.dumps({k: v for k, v in row.items() if k != "sha256"}))
    return {**row, "status": "stored"}


def planned(day):
    """The slots of one Singapore day, as in infra/main.tf. The morning grid is the
    one the GitHub Actions collectors have, so the two can be compared."""
    at = lambda h, m=0: f"{day}T{h:02d}:{m:02d}"  # noqa: E731
    speed = {at(6, 30), at(6, 45), at(10)} | {at(h, m) for h in (7, 8, 9) for m in (0, 15, 30, 45)}
    night = {at(h) for h in (0, 1, 2, 3, 4, 5, 22, 23)}
    bus = {at(6, m) for m in range(30, 60, 2)} | {at(h, m) for h in (7, 8, 9) for m in range(0, 60, 2)} | {at(10)}
    return {"speedbands": speed | night, "busarrival": bus}


def check(event, context=None, now=None):
    """Once a day: planned slots against stored ones, from the first stored slot on.
    Raises nothing: a missing slot is a metric, and an alarm watches it."""
    now = now or dt.datetime.now(SGT)
    limit = (now - dt.timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M")
    report = {}
    for dataset in DATASETS:
        first = _table().query(KeyConditionExpression=Key("pk").eq(dataset), Limit=1)["Items"]
        want, have = set(), {}
        for back in (1, 0):
            day = (now - dt.timedelta(days=back)).strftime("%Y-%m-%d")
            want |= {s for s in planned(day)[dataset] if first and first[0]["sk"] <= s <= limit}
            page = _table().query(KeyConditionExpression=Key("pk").eq(dataset) & Key("sk").begins_with(day))
            have.update({i["sk"]: i for i in page["Items"]})
        missing = sorted(want - have.keys())
        report[dataset] = {"planned": len(want), "stored": len(want & have.keys()), "missing": missing,
                           "frozen": sorted(k for k, i in have.items() if i.get("frozen"))}
        metrics(dataset, SlotsMissing=len(missing), SlotsFrozen=len(report[dataset]["frozen"]))
    day = f"{now:%Y-%m-%d}"
    _client("s3").put_object(Bucket=os.environ["BUCKET"], Key=f"checks/{day}.json", Body=json.dumps(report, indent=1).encode())
    print(json.dumps(report))
    return report
