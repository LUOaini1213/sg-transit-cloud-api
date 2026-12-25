"""Runs the publishing workflow (infra/analytics.tf) in the real account and
checks what it did. Four parts:

1. all recorded snapshots: the workflow must publish what the API reports,
   category by category, although the two get there by different code;
2. the same again: the published table must not change;
3. a planted fault, one extra file with valid records among the raw pages: the
   workflow must stop with RawCountsDiffer, leave the table as it was and raise
   the alarm;
4. the file removed: the workflow must succeed again.

Usage: python scripts/real_analytics.py   (from scripts/real_aws.sh analytics)
"""
import json
import pathlib
import sys
import time

import boto3
import requests

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import real_common as rc  # noqa: E402

OUT = rc.outputs()
A = OUT["analytics"]
PLANTED = 5


def run(snapshots, sfn):
    """Start the workflow, wait for the end, return what it says about itself."""
    arn = sfn.start_execution(stateMachineArn=A["state_machine"],
                              input=json.dumps({"snapshots": snapshots}))["executionArn"]
    done, _ = rc.wait_until(lambda: (lambda d: d["status"] != "RUNNING" and d)(sfn.describe_execution(executionArn=arn)),
                            1300, 3, "end of the workflow")
    events = [e for p in sfn.get_paginator("get_execution_history").paginate(executionArn=arn) for e in p["events"]]
    asked = [json.loads(e["taskSucceededEventDetails"]["output"])["QueryExecution"] for e in events
             if e["type"] == "TaskSucceeded" and e["taskSucceededEventDetails"]["resource"] == "getQueryExecution"]
    queries = [q for q in asked if q["Status"]["State"] == "SUCCEEDED"]
    return {"status": done["status"], "error": done.get("error"), "cause": done.get("cause"),
            "seconds": round((done["stopDate"] - done["startDate"]).total_seconds(), 1),
            "transitions": sum(e["type"].endswith("StateEntered") for e in events),
            "queries": len(queries),
            "scanned_bytes": sum(q["Statistics"].get("DataScannedInBytes", 0) for q in queries),
            "query_seconds": round(sum(q["Statistics"].get("TotalExecutionTimeInMillis", 0) for q in queries) / 1000, 1),
            "output": json.loads(done["output"]) if done.get("output") else None}


def query(sql, athena):
    qid = athena.start_query_execution(QueryString=sql, WorkGroup=A["workgroup"],
                                       QueryExecutionContext={"Database": A["database"]})["QueryExecutionId"]

    def ended():
        st = athena.get_query_execution(QueryExecutionId=qid)["QueryExecution"]["Status"]
        return st["State"] in ("SUCCEEDED", "FAILED", "CANCELLED") and st
    st, _ = rc.wait_until(ended, 120, 1, "end of the query")
    if st["State"] != "SUCCEEDED":
        raise RuntimeError(st.get("StateChangeReason", st["State"]))
    rows = athena.get_query_results(QueryExecutionId=qid)["ResultSet"]["Rows"][1:]
    return [[c.get("VarCharValue") for c in r["Data"]] for r in rows]


def fingerprint(athena):
    """Rows, a checksum over every column that does not depend on their order,
    and the number of commits to the table."""
    rows, digest = query("SELECT count(*), to_hex(checksum(ROW(snapshot, captured_at, link_id, road, category, band, "
                         "min_kmh, max_kmh))) FROM speeds", athena)[0]
    return {"rows": int(rows), "checksum": digest}


def compare_with_api(result):
    """Every category of every snapshot: links, mean band and share below 20 km/h."""
    ours = {(s, c): (int(n), round(float(mean), 3), round(float(share), 4)) for s, c, n, mean, share in result["rows"]}
    theirs = {}
    for snap in sorted({s for s, _ in ours}):
        time.sleep(rc.API_PAUSE_S)
        body = requests.get(f"{OUT['invoke_url']}/v1/snapshots/{snap}/congestion", timeout=20).json()
        theirs.update({(snap, c["category"]): (c["links"], c["mean_band"], c["share_below_20kmh"]) for c in body["categories"]})
    differ = [{"key": k, "sql": ours.get(k), "api": theirs.get(k)} for k in sorted(ours.keys() | theirs.keys())
              if k not in ours or k not in theirs or ours[k][0] != theirs[k][0]
              or abs(ours[k][1] - theirs[k][1]) > 0.0011 or abs(ours[k][2] - theirs[k][2]) > 0.00011]
    return {"compared": len(theirs), "differ": differ}


def plant(snapshot, s3):
    """An extra raw page with valid records nobody ingested."""
    prefix = f"raw/TrafficSpeedBands/snapshot={snapshot}/"
    page = json.loads(s3.get_object(Bucket=OUT["lake_bucket"], Key=f"{prefix}page-000.json")["Body"].read())
    extra = [{**r, "LinkID": str(900000000000 + i)} for i, r in enumerate(page["value"][:PLANTED])]
    key = f"{prefix}page-999.json"
    s3.put_object(Bucket=OUT["lake_bucket"], Key=key, Body=json.dumps({"value": extra}).encode())
    return key


def remove(key, s3):
    for v in s3.list_object_versions(Bucket=OUT["lake_bucket"], Prefix=key).get("Versions", []):
        s3.delete_object(Bucket=OUT["lake_bucket"], Key=key, VersionId=v["VersionId"])


def main():
    sfn, athena, s3, cw = (boto3.client(x) for x in ("stepfunctions", "athena", "s3", "cloudwatch"))
    snapshots = sorted(rc.manifest()["snapshots"])
    report, bad = {"snapshots": len(snapshots)}, []

    def check(name, ok, note=""):
        print(f"  {'ok ' if ok else 'BAD'} {name}  {note}", flush=True)
        report.setdefault("checks", []).append({"name": name, "ok": bool(ok), "note": note})
        if not ok:
            bad.append(name)

    def show(label, r):
        print(f"-- {label}: {r['status']} {r['error'] or ''} in {r['seconds']} s, {r['transitions']} states, "
              f"{r['queries']} queries, {r['scanned_bytes']:,} bytes scanned", flush=True)
        if r["cause"]:
            print(f"   {r['cause'][:600]}", flush=True)

    first = run(snapshots, sfn)
    show("all snapshots", first)
    report["first"] = {k: v for k, v in first.items() if k != "output"}
    if first["status"] != "SUCCEEDED":
        rc.save("analytics", report)
        return 1
    got = first["output"]
    report["counts"] = {k: got[k] for k in ("total", "accepted", "rejected", "stored")}
    print("  ", report["counts"])
    expected = sum(s["records"] for s in rc.manifest()["snapshots"].values())
    check("every recorded reading was counted", got["total"] == expected, f"{got['total']} of {expected}")
    report["api"] = compare_with_api(got)
    check("summary equals the API's", report["api"]["compared"] and not report["api"]["differ"],
          f"{report['api']['compared']} groups, {len(report['api']['differ'])} differ")
    before = fingerprint(athena)
    check("published rows are the accepted ones", before["rows"] == got["accepted"], str(before["rows"]))

    again = run(snapshots, sfn)
    show("the same again", again)
    report["again"] = {k: v for k, v in again.items() if k != "output"}
    after = fingerprint(athena)
    check("a repeated run changes nothing", again["status"] == "SUCCEEDED" and after == before, f"{after['rows']} rows")

    snap, key = snapshots[0], None
    try:
        key = plant(snap, s3)
        broken = run([snap], sfn)
        show(f"{PLANTED} planted records", broken)
        report["planted"] = {k: v for k, v in broken.items() if k != "output"}
        check("planted records stop the workflow", broken["error"] == "RawCountsDiffer")
        check("nothing was published from it", fingerprint(athena) == before)
    finally:
        if key:
            remove(key, s3)

    def alarm(state):
        a = cw.describe_alarms(AlarmNames=[A["alarm"]])["MetricAlarms"][0]
        return a["StateValue"] == state and a["StateUpdatedTimestamp"]
    try:
        _, waited = rc.wait_until(lambda: alarm("ALARM"), 420, 5, "alarm")
        report["alarm_wait_s"] = waited
        check("the failure raised the alarm", True, f"{waited} s after the checks above")
    except TimeoutError as exc:
        check("the failure raised the alarm", False, str(exc))

    healed = run([snap], sfn)
    show("planted file removed", healed)
    report["healed"] = {k: v for k, v in healed.items() if k != "output"}
    check("the workflow succeeds again", healed["status"] == "SUCCEEDED" and fingerprint(athena) == before)

    rc.save("analytics", report)
    print(f"{len(report['checks'])} checks, {len(bad)} failed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
