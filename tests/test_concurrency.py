"""The middleware under concurrent requests (runserver is threaded by
default): every request gets its own collectors, so queries, template
renders and connection reopens are counted per request. Real threads and
real SQLite connections, in a separate process (tests/_concurrent_requests.py).
"""

import json
import os
import subprocess
import sys

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SCRIPT = os.path.join(os.path.dirname(__file__), "_concurrent_requests.py")


def _run(tmp_path, scenario):
    env = dict(os.environ)
    env["PYTHONPATH"] = ROOT + os.pathsep + env.get("PYTHONPATH", "")
    env.pop("DJANGO_SETTINGS_MODULE", None)
    out = subprocess.run(
        [sys.executable, SCRIPT, str(tmp_path / "db.sqlite3"), scenario],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(tmp_path),
        timeout=120,
    )
    assert out.returncode == 0, out.stderr
    # the middleware prints its report too: the JSON is the last line
    return json.loads(out.stdout.strip().splitlines()[-1])


def _expected(reopen):
    return {
        "queries": 2 if reopen else 1,
        "templates": 0,
        "reopens": ["default"] if reopen else [],
    }


@pytest.mark.parametrize("reopens", ["a", "b", "none"])
def test_two_overlapping_requests_get_their_own_results(tmp_path, reopens):
    # A and B both started, A finishes first, then B
    result = _run(tmp_path, f"overlapping-{reopens}")
    assert result == {
        "/a/": _expected(reopens == "a"),
        "/b/": _expected(reopens == "b"),
    }


def test_concurrent_requests_are_counted_per_request(tmp_path):
    n = 20
    result = _run(tmp_path, "many")
    assert len(result) == n
    for i in range(n):
        reopens = i % 2 == 1
        assert result[f"/r{i}/"] == {
            "queries": i + 1 + (1 if reopens else 0),
            "templates": i % 4,
            "reopens": ["default"] if reopens else [],
        }, i
    assert sum(1 for r in result.values() if r["reopens"]) == n // 2
