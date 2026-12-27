"""Where the real run stands, read from Terraform's state file and from notes
about each attempt. Standard library only and no Terraform, so it also answers
in a new CloudShell session, before `real_aws.sh tools` has run.

    status                          "<word> <resources> <minutes since the first apply>"
    begin apply|destroy             note that an attempt starts
    end apply|destroy <exit code>   note how it ended; a success also writes
                                    deploy.json or destroy.json
    forget                          after destroy: keep the results, drop the notes

An attempt that CloudShell cut off has a beginning and no end. That is why the
beginning is written down first.
"""
import datetime as dt
import json
import os
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import real_common as rc  # noqa: E402

STATE = rc.ROOT / "infra" / "terraform.tfstate"
NOTES = ("attempts.json", "before.json", "before_welcome")


def count(path):
    """Resources Terraform has created and not destroyed; None if the file is
    there but cannot be read."""
    if not path.exists():
        return 0
    try:
        found = json.loads(path.read_text(encoding="utf-8"))["resources"]
        return sum(len(r["instances"]) for r in found if r["mode"] == "managed")
    except (ValueError, KeyError, TypeError):
        return None


def attempts(reports):
    path = reports / "attempts.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"apply": [], "destroy": []}


def _write(reports, name, data):
    """In one step: a session that ends here must not leave half a file."""
    reports.mkdir(parents=True, exist_ok=True)
    tmp = reports / f"{name}.tmp"
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, reports / f"{name}.json")


def status(reports, state):
    """none            nothing deployed
    up              deployed; outputs.json is written only after a complete apply
    half-deployed   resources exist, the last apply did not finish
    half-destroyed  a destroy started and resources are left
    cleanup         Terraform is done, the steps after it are not
    state-lost      a stack was deployed and the state file no longer knows it
    unreadable      the state file is damaged"""
    n, tried, complete = count(state), attempts(reports), (reports / "outputs.json").exists()
    if n is None:
        return "unreadable"
    if tried["destroy"]:
        return "half-destroyed" if n else "cleanup"
    if n:
        return "up" if complete else "half-deployed"
    return "state-lost" if complete else "none"


def begin(kind, reports, state, now):
    tried = attempts(reports)
    if tried[kind] and tried[kind][-1]["exit_status"] is None:  # cut off
        tried[kind][-1]["resources_after"] = count(state)
    tried[kind].append({"started_at": now.isoformat(timespec="seconds"), "resources_before": count(state),
                        "resources_after": None, "seconds": None, "exit_status": None})
    _write(reports, "attempts", tried)


def end(kind, exit_status, reports, state, now):
    tried = attempts(reports)
    last = tried[kind][-1]
    last.update(resources_after=count(state), exit_status=exit_status,
                seconds=round((now - dt.datetime.fromisoformat(last["started_at"])).total_seconds()))
    _write(reports, "attempts", tried)
    if exit_status:
        return
    if kind == "apply":
        _write(reports, "deploy", {"resources_added": last["resources_after"], "started_at": tried[kind][0]["started_at"],
                                   "attempts": tried[kind]})
    else:
        _write(reports, "destroy", {"resources_destroyed": tried[kind][0]["resources_before"], "attempts": tried[kind]})


def forget(reports):
    """The measurements stay for `evidence`. outputs.json changes its name
    because it stands for a stack that is up."""
    if (reports / "outputs.json").exists():
        os.replace(reports / "outputs.json", reports / "outputs-destroyed.json")
    for name in NOTES:
        (reports / name).unlink(missing_ok=True)


def main(argv):
    now = dt.datetime.now(dt.timezone.utc)
    if argv == ["status"]:
        applies, n = attempts(rc.REPORTS)["apply"], count(STATE)
        since = dt.datetime.fromisoformat(applies[0]["started_at"]) if applies else now
        print(status(rc.REPORTS, STATE), "unknown" if n is None else n, int((now - since).total_seconds() // 60))
    elif argv == ["forget"]:
        forget(rc.REPORTS)
    elif len(argv) == 2 and argv[0] == "begin" and argv[1] in ("apply", "destroy"):
        begin(argv[1], rc.REPORTS, STATE, now)
    elif len(argv) == 3 and argv[0] == "end" and argv[1] in ("apply", "destroy"):
        end(argv[1], int(argv[2]), rc.REPORTS, STATE, now)
    else:
        print("usage: real_state.py status | begin apply|destroy | end apply|destroy <exit code> | forget", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
