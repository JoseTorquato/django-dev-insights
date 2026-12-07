"""MCP server: measured queries for coding agents (``pip install
"django-dev-insights[mcp]"``).

An agent (Claude Code, Cursor, a local model) gets three tools:

- ``heavy_requests``: the heaviest recent requests of the dev server, read
  from the JSON Lines log the middleware writes (``DEV_INSIGHTS_LOG_FILE``);
- ``measure``: runs one pytest test (a node id) with the plugin's JSON report
  and returns a measurement id plus what it measured: queries, similar
  (N+1) groups with ``file:line`` and the suggested fix, slow queries,
  template renders and the comparison with the baseline;
- ``compare``: two measurements (before / after a fix), or one measurement
  against the baseline file.

The loop it enables: measure, fix, measure again, prove the gain.

    django-dev-insights-mcp --project-root . --log-file .dev_insights/requests.jsonl

Safety:

- it reads only the configured log file (and its ``.1`` rotation) and the
  measurements it wrote itself;
- it runs only ``python -m pytest <node id>`` with the working directory at
  the project root, for test files inside the project, with a timeout;
- it opens no network connection: the agent talks to it over stdio.

Measurements hold SQL with its parameters (possibly personal data). They are
written under ``<project root>/.dev_insights/measurements`` by default: keep
that directory out of version control.
"""

import argparse
import inspect
import json
import os
import re
import subprocess
import sys
import uuid
from datetime import datetime, timezone

DEFAULT_TIMEOUT = 300
DEFAULT_DATA_DIR = ".dev_insights"
# the tool only ever writes and deletes inside this subfolder of --data-dir
MEASUREMENTS_DIR = "measurements"
# the only file names the tool creates there (and the only ones --keep removes)
_MEASUREMENT_FILE = re.compile(r"^m\d{14}-[0-9a-f]{6}(\.report)?\.json$")
DEFAULT_KEEP = 50  # measurements kept on disk (two files each)
# heavy_requests reads at most this much of the end of each log file
LOG_TAIL_BYTES = 8 * 1024 * 1024
# pytest exit codes: 4 = usage error (e.g. node id not found), 5 = no tests ran
_NO_MATCH = (4, 5)
_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_REPORT_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}\.report\.json$")
_DRIVE = re.compile(r"^[A-Za-z]:")
_FIELD_CHARS = 400  # longest string field sent back from the request log
_SORT_KEYS = ("queries", "similar_queries", "total_time_ms", "db_time_ms")
_EXAMPLE_CHARS = 400
_TOP = 5


class ToolError(Exception):
    """A request the server refuses or cannot complete; the message is for
    the agent."""


def _short(sql):
    if sql and len(sql) > _EXAMPLE_CHARS:
        return sql[:_EXAMPLE_CHARS] + "..."
    return sql


def _clip(value):
    """Strings cut to ``_FIELD_CHARS`` (a log line can be huge)."""
    if isinstance(value, str) and len(value) > _FIELD_CHARS:
        return value[:_FIELD_CHARS] + "..."
    return value


def _group(item):
    """A similar / slow group, trimmed for the agent."""
    out = {"count": item.get("count", 1)}
    for key in ("signature", "time_ms", "where", "suggestion"):
        if item.get(key) is not None:
            out[key] = _clip(item[key])
    sql = item.get("example") or item.get("sql")
    if sql:
        out["example"] = _short(sql)
    return out


class Workbench:
    """What the MCP tools do, without the MCP SDK (easy to test)."""

    def __init__(
        self,
        project_root,
        log_file=None,
        data_dir=None,
        python=None,
        timeout=DEFAULT_TIMEOUT,
        pytest_args=(),
        keep=DEFAULT_KEEP,
    ):
        self.root = os.path.realpath(project_root)
        self.log_file = (
            os.path.realpath(os.path.join(self.root, log_file)) if log_file else None
        )
        base = os.path.realpath(os.path.join(self.root, data_dir or DEFAULT_DATA_DIR))
        _check_data_dir(base, self.root)
        self.data_dir = os.path.join(base, MEASUREMENTS_DIR)
        self.python = python or sys.executable
        self.timeout = int(timeout)
        self.pytest_args = list(pytest_args)
        self.keep = max(1, int(keep))

    # ---- heavy_requests -------------------------------------------------------

    def heavy_requests(self, limit=10, sort_by="queries", path_contains=None):
        if not self.log_file:
            raise ToolError(
                "No request log configured. Set DEV_INSIGHTS_LOG_FILE in the "
                "Django settings and start this server with --log-file."
            )
        if sort_by not in _SORT_KEYS:
            raise ToolError(f"sort_by must be one of {', '.join(_SORT_KEYS)}")
        limit = max(1, min(int(limit), 100))
        records = []
        for path in (self.log_file + ".1", self.log_file):
            records.extend(self._read_jsonl(path))
        if path_contains:
            records = [r for r in records if path_contains in (r.get("path") or "")]
        records.sort(key=lambda r: -(r.get(sort_by) or 0))
        return {
            "log_file": self.log_file,
            "requests_read": len(records),
            "requests": [self._request_summary(r) for r in records[:limit]],
        }

    @staticmethod
    def _read_jsonl(path, max_bytes=None):
        """The last ``max_bytes`` of the log, parsed. Open, read and close on
        every call: never keep the log open (no tail). On Windows an open
        handle stops the middleware from rotating the file, and it would grow
        without limit."""
        if max_bytes is None:
            max_bytes = LOG_TAIL_BYTES
        if not os.path.exists(path):
            return []
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            start = max(0, size - max_bytes)
            f.seek(start)
            data = f.read()
        if start:  # skip the partial first line
            data = data.split(b"\n", 1)[1] if b"\n" in data else b""
        records = []
        for line in data.decode("utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except ValueError:
                continue  # a line being written right now
        return records

    @staticmethod
    def _request_summary(r):
        out = {
            key: _clip(r.get(key))
            for key in (
                "time",
                "method",
                "path",
                "view",
                "status",
                "total_time_ms",
                "queries",
                "similar_queries",
                "slow_queries",
                "db_time_ms",
                "templates",
            )
            if r.get(key) is not None
        }
        out["similar"] = [_group(i) for i in (r.get("similar") or [])[:_TOP]]
        out["slow"] = [_group(i) for i in (r.get("slow") or [])[:_TOP]]
        return out

    # ---- measure --------------------------------------------------------------

    def _check_nodeid(self, nodeid):
        if not isinstance(nodeid, str) or not nodeid.strip():
            raise ToolError("nodeid is required, e.g. tests/test_views.py::test_list")
        nodeid = nodeid.strip()
        if nodeid.startswith("-") or "\x00" in nodeid or "\n" in nodeid:
            raise ToolError("nodeid must be a test id, not a pytest option")
        if nodeid.startswith("@"):  # pytest reads arguments from that file
            raise ToolError("nodeid must be a test id, not an @file")
        path = nodeid.split("::", 1)[0]
        # checked on the text, before any disk access: resolving a UNC path
        # (//host/share) would open a network connection (SMB)
        if (
            path.startswith(("\\", "//", "/"))
            or _DRIVE.match(path)
            or os.path.isabs(path)
            or os.path.splitdrive(path)[0]
        ):
            raise ToolError("the test file must be a path relative to the project root")
        try:
            full = os.path.realpath(os.path.join(self.root, path))
            inside = os.path.commonpath([full, self.root]) == self.root
            exists = inside and os.path.isfile(full)
        except (ValueError, OSError):
            raise ToolError("the test file must be inside the project root")
        if not inside:
            raise ToolError("the test file must be inside the project root")
        if not (exists and full.endswith(".py")):
            raise ToolError(f"test file not found in the project: {path}")
        return nodeid

    def _measurement_path(self, measurement_id):
        if not _ID.match(measurement_id or ""):
            raise ToolError(f"invalid measurement id: {measurement_id!r}")
        return os.path.join(self.data_dir, f"{measurement_id}.json")

    def measure(self, nodeid, timeout=None):
        nodeid = self._check_nodeid(nodeid)
        stamp = datetime.now(timezone.utc)
        measurement_id = f"m{stamp:%Y%m%d%H%M%S}-{uuid.uuid4().hex[:6]}"
        self._prepare_data_dir()
        report_path = os.path.join(self.data_dir, f"{measurement_id}.report.json")
        cmd = [
            self.python,
            "-m",
            "pytest",
            nodeid,
            "-q",
            "--dev-insights-new-view=warn",
            f"--dev-insights-report={report_path}",
            *self.pytest_args,
        ]
        timeout = min(int(timeout or self.timeout), self.timeout)
        returncode, output = _run(cmd, self.root, timeout)
        if returncode is None:
            raise ToolError(f"pytest did not finish in {timeout}s: {nodeid}")
        tail = "\n".join(output.strip().splitlines()[-30:])
        report = None
        if os.path.exists(report_path):
            with open(report_path, encoding="utf-8") as f:
                report = json.load(f)
        if not (report and report.get("tests")):
            if os.path.exists(report_path):
                os.remove(report_path)
            problem = _setup_problem(output, self.python)
            raise ToolError(_no_measurement_message(nodeid, returncode, tail, problem))
        meta = {
            "id": measurement_id,
            "nodeid": nodeid,
            "created_at": stamp.isoformat(timespec="seconds"),
            "pytest_exit_code": returncode,
            "report": os.path.basename(report_path),
        }
        with open(self._measurement_path(measurement_id), "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=2)
        self._prune()
        return self._measurement_summary(meta, report, tail)

    def _prepare_data_dir(self):
        """Create the tool's own folder (``<data-dir>/measurements``) with a
        ``.gitignore`` (``*``) inside it: measurements hold SQL with
        parameters and stay out of version control. Nothing is written
        outside this folder, and a folder with files that are not
        measurements is refused (it is not ours)."""
        if os.path.isdir(self.data_dir):
            alien = [
                name
                for name in os.listdir(self.data_dir)
                if name != ".gitignore" and not _MEASUREMENT_FILE.match(name)
            ]
            if alien:
                raise ToolError(
                    f"{self.data_dir} has files that are not measurements "
                    f"({', '.join(sorted(alien)[:3])}...): choose another --data-dir"
                )
        os.makedirs(self.data_dir, exist_ok=True)
        ignore = os.path.join(self.data_dir, ".gitignore")
        if not os.path.exists(ignore):
            with open(ignore, "w", encoding="utf-8") as f:
                f.write("# written by django-dev-insights-mcp: local data\n*\n")

    def _prune(self):
        """Keep the last ``keep`` measurements (two files each)."""
        metas = []
        for name in os.listdir(self.data_dir):
            # only the tool's own file names, never anything else
            if _MEASUREMENT_FILE.match(name) and not name.endswith(".report.json"):
                path = os.path.join(self.data_dir, name)
                metas.append((os.path.getmtime(path), name))
        metas.sort()
        for _, name in metas[: max(0, len(metas) - self.keep)]:
            stem = name[: -len(".json")]
            for old in (name, f"{stem}.report.json"):
                try:
                    os.remove(os.path.join(self.data_dir, old))
                except OSError:
                    pass

    @staticmethod
    def _requests(report):
        for test in report.get("tests", []):
            for request in test.get("requests", []):
                yield test, request

    def _measurement_summary(self, meta, report, tail=""):
        requests = []
        for test, r in self._requests(report):
            requests.append(
                {
                    "test": test["nodeid"],
                    "test_outcome": test.get("outcome"),
                    "view": r["view"],
                    "metrics": r["metrics"],
                    "baseline": r["comparison"],
                    "similar": [_group(i) for i in r.get("similar", [])[:_TOP]],
                    "slow": [_group(i) for i in r.get("slow", [])[:_TOP]],
                    "queries_by_signature": len(r.get("queries", [])),
                }
            )
        summary = {
            "measurement_id": meta["id"],
            "nodeid": meta["nodeid"],
            "pytest_exit_code": meta["pytest_exit_code"],
            "requests": requests,
        }
        if meta["pytest_exit_code"] not in (0, None) and tail:
            summary["pytest_output_tail"] = tail
        return summary

    def _load(self, measurement_id):
        path = self._measurement_path(measurement_id)
        if not os.path.exists(path):
            raise ToolError(f"unknown measurement id: {measurement_id}")
        with open(path, encoding="utf-8") as f:
            meta = json.load(f)
        report = meta.get("report")
        if not isinstance(report, str) or not _REPORT_NAME.match(report):
            raise ToolError(f"measurement {measurement_id} is damaged")
        report_path = os.path.realpath(os.path.join(self.data_dir, report))
        if os.path.dirname(report_path) != self.data_dir:
            raise ToolError(f"measurement {measurement_id} is damaged")
        with open(report_path, encoding="utf-8") as f:
            return meta, json.load(f)

    # ---- compare --------------------------------------------------------------

    @staticmethod
    def _per_view(report):
        """Worst request per view, with its similar groups by signature."""
        views = {}
        for _, r in Workbench._requests(report):
            current = views.get(r["view"])
            if (
                current is None
                or r["metrics"]["queries"] > current["metrics"]["queries"]
            ):
                views[r["view"]] = r
        return views

    def compare(self, before_id, after_id="baseline"):
        before_meta, before = self._load(before_id)
        if after_id in (None, "", "baseline"):
            return {
                "before": before_id,
                "after": "baseline",
                "nodeid": before_meta["nodeid"],
                "views": {
                    view: {
                        "status": r["comparison"]["status"],
                        "baseline": r["comparison"]["baseline"],
                        "now": {
                            k: r["metrics"][k]
                            for k in ("queries", "similar_queries", "templates")
                        },
                        "changes": r["comparison"]["changes"],
                    }
                    for view, r in self._per_view(before).items()
                },
            }
        after_meta, after = self._load(after_id)
        b_views, a_views = self._per_view(before), self._per_view(after)
        views = {}
        for view in sorted(set(b_views) | set(a_views)):
            b, a = b_views.get(view), a_views.get(view)
            if b is None or a is None:
                views[view] = {"status": "only_before" if a is None else "only_after"}
                continue
            delta = {
                k: {
                    "before": b["metrics"][k],
                    "after": a["metrics"][k],
                    "delta": a["metrics"][k] - b["metrics"][k],
                }
                for k in ("queries", "similar_queries", "templates", "slow_queries")
            }
            worse = any(d["delta"] > 0 for d in delta.values())
            better = any(d["delta"] < 0 for d in delta.values())
            status = (
                "mixed"
                if worse and better
                else "worse" if worse else "better" if better else "same"
            )
            b_sigs = {g["signature"]: g for g in b.get("similar", [])}
            a_sigs = {g["signature"]: g for g in a.get("similar", [])}
            views[view] = {
                "status": status,
                "metrics": delta,
                "n_plus_one_fixed": [
                    _group(g) for s, g in b_sigs.items() if s not in a_sigs
                ],
                "n_plus_one_remaining": [_group(g) for g in a_sigs.values()],
            }
        statuses = {v["status"] for v in views.values()}
        overall = (
            "worse"
            if "worse" in statuses or "mixed" in statuses
            else "better" if "better" in statuses else "same"
        )
        return {
            "before": before_id,
            "after": after_id,
            "nodeids": [before_meta["nodeid"], after_meta["nodeid"]],
            "overall": overall,
            "views": views,
        }


def _check_data_dir(base, root):
    """--data-dir must be a folder of its own: not the project root, not
    above it (the tool would write next to the project's files)."""
    base_n, root_n = os.path.normcase(base), os.path.normcase(root)
    if base_n == root_n:
        raise ToolError("--data-dir cannot be the project root")
    try:
        above = os.path.commonpath([base_n, root_n]) == base_n
    except ValueError:  # another drive: not above the project
        above = False
    if above:
        raise ToolError("--data-dir cannot be above the project root")


def _request_raised(output):
    """The test reached Django's request handling and it raised: Django's
    handler frames, its debug page (rendered for an exception in a view, and
    failing itself on Django 4.2 without SECRET_KEY) or its "Internal Server
    Error" log line."""
    text = output.replace("\\", "/")
    return any(
        marker in text
        for marker in (
            "django/core/handlers/",
            "django/views/debug.py",
            "Internal Server Error: /",
        )
    )


_NO_PYTEST = ("No module named pytest",)
_NO_DJANGO_SETUP = (
    "settings are not configured",
    "Apps aren't loaded yet",
    "fixture 'client' not found",
    "fixture 'rf' not found",
    "fixture 'db' not found",
)


def _setup_problem(output, python):
    """A missing tool in the environment that runs the tests, said first and
    with the fix: otherwise the agent reads it as a bug in the project."""
    if any(marker in output for marker in _NO_PYTEST):
        return (
            f"pytest is not installed in the Python that runs the tests "
            f"({python}). Install it there (pip install pytest pytest-django), "
            "or start the server with --python pointing at the project's "
            "interpreter."
        )
    if any(marker in output for marker in _NO_DJANGO_SETUP):
        return (
            "Django is not configured for pytest in the Python that runs the "
            f"tests ({python}). Install pytest-django there (pip install "
            "pytest-django) and set DJANGO_SETTINGS_MODULE (in pytest.ini or "
            "in the environment of the MCP client), or configure Django in a "
            "conftest.py."
        )
    return None


def _no_measurement_message(nodeid, returncode, tail, problem=None):
    """Why nothing was measured, so the agent fixes the right thing."""
    if problem:
        return (
            f"{problem}\nNothing was measured (pytest exit code {returncode}). "
            f"Output:\n{tail}"
        )
    if returncode in _NO_MATCH:
        return (
            f"No test matches this node id: {nodeid} (pytest exit code "
            f"{returncode}). Check the file path and the test name.\n"
            f"Output:\n{tail}"
        )
    if returncode not in (0, None) and _request_raised(tail):
        return (
            f"The view raised an exception (or Django failed while handling "
            f"the request), so nothing was measured (pytest exit code "
            f"{returncode}). Fix the error in the output first:\n{tail}"
        )
    if returncode not in (0, None):
        return (
            f"The test failed before calling a view (pytest exit code "
            f"{returncode}), so nothing was measured. Output:\n{tail}"
        )
    return (
        "The test passed but measured no request. Mark it with "
        "@pytest.mark.dev_insights (or use the dev_insights fixture) and make "
        f"it call a view with Django's test client. Output:\n{tail}"
    )


def _run(cmd, cwd, timeout):
    """Run ``cmd``; on timeout kill it and every child (pytest-xdist
    workers) at once. Returns ``(returncode, output)``, or ``(None, "")``
    on timeout."""
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        **kwargs,
    )
    try:
        output, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        try:
            proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        return None, ""
    return proc.returncode, output or ""


def _kill_tree(proc):
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
            )
        else:
            import signal

            os.killpg(proc.pid, signal.SIGKILL)
    except Exception:
        pass
    try:
        proc.kill()
    except Exception:
        pass


# ---- MCP wiring ---------------------------------------------------------------


def _sdk():
    """The server class and the SDK's ToolError, which the SDK turns into a
    tool result with ``isError: true`` and the message as text."""
    try:  # mcp 2.x
        from mcp.server.mcpserver import MCPServer
        from mcp.server.mcpserver.exceptions import ToolError as SDKToolError

        return MCPServer, SDKToolError
    except ImportError:  # mcp 1.x
        from mcp.server.fastmcp import FastMCP
        from mcp.server.fastmcp.exceptions import ToolError as SDKToolError

        return FastMCP, SDKToolError


def build_server(bench):
    """An MCP server with the three tools, bound to ``bench``."""
    try:
        server_class, sdk_tool_error = _sdk()
    except ImportError as exc:  # pragma: no cover - depends on the install
        raise SystemExit(
            'The MCP server needs the extra: pip install "django-dev-insights[mcp]"'
        ) from exc

    from . import __version__

    # serverInfo.version is this package's version, not the SDK's (mcp 1.x
    # has no version argument and falls back to its own version)
    takes_version = "version" in inspect.signature(server_class).parameters
    server = server_class(
        "django-dev-insights",
        instructions=(
            "Measured Django queries for fixing N+1 problems. Use measure on a "
            "test marked @pytest.mark.dev_insights to get the queries, the "
            "file:line that ran them and a suggested select_related / "
            "prefetch_related. Fix the code, call measure again, then compare "
            "the two measurement ids to prove the gain."
        ),
        **({"version": __version__} if takes_version else {}),
    )
    if not takes_version and hasattr(server, "_mcp_server"):
        server._mcp_server.version = __version__

    def run(fn, *args):
        try:
            return fn(*args)
        except ToolError as exc:
            # a tool error, per the MCP spec: isError true, message as text
            raise sdk_tool_error(str(exc)) from exc

    @server.tool()
    def heavy_requests(
        limit: int = 10, sort_by: str = "queries", path_contains: str = ""
    ) -> dict:
        """Heaviest recent requests of the dev server (from the request log):
        queries, similar (N+1) groups with file:line, slow queries. sort_by:
        queries | similar_queries | total_time_ms | db_time_ms."""
        return run(bench.heavy_requests, limit, sort_by, path_contains or None)

    @server.tool()
    def measure(nodeid: str, timeout: int = 0) -> dict:
        """Run one pytest test (node id, e.g. tests/test_views.py::test_list)
        with django-dev-insights and return a measurement_id plus, per
        request: metrics, comparison with the baseline, similar (N+1) groups
        with file:line and a suggested fix, and slow queries."""
        return run(bench.measure, nodeid, timeout or None)

    @server.tool()
    def compare(before_id: str, after_id: str = "baseline") -> dict:
        """Compare two measurement ids (before and after a fix), or one
        measurement with the baseline file (after_id="baseline")."""
        return run(bench.compare, before_id, after_id)

    return server


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="django-dev-insights-mcp",
        description="MCP server (stdio) with the queries measured by "
        "django-dev-insights.",
    )
    parser.add_argument("--project-root", default=os.getcwd())
    parser.add_argument(
        "--log-file",
        default=os.environ.get("DEV_INSIGHTS_LOG_FILE"),
        help="the JSON Lines request log (DEV_INSIGHTS_LOG_FILE in settings)",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help=f"default {DEFAULT_DATA_DIR}; measurements go to "
        f"<data-dir>/{MEASUREMENTS_DIR}",
    )
    parser.add_argument("--python", default=None, help="Python that runs pytest")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    parser.add_argument(
        "--keep",
        type=int,
        default=DEFAULT_KEEP,
        help=f"measurements kept on disk, oldest first out (default {DEFAULT_KEEP})",
    )
    parser.add_argument(
        "--pytest-arg",
        action="append",
        default=[],
        help="extra pytest argument, repeatable "
        "(e.g. --pytest-arg=-p --pytest-arg=no:randomly)",
    )
    args = parser.parse_args(argv)
    try:
        bench = Workbench(
            args.project_root,
            log_file=args.log_file,
            data_dir=args.data_dir,
            python=args.python,
            timeout=args.timeout,
            pytest_args=args.pytest_arg,
            keep=args.keep,
        )
    except ToolError as exc:
        parser.error(str(exc))
    build_server(bench).run("stdio")


if __name__ == "__main__":  # pragma: no cover
    main()
