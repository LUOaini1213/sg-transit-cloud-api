"""The masking is what stands between the raw results and a public repository."""
import json
import sys

import pytest

from conftest import ROOT

sys.path.insert(0, str(ROOT / "scripts"))
import real_evidence as ev  # noqa: E402

# Invented values in the shapes AWS uses; the account id is the example from the AWS documentation.
ACCOUNT, API_ID, ALIAS = "123456789012", "a1b2c3d4e5", "harbour-lab"
BASE = f"https://{API_ID}.execute-api.ap-southeast-1.amazonaws.com/dev"
KEY_ID = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
KNOWN = [(ACCOUNT, "<account>"), (ALIAS, "<alias>"), (BASE, "<api>"), (API_ID, "<api id>")]

SECRETS = {
    "arn": f"arn:aws:iam::{ACCOUNT}:role/sgtc-dev-api",
    "api address": f"{BASE}/v1/stops/01012",
    "api id alone": f"rest api {API_ID} not found",
    "queue address": f"https://sqs.ap-southeast-1.amazonaws.com/{ACCOUNT}/sgtc-dev-pages",
    "bucket": f"sgtc-dev-lake-{ACCOUNT}",
    "api in a tag list": f"/restapis/{API_ID}/stages/dev",
    "request id": "RequestId: 7d1f0a52-8c3e-4b7a-9f10-2b6c5d4e3f21",
    "key id": KEY_ID,
    "trace id": "1-67f1a2b3-0123456789abcdef01234567",
    "log stream": "2026/12/25/[$LATEST]0123456789abcdef0123456789abcdef",
    "e-mail": "someone.else+aws@mail.example.org",
    "ip address": "203.0.113.77",
    "access key": "ASIAEXAMPLEEXAMPLE12",
    "alias": f"signed in to {ALIAS}",
    "account alone": ACCOUNT,
    "json in json": json.dumps({"Resource": f"arn:aws:s3:::sgtc-dev-lake-{ACCOUNT}/raw/*"}),
}
RAW = [ACCOUNT, API_ID, ALIAS, KEY_ID, "7d1f0a52", "0123456789abcdef", "someone.else", "203.0.113", "ASIAEXAMPLE", "amazonaws.com"]


@pytest.mark.parametrize("kind", SECRETS)
def test_every_kind_of_identifier_is_masked(kind):
    assert ev.leaks(SECRETS[kind], KNOWN), "the search must see it before masking"
    masked = ev.mask_text(SECRETS[kind], KNOWN)
    assert not ev.leaks(masked, KNOWN), masked
    assert not any(r in masked for r in RAW), masked


def test_patterns_alone_find_the_shapes():
    """Without the known values, everything that has a recognisable shape still goes."""
    for kind in set(SECRETS) - {"alias", "api id alone"}:
        assert not any(r in ev.mask_text(SECRETS[kind]) for r in RAW), kind


def test_mask_walks_nested_data_and_drops_request_ids():
    data = {"rows": [{"RequestId": "ABCDEF0123456789", "ResponseMetadata": {"HostId": "x"}, "run_id": "r1",
                      "bucket": SECRETS["bucket"], "n": 3, "ok": True, "account_number": int(ACCOUNT)}],
            SECRETS["arn"]: "as a key"}
    assert ev.mask(data, KNOWN) == {
        "rows": [{"bucket": "sgtc-dev-lake-<account>", "n": 3, "ok": True, "account_number": "<account>"}],
        "<arn iam>": "as a key"}


def test_measurements_survive_masking():
    data = {"p50_ms": 31.4, "records": 47995, "snapshot": "20260929_1753", "at": "2026-12-25T06:00:00+00:00",
            "p95_ms": 0.234567890123, "what": "sgtc-dev-api, 100 pages in 41.2 s", "policy": "Version 2012-10-17"}
    assert ev.mask(data, KNOWN) == data
    assert ev.leaks(json.dumps(data), KNOWN) == []


def _reports(tmp_path, **extra):
    r = tmp_path / "raw"
    r.mkdir()
    files = {
        "identity": {"account": ACCOUNT, "aliases": [ALIAS]},
        "outputs": {k: {"value": v} for k, v in {"invoke_url": BASE, "api_id": API_ID}.items()},
        "load": {"runs": [{"run_id": "x", "dataset": "BusStops", "pages": 9, "records": 4126}], "pages": 100,
                 "records": 47995, "first_load": True, "seconds": 60.0, "records_per_second": 799.9, "dlq_messages": 0},
        "integration": {"passed": 1, "total": 2, "tests": [{"test": "test_a", "outcome": "passed"}]},
        "checks": {"tls": [{"what": f"lake bucket {SECRETS['bucket']}", "ok": True}],
                   "permissions": [{"what": "write a bus stop", "ok": True}, {"what": "x", "ok": False}]},
        "traces": {"failed": f"ClientError: {SECRETS['arn']}"}, **extra}
    for name, d in files.items():
        (r / f"{name}.json").write_text(json.dumps(d), encoding="utf-8")
    return r


def test_written_folder_holds_numbers_and_no_identifier(tmp_path):
    dest = ev.write(_reports(tmp_path, cold={"cold": {}, "note": f"{BASE} {SECRETS['ip address']} {SECRETS['arn']}"}),
                    tmp_path / "aws-2026-01-02", "2026-01-02")
    everything = "".join(f.read_text(encoding="utf-8") for f in dest.iterdir())
    assert not any(r in everything for r in RAW)
    readme = (dest / "README.md").read_text(encoding="utf-8")
    assert "| Records loaded | 47,995 in 100 pages, 60.0 s, 799.9 records/s, 0 pages in the DLQ |" in readme
    assert "| Integration tests | 1 of 2 passed |" in readme
    assert "| Permission probe (allowed and refused as expected) | 1 of 2 |" in readme
    assert "Steps that failed: traces." in readme
    # what was not measured is called missing, not left out and not zero
    for label in ("Resources created", "Cold start, initialisation", "p95 latency alarm", "Left behind after destroy"):
        assert f"| {label} | missing |" in readme


def _tries(*rows):
    return [dict(zip(("resources_before", "resources_after", "seconds", "exit_status"), r)) for r in rows]


@pytest.mark.parametrize("tries, says", [
    (_tries((0, 167, 320, 0)), "167 in 320 s"),
    (_tries((0, 0, 5, 1), (0, 167, 320, 0)), "167 in 320 s"),  # the first one made nothing
    (_tries((0, 167, 320, 0), (167, 167, 30, 0)), "167 in 320 s"),
    (_tries((0, 160, 147, 0), (160, 167, 27, 0), (167, 167, 9, 0)), "160 in 147 s, then 7 more in 27 s"),
    (_tries((0, 150, 390, 1), (150, 167, 40, 0)), "167 in 2 attempts, 430 s in all"),
    (_tries((0, 150, None, None), (150, 167, 40, 0)), "167 in 2 attempts, 40 s in all without the 1 that CloudShell cut off")])
def test_a_time_is_given_only_for_all_of_the_work(tries, says):
    """After a retry, 167 resources in the 40 s of the last attempt would be wrong."""
    readme = ev.render("d", {"deploy": {"resources_added": 167, "attempts": tries}})
    assert f"| Resources created | {says} |" in readme
    down = [{**t, "resources_before": 167 - t["resources_before"], "resources_after": 167 - t["resources_after"]} for t in tries]
    readme = ev.render("d", {"destroy": {"resources_destroyed": 167, "attempts": down}})
    assert "more" in says or f"| Resources destroyed | {says} |" in readme


def test_values_of_every_deploy_are_masked(tmp_path):
    r = _reports(tmp_path, cold={"failed": "rest api zz98yy76xx not found"})
    (r / "outputs-earlier.json").write_text(json.dumps({"api_id": {"value": "zz98yy76xx"}}), encoding="utf-8")
    dest = ev.write(r, tmp_path / "aws-2026-01-02", "2026-01-02")
    assert "zz98yy76xx" not in (dest / "cold.json").read_text(encoding="utf-8")


def test_a_leak_removes_the_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(ev, "mask", lambda obj, known=(): obj)
    with pytest.raises(SystemExit, match="Nothing was written"):
        ev.write(_reports(tmp_path), tmp_path / "aws-2026-01-02", "2026-01-02")
    assert not (tmp_path / "aws-2026-01-02").exists()


def test_refuses_without_the_account_id(tmp_path):
    r = _reports(tmp_path)
    (r / "identity.json").unlink()
    with pytest.raises(SystemExit, match="account id"):
        ev.write(r, tmp_path / "aws-2026-01-02", "2026-01-02")


def test_readme_claim_follows_the_evidence(tmp_path):
    import check_readme
    said = "deployed to an emulator, not to a real AWS account."
    assert check_readme.aws_claim(said, tmp_path)
    assert not check_readme.aws_claim("deployed to AWS", tmp_path), "claims a run that has no evidence"
    (tmp_path / "aws-2026-01-02").mkdir()
    (tmp_path / "aws-2026-01-02" / "README.md").write_text("x")
    assert not check_readme.aws_claim(said, tmp_path)
    assert check_readme.aws_claim("one run in AWS, see results/aws-2026-01-02/", tmp_path)


def test_evidence_can_be_written_after_destroy(tmp_path):
    r = _reports(tmp_path)
    (r / "outputs.json").rename(r / "outputs-destroyed.json")
    (r / "load.json").write_text(json.dumps({"failed": f"no answer from {API_ID}"}), encoding="utf-8")
    dest = ev.write(r, tmp_path / "aws-2026-01-02", "2026-01-02")
    assert API_ID not in (dest / "load.json").read_text(encoding="utf-8")


def test_the_workflow_rows_say_what_was_checked():
    a = {"snapshots": 7, "first": {"seconds": 41.1, "queries": 5, "scanned_bytes": 20050631},
         "counts": {"total": 10, "accepted": 8, "rejected": 2, "stored": 8},
         "api": {"compared": 49, "differ": [{"key": 1}]}, "planted": {"error": "RawCountsDiffer", "seconds": 10.4},
         "checks": [{"ok": True}, {"ok": False}]}
    page = ev.render("d", {"analytics": a})
    for text in ("7 snapshots in 41.1 s, 5 queries, 20.1 MB scanned", "10: 8 valid, 2 not; 8 published", "48 of 49 groups equal",
                 "RawCountsDiffer after 10.4 s, alarm missing", "1 of 2 passed"):
        assert text in page
    # a run that stopped before the comparison has no counts to show
    assert "| Publishing workflow | missing |" in ev.render("d", {"analytics": {"snapshots": 7, "first": {}}})
