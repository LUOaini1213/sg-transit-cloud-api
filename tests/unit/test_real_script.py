"""scripts/real_aws.sh with stand-ins for aws, terraform, curl and python that
write down how they were called. Shows that nothing is created, changed or
deleted before the word yes, what happens after it, and that every command
finds its way back after CloudShell was closed in the middle."""
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile

import pytest

from conftest import ROOT

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the script runs in CloudShell; needs a Linux bash")

ACCOUNT, EMAIL = "123456789012", "owner@mail.example.org"
ONE = '{"mode": "managed", "type": "aws_a", "name": "b", "instances": [{}]}'
DATA = '{"mode": "data", "type": "aws_x", "name": "y", "instances": [{}]}'
# terraform keeps a state file, as the real one does. KILL=apply or destroy ends
# the calling script right after that command, as a closed CloudShell would.
FAKE = r"""#!/usr/bin/env bash
printf '%s %s\n' "$(basename "$0")" "$*" >> "$CALLS"
state() { printf '{"version": 4, "resources": [%s]}\n' "$1" > infra/terraform.tfstate; }
cut_off() { [ "${KILL:-}" != "$1" ] || kill -9 "$PPID"; }
case "$(basename "$0") $*" in
  "df "*) printf 'Filesystem 1048576-blocks Used Available Capacity Mounted\nx 9999 1 %s 1%% /\n' "${FAKE_FREE_MB:-9000}" ;;
  "aws sts get-caller-identity --query Account"*) echo 123456789012 ;;
  "aws sts get-caller-identity --query Arn"*) echo "arn:aws:iam::123456789012:user/someone" ;;
  "aws iam list-account-aliases"*) echo harbour-lab ;;
  "aws lambda get-account-settings"*) echo "${FAKE_CONCURRENCY:-10}" ;;
  "aws apigateway get-account --query cloudwatchRoleArn"*) echo None ;;
  "aws apigateway get-account"*) echo "{\"role\": ${FAKE_OLD_ROLE:-null}}" ;;
  "aws logs describe-log-groups"*) echo 0 ;;
  "aws dynamodb describe-table"*) if [ -n "${FAKE_TABLE:-}" ]; then echo ACTIVE; else exit 254; fi ;;
  "aws budgets describe-budget"*) if [ -n "${FAKE_NO_BUDGET:-}" ]; then exit 254; fi ;;
  "aws sqs get-queue-url"*) if [ -n "${FAKE_TEST_QUEUE:-}" ]; then echo https://queue.invalid/itest-alarm-probe; else exit 254; fi ;;
  "terraform -chdir=infra show -json"*) echo '{"resource_changes": [{"change": {"actions": ["create"]}}, {"change": {"actions": ["read"]}}]}' ;;
  "terraform -chdir=infra apply"*)
    if [ -n "${FAKE_APPLY:-}${KILL:-}" ]; then state '@DATA@, @ONE@'; else state '@DATA@, @ONE@, @ONE@'; fi
    cut_off apply; exit "${FAKE_APPLY:-0}" ;;
  "terraform -chdir=infra destroy"*) state ''; cut_off destroy ;;
  "terraform -chdir=infra output -json"*) echo '{}' ;;
  "terraform -chdir=infra output -raw"*) echo https://api.invalid/dev ;;
  "python scripts/real_measure.py reset") exit "${FAKE_RESET:-0}" ;;
  "python scripts/real_leftovers.py"*) exit "${FAKE_LEFT:-0}" ;;
  "python -c"*) exec "$REAL_PYTHON" "$@" ;;
esac
""".replace("@DATA@", DATA).replace("@ONE@", ONE)
# Calls that create, change or delete something, or download a program.
CHANGES = ("terraform -chdir=infra apply", "terraform -chdir=infra destroy", "create-", "delete-", "update-", "purge-",
           "put-", "python scripts/real_measure.py", "python -m pytest", "curl ", "sudo ")
APPLY, DESTROY = "terraform -chdir=infra apply", "terraform -chdir=infra destroy"


@pytest.fixture
def shell(tmp_path):
    repo, work = tmp_path / "home" / "repo", tmp_path / "work"
    (repo / "scripts").mkdir(parents=True)
    (repo / "infra").mkdir()
    for name in ("real_aws.sh", "real_state.py", "real_common.py"):
        shutil.copy(ROOT / "scripts" / name, repo / "scripts")
    for d in (work / "bin", work / "venv" / "bin", work / "terraform-data" / "providers"):
        d.mkdir(parents=True)
    for p in [work / "bin" / n for n in ("aws", "terraform", "curl", "sudo", "df")] + [work / "venv" / "bin" / "python"]:
        p.write_text(FAKE)
        p.chmod(0o755)
    reports = repo / "reports" / "real"
    calls = tmp_path / "calls.txt"
    calls.write_text("")

    def run(*args, answers="", **env):
        base = {"PATH": os.environ["PATH"], "HOME": str(tmp_path / "home"), "CALLS": str(calls), "SGTC_WORK": str(work),
                "REAL_PYTHON": sys.executable, "AWS_EXECUTION_ENV": "CloudShell", "AWS_REGION": "ap-southeast-1"}
        (work / "tfplan").write_text("plan")
        calls.write_text("")
        r = subprocess.run(["bash", str(repo / "scripts" / "real_aws.sh"), *args], input=answers, text=True, timeout=60,
                           capture_output=True, env={k: v for k, v in {**base, **env}.items() if v is not None})
        r.calls = calls.read_text().splitlines()
        r.changes = [c for c in r.calls if any(x in c for x in CHANGES)]
        r.last = (r.stdout.strip().splitlines() or [""])[-1]
        return r

    def deploy(**env):
        assert run("check").returncode == 0
        return run("deploy", answers="yes\n", **env)

    def stack():
        r = deploy()
        assert r.returncode == 0, r.stderr
        (reports / "load.json").write_text('{"runs": []}')
    run.deploy, run.stack, run.reports, run.home, run.repo = deploy, stack, reports, tmp_path / "home", repo
    return run


@pytest.mark.parametrize("env, says", [
    ({"AWS_EXECUTION_ENV": None}, "CloudShell"), ({"AWS_ACCESS_KEY_ID": "x"}, "AWS_ACCESS_KEY_ID"),
    ({"AWS_ENDPOINT_URL": "http://localhost:4566"}, "emulator"), ({"AWS_REGION": "us-east-1"}, "Singapore")])
def test_refuses_to_run_anywhere_else(shell, env, says):
    r = shell("deploy", answers="yes\n", **env)
    assert r.returncode == 1 and says in r.stderr and r.calls == []


def test_sydney_is_accepted_and_reaches_terraform_and_the_reports(shell):
    """An account from the new sign-up in Singapore is tied to Sydney."""
    work = shell.home.parent / "work" / "bin" / "terraform"
    work.write_text(FAKE.replace('printf \'%s %s\\n\' "$(basename', 'printf \'%s \' "$TF_VAR_region $AWS_DEFAULT_REGION" >> "$CALLS"; printf \'%s %s\\n\' "$(basename', 1))
    r = shell("check", AWS_REGION="ap-southeast-2")
    assert r.returncode == 0 and "ap-southeast-2" in r.stdout, r.stderr
    r = shell("deploy", answers="yes\n", AWS_REGION="ap-southeast-2")
    assert r.returncode == 0 and "in ap-southeast-2" in r.stdout, r.stderr
    applied = [c for c in r.calls if APPLY in c]
    assert applied and all(c.startswith("ap-southeast-2 ap-southeast-2 ") for c in applied)


@pytest.mark.parametrize("answer", ["", "\n", "y\n", "YES\n", "yes please\n", "no\n"])
@pytest.mark.parametrize("command", ["tools", "guard", "deploy", "load", "test", "measure", "destroy"])
def test_nothing_happens_without_the_word_yes(shell, command, answer):
    shell.stack()
    guard = command == "guard"
    r = shell(command, answers=(f"5\n{EMAIL}\n" if guard else "") + answer, FAKE_NO_BUDGET="1" if guard else None)
    assert r.returncode == 3, r.stderr
    assert "This " in r.stdout and "Nothing done." in r.stdout
    assert r.changes == []


# ---------- check and guard ----------
def test_check_hides_the_account_and_reports_low_quota_and_disk(shell):
    r = shell("check")
    assert r.returncode == 0 and "All good." in r.stdout, r.stderr
    assert ACCOUNT not in r.stdout and "********9012" in r.stdout and "harbour-lab" not in r.stdout and "ha***" in r.stdout
    assert r.changes == []
    for low in ({"FAKE_CONCURRENCY": "5"}, {"FAKE_FREE_MB": "700"}):
        shutil.rmtree(shell.home.parent / "work" / "terraform-data", ignore_errors=True)
        r = shell("check", **low)
        assert r.returncode == 1 and "BAD" in r.stdout, low


def test_check_refuses_a_stack_that_terraform_does_not_know(shell):
    r = shell("check", FAKE_TABLE="1")
    assert r.returncode == 1 and "does not know it" in r.stdout


def _budget(r):
    sent = "\n".join(r.calls)  # the arguments span lines
    assert sent.count("create-budget") == 1
    return json.loads(re.search(r"--budget (\{.*?\}) --notifications", sent).group(1)), sent


def test_the_budget_notices_a_forgotten_stack(shell):
    """An idle stack is about US$1.90 a month, and an account may pay with credits."""
    r = shell("guard", answers=f"\n{EMAIL}\nyes\n", FAKE_NO_BUDGET="1")
    assert r.returncode == 0, r.stderr
    budget, sent = _budget(r)
    assert budget["BudgetLimit"] == {"Amount": "1", "Unit": "USD"}
    assert budget["CostTypes"] == {"IncludeCredit": False, "IncludeRefund": False}
    assert '"Threshold":50' in sent and "5 weeks" in r.stdout


def test_guard_stores_the_address_nowhere(shell):
    r = shell("guard", answers=f"7\n{EMAIL}\nyes\n", FAKE_NO_BUDGET="1")
    assert r.returncode == 0, r.stderr
    budget, sent = _budget(r)
    assert budget["BudgetLimit"]["Amount"] == "7" and EMAIL in sent
    assert shell("guard", answers=f"abc\n{EMAIL}\nyes\n", FAKE_NO_BUDGET="1").returncode == 1
    assert shell("guard", answers='5\na"b@c.d\nyes\n', FAKE_NO_BUDGET="1").returncode == 1
    kept = [f for f in shell.home.rglob("*") if f.is_file() and EMAIL in f.read_text(errors="ignore")]
    assert kept == []


# ---------- deploy ----------
def test_deploy_applies_the_plan_that_was_shown(shell):
    r = shell.deploy()
    assert r.returncode == 0, r.stderr
    assert "creates 1 resources" in r.stdout  # reads are not counted
    assert [c for c in r.changes if "terraform" in c] == [
        f"{APPLY} -input=false -parallelism=5 {shell.home.parent}/work/tfplan"]
    d = json.loads((shell.reports / "deploy.json").read_text())
    assert d["resources_added"] == 2 and len(d["attempts"]) == 1  # what the state holds, without data sources
    assert r.last.startswith("Done. Next:") and "real_aws.sh load" in r.last


def test_deploy_wants_a_budget_first(shell):
    r = shell.deploy(FAKE_NO_BUDGET="1")
    assert r.returncode == 1 and "guard' first" in r.stderr and r.changes == []
    once = shell("deploy", "without-budget", answers="yes\n", FAKE_NO_BUDGET="1")
    assert once.returncode == 3 and "without a budget" in once.stdout and once.changes == []
    twice = shell("deploy", "without-budget", answers="yes\nyes\n", FAKE_NO_BUDGET="1")
    assert twice.returncode == 0 and any(APPLY in c for c in twice.changes)


def test_a_failed_apply_is_not_called_deployed(shell):
    r = shell.deploy(FAKE_APPLY="1")
    assert r.returncode == 1 and "apply failed" in r.stderr and "1 resources exist and cost money" in r.stderr
    assert not (shell.reports / "deploy.json").exists() and not (shell.reports / "outputs.json").exists()
    assert "deletes all 1 resources" in shell("destroy").stdout


def test_a_deploy_that_was_cut_off_is_known_and_can_go_on(shell):
    assert shell.deploy(KILL="apply").returncode == -9
    r = shell("check", FAKE_TABLE="1")
    assert r.returncode == 0 and "deployed by this copy" in r.stdout and "All good." not in r.stdout
    for command in ("check", "load", "test", "measure"):
        r = shell(command, answers="yes\n")
        assert "deploy was interrupted. 1 resources exist and cost money" in r.stdout, command
        assert r.returncode == (0 if command == "check" else 1) and r.changes == [], command
    assert "deletes all 1 resources" in shell("destroy").stdout
    assert shell("deploy", answers="yes\n").returncode == 0
    d = json.loads((shell.reports / "deploy.json").read_text())
    assert [(a["resources_before"], a["resources_after"], a["exit_status"]) for a in d["attempts"]] == [(0, 1, None), (1, 2, 0)]
    assert d["attempts"][0]["seconds"] is None and d["started_at"] == d["attempts"][0]["started_at"]
    r = shell("check")
    assert "has been up for" in r.stdout and "Go on where you stopped" in r.last


def test_deploy_leaves_a_copy_of_the_state_to_download(shell):
    r = shell.deploy(FAKE_OLD_ROLE='"arn:x"')
    copy = shell.home / "sgtc-state.tar.gz"
    assert str(copy) in r.stdout and copy.stat().st_mode & 0o077 == 0
    with tarfile.open(copy) as t:
        assert {"infra/terraform.tfstate", "reports/real/before.json", "reports/real/attempts.json"} <= set(t.getnames())
    # everything in the project folder is lost; unpacking the copy is enough for destroy
    (shell.repo / "infra" / "terraform.tfstate").unlink()
    shutil.rmtree(shell.reports)
    subprocess.run(["tar", "xzf", str(copy)], cwd=shell.repo, check=True)
    r = shell("destroy", answers="yes\n")
    assert r.returncode == 0 and "deletes all 2 resources" in r.stdout and any("update-account" in c for c in r.calls)


# ---------- load, test, measure ----------
def test_load_prints_the_laptop_command_at_a_pace_the_api_allows(shell):
    shell.stack()
    r = shell("load", answers="yes\n")
    assert "bench_api.py https://api.invalid/dev 200 latency-laptop.json 0.125" in r.stdout
    assert "bench_api" not in shell("deploy", answers="yes\n").stdout, "without data most routes answer 404"


def test_test_needs_a_load_that_finished(shell):
    shell.stack()
    (shell.reports / "load.json").write_text('{"failed": "TimeoutError"}')
    r = shell("test", answers="yes\n")
    assert r.returncode == 1 and "no finished load" in r.stderr and r.changes == []


def test_test_clears_what_an_interrupted_run_left(shell):
    """pytest writes integration.json only at its end, so a missing report must
    not mean that there is nothing to clear."""
    shell.stack()
    assert not (shell.reports / "integration.json").exists()
    r = shell("test", answers="yes\n")
    assert r.returncode == 0, r.stderr
    assert [c.split()[1:3] for c in r.changes] == [["scripts/real_measure.py", "reset"], ["-m", "pytest"]]
    r = shell("test", answers="yes\n", FAKE_RESET="1")
    assert r.returncode == 1 and "not ready" in r.stderr and not any("pytest" in c for c in r.calls)


# ---------- destroy and leftovers ----------
def test_destroy_turns_backups_off_first_and_puts_the_old_role_back(shell):
    shell.deploy(FAKE_OLD_ROLE='"arn:aws:iam::123456789012:role/older"')
    r = shell("destroy", answers="yes\n", FAKE_TEST_QUEUE="1")
    assert r.returncode == 0, r.stderr
    assert "deletes all 2 resources" in r.stdout  # data sources are not counted
    at = next(i for i, c in enumerate(r.calls) if DESTROY in c)
    assert sum("update-continuous-backups" in c for c in r.calls[:at]) == 3
    assert any("delete-queue --queue-url https://queue.invalid/itest-alarm-probe" in c for c in r.calls)
    assert any("update-account" in c and "role/older" in c for c in r.calls[at:])
    assert any("delete-log-group --log-group-name /aws/apigateway/welcome" in c for c in r.calls[at:])
    assert r.calls[-1] == "python scripts/real_leftovers.py --prefix sgtc-dev --by-hand"
    assert "The cost has ended." in r.stdout
    assert not (shell.reports / "outputs.json").exists() and (shell.reports / "deploy.json").exists()
    assert json.loads((shell.reports / "destroy.json").read_text())["resources_destroyed"] == 2


def test_a_destroy_that_was_cut_off_is_finished_by_the_next_one(shell):
    shell.deploy(FAKE_OLD_ROLE='"arn:aws:iam::123456789012:role/older"')
    assert shell("destroy", answers="yes\n", KILL="destroy").returncode == -9
    r = shell("check")
    assert "last clean-up steps did not run" in r.stdout and "has been up" not in r.stdout
    assert shell("deploy", answers="yes\n").returncode == 1, "a new deploy would lose the earlier logging role"
    assert shell("destroy").returncode == 3
    r = shell("destroy", answers="yes\n")
    assert r.returncode == 0, r.stderr
    assert not any(DESTROY in c for c in r.calls) and any("update-account" in c and "role/older" in c for c in r.calls)
    assert r.calls[-1].startswith("python scripts/real_leftovers.py")
    r = shell("check")
    assert "All good." in r.stdout and "real_aws.sh destroy" not in r.stdout


def test_destroy_deletes_the_test_queue_even_when_terraform_knows_nothing(shell):
    r = shell("destroy", answers="no\n", FAKE_TEST_QUEUE="1")
    assert r.returncode == 3 and r.changes == []
    r = shell("destroy", answers="yes\n", FAKE_TEST_QUEUE="1")
    assert r.returncode == 0 and [c for c in r.changes if "sqs" in c] == [
        "aws sqs delete-queue --queue-url https://queue.invalid/itest-alarm-probe"]


def test_destroy_does_not_give_up_a_stack_whose_state_is_lost(shell):
    shell.stack()
    (shell.repo / "infra" / "terraform.tfstate").unlink()
    r = shell("destroy", answers="yes\n")  # the copy from the deploy is still there
    assert r.returncode == 1 and "state is gone" in r.stderr and r.changes == []
    (shell.home / "sgtc-state.tar.gz").unlink()
    r = shell("destroy", answers="yes\n", FAKE_LEFT="1")
    assert "put it back first" in r.stdout
    assert r.returncode == 1 and "deleted by hand, in the order above" in r.stderr
    (shell.repo / "infra" / "terraform.tfstate").write_text('{"version": 4, "resour')
    r = shell("destroy", answers="yes\n")
    assert r.returncode == 1 and "damaged" in r.stderr and r.changes == []
    assert shell("leftovers").calls[-1].endswith("--by-hand"), "Terraform is no help here"


def test_leftovers_sends_to_destroy_while_terraform_knows_the_stack(shell):
    shell.stack()
    r = shell("leftovers", FAKE_LEFT="1")
    assert r.calls[-1] == "python scripts/real_leftovers.py --prefix sgtc-dev" and "destroy' deletes them" in r.stderr


def test_a_second_run_does_not_mix_with_the_first(shell):
    shell.stack()
    shell("destroy", answers="yes\n")
    shell.deploy()
    assert not (shell.reports / "load.json").exists() and not (shell.reports / "destroy.json").exists()
    assert (shell.reports / "identity.json").exists()
    assert [p.name for p in shell.reports.parent.glob("real-until-*/load.json")] == ["load.json"]


# ---------- fixed values that have to agree ----------
def test_terraform_is_pinned_to_one_checksum():
    text = (ROOT / "scripts" / "real_aws.sh").read_text(encoding="utf-8")
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    version = text.split("TERRAFORM_VERSION=")[1].split()[0]
    assert f'TERRAFORM_VERSION: "{version}"' in ci
    assert len(text.split("TERRAFORM_SHA256=")[1].split()[0]) == 64 and text.count("sha256sum -c -") == 2
