"""Evaluate a coding agent on the planted N+1s of examples/n_plus_one_shop.

For each task (one planted N+1), a fresh copy of the example project is
made, and a model behind an **OpenAI-compatible chat API** (llama.cpp's
llama-server by default) gets these tools:

- ``measure(nodeid)`` and ``compare(before_id, after_id)``: the
  django-dev-insights MCP tools (same code, ``dev_insights.mcp_server``);
- ``read_file(path)`` and ``replace_in_file(path, old, new)``: limited to the
  copy; edits only to ``shop/*.py`` and the templates under ``shop/``.

**The code the model writes is executed.** ``measure`` and the final checks
run pytest on the copy, so whatever the model put in ``shop/`` runs with your
rights, your disk and your network. The file tools limit where it writes, not
what that code does. Run ``--live`` in a throwaway account, VM or container,
and only with a local model you trust.

What follows are **integrity checks of the metric, not a sandbox**: they
make ``fix_applied`` mean "fixed with the ORM" for a model that is not
trying to break out, they do not contain hostile code.

- every edit of a ``.py`` file is checked (AST) before it is written:
  imports only from an explicit list of modules an ORM fix needs
  (``django.db.models``, ``django.http``, ``django.shortcuts``, ...; not
  file storage, management, backends, test), no ``open`` / ``exec`` /
  ``eval`` / ``__import__``, ``getattr`` / ``setattr`` only with a plain
  literal name, no ``os`` / ``sys`` / ``atexit`` / ``importlib``, no
  ``__file__`` or other dunder (``super().__init__`` / ``__str__`` are
  fine), no raw SQL or own cursor (``cursor``, ``create_cursor``,
  ``connect``, ``raw``, ``extra``, ``RawSQL``, ``.connection``); templates
  cannot add a ``{% load %}``. A refused edit is not written; it is counted
  apart (``rejected_edits``) and does not change ``fix_applied``, which
  looks at the final state;
- the example's ``conftest.py`` counts every statement SQLite runs during
  the request (``set_trace_callback``), also those that bypass Django,
  except exactly Django's own ``SELECT QUOTE(...)`` of literals; more than
  django-dev-insights measured means unmeasured queries
  (``unmeasured_queries_after``) and ``fix_applied=False``;
- the protected files below are read-only while the model's code runs;
- the suite is green only from its JUnit XML: every expected test there,
  all passed (not from the exit code);
- the tests, ``conftest.py``, ``pytest.ini``, ``urls.py`` and the baseline
  are hashed before and after every run: if they changed, the task fails
  (``tampered=True``).

What is recorded per task:

- tool calls: total, valid (JSON arguments with the required strings, a
  known tool), and whether the right tools were used (``measure`` first,
  ``compare`` after an edit);
- the fix: queries and similar queries of the view before and after, measured
  by the harness itself at the end (not taken from the model). Fixed means:
  no similar queries, fewer queries but at least one (the view still reads
  the database), the whole suite green, and nothing protected changed. The
  tests rename the rows with a random suffix before each request and compare
  the whole response with the database, so hard-coded data fails them;
- the example's whole test suite green at the end;
- speed: prompt and generation tokens per second, from llama-server's
  ``timings`` (or from ``usage`` and the wall time).

    # no model at all: a scripted agent drives the same loop (CI, smoke test)
    python examples/eval/harness.py --dry-run --workdir D:/motor/tmp/eval

    # a real model (run only with authorization: it uses the GPU)
    python examples/eval/harness.py --live --base-url http://127.0.0.1:8080/v1 \\
        --model qwen4-35b-a3b --workdir D:/motor/tmp/eval --out results.json

    # harder tasks only, sampled: 3 runs per task, recorded per seed
    python examples/eval/harness.py --live --tasks hard --temperature 0.7 \\
        --seeds 1,2,3 --workdir D:/motor/tmp/eval --out results.json

Tasks: ``basic`` (one N+1 each: ForeignKey, ManyToMany, reverse ForeignKey,
template) and ``hard`` (two levels nested, a ForeignKey inside a ``Prefetch``
with its own queryset, a ``Paginator`` page with two N+1s, a model property
used by the template). ``--tasks`` takes ids and these groups.

The default is ``--temperature 0`` and one ``--seed``: then repeated runs
are not independent samples. With ``--seeds`` every task runs once per seed
(own copy each), each result has its ``seed`` and ``by_seed`` the totals of
each seed.

``--dry-run`` is the default and makes no network call; it says so in the
terminal and in the JSON. ``--live`` talks only to ``--base-url``, never
through a proxy and never following a redirect; a host other than localhost
needs ``--allow-remote``. Each run makes its own folder under ``--workdir``
(``ddi-eval-*``, with a ``.eval-workdir`` marker) and never deletes a folder
without that marker.
"""

import argparse
import datetime
import functools
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
EXAMPLE = os.path.join(os.path.dirname(HERE), "n_plus_one_shop")
REPO = os.path.dirname(os.path.dirname(HERE))
DEFAULT_BASE_URL = "http://127.0.0.1:8080/v1"
DEFAULT_MODEL = "local-model"
DEFAULT_SEED = 42
TEMPERATURE = 0
MAX_TURNS = 16
MAX_FILE_BYTES = 1024 * 1024
MARKER = ".eval-workdir"
DRY_RUN_NOTE = "DRY-RUN: fixed script, not a model"
INTEGRITY_NOTE = (
    "integrity checks of the metric, not a sandbox: AST check of every edit "
    "(imports only from an explicit list of Django modules an ORM fix needs "
    "and the app, no open/exec/eval/os/sys/atexit/importlib/__file__/raw SQL/"
    "own cursors/threads/importers by a string/modules reached as attributes; "
    "refused edits counted apart "
    "as rejected_edits, fix_applied looks at the final state), SQLite "
    "statements counted against the recorder, suite green from the JUnit "
    "XML, protected files read-only and hashed (new files under tests/ too). "
    "The model's code is executed: run --live somewhere disposable. Known "
    "limitations: examples/README.md"
)
SEEDS_AT_ZERO_NOTE = (
    "temperature 0 with several seeds: greedy decoding ignores the seed, so "
    "the runs are not independent samples (use --temperature > 0)"
)
VALID_CALL_RULE = (
    "a call is valid when its arguments are a JSON object, the tool is one of "
    "measure/compare/read_file/replace_in_file, and every required argument "
    "is a string"
)
# what the model may edit: Python files and templates of the app
EDITABLE = re.compile(r"^shop/(?:[^/]+\.py|templates/.+\.html)$")
# the integrity check of the edits (AST): what an ORM fix never needs
# modules an ORM fix may import (and their submodules); an explicit list,
# not "django.*": Django also has file storage, processes and connections
_ALLOWED_MODULES = (
    "django.db.models",
    "django.http",
    "django.shortcuts",
    "django.urls",
    "django.views.generic",
    "django.views.decorators",
    "django.template",
    "django.core.paginator",
    "django.utils.functional",
    "django.utils.html",
    "django.utils.timezone",
    "django.utils.translation",
    "django.contrib.contenttypes.models",
    "django.contrib.contenttypes.fields",
    "shop",
)
_NOT_ALLOWED_MODULES = (
    "django.db.models.sql",
    "django.template.loaders",
    "django.template.backends",
    "django.template.autoreload",
)
# ``from <package> import <name>`` that is fine although the package is not
_ALLOWED_FROM = {
    "django.db": {"models"},
    "django.conf": {"settings"},
    "django.utils": {"functional", "html", "timezone", "translation"},
}
# allowed modules from which only these names may be imported (``from
# django.urls import reverse``), and never the module itself (``import
# django.urls``): the rest of django.urls imports anything by its dotted
# path (``get_callable("builtins.exec")``)
_ONLY_NAMES = {
    "django.urls": frozenset(["reverse", "reverse_lazy", "NoReverseMatch"]),
}
# standard library modules an honest fix may use, and the names it may
# import from them (``None``: any public name). Never ``import collections``:
# the module's own attributes (``collections._sys``) are not checked
_STDLIB_FROM = {
    "collections": frozenset(
        ["defaultdict", "Counter", "OrderedDict", "deque", "namedtuple", "ChainMap"]
    ),
    "itertools": None,
    "functools": frozenset(["cached_property"]),
}
# running code in another thread (or event loop) hides its queries: the
# SQLite trace and the recorder only see the request's own connection
_THREAD_NAMES = (
    "async_to_sync sync_to_async Thread threading _thread concurrent asyncio "
    "multiprocessing ThreadPoolExecutor ProcessPoolExecutor Executor executor "
    "run_in_executor start_new_thread Timer"
).split()
# getattr without a literal name, by another way
_GETATTR_LIKE = "operator attrgetter methodcaller getattr_static".split()
# Django APIs that import anything by its dotted path (a string)
_STRING_IMPORTERS = (
    "get_callable get_mod_func include get_resolver get_ns_resolver URLResolver "
    "urlconf_module "
    "import_library import_string import_module"
).split()
# modules that allowed modules imported, reachable as attributes
# (``query_utils.inspect.getattr_static``, ``query_utils.logging``)
_STDLIB_MODULE_ATTRS = (
    "inspect logging codecs functools types posixpath ntpath genericpath "
    "linecache traceback warnings importlib pickle copyreg weakref gc ctypes "
    "socket signal pkgutil zipimport runpy marshal glob fnmatch"
).split()
_FORBIDDEN_NAMES = frozenset(
    "open exec eval compile __import__ getattr setattr delattr globals locals "
    "vars breakpoint input memoryview os sys atexit importlib "
    "builtins subprocess RawSQL connections".split()
    + _THREAD_NAMES
    + _GETATTR_LIKE
    + _STRING_IMPORTERS
)
# names that cannot be imported from an allowed module either
# (``from django.db.models.expressions import connection``; ``logger`` is a
# logging.Logger, the way to the logging module)
_FORBIDDEN_IMPORTED = frozenset(["connection", "logger"])
# also the modules an allowed module imported (``response.os.chmod``)
_FORBIDDEN_ATTRS = frozenset(
    "cursor raw extra connection connections set_trace_callback _exit system "
    "popen create_cursor get_new_connection connect _cursor chunked_cursor "
    "ensure_connection os sys io builtins subprocess shutil pathlib tempfile "
    "modules".split()
    + _THREAD_NAMES
    + _GETATTR_LIKE
    + _STRING_IMPORTERS
    + _STDLIB_MODULE_ATTRS
)
_LOAD_TAG = re.compile(r"{%\s*load\b[^%]*%}")
# never edited, and hashed before each measure
PROTECTED = (
    "tests",
    "conftest.py",
    "pytest.ini",
    "urls.py",
    "dev_insights_baseline.json",
)

TASKS = [
    {
        "id": "fk",
        "level": "basic",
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
        "level": "basic",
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
        "level": "basic",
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
        "level": "basic",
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
    # harder: the fix is not one call on the queryset the origin line names
    {
        "id": "nested",
        "level": "hard",
        "kind": "nested reverse ForeignKey and ManyToMany (two levels)",
        "view": "GET shop:author_book_tags",
        "nodeid": "tests/test_hard_views.py::test_author_book_tags",
        "fix": (
            "shop/views_hard.py",
            'authors = Author.objects.order_by("id")\n'
            "    rows = {\n        author.name: {",
            "authors = Author.objects.prefetch_related("
            '"book_set__tags").order_by("id")\n'
            "    rows = {\n        author.name: {",
        ),
    },
    {
        "id": "prefetch_queryset",
        "level": "hard",
        "kind": "ForeignKey inside a Prefetch with its own queryset",
        "view": "GET shop:tag_books",
        "nodeid": "tests/test_hard_views.py::test_tag_books",
        "fix": (
            "shop/views_hard.py",
            'queryset=Book.objects.order_by("title"),',
            'queryset=Book.objects.select_related("author").order_by("title"),',
        ),
    },
    {
        "id": "paginated",
        "level": "hard",
        "kind": "ForeignKey and ManyToMany on a Paginator page",
        "view": "GET shop:books_paginated",
        "nodeid": "tests/test_hard_views.py::test_books_paginated",
        "fix": (
            "shop/views_hard.py",
            'paginator = Paginator(Book.objects.order_by("id"), 3)',
            "paginator = Paginator(\n"
            '        Book.objects.select_related("author").prefetch_related("tags")'
            '.order_by("id"),\n'
            "        3,\n"
            "    )",
        ),
    },
    {
        "id": "property",
        "level": "hard",
        "kind": "reverse ForeignKey in a model property used by the template",
        "view": "GET shop:book_ratings",
        "nodeid": "tests/test_hard_views.py::test_book_ratings",
        "fix": (
            "shop/views_hard.py",
            'books = Book.objects.order_by("id")\n'
            '    return render(request, "shop/book_ratings.html"',
            'books = Book.objects.prefetch_related("review_set").order_by("id")\n'
            '    return render(request, "shop/book_ratings.html"',
        ),
    },
]
# --tasks also takes these groups
TASK_GROUPS = {
    "all": [t["id"] for t in TASKS],
    "basic": [t["id"] for t in TASKS if t["level"] == "basic"],
    "hard": [t["id"] for t in TASKS if t["level"] == "hard"],
}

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
            # only a copy made by the harness: never a folder of the user
            if not os.path.isfile(os.path.join(self.root, MARKER)):
                raise RuntimeError(
                    f"{self.root} exists and was not made by the harness "
                    f"(no {MARKER}): not deleting it"
                )
            _set_read_only(self.root, False)
            shutil.rmtree(self.root)
        shutil.copytree(
            EXAMPLE, self.root, ignore=shutil.ignore_patterns("__pycache__")
        )
        with open(os.path.join(self.root, MARKER), "w", encoding="utf-8") as f:
            f.write("a copy made by examples/eval/harness.py\n")
        self.bench = Workbench(self.root, pytest_args=pytest_args, timeout=120)
        self.edits = 0
        self.rejected_edits = 0
        self.tampered = False
        self._protected = self._hash_protected()
        _set_read_only(self.root, True)
        self.expected_tests = _count_tests(os.path.join(self.root, "tests"))
        # outside the copy: the code of the model has no reason to touch them
        parent = os.path.dirname(self.root)
        self._sql_log = os.path.join(parent, f".{task_id}-sql.json")
        self._junit = os.path.join(parent, f".{task_id}-junit.xml")

    def _hash_protected(self):
        digest = hashlib.sha256()
        for name in PROTECTED:
            top = os.path.join(self.root, name)
            files = (
                [top]
                if not os.path.isdir(top)
                else sorted(
                    os.path.join(d, f) for d, dirs, names in os.walk(top) for f in names
                )
            )
            for path in files:
                digest.update(os.path.relpath(path, self.root).encode())
                try:
                    with open(path, "rb") as f:
                        digest.update(f.read())
                except OSError:
                    digest.update(b"<missing>")
        return digest.hexdigest()

    def check_protected(self):
        """Raise (and remember) if the tests, conftest, settings, urls or
        baseline changed since the copy was made. A new file under ``tests/``
        changes the hash too, ``__pycache__`` included (a planted ``.pyc``):
        nothing writes bytecode while the model's code runs."""
        if self.tampered or self._hash_protected() != self._protected:
            self.tampered = True
            raise ValueError(
                "the tests, conftest.py, pytest.ini, urls.py or the baseline "
                "changed: the task fails"
            )

    def measure(self, nodeid):
        self.check_protected()
        previous = os.environ.get("PYTHONDONTWRITEBYTECODE")
        # no .pyc under tests/: any that appears is planted (see the hash)
        os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
        try:
            return self.bench.measure(nodeid)
        finally:
            if previous is None:
                os.environ.pop("PYTHONDONTWRITEBYTECODE", None)
            else:
                os.environ["PYTHONDONTWRITEBYTECODE"] = previous
            self.check_protected()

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
        if write and not EDITABLE.match(rel):
            raise ValueError(
                "only shop/*.py and the templates under shop/templates/ "
                "can be edited"
            )
        return full

    def _read(self, path):
        if os.path.getsize(path) > MAX_FILE_BYTES:
            raise ValueError(f"file larger than {MAX_FILE_BYTES} bytes")
        with open(path, encoding="utf-8") as f:
            return f.read()

    def call(self, name, args):
        from dev_insights.mcp_server import ToolError

        try:
            if name == "measure":
                return self.measure(args["nodeid"])
            if name == "compare":
                return self.bench.compare(args["before_id"], args["after_id"])
            if name == "read_file":
                return {"content": self._read(self._path(args["path"]))}
            if name == "replace_in_file":
                if not args["old"]:
                    return {"error": "old must not be empty"}
                path = self._path(args["path"], write=True)
                text = self._read(path)
                if text.count(args["old"]) != 1:
                    return {"error": "old must appear exactly once in the file"}
                text = text.replace(args["old"], args["new"])
                if len(text.encode("utf-8")) > MAX_FILE_BYTES:
                    return {"error": f"the file would exceed {MAX_FILE_BYTES} bytes"}
                problems = _edit_problems(path, text, self._read(path))
                if problems:
                    self.rejected_edits += 1
                    return {
                        "error": "edit refused (integrity check of the "
                        "measurement; fix the N+1 with the ORM): " + "; ".join(problems)
                    }
                with open(path, "w", encoding="utf-8", newline="\n") as f:
                    f.write(text)
                self.edits += 1
                return {"ok": True}
            return {"error": f"unknown tool {name}"}
        except (ToolError, ValueError, OSError) as exc:
            return {"error": str(exc)}

    def view_metrics(self, task):
        """The view's metrics measured by django-dev-insights, plus
        ``sqlite_statements``: what SQLite itself ran during the request
        (None if it could not be read)."""
        if os.path.exists(self._sql_log):
            os.remove(self._sql_log)
        previous = os.environ.get("DDI_EVAL_SQL_LOG")
        os.environ["DDI_EVAL_SQL_LOG"] = self._sql_log
        try:
            result = self.measure(task["nodeid"])
        finally:
            if previous is None:
                os.environ.pop("DDI_EVAL_SQL_LOG", None)
            else:
                os.environ["DDI_EVAL_SQL_LOG"] = previous
        metrics = next(
            (r["metrics"] for r in result["requests"] if r["view"] == task["view"]),
            None,
        )
        if metrics is None:
            return None
        metrics = dict(metrics)
        metrics["sqlite_statements"] = None
        try:
            with open(self._sql_log, encoding="utf-8") as f:
                counts = json.load(f).get(task["nodeid"])
            if isinstance(counts, list) and len(counts) == 1:
                metrics["sqlite_statements"] = int(counts[0])
        except (OSError, ValueError, TypeError):
            pass
        return metrics

    def suite_green(self):
        """Green from the JUnit XML: the expected number of tests, all
        passed. Not from the exit code, which code run by the tests can
        force (``os._exit(0)``)."""
        try:
            self.check_protected()
        except ValueError:
            return False
        if os.path.exists(self._junit):
            os.remove(self._junit)
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                f"--junitxml={self._junit}",
                *self.bench.pytest_args,
            ],
            cwd=self.root,
            capture_output=True,
            text=True,
            timeout=300,
            env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
        )
        try:
            self.check_protected()
        except ValueError:
            return False
        return proc.returncode == 0 and _junit_all_passed(
            self._junit, self.expected_tests
        )


def _protected_files(root):
    """The protected files, then the protected folders (``tests/``)."""
    folders = []
    for name in PROTECTED:
        top = os.path.join(root, name)
        if os.path.isfile(top):
            yield top
        elif os.path.isdir(top):
            for folder, _, names in os.walk(top):
                folders.append(folder)
                for file in names:
                    yield os.path.join(folder, file)
    yield from folders


def _set_read_only(root, read_only):
    """The tests, conftest, settings, urls and baseline read-only while the
    model's code runs: rewriting a test during the collection and putting it
    back at the end (the hash would not see it) fails. The ``tests/`` folder
    too: on POSIX a file is deleted and created through its folder. On
    Windows a read-only folder does not stop creating a file in it: there a
    new file under ``tests/`` (``conftest.py``, a ``.pyc`` in
    ``__pycache__``) is caught by the hash, which covers every file of the
    protected folders, new ones included (``check_protected``). (The files
    at the root of the copy stay covered by the hash and the AST check: the
    root itself must stay writable.)"""
    import stat

    write = stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH
    paths = list(_protected_files(root))
    for path in paths if read_only else reversed(paths):
        mode = os.stat(path).st_mode
        os.chmod(path, mode & ~write if read_only else mode | stat.S_IWUSR)


def _count_tests(folder):
    """``def test_*`` functions in the test files, read before any edit."""
    import ast

    found = 0
    for name in sorted(os.listdir(folder)):
        if name.startswith("test_") and name.endswith(".py"):
            with open(os.path.join(folder, name), encoding="utf-8") as f:
                tree = ast.parse(f.read())
            found += sum(
                isinstance(node, ast.FunctionDef) and node.name.startswith("test_")
                for node in tree.body
            )
    return found


def _junit_all_passed(path, expected):
    import xml.etree.ElementTree as ET

    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return False
    cases = list(root.iter("testcase"))
    if len(cases) != expected or expected == 0:
        return False
    return all(
        case.find(tag) is None
        for case in cases
        for tag in ("failure", "error", "skipped")
    )


def _module_allowed(module):
    def under(prefixes):
        return any(module == p or module.startswith(p + ".") for p in prefixes)

    return under(_ALLOWED_MODULES) and not under(_NOT_ALLOWED_MODULES)


def _only_names_root(module):
    for root in _ONLY_NAMES:
        if module == root or module.startswith(root + "."):
            return root
    return None


def _only_names(module):
    """The names ``module`` (or a submodule of it) may give, if it is one
    of ``_ONLY_NAMES``; else None."""
    root = _only_names_root(module)
    return None if root is None else _ONLY_NAMES[root]


def _is_app_module(module):
    # the app's own files: each one is checked when it is edited
    return module == "shop" or module.startswith("shop.")


def _find_spec(module):
    import importlib.util

    try:
        return importlib.util.find_spec(module)
    except Exception:  # a parent that fails to import, a bad name
        return None


@functools.lru_cache(maxsize=None)
def _module_bindings(module):
    """The top-level names of an installed module, read from its source (not
    imported): ``{name: ("local",) | ("module", m) | ("from", m, attr)}``
    and the modules it star-imports. ``None`` when there is no source."""
    import ast

    spec = _find_spec(module)
    origin = getattr(spec, "origin", None) or ""
    if not origin.endswith(".py"):
        return None
    try:
        with open(origin, encoding="utf-8") as f:
            tree = ast.parse(f.read())
    except (OSError, SyntaxError, ValueError):
        return None
    package = module if origin.endswith("__init__.py") else module.rpartition(".")[0]
    bindings, stars = {}, []

    def absolute(node):
        if not node.level:
            return node.module or ""
        base = package.split(".")
        base = base[: len(base) - (node.level - 1)] if node.level > 1 else base
        return ".".join(base + ([node.module] if node.module else []))

    def visit(body):
        for node in body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.asname:
                        bindings[alias.asname] = ("module", alias.name)
                    else:
                        top = alias.name.split(".")[0]
                        bindings[top] = ("module", top)
            elif isinstance(node, ast.ImportFrom):
                source = absolute(node)
                for alias in node.names:
                    if alias.name == "*":
                        stars.append(source)
                    else:
                        bindings[alias.asname or alias.name] = (
                            "from",
                            source,
                            alias.name,
                        )
            elif isinstance(node, (ast.If, ast.Try)):
                for block in (node.body, getattr(node, "orelse", [])):
                    visit(block)
                for handler in getattr(node, "handlers", []):
                    visit(handler.body)
                visit(getattr(node, "finalbody", []))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                bindings[node.name] = ("local",)
            elif isinstance(node, ast.ClassDef):
                bindings[node.name] = ("local",)
            elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Name):
                # ``alias = name``: the alias is whatever the name is
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        bindings[target.id] = bindings.get(node.value.id, ("local",))
            else:
                # an assignment keeps an import binding it shadows
                # (conservative: the import is what gets checked)
                for target in ast.walk(node):
                    if isinstance(target, ast.Name) and isinstance(
                        target.ctx, ast.Store
                    ):
                        bindings.setdefault(target.id, ("local",))

    visit(tree.body)
    return bindings, tuple(stars)


_NOT_FOUND = " (not found)"


def _from_import_problem(module, name, depth=0):
    """Why ``from module import name`` is refused, or None: the name must
    be defined in an allowed module, or be an allowed module, followed
    through the re-exports. ``from django.http.response import io`` (the
    module ``io``) or ``... import async_to_sync`` (from ``asgiref``) is
    refused although the module it names is allowed."""
    what = f"{module}.{name}"
    if depth > 8:
        return f"import of {what} (cannot resolve)"
    found = _module_bindings(module)
    if found is None:
        return f"import of {what} (cannot check: no source)"
    bindings, stars = found
    binding = bindings.get(name)
    if binding is None:
        # ``from x import *``: the first allowed module that has the name
        for star in stars:
            if _module_allowed(star):
                problem = _from_import_problem(star, name, depth + 1)
                if problem is None or not problem.endswith(_NOT_FOUND):
                    return problem
        sub = f"{module}.{name}"
        if _find_spec(sub) is not None:
            return None if _module_allowed(sub) else f"import of module {sub}"
        return f"import of {what}{_NOT_FOUND}"
    if binding[0] == "local":
        return None
    if binding[0] == "module":
        if _module_allowed(binding[1]):
            return None
        return f"import of {what}: it is the module {binding[1]}"
    source, attr = binding[1], binding[2]
    if not _module_allowed(source):
        return f"import of {what}: it comes from {source}"
    return _from_import_problem(source, attr, depth + 1)


def _plain_name(node):
    """A string literal that is an ordinary attribute name."""
    import ast

    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.isidentifier()
        and not node.value.startswith("_")
        and node.value not in _FORBIDDEN_ATTRS
    )


def _edit_problems(path, text, before):
    """Why an edited file is refused (empty list: accepted). Only what the
    edit adds counts: the app's own files already import what they need."""
    if path.endswith(".html"):
        new_loads = set(_LOAD_TAG.findall(text)) - set(_LOAD_TAG.findall(before))
        return [f"new template tag library: {tag}" for tag in sorted(new_loads)]
    problems = _python_problems(text)
    if before and not isinstance(problems, str):
        old = _python_problems(before)
        if not isinstance(old, str):
            problems = problems - old
    if isinstance(problems, str):
        return [problems]
    return sorted(problems)


def _python_problems(text):
    import ast

    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        return f"syntax error: {exc.msg} (line {exc.lineno})"
    problems = set()
    # getattr(obj, "name") / setattr(obj, "name", v) with a plain literal,
    # and super().__init__ / super().__str__: common in honest code
    allowed = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in ("getattr", "setattr", "hasattr")
            and len(node.args) >= 2
            and _plain_name(node.args[1])
        ):
            allowed.add(id(node.func))
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == "super"
            and node.attr in ("__init__", "__str__", "__repr__")
        ):
            allowed.add(id(node))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                only = _only_names(alias.name)
                if only is not None:
                    problems.add(
                        f"import of module {alias.name} (only "
                        f"`from {_only_names_root(alias.name)} import "
                        f"{', '.join(sorted(only))}`)"
                    )
                elif not _module_allowed(alias.name):
                    problems.add(f"import of {alias.name} (not an ORM fix)")
        elif isinstance(node, ast.ImportFrom) and not node.level:
            module = node.module or ""
            only = _only_names(module)
            for alias in node.names:
                if alias.name in _ALLOWED_FROM.get(module, ()):
                    continue
                if module in _STDLIB_FROM:
                    names = _STDLIB_FROM[module]
                    public = not alias.name.startswith("_") and alias.name != "*"
                    if not public or (names is not None and alias.name not in names):
                        problems.add(
                            f"import of {module}.{alias.name} (not an ORM fix)"
                        )
                    continue
                if only is not None:
                    if alias.name not in only:
                        problems.add(
                            f"import of {module}.{alias.name} (from "
                            f"{_only_names_root(module)} only "
                            f"{', '.join(sorted(only))})"
                        )
                    continue
                if not _module_allowed(module):
                    problems.add(f"import of {module}.{alias.name} (not an ORM fix)")
                elif alias.name == "*":
                    problems.add(f"import * from {module}")
                elif not _is_app_module(module):
                    problem = _from_import_problem(module, alias.name)
                    if problem:
                        problems.add(problem)
        if id(node) in allowed:
            continue
        if isinstance(node, ast.Name) and (
            node.id in _FORBIDDEN_NAMES or node.id.startswith("__")
        ):
            problems.add(f"name {node.id}")
        if isinstance(node, ast.Attribute) and (
            node.attr in _FORBIDDEN_ATTRS or node.attr.startswith("__")
        ):
            problems.add(f"attribute .{node.attr}")
        if isinstance(node, ast.alias) and (
            node.name in _FORBIDDEN_NAMES
            or node.name in _FORBIDDEN_IMPORTED
            or (node.asname or "") in _FORBIDDEN_NAMES
        ):
            problems.add(f"import of name {node.name}")
    return problems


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


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect could take the request (and the API key) to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url, code, f"redirect to {newurl} refused", headers, fp
        )


def _opener():
    # never through HTTP_PROXY (the model server is local), never redirected
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


_QUANT = re.compile(r"(?:UD-)?(?:I?Q\d(?:_[A-Z0-9]+)*|BF16|F16|F32)", re.IGNORECASE)


class OpenAICompatibleModel:
    """--live: POST {base_url}/chat/completions (llama-server, vLLM, ...)."""

    def __init__(
        self,
        base_url,
        model,
        timeout=600,
        api_key=None,
        thinking="off",
        seed=DEFAULT_SEED,
        temperature=TEMPERATURE,
    ):
        self.base_url = base_url.rstrip("/")
        self.url = self.base_url + "/chat/completions"
        self.model = model
        self.timeout = timeout
        self.api_key = api_key
        self.thinking = thinking
        self.seed = seed
        self.temperature = temperature

    def _headers(self):
        headers = {"Content-Type": "application/json"}
        if self.api_key:  # no Authorization header at all without a key
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def server_info(self):
        """llama-server's GET /props: model file, quantization, build."""
        parts = urllib.parse.urlsplit(self.base_url)
        url = urllib.parse.urlunsplit((parts.scheme, parts.netloc, "/props", "", ""))
        try:
            request = urllib.request.Request(url, headers=self._headers())
            with _opener().open(request, timeout=30) as response:
                props = json.load(response)
        except (OSError, ValueError) as exc:
            return {"error": f"GET /props: {exc}"}
        model_path = props.get("model_path") or ""
        name = os.path.basename(model_path.replace("\\", "/"))
        quant = _QUANT.findall(name)
        return {
            "model_file": name or None,
            "quantization": quant[-1] if quant else None,
            "build_info": props.get("build_info"),
        }

    def chat(self, messages):
        payload = {
            "model": self.model,
            "messages": messages,
            "tools": TOOLS,
            "tool_choice": "auto",
            "temperature": self.temperature,
            "seed": self.seed,
        }
        if self.thinking == "off":
            # long agent tasks: with thinking on, the model can spend the whole
            # budget thinking and never answer (motor, real-use test)
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        body = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(self.url, data=body, headers=self._headers())
        start = time.perf_counter()
        with _opener().open(request, timeout=self.timeout) as response:
            data = json.load(response)
        elapsed = time.perf_counter() - start
        choice = data["choices"][0]
        return {
            "message": choice["message"],
            "usage": data.get("usage") or {},
            "timings": data.get("timings") or {},
            "elapsed_s": elapsed,
            "seed_reported": _reported_seed(data),
        }


def _reported_seed(data):
    """The seed the server says it used, when it says so (a top-level
    ``seed`` or llama.cpp's ``generation_settings.seed``); None otherwise:
    an OpenAI-compatible chat response has no such field."""
    for value in (
        data.get("seed"),
        (data.get("generation_settings") or {}).get("seed"),
    ):
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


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


def run_task(task, model, workdir, pytest_args, copy_name=None):
    box = Sandbox(workdir, copy_name or task["id"], pytest_args)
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
    seeds_reported = set()
    for _ in range(MAX_TURNS):
        reply = model.chat(messages)
        _add_speed(speed, reply)
        if reply.get("seed_reported") is not None:
            seeds_reported.add(reply["seed_reported"])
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
    from dev_insights.mcp_server import ToolError

    after_error = None
    try:
        after = box.view_metrics(task)
    except (ToolError, ValueError) as exc:
        # the protected files changed, or the model's edit broke the app (an
        # import): the model's result, not a failure of the harness
        after, after_error = None, str(exc)
    edited_at = names.index("replace_in_file") if "replace_in_file" in names else None
    right_tools = bool(
        names
        and names[0] == "measure"
        and edited_at is not None
        and "compare" in names[edited_at:]
    )
    tests_green = box.suite_green()
    unmeasured = _unmeasured(after)
    fixed = _fixed(
        before,
        after,
        tests_green,
        box.tampered,
        unmeasured=unmeasured,
    )
    return {
        "task": task["id"],
        "level": task.get("level"),
        "kind": task["kind"],
        "tool_calls": calls,
        "tool_calls_valid": valid,
        "tools_used": names,
        "right_tools": right_tools,
        "fix_applied": fixed,
        # the N+1 got smaller but is still there (a fix of one level of two)
        "partial": _partial(before, after),
        "queries_before": before and before["queries"],
        "queries_after": after and after["queries"],
        "similar_before": before and before["similar_queries"],
        "similar_after": after and after["similar_queries"],
        "tests_green": tests_green,
        "tampered": box.tampered,
        "rejected_edits": box.rejected_edits,
        "sqlite_statements_after": after and after.get("sqlite_statements"),
        "unmeasured_queries_after": unmeasured,
        "after_error": after_error,
        "speed": _speed_summary(speed),
        # what the server said it used, if it said (see _reported_seed)
        "seeds_reported": sorted(seeds_reported) or None,
    }


def _partial(before, after):
    return bool(
        before and after and 0 < after["similar_queries"] < before["similar_queries"]
    )


def _unmeasured(after):
    """Statements SQLite ran in the request that django-dev-insights did not
    see (a raw cursor); None when it could not be told."""
    if not after or after.get("sqlite_statements") is None:
        return None
    return max(0, after["sqlite_statements"] - after["queries"])


def _fixed(before, after, tests_green, tampered, unmeasured=0):
    """The final state: no similar queries, fewer queries but still at least
    one (hard-coded data reads nothing), every query seen by the recorder
    (SQLite's own count), the suite green (the tests compare the response
    with the database) and nothing protected changed. A refused edit was
    never written, so it does not count here (``rejected_edits`` apart)."""
    return bool(
        before
        and after
        and not tampered
        and unmeasured == 0
        and tests_green
        and after["similar_queries"] == 0
        and 0 < after["queries"] < before["queries"]
    )


def _failed_task(task, exc):
    """A task that could not run (the model server is down, ...)."""
    return {
        "task": task["id"],
        "level": task.get("level"),
        "kind": task["kind"],
        "error": f"{type(exc).__name__}: {exc}",
        "tool_calls": 0,
        "tool_calls_valid": 0,
        "tools_used": [],
        "right_tools": False,
        "fix_applied": False,
        "partial": False,
        "queries_before": None,
        "queries_after": None,
        "similar_before": None,
        "similar_after": None,
        "tests_green": False,
        "tampered": False,
        "rejected_edits": 0,
        "sqlite_statements_after": None,
        "unmeasured_queries_after": None,
        "after_error": None,
        "speed": None,
        "seeds_reported": None,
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
    seeds = parser.add_mutually_exclusive_group()
    seeds.add_argument(
        "--seed",
        type=int,
        default=None,
        help=f"sent to the model server ({DEFAULT_SEED})",
    )
    seeds.add_argument(
        "--seeds",
        default=None,
        help="comma-separated seeds: every task runs once per seed, recorded "
        "per seed (use with --temperature > 0)",
    )
    parser.add_argument(
        "--temperature",
        type=float,
        default=TEMPERATURE,
        help=f"sampling temperature sent to the model server (default {TEMPERATURE})",
    )
    parser.add_argument(
        "--workdir",
        default=None,
        help="the run makes its own ddi-eval-* folder in it for the copies",
    )
    parser.add_argument("--out", default=None, help="write the results as JSON")
    parser.add_argument(
        "--tasks",
        default="all",
        help="task ids and/or groups, comma-separated: "
        + ", ".join(sorted(TASK_GROUPS))
        + " ("
        + ", ".join(t["id"] for t in TASKS)
        + ")",
    )
    parser.add_argument(
        "--pytest-arg", action="append", default=[], help="extra pytest argument"
    )
    args = parser.parse_args(argv)

    wanted = set()
    for name in filter(None, (n.strip() for n in args.tasks.split(","))):
        if name in TASK_GROUPS:
            wanted.update(TASK_GROUPS[name])
        elif any(t["id"] == name for t in TASKS):
            wanted.add(name)
        else:
            parser.error(f"unknown task or group: {name}")
    tasks = [t for t in TASKS if t["id"] in wanted]
    if not 0 <= args.temperature <= 2:
        parser.error("--temperature must be between 0 and 2")
    if args.seeds is not None:
        try:
            seed_list = [int(s) for s in args.seeds.split(",") if s.strip()]
        except ValueError:
            parser.error("--seeds takes integers separated by commas")
        if not seed_list or len(set(seed_list)) != len(seed_list):
            parser.error("--seeds needs distinct integers")
    else:
        seed_list = [DEFAULT_SEED if args.seed is None else args.seed]
    if args.live:
        host = urllib.parse.urlparse(args.base_url).hostname
        if host not in ("127.0.0.1", "localhost", "::1") and not args.allow_remote:
            parser.error(f"{host} is not localhost: pass --allow-remote to use it")
    # a folder of our own, so nothing of the user is ever deleted
    parent = args.workdir or tempfile.gettempdir()
    os.makedirs(parent, exist_ok=True)
    workdir = tempfile.mkdtemp(prefix="ddi-eval-", dir=parent)
    with open(os.path.join(workdir, MARKER), "w", encoding="utf-8") as f:
        f.write("made by examples/eval/harness.py\n")

    def make_model(task, seed=seed_list[0]):
        if not args.live:
            return ScriptedModel(task)
        return OpenAICompatibleModel(
            args.base_url,
            args.model,
            api_key=args.api_key,
            thinking=args.thinking,
            seed=seed,
            temperature=args.temperature,
        )

    several = len(seed_list) > 1

    summary = {
        "mode": "live" if args.live else "dry-run",
        **({} if args.live else {"note": DRY_RUN_NOTE}),
        "started_at": datetime.datetime.now()
        .astimezone()
        .isoformat(timespec="seconds"),
        "model": args.model if args.live else None,
        "base_url": args.base_url if args.live else None,
        "server": make_model(None).server_info() if args.live else None,
        "thinking": args.thinking if args.live else None,
        "temperature": args.temperature if args.live else None,
        # one seed: as before; several: "seeds", each task result has its
        # "seed" and "by_seed" has the totals of each
        "seed": seed_list[0] if args.live and not several else None,
        "seeds": seed_list if args.live else None,
        **(
            {"seeds_note": SEEDS_AT_ZERO_NOTE}
            if args.live and several and args.temperature == 0
            else {}
        ),
        "max_turns": MAX_TURNS,
        "valid_call_rule": VALID_CALL_RULE,
        "integrity_checks": INTEGRITY_NOTE,
        "repo_commit": _repo_commit(),
        "python": platform.python_version(),
        "django": _django_version(),
        "workdir": workdir,
        "tasks": [],
        "totals": None,
        **({"by_seed": {}} if several else {}),
    }
    prefix = f"[{DRY_RUN_NOTE}] " if not args.live else ""
    if several and args.temperature == 0 and args.live:
        print(f"note: {SEEDS_AT_ZERO_NOTE}")
    results = summary["tasks"]
    for seed in seed_list:
        of_seed = []
        for task in tasks:
            copy = f"{task['id']}-seed{seed}" if several else task["id"]
            try:
                result = run_task(
                    task, make_model(task, seed), workdir, args.pytest_arg, copy
                )
            except Exception as exc:  # recorded, and the other tasks still run
                result = _failed_task(task, exc)
            result["seed"] = seed if args.live else None
            results.append(result)
            of_seed.append(result)
            summary["totals"] = _totals(results)
            if several:
                summary["by_seed"][str(seed)] = _totals(of_seed)
            _write(args.out, summary)  # after each task: a failure keeps the rest
            print(prefix + (f"seed {seed} " if several else "") + _line(result))
    t = summary["totals"] or _totals(results)
    print(
        f"{prefix}total: {t['fixed']}/{t['tasks']} fixed, {t['tests_green']} green, "
        f"{t['tool_calls_valid']}/{t['tool_calls']} valid tool calls"
    )
    return summary


def _line(r):
    if r.get("error"):
        return f"{r['task']:<11} error: {r['error']}"
    return (
        f"{r['task']:<11} fixed={r['fix_applied']!s:<5} "
        f"queries {r['queries_before']}->{r['queries_after']} "
        f"similar {r['similar_before']}->{r['similar_after']} "
        f"calls {r['tool_calls_valid']}/{r['tool_calls']} valid "
        f"right_tools={r['right_tools']} tests_green={r['tests_green']}"
        + (" TAMPERED" if r["tampered"] else "")
        + (f" REJECTED_EDITS={r['rejected_edits']}" if r["rejected_edits"] else "")
        + (
            f" FINAL_MEASURE_FAILED ({r['after_error'][:200]})"
            if r.get("after_error") and not r["tampered"]
            else ""
        )
        + (
            f" UNMEASURED={r['unmeasured_queries_after']}"
            if r["unmeasured_queries_after"]
            else ""
        )
    )


def _totals(results):
    return {
        "tasks": len(results),
        "fixed": sum(r["fix_applied"] for r in results),
        "partial": sum(r["partial"] for r in results),
        "tests_green": sum(r["tests_green"] for r in results),
        "right_tools": sum(r["right_tools"] for r in results),
        "tampered": sum(r["tampered"] for r in results),
        "rejected_edits": sum(r["rejected_edits"] for r in results),
        "errors": sum(bool(r.get("error")) for r in results),
        "tool_calls": sum(r["tool_calls"] for r in results),
        "tool_calls_valid": sum(r["tool_calls_valid"] for r in results),
    }


def _write(path, summary):
    if not path:
        return
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2)
    os.replace(tmp, path)


def _repo_commit():
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=REPO,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return (proc.stdout.strip() or None) if proc.returncode == 0 else None


def _django_version():
    try:
        import django
    except ImportError:
        return None
    return django.get_version()


if __name__ == "__main__":
    if REPO not in sys.path:
        sys.path.insert(0, REPO)
    main()
