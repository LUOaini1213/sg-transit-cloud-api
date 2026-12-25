"""scripts/real_aws.sh with stand-ins for aws, terraform, curl and python that
write down how they were called. Shows that nothing is created, changed or
deleted before the word yes, and what happens after it."""
import json
import os
import shutil
import subprocess
import sys

import pytest

from conftest import ROOT

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the script runs in CloudShell; needs a Linux bash")

ACCOUNT, EMAIL = "123456789012", "owner@mail.example.org"
FAKE = r"""#!/usr/bin/env bash
printf '%s %s\n' "$(basename "$0")" "$*" >> "$CALLS"
case "$(basename "$0") $*" in
  "df "*) printf 'Filesystem 1048576-blocks Used Available Capacity Mounted\nx 9999 1 %s 1%% /\n' "${FAKE_FREE_MB:-9000}" ;;
  "aws sts get-caller-identity --query Account"*) echo 123456789012 ;;
  "aws sts get-caller-identity --query Arn"*) echo "arn:aws:iam::123456789012:user/someone" ;;
  "aws iam list-account-aliases"*) echo harbour-lab ;;
  "aws lambda get-account-settings"*) echo "${FAKE_CONCURRENCY:-10}" ;;
  "aws apigateway get-account --query cloudwatchRoleArn"*) echo None ;;
  "aws apigateway get-account"*) echo "{\"role\": ${FAKE_OLD_ROLE:-null}}" ;;
  "aws logs describe-log-groups"*) echo 0 ;;
  "aws dynamodb describe-table"*) exit 254 ;;
  "aws budgets describe-budget"*) exit 254 ;;
  "terraform -chdir=infra show -json"*) echo '{"resource_changes": [{"change": {"actions": ["create"]}}, {"change": {"actions": ["read"]}}]}' ;;
  "terraform -chdir=infra apply"*) exit "${FAKE_APPLY:-0}" ;;
  "terraform -chdir=infra output -json"*) echo '{}' ;;
  "terraform -chdir=infra output -raw"*) echo https://api.invalid/dev ;;
  "terraform -chdir=infra state list"*) printf 'data.x\naws_a.b\naws_c.d\n' ;;
  "python -c"*) exec "$REAL_PYTHON" "$@" ;;
esac
"""
# Calls that create, change or delete something, or download a program.
CHANGES = ("terraform -chdir=infra apply", "terraform -chdir=infra destroy", "create-", "delete-", "update-", "purge-",
           "put-", "python scripts/real_measure.py", "python -m pytest", "curl ", "sudo ")


@pytest.fixture
def shell(tmp_path):
    repo, work = tmp_path / "home" / "repo", tmp_path / "work"
    (repo / "scripts").mkdir(parents=True)
    (repo / "infra").mkdir()
    shutil.copy(ROOT / "scripts" / "real_aws.sh", repo / "scripts")
    for d in (work / "bin", work / "venv" / "bin", work / "terraform-data"):
        d.mkdir(parents=True)
    for p in [work / "bin" / n for n in ("aws", "terraform", "curl", "sudo", "df")] + [work / "venv" / "bin" / "python"]:
        p.write_text(FAKE)
        p.chmod(0o755)
    (work / "tfplan").write_text("plan")
    reports = repo / "reports" / "real"
    calls = tmp_path / "calls.txt"
    calls.write_text("")

    def run(*args, answers="", **env):
        base = {"PATH": os.environ["PATH"], "HOME": str(tmp_path / "home"), "CALLS": str(calls), "SGTC_WORK": str(work),
                "REAL_PYTHON": sys.executable, "AWS_EXECUTION_ENV": "CloudShell", "AWS_REGION": "ap-southeast-1"}
        r = subprocess.run(["bash", str(repo / "scripts" / "real_aws.sh"), *args], input=answers, text=True, timeout=60,
                           capture_output=True, env={k: v for k, v in {**base, **env}.items() if v is not None})
        r.calls = calls.read_text().splitlines()
        r.changes = [c for c in r.calls if any(x in c for x in CHANGES)]
        return r

    def stack():
        reports.mkdir(parents=True, exist_ok=True)
        for name in ("identity", "outputs", "load"):
            (reports / f"{name}.json").write_text('{"runs": []}')
    run.stack, run.reports, run.home = stack, reports, tmp_path / "home"
    return run


@pytest.mark.parametrize("env, says", [
    ({"AWS_EXECUTION_ENV": None}, "CloudShell"), ({"AWS_ACCESS_KEY_ID": "x"}, "AWS_ACCESS_KEY_ID"),
    ({"AWS_ENDPOINT_URL": "http://localhost:4566"}, "emulator"), ({"AWS_REGION": "us-east-1"}, "Singapore")])
def test_refuses_to_run_anywhere_else(shell, env, says):
    r = shell("deploy", answers="yes\n", **env)
    assert r.returncode == 1 and says in r.stderr and r.calls == []


@pytest.mark.parametrize("answer", ["", "\n", "y\n", "YES\n", "yes please\n", "no\n"])
@pytest.mark.parametrize("command", ["tools", "guard", "deploy", "load", "test", "measure", "destroy"])
def test_nothing_happens_without_the_word_yes(shell, command, answer):
    shell.stack()
    questions = f"5\n{EMAIL}\n" if command == "guard" else ""
    r = shell(command, answers=questions + answer)
    assert r.returncode == 3, r.stderr
    assert "This " in r.stdout and "Nothing done." in r.stdout
    assert r.changes == []


def test_deploy_applies_the_plan_that_was_shown(shell):
    assert shell("check").returncode == 0
    r = shell("deploy", answers="yes\n")
    assert r.returncode == 0, r.stderr
    assert "creates 1 resources" in r.stdout  # reads are not counted
    assert [c for c in r.changes if "terraform" in c] == [
        f"terraform -chdir=infra apply -input=false -parallelism=5 {shell.home.parent}/work/tfplan"]
    assert json.loads((shell.reports / "deploy.json").read_text())["resources_added"] == 2  # what the state holds


def test_a_failed_apply_is_not_called_deployed(shell):
    shell("check")
    r = shell("deploy", answers="yes\n", FAKE_APPLY="1")
    assert r.returncode == 1 and "part way" in r.stderr
    assert not (shell.reports / "deploy.json").exists()
    assert (shell.reports / "outputs.json").exists(), "destroy must know there is something to delete"


def test_check_hides_the_account_and_reports_low_quota_and_disk(shell):
    r = shell("check")
    assert r.returncode == 0, r.stderr
    assert ACCOUNT not in r.stdout and "********9012" in r.stdout and "harbour-lab" not in r.stdout and "ha***" in r.stdout
    assert r.changes == []
    for low in ({"FAKE_CONCURRENCY": "5"}, {"FAKE_FREE_MB": "700"}):
        r = shell("check", **low)
        assert r.returncode == 1 and "BAD" in r.stdout, low


def test_guard_stores_the_address_nowhere(shell):
    r = shell("guard", answers=f"7\n{EMAIL}\nyes\n")
    assert r.returncode == 0, r.stderr
    sent = "\n".join(r.calls)
    assert sent.count("create-budget") == 1 and '"Amount":"7"' in sent and EMAIL in sent
    assert shell("guard", answers=f"abc\n{EMAIL}\nyes\n").returncode == 1
    assert shell("guard", answers='5\na"b@c.d\nyes\n').returncode == 1
    kept = [f for f in shell.home.rglob("*") if f.is_file() and EMAIL in f.read_text(errors="ignore")]
    assert kept == []


def test_destroy_turns_backups_off_first_and_puts_the_old_role_back(shell):
    shell("check")
    shell("deploy", answers="yes\n", FAKE_OLD_ROLE='"arn:aws:iam::123456789012:role/older"')
    before = len(shell("leftovers").calls)
    r = shell("destroy", answers="yes\n")
    assert r.returncode == 0, r.stderr
    assert "deletes all 2 resources" in r.stdout  # data sources are not counted
    calls = r.calls[before:]
    destroy = next(i for i, c in enumerate(calls) if "infra destroy" in c)
    assert sum("update-continuous-backups" in c for c in calls[:destroy]) == 3
    assert any("update-account" in c and "role/older" in c for c in calls[destroy:])
    assert any("delete-log-group --log-group-name /aws/apigateway/welcome" in c for c in calls[destroy:])
    assert calls[-1].startswith("python scripts/real_leftovers.py")
    assert not (shell.reports / "outputs.json").exists() and (shell.reports / "deploy.json").exists()


def test_test_needs_a_load_that_finished(shell):
    shell.stack()
    (shell.reports / "load.json").write_text('{"failed": "TimeoutError"}')
    r = shell("test", answers="yes\n")
    assert r.returncode == 1 and "no finished load" in r.stderr and r.changes == []


def test_terraform_is_pinned_to_one_checksum():
    text = (ROOT / "scripts" / "real_aws.sh").read_text(encoding="utf-8")
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    version = text.split("TERRAFORM_VERSION=")[1].split()[0]
    assert f'TERRAFORM_VERSION: "{version}"' in ci
    assert len(text.split("TERRAFORM_SHA256=")[1].split()[0]) == 64 and text.count("sha256sum -c -") == 2
