"""Shared by the real_*.py scripts (one run in a real AWS account)."""
import json
import os
import pathlib
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
# Raw results. Ignored by git: they hold the account id and the API address.
# scripts/real_evidence.py writes the masked copy that may be committed.
REGION = os.environ.get("AWS_DEFAULT_REGION", "ap-southeast-1")  # set by real_aws.sh
REPORTS = pathlib.Path(os.environ.get("REAL_REPORTS", ROOT / "reports" / "real"))
API_PAUSE_S = 0.125  # at most 8 requests a second; throttle_rate in infra/real.tfvars is 10


def outputs():
    """terraform output -json, flattened."""
    raw = json.loads((REPORTS / "outputs.json").read_text(encoding="utf-8"))
    return {k: v["value"] for k, v in raw.items()}


def manifest():
    return json.loads((ROOT / "fixtures" / "datamall" / "manifest.json").read_text(encoding="utf-8"))


def raw_page_key():
    """A raw-zone object that exists after every load."""
    return f"raw/BusStops/snapshot={manifest()['bus_stops_captured']}/page-000.json"


def save(name, data):
    REPORTS.mkdir(parents=True, exist_ok=True)
    path = REPORTS / f"{name}.json"
    path.write_text(json.dumps(data, indent=2, default=str) + "\n", encoding="utf-8")
    return path


def load_report(name):
    path = REPORTS / f"{name}.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def wait_until(pred, timeout, step, what, clock=time.monotonic, sleep=time.sleep):
    """Poll until pred() is truthy; returns (value, seconds waited)."""
    t0 = clock()
    while True:
        v = pred()
        if v:
            return v, round(clock() - t0, 1)
        if clock() - t0 >= timeout:
            raise TimeoutError(f"no {what} after {timeout} s")
        sleep(step)


def pct(xs, p):
    """Linear-interpolation percentile, as in bench_api.py."""
    xs = sorted(xs)
    k = (len(xs) - 1) * p / 100
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def summary(xs):
    return {"n": len(xs), "p50_ms": round(pct(xs, 50), 1), "p95_ms": round(pct(xs, 95), 1),
            "min_ms": round(min(xs), 1), "max_ms": round(max(xs), 1)} if xs else {"n": 0}
