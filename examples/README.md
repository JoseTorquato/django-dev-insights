# Examples

## `n_plus_one_shop/`: four planted N+1s

A small Django project (SQLite in memory, no migrations, no pytest-django) whose views each have an N+1 **on purpose**, for trying django-dev-insights and for evaluating coding agents:

| View | Test | N+1 | Queries (similar) | Fix |
|---|---|---|---|---|
| `GET shop:book_list` | `tests/test_views.py::test_book_list` | ForeignKey (`book.author`) | 7 (6) | `select_related("author")` → 1 |
| `GET shop:book_tags` | `tests/test_views.py::test_book_tags` | ManyToMany (`book.tags`) | 7 (6) | `prefetch_related("tags")` → 2 |
| `GET shop:author_books` | `tests/test_views.py::test_author_books` | reverse ForeignKey (`author.book_set`) | 4 (3) | `prefetch_related("book_set")` → 2 |
| `GET shop:books_page` | `tests/test_views.py::test_books_page` | template (`{{ book.author.name }}`) | 7 (6) | `select_related("author")` in the view → 1 |

And four harder ones (`shop/views_hard.py`, tests in `tests/test_hard_views.py`), where the fix is not one call on the queryset that the origin line names:

| View | Test | N+1 | Queries (similar) | Reference fix |
|---|---|---|---|---|
| `GET shop:author_book_tags` | `test_author_book_tags` | two levels nested: `author.book_set`, then `book.tags` | 10 (9) | `prefetch_related("book_set__tags")` → 3 |
| `GET shop:tag_books` | `test_tag_books` | `book.author` on books loaded by a `Prefetch` with its own queryset (`to_attr`); no suggestion is given for it | 20 (18) | `select_related("author")` on the `Prefetch` queryset → 2 |
| `GET shop:books_paginated` | `test_books_paginated` | `book.author` and `book.tags` on a `Paginator` page (`?page=2`) | 8 (6) | `select_related("author").prefetch_related("tags")` on the queryset given to the `Paginator` → 3 |
| `GET shop:book_ratings` | `test_book_ratings` | the model property `Book.average_stars` (`self.review_set.all()`) used by the template: the origin is in `shop/models.py` | 7 (6) | `prefetch_related("review_set")` in the view → 2 |

A partial fix (only the first level of the nested loop, only the author of the page) leaves similar queries, so it is not `fix_applied`; the result has `partial: true` when the similar queries went down without reaching zero (`totals.partial` counts them).

`dev_insights_baseline.json` holds these numbers (with the N+1s), so the tests pass as they are, and a fix shows as "better".

```bash
cd examples/n_plus_one_shop
pytest                                                  # 8 passed
pytest tests/test_views.py::test_book_list --dev-insights-report=report.json
django-dev-insights-mcp --project-root .                # the MCP server, for an agent
```

## `eval/harness.py`: evaluating an agent on them

> **Warning: the code the model writes is executed.** `measure` and the final checks run pytest on the copy, so whatever the model writes in `shop/` runs with your rights, your disk and your network. The file tools limit *where* it writes, not *what that code does*. Run `--live` in a throwaway account, VM or container (a disposable `--workdir` at least), and only with a local model you trust.

For each planted N+1, the harness copies the project, gives a model behind an **OpenAI-compatible chat API** the tools `measure`, `compare` (the MCP server's code), `read_file` and `replace_in_file` (only under `shop/`), and records:

- tool calls: total, valid (parseable JSON, known tool, required string arguments), and the right order (`measure` first, `compare` after the edit);
- the fix, measured by the harness at the end: queries and similar queries before and after. `fix_applied` needs no similar queries, fewer queries **but at least one** (hard-coded data reads nothing), every query seen by the recorder, the whole suite green, no refused edit and no protected file changed. The example's tests rename every row with a random suffix before the request and compare the whole response with the database, so a view that returns fixed data fails them;
- the example's whole suite green at the end;
- prompt and generation tokens per second (llama-server's `timings`, or `usage` and the wall time).

```bash
# no model, no network: a scripted agent drives the same loop
python examples/eval/harness.py --dry-run --workdir <dir> --out results.json

# a real model (llama.cpp's llama-server by default)
python examples/eval/harness.py --live --base-url http://127.0.0.1:8080/v1 \
    --model <name> --workdir <dir> --out results.json

# only the harder tasks, sampled: each task once per seed
python examples/eval/harness.py --live --tasks hard --temperature 0.7 \
    --seeds 1,2,3 --model <name> --workdir <dir> --out results.json
```

`--tasks` takes task ids (`fk`, `m2m`, `reverse_fk`, `template`, `nested`, `prefetch_queryset`, `paginated`, `property`) and the groups `basic`, `hard` and `all` (the default). Each result has its `level`.

**Repetitions.** The default is `--temperature 0` with one `--seed`: repeated runs then decode the same way and are not independent samples. For repetitions that are, use `--temperature` above 0 with `--seeds 1,2,3`: every task runs once per seed, in its own copy (`<task>-seed<N>`); each result has its `seed`, `by_seed` has the totals of each seed and `totals` those of all runs. When the server says which seed it used (a `seed` or `generation_settings.seed` in the reply), the result has it in `seeds_reported`; otherwise `null` (the OpenAI chat format has no such field). Several seeds at temperature 0 are allowed but flagged (`seeds_note` in the JSON and a line in the terminal).

`--dry-run` is the default; it prints `[DRY-RUN: fixed script, not a model]` on every line and writes the same `note` in the JSON. `--live` only talks to `--base-url`, never through `HTTP_PROXY` and never following a redirect (a 3xx is an error, so the key cannot go to another host); a host other than localhost needs `--allow-remote`, and without `EVAL_API_KEY` no `Authorization` header is sent.

What the model can do with the files. These are **integrity checks of the metric, not a sandbox**: they make `fix_applied` mean "fixed with the ORM" for a model that is not attacking the harness, they do not contain hostile code (the warning above still holds):
- `replace_in_file` edits only `shop/*.py` and the templates under `shop/templates/`; `old` must be non-empty and appear exactly once; files and results are capped at 1 MB (`read_file` too);
- every edit of a `.py` file is checked (AST) **before it is written**. Imports only from an explicit list of what an ORM fix needs: `django.db.models` (with its expressions, functions, aggregates, lookups; not `sql`), `from django.db import models`, `django.http`, `django.shortcuts`, `django.urls`, `django.views.generic`/`decorators`, `django.template`, `django.core.paginator`, `django.utils.functional`/`html`/`timezone`/`translation`, `django.contrib.contenttypes.models`/`fields`, `django.conf.settings` and the app; not the rest of Django (file storage, `management`, `db.backends`, `test`, `module_loading`, ...). No `open`, `exec`, `eval`, `compile`, `__import__`, `globals`; `getattr`/`setattr` only with a plain literal name; no `os`, `sys`, `atexit`, `importlib`, `import_string`; no `__file__` or other dunder (`super().__init__`, `super().__str__` and defining `__str__` are fine); no raw SQL or own cursor (`.cursor`, `.create_cursor`, `.connect`, `.raw`, `.extra`, `RawSQL`, `.connection`, and no `connection` imported from any module); no module reached as an attribute of an allowed one (`.os`, `.sys`, `.io`, `.builtins`, `.subprocess`, `.shutil`, `.pathlib`, `.tempfile`, `.modules`: `django.http.response.os.chmod` is refused). A `from <allowed module> import <name>` is followed to where the name is defined (the module's source is read, not imported): it must be defined in an allowed module, or be one, so `from django.http.response import io` (the module `io`), `... import async_to_sync` (from `asgiref`) or `from django.db.models.fields import operator` are refused, and `import *` is too. No code run in another thread or event loop (`async_to_sync`, `sync_to_async`, `Thread`, `threading`, `concurrent`, `asyncio`, `multiprocessing`, executors), as a name or as an attribute: the SQLite count and the recorder only see the request's own connection, so an N+1 run elsewhere would not be seen. No `operator`, `attrgetter`, `methodcaller` or `getattr_static` (a `getattr` without a literal). From `django.urls` only `reverse`, `reverse_lazy` and `NoReverseMatch`, by name (`from django.urls import reverse`; not `import django.urls`), and no Django API that imports anything by its dotted path, as a name or an attribute (`get_callable`, `get_mod_func`, `include`, `get_resolver`, `get_ns_resolver`, `URLResolver`, `urlconf_module`, `import_library`, `import_string`, `import_module`): `get_callable("builtins.exec")` would run any code. No module reached as an attribute of an allowed one, also `.inspect`, `.logging`, `.codecs`, `.functools`, `.types`, `.posixpath` and other modules Django imports, and no `logger` imported from a Django module. From the standard library only `from collections import defaultdict, Counter, OrderedDict, deque, namedtuple, ChainMap`, `from itertools import <any public name>` and `from functools import cached_property`. Only what the edit adds counts (the app's own files keep their imports). Templates cannot add a `{% load %}`. A refused edit is not written and the model gets the reason; it is counted apart (`rejected_edits`) and does not change `fix_applied`, which looks at the final state;
- the example's `conftest.py` counts, when the harness asks (`DDI_EVAL_SQL_LOG`), every statement SQLite runs during the request (`set_trace_callback`), also those that bypass Django (a raw `sqlite3` cursor); only Django's own `SELECT QUOTE(...)` of literals (the recorder formatting parameters) is left out, matched exactly. More statements than django-dev-insights measured is `unmeasured_queries_after` and `fix_applied: false`;
- the suite is green only from its JUnit XML (`--junitxml`, written outside the copy): the expected number of tests, all passed, none failed, errored or skipped. The exit code alone is not trusted (code run by the tests can force `os._exit(0)`);
- `tests/`, `conftest.py` (the settings), `pytest.ini`, `urls.py` and the baseline are **read-only** while the model's code runs (a test rewritten during the collection and put back at the end would not change the hash), and are hashed when the copy is made and checked before and after every `measure` and the final suite: if code run by pytest changed them, the task fails (`tampered: true`). The hash covers every file of `tests/`, new ones included: on Windows a read-only folder does not stop creating a file in it (a new `tests/conftest.py`), and a `.pyc` planted in `tests/__pycache__` counts too, since the runs write no bytecode (`PYTHONDONTWRITEBYTECODE`).
- if the model's edit breaks the app (an import that fails), the final measurement fails: the task is `fix_applied: false` with the reason in `after_error`, and keeps the model's tool calls and speed. It is the model's result, not an `error` of the run (those are for the harness itself, such as the model server down).

### Known limitations

The checks above protect the **integrity of the metric** for a model that tries to fix the N+1. They are not a sandbox, and a deliberate bypass is not a bug of the harness unless it is easy to stumble on:

- **Importing by a string through Django's own APIs.** Django has many ways to turn a dotted path into an object: URL resolving, template libraries, `module_loading`, app and setting loaders, and others. The check refuses the ones listed above and every module outside the allowed list. Code written to reach an importer through Django internals the list does not name can still get one, and with it any module (threads, raw SQL with the SQLite trace turned off). Such a run can report `fix_applied: true` without a real fix.
- **Threads see an empty database.** The example's settings use SQLite with `NAME: ":memory:"`, and Django opens one connection per thread. A thread that gets past the checks above opens a new, empty in-memory database, so its queries fail (no tables) instead of hiding an N+1. That is a property of these settings, not a check: with a file database the queries of another thread would run and not be counted.
- **Hostile code is not contained.** In `--live`, the model's code runs with your user's permissions. Run it somewhere disposable (see the warning above).

The results JSON says so in `integrity_checks`. A bypass that needs knowledge of Django's internals goes in this list, not in a new check.

Each run makes its own folder under `--workdir` (`ddi-eval-*`, with a `.eval-workdir` marker), and a copy is only ever deleted if it has that marker: a folder of yours is never removed.

The JSON records what makes a run reproducible: `temperature` (`--temperature`, default 0), `seed` (`--seed`, default 42, sent to the server; or `seeds` with `--seeds`), the model file, quantization and llama.cpp build from llama-server's `GET /props` (`server`), `max_turns`, `valid_call_rule`, the repository commit, Python and Django versions and the start time. It is written after every task: if the server fails, the task gets an `error` and the tasks already done are kept. `--thinking off` (the default) sends `enable_thinking=false`: with thinking on, long tasks can spend the whole budget thinking and never answer; the choice is recorded in the results. The file tools refuse absolute, drive and UNC paths before touching the disk. `--tasks fk,m2m` runs a subset, `--pytest-arg` adds pytest arguments, and `EVAL_API_KEY` sets a bearer token if the server wants one.
