"""Evaluate a coding agent on the planted N+1s of examples/n_plus_one_shop.

For each task (one planted N+1), a fresh copy of the example project is
made, and a model behind an **OpenAI-compatible chat API** (llama.cpp's
llama-server by default) gets these tools:

- ``measure(nodeid)`` and ``compare(before_id, after_id)``: the
  django-dev-insights MCP tools (same code, ``dev_insights.mcp_server``);
- ``read_file(path)`` and ``replace_in_file(path, old, new)``: limited to the
  copy, and only to ``shop/`` (tests, baseline and settings are read-only).

What is recorded per task:

- tool calls: total, valid (JSON arguments with the required strings, a
  known tool), and whether the right tools were used (``measure`` first,
  ``compare`` after an edit);
- the fix: queries and similar queries of the view before and after, measured
  by the harness itself at the end (not taken from the model);
- the example's whole test suite green at the end;
- speed: prompt and generation tokens per second, from llama-server's
  ``timings`` (or from ``usage`` and the wall time).

    # no model at all: a scripted agent drives the same loop (CI, smoke test)
    python examples/eval/harness.py --dry-run --workdir D:/motor/tmp/eval

    # a real model (run only with authorization: it uses the GPU)
    python examples/eval/harness.py --live --base-url http://127.0.0.1:8080/v1 \\
        --model qwen4-35b-a3b --workdir D:/motor/tmp/eval --out results.json

``--dry-run`` is the default and makes no network call. ``--live`` talks only
to ``--base-url``; a host other than localhost needs ``--allow-remote``.
"""

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
EXAMPLE = os.path.join(os.path.dirname(HERE), "n_plus_one_shop")
REPO = os.path.dirname(os.path.dirname(HERE))
DEFAULT_BASE_URL = "http://127.0.0.1:8080/v1"
DEFAULT_MODEL = "local-model"
MAX_TURNS = 16
EDITABLE = ("shop/",)

TASKS = [
    {
        "id": "fk",
        "kind": "ForeignKey",
        "view": "GET shop:book_list",
        "nodeid": "tests/test_views.py::test_book_list",
        "fix": (
            "shop/views.py",
            'books = Book.objects.order_by("id")\n'
            '    rows = [{"title": book.title, "author": book.author.name}',
            'books = Book.objects.select_related("author").order_by("id")\n'
            '    rows = [{"title": book.title, "author": book.author.name}',
        ),
    },
    {
        "id": "m2m",
        "kind": "ManyToMany",
        "view": "GET shop:book_tags",
        "nodeid": "tests/test_views.py::test_book_tags",
        "fix": (
            "shop/views.py",
            'books = Book.objects.order_by("id")\n'
            "    rows = {book.title: [tag.name for tag in book.tags.all()]",
            'books = Book.objects.prefetch_related("tags").order_by("id")\n'
            "    rows = {book.title: [tag.name for tag in book.tags.all()]",
        ),
    },
    {
        "id": "reverse_fk",
        "kind": "reverse ForeignKey",
        "view": "GET shop:author_books",
        "nodeid": "tests/test_views.py::test_author_books",
        "fix": (
            "shop/views.py",
            'authors = Author.objects.order_by("id")',
            'authors = Author.objects.prefetch_related("book_set").order_by("id")',
        ),
    },
    {
        "id": "template",
        "kind": "template",
        "view": "GET shop:books_page",
        "nodeid": "tests/test_views.py::test_books_page",
        "fix": (
            "shop/views.py",
            'books = Book.objects.order_by("id")\n    return render(',
            'books = Book.objects.select_related("author").order_by("id")\n'
            "    return render(",
        ),
    },
]

SYSTEM = (
    "You fix N+1 query problems in a Django project. Tools: measure(nodeid) "
    "runs one test and returns the queries it caused, with the file:line that "
    "ran each repeated query and sometimes a suggested fix; compare(before_id, "
    "after_id) compares two measurements; read_file(path) and "
    "replace_in_file(path, old, new) read and edit files under shop/. "
    "Work in this order: measure, read the code, fix it with "
    "select_related or prefetch_related, measure again, compare. Do not "
    "change the tests. Answer with a short summary when the N+1 is gone."
)

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "measure",
            "description": "Run one pytest test and return its measured queries.",
            "parameters": {
                "type": "object",
                "properties": {"nodeid": {"type": "string"}},
                "required": ["nodeid"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "compare",
            "description": "Compare two measurement ids (before, after).",
            "parameters": {
                "type": "object",
                "properties": {
                    "before_id": {"type": "string"},
                    "after_id": {"type": "string"},
                },
                "required": ["before_id", "after_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a file of the project (path relative to it).",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "replace_in_file",
            "description": "Replace the exact text `old` by `new` in a file "
            "under shop/ (old must appear exactly once).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old": {"type": "string"},
                    "new": {"type": "string"},
                },
                "required": ["path", "old", "new"],
            },
        },
    },
]
REQUIRED = {
    t["function"]["name"]: t["function"]["parameters"]["required"] for t in TOOLS
}


# ---- the project copy and its tools -------------------------------------------------


class Sandbox:
    """A fresh copy of the example project and the tools the model may use."""

    def __init__(self, workdir, task_id, pytest_args):
        from dev_insights.mcp_server import Workbench

        self.root = os.path.realpath(os.path.join(workdir, task_id))
        if os.path.exists(self.root):
            shutil.rmtree(self.root)
        shutil.copytree(
            EXAMPLE, self.root, ignore=shutil.ignore_patterns("__pycache__")
        )
        self.bench = Workbench(self.root, pytest_args=pytest_args, timeout=120)
        self.edits = 0

    def _path(self, path, write=False):
        path = str(path)
        # checked on the text first: resolving a UNC path (//host/share)
        # would open a network connection
        if (
            path.startswith(("\\", "/"))
            or (len(path) > 1 and path[1] == ":")
            or os.path.isabs(path)
        ):
            raise ValueError("use a path relative to the project")
        full = os.path.realpath(os.path.join(self.root, path))
        if os.path.commonpath([full, self.root]) != self.root:
            raise ValueError("path outside the project")
        rel = os.path.relpath(full, self.root).replace(os.sep, "/")
        if write and not rel.startswith(EDITABLE):
            raise ValueError("only files under shop/ can be edited")
        return full

    def call(self, name, args):
        from dev_insights.mcp_server import ToolError

        try:
            if name == "measure":
                return self.bench.measure(args["nodeid"])
            if name == "compare":
                return self.bench.compare(args["before_id"], args["after_id"])
            if name == "read_file":
                with open(self._path(args["path"]), encoding="utf-8") as f:
                    return {"content": f.read()}
            if name == "replace_in_file":
                path = self._path(args["path"], write=True)
                with open(path, encoding="utf-8") as f:
                    text = f.read()
                if text.count(args["old"]) != 1:
                    return {"error": "old must appear exactly once in the file"}
                with open(path, "w", encoding="utf-8", newline="\n") as f:
                    f.write(text.replace(args["old"], args["new"]))
                self.edits += 1
                return {"ok": True}
            return {"error": f"unknown tool {name}"}
        except (ToolError, ValueError, OSError) as exc:
            return {"error": str(exc)}

    def view_metrics(self, task):
        result = self.bench.measure(task["nodeid"])
        for request in result["requests"]:
            if request["view"] == task["view"]:
                return request["metrics"]
        return None

    def suite_green(self):
        import subprocess

        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", *self.bench.pytest_args],
            cwd=self.root,
            capture_output=True,
            text=True,
            timeout=300,
        )
        return proc.returncode == 0


# ---- models ------------------------------------------------------------------------


class ScriptedModel:
    """--dry-run: no model. Emits, in the OpenAI format, the tool calls a good
    agent would make, so the whole loop and the metrics are exercised."""

    def __init__(self, task):
        self.task = task
        self.step = 0
        self.ids = []

    def chat(self, messages):
        for message in reversed(messages):
            if message["role"] == "tool":
                content = json.loads(message["content"])
                if "measurement_id" in content and (
                    not self.ids or self.ids[-1] != content["measurement_id"]
                ):
                    self.ids.append(content["measurement_id"])
                break
        path, old, new = self.task["fix"]
        plan = [
            ("measure", {"nodeid": self.task["nodeid"]}),
            ("read_file", {"path": path}),
            ("replace_in_file", {"path": path, "old": old, "new": new}),
            ("measure", {"nodeid": self.task["nodeid"]}),
            ("compare", lambda: {"before_id": self.ids[0], "after_id": self.ids[-1]}),
        ]
        self.step += 1
        if self.step > len(plan):
            return {"message": {"role": "assistant", "content": "N+1 fixed."}}
        name, args = plan[self.step - 1]
        args = args() if callable(args) else args
        call = {
            "id": f"call_{self.step}",
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)},
        }
        return {
            "message": {"role": "assistant", "content": None, "tool_calls": [call]},
            "usage": {"prompt_tokens": 0, "completion_tokens": 0},
        }


class OpenAICompatibleModel:
    """--live: POST {base_url}/chat/completions (llama-server, vLLM, ...)."""

    def __init__(self, base_url, model, timeout=600, api_key=None, thinking="off"):
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.model = model
        self.timeout = timeout
        self.api_key = api_key
        self.thinking = thinking

    def chat(self, messages):
        payload = {
            "model": self.model,
            "messages": messages,
            "tools": TOOLS,
            "tool_choice": "auto",
            "temperature": 0,
        }
        if self.thinking == "off":
            # long agent tasks: with thinking on, the model can spend the whole
            # budget thinking and never answer (motor, real-use test)
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        body = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        request = urllib.request.Request(self.url, data=body, headers=headers)
        start = time.perf_counter()
        # never through HTTP_PROXY: the model server is local
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=self.timeout) as response:
            data = json.load(response)
        elapsed = time.perf_counter() - start
        choice = data["choices"][0]
        return {
            "message": choice["message"],
            "usage": data.get("usage") or {},
            "timings": data.get("timings") or {},
            "elapsed_s": elapsed,
        }


# ---- the loop ----------------------------------------------------------------------


def _valid_call(call):
    """(name, args) if the call is well-formed, else (name, None)."""
    function = call.get("function") or {}
    name = function.get("name")
    try:
        args = json.loads(function.get("arguments") or "{}")
    except (TypeError, ValueError):
        return name, None
    if name not in REQUIRED or not isinstance(args, dict):
        return name, None
    if any(not isinstance(args.get(key), str) for key in REQUIRED[name]):
        return name, None
    return name, args


def run_task(task, model, workdir, pytest_args):
    box = Sandbox(workdir, task["id"], pytest_args)
    before = box.view_metrics(task)
    messages = [
        {"role": "system", "content": SYSTEM},
        {
            "role": "user",
            "content": f"The test {task['nodeid']} hits a view with an N+1. "
            "Find it and fix it, and prove the fix with measure and compare.",
        },
    ]
    calls, valid, names = 0, 0, []
    speed = {"prompt_tokens": 0, "completion_tokens": 0, "prompt_s": 0.0, "gen_s": 0.0}
    for _ in range(MAX_TURNS):
        reply = model.chat(messages)
        _add_speed(speed, reply)
        message = reply["message"]
        messages.append(
            {
                "role": "assistant",
                "content": message.get("content"),
                **(
                    {"tool_calls": message["tool_calls"]}
                    if message.get("tool_calls")
                    else {}
                ),
            }
        )
        tool_calls = message.get("tool_calls") or []
        if not tool_calls:
            break
        for call in tool_calls:
            calls += 1
            name, args = _valid_call(call)
            if args is None:
                result = {"error": "invalid tool call: unknown tool or bad arguments"}
            else:
                valid += 1
                names.append(name)
                result = box.call(name, args)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call.get("id", ""),
                    "content": json.dumps(result, default=str),
                }
            )
    after = box.view_metrics(task)
    edited_at = names.index("replace_in_file") if "replace_in_file" in names else None
    right_tools = bool(
        names
        and names[0] == "measure"
        and edited_at is not None
        and "compare" in names[edited_at:]
    )
    fixed = bool(
        before
        and after
        and after["similar_queries"] == 0
        and after["queries"] < before["queries"]
    )
    return {
        "task": task["id"],
        "kind": task["kind"],
        "tool_calls": calls,
        "tool_calls_valid": valid,
        "tools_used": names,
        "right_tools": right_tools,
        "fix_applied": fixed,
        "queries_before": before and before["queries"],
        "queries_after": after and after["queries"],
        "similar_before": before and before["similar_queries"],
        "similar_after": after and after["similar_queries"],
        "tests_green": box.suite_green(),
        "speed": _speed_summary(speed),
    }


def _add_speed(speed, reply):
    timings = reply.get("timings") or {}
    usage = reply.get("usage") or {}
    if timings:  # llama-server
        speed["prompt_tokens"] += timings.get("prompt_n", 0)
        speed["completion_tokens"] += timings.get("predicted_n", 0)
        speed["prompt_s"] += timings.get("prompt_ms", 0) / 1000
        speed["gen_s"] += timings.get("predicted_ms", 0) / 1000
    else:
        speed["prompt_tokens"] += usage.get("prompt_tokens", 0)
        speed["completion_tokens"] += usage.get("completion_tokens", 0)
        speed["gen_s"] += reply.get("elapsed_s", 0)


def _speed_summary(speed):
    def rate(tokens, seconds):
        return round(tokens / seconds, 1) if seconds else None

    return {
        "prompt_tokens": speed["prompt_tokens"],
        "completion_tokens": speed["completion_tokens"],
        "prompt_tok_s": rate(speed["prompt_tokens"], speed["prompt_s"]),
        "generation_tok_s": rate(speed["completion_tokens"], speed["gen_s"]),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="default: no model")
    mode.add_argument("--live", action="store_true", help="call the model API")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--api-key", default=os.environ.get("EVAL_API_KEY"))
    parser.add_argument("--allow-remote", action="store_true")
    parser.add_argument(
        "--thinking",
        choices=["off", "on"],
        default="off",
        help="model thinking (default off: enable_thinking=false)",
    )
    parser.add_argument("--workdir", default=None, help="where the copies go")
    parser.add_argument("--out", default=None, help="write the results as JSON")
    parser.add_argument("--tasks", default=",".join(t["id"] for t in TASKS))
    parser.add_argument(
        "--pytest-arg", action="append", default=[], help="extra pytest argument"
    )
    args = parser.parse_args(argv)

    tasks = [t for t in TASKS if t["id"] in args.tasks.split(",")]
    workdir = args.workdir or tempfile.mkdtemp(prefix="ddi-eval-")
    os.makedirs(workdir, exist_ok=True)
    if args.live:
        host = urllib.parse.urlparse(args.base_url).hostname
        if host not in ("127.0.0.1", "localhost", "::1") and not args.allow_remote:
            parser.error(f"{host} is not localhost: pass --allow-remote to use it")

    results = []
    for task in tasks:
        model = (
            OpenAICompatibleModel(
                args.base_url, args.model, api_key=args.api_key, thinking=args.thinking
            )
            if args.live
            else ScriptedModel(task)
        )
        results.append(run_task(task, model, workdir, args.pytest_arg))

    summary = {
        "mode": "live" if args.live else "dry-run",
        "model": args.model if args.live else None,
        "base_url": args.base_url if args.live else None,
        "thinking": args.thinking if args.live else None,
        "tasks": results,
        "totals": {
            "tasks": len(results),
            "fixed": sum(r["fix_applied"] for r in results),
            "tests_green": sum(r["tests_green"] for r in results),
            "right_tools": sum(r["right_tools"] for r in results),
            "tool_calls": sum(r["tool_calls"] for r in results),
            "tool_calls_valid": sum(r["tool_calls_valid"] for r in results),
        },
    }
    for r in results:
        print(
            f"{r['task']:<11} fixed={r['fix_applied']!s:<5} "
            f"queries {r['queries_before']}->{r['queries_after']} "
            f"similar {r['similar_before']}->{r['similar_after']} "
            f"calls {r['tool_calls_valid']}/{r['tool_calls']} valid "
            f"right_tools={r['right_tools']} tests_green={r['tests_green']}"
        )
    t = summary["totals"]
    print(
        f"total: {t['fixed']}/{t['tasks']} fixed, {t['tests_green']} green, "
        f"{t['tool_calls_valid']}/{t['tool_calls']} valid tool calls"
    )
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(summary, f, indent=2)
    return summary


if __name__ == "__main__":
    if REPO not in sys.path:
        sys.path.insert(0, REPO)
    main()
