"""What the real run believes about itself after it was cut off somewhere."""
import datetime as dt
import json
import sys

import pytest

from conftest import ROOT

sys.path.insert(0, str(ROOT / "scripts"))
import real_state as rs  # noqa: E402

T0 = dt.datetime(2026, 1, 2, 3, 0, tzinfo=dt.timezone.utc)


def at(seconds):
    return T0 + dt.timedelta(seconds=seconds)


@pytest.fixture
def run(tmp_path):
    class Run:
        reports, state = tmp_path / "real", tmp_path / "terraform.tfstate"

        def has(self, n):
            self.state.write_text(json.dumps({"resources": [
                {"mode": "data", "instances": [{}]}, {"mode": "managed", "instances": [{}] * n}] if n else []}))

        def outputs(self):
            (self.reports / "outputs.json").write_text("{}")

        def begin(self, kind, t):
            rs.begin(kind, self.reports, self.state, at(t))

        def end(self, kind, code, t):
            rs.end(kind, code, self.reports, self.state, at(t))

        def read(self, name):
            return json.loads((self.reports / f"{name}.json").read_text())

        @property
        def status(self):
            return rs.status(self.reports, self.state)
    return Run()


def test_count_leaves_out_data_sources_and_knows_a_damaged_file(run):
    assert rs.count(run.state) == 0
    run.has(3)
    assert rs.count(run.state) == 3
    run.state.write_text('{"resources": [{"mode"')
    assert rs.count(run.state) is None and run.status == "unreadable"


def test_status_through_one_run(run):
    assert run.status == "none"
    run.begin("apply", 0)
    assert run.status == "none"
    run.has(150)
    assert run.status == "half-deployed"
    run.has(167)
    run.end("apply", 0, 300)
    assert run.status == "half-deployed", "outputs.json is still missing"
    run.outputs()
    assert run.status == "up"
    run.state.unlink()
    assert run.status == "state-lost"
    run.has(167)
    run.begin("destroy", 900)
    run.has(17)
    assert run.status == "half-destroyed"
    run.has(0)
    assert run.status == "cleanup"
    run.end("destroy", 0, 1000)
    rs.forget(run.reports)
    assert run.status == "none"
    assert sorted(p.name for p in run.reports.iterdir()) == ["deploy.json", "destroy.json", "outputs-destroyed.json"]


def test_every_attempt_is_kept(run):
    run.begin("apply", 0)
    run.has(150)
    run.end("apply", 1, 400)
    assert not (run.reports / "deploy.json").exists()
    run.begin("apply", 500)
    run.has(160)
    run.begin("apply", 900)  # the one before was cut off
    run.has(167)
    run.end("apply", 0, 940)
    d = run.read("deploy")
    assert (d["resources_added"], d["started_at"]) == (167, "2026-01-02T03:00:00+00:00")
    assert [(a["resources_before"], a["resources_after"], a["seconds"], a["exit_status"]) for a in d["attempts"]] == [
        (0, 150, 400, 1), (150, 160, None, None), (160, 167, 40, 0)]


def test_status_line_for_the_shell(run, monkeypatch, capsys):
    monkeypatch.setattr(rs, "STATE", run.state)
    monkeypatch.setattr(rs.rc, "REPORTS", run.reports)
    rs.main(["status"])
    run.begin("apply", 0)
    run.has(2)
    rs.main(["status"])
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "none 0 0" and lines[1].startswith("half-deployed 2 ") and int(lines[1].split()[2]) > 0
    assert rs.main(["begin", "plan"]) == 2
