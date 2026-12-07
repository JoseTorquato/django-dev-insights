"""Machine-readable measurements: report helpers and the middleware's JSONL
request log (DEV_INSIGHTS_LOG_FILE)."""

import json
import sys

from django.test import override_settings

from dev_insights.report import RequestLog, compare, query_groups, where


def _entry(sql, sig, ms=1.0, origin=None):
    entry = {"sql": sql, "signature": sig, "time_ms": ms}
    if origin:
        entry["origin"] = origin
    return entry


def test_query_groups_count_time_example_and_origin():
    origin = {"file": "shop\\views.py", "line": 16, "func": "books"}
    entries = [
        _entry("SELECT 1 FROM b", "SELECT ? FROM b"),
        _entry(
            "SELECT * FROM a WHERE id = 1", "SELECT * FROM a WHERE id = ?", 2.0, origin
        ),
        _entry("SELECT * FROM a WHERE id = 2", "SELECT * FROM a WHERE id = ?", 3.0),
    ]
    groups = query_groups(entries)
    assert [g["count"] for g in groups] == [2, 1]  # most executed first
    first = groups[0]
    assert first["example"] == "SELECT * FROM a WHERE id = 1"
    assert first["time_ms"] == 5.0
    assert first["where"] == "shop/views.py:16"  # always with "/"
    assert groups[1]["where"] is None


def test_where():
    assert where(None) is None
    assert where({"file": "a/b.py", "line": 3, "func": "f"}) == "a/b.py:3"


def test_compare_statuses():
    base = {"queries": 4, "similar_queries": 3, "templates": 1}
    assert compare(base, None)["status"] == "new"
    assert compare(dict(base), base) == {
        "status": "same",
        "baseline": base,
        "changes": {},
    }
    better = compare({"queries": 1, "similar_queries": 0, "templates": 1}, base)
    assert better["status"] == "better"
    assert better["changes"]["queries"] == {"baseline": 4, "now": 1}
    worse = compare({"queries": 1, "similar_queries": 0, "templates": 2}, base)
    assert worse["status"] == "worse"  # any metric above wins


def test_request_log_rotates_by_size(tmp_path):
    path = tmp_path / "logs" / "requests.jsonl"
    log = RequestLog(path, max_bytes=200)
    for i in range(10):
        log.write({"i": i, "pad": "x" * 40})
    assert path.exists() and (tmp_path / "logs" / "requests.jsonl.1").exists()
    assert path.stat().st_size <= 200
    current = [json.loads(line) for line in path.read_text("utf-8").splitlines()]
    assert current[-1]["i"] == 9


# ---- middleware -----------------------------------------------------------------


class _Fake:
    def __init__(self, name, metrics):
        self.__class__ = type(name, (_Fake,), {})
        self.metrics = metrics

    def start_collect(self):
        pass

    def finish_collect(self):
        pass

    def get_metrics(self):
        return self.metrics


class _Req:
    path = "/books/"
    method = "GET"
    resolver_match = None


class _Resp:
    status_code = 200


DB = {
    "query_count": 4,
    "total_db_time_ms": 1.5,
    "slow_queries": [],
    "slow_query_count": 0,
    "duplicate_query_count": 0,
    "duplicate_sqls": [],
    "similar_query_count": 3,
    "similar_sqls": [
        {
            "signature": "SELECT * FROM a WHERE id = ?",
            "count": 3,
            "example": "SELECT * FROM a WHERE id = 1",
            "origin": {"file": "shop/views.py", "line": 16, "func": "books"},
            "traceback": ["not in the log"],
        }
    ],
}


def _middleware():
    from dev_insights.middleware import DevInsightsMiddleware

    mw = DevInsightsMiddleware(lambda request: _Resp())
    mw.collector_classes = [(lambda c=c: c) for c in [_Fake("DBCollector", DB)]]
    return mw


def test_middleware_writes_one_json_line_per_request(tmp_path, capsys):
    path = tmp_path / "requests.jsonl"
    with override_settings(DEBUG=True, DEV_INSIGHTS_LOG_FILE=str(path)):
        mw = _middleware()
        mw(_Req())
        mw(_Req())
    lines = path.read_text("utf-8").splitlines()
    assert len(lines) == 2
    record = json.loads(lines[0])
    assert record["version"] == 1
    assert record["method"] == "GET" and record["path"] == "/books/"
    assert record["status"] == 200
    assert record["queries"] == 4 and record["similar_queries"] == 3
    similar = record["similar"][0]
    assert similar["where"] == "shop/views.py:16"
    assert "traceback" not in similar
    assert "time" in record


def test_middleware_log_is_off_by_default(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    with override_settings(DEBUG=True):
        _middleware()(_Req())
    assert list(tmp_path.iterdir()) == []


def test_middleware_log_respects_max_bytes(tmp_path, capsys):
    path = tmp_path / "requests.jsonl"
    with override_settings(
        DEBUG=True, DEV_INSIGHTS_LOG_FILE=str(path), DEV_INSIGHTS_LOG_MAX_BYTES=600
    ):
        mw = _middleware()
        for _ in range(5):
            mw(_Req())
    assert (tmp_path / "requests.jsonl.1").exists()
    assert path.stat().st_size <= 600


def _lines(path):
    return [json.loads(line)["i"] for line in path.read_text("utf-8").splitlines()]


def test_rotation_failure_keeps_every_line(tmp_path, monkeypatch):
    import os

    path = tmp_path / "requests.jsonl"
    log = RequestLog(path, max_bytes=100)
    real_replace = os.replace
    failing = {"on": True}

    def replace(src, dst):
        if failing["on"]:
            raise PermissionError(32, "The process cannot access the file")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", replace)
    for i in range(10):
        log.write({"i": i, "pad": "x" * 30})
    # the rename failed every time: nothing lost, all in the current file
    assert _lines(path) == list(range(10))
    assert not (tmp_path / "requests.jsonl.1").exists()
    # once the rename works again, the next write rotates
    failing["on"] = False
    log.write({"i": 10, "pad": "x" * 30})
    assert _lines(tmp_path / "requests.jsonl.1") == list(range(10))
    assert _lines(path) == [10]


def test_rotation_with_the_file_open_by_a_reader(tmp_path):
    """A real reader handle. On Windows the open file cannot be renamed
    (WinError 32): every line must stay in the current file. Elsewhere the
    rename works and rotation drops the oldest lines, as designed (one
    backup); what is kept is still contiguous up to the last line."""
    path = tmp_path / "requests.jsonl"
    log = RequestLog(path, max_bytes=100)
    log.write({"i": 0, "pad": "x" * 30})
    with open(path, encoding="utf-8") as reader:  # like tail or the MCP server
        for i in range(1, 40):
            log.write({"i": i, "pad": "x" * 30})
        assert reader.readline()  # the reader keeps working
        if sys.platform == "win32":
            assert _lines(path) == list(range(40)), "no line may be lost"
    log.write({"i": 40, "pad": "x" * 30})  # reader closed: rotation works again
    rotated = tmp_path / "requests.jsonl.1"
    every = (_lines(rotated) if rotated.exists() else []) + _lines(path)
    assert every == list(range(every[0], 41)), "no gap in what is kept"
    if sys.platform == "win32":
        assert every == list(range(41))


def test_build_report_sorts_the_tests_of_each_view():
    from dev_insights.report import build_report

    def test(nodeid):
        metrics = {"queries": 1, "similar_queries": 0, "templates": 0}
        return {
            "nodeid": nodeid,
            "outcome": "passed",
            "requests": [{"view": "GET v", "metrics": metrics}],
        }

    # with xdist, tests arrive in the order the workers finish
    report = build_report([test("t.py::b"), test("t.py::a")], {}, "b.json")
    assert report["views"]["GET v"]["tests"] == ["t.py::a", "t.py::b"]
    assert [t["nodeid"] for t in report["tests"]] == ["t.py::a", "t.py::b"]
