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
    with pytest.raises(ToolError, match="passed but measured no request") as exc:
        project.measure("test_shop.py::test_not_guarded")
    assert "@pytest.mark.dev_insights" in str(exc.value)


def test_measure_a_node_id_that_matches_no_test(project):
    # the file exists, the test does not: pytest exits 4 or 5
    with pytest.raises(ToolError, match="No test matches this node id") as exc:
        project.measure("test_shop.py::test_nope")
    assert "Mark it with" not in str(exc.value)
    with pytest.raises(ToolError, match="No test matches this node id"):
        project.measure("test_shop.py::test_books[nope]")


def test_measure_a_test_that_fails_before_calling_a_view(project):
    with open(os.path.join(project.root, "test_broken.py"), "w") as f:
        f.write(
            "import pytest\n\n\n@pytest.mark.dev_insights\n"
            "def test_broken():\n    raise RuntimeError('setup went wrong')\n"
        )
    with pytest.raises(ToolError, match="failed before calling a view") as exc:
        project.measure("test_broken.py::test_broken")
    assert "setup went wrong" in str(exc.value)  # the output tail comes along
    assert "Mark it with" not in str(exc.value)


def test_measure_a_view_that_raises(project):
    # the view was called and raised: not "failed before calling a view"
    with open(os.path.join(project.root, "test_raises.py"), "w") as f:
        f.write(
            "import pytest\n"
            "from django.test import Client\n"
            "from shop import views\n\n\n"
            "class Broken:\n"
            "    class objects:\n"
            "        @staticmethod\n"
            "        def select_related(*args):\n"
            "            raise RuntimeError('view went wrong')\n\n\n"
            "@pytest.mark.dev_insights\n"
            "def test_raises(monkeypatch):\n"
            "    monkeypatch.setattr(views, 'Book', Broken)\n"
            "    Client().get('/books/')\n"
        )
    try:
        result = project.measure("test_raises.py::test_raises")
    except ToolError as exc:
        # Django 4.2 here: its debug page for the exception fails too (no
        # SECRET_KEY), and the request is not measured
        assert str(exc).startswith("The view raised an exception"), str(exc)
        assert "failed before calling a view" not in str(exc)
    else:
        # newer Django: the request is measured, the test failed
        assert result["pytest_exit_code"] == 1
        assert result["requests"][0]["test_outcome"] == "failed"
        assert "view went wrong" in result["pytest_output_tail"]


@pytest.mark.parametrize(
    "tail, raised",
    [
        ('  File ".../django/core/handlers/base.py", line 197, in _get_response', 1),
        ("..\\venv\\lib\\site-packages\\django\\views\\debug.py:417: in get_tr", 1),
        ("ERROR    django.request:log.py:241 Internal Server Error: /books/", 1),
        ("test_broken.py:6: RuntimeError: setup went wrong", 0),
    ],
)
def test_no_measurement_message_tells_a_raising_view_apart(tail, raised):
    from dev_insights.mcp_server import _no_measurement_message

    message = _no_measurement_message("t.py::t", 1, tail)
    assert message.startswith("The view raised an exception") == bool(raised)
    assert ("failed before calling a view" in message) == (not raised)


def test_measure_without_pytest_django_says_so_first(project):
    # the project runs with -p no:django: pytest-django's `client` is missing
    with open(os.path.join(project.root, "test_client.py"), "w") as f:
        f.write(
            "import pytest\n\n\n@pytest.mark.dev_insights\n"
            "def test_with_client(client):\n    client.get('/books/')\n"
        )
    with pytest.raises(ToolError) as exc:
        project.measure("test_client.py::test_with_client")
    message = str(exc.value)
    assert message.startswith("Django is not configured for pytest")
    assert "pip install pytest-django" in message
    assert "DJANGO_SETTINGS_MODULE" in message
    assert "fixture 'client' not found" in message  # the output tail follows


def test_measure_without_pytest_says_so_first(project, monkeypatch):
    from dev_insights import mcp_server

    output = f"{project.python}: No module named pytest\n"
    monkeypatch.setattr(mcp_server, "_run", lambda cmd, cwd, timeout: (1, output))
    with pytest.raises(ToolError) as exc:
        project.measure("test_shop.py::test_books")
    message = str(exc.value)
    assert message.startswith("pytest is not installed in the Python that runs")
    assert "pip install pytest pytest-django" in message
    assert "--python" in message


@pytest.mark.parametrize(
    "output",
    [
        "E   django.core.exceptions.ImproperlyConfigured: Requested setting "
        "DATABASES, but settings are not configured.",
        "E   django.core.exceptions.AppRegistryNotReady: Apps aren't loaded yet.",
    ],
)
def test_measure_with_django_not_configured_says_so_first(project, monkeypatch, output):
    from dev_insights import mcp_server

    monkeypatch.setattr(mcp_server, "_run", lambda cmd, cwd, timeout: (1, output))
    with pytest.raises(ToolError, match="^Django is not configured for pytest"):
        project.measure("test_shop.py::test_books")


def test_measurements_are_pruned(project):
    project.keep = 2
    ids = [
        project.measure("test_shop.py::test_ping_twice")["measurement_id"]
        for _ in range(3)
    ]
    files = sorted(n for n in os.listdir(project.data_dir) if n != ".gitignore")
    assert len(files) == 4  # 2 measurements x (meta + report)
    with pytest.raises(ToolError, match="unknown measurement"):
        project.compare(ids[0])
    project.compare(ids[2])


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
        (os.path.abspath(__file__) + "::test_x", "relative to the project root"),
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


def test_heavy_requests_reads_only_the_end_of_a_big_log(tmp_path, monkeypatch):
    import dev_insights.mcp_server as server_module

    monkeypatch.setattr(server_module, "LOG_TAIL_BYTES", 300)
    log = tmp_path / "requests.jsonl"
    _log(log, [{"path": f"/{i}/", "queries": i, "pad": "x" * 30} for i in range(50)])
    result = Workbench(tmp_path, log_file="requests.jsonl").heavy_requests(limit=100)
    paths = [r["path"] for r in result["requests"]]
    assert "/49/" in paths and "/0/" not in paths  # only the newest lines
    assert result["requests_read"] < 10


def test_heavy_requests_errors(tmp_path):
    with pytest.raises(ToolError, match="No request log configured"):
        Workbench(tmp_path).heavy_requests()
    bench = Workbench(tmp_path, log_file="missing.jsonl")
    assert bench.heavy_requests()["requests"] == []
    with pytest.raises(ToolError, match="sort_by"):
        bench.heavy_requests(sort_by="rm -rf")


# ---- MCP wiring ---------------------------------------------------------------------


async def _client_calls(server, calls):
    """Run tool calls through a real MCP client session (in memory), as an
    agent sees them: ``[(name, args)] -> [(is_error, text)]``, and the tool
    names. Works with the SDK 2.x (Client) and 1.x (connected sessions)."""
    try:  # mcp 2.x
        from mcp.client.client import Client

        async with Client(server) as client:
            names = {tool.name for tool in (await client.list_tools()).tools}
            results = [await client.call_tool(n, a) for n, a in calls]
    except ImportError:  # mcp 1.x
        from mcp.shared.memory import create_connected_server_and_client_session

        async with create_connected_server_and_client_session(
            server._mcp_server
        ) as client:
            names = {tool.name for tool in (await client.list_tools()).tools}
            results = [await client.call_tool(n, a) for n, a in calls]
    out = []
    for r in results:
        is_error = getattr(r, "is_error", None)
        if is_error is None:
            is_error = r.isError
        out.append(
            (bool(is_error), " ".join(getattr(c, "text", "") for c in r.content))
        )
    return names, out


def test_mcp_server_exposes_the_three_tools_and_flags_errors(tmp_path):
    pytest.importorskip("mcp")
    log = tmp_path / "requests.jsonl"
    _log(log, [{"path": "/b/", "queries": 7, "similar_queries": 6}])
    server = build_server(Workbench(tmp_path, log_file="requests.jsonl"))
    names, results = asyncio.run(
        _client_calls(
            server,
            [
                ("heavy_requests", {"limit": 1}),
                ("compare", {"before_id": "../etc"}),
                ("measure", {"nodeid": "-x"}),
            ],
        )
    )
    assert names == {"heavy_requests", "measure", "compare"}
    heavy, bad_id, bad_nodeid = results
    assert heavy[0] is False and "/b/" in heavy[1]
    # tool errors per the MCP spec: isError true, the message as text
    assert bad_id[0] is True and "invalid measurement id" in bad_id[1]
    assert bad_nodeid[0] is True and "not a pytest option" in bad_nodeid[1]


def test_mcp_server_reports_the_package_version(tmp_path):
    pytest.importorskip("mcp")
    import dev_insights

    server = build_server(Workbench(tmp_path))
    try:  # mcp 2.x: what a client receives in the initialize result
        from mcp.client.client import Client
    except ImportError:  # mcp 1.x: the options its initialize result is built from
        options = server._mcp_server.create_initialization_options()
        name, version = options.server_name, options.server_version
    else:

        async def info():
            async with Client(server) as client:
                return client.server_info

        server_info = asyncio.run(info())
        name, version = server_info.name, server_info.version
    assert name == "django-dev-insights"
    assert version == dev_insights.__version__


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


# ---- security review: nothing touches the disk (or the network) for paths
# that are not relative to the project ----------------------------------------------


@pytest.mark.parametrize(
    "nodeid, message",
    [
        ("//10.255.255.1/share/test_x.py", "relative to the project root"),
        (r"\\host\share\test_x.py", "relative to the project root"),
        ("C:/x.py::test_x", "relative to the project root"),
        ("C:x.py", "relative to the project root"),
        ("/etc/x.py", "relative to the project root"),
        ("@x.py", "not an @file"),
    ],
)
def test_unsafe_node_ids_are_refused_before_any_disk_or_network_access(
    tmp_path, monkeypatch, nodeid, message
):
    import socket
    import time

    bench = Workbench(tmp_path)

    def forbidden(*args, **kwargs):
        raise AssertionError(f"touched the disk or the network: {args!r}")

    for name in ("realpath", "isfile", "exists", "commonpath"):
        monkeypatch.setattr(os.path, name, forbidden)
    monkeypatch.setattr(os, "stat", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    start = time.perf_counter()
    with pytest.raises(ToolError, match=message):
        bench.measure(nodeid)
    assert time.perf_counter() - start < 1


def test_a_damaged_measurement_is_not_followed(project):
    os.makedirs(project.data_dir, exist_ok=True)
    with open(os.path.join(project.data_dir, "m1.json"), "w") as f:
        json.dump({"id": "m1", "nodeid": "x", "report": "../../../secret.json"}, f)
    with pytest.raises(ToolError, match="damaged"):
        project.compare("m1")


def test_first_measurement_writes_a_gitignore(project):
    project.measure("test_shop.py::test_ping_twice")
    ignore = os.path.join(project.root, ".dev_insights", "measurements", ".gitignore")
    assert not os.path.exists(os.path.join(project.root, ".dev_insights", ".gitignore"))
    with open(ignore, encoding="utf-8") as f:
        assert f.read().splitlines()[-1] == "*"


def test_heavy_requests_clips_long_fields(tmp_path):
    _log(
        tmp_path / "requests.jsonl",
        [
            {
                "path": "/" + "p" * 5000,
                "queries": 9,
                "similar": [{"count": 2, "signature": "S" * 5000, "where": "w"}],
            }
        ],
    )
    (request,) = Workbench(tmp_path, log_file="requests.jsonl").heavy_requests()[
        "requests"
    ]
    assert len(request["path"]) < 500
    assert len(request["similar"][0]["signature"]) < 500


# ---- data loss review: --keep and the .gitignore never touch other files ----------


def _alien_files(folder):
    os.makedirs(folder, exist_ok=True)
    names = [
        "dev_insights_baseline.json",
        "package.json",
        "tsconfig.json",
        "users.json",
    ]
    for name in names:
        with open(os.path.join(folder, name), "w") as f:
            f.write("{}")
    return names


def test_keep_never_deletes_files_that_are_not_measurements(project):
    fixtures = os.path.join(project.root, "fixtures")
    names = _alien_files(fixtures)
    bench = Workbench(
        project.root,
        data_dir="fixtures",
        keep=1,
        pytest_args=project.pytest_args_for_tests,
        timeout=120,
    )
    for _ in range(2):
        bench.measure("test_shop.py::test_ping_twice")
    assert sorted(os.listdir(fixtures)) == sorted(names + ["measurements"])
    assert not os.path.exists(os.path.join(fixtures, ".gitignore"))
    kept = [n for n in os.listdir(bench.data_dir) if n != ".gitignore"]
    assert len(kept) == 2  # keep=1: one measurement, two files


@pytest.mark.parametrize("data_dir", [".", "..", "../.."])
def test_data_dir_at_or_above_the_project_root_is_refused(tmp_path, data_dir):
    root = tmp_path / "a" / "b"
    root.mkdir(parents=True)
    with pytest.raises(ToolError, match="project root"):
        Workbench(root, data_dir=data_dir)


def test_a_measurements_folder_with_other_files_is_refused(project):
    folder = os.path.join(project.root, "custom", "measurements")
    names = _alien_files(folder)
    bench = Workbench(
        project.root, data_dir="custom", pytest_args=project.pytest_args_for_tests
    )
    with pytest.raises(ToolError, match="not measurements"):
        bench.measure("test_shop.py::test_ping_twice")
    assert sorted(os.listdir(folder)) == sorted(names)  # untouched, no .gitignore


def test_the_root_gitignore_is_never_written(project):
    project.measure("test_shop.py::test_ping_twice")
    assert not os.path.exists(os.path.join(project.root, ".gitignore"))
