"""Measurements on the stack deployed in a real AWS account.

    load       ingest every recorded page and time it until the last page
               summary is written
    latency    client-side API latency (scripts/bench_api.py)
    cold       cold and warm starts of the API function, from Lambda's own
               REPORT lines
    alarms     make the DLQ alarm and the p95 latency alarm change state and
               read the transitions back from the alarm history
    traces     what X-Ray recorded for the API
    kms        which role used the key, through which service, from CloudTrail
    metrics    CloudWatch's own numbers for the same traffic
    reset      before the integration tests: clear what an interrupted test left

Each step writes reports/real/<step>.json (not committed; it holds the account
id). Usage: python scripts/real_measure.py <step> [<step> ...]
"""
import collections
import datetime as dt
import json
import pathlib
import re
import sys
import time

import boto3
from botocore.config import Config

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import bench_api  # noqa: E402
import real_common as rc  # noqa: E402

COLD_RUNS, WARM_PER_COLD = 10, 5
COLD_MARK = "cold start measurement"
# What the tests themselves put on the page queue: the bad page of
# tests/integration/test_deployed.py, and the message of infra/probe/probe.py
# if a role was allowed to send it.
TEST_PAGE, PROBE_MESSAGE = "raw/TrafficSpeedBands/does-not-exist.json", "permission-probe"
TEST_QUEUE = "itest-alarm-probe"
API_EVENT = {"httpMethod": "GET", "resource": "/v1/stops/{code}", "pathParameters": {"code": "01012"}}


def now():
    return dt.datetime.now(dt.timezone.utc)


# ---------- load ----------
def pages_done(ddb, table, runs):
    """Page summaries written so far. process writes them after the data, so
    this is the end of the work; queue depth is only approximate on AWS and can
    read 0 while messages are still on their way."""
    n = 0
    for r in runs:
        n += ddb.query(TableName=table, Select="COUNT", KeyConditionExpression="pk = :p AND begins_with(sk, :s)",
                       ExpressionAttributeValues={":p": {"S": f"{r['dataset']}#{r['snapshot']}"},
                                                  ":s": {"S": "page#"}})["Count"]
    return n


def load(out, manifest, lam=None, ddb=None, sqs=None, timeout=900, step=1.0):
    # An ingest run may take up to 60 s; a client-side retry would start a second one.
    lam = lam or boto3.client("lambda", config=Config(read_timeout=90, retries={"total_max_attempts": 1}))
    ddb, sqs = ddb or boto3.client("dynamodb"), sqs or boto3.client("sqs")
    payloads = [{"dataset": "BusStops"}] + [{"dataset": "TrafficSpeedBands", "snapshot": s}
                                            for s in sorted(manifest["snapshots"])]
    meta = out["tables"]["meta"]
    before = pages_done(ddb, meta, [{"dataset": p["dataset"], "snapshot": p.get("snapshot", manifest["bus_stops_captured"])}
                                    for p in payloads])
    t0, runs = time.monotonic(), []
    for p in payloads:
        r = lam.invoke(FunctionName=out["functions"]["ingest"], Payload=json.dumps(p).encode())
        body = json.loads(r["Payload"].read())
        if "FunctionError" in r:
            raise RuntimeError(f"ingest failed for {p}: {body}")
        runs.append(body)
        print(f"  ingested {body['dataset']} {body['snapshot']}: {body['pages']} pages, {body['records']} records")
    ingest_s = time.monotonic() - t0
    pages = sum(r["pages"] for r in runs)
    rc.wait_until(lambda: pages_done(ddb, meta, runs) >= pages, timeout, step, f"{pages} processed pages")
    seconds = time.monotonic() - t0
    dlq = int(sqs.get_queue_attributes(QueueUrl=out["dlq_url"], AttributeNames=["ApproximateNumberOfMessages"])
              ["Attributes"]["ApproximateNumberOfMessages"])
    records = sum(r["records"] for r in runs)
    first = before == 0
    if not first:
        print(f"  {before} pages were already there, so this run is not timed")
    return {"finished_at": now().isoformat(), "runs": runs, "pages": pages, "records": records,
            "first_load": first, "seconds": round(seconds, 1) if first else None,
            "ingest_seconds": round(ingest_s, 1) if first else None,
            "records_per_second": round(records / seconds, 1) if first else None, "dlq_messages": dlq}


def page_errors(out, logs, limit=5):
    """Last errors the processing function logged, for a load that does not finish."""
    seen = []
    for p in logs.get_paginator("filter_log_events").paginate(
            logGroupName=f"/aws/lambda/{out['functions']['process']}", filterPattern="page_failed"):
        seen += [e["message"].strip() for e in p["events"]]
    return seen[-limit:]


# ---------- cold and warm starts ----------
def parse_report(log_tail):
    """Numbers from Lambda's REPORT line. Init Duration is there only on a cold start."""
    line = next((ln for ln in log_tail.splitlines() if ln.startswith("REPORT ")), None)
    if line is None:
        return None

    def field(name):
        m = re.search(rf"\s{name}: ([\d.]+) (?:ms|MB)", line)
        return float(m.group(1)) if m else None
    return {"duration_ms": field("(?<!Billed )(?<!Init )Duration"), "init_ms": field("Init Duration"),
            "memory_used_mb": field("Max Memory Used")}


def cold(out, lam=None, runs=COLD_RUNS, warm=WARM_PER_COLD):
    """A configuration change makes Lambda drop the existing execution
    environments, so the next call is a cold start. The description is put back
    at the end."""
    import base64
    lam = lam or boto3.client("lambda")
    fn, colds, warms = out["functions"]["api"], [], []

    def call():
        t0 = time.perf_counter()
        r = lam.invoke(FunctionName=fn, LogType="Tail", Payload=json.dumps(API_EVENT).encode())
        client_ms = (time.perf_counter() - t0) * 1000
        assert json.loads(r["Payload"].read())["statusCode"] == 200
        return {**parse_report(base64.b64decode(r["LogResult"]).decode()), "client_ms": round(client_ms, 1)}

    original = lam.get_function_configuration(FunctionName=fn).get("Description", "")
    if original.startswith(COLD_MARK):  # left by a run that was cut off; Terraform sets none
        original = ""
    try:
        for i in range(runs):
            lam.update_function_configuration(FunctionName=fn, Description=f"{COLD_MARK} {i}")
            lam.get_waiter("function_updated_v2").wait(FunctionName=fn, WaiterConfig={"Delay": 1, "MaxAttempts": 60})
            colds.append(call())
            warms += [call() for _ in range(warm)]
            print(f"  cold {i + 1}/{runs}: init {colds[-1]['init_ms']} ms, first call {colds[-1]['duration_ms']} ms")
    finally:
        lam.update_function_configuration(FunctionName=fn, Description=original)
    return starts_summary(colds, warms)


def starts_summary(colds, warms):
    """Only calls Lambda itself reported as cold count as cold, and the reverse."""
    is_cold = [c for c in colds if c["init_ms"] is not None]
    is_warm = [w for w in warms if w["init_ms"] is None]
    return {"function": "api", "memory_mb": 256,
            "asked_for": {"cold": len(colds), "warm": len(warms)},
            "cold": {"init": rc.summary([c["init_ms"] for c in is_cold]),
                     "first_call": rc.summary([c["duration_ms"] for c in is_cold]),
                     "client": rc.summary([c["client_ms"] for c in is_cold])},
            "warm": {"call": rc.summary([w["duration_ms"] for w in is_warm]),
                     "client": rc.summary([w["client_ms"] for w in is_warm])},
            "max_memory_used_mb": max((x["memory_used_mb"] or 0 for x in colds + warms), default=None)}


# ---------- alarms ----------
def transitions(history):
    """describe_alarm_history items -> [{at, from, to}], oldest first."""
    found = []
    for h in history:
        m = re.match(r"Alarm updated from (\w+) to (\w+)", h.get("HistorySummary", ""))
        if m:
            found.append({"at": h["Timestamp"].isoformat(), "from": m.group(1), "to": m.group(2)})
    return sorted(found, key=lambda x: x["at"])


def alarm_history(cw, name):
    return transitions([h for p in cw.get_paginator("describe_alarm_history").paginate(
        AlarmName=name, HistoryItemType="StateUpdate") for h in p["AlarmHistoryItems"]])


def alarm_state(cw, name):
    return cw.describe_alarms(AlarmNames=[name])["MetricAlarms"][0]["StateValue"]


PUT_FIELDS = ("AlarmName", "AlarmDescription", "ActionsEnabled", "OKActions", "AlarmActions", "InsufficientDataActions",
              "MetricName", "Namespace", "Statistic", "ExtendedStatistic", "Dimensions", "Period", "Unit",
              "EvaluationPeriods", "DatapointsToAlarm", "Threshold", "ComparisonOperator", "TreatMissingData",
              "EvaluateLowSampleCountPercentile")


def with_threshold(alarm, threshold):
    """put_metric_alarm arguments for the same alarm with another threshold.
    Read-only and empty fields are left out; AWS refuses both."""
    return {**{k: alarm[k] for k in PUT_FIELDS if alarm.get(k) not in (None, "")}, "Threshold": threshold}


def p95_alarm(out, cw, hit, timeout=780, step=10, low=1.0):
    """The alarm watches the real p95 of real requests. Its threshold is 1 s,
    which a healthy API does not reach, so the threshold (not the metric, and
    not the state) is lowered for the test and then put back. The value to put
    back comes from Terraform, not from the alarm: a run that was cut off in
    the middle has left the low one there."""
    name, normal = f"{out['name_prefix']}-api-latency-p95", float(out["latency_threshold_ms"])
    alarm = cw.describe_alarms(AlarmNames=[name])["MetricAlarms"][0]

    def reached(state):
        def check():
            hit()
            return alarm_state(cw, name) == state
        return check
    if alarm["Threshold"] != normal or alarm["StateValue"] == "ALARM":
        cw.put_metric_alarm(**with_threshold(alarm, normal))
        print(f"  {name}: was {alarm['StateValue']} at {alarm['Threshold']:.0f} ms, set to {normal:.0f} ms, waiting for OK first")
        rc.wait_until(reached("OK"), timeout, step, f"OK on {name}")
    try:
        cw.put_metric_alarm(**with_threshold(alarm, low))
        print(f"  {name}: threshold {normal:.0f} ms -> {low:.0f} ms, waiting for ALARM (up to {timeout} s)")
        _, up = rc.wait_until(reached("ALARM"), timeout, step, f"ALARM on {name}")
    finally:
        cw.put_metric_alarm(**with_threshold(alarm, normal))
    print(f"  threshold back to {normal:.0f} ms, waiting for OK")
    _, down = rc.wait_until(reached("OK"), timeout, step, f"OK on {name}")
    return {"alarm": "api-latency-p95", "statistic": alarm.get("ExtendedStatistic"),
            "threshold_ms": normal, "threshold_during_test_ms": low,
            "seconds_to_alarm": up, "seconds_to_ok": down, "transitions": alarm_history(cw, name)}


def dlq_alarm(out, cw, sqs, timeout=780, step=10):
    """The integration test sent a page that cannot be processed; SQS moved it
    to the DLQ after three receives and the alarm fired. Empty the DLQ and wait
    for the alarm to clear."""
    name = f"{out['name_prefix']}-dlq-not-empty"
    if not any(t["to"] == "ALARM" for t in alarm_history(cw, name)):
        raise RuntimeError("the DLQ alarm has never fired; run the integration tests first")
    was = alarm_state(cw, name)
    sqs.purge_queue(QueueUrl=out["dlq_url"])
    print(f"  {name}: DLQ emptied, waiting for OK (up to {timeout} s)")
    _, down = rc.wait_until(lambda: alarm_state(cw, name) == "OK", timeout, step, f"OK on {name}")
    # In a second run the alarm is OK already, and "0 s to OK" would be no measurement.
    return {"alarm": "dlq-not-empty", "seconds_to_ok": down if was == "ALARM" else None, "transitions": alarm_history(cw, name)}


def depth(sqs, url):
    a = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=[
        "ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"])["Attributes"]
    return sum(map(int, a.values()))


def from_the_tests(body):
    try:
        return body == PROBE_MESSAGE or json.loads(body).get("raw_key") == TEST_PAGE
    except (ValueError, AttributeError):
        return False


def take_test_pages(sqs, url, wait=2):
    """Delete the tests' own messages from the DLQ. Returns (deleted, others);
    the others are put back untouched, because they are real failures."""
    deleted, others = 0, []
    try:
        while True:
            got = sqs.receive_message(QueueUrl=url, MaxNumberOfMessages=10, VisibilityTimeout=120, WaitTimeSeconds=wait)
            if not got.get("Messages"):
                return deleted, len(others)
            for m in got["Messages"]:
                if from_the_tests(m["Body"]):
                    sqs.delete_message(QueueUrl=url, ReceiptHandle=m["ReceiptHandle"])
                    deleted += 1
                else:
                    others.append(m["ReceiptHandle"])
    finally:
        for handle in others:
            sqs.change_message_visibility(QueueUrl=url, ReceiptHandle=handle, VisibilityTimeout=0)


def reset(out, cw=None, sqs=None, timeout=780, step=10, wait=2):
    """The integration tests expect an empty DLQ and an alarm that is not on yet.
    A test run that CloudShell cut off leaves its bad page on the way to the DLQ
    or in it, the alarm on, and perhaps the old alarm message in its own queue,
    which the next run would take for a new one. With nothing left over this
    takes a few seconds."""
    cw, sqs, name = cw or boto3.client("cloudwatch"), sqs or boto3.client("sqs"), f"{out['name_prefix']}-dlq-not-empty"
    if depth(sqs, out["queue_url"]):
        print(f"  a page is still in the queue; it is done or in the DLQ within about 5 minutes (waiting up to {timeout} s)")
    rc.wait_until(lambda: depth(sqs, out["queue_url"]) == 0, timeout, step, "empty page queue")
    deleted, others = take_test_pages(sqs, out["dlq_url"], wait)
    if deleted:
        print(f"  removed {deleted} message(s) of an earlier test run from the DLQ")
    if others:
        raise RuntimeError(f"{others} page(s) of the recorded data are in the DLQ, so processing failed. They were left there")
    if alarm_state(cw, name) == "ALARM":
        print(f"  {name} is still on from an earlier run, waiting for it to clear (up to {timeout} s)")
    rc.wait_until(lambda: alarm_state(cw, name) != "ALARM", timeout, step, f"end of ALARM on {name}")
    try:
        sqs.purge_queue(QueueUrl=sqs.get_queue_url(QueueName=TEST_QUEUE)["QueueUrl"])
    except (sqs.exceptions.QueueDoesNotExist, sqs.exceptions.PurgeQueueInProgress):
        pass  # the usual case, or purged less than a minute ago


def alarms(out):
    import requests
    cw, s = boto3.client("cloudwatch"), requests.Session()
    return {"dlq": dlq_alarm(out, cw, boto3.client("sqs")),
            "p95": p95_alarm(out, cw, lambda: s.get(f"{out['invoke_url']}/v1/stops/01012", timeout=30))}


# ---------- traces ----------
def trace_shape(trace):
    """Segment and subsegment names with their durations; no ids, no addresses."""
    rows = []

    def walk(seg, depth):
        if "end_time" in seg:
            rows.append({"name": seg["name"], "origin": seg.get("origin"), "depth": depth,
                         "ms": round((seg["end_time"] - seg["start_time"]) * 1000, 1)})
        for sub in seg.get("subsegments", []):
            walk(sub, depth + 1)
    for seg in sorted((json.loads(s["Document"]) for s in trace["Segments"]), key=lambda s: s["start_time"]):
        walk(seg, 0)
    return rows


def traces(out, xray=None, minutes=180):
    xray, end = xray or boto3.client("xray"), now()
    seen = [t for p in xray.get_paginator("get_trace_summaries").paginate(
        StartTime=end - dt.timedelta(minutes=minutes), EndTime=end,
        FilterExpression=f'service("{out["functions"]["api"]}")') for t in p["TraceSummaries"]]
    times = [t["ResponseTime"] * 1000 for t in seen if "ResponseTime" in t]
    slowest = sorted((t for t in seen if "ResponseTime" in t), key=lambda t: -t["ResponseTime"])[:2]
    fastest = sorted((t for t in seen if "ResponseTime" in t), key=lambda t: t["ResponseTime"])[:1]
    ids = [t["Id"] for t in slowest + fastest]
    full = xray.batch_get_traces(TraceIds=ids)["Traces"] if ids else []
    return {"window_minutes": minutes, "traces": len(seen), "with_error": sum(bool(t.get("HasFault")) for t in seen),
            "response_time": rc.summary(times), "examples": [trace_shape(t) for t in full]}


# ---------- KMS use ----------
def kms_use(events, prefix):
    """CloudTrail events for the key -> counts by role, action, service, result.
    Anyone who is not one of the stack's roles is "operator": the name of the
    person running this has no place in a report."""
    n = collections.Counter()
    for e in events:
        d = json.loads(e["CloudTrailEvent"])
        who = d.get("userIdentity", {})
        role = who.get("sessionContext", {}).get("sessionIssuer", {}).get("userName") or ""
        if not role.startswith(prefix):
            role = "AWS service" if who.get("type") == "AWSService" else "operator"
        n[(role, d["eventName"], who.get("invokedBy", "direct"), d.get("errorCode", "ok"))] += 1
    return [dict(role=r, action=a, via=v, result=res, events=c) for (r, a, v, res), c in sorted(n.items(), key=str)]


def kms(out, ct=None, max_pages=20, pause=0.6):
    ct, events, kw = ct or boto3.client("cloudtrail"), [], {}
    for _ in range(max_pages):  # two calls a second are allowed
        r = ct.lookup_events(LookupAttributes=[{"AttributeKey": "ResourceName", "AttributeValue": out["kms_key_arn"]}],
                             MaxResults=50, **kw)
        events += r["Events"]
        if not r.get("NextToken"):
            break
        kw = {"NextToken": r["NextToken"]}
        time.sleep(pause)
    return {"events_read": len(events), "complete": not r.get("NextToken"),
            "note": "CloudTrail shows events about 5 to 15 minutes late", "use": kms_use(events, out["name_prefix"])}


# ---------- CloudWatch's view ----------
def metrics(out, cw=None, hours=6):
    cw, end = cw or boto3.client("cloudwatch"), now().replace(second=0, microsecond=0) + dt.timedelta(minutes=1)
    start = end - dt.timedelta(hours=hours)

    def stat(ns, name, dims, stats=None, pcts=None):
        kw = {"Statistics": stats} if stats else {"ExtendedStatistics": pcts}
        dp = cw.get_metric_statistics(Namespace=ns, MetricName=name, StartTime=start, EndTime=end, Period=hours * 3600,
                                      Dimensions=[{"Name": k, "Value": v} for k, v in dims.items()], **kw)["Datapoints"]
        if not dp:
            return None
        if stats:
            return {"Sum": sum, "Maximum": max}[stats[0]](x[stats[0]] for x in dp)
        # Percentiles cannot be merged; a window that CloudWatch split stays split.
        rows = [{k: round(v, 1) for k, v in x["ExtendedStatistics"].items()} for x in sorted(dp, key=lambda x: x["Timestamp"])]
        return rows[0] if len(rows) == 1 else rows
    result = {"window_hours": hours, "lambda": {}, "api_gateway": {}}
    for role, fn in out["functions"].items():
        d = {"FunctionName": fn}
        result["lambda"][role] = {
            **{m.lower(): stat("AWS/Lambda", m, d, ["Sum"]) for m in ("Invocations", "Errors", "Throttles")},
            "max_concurrent": stat("AWS/Lambda", "ConcurrentExecutions", d, ["Maximum"]),
            "duration_ms": stat("AWS/Lambda", "Duration", d, pcts=["p50", "p95", "p99"])}
    d = {"ApiName": f"{out['name_prefix']}-api", "Stage": out["stage"]}
    result["api_gateway"] = {
        "requests": stat("AWS/ApiGateway", "Count", d, ["Sum"]), "4xx": stat("AWS/ApiGateway", "4XXError", d, ["Sum"]),
        "5xx": stat("AWS/ApiGateway", "5XXError", d, ["Sum"]),
        "latency_ms": stat("AWS/ApiGateway", "Latency", d, pcts=["p50", "p95", "p99"]),
        "integration_ms": stat("AWS/ApiGateway", "IntegrationLatency", d, pcts=["p50", "p95", "p99"])}
    return result


def latency(out, n=200):
    path = rc.REPORTS / "latency-in-region.json"
    failed = bench_api.main(out["invoke_url"], n, str(path), rc.API_PAUSE_S)
    if failed:
        raise RuntimeError("some requests failed; see the table above")
    return None  # bench_api wrote the file


def main(argv):
    out = rc.outputs()
    steps = {"load": lambda: load(out, rc.manifest()), "latency": lambda: latency(out), "cold": lambda: cold(out),
             "alarms": lambda: alarms(out), "traces": lambda: traces(out), "kms": lambda: kms(out),
             "metrics": lambda: metrics(out), "reset": lambda: reset(out)}
    if not argv or any(a not in steps for a in argv):
        print(f"usage: real_measure.py {'|'.join(steps)} ...")
        return 2
    bad = 0
    for name in argv:
        print(f"\n== {name}")
        try:
            result = steps[name]()
        except Exception as exc:  # one failed step must not lose the others
            bad += 1
            print(f"  FAILED: {type(exc).__name__}: {exc}")
            rc.save(name, {"failed": f"{type(exc).__name__}: {exc}"})
            if name == "load":
                for line in page_errors(out, boto3.client("logs")):
                    print(f"  process: {line}")
            continue
        if result is not None:
            rc.save(name, result)
            print(json.dumps({k: v for k, v in result.items() if k not in ("runs", "examples")}, indent=2, default=str))
        if name == "load" and result["dlq_messages"]:
            bad += 1
            print("  FAILED: pages reached the DLQ")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
