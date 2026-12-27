"""Turn the raw results of the real run (reports/real/, not committed) into
results/aws-<date>/, which may be committed: JSON plus a short README, with the
account id, ARNs, request ids, the API address, key ids, IP addresses, trace
ids and e-mail addresses masked.

Masking works twice. Known values of this account (its id, its alias, the API
id, the key id) are replaced wherever they appear, and patterns catch the rest.
Afterwards every written file is searched again; if anything that looks like an
identifier is left, the folder is removed and the script fails.

Works offline from the saved files, so it can run again after destroy.
Usage: python scripts/real_evidence.py [--date YYYY-MM-DD]
"""
import argparse
import datetime as dt
import json
import pathlib
import re
import shutil
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import real_common as rc  # noqa: E402

STEPS = ["deploy", "load", "integration", "checks", "latency-in-region", "latency-laptop", "cold", "alarms", "traces", "kms", "metrics", "analytics",
         "destroy", "leftovers"]

# ARNs go first, whole: they contain account ids, names and UUIDs.
ARN = ("arn", re.compile(r"arn:aws[a-z-]*:([a-z0-9-]+):[^\s\"'\\,)]*"), r"<arn \1>")
PATTERNS = [
    ARN,
    ("api address", re.compile(r"https?://[a-z0-9]+\.execute-api\.[a-z0-9-]+\.amazonaws\.com(/[a-z0-9-]+)?"), "<api>"),
    ("api id", re.compile(r"/restapis/[a-z0-9]+"), "/restapis/<api id>"),
    ("queue address", re.compile(r"https?://sqs\.[a-z0-9-]+\.amazonaws\.com/\S*?/"), "<sqs>/"),
    ("e-mail", re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+"), "<email>"),
    ("uuid", re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I), "<id>"),
    ("trace id", re.compile(r"\b1-[0-9a-f]{8}-[0-9a-f]{24}\b", re.I), "<trace id>"),
    ("hex id", re.compile(r"\b[0-9a-f]{32}\b", re.I), "<id>"),
    ("access key", re.compile(r"\b(AKIA|ASIA|AROA|AIDA)[A-Z0-9]{12,}\b"), "<key id>"),
    ("ip address", re.compile(r"\b\d{1,3}(\.\d{1,3}){3}\b"), "<ip>"),
    ("account id", re.compile(r"(?<![\d.])\d{12}(?!\d)"), "<account>"),
]
# Dropped whole, whatever they contain: request ids come in several shapes.
DROP_KEYS = {"responsemetadata", "requestid", "request_id", "hostid", "run_id", "x-amzn-requestid", "x-amz-request-id",
             "x-amz-id-2", "x-amzn-trace-id", "invoke_url", "account", "accountid", "account_id"}


def _whole(value):
    """The value as a whole token, so that a short alias does not eat into other words."""
    return re.compile(rf"(?<![A-Za-z0-9]){re.escape(value)}(?![A-Za-z0-9])")


def mask_text(text, known=()):
    """known: [(value, replacement)], longest first so that no part survives."""
    text = ARN[1].sub(ARN[2], text)
    for value, repl in sorted(known, key=lambda x: -len(x[0])):
        text = _whole(value).sub(repl, text)
    for _, pattern, repl in PATTERNS:
        text = pattern.sub(repl, text)
    return text


def mask(obj, known=()):
    if isinstance(obj, dict):
        return {mask_text(str(k), known): mask(v, known) for k, v in obj.items() if str(k).lower() not in DROP_KEYS}
    if isinstance(obj, (list, tuple)):
        return [mask(v, known) for v in obj]
    if isinstance(obj, str):
        return mask_text(obj, known)
    if isinstance(obj, int) and not isinstance(obj, bool) and str(obj) in {v for v, _ in known}:
        return "<account>"
    return obj


def known_values(outs, identity):
    """Values of this account that no pattern could know, from every saved set
    of Terraform outputs. Refuses to go on without the account id: masking would
    then rest on patterns alone."""
    account = (identity or {}).get("account")
    if not account or not re.fullmatch(r"\d{12}", str(account)):
        raise SystemExit("reports/real/identity.json has no account id; run `scripts/real_aws.sh check` first")
    known = [(str(account), "<account>")]
    known += [(a, "<alias>") for a in identity.get("aliases", [])]
    for name, repl in (("invoke_url", "<api>"), ("api_id", "<api id>")):
        known += [(out[name], repl) for out in outs if out.get(name)]
    return known


def leaks(text, known=()):
    """What still looks like an identifier in an already masked text."""
    found = [name for name, pattern, _ in PATTERNS if pattern.search(text)]
    return found + ["known value" for v, _ in known if _whole(v).search(text)]


def _ms(s):
    return f"p50 {s['p50_ms']} ms, p95 {s['p95_ms']} ms (n={s['n']})" if s and s.get("n") else "missing"


def _work(total, attempts, before, after):
    """"167 in 320 s" only if one attempt did all of it. After a retry the time
    of the last attempt would be far too good."""
    whole = [a for a in attempts if (a["resources_before"], a["resources_after"], a["exit_status"]) == (before, after, 0)]
    if whole:
        return f"{total} in {whole[0]['seconds']} s"
    if before < after and attempts and all(a["exit_status"] == 0 for a in attempts):  # resources added step by step
        steps = [(a["resources_after"] - a["resources_before"], a["seconds"]) for a in attempts]
        return ", then ".join(f"{n}{' more' if i else ''} in {s} s" for i, (n, s) in enumerate(x for x in steps if x[0]))
    cut = sum(a["seconds"] is None for a in attempts)
    text = f"{total} in {len(attempts)} attempts, {sum(a['seconds'] or 0 for a in attempts)} s in all"
    return text + (f" without the {cut} that CloudShell cut off" if cut else "")


def _alarm(a):
    if not a:
        return "missing"
    return ", ".join(f"{t['from']} to {t['to']} {t['at'][11:19]}" for t in a["transitions"]) + " (UTC)"


def _workflow_rows(a, row):
    """What scripts/real_analytics.py found out about the publishing workflow."""
    if not a or "checks" not in a:
        return [row("Publishing workflow", "missing")]
    first, counts, ok = a["first"], a["counts"], sum(c["ok"] for c in a["checks"])
    rows = [row("Publishing workflow (Step Functions, Athena)",
                f"{a['snapshots']} snapshots in {first['seconds']} s, {first['queries']} queries, "
                f"{first['scanned_bytes'] / 1e6:.1f} MB scanned"),
            row("Raw records counted with SQL", f"{counts['total']:,}: {counts['accepted']:,} valid, {counts['rejected']} not; "
                                                f"{counts['stored']:,} published"),
            row("SQL summary against the API", f"{a['api']['compared'] - len(a['api']['differ'])} of {a['api']['compared']} groups equal")]
    if a.get("planted"):
        rows.append(row("Planted records", f"stopped with {a['planted']['error']} after {a['planted']['seconds']} s, alarm "
                                           + (f"{a['alarm_wait_s']} s later" if "alarm_wait_s" in a else "missing")))
    return rows + [row("Workflow checks", f"{ok} of {len(a['checks'])} passed")]


def render(date, data):
    """README for the results folder. Anything not measured says so."""
    def get(name):
        d = data.get(name)
        return d if d and "failed" not in d else None

    def row(label, value):
        return f"| {label} | {value} |"
    load, checks, cold, alarms, traces = (get(k) for k in ("load", "checks", "cold", "alarms", "traces"))
    lines = [f"# One run in a real AWS account, {date}", "",
             f"Region {rc.REGION}, driven from AWS CloudShell by `scripts/real_aws.sh`, settings in",
             "`infra/real.tfvars`. Written by `scripts/real_evidence.py` from the JSON files next to this page;",
             "identifiers are masked. The stack was up only for the run. \"missing\" means not measured.", "",
             "| | |", "|---|---|"]
    d = get("deploy")
    lines.append(row("Resources created", _work(d["resources_added"], d["attempts"], 0, d["resources_added"]) if d else "missing"))
    if load:
        rate = f", {load['seconds']} s, {load['records_per_second']} records/s" if load["first_load"] else ", not timed (data was already there)"
        lines.append(row("Records loaded", f"{load['records']:,} in {load['pages']} pages{rate}, {load['dlq_messages']} pages in the DLQ"))
    else:
        lines.append(row("Records loaded", "missing"))
    t = get("integration")
    lines.append(row("Integration tests", f"{t['passed']} of {t['total']} passed" if t else "missing"))
    for name, label in (("permissions", "Permission probe (allowed and refused as expected)"),
                        ("tls", "Buckets: HTTPS allowed, plain HTTP refused"), ("gateway", "API Gateway's own responses"),
                        ("kms", "Encrypted with the stack's key")):
        rows = (checks or {}).get(name)
        lines.append(row(label, f"{sum(r['ok'] for r in rows)} of {len(rows)}" if rows else "missing"))
    lines.append(row("DLQ alarm", _alarm((alarms or {}).get("dlq"))))
    p95 = (alarms or {}).get("p95")
    note = f"; threshold lowered from {p95['threshold_ms']:.0f} to {p95['threshold_during_test_ms']:.0f} ms for the test" if p95 else ""
    lines.append(row("p95 latency alarm", _alarm(p95) + note))
    lines.append(row("Cold start, initialisation", _ms((cold or {}).get("cold", {}).get("init"))))
    lines.append(row("Cold start, first call", _ms((cold or {}).get("cold", {}).get("first_call"))))
    lines.append(row("Warm call", _ms((cold or {}).get("warm", {}).get("call"))))
    lines.append(row("X-Ray traces of the API", traces["traces"] if traces else "missing"))
    k = get("kms")
    lines.append(row("KMS events read from CloudTrail", k["events_read"] if k else "missing"))
    lines += _workflow_rows(get("analytics"), row)
    x, left = get("destroy"), get("leftovers")
    lines.append(row("Resources destroyed", _work(x["resources_destroyed"], x["attempts"], x["resources_destroyed"], 0) if x else "missing"))
    lines.append(row("Left behind after destroy", f"{len(left['left_behind'])}; known to stay: {len(left['known_to_stay'])}" if x and left else "missing"))
    for name, where in (("latency-in-region", "from CloudShell in the same region"),
                        ("latency-laptop", "from a computer in Singapore")):
        lines += ["", f"API latency {where}:"]
        lat = get(name)
        if not lat:
            lines += ["", "missing"]
            continue
        lines += ["", "| Endpoint | p50 | p95 | p99 | errors |", "|---|---|---|---|---|"]
        lines += [f"| {k} | {v['p50_ms']} ms | {v['p95_ms']} ms | {v['p99_ms']} ms | {v['errors']}/{v['n']} |" for k, v in lat.items()]
    failed = [k for k, v in data.items() if isinstance(v, dict) and "failed" in v]
    if failed:
        lines += ["", "Steps that failed: " + ", ".join(sorted(failed)) + "."]
    return "\n".join(lines) + "\n"


def write(reports, dest, date):
    """Returns the written folder, or raises SystemExit and leaves nothing."""
    def read(name):
        p = reports / f"{name}.json"
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None
    # outputs.json, -earlier (before a second deploy) and -destroyed: each may name another API.
    known = known_values([{k: v["value"] for k, v in json.loads(p.read_text(encoding="utf-8")).items()}
                          for p in sorted(reports.glob("outputs*.json"))], read("identity"))
    data = {name: read(name) for name in STEPS}
    data = {k: mask(v, known) for k, v in data.items() if v is not None}
    if not data:
        raise SystemExit("nothing measured yet")
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    for name, d in data.items():
        (dest / f"{name}.json").write_text(json.dumps(d, indent=2) + "\n", encoding="utf-8", newline="\n")
    (dest / "README.md").write_text(render(date, data), encoding="utf-8", newline="\n")
    for f in sorted(dest.iterdir()):
        found = leaks(f.read_text(encoding="utf-8"), known)
        if found:
            shutil.rmtree(dest)
            raise SystemExit(f"{f.name} still holds: {', '.join(sorted(set(found)))}. Nothing was written.")
    return dest


def main(argv=None):
    ap = argparse.ArgumentParser()
    deployed = (rc.load_report("deploy") or {}).get("started_at")
    day = dt.datetime.fromisoformat(deployed) if deployed else dt.datetime.now(dt.timezone.utc)
    ap.add_argument("--date", default=day.astimezone(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d"),
                    help="default: the day of the deploy, Singapore time")
    a = ap.parse_args(argv)
    if not re.fullmatch(r"\d{4}-\d\d-\d\d", a.date):
        ap.error("--date must be YYYY-MM-DD")
    dest = write(rc.REPORTS, rc.ROOT / "results" / f"aws-{a.date}", a.date)
    print((dest / "README.md").read_text(encoding="utf-8"))
    print(f"{len(list(dest.iterdir()))} files in {dest.relative_to(rc.ROOT).as_posix()}, masked and searched again: clean")
    return 0


if __name__ == "__main__":
    sys.exit(main())
