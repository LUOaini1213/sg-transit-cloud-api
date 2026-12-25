"""The parts of scripts/real_analytics.py and infra/sql that can be checked
without Athena."""
import importlib
import json
import pathlib
import re
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import real_common as rc  # noqa: E402

OUTPUTS = {"analytics": {"state_machine": "arn", "workgroup": "w", "database": "d", "alarm": "a", "role": "r"},
           "invoke_url": "http://api", "lake_bucket": "lake"}


@pytest.fixture
def ra(monkeypatch):
    monkeypatch.setattr(rc, "outputs", lambda: OUTPUTS)
    monkeypatch.setattr(rc, "API_PAUSE_S", 0)
    sys.modules.pop("real_analytics", None)
    return importlib.import_module("real_analytics")


def api(categories):
    class Resp:
        def json(self):
            return {"categories": [dict(zip(("category", "links", "mean_band", "share_below_20kmh"), c)) for c in categories]}
    return lambda url, timeout: Resp()


def test_equal_summaries_agree(ra, monkeypatch):
    monkeypatch.setattr(ra.requests, "get", api([("1", 10, 5.123, 0.1), ("2", 4, 3.0, 0.5)]))
    rows = [["s", "1", "10", "5.123", "0.1"], ["s", "2", "4", "3.0", "0.5"]]
    assert ra.compare_with_api({"rows": rows}) == {"compared": 2, "differ": []}


@pytest.mark.parametrize("row", [["s", "1", "11", "5.123", "0.1"], ["s", "1", "10", "5.2", "0.1"],
                                 ["s", "1", "10", "5.123", "0.2"], ["s", "9", "10", "5.123", "0.1"]])
def test_any_difference_is_reported(ra, monkeypatch, row):
    monkeypatch.setattr(ra.requests, "get", api([("1", 10, 5.123, 0.1)]))
    assert ra.compare_with_api({"rows": [row]})["differ"]


def test_a_category_missing_from_the_sql_is_reported(ra, monkeypatch):
    monkeypatch.setattr(ra.requests, "get", api([("1", 10, 5.0, 0.1), ("2", 1, 5.0, 0.1)]))
    assert [d["key"] for d in ra.compare_with_api({"rows": [["s", "1", "10", "5.0", "0.1"]]})["differ"]] == [("s", "2")]


def test_sql_names_the_fields_of_the_raw_records():
    """The table definition and the query must use the names DataMall sends."""
    import gzip
    page = next((ROOT / "fixtures" / "datamall" / "TrafficSpeedBands").glob("*/page-000.json.gz"))
    fields = {k.lower() for k in json.loads(gzip.decompress(page.read_bytes()))["value"][0]}
    tf = (ROOT / "infra" / "analytics.tf").read_text(encoding="utf-8")
    declared = set(re.findall(r"(\w+):string", tf))
    used = set(re.findall(r"\br\.(\w+)", (ROOT / "infra" / "sql" / "checked.sql").read_text(encoding="utf-8")))
    assert declared == fields and used == fields


def test_no_sql_file_breaks_the_expression_it_is_put_in():
    for f in (ROOT / "infra" / "sql").glob("*.sql"):
        text = f.read_text(encoding="utf-8")
        assert "%}" not in text and '"' not in text and "--" not in text, f.name  # comments would swallow the joined line
