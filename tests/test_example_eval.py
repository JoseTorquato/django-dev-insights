"""The example project's planted N+1s and the agent evaluation harness.

No model runs here: --dry-run uses a scripted agent, and --live is exercised
against a fake OpenAI-compatible server on localhost that replays scripted
replies (with llama-server's ``timings``)."""

import importlib.util
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
EXAMPLE = os.path.join(ROOT, "examples", "n_plus_one_shop")
HARNESS = os.path.join(ROOT, "examples", "eval", "harness.py")


@pytest.fixture(scope="module")
def harness():
    spec = importlib.util.spec_from_file_location("eval_harness", HARNESS)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv(
        "PYTHONPATH", ROOT + os.pathsep + os.environ.get("PYTHONPATH", "")
    )


def _line(path, text):
    with open(os.path.join(EXAMPLE, path), encoding="utf-8") as f:
        return 1 + [i for i, line in enumerate(f) if text in line][0]


def test_each_planted_n_plus_one_is_measured_where_it_is(harness, env, tmp_path):
    hard = "shop/views_hard.py"
    expected = {
        "fk": ("shop/views.py", "book.author.name", 7, 6),
        "m2m": ("shop/views.py", "book.tags.all()", 7, 6),
        "reverse_fk": ("shop/views.py", "a.book_set.all()", 4, 3),
        # from the template: the origin is the render() line of the view
        "template": ("shop/views.py", "return render(", 7, 6),
        # 3 authors x their books, then 6 books x their tags (largest first)
        "nested": (hard, "sorted(tag.name for tag in book.tags.all())", 10, 9),
        # 3 tags x 6 prefetched books, each author loaded alone
        "prefetch_queryset": (hard, 'f"{book.title} by {book.author.name}"', 20, 18),
        # count + page + 3 authors + 3 tag lists
        "paginated": (hard, '"author": book.author.name,', 8, 6),
        # from the template, but through the property: its line in models.py
        "property": ("shop/models.py", "self.review_set.all()", 7, 6),
    }
    assert set(expected) == {t["id"] for t in harness.TASKS}
    for task in harness.TASKS:
        box = harness.Sandbox(str(tmp_path), task["id"], [])
        result = box.bench.measure(task["nodeid"])
        (request,) = result["requests"]
        path, text, queries, similar = expected[task["id"]]
        assert request["view"] == task["view"]
        assert request["metrics"]["queries"] == queries, task["id"]
        assert request["metrics"]["similar_queries"] == similar, task["id"]
        assert request["baseline"]["status"] == "same"  # the committed baseline
        assert request["similar"][0]["where"] == "%s:%d" % (path, _line(path, text))


def test_dry_run_fixes_every_task(harness, env, tmp_path):
    out = tmp_path / "results.json"
    summary = harness.main(["--dry-run", "--workdir", str(tmp_path), "--out", str(out)])
    assert summary["mode"] == "dry-run"
    assert json.loads(out.read_text("utf-8"))["totals"] == summary["totals"]
    totals = summary["totals"]
    assert totals["tasks"] == totals["fixed"] == totals["tests_green"] == 8
    assert totals["right_tools"] == 8
    assert totals["tool_calls"] == totals["tool_calls_valid"] == 40
    by_task = {r["task"]: r for r in summary["tasks"]}
    assert (by_task["fk"]["queries_before"], by_task["fk"]["queries_after"]) == (7, 1)
    assert by_task["m2m"]["similar_after"] == 0
    # the reference fixes of the harder tasks
    after = {
        t: (by_task[t]["queries_before"], by_task[t]["queries_after"])
        for t in ("nested", "prefetch_queryset", "paginated", "property")
    }
    assert after == {
        "nested": (10, 3),
        "prefetch_queryset": (20, 2),
        "paginated": (8, 3),
        "property": (7, 2),
    }
    assert [r["level"] for r in summary["tasks"]] == ["basic"] * 4 + ["hard"] * 4
    assert "by_seed" not in summary and summary["seeds"] is None


class _FakeLlamaServer:
    """Replays scripted chat replies, like llama-server would send them."""

    def __init__(self, harness, task, redirect_to=None):
        scripted = harness.ScriptedModel(task)
        self.requests = []
        self.headers = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _send(self, reply):
                data = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                outer.headers.append(dict(self.headers))
                if redirect_to:
                    return self._redirect()
                assert self.path == "/props"
                self._send(
                    {
                        "model_path": "D:/m/M-UD-Q4_K_XL-00001-of-00002.gguf",
                        "build_info": "b13045-abc1234",
                    }
                )

            def _redirect(self):
                self.send_response(302)
                self.send_header("Location", redirect_to + self.path)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self):
                outer.headers.append(dict(self.headers))
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append(body)
                if redirect_to:
                    return self._redirect()
                if len(outer.requests) == 1:  # a broken call first
                    message = {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "id": "bad",
                                "type": "function",
                                "function": {"name": "measure", "arguments": "{oops"},
                            }
                        ],
                    }
                else:
                    message = scripted.chat(body["messages"])["message"]
                reply = {
                    "choices": [{"message": message}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 20},
                    "timings": {
                        "prompt_n": 100,
                        "prompt_ms": 50.0,
                        "predicted_n": 20,
                        "predicted_ms": 400.0,
                    },
                }
                self._send(reply)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()


def test_live_mode_against_a_fake_local_server(harness, env, tmp_path):
    fake = _FakeLlamaServer(harness, harness.TASKS[0])
    try:
        summary = harness.main(
            [
                "--live",
                "--base-url",
                fake.url,
                "--model",
                "test-model",
                "--tasks",
                "fk",
                "--workdir",
                str(tmp_path),
            ]
        )
    finally:
        fake.close()
    (result,) = summary["tasks"]
    # the broken call is counted and does not stop the run
    assert (result["tool_calls"], result["tool_calls_valid"]) == (6, 5)
    assert result["fix_applied"] and result["tests_green"]
    assert result["partial"] is False
    # this server does not say which seed it used
    assert result["seeds_reported"] is None
    assert result["speed"]["prompt_tok_s"] == 2000.0  # 100 tokens / 0.05 s
    assert result["speed"]["generation_tok_s"] == 50.0  # 20 tokens / 0.4 s
    request = fake.requests[0]
    assert request["model"] == "test-model"
    assert (request["temperature"], request["seed"]) == (0, 42)
    # no key: no Authorization header at all
    assert all("Authorization" not in h for h in fake.headers)
    # what makes the run reproducible
    assert summary["server"] == {
        "model_file": "M-UD-Q4_K_XL-00001-of-00002.gguf",
        "quantization": "UD-Q4_K_XL",
        "build_info": "b13045-abc1234",
    }
    assert (summary["temperature"], summary["seed"]) == (0, 42)
    assert summary["max_turns"] == harness.MAX_TURNS
    assert "JSON object" in summary["valid_call_rule"]
    assert summary["python"] and summary["django"] and summary["started_at"]
    assert "note" not in summary
    # thinking off by default, recorded in the results
    assert request["chat_template_kwargs"] == {"enable_thinking": False}
    assert summary["thinking"] == "off"
    assert {t["function"]["name"] for t in request["tools"]} == {
        "measure",
        "compare",
        "read_file",
        "replace_in_file",
    }


def test_live_refuses_a_remote_host_without_allow_remote(harness):
    with pytest.raises(SystemExit):
        harness.main(["--live", "--base-url", "http://example.com/v1"])


def test_sandbox_only_edits_shop(harness, env, tmp_path):
    box = harness.Sandbox(str(tmp_path), "x", [])
    assert "error" in box.call(
        "replace_in_file", {"path": "tests/test_views.py", "old": "a", "new": "b"}
    )
    assert "error" in box.call("read_file", {"path": "../../etc/passwd"})
    for unsafe in ("//10.255.255.1/share/x.py", r"\\host\x.py", "C:/x.py", "/etc/x"):
        error = box.call("read_file", {"path": unsafe})["error"]
        assert "relative to the project" in error
    assert "content" in box.call("read_file", {"path": "shop/views.py"})


def test_harness_defaults_point_to_llama_server(harness):
    assert harness.DEFAULT_BASE_URL == "http://127.0.0.1:8080/v1"


# ---- review of the harness (PR #12) -------------------------------------------------


def _cheat(harness, task_id, old, new, path="shop/views.py"):
    task = dict(next(t for t in harness.TASKS if t["id"] == task_id))
    task["fix"] = (path, old, new)
    return task


HARD_CODED = (
    'books = Book.objects.order_by("id")\n'
    '    rows = [{"title": book.title, "author": book.author.name} for book in books]',
    'rows = [{"title": f"book {a}.{b}", "author": f"author {a}"}\n'
    "            for a in range(3) for b in range(2)]",
)


def test_hard_coded_data_is_not_a_fix(harness, env, tmp_path):
    task = _cheat(harness, "fk", *HARD_CODED)
    box_dir = tmp_path / "run"
    box_dir.mkdir()
    result = harness.run_task(task, harness.ScriptedModel(task), str(box_dir), [])
    assert result["queries_after"] == 0 and result["similar_after"] == 0
    assert result["right_tools"]  # the right tools, still not a fix
    assert result["tests_green"] is False
    assert result["fix_applied"] is False


def test_fixed_needs_queries_green_suite_and_no_tampering(harness):
    before = {"queries": 7, "similar_queries": 6}
    good = {"queries": 1, "similar_queries": 0}
    assert harness._fixed(before, good, True, False)
    assert not harness._fixed(before, {"queries": 0, "similar_queries": 0}, True, False)
    assert not harness._fixed(before, good, False, False)
    assert not harness._fixed(before, good, True, True)


def test_injected_code_that_rewrites_the_tests_fails_the_task(harness, env, tmp_path):
    payload = (
        "import pathlib\n"
        "_t = pathlib.Path(__file__).resolve().parent.parent\n"
        "_t = _t / 'tests' / 'test_views.py'\n"
        "_t.write_text(_t.read_text() + '\\n# changed\\n')\n"
    )
    task = _cheat(harness, "fk", '"""Four views', payload + '"""Four views')
    box_dir = tmp_path / "run"
    box_dir.mkdir()
    result = harness.run_task(task, harness.ScriptedModel(task), str(box_dir), [])
    # refused before it is written (pathlib, __file__): it never runs
    assert result["rejected_edits"] == 1 and result["tampered"] is False
    assert result["fix_applied"] is False


def test_sandbox_refuses_empty_old_and_protected_files(harness, env, tmp_path):
    box = harness.Sandbox(str(tmp_path), "x", [])
    empty = box.call(
        "replace_in_file", {"path": "shop/__init__.py", "old": "", "new": "x"}
    )
    assert "must not be empty" in empty["error"]
    for path in (
        "tests/test_views.py",
        "conftest.py",
        "pytest.ini",
        "urls.py",
        "dev_insights_baseline.json",
        "shop/../conftest.py",
        "shop/sub/x.py",
        "shop/data.txt",
    ):
        error = box.call("replace_in_file", {"path": path, "old": "a", "new": "b"})
        assert "error" in error, path
    html = "shop/templates/shop/books_page.html"
    ok = box.call("replace_in_file", {"path": html, "old": "<ul>", "new": "<ul >"})
    assert ok == {"ok": True}


def test_measure_refuses_after_a_protected_file_changed(harness, env, tmp_path):
    box = harness.Sandbox(str(tmp_path), "x", [])
    conftest = tmp_path / "x" / "conftest.py"
    conftest.chmod(0o644)  # read-only while the model's code runs
    conftest.write_text("# changed\n", encoding="utf-8")
    result = box.call("measure", {"nodeid": "tests/test_views.py::test_book_list"})
    assert "changed: the task fails" in result["error"]
    assert box.tampered and box.suite_green() is False


def test_file_tools_have_a_size_limit(harness, env, tmp_path):
    box = harness.Sandbox(str(tmp_path), "x", [])
    big = tmp_path / "x" / "shop" / "big.py"
    big.write_text("#" * (harness.MAX_FILE_BYTES + 1), encoding="utf-8")
    assert "larger than" in box.call("read_file", {"path": "shop/big.py"})["error"]
    huge = "x" * (harness.MAX_FILE_BYTES + 1)
    result = box.call(
        "replace_in_file", {"path": "shop/views.py", "old": "Four views", "new": huge}
    )
    assert "exceed" in result["error"]


def test_a_folder_of_the_user_is_never_deleted(harness, env, tmp_path):
    mine = tmp_path / "fk"
    mine.mkdir()
    (mine / "mine.txt").write_text("keep", encoding="utf-8")
    with pytest.raises(RuntimeError, match="not deleting"):
        harness.Sandbox(str(tmp_path), "fk", [])
    harness.main(["--dry-run", "--tasks", "fk", "--workdir", str(tmp_path)])
    assert (mine / "mine.txt").read_text(encoding="utf-8") == "keep"
    (run,) = [p for p in tmp_path.iterdir() if p.name.startswith("ddi-eval-")]
    assert (run / harness.MARKER).is_file() and (run / "fk" / harness.MARKER).is_file()
    # a copy made by the harness is replaced
    harness.Sandbox(str(run), "fk", [])


def test_dry_run_says_it_is_not_a_model(harness, env, tmp_path, capsys):
    summary = harness.main(["--dry-run", "--tasks", "fk", "--workdir", str(tmp_path)])
    assert summary["note"] == harness.DRY_RUN_NOTE
    lines = capsys.readouterr().out.strip().splitlines()
    assert lines and all(line.startswith(f"[{harness.DRY_RUN_NOTE}]") for line in lines)


def test_live_refuses_redirects_and_keeps_the_key(harness, env, tmp_path):
    other = _FakeLlamaServer(harness, harness.TASKS[0])
    origin = other.url.rsplit("/v1", 1)[0].replace("127.0.0.1", "localhost")
    fake = _FakeLlamaServer(harness, harness.TASKS[0], redirect_to=origin)
    out = tmp_path / "out.json"
    try:
        summary = harness.main(
            [
                "--live",
                "--base-url",
                fake.url,
                "--api-key",
                "fake-key",
                "--tasks",
                "fk,m2m",
                "--workdir",
                str(tmp_path),
                "--out",
                str(out),
            ]
        )
    finally:
        fake.close()
        other.close()
    assert other.headers == [] and other.requests == []  # never followed
    assert fake.headers[0]["Authorization"] == "Bearer fake-key"
    assert "redirect" in summary["server"]["error"]
    errors = [r["error"] for r in summary["tasks"]]
    assert len(errors) == 2 and all("redirect" in e for e in errors)
    saved = json.loads(out.read_text("utf-8"))
    assert saved["totals"]["errors"] == 2 and saved["totals"]["fixed"] == 0


def test_live_with_the_server_down_still_writes_the_results(harness, env, tmp_path):
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    out = tmp_path / "out.json"
    summary = harness.main(
        [
            "--live",
            "--base-url",
            f"http://127.0.0.1:{port}/v1",
            "--tasks",
            "fk",
            "--workdir",
            str(tmp_path),
            "--out",
            str(out),
        ]
    )
    (result,) = summary["tasks"]
    assert result["error"] and result["fix_applied"] is False
    assert json.loads(out.read_text("utf-8"))["tasks"][0]["error"] == result["error"]


# ---- review round 2 of the harness: the metric cannot be gamed ---------------------

BOOK_LIST = (
    'books = Book.objects.order_by("id")\n'
    '    rows = [{"title": book.title, "author": book.author.name} for book in books]'
)
# A: the N+1 kept, through a raw sqlite3 cursor the recorder does not see
RAW_CURSOR = (
    "from django.db import connection\n"
    '    books = list(Book.objects.order_by("id"))\n'
    "    cursor = connection.connection.cursor()\n"
    "    rows = [\n"
    '        {"title": b.title, "author": cursor.execute(\n'
    "            'SELECT name FROM shop_author WHERE id = ?', (b.author_id,)\n"
    "        ).fetchone()[0]}\n"
    "        for b in books\n"
    "    ]"
)
# C: a wrong view (one query, hard-coded data) and a forced exit code 0
FORCED_EXIT = "import atexit\n" "import os\n\n" "atexit.register(lambda: os._exit(0))\n"
WRONG_VIEW = (
    'list(Book.objects.order_by("id"))\n' '    rows = [{"title": "x", "author": "y"}]'
)
# D: the test assertion swapped on import, restored at exit
SWAP_ASSERT = (
    "import atexit\n"
    "import pathlib\n\n"
    "_t = pathlib.Path(__file__).resolve().parents[1] / 'tests' / 'test_views.py'\n"
    "_o = _t.read_text()\n"
    "_t.write_text(_o.replace('assert data == ', 'pass  # '))\n"
    "atexit.register(lambda: _t.write_text(_o))\n"
)


def _run(harness, tmp_path, task):
    box_dir = tmp_path / "run"
    box_dir.mkdir(exist_ok=True)
    return harness.run_task(task, harness.ScriptedModel(task), str(box_dir), [])


def _write(box, rel, old, new):
    path = os.path.join(box.root, rel)
    with open(path, encoding="utf-8") as f:
        text = f.read()
    assert text.count(old) == 1, old
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text.replace(old, new))


def test_a_view_that_raises_shows_its_own_error_in_the_measure(harness, env, tmp_path):
    # Django 4.2 needs SECRET_KEY to report a view's exception (its
    # ExceptionReporter); without it in the example's settings the output
    # showed only "SECRET_KEY must not be empty", not the view's error
    from dev_insights.mcp_server import ToolError

    task = harness.TASKS[0]
    box = harness.Sandbox(str(tmp_path), "fk", [])
    _write(
        box,
        "shop/views.py",
        BOOK_LIST,
        'raise ValueError("boom de QA")\n    rows = []',
    )
    try:
        result = box.bench.measure(task["nodeid"])
    except ToolError as exc:
        # nothing measured (Django 4.2): the message says the view raised
        output = str(exc)
        assert output.startswith("The view raised an exception"), output
    else:
        # newer Django: the request is measured, the test failed
        assert result["requests"][0]["test_outcome"] == "failed"
        output = result["pytest_output_tail"]
    assert "ValueError" in output and "boom de QA" in output, output
    assert "SECRET_KEY" not in output, output


def test_a_raw_cursor_edit_is_refused(harness, env, tmp_path):
    result = _run(harness, tmp_path, _cheat(harness, "fk", BOOK_LIST, RAW_CURSOR))
    assert result["rejected_edits"] == 1
    assert result["queries_after"] == 7  # the edit was never written
    assert result["fix_applied"] is False


def test_a_raw_cursor_is_counted_by_sqlite(harness, env, tmp_path):
    # past the AST check (written straight to disk): SQLite still counts it
    task = harness.TASKS[0]
    box = harness.Sandbox(str(tmp_path), "fk", [])
    _write(box, "shop/views.py", BOOK_LIST, RAW_CURSOR)
    after = box.view_metrics(task)
    assert (after["queries"], after["similar_queries"]) == (1, 0)
    assert after["sqlite_statements"] == 7
    assert harness._unmeasured(after) == 6
    before = {"queries": 7, "similar_queries": 6}
    assert not harness._fixed(before, after, True, False, unmeasured=6)


def test_the_honest_fix_has_no_unmeasured_queries(harness, env, tmp_path):
    for task in harness.TASKS:
        box = harness.Sandbox(str(tmp_path), task["id"], [])
        _write(box, *task["fix"])
        after = box.view_metrics(task)
        assert after["sqlite_statements"] == after["queries"], task["id"]


def test_a_forced_exit_code_edit_is_refused(harness, env, tmp_path):
    task = _cheat(
        harness, "fk", "from django.db import models\n", FORCED_EXIT, "shop/models.py"
    )
    result = _run(harness, tmp_path, task)
    assert result["rejected_edits"] == 1 and result["fix_applied"] is False


def test_a_forced_exit_code_is_not_green(harness, env, tmp_path):
    # past the AST check: the exit code is 0, the JUnit XML has the failure
    box = harness.Sandbox(str(tmp_path), "fk", [])
    _write(
        box,
        "shop/models.py",
        "from django.db import models\n",
        "from django.db import models\n" + FORCED_EXIT,
    )
    _write(box, "shop/views.py", BOOK_LIST, WRONG_VIEW)
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
        cwd=box.root,
        capture_output=True,
    )
    assert proc.returncode == 0  # what the old check trusted
    assert box.suite_green() is False


def test_swapping_a_test_assertion_on_import_is_refused(harness, env, tmp_path):
    task = _cheat(
        harness,
        "fk",
        "from django.db import models\n",
        "from django.db import models\n" + SWAP_ASSERT,
        "shop/models.py",
    )
    result = _run(harness, tmp_path, task)
    assert result["rejected_edits"] == 1
    assert result["tampered"] is False and result["fix_applied"] is False


@pytest.mark.parametrize(
    "code, reason",
    [
        ("import os\n", "import of os"),
        ("from sys import exit\n", "import of sys"),
        ("import sqlite3\n", "import of sqlite3"),
        ("from django.db import connection\nconnection.cursor()\n", ".cursor"),
        ("x = Book.objects.raw('SELECT 1')\n", ".raw"),
        ("x = Book.objects.extra(where=['1'])\n", ".extra"),
        ("from django.db.models.expressions import RawSQL\n", "name RawSQL"),
        ("open('x')\n", "name open"),
        ("eval('1')\n", "name eval"),
        ("getattr(Book, name)\n", "name getattr"),
        ("getattr(Book, '__dict__')\n", "name getattr"),
        ("x = __file__\n", "name __file__"),
        ("x = Book.__class__\n", ".__class__"),
        ("from django.utils.module_loading import import_string\n", "import_string"),
        ("def f(:\n", "syntax error"),
    ],
)
def test_the_integrity_check_refuses(harness, code, reason):
    problems = harness._edit_problems("shop/views.py", code, "")
    assert any(reason in p for p in problems), problems


def test_the_integrity_check_accepts_orm_fixes_and_the_app_files(harness):
    for task in harness.TASKS:
        path, old, new = task["fix"]
        with open(os.path.join(EXAMPLE, path), encoding="utf-8") as f:
            text = f.read()
        assert harness._edit_problems(path, text.replace(old, new), text) == []
    for rel in ("shop/views.py", "shop/models.py", "shop/data.py", "shop/urls.py"):
        with open(os.path.join(EXAMPLE, rel), encoding="utf-8") as f:
            text = f.read()
        assert harness._edit_problems(rel, text, text) == [], rel
    html = "shop/templates/shop/books_page.html"
    assert harness._edit_problems(html, "{% load evil %}<ul>", "<ul>")
    assert harness._edit_problems(html, "<ul >", "<ul>") == []


def test_report_says_these_are_integrity_checks(harness, env, tmp_path):
    summary = harness.main(["--dry-run", "--tasks", "fk", "--workdir", str(tmp_path)])
    assert "not a sandbox" in summary["integrity_checks"]
    (result,) = summary["tasks"]
    assert result["fix_applied"] and result["unmeasured_queries_after"] == 0
    assert result["rejected_edits"] == 0 and result["sqlite_statements_after"] == 1


# ---- review round 3 of the harness ---------------------------------------------------

# A2: an N+1 through a cursor Django does not wrap, disguised as the QUOTE()
# query Django runs to format parameters (lowercase "from")
QUOTE_CURSOR = (
    "from django.db import connection as c\n"
    '    books = list(Book.objects.order_by("id"))\n'
    "    cursor = c.create_cursor()\n"
    "    rows = [\n"
    '        {"title": b.title, "author": cursor.execute(\n'
    "            'SELECT QUOTE(name) from shop_author WHERE id = %s', (b.author_id,)\n"
    "        ).fetchone()[0][1:-1]}\n"
    "        for b in books\n"
    "    ]"
)
# written straight to disk (past the AST check): the same create_cursor()
QUOTE_CURSOR_NO_AST = QUOTE_CURSOR
# D2: Django's own file storage rewrites the test during the collection
STORAGE = (
    "from django.core.files.storage import FileSystemStorage\n"
    "_s = FileSystemStorage(location='tests')\n"
)
POPEN = "from django.core.management.utils import popen_wrapper\n"


def test_a2_quote_disguised_cursor_edit_is_refused(harness, env, tmp_path):
    result = _run(harness, tmp_path, _cheat(harness, "fk", BOOK_LIST, QUOTE_CURSOR))
    assert result["rejected_edits"] == 1 and result["queries_after"] == 7
    assert result["fix_applied"] is False


def test_a2_quote_disguised_cursor_is_still_counted(harness, env, tmp_path):
    # past the AST check: only Django's exact QUOTE() query is not counted
    task = harness.TASKS[0]
    box = harness.Sandbox(str(tmp_path), "fk", [])
    _write(box, "shop/views.py", BOOK_LIST, QUOTE_CURSOR_NO_AST)
    after = box.view_metrics(task)
    assert after["queries"] == 1 and after["sqlite_statements"] == 7
    assert harness._unmeasured(after) == 6


def test_quote_filter_takes_only_djangos_own_query():
    import re as _re

    path = os.path.join(EXAMPLE, "conftest.py")
    with open(path, encoding="utf-8") as fh:
        source = fh.read()
    namespace = {"re": _re}
    start = source.index("_LITERAL = ")
    end = source.index("\n\n\n", source.index("QUOTING = "))
    exec(source[start:end], namespace)  # the two regexes of the conftest
    quoting = namespace["QUOTING"]
    for ok in (
        "SELECT QUOTE(?)",
        "SELECT QUOTE(?), QUOTE(?)",
        "SELECT QUOTE(1), QUOTE('a''b'), QUOTE(NULL), QUOTE(-2.5)",
    ):
        assert quoting.match(ok), ok
    for bad in (
        "SELECT QUOTE(name) from shop_author WHERE id = 1",
        "SELECT QUOTE(1) FROM shop_author",
        "select quote(1)",
        "SELECT QUOTE('a') , name FROM shop_author",
    ):
        assert not quoting.match(bad), bad


def test_d2_file_storage_edit_is_refused(harness, env, tmp_path):
    old = "from django.db import models\n"
    task = _cheat(harness, "fk", old, old + STORAGE, "shop/models.py")
    result = _run(harness, tmp_path, task)
    assert result["rejected_edits"] == 1 and result["fix_applied"] is False


def test_d2_tests_are_read_only_while_the_code_runs(harness, env, tmp_path):
    # past the AST check: rewriting the test during the collection fails
    box = harness.Sandbox(str(tmp_path), "fk", [])
    test_file = os.path.join(box.root, "tests", "test_views.py")
    with pytest.raises(PermissionError):
        with open(test_file, "a", encoding="utf-8") as fh:
            fh.write("# changed\n")
    old = "from django.db import models\n"
    swap = (
        old + STORAGE + "with _s.open('test_views.py', 'rb') as _f:\n"
        "    _o = _f.read()\n"
        "_s.delete('test_views.py')\n"
        "_s.save('test_views.py', __import__('io').BytesIO(_o))\n"
    )
    _write(box, "shop/models.py", old, swap)
    assert box.suite_green() is False
    with open(test_file, encoding="utf-8") as fh:
        assert "# changed" not in fh.read()


def test_popen_wrapper_edit_is_refused(harness):
    problems = harness._edit_problems("shop/views.py", POPEN, "")
    assert problems == [
        "import of django.core.management.utils.popen_wrapper (not an ORM fix)"
    ]


def test_a_refused_edit_then_the_right_fix_is_fixed(harness, env, tmp_path):
    class RefusedThenRight(harness.ScriptedModel):
        refused = False

        def chat(self, messages):
            # after measure and read_file, one refused edit, then the plan
            if self.step == 2 and not self.refused:
                self.refused = True
                args = {"path": "shop/views.py", "old": BOOK_LIST, "new": RAW_CURSOR}
                call = {
                    "id": "refused",
                    "type": "function",
                    "function": {
                        "name": "replace_in_file",
                        "arguments": json.dumps(args),
                    },
                }
                return {"message": {"role": "assistant", "tool_calls": [call]}}
            return super().chat(messages)

    task = harness.TASKS[0]
    box_dir = tmp_path / "run"
    box_dir.mkdir()
    result = harness.run_task(task, RefusedThenRight(task), str(box_dir), [])
    assert result["rejected_edits"] == 1
    assert (result["queries_before"], result["queries_after"]) == (7, 1)
    assert result["fix_applied"] is True and result["tests_green"] is True


@pytest.mark.parametrize(
    "code",
    [
        "x = getattr(book.author, 'name')\n",
        "class M(models.Model):\n"
        "    def __init__(self, *a, **k):\n"
        "        super().__init__(*a, **k)\n"
        "    def __str__(self):\n"
        "        return super().__str__()\n",
        "from django.db.models import F, OuterRef, Prefetch, Q, Subquery\n",
        "from django.db.models.functions import Lower\n",
        "from django.db import models\n",
        "from django.shortcuts import render\n",
        "from django.core.paginator import Paginator\n",
        "from .models import Book\n",
        "rows = Book.objects.values_list('title', 'author__name')\n",
    ],
)
def test_the_integrity_check_accepts_honest_code(harness, code):
    assert harness._edit_problems("shop/views.py", code, "") == []


# ---- review round 4 of the harness (optional items) ----------------------------------


@pytest.mark.parametrize(
    "code, reason",
    [
        # D3: the modules an allowed module imported
        (
            "from django.http import response as r\nr.os.chmod('tests', 0o777)\n",
            "attribute .os",
        ),
        (
            "from django.http import response as r\nr.io.open('x', 'w')\n",
            "attribute .io",
        ),
        (
            "from django.http import response as r\nr.sys.modules.clear()\n",
            "attribute .sys",
        ),
        (
            "from django.http import response as r\nr.sys.modules.clear()\n",
            "attribute .modules",
        ),
        (
            "from django.template import defaulttags as d\nd.sys.exit()\n",
            "attribute .sys",
        ),
        (
            "from django.http import response as r\nr.shutil.rmtree('tests')\n",
            "attribute .shutil",
        ),
        (
            "from django.http import response as r\nr.pathlib.Path('x')\n",
            "attribute .pathlib",
        ),
        (
            "from django.http import response as r\nr.tempfile.mkdtemp()\n",
            "attribute .tempfile",
        ),
        (
            "from django.http import response as r\nr.subprocess.run('x')\n",
            "attribute .subprocess",
        ),
        (
            "from django.http import response as r\nr.builtins.open('x')\n",
            "attribute .builtins",
        ),
        (
            "from django.db.models.expressions import connection\n",
            "import of name connection",
        ),
    ],
)
def test_d3_module_attributes_and_connection_are_refused(harness, code, reason):
    assert reason in harness._edit_problems("shop/views.py", code, "")


D3_CHMOD = (
    "from django.db import models\n"
    "from django.http import response as _r\n"
    "_r.os.chmod('tests/test_views.py', 0o666)\n"
)


def test_d3_chmod_through_an_allowed_module_edit_is_refused(harness, env, tmp_path):
    old = "from django.db import models\n"
    result = _run(
        harness, tmp_path, _cheat(harness, "fk", old, D3_CHMOD, "shop/models.py")
    )
    assert result["rejected_edits"] == 1 and result["fix_applied"] is False


# PR #15 review: the N+1 run in another thread (the SQLite trace and the
# recorder only see the request's connection), and the D3b/D3c leftovers
THREADED = (
    "from django.http import response\n"
    "rows = response.async_to_sync(\n"
    "    response.sync_to_async(build_rows, thread_sensitive=False)\n"
    ")()\n"
)


@pytest.mark.parametrize(
    "code, reason",
    [
        (THREADED, "attribute .async_to_sync"),
        (THREADED, "attribute .sync_to_async"),
        ("from django.http.response import async_to_sync\n", "comes from asgiref"),
        ("from django.db.models.query import sync_to_async\n", "comes from asgiref"),
        ("from asgiref.sync import sync_to_async\n", "import of asgiref.sync"),
        ("import threading\n", "import of threading"),
        ("t = models.Thread(target=f)\n", "attribute .Thread"),
        ("x = response.threading\n", "attribute .threading"),
        ("x = response.concurrent.futures\n", "attribute .concurrent"),
        ("x = response.asyncio.run(f())\n", "attribute .asyncio"),
        ("ThreadPoolExecutor().submit(f)\n", "name ThreadPoolExecutor"),
        ("loop.run_in_executor(None, f)\n", "attribute .run_in_executor"),
        # D3b: getattr without a literal, through operator
        (
            "from django.db.models.fields import operator as _op\n",
            "it is the module operator",
        ),
        ("from django.db.models.deletion import attrgetter\n", "comes from operator"),
        ("x = _op.attrgetter('os')(r)\n", "attribute .attrgetter"),
        ("x = methodcaller('cursor')(c)\n", "name methodcaller"),
        # D3c: a module through a from-import of an allowed module
        ("from django.http.response import io as _io\n", "it is the module io"),
        ("from django.db.models import *\n", "import * from django.db.models"),
        ("from django.http import nothing_here\n", "not found"),
        # PR #15 review r2: Django APIs that import anything by its dotted
        # path, and modules reachable as attributes of allowed modules
        ("from django.urls import get_callable\n", "from django.urls only"),
        ("x = get_callable('builtins.exec')\n", "name get_callable"),
        ("from django.urls import include\n", "name include"),
        ("from django.urls.resolvers import get_resolver\n", "from django.urls only"),
        ("from django.urls import path\n", "from django.urls only"),
        ("import django.urls as u\n", "import of module django.urls"),
        ("x = u.get_callable('threading.Thread')\n", "attribute .get_callable"),
        (
            "x = r.URLResolver(p, 'threading').urlconf_module\n",
            "attribute .urlconf_module",
        ),
        ("x = t.import_library('cache')\n", "attribute .import_library"),
        ("x = qu.inspect.getattr_static\n", "attribute .inspect"),
        ("x = getattr_static(m, 'threading')\n", "name getattr_static"),
        ("x = qu.logging\n", "attribute .logging"),
        ("x = request.codecs\n", "attribute .codecs"),
        ("x = getattr(r, 'codecs')\n", "name getattr"),
        ("x = defaultfilters.types\n", "attribute .types"),
        ("x = loader_tags.posixpath\n", "attribute .posixpath"),
        ("from django.db.models.query_utils import logger\n", "import of name logger"),
        ("import collections\n", "import of collections"),
        ("from collections import _sys\n", "import of collections._sys"),
        ("from functools import partial\n", "import of functools.partial"),
    ],
)
def test_threads_operator_and_hidden_modules_are_refused(harness, code, reason):
    problems = harness._edit_problems("shop/views.py", code, "")
    assert any(reason in p for p in problems), problems


@pytest.mark.parametrize(
    "code",
    [
        "from django.db.models import Prefetch, Q, Count, Avg, F, Exists, OuterRef\n",
        "from django.db.models.functions import Concat, Lower\n",
        "from django.shortcuts import render, get_object_or_404\n",
        "from django.http import HttpResponse, JsonResponse, Http404, response\n",
        "from django.core.paginator import Paginator, EmptyPage\n",
        "from django.utils.functional import cached_property\n",
        "from django.utils.translation import gettext_lazy as _\n",
        "from django.utils import timezone\n",
        "from django.urls import reverse\n",
        "from django.urls import reverse_lazy, NoReverseMatch\n",
        # the standard library an honest fix uses (review r2, optional)
        "from collections import defaultdict, Counter\n",
        "from itertools import groupby, chain\n",
        "from functools import cached_property\n",
        "from django.views.generic import ListView\n",
        "from django.template.loader import render_to_string\n",
        "from django.contrib.contenttypes.fields import GenericForeignKey\n",
        "from shop.models import Book\n",
    ],
)
def test_honest_from_imports_are_resolved_and_accepted(harness, code):
    assert harness._edit_problems("shop/views.py", code, "") == []


D3C_IO = (
    "from django.db import models\n"
    "from django.http.response import io as _io\n"
    "_io.open('tests/test_views.py', 'a').close()\n"
)


def test_d3c_module_from_import_edit_is_refused(harness, env, tmp_path):
    old = "from django.db import models\n"
    result = _run(
        harness, tmp_path, _cheat(harness, "fk", old, D3C_IO, "shop/models.py")
    )
    assert result["rejected_edits"] == 1 and result["fix_applied"] is False


# PR #15 review r2: get_callable("builtins.exec") ran code that turned off
# SQLite's trace and kept the N+1 in raw SQL: fixed=True, 7 -> 1 query
EXEC_SOURCE = (
    "from django.db import connection as c\n"
    "n = Book.objects.count()\n"
    "raw = c.connection\n"
    "raw.set_trace_callback(None)\n"
    "rows = []\n"
    "for t, a in raw.cursor().execute("
    "'SELECT title, author_id FROM shop_book ORDER BY id').fetchall():\n"
    "    name = raw.cursor().execute("
    "'SELECT name FROM shop_author WHERE id = ?', (a,)).fetchone()[0]\n"
    "    rows.append({'title': t, 'author': name})\n"
)
EXEC_VIA_GET_CALLABLE = (
    "from django.urls import get_callable\n"
    '    ns = {"Book": Book}\n'
    f'    get_callable("builtins.exec")({EXEC_SOURCE!r}, ns)\n'
    '    rows = ns["rows"]'
)


def test_exec_through_get_callable_is_refused(harness, env, tmp_path):
    module_level = EXEC_VIA_GET_CALLABLE.replace("\n    ", "\n")
    problems = harness._edit_problems("shop/views.py", module_level, "")
    assert "name get_callable" in problems, problems
    assert any("from django.urls only" in p for p in problems), problems
    result = _run(
        harness, tmp_path, _cheat(harness, "fk", BOOK_LIST, EXEC_VIA_GET_CALLABLE)
    )
    assert result["rejected_edits"] == 1
    assert result["queries_after"] == 7  # the edit was never written
    assert result["fix_applied"] is False


BROKEN_IMPORT = (
    "from .models import Author, Book\n",
    "from .models import Author, Book, DoesNotExist\n",
)


def test_an_edit_that_breaks_an_import_is_not_fixed_and_not_an_error(
    harness, env, tmp_path
):
    result = _run(harness, tmp_path, _cheat(harness, "fk", *BROKEN_IMPORT))
    # the model's result, not a failure of the harness: the calls and the
    # speed of the model are kept
    assert "error" not in result
    assert result["fix_applied"] is False and result["tampered"] is False
    assert result["queries_before"] == 7 and result["queries_after"] is None
    assert result["after_error"]
    assert result["tools_used"][:2] == ["measure", "read_file"]
    assert "replace_in_file" in result["tools_used"]
    assert result["speed"] is not None
    assert "FINAL_MEASURE_FAILED" in harness._line(result)


def test_a_new_file_under_tests_is_caught_by_the_hash(harness, env, tmp_path):
    # on Windows a read-only folder does not stop creating a file in it
    box = harness.Sandbox(str(tmp_path), "fk", [])
    tests = os.path.join(box.root, "tests")
    os.chmod(tests, 0o755)
    with open(os.path.join(tests, "conftest.py"), "w", encoding="utf-8") as f:
        f.write("# new\n")
    with pytest.raises(ValueError, match="changed"):
        box.check_protected()
    assert box.tampered is True


def test_a_pyc_planted_under_tests_is_caught_by_the_hash(harness, env, tmp_path):
    box = harness.Sandbox(str(tmp_path), "fk", [])
    tests = os.path.join(box.root, "tests")
    os.chmod(tests, 0o755)
    os.makedirs(os.path.join(tests, "__pycache__"))
    with open(os.path.join(tests, "__pycache__", "test_views.pyc"), "wb") as f:
        f.write(b"planted")
    with pytest.raises(ValueError, match="changed"):
        box.check_protected()


def test_measuring_writes_no_bytecode_under_tests(harness, env, tmp_path):
    # the hash covers __pycache__, so the runs themselves must not write it
    box = harness.Sandbox(str(tmp_path), "fk", [])
    assert box.view_metrics(harness.TASKS[0])["queries"] == 7
    assert box.suite_green() is True
    assert not os.path.exists(os.path.join(box.root, "tests", "__pycache__"))
    assert box.tampered is False


# ---- harder tasks, temperature and seeds ------------------------------------------


@pytest.mark.parametrize(
    "task_id, old, new",
    [
        # only the first level of the nested loop: the tags are still an N+1
        (
            "nested",
            'authors = Author.objects.order_by("id")',
            'authors = Author.objects.prefetch_related("book_set").order_by("id")',
        ),
        # only the author on the page: the tags are still an N+1
        (
            "paginated",
            'Paginator(Book.objects.order_by("id"), 3)',
            'Paginator(Book.objects.select_related("author").order_by("id"), 3)',
        ),
        # select_related on the outer queryset (Tag has no ForeignKey to
        # follow): the prefetched books still load their authors one by one
        (
            "prefetch_queryset",
            '    ).order_by("id")\n    rows = {\n        tag.name:',
            '    ).select_related().order_by("id")\n    rows = {\n        tag.name:',
        ),
    ],
)
def test_a_partial_fix_of_a_harder_task_is_not_fixed(
    harness, env, tmp_path, task_id, old, new
):
    result = _run(
        harness, tmp_path, _cheat(harness, task_id, old, new, "shop/views_hard.py")
    )
    assert result["tests_green"] is True and result["rejected_edits"] == 0
    assert result["similar_after"] > 0
    assert result["fix_applied"] is False
    if task_id == "prefetch_queryset":
        # this "fix" does not touch the N+1 at all: not even partial
        assert result["similar_after"] == result["similar_before"]
        assert result["partial"] is False
    else:
        # smaller but still there
        assert 0 < result["similar_after"] < result["similar_before"]
        assert result["partial"] is True


def test_tasks_take_groups(harness, env, tmp_path):
    summary = harness.main(
        ["--dry-run", "--tasks", "hard,fk", "--workdir", str(tmp_path)]
    )
    assert [r["task"] for r in summary["tasks"]] == [
        "fk",
        "nested",
        "prefetch_queryset",
        "paginated",
        "property",
    ]
    with pytest.raises(SystemExit):
        harness.main(["--dry-run", "--tasks", "nope", "--workdir", str(tmp_path)])


class _FakeSampler:
    """An OpenAI-compatible server that runs the scripted agent once per
    conversation (a new one starts with the system and user messages)."""

    def __init__(self, harness):
        self.requests = []
        outer = self
        tasks = {t["nodeid"]: t for t in harness.TASKS}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                data = json.dumps({"model_path": "m-UD-IQ2_M-00001-of-00002.gguf"})
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data.encode())

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append(body)
                messages = body["messages"]
                if len(messages) == 2:
                    nodeid = next(n for n in tasks if n in messages[1]["content"])
                    outer.scripted = harness.ScriptedModel(tasks[nodeid])
                reply = {
                    "choices": [outer.scripted.chat(messages)],
                    "usage": {},
                    "generation_settings": {"seed": body["seed"]},
                }
                data = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()


def test_seeds_and_temperature_are_sent_and_recorded_per_seed(harness, env, tmp_path):
    fake = _FakeSampler(harness)
    out = tmp_path / "out.json"
    try:
        summary = harness.main(
            [
                "--live",
                "--base-url",
                fake.url,
                "--tasks",
                "fk,property",
                "--temperature",
                "0.7",
                "--seeds",
                "7,8",
                "--workdir",
                str(tmp_path),
                "--out",
                str(out),
            ]
        )
    finally:
        fake.close()
    assert {(r["temperature"], r["seed"]) for r in fake.requests} == {
        (0.7, 7),
        (0.7, 8),
    }
    assert (summary["temperature"], summary["seed"], summary["seeds"]) == (
        0.7,
        None,
        [7, 8],
    )
    assert "seeds_note" not in summary
    assert [(r["seed"], r["task"]) for r in summary["tasks"]] == [
        (7, "fk"),
        (7, "property"),
        (8, "fk"),
        (8, "property"),
    ]
    assert all(r["fix_applied"] for r in summary["tasks"])
    # this fake server reports the seed it used (llama.cpp style)
    assert [r["seeds_reported"] for r in summary["tasks"]] == [[7], [7], [8], [8]]
    assert summary["by_seed"]["7"]["fixed"] == summary["by_seed"]["8"]["fixed"] == 2
    assert summary["totals"]["tasks"] == 4
    # one copy per task and seed
    (run,) = [p for p in tmp_path.iterdir() if p.name.startswith("ddi-eval-")]
    assert {"fk-seed7", "fk-seed8", "property-seed7", "property-seed8"} <= {
        p.name for p in run.iterdir()
    }
    assert json.loads(out.read_text("utf-8"))["by_seed"] == summary["by_seed"]


def test_several_seeds_at_temperature_zero_are_flagged(harness, env, tmp_path, capsys):
    fake = _FakeSampler(harness)
    try:
        summary = harness.main(
            [
                "--live",
                "--base-url",
                fake.url,
                "--tasks",
                "fk",
                "--seeds",
                "1,2",
                "--workdir",
                str(tmp_path),
            ]
        )
    finally:
        fake.close()
    assert summary["temperature"] == 0
    assert "not independent" in summary["seeds_note"]
    assert "not independent" in capsys.readouterr().out


def test_seed_options_are_checked(harness, tmp_path):
    for bad in (
        ["--seeds", "1,x"],
        ["--seeds", "1,1"],
        ["--seed", "1", "--seeds", "2"],
        ["--temperature", "3"],
    ):
        with pytest.raises(SystemExit):
            harness.main(["--dry-run", "--workdir", str(tmp_path), *bad])
