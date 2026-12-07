"""The MCP server: measure / compare against the sample project (real pytest
subprocesses), heavy_requests on a JSONL file, the safety checks and the MCP
wiring."""

import asyncio
import json
import os
import shutil
import subprocess
import sys

import pytest

from dev_insights.mcp_server import ToolError, Workbench, build_server

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
PROJECT = os.path.join(os.path.dirname(__file__), "plugin_project")


@pytest.fixture
def project(tmp_path, monkeypatch, pytestconfig):
    root = tmp_path / "proj"
    shutil.copytree(PROJECT, root, ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setenv(
        "PYTHONPATH", ROOT + os.pathsep + os.environ.get("PYTHONPATH", "")
    )
    for var in ("SHOP_N_PLUS_ONE", "SHOP_EXTRA_TEMPLATE"):
        monkeypatch.delenv(var, raising=False)
    args = ["-p", "no:django", "-p", "no:randomly", "-p", "no:cacheprovider"]
    if not pytestconfig.pluginmanager.hasplugin("dev_insights"):
        args += ["-p", "dev_insights.pytest_plugin"]
    bench = Workbench(root, pytest_args=args, timeout=120)
    bench.pytest_args_for_tests = args
    return bench


def _update_baseline(bench):
    subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--dev-insights-update-baseline"]
        + bench.pytest_args_for_tests,
        cwd=bench.root,
        check=True,
        capture_output=True,
    )


def _n_plus_one_line():
    lines = open(os.path.join(PROJECT, "shop", "views.py")).read().splitlines()
    return 1 + lines.index(
        '        titles.append(f"{book.title} by {book.author.name}")  # N+1 line'
    )


# ---- measure / compare: the loop an agent runs -------------------------------------


def test_measure_fix_measure_compare(project, monkeypatch):
    _update_baseline(project)  # baseline: the view without the N+1

    monkeypatch.setenv("SHOP_N_PLUS_ONE", "1")
    before = project.measure("test_shop.py::test_books")
    assert before["pytest_exit_code"] == 1  # the guard fails: worse than baseline
    (request,) = before["requests"]
    assert request["view"] == "GET shop:books"
    assert request["metrics"]["queries"] == 4
    assert request["baseline"]["status"] == "worse"
    similar = request["similar"][0]
    assert similar["count"] == 3
    assert similar["where"] == "shop/views.py:%d" % _n_plus_one_line()
    assert "pytest_output_tail" in before

    monkeypatch.delenv("SHOP_N_PLUS_ONE")  # the "fix"
    after = project.measure("test_shop.py::test_books")
    assert after["pytest_exit_code"] == 0
    assert after["requests"][0]["metrics"]["queries"] == 1

    diff = project.compare(before["measurement_id"], after["measurement_id"])
    assert diff["overall"] == "better"
    view = diff["views"]["GET shop:books"]
    assert view["metrics"]["queries"] == {"before": 4, "after": 1, "delta": -3}
    assert view["metrics"]["similar_queries"]["delta"] == -3
    assert [g["count"] for g in view["n_plus_one_fixed"]] == [3]
    assert view["n_plus_one_remaining"] == []

    against = project.compare(after["measurement_id"])
    assert against["after"] == "baseline"
    assert against["views"]["GET shop:books"]["status"] == "same"
    assert project.compare(before["measurement_id"], "baseline")["views"][
        "GET shop:books"
    ]["changes"]["queries"] == {"baseline": 1, "now": 4}


def test_measure_without_baseline_reports_new_views(project):
    result = project.measure("test_shop.py::test_ping_twice")
    assert result["pytest_exit_code"] == 0  # new views only warn
    assert {r["baseline"]["status"] for r in result["requests"]} == {"new"}


def test_measure_a_test_that_measures_nothing(project):
    with pytest.raises(ToolError, match="measured no request"):
        project.measure("test_shop.py::test_not_guarded")


def test_measure_timeout(project):
    with open(os.path.join(project.root, "test_slow.py"), "w") as f:
        f.write("import time\n\n\ndef test_slow():\n    time.sleep(30)\n")
    project.timeout = 2
    with pytest.raises(ToolError, match="did not finish in 2s"):
        project.measure("test_slow.py::test_slow")


# ---- safety -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "nodeid, message",
    [
        ("", "nodeid is required"),
        ("-x", "not a pytest option"),
        ("--rootdir=/", "not a pytest option"),
        ("../outside.py::test_x", "inside the project root"),
        (os.path.abspath(__file__) + "::test_x", "inside the project root"),
        ("nope.py::test_x", "not found"),
        ("shop/templates", "not found"),
    ],
)
def test_measure_refuses_what_is_not_a_project_test(project, nodeid, message):
    with pytest.raises(ToolError, match=message):
        project.measure(nodeid)


@pytest.mark.parametrize("bad", ["../x", "a/b", "x" * 65, "", "m 1"])
def test_compare_refuses_bad_ids(project, bad):
    with pytest.raises(ToolError):
        project.compare(bad)


def test_compare_unknown_id(project):
    with pytest.raises(ToolError, match="unknown measurement"):
        project.compare("m20990101000000-abcdef")


def test_no_network_code():
    source = open(
        os.path.join(ROOT, "dev_insights", "mcp_server.py"), encoding="utf-8"
    ).read()
    for name in ("socket", "urllib", "http.client", "requests", "httpx"):
        assert f"import {name}" not in source, name


# ---- heavy_requests ---------------------------------------------------------------


def _log(path, records):
    with open(path, "w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")


def test_heavy_requests_reads_the_log_and_its_rotation(tmp_path):
    log = tmp_path / "requests.jsonl"
    _log(
        str(log) + ".1",
        [{"path": "/old/", "queries": 50, "similar_queries": 40, "similar": []}],
    )
    _log(
        log,
        [
            {"path": "/a/", "queries": 3, "similar_queries": 0},
            {
                "path": "/books/",
                "view": "shop:books",
                "queries": 12,
                "similar_queries": 10,
                "similar": [
                    {
                        "count": 10,
                        "signature": "SELECT ...",
                        "example": "SELECT " + "x" * 1000,
                        "where": "shop/views.py:16",
                        "origin": {"file": "shop/views.py", "line": 16, "func": "f"},
                    }
                ],
            },
        ],
    )
    with open(log, "a", encoding="utf-8") as f:
        f.write('{"path": "/half-written')  # a line being written right now
    bench = Workbench(tmp_path, log_file="requests.jsonl")
    result = bench.heavy_requests(limit=2)
    assert result["requests_read"] == 3
    assert [r["path"] for r in result["requests"]] == ["/old/", "/books/"]
    similar = result["requests"][1]["similar"][0]
    assert similar["where"] == "shop/views.py:16"
    assert len(similar["example"]) < 500  # trimmed for the agent
    assert "origin" not in similar
    assert bench.heavy_requests(path_contains="/a/")["requests"][0]["path"] == "/a/"


def test_heavy_requests_errors(tmp_path):
    with pytest.raises(ToolError, match="No request log configured"):
        Workbench(tmp_path).heavy_requests()
    bench = Workbench(tmp_path, log_file="missing.jsonl")
    assert bench.heavy_requests()["requests"] == []
    with pytest.raises(ToolError, match="sort_by"):
        bench.heavy_requests(sort_by="rm -rf")


# ---- MCP wiring ---------------------------------------------------------------------


def test_mcp_server_exposes_the_three_tools(tmp_path):
    pytest.importorskip("mcp")
    log = tmp_path / "requests.jsonl"
    _log(log, [{"path": "/b/", "queries": 7, "similar_queries": 6}])
    server = build_server(Workbench(tmp_path, log_file="requests.jsonl"))

    async def go():
        tools = {t.name for t in await server.list_tools()}
        heavy = await server.call_tool("heavy_requests", {"limit": 1})
        error = await server.call_tool("compare", {"before_id": "../etc"})
        return tools, heavy, error

    tools, heavy, error = asyncio.run(go())
    assert tools == {"heavy_requests", "measure", "compare"}
    assert "/b/" in json.dumps(heavy, default=str)
    assert "invalid measurement id" in json.dumps(error, default=str)


def test_heavy_requests_never_keeps_the_log_open(tmp_path):
    """On Windows a file cannot be renamed while open: if heavy_requests kept
    a handle, the middleware could not rotate the log."""
    from dev_insights.report import RequestLog

    log = RequestLog(tmp_path / "requests.jsonl", max_bytes=200)
    bench = Workbench(tmp_path, log_file="requests.jsonl")
    for i in range(20):
        log.write({"path": f"/{i}/", "queries": i, "pad": "x" * 40})
        bench.heavy_requests(limit=1)
    # rotation happened between reads: the current file stayed under the limit
    assert os.path.getsize(tmp_path / "requests.jsonl") <= 200
    os.replace(tmp_path / "requests.jsonl", tmp_path / "moved.jsonl")
