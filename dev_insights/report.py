"""Machine-readable measurements: the pytest JSON report and the request log.

Both are meant for tools (a CI step, an editor, an MCP server for coding
agents) that need the *measured* queries, not a guess from reading the code:

- ``pytest --dev-insights-report=report.json`` writes one report per run,
  with every request of every test that uses the ``dev_insights`` marker or
  fixture (see ``dev_insights.pytest_plugin``);
- ``DEV_INSIGHTS_LOG_FILE`` (a Django setting, off by default) makes the
  middleware append one JSON line per request served by the dev server
  (see ``RequestLog``).

Both files hold SQL with its parameters, which may contain personal data.
They are written only when asked for, only to a local path, and never sent
anywhere.
"""

import json
import os
import threading
from collections import OrderedDict
from datetime import datetime, timezone

REPORT_VERSION = 1
LOG_VERSION = 1
DEFAULT_LOG_MAX_BYTES = 5 * 1024 * 1024
BASELINE_METRICS = ("queries", "similar_queries", "templates")


def where(origin):
    """``path/to/file.py:12`` (always with ``/``), or None."""
    if not origin:
        return None
    return f"{str(origin['file']).replace(chr(92), '/')}:{origin['line']}"


def _with_where(item):
    item = dict(item)
    item.pop("traceback", None)
    item["where"] = where(item.get("origin"))
    return item


def query_groups(entries):
    """Every executed query, grouped by signature (most executed first).

    Each group: ``signature``, ``count``, ``time_ms`` (sum), ``example`` (the
    first SQL as executed, parameters included), ``origin`` and ``where``
    (the project line that ran it first).
    """
    groups = OrderedDict()
    for entry in entries:
        group = groups.get(entry["signature"])
        if group is None:
            group = groups[entry["signature"]] = {
                "signature": entry["signature"],
                "count": 0,
                "time_ms": 0.0,
                "example": entry["sql"],
                "origin": None,
            }
        group["count"] += 1
        group["time_ms"] += entry["time_ms"]
        if group["origin"] is None and entry.get("origin"):
            group["origin"] = entry["origin"]
    result = []
    for group in groups.values():
        group["time_ms"] = round(group["time_ms"], 2)
        group["where"] = where(group["origin"])
        result.append(group)
    result.sort(key=lambda g: -g["count"])
    return result


def compare(values, baseline):
    """Compare measured values with a baseline entry (or None).

    ``status``: ``new`` (no baseline), ``worse`` (any metric above),
    ``better`` (some below, none above) or ``same``.
    """
    if baseline is None:
        return {"status": "new", "baseline": None, "changes": {}}
    changes = {}
    for key in BASELINE_METRICS:
        before, now = int(baseline.get(key, 0)), int(values.get(key, 0))
        if before != now:
            changes[key] = {"baseline": before, "now": now}
    if any(c["now"] > c["baseline"] for c in changes.values()):
        status = "worse"
    elif changes:
        status = "better"
    else:
        status = "same"
    return {
        "status": status,
        "baseline": {k: int(baseline.get(k, 0)) for k in BASELINE_METRICS},
        "changes": changes,
    }


def request_entry(view, metrics, templates, entries, baseline):
    """One measured request, as it appears in the pytest report."""
    values = {
        "queries": metrics["query_count"],
        "similar_queries": metrics["similar_query_count"],
        "templates": templates,
    }
    return {
        "view": view,
        "metrics": dict(
            values,
            slow_queries=metrics["slow_query_count"],
            duplicate_queries=metrics["duplicate_query_count"],
            db_time_ms=metrics["total_db_time_ms"],
        ),
        "comparison": compare(values, baseline),
        "similar": [_with_where(item) for item in metrics["similar_sqls"]],
        "slow": [_with_where(item) for item in metrics["slow_queries"]],
        "queries": query_groups(entries),
    }


def build_report(tests, baseline, baseline_path):
    """The whole report: per test (every request), then per view (worst)."""
    views = {}
    for test in tests:
        for request in test["requests"]:
            view = views.setdefault(
                request["view"],
                {"tests": [], "max": dict.fromkeys(BASELINE_METRICS, 0)},
            )
            if test["nodeid"] not in view["tests"]:
                view["tests"].append(test["nodeid"])
            for key in BASELINE_METRICS:
                view["max"][key] = max(view["max"][key], request["metrics"][key])
    for name, view in views.items():
        view["tests"].sort()  # with xdist, the order workers finish in varies
        view["comparison"] = compare(view["max"], baseline.get(name))
    return {
        "version": REPORT_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "baseline_file": baseline_path,
        "tests": sorted(tests, key=lambda t: t["nodeid"]),
        "views": dict(sorted(views.items())),
    }


def write_json(path, data):
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, indent=2, ensure_ascii=False, default=str)
        f.write("\n")
    os.replace(tmp, path)


class RequestLog:
    """Append-only JSON Lines file with a simple size-based rotation.

    When a line would make the file bigger than ``max_bytes``, the file is
    renamed to ``<path>.1`` (replacing the previous one) and a new file is
    started: at most about ``2 * max_bytes`` on disk. If the rename fails
    (on Windows, while another process has the file open), the line goes to
    the current file and the rotation is tried again on the next write.

    The lock is per process: meant for one writer, the dev server. Several
    processes (gunicorn workers) can race on the rotation.
    """

    def __init__(self, path, max_bytes=DEFAULT_LOG_MAX_BYTES):
        self.path = str(path)
        self.max_bytes = int(max_bytes)
        self._lock = threading.Lock()

    def write(self, record):
        line = json.dumps(record, ensure_ascii=False, default=str) + "\n"
        data = line.encode("utf-8")
        with self._lock:
            directory = os.path.dirname(os.path.abspath(self.path))
            os.makedirs(directory, exist_ok=True)
            try:
                size = os.path.getsize(self.path)
            except OSError:
                size = 0
            if size and size + len(data) > self.max_bytes:
                try:
                    os.replace(self.path, self.path + ".1")
                except OSError:
                    # Windows: another process has the file open (a reader,
                    # an editor, the MCP server) and the rename fails. Never
                    # lose the line: append to the current file and try to
                    # rotate again on the next write.
                    pass
            with open(self.path, "ab") as f:
                f.write(data)


def log_record(request, response, metrics):
    """The JSON line for one request served by the middleware."""
    view = None
    match = getattr(request, "resolver_match", None)
    if match is not None:
        view = match.view_name
    db = metrics.get("db_metrics") or {}
    record = {
        "version": LOG_VERSION,
        "time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "method": getattr(request, "method", None),
        "path": metrics.get("path"),
        "view": view,
        "status": getattr(response, "status_code", None),
        "total_time_ms": metrics.get("total_time_ms"),
        "queries": db.get("query_count", 0),
        "similar_queries": db.get("similar_query_count", 0),
        "slow_queries": db.get("slow_query_count", 0),
        "db_time_ms": db.get("total_db_time_ms", 0),
        "similar": [_with_where(i) for i in db.get("similar_sqls", [])],
        "slow": [_with_where(i) for i in db.get("slow_queries", [])],
    }
    template = metrics.get("template_metrics")
    if template:
        record["templates"] = template.get("template_count")
    return record
