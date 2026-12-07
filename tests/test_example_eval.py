"""The example project's planted N+1s and the agent evaluation harness.

No model runs here: --dry-run uses a scripted agent, and --live is exercised
against a fake OpenAI-compatible server on localhost that replays scripted
replies (with llama-server's ``timings``)."""

import importlib.util
import json
import os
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
    expected = {
        "fk": ("book.author.name", 7, 6),
        "m2m": ("book.tags.all()", 7, 6),
        "reverse_fk": ("a.book_set.all()", 4, 3),
        # from the template: the origin is the render() line of the view
        "template": ("return render(", 7, 6),
    }
    for task in harness.TASKS:
        box = harness.Sandbox(str(tmp_path), task["id"], [])
        result = box.bench.measure(task["nodeid"])
        (request,) = result["requests"]
        text, queries, similar = expected[task["id"]]
        assert request["view"] == task["view"]
        assert request["metrics"]["queries"] == queries, task["id"]
        assert request["metrics"]["similar_queries"] == similar, task["id"]
        assert request["baseline"]["status"] == "same"  # the committed baseline
        assert request["similar"][0]["where"] == "shop/views.py:%d" % _line(
            "shop/views.py", text
        )


def test_dry_run_fixes_every_task(harness, env, tmp_path):
    out = tmp_path / "results.json"
    summary = harness.main(["--dry-run", "--workdir", str(tmp_path), "--out", str(out)])
    assert summary["mode"] == "dry-run"
    assert json.loads(out.read_text("utf-8"))["totals"] == summary["totals"]
    totals = summary["totals"]
    assert totals["tasks"] == totals["fixed"] == totals["tests_green"] == 4
    assert totals["right_tools"] == 4
    assert totals["tool_calls"] == totals["tool_calls_valid"] == 20
    by_task = {r["task"]: r for r in summary["tasks"]}
    assert (by_task["fk"]["queries_before"], by_task["fk"]["queries_after"]) == (7, 1)
    assert by_task["m2m"]["similar_after"] == 0


class _FakeLlamaServer:
    """Replays scripted chat replies, like llama-server would send them."""

    def __init__(self, harness, task):
        scripted = harness.ScriptedModel(task)
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append(body)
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
                data = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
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
    assert result["speed"]["prompt_tok_s"] == 2000.0  # 100 tokens / 0.05 s
    assert result["speed"]["generation_tok_s"] == 50.0  # 20 tokens / 0.4 s
    request = fake.requests[0]
    assert request["model"] == "test-model"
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
