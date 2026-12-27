"""Planted-bug check for the unit tests.

Each mutant is one small source edit that a reviewer would call a bug. For
every mutant the source tree is copied, the edit applied, and the unit tests
run; the mutant is "killed" if the tests fail. The run fails if any mutant
survives, and also if a mutant's search text is missing (so the list cannot
silently go stale).

`--control` adds an equivalent mutant (a comment-only change) that must
survive. It shows the harness reports a survivor and exits non-zero, i.e.
the check itself can fail.

Usage: python scripts/mutate.py [--control] [--only NAME] [--jobs N]
"""
import argparse
import concurrent.futures as cf
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]

MUTANTS = [
    # (name, file, original text, mutated text)
    ("stop-code-4-digits", "src/transit/quality.py", r'STOP_CODE = re.compile(r"^\d{5}$")', r'STOP_CODE = re.compile(r"^\d{4,5}$")'),
    ("band-0-valid", "src/transit/quality.py", "VALID_BANDS = range(1, 9)", "VALID_BANDS = range(0, 9)"),
    ("min-gt-max-allowed", "src/transit/quality.py", "elif lo < 0 or lo > hi:", "elif lo < 0:"),
    ("cross-border-rejected", "src/transit/quality.py", 'warnings.append("outside_sg_bbox")\n    desc', 'reasons.append("outside_sg_bbox")\n    desc'),
    ("no-reading-kept", "src/transit/quality.py", 'reasons.append("no_reading")', 'pass'),
    ("geohash-bit-width", "src/transit/geohash.py", "if bits == 5:", "if bits == 4:"),
    ("neighbours-one-sided", "src/transit/geohash.py", "for j in (-1, 0, 1):", "for j in (0, 1):"),
    ("radius-cap-raised", "src/transit/api.py", "MAX_RADIUS_M = 500", "MAX_RADIUS_M = 5000"),
    ("slow-band-set", "src/transit/api.py", 'SLOW_BANDS = {"1", "2"}', 'SLOW_BANDS = {"1"}'),
    ("nearby-unsorted", "src/transit/api.py", 'found.sort(key=lambda s: (s["distance_m"], s["code"]))', 'pass'),
    ("nosniff-dropped", "src/transit/api.py", '    "X-Content-Type-Options": "nosniff",\n', ''),
    ("cors-reflects-any", "src/transit/api.py", "if allowed and origin == allowed:", "if allowed and origin:"),
    ("error-detail-leak", "src/transit/api.py", '{"error": "internal error", "request_id": rid}', '{"error": str(exc), "request_id": rid}'),
    ("speeds-oldest-first", "src/transit/api.py", "ScanIndexForward=False", "ScanIndexForward=True"),
    ("raw-zone-check-off", "src/transit/process.py", "if not str(msg[\"raw_key\"]).startswith(prefix) or \"..\" in msg[\"raw_key\"]:", "if False:"),
    ("duplicates-kept", "src/transit/process.py", "if key in seen:", "if False:"),
    ("deadline-check-off", "src/transit/process.py", "if context is not None and context.get_remaining_time_in_millis() < SAFETY_MS:", "if False:"),
    ("failures-swallowed", "src/transit/process.py", 'failures.append({"itemIdentifier": record.get("messageId")})', 'pass'),
    ("cursor-no-wrap", "src/transit/ingest.py", "(names.index(item[\"snapshot\"]) + 1) % len(names)", "min(names.index(item[\"snapshot\"]) + 1, len(names) - 1)"),
    ("sqs-batch-11", "src/transit/ingest.py", "for i in range(0, len(messages), 10):\n        chunk = messages[i:i + 10]", "for i in range(0, len(messages), 11):\n        chunk = messages[i:i + 11]"),
    ("no-retries", "src/transit/sources.py", "for attempt in range(self.retries):", "for attempt in range(1):"),
    ("pagination-off-by-one", "src/transit/sources.py", "if len(body[\"value\"]) < PAGE_SIZE:", "if len(body[\"value\"]) <= PAGE_SIZE:"),
    ("tls-not-enforced", "src/transit/sources.py", 'if not base_url.startswith("https://") and', 'if False and'),
    ("iam-wildcard-blind", "scripts/check_iam.py", 'if a == "*" or a.endswith(":*") or "*" in a:', 'if a == "*":'),
    ("iam-readonly-blind", "scripts/check_iam.py", 'if role == "api":', 'if role == "none":'),
    ("partial-reported-complete", "src/transit/api.py", 'out["status"] = "partial"', 'out["status"] = "complete"'),
    ("meta-query-first-page-only", "src/transit/api.py", 'if "LastEvaluatedKey" not in resp:\n            return', 'if True:\n            return'),
    ("zap-gate-off", "scripts/zap_summary.py", "return 1 if blocking else 0", "return 0"),
    ("mask-account-pattern-off", "scripts/real_evidence.py", r'    ("account id", re.compile(r"(?<![\d.])\d{12}(?!\d)"), "<account>"),' "\n", ""),
    ("mask-known-values-off", "scripts/real_evidence.py", "text = _whole(value).sub(repl, text)", "pass"),
    ("evidence-leak-ignored", "scripts/real_evidence.py", "        if found:\n", "        if False:\n"),
    ("probe-error-is-refusal", "infra/probe/probe.py", "if code not in REFUSED:", "if False:"),
    ("probe-any-refusal-counts", "infra/probe/probe.py", 'elif (named or "").lower() == action.lower():', "elif True:"),
    ("tls-control-off", "scripts/real_checks.py", '"ok": (over_https, over_http) == ("allowed", "refused")', '"ok": over_http == "refused"'),
    ("alarm-threshold-left-low", "scripts/real_measure.py", "finally:\n        cw.put_metric_alarm(**with_threshold(alarm, normal))", "finally:\n        pass"),
    ("alarm-low-threshold-kept-as-normal", "scripts/real_measure.py", 'if alarm["Threshold"] != normal or alarm["StateValue"] == "ALARM":', "if False:"),
    ("real-failures-cleared-from-dlq", "scripts/real_measure.py", 'if from_the_tests(m["Body"]):', "if True:"),
    ("latency-run-unpaced", "scripts/real_measure.py", "str(path), rc.API_PAUSE_S)", "str(path), 0.0)"),
    ("retry-time-published", "scripts/real_evidence.py", 'whole = [a for a in attempts if (a["resources_before"], a["resources_after"], a["exit_status"]) == (before, after, 0)]', "whole = attempts[-1:]"),
    ("cut-off-deploy-is-up", "scripts/real_state.py", 'return "up" if complete else "half-deployed"', 'return "up"'),
    ("warm-counted-as-cold", "scripts/real_measure.py", 'is_cold = [c for c in colds if c["init_ms"] is not None]', "is_cold = colds"),
    ("any-answer-is-yes", "scripts/real_aws.sh", '[ "$answer" = "yes" ] || { say "Nothing done."; exit 3; }', ":"),
    ("budget-counts-credits", "scripts/real_aws.sh", r'\"IncludeCredit\":false', r'\"IncludeCredit\":true'),
    ("deploy-without-a-budget", "scripts/real_aws.sh", '[ "${1:-}" = without-budget ] ||', "true ||"),
    ("old-test-page-stays", "scripts/real_aws.sh", '"$PY" scripts/real_measure.py reset ||', "true ||"),
    ("cleanup-after-destroy-skipped", "scripts/real_aws.sh", "  finish_destroy\n  cmd_leftovers\n", "  cmd_leftovers\n"),
    ("aws-claim-unchecked", "scripts/check_readme.py", 'return "not to a real AWS account" in readme', "return True"),
]
UNCHANGED = ("unchanged-copy", "src/transit/api.py", "MAX_RADIUS_M = 500", "MAX_RADIUS_M = 500")
CONTROL = ("control-comment-only", "src/transit/api.py", "MAX_RADIUS_M = 500", "MAX_RADIUS_M = 500  # unchanged")


def run_mutant(m, pytest_args):
    name, rel, old, new = m
    with tempfile.TemporaryDirectory(prefix=f"mut-{name}-") as tmp:
        tmp = pathlib.Path(tmp)
        for part in ("src", "tests", "fixtures", "scripts", "zap", "infra", "collector", "docs", ".github", "requirements.txt", "pytest.ini"):
            src = ROOT / part
            if src.is_dir():
                shutil.copytree(src, tmp / part, ignore=shutil.ignore_patterns(".terraform", "build", "__pycache__"))
            else:
                shutil.copy(src, tmp / part)
        target = tmp / rel
        text = target.read_text()
        if text.count(old) != 1:
            return name, "STALE", 0.0
        target.write_text(text.replace(old, new))
        t0 = time.time()
        r = subprocess.run([sys.executable, "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider", *pytest_args],
                           cwd=tmp, capture_output=True, text=True)
        return name, ("killed" if r.returncode != 0 else "SURVIVED"), time.time() - t0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--control", action="store_true")
    ap.add_argument("--only")
    ap.add_argument("--jobs", type=int, default=4)
    args = ap.parse_args()
    mutants = [m for m in MUTANTS if not args.only or m[0] == args.only]
    if args.control:
        mutants = [CONTROL] + mutants

    base = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"], cwd=ROOT,
                          capture_output=True, text=True)
    if base.returncode != 0:
        print(base.stdout[-2000:])
        print("baseline tests fail; fix them before mutation testing")
        return 2

    # The tests must pass in a copy too. If a folder is missing from the copy they
    # fail there whatever the edit is, and every mutant looks killed.
    if run_mutant(UNCHANGED, [])[1] != "SURVIVED":
        print("the tests fail in an unchanged copy: is a folder missing from the list in run_mutant?")
        return 2

    with cf.ThreadPoolExecutor(args.jobs) as ex:
        results = list(ex.map(lambda m: run_mutant(m, []), mutants))
    width = max(len(r[0]) for r in results)
    for name, status, secs in results:
        print(f"{name:<{width}}  {status:<8}  {secs:6.1f}s")
    killed = sum(1 for _, s, _ in results if s == "killed")
    bad = [r for r in results if r[1] != "killed"]
    print(f"\n{killed}/{len(results)} mutants killed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
