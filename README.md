# django-dev-insights

[![PyPI version](https://badge.fury.io/py/django-dev-insights.svg)](https://badge.fury.io/py/django-dev-insights)
[![CI](https://github.com/josetorquato/django-dev-insights/actions/workflows/ci.yml/badge.svg)](https://github.com/josetorquato/django-dev-insights/actions/workflows/ci.yml)

Lightweight, real-time performance diagnostics for Django development — per-request metrics printed to your console, emitted as structured JSON, or viewed in a built-in HTML panel.

---

## Why this project

In real-world Django apps a single view can inadvertently issue dozens or hundreds of SQL queries. Finding the source of those queries is time-consuming. `django-dev-insights` gives you an immediate, per-request snapshot so you can find and fix hot spots during development.

**Real results:**

- Page load reduced from **28s → 1.8s** by identifying and removing 200+ duplicated queries.
- Page load reduced from **8s → 0.3s** by locating an N+1 pattern visible only with large datasets.

---

## Features

- **Per-request metrics**: total time, DB time, query count.
- **Duplicate and similar SQL detection** — exact duplicates (same SQL, same parameters) and *similar* queries (same normalized SQL, different parameters: the classic N+1), with the file and line that ran them when tracebacks are on.
- **Slow query detection** (configurable threshold) with optional stack traces.
- **Connection collector**: detects setup queries (`SET search_path`, `SELECT VERSION`) and connection reopens.
- **Template collector**: measures render time of each Django template per request.
- **HTML panel**: browse recent request metrics at `/__devinsights__/` — dark theme, severity colors, expandable detail rows, path filtering.
- **Path filtering**: skip noisy requests (`/static/`, `/favicon.ico`) via `EXCLUDE_PATHS`.
- **CI guard (pytest)**: a per-view query baseline, versioned in your repo, that only tightens — a request that runs more queries, more N+1-like repeats or more template renders than the baseline fails the test.
- **Suggested fix**: an N+1 group that comes from following a relation gets the `select_related` / `prefetch_related` that removes it, read from your models.
- **MCP server for coding agents**: `measure` a test, `compare` before and after a fix, list the `heavy_requests` of the dev server.
- **Machine-readable measurements**: a JSON report from pytest and a JSON Lines request log from the dev server (both opt-in).
- **Two output modes**: colored `text` for interactive development and structured `json` for logs/CI.
- **Logging integration**: emit JSON to Python's `logging` system with optional file rotation.

---

## Installation

```bash
pip install django-dev-insights
pip install "django-dev-insights[mcp]"     # with the MCP server for coding agents
```

The MCP server, the JSON report, the request log and the suggested fixes need **0.5.0 or newer**. The CI guard (pytest plugin) and the similar-query count need **0.4.0 or newer**. Upgrading from 0.3? See the "Upgrading from 0.3" notes in [CHANGELOG.md](https://github.com/JoseTorquato/django-dev-insights/blob/main/CHANGELOG.md). On Django older than 4.2, pin Django (or `django-dev-insights<0.4`) first: otherwise pip upgrades Django to install 0.4.

**Compatibility:** Python 3.10–3.13 and Django 4.2, 5.0, 5.1, 5.2, 6.0 and 6.1 — every one of these Django versions and Python versions is exercised in CI.

---

## Quickstart

Add the middleware to `settings.py` — place it high in the stack to measure the full request lifecycle:

```python
# settings.py
MIDDLEWARE = [
    'dev_insights.middleware.DevInsightsMiddleware',
    # ... other middleware
]
```

Run `python manage.py runserver` and you will see per-request reports in your console (requires `DEBUG = True`).

---

## HTML Panel

Browse recent request metrics in a visual dashboard:

```python
# urls.py
from django.urls import include, path

urlpatterns = [
    path('__devinsights__/', include('dev_insights.urls')),
    # ... your other urls
]
```

Then visit `http://localhost:8000/__devinsights__/` in your browser.

The panel shows a table of recent requests with:
- Severity indicators (green/yellow/red) based on configurable thresholds
- Click on any row to expand duplicate queries, slow queries, and template details
- Filter by path to focus on specific endpoints
- Only available when `DEBUG = True`

---

## Output modes

### Text output (default)

Colored, human-readable lines with expandable detail sections (paths always with `/`, also on Windows):

```
[DevInsights] Path: /users/45 | Total Time: 4821.37ms | DB Queries: 36 | DB Time: 4120.5ms | !! DUPLICATES: 12 !! | !! SIMILAR (N+1?): 30 !!
    [Duplicated SQLs]:
      -> (4x) SELECT "users"."id", ...
         Traceback:
app/views.py:123 in user_detail -> User.objects.filter(...)
    [Similar SQLs (same query, different params)]:
      -> (26x) SELECT "orders"."id", ... WHERE "orders"."user_id" = ?
         at app/views.py:131 in user_detail
    [Slow Queries (> 100ms)]:
      -> [732.1ms] SELECT "reports"."id", ...
    [Templates]: 3 rendered in 45.2ms
      -> [30.1ms] templates/base.html
      -> [12.0ms] templates/users/detail.html
```

In the middleware, the `Traceback:` and `at file:line` lines only appear with `ENABLE_TRACEBACKS = True` (default `False`). With the default, you still get the counts and the SQL, without the origin. `QueryRecorder` and the CI guard always capture the origin.

### JSON output

Structured payload per request — useful for logs, CI, or tooling:

```json
{
  "path": "/api/users/",
  "total_time_ms": 281.93,
  "db_metrics": {
    "query_count": 12,
    "total_db_time_ms": 266.0,
    "duplicate_query_count": 0,
    "duplicate_sqls": [],
    "similar_query_count": 0,
    "similar_sqls": [],
    "slow_queries": []
  },
  "connection_metrics": {
    "total_setup_query_count": 1,
    "setup_queries": {
      "default": [{"sql": "SET search_path = 'public'"}]
    }
  },
  "template_metrics": {
    "template_count": 2,
    "total_render_time_ms": 15.3,
    "templates": [
      {"name": "base.html", "time_ms": 10.1},
      {"name": "home.html", "time_ms": 5.2}
    ]
  }
}
```

---

## Configuration

All settings go in `DEV_INSIGHTS_CONFIG` in your `settings.py`. Defaults shown below:

```python
DEV_INSIGHTS_CONFIG = {
    # Thresholds for severity colors (text mode) and panel indicators
    'THRESHOLDS': {
        'total_time_ms': {'warn': 1000, 'crit': 3000},
        'query_count': {'warn': 20, 'crit': 50},
        'duplicate_query_count': {'warn': 5, 'crit': 10},
    },
    'SLOW_QUERY_THRESHOLD_MS': 100,

    # Stack traces for slow/duplicate/setup queries (adds overhead)
    'ENABLE_TRACEBACKS': False,
    'TRACEBACK_DEPTH': 5,

    # Collectors to enable
    'ENABLED_COLLECTORS': ['db', 'connection'],  # add 'template' to enable

    # Output
    'OUTPUT_FORMAT': 'text',        # 'text' or 'json'
    'DISPLAY_LIMIT': 100,           # max items per list
    'JSON_PRETTY': True,
    'JSON_INDENT': 2,

    # Logging integration
    'OUTPUT_LOGGER_NAME': None,     # logger name for JSON output
    'OUTPUT_LOG_FILE': None,        # auto-attach FileHandler if logger has no handlers

    # Path filtering
    'EXCLUDE_PATHS': [],            # e.g. ['/static/', '/favicon.ico']

    # HTML panel
    'PANEL_HISTORY_SIZE': 50,       # number of recent requests to keep in memory
}
```

---

## Collectors

| Collector | Config key | What it does |
|-----------|-----------|--------------|
| **DBCollector** | `'db'` | Query count, DB time, exact duplicates, similar queries (N+1), slow query detection. Optional stack traces, captured when each query runs. |
| **ConnectionCollector** | `'connection'` | Detects setup queries (`SET search_path`, `SELECT VERSION`, `SHOW`) and connection reopens (`[Connection Reopens Detected]`: a connection opened while the request already had one, i.e. closed and opened again during the request, or an open connection replaced by another; opening a closed one once, as on the first request or with `CONN_MAX_AGE = 0`, is not a reopen). |
| **TemplateCollector** | `'template'` | Measures render time of each Django template. Opt-in — add `'template'` to `ENABLED_COLLECTORS`. |

---

## Logging integration

Send structured JSON to your logging system instead of stdout:

```python
# settings.py
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'handlers': {
        'dev_insights_file': {
            'class': 'logging.handlers.TimedRotatingFileHandler',
            'filename': '/var/log/myapp/dev_insights.json',
            'when': 'midnight',
            'backupCount': 7,
            'formatter': 'json_message',
        },
    },
    'formatters': {
        'json_message': {'format': '%(message)s'}
    },
    'loggers': {
        'dev_insights': {
            'handlers': ['dev_insights_file'],
            'level': 'INFO',
            'propagate': False,
        }
    }
}

DEV_INSIGHTS_CONFIG = {
    'OUTPUT_FORMAT': 'json',
    'OUTPUT_LOGGER_NAME': 'dev_insights',
}
```

Or use the simpler auto-attach pattern:

```python
DEV_INSIGHTS_CONFIG = {
    'OUTPUT_FORMAT': 'json',
    'OUTPUT_LOGGER_NAME': 'dev_insights',
    'OUTPUT_LOG_FILE': '/var/log/myapp/dev_insights.json',
}
```

---

## Multi-tenant / django-tenants

If you use `django-tenants`, place the tenant middleware **before** DevInsights to avoid repeated `SET search_path` queries:

```python
MIDDLEWARE = [
    'django_tenants.middleware.main.TenantMainMiddleware',
    'dev_insights.middleware.DevInsightsMiddleware',
    # ...
]
```

Enable `ENABLE_TRACEBACKS` temporarily to locate the code path causing repeated schema switches.

---

## Duplicates vs. similar queries

- **Duplicates** (`duplicate_query_count`): the very same SQL, parameters included, ran more than once. Same meaning as in 0.3.
- **Similar** (`similar_query_count`): queries with the same *signature* — literals and parameters replaced by `?`, `IN (...)` lists of any size collapsed — ran more than once. This is what catches the classic N+1 (`for book in books: book.author`), where each query differs only in the id. Every duplicate is also similar.

The signature is built from the SQL text, not from the ORM, so it also groups `raw()` queries and SQL issued by third-party code.

### Where the origin points

The origin is the innermost frame of *your* code when the query ran. Frames from Django, from this library and from anything under `site-packages` / `dist-packages` are skipped. That has two consequences:

- **N+1 triggered from a template** (`{{ book.author.name }}` in a loop): the query runs while Django renders, so the origin is the line in your view that calls `render(...)`, not the line in the `.html` file.
- **Your own code installed as a regular package** (in `site-packages`) is skipped like any other dependency: the origin falls back to the first frame outside it, which is usually the view that called it. If nothing of yours is on the stack, there is no origin. Editable installs (`pip install -e`) live outside `site-packages` and are reported normally.

### Suggested fix: `select_related` or `prefetch_related`

When a group of similar queries comes from following a relation in a loop, the output says which call removes it:

```
    [Similar SQLs (same query, different params)]:
      -> (3x) SELECT "shop_author"."id", "shop_author"."name" FROM "shop_author" WHERE "shop_author"."id" = ? LIMIT ?
         at shop/views.py:16 in books
         try Book.objects.select_related("author") on the queryset that loads the rows
```

It is a hint ("try"), not a verdict: check the result with the numbers before and after.

It is read from your models (`_meta`), matching the table and column the repeated query filters on:

| Repeated query filters… | Relation | Suggestion |
|---|---|---|
| a table by its primary key | ForeignKey or OneToOne to it | `select_related("field")` |
| a table by one of its unique FK columns | reverse OneToOne | `select_related("accessor")` |
| a table by one of its FK columns | reverse ForeignKey | `prefetch_related("accessor")` (e.g. `book_set`) |
| a many-to-many table by one of its two columns | ManyToMany, either side | `prefetch_related("field")` |

It suggests only when **the line of your code that ran the query names the relation** (`book.author`, `author.book_set`, `book.tags`). The shape of the query alone is not enough: `Author.objects.get(pk=i)` or `Book.objects.filter(author_id=i).count()` in a loop look the same and are not fixed by `select_related` / `prefetch_related`. So there is no suggestion when:
- the query does not have one of these shapes (raw SQL, a filter on another column), or is a `COUNT` / `EXISTS`;
- the table or column is not a model's;
- **there is no origin line, or it names none of the candidate relations**. That includes an N+1 triggered from a **template** (`{{ book.author.name }}` in a loop): its origin is the `render(...)` line in the view, so it gets no suggestion. Missing a fix is better than a wrong one;
- the line names several relations that need different fixes;
- it would be a `prefetch_related` but the manager runs its own query anyway: the repeated query has more conditions or a `LIMIT`, or the line calls `.filter()`, `.first()`, `.get()`, `.order_by()`, … on it. A prefetch would add a query there, not remove one.

A **chain** on the line is followed back to the rows the loop loads: `note.book.author.name` gives `Note.objects.select_related("book__author")`, `note.book.tags.all()` gives `Note.objects.prefetch_related("book__tags")`. Each step must be a relation in your models; if one is not (an attribute of another object), there is no suggestion. If a step belongs to several models (two models with an `item` FK), the path is the same for all of them and is given without the model: `queryset.select_related("item__author")`. When a chain shows up as several groups (`item`, `item__author`, `item__author__profile`), they all get the longest path.

One group can come from **several lines** (a serializer that reads `review.writer` and `review.editor`, two FKs to the same table, so the same query). The origin of the first 50 queries of each group is recorded (in a loop the lines repeat from the first iterations on), and then of the 64th, 128th, 256th…, so a line that only shows up late is still seen at a few stack walks' cost. When some queries of a group have no origin, the suggestion says so (`suggestion.origins_sampled`: `queries`, `with_origin`, and "other lines may run it too, measure again after the fix" in the text): a line that never got sampled may still run the query. The fixes of all lines are merged, on the model all lines have in common, `Review.objects.select_related("writer", "editor")`, and if one of the lines names no relation there is no suggestion: a fix that covers half of the N+1 is not offered.

The groups of one request are also looked at together:
- **a loop inside another one** (`for book in author.book_set.all(): book.tags.all()`, whose queries interleave in the request) gives one path from the outer rows, `Author.objects.prefetch_related("book_set__tags")`. Two loops one after the other are not merged;
- **a deferred foreign key** (`Book.objects.only("title")`, then `book.author`): Django loads `author_id` row by row, and `select_related("author")` on that queryset would raise "cannot be both deferred and traversed", so there is no suggestion. Add the relation to `only()` (`only("title", "author__name").select_related("author")`).

The query that **loaded the rows** is checked too. It is the last `SELECT` before the N+1 on the table of the model the fix is for (or, for a fix without a model, of any model that has the first field of the path), skipping the N+1 groups, `COUNT` / `EXISTS` and `LIMIT 1`. How Django ran it is read from Django's own frames when it was recorded (`loaded_by` on the query: `iterator` with its `chunk_size`, `prefetch` with its lookup, level, options and the model it ran for), not from the text of your code. The same is recorded on both paths: `QueryRecorder` (pytest plugin, CI guard) and the middleware (`DEBUG` with `ENABLE_TRACEBACKS`, attached by `sql_trace` to `connection.queries`), so both give the same suggestions. When that query cannot be found, or was recorded without knowing how Django ran it, there is no suggestion: none is better than a wrong one.
- a `union()` / `intersection()` / `difference()` (`UNION`, `INTERSECT`, `EXCEPT` in its SQL): Django refuses `select_related` / `prefetch_related` after it (`NotSupportedError`), so there is no suggestion. Apply the fix to each queryset before combining them;
- read by `.iterator()` without `chunk_size`, on the same line or not: `prefetch_related` is ignored there (Django 4.2) or raises (newer versions), so there is no `prefetch_related` suggestion; with `chunk_size` it is given, and `select_related` always is;
- rows **loaded by a `prefetch_related`** (`for author in Author.objects.prefetch_related("reviews_written")`, then `review.editor` for each review): the fix goes inside the prefetch, on the queryset that ran it, `Author.objects.prefetch_related(Prefetch("reviews_written", queryset=Review.objects.select_related("editor")))`. The inner queryset is also in `suggestion.queryset`, and `suggestion.relation` is the inner fix's. It works the same through a ManyToMany and for a lookup with several steps (`Book.objects.prefetch_related(Prefetch("author__reviews_written", ...))`). Your `Prefetch` is rebuilt only when nothing of it is lost: a plain lookup, or a `to_attr` (kept, also in `suggestion.to_attr`). When it has its own `queryset` (a filter, an order), or the rows are an intermediate step of a longer lookup, there is no suggestion: add the `select_related` to your `Prefetch` queryset yourself.

Last, every suggestion must build a query without errors (the `select_related` is compiled to SQL, never executed; `prefetch_related` paths are checked in the models), or it is dropped.

When the named candidates all need the same fix (two models with an `author` FK), the suggestion is given without the model: `queryset.select_related("author")`. A ForeignKey to a proxy model is handled like one to the concrete model. A `unique=True` ForeignKey is still a manager on the other side, so its reverse gets `prefetch_related`; only a `OneToOneField` gets `select_related` in reverse.

It appears in the text output, in the JSON output and panel (`similar_sqls[].suggestion`: `method`, `model`, `field`, `fields`, `relation`, `code`, and `queryset` for a `Prefetch`), in the pytest JSON report and in the CI guard's failure message.

## Recording queries without DEBUG

```python
from dev_insights.recorder import QueryRecorder

with QueryRecorder() as rec:
    client.get("/books/")

metrics = rec.metrics()
metrics["similar_query_count"]       # e.g. 10
metrics["similar_sqls"][0]["origin"] # {"file": "shop/views.py", "line": 12, "func": "book_list"}
```

`QueryRecorder` uses `connection.execute_wrapper`, so it works with `DEBUG = False` (Django's test runner and pytest-django force it). It records queries from the current thread, on every database alias. The origin — the innermost frame of your code, skipping Django, this library and installed packages — is captured when the query runs, for the first 50 executions of each signature (then the 64th, 128th, 256th…).

On Python 3.11 and older, a query run inside a list, dict or set comprehension shows the comprehension as the function (`in <listcomp>`, `<dictcomp>`, `<setcomp>`); the file and line are still the comprehension's line in your code. From Python 3.12 comprehensions are inlined and the enclosing function is shown.

## CI guard: a per-view query baseline that only tightens

The package ships a pytest plugin (auto-registered, inert until a test uses it).

**Requirements:** `pytest`, and Django configured for the tests: usually [pytest-django](https://pytest-django.readthedocs.io/) with `DJANGO_SETTINGS_MODULE` set (in `pytest.ini` / `pyproject.toml` or in the environment). A `conftest.py` that configures Django yourself works too. Neither is a dependency of this package: install them in your test environment (`pip install pytest pytest-django`).

Mark the tests that exercise your views:

```python
import pytest

@pytest.mark.dev_insights
def test_order_list(client):          # pytest-django's client, or django.test.Client()
    client.get("/orders/")
```

The marker also works on classes, including `django.test.TestCase` subclasses. Every request made through Django's test client during a marked test is measured **per view** (HTTP method + URL name):

| metric | meaning |
|---|---|
| `queries` | total SQL queries of the request |
| `similar_queries` | queries that share a normalized signature with another query of the same request — N+1 suspects |
| `templates` | number of template renders (a count, not a time) |

Record the baseline once and commit it:

```bash
pytest --dev-insights-update-baseline
git add dev_insights_baseline.json
```

```json
{
  "version": 1,
  "views": {
    "GET orders:detail": {"queries": 4, "similar_queries": 0, "templates": 3},
    "GET orders:list": {"queries": 3, "similar_queries": 0, "templates": 2}
  }
}
```

One view per line, so a change in the baseline is a one-line diff in the pull request.

From then on, plain `pytest`:

- **gets worse → the test fails**, with everything in one message:

  ```
  dev-insights: GET orders:list got worse than the baseline (dev_insights_baseline.json)
    queries: 3 -> 26
    similar queries (N+1 suspects): 0 -> 23
    most repeated query (23x): SELECT ... FROM "customer" WHERE "customer"."id" = ? LIMIT ?
      at orders/views.py:41 in order_list
    If this is intended, update the baseline: pytest --dev-insights-update-baseline
  ```
- **gets better → passes**, and the end of the run lists the views that can be tightened;
- **a view with no baseline → fails**, so a new endpoint cannot slip in unmeasured. While adopting the guard on many tests at once, `--dev-insights-new-view=warn` (or the ini key `dev_insights_new_view = warn`) lists them at the end of the run instead of failing.

The baseline holds, per view, the worst request seen in the run (a view hit by several tests is held to its heaviest one). Raising a number means running the update and committing the diff, which is what a reviewer sees.

**Keeping the baseline honest**

- **Run the update on the whole suite.** An update on a partial run (`-k`, `-m`, file or test ids, `--lf`, `-x`) adds new views and raises worse ones, but **never lowers** a view and says `PARTIAL RUN` at the end: a subset of the tests may not reach a view's heaviest request.
- **Views that no longer exist** stay in the file until you prune them, on a full run: `pytest --dev-insights-update-baseline --dev-insights-prune`.
- **Use the same database backend locally and in CI.** SQLite and PostgreSQL can differ in query counts for the same code (savepoints, `RETURNING`, bulk operations). Generate the baseline where CI runs, or with the same backend.

**Caches and test order**

A view that reads from a process-wide cache runs fewer queries once another test has warmed it, so the same test could pass in one order and fail in another. That is the worst thing a CI guard can do. Every measured request therefore starts with Django's own caches cleared: `ContentType` (used by generic relations, permissions and the admin log) and `Site`. Your project's caches need the same treatment. List a function that clears each one:

```ini
# pytest.ini / [tool.pytest.ini_options]
[pytest]
dev_insights_clear_caches =
    myproject.settings_cache.clear
    catalog.cache.reset_category_tree
```

Each function is called before every measured request. If you use Django's cache framework (`django.core.cache`) in views, clear it the same way (for example a small function that calls `cache.clear()`), or use `DummyCache` in test settings.

Options:

| option / ini key | what it does |
|---|---|
| `--dev-insights-update-baseline` | write the measured numbers instead of comparing |
| `--dev-insights-prune` | with the update, on a full run: drop views no test hit |
| `--dev-insights-baseline=PATH` / `dev_insights_baseline` | baseline file (default `dev_insights_baseline.json` in the rootdir) |
| `--dev-insights-new-view=fail\|warn` / `dev_insights_new_view` | a view without a baseline fails (default) or only warns |
| `dev_insights_clear_caches` (ini) | functions that clear your caches before each measured request |

Disable the plugin entirely with `-p no:dev_insights`.

Where the query came from: the `at file:line` in a failure is the innermost frame of your code. For an N+1 triggered while rendering a template, that is the `render(...)` line in the view, not the line in the `.html` file.

Template **render time** is deliberately not in the baseline: it varies between CI machines. The count is deterministic.

Limits: requests are measured on the thread that runs the test (Django's sync test client). `AsyncClient` and `live_server` requests are not measured. Run `--dev-insights-update-baseline` without `pytest-xdist` (`-n`). Checking works with it, and the end-of-run notes (improvements, views without a baseline) are collected from the workers and printed once.

### GitHub Actions

```yaml
name: tests
on: [pull_request]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - run: pip install -r requirements.txt "django-dev-insights>=0.4" pytest pytest-django
      # fails the job if any marked view runs more queries, more N+1 repeats
      # or more template renders than dev_insights_baseline.json allows
      - run: pytest
```

## Machine-readable measurements (for tools and coding agents)

Two opt-in files give other tools (a CI step, an editor, an agent) the queries that were **measured**, not guessed from the code.

> **Personal data.** Both files contain SQL **with its parameters** (emails, names, ids…). They are written only when you ask, to a local path you choose, and never sent anywhere by this package. Keep them out of version control (`.gitignore`) and do not share them.

### JSON report from pytest

```bash
pytest --dev-insights-report=dev_insights_report.json
```

Written once per run (with `pytest-xdist`, by the controller, with the tests of every worker), for the tests that use `@pytest.mark.dev_insights`:

```json
{
  "version": 1,
  "baseline_file": "dev_insights_baseline.json",
  "tests": [{
    "nodeid": "tests/test_books.py::test_book_list",
    "outcome": "failed",
    "requests": [{
      "view": "GET shop:books",
      "metrics": {"queries": 4, "similar_queries": 3, "templates": 4,
                  "slow_queries": 0, "duplicate_queries": 0, "db_time_ms": 0.21},
      "comparison": {"status": "worse",
                     "baseline": {"queries": 1, "similar_queries": 0, "templates": 4},
                     "changes": {"queries": {"baseline": 1, "now": 4}, "...": "..."}},
      "similar": [{"signature": "SELECT ... WHERE \"shop_author\".\"id\" = ? LIMIT ?",
                   "count": 3, "example": "SELECT ... = 1 LIMIT 21",
                   "where": "shop/views.py:16", "origin": {"...": "..."}}],
      "slow": [],
      "queries": [{"signature": "...", "count": 3, "time_ms": 0.05,
                   "example": "...", "where": "shop/views.py:16"}]
    }]
  }],
  "views": {"GET shop:books": {"max": {"queries": 4, "...": 0},
                              "tests": ["..."], "comparison": {"status": "worse"}}}
}
```

- `comparison.status`: `new` (no baseline), `worse`, `better` or `same`, against the baseline file. The report is written in every mode, including `--dev-insights-update-baseline`.
- `queries`: every query of the request, grouped by signature, most executed first, with the first SQL as executed and the project line that ran it (`where`, always with `/`).

### JSON Lines request log from the dev server

```python
# settings.py (development only)
DEV_INSIGHTS_LOG_FILE = BASE_DIR / ".dev_insights" / "requests.jsonl"
DEV_INSIGHTS_LOG_MAX_BYTES = 5 * 1024 * 1024   # default; then rotated to requests.jsonl.1
```

Off by default, and meant for **one process, the dev server** (the write lock is per process: with several workers, e.g. gunicorn, the rotation can race). With it, the middleware (which only runs with `DEBUG = True`) appends one line per request: time, method, path, view, status, total time, queries, similar queries, slow queries, DB time, the similar and slow queries with `where`, and the template count when the template collector is on. When the next line would pass `DEV_INSIGHTS_LOG_MAX_BYTES`, the file becomes `requests.jsonl.1` (replacing the previous one) and a new file starts. If the file cannot be renamed (on Windows, while another program has it open), lines keep going to the current file and the rotation is retried on the next request: no line is lost. A reader that keeps the file open on Windows therefore delays the rotation; open, read and close it instead of following it (`tail -f`). Origins in this log need `ENABLE_TRACEBACKS = True`, as in the text output.

## MCP server for coding agents

An MCP server gives an agent (Claude Code, Cursor, a local model behind an OpenAI-compatible API) the queries **measured** by this package, so it can measure, fix an N+1 and prove the gain with the numbers before and after.

The same measurement that gates your CI is what the agent reads: queries counted in your tests, per view, against a baseline versioned in your repo. The agent fixes the N+1 and proves the improvement by running the test, not by clicking through the app.

```bash
pip install "django-dev-insights[mcp]"     # the official MCP Python SDK (mcp>=1.2)
```

**Requirements:** `measure` runs your tests with the CI guard, so the project needs what the guard needs: `pytest`, `pytest-django` (or a `conftest.py` that configures Django) and `DJANGO_SETTINGS_MODULE`, installed in the Python that runs the tests (`--python`, by default the server's own). The `[mcp]` extra does **not** install them: they belong to your project's test environment, which usually pins them already, and an extra cannot know whether you configure Django with pytest-django or your own `conftest.py`. If one is missing, `measure` says so first, with the command to install it.

Claude Code, from the project root:

```bash
claude mcp add dev-insights -- django-dev-insights-mcp --project-root . --log-file .dev_insights/requests.jsonl
```

Any MCP client (`.mcp.json`, Cursor, …):

```json
{"mcpServers": {"dev-insights": {
  "command": "django-dev-insights-mcp",
  "args": ["--project-root", ".", "--log-file", ".dev_insights/requests.jsonl"]
}}}
```

Tools:

| Tool | What it does |
|---|---|
| `measure(nodeid)` | Runs one test (`tests/test_books.py::test_list`, marked `@pytest.mark.dev_insights`) with `--dev-insights-report` and returns a `measurement_id` plus, per request: metrics, comparison with the baseline, the similar (N+1) groups with `where` (`file:line`) and the suggested fix, and slow queries. |
| `compare(before_id, after_id)` | Two measurements: per view, before / after / delta of each metric, the N+1 groups fixed and the ones remaining, and an `overall` (`better`, `worse`, `same`). With `after_id="baseline"`: one measurement against the baseline file. |
| `heavy_requests(limit, sort_by)` | The heaviest recent requests of the dev server, read from `DEV_INSIGHTS_LOG_FILE` (and its `.1` rotation). |

Options: `--project-root` (default: current directory; the server runs pytest there, and `where` paths are relative to it), `--log-file`, `--data-dir` (default `.dev_insights`; the measurements go to its `measurements/` subfolder, the only place the server writes or deletes; the project root, a folder above it, or a `measurements/` folder with other files are refused), `--keep` (measurements kept, default 50; each is two files with the server's own names, the oldest are removed and nothing else is ever touched), `--python` (the interpreter that runs pytest), `--timeout` (seconds, default 300; on timeout the whole process tree, pytest-xdist workers included, is killed at once), `--pytest-arg` (repeatable).

Errors (an invalid node id, a test that matches nothing, a test that failed before calling a view, an unknown measurement) come back as MCP tool errors (`isError: true`) with a message meant for the agent, including the end of the pytest output when there is one. `heavy_requests` reads only the last 8 MB of each log file.

Safety:
- it **only reads** the configured log file and the measurements it wrote. It opens, reads and closes the log on each call and never keeps it open: on Windows, a reader that keeps the file open delays the rotation, and the log grows past `DEV_INSIGHTS_LOG_MAX_BYTES`;
- it **only runs** `python -m pytest <node id>` for a test file inside the project root, with a timeout. A node id that starts with `-` (a pytest option) or `@` (an arguments file), an absolute path, a drive (`C:`) or a UNC path (`//host/share`), or one that points outside the root is refused, before the disk is touched;
- the tests it runs **inherit the environment of the MCP client** that started it (variables such as `DJANGO_SETTINGS_MODULE` or database URLs): start it from the environment you would run `pytest` in;
- it opens **no network connection**: the client talks to it over stdio.

Measurements contain SQL with its parameters. The server writes a `.gitignore` (`*`) inside `<data-dir>/measurements/` with the first measurement, so they stay out of version control.

### How it relates to other tools

- **`assertNumQueries` (Django) and `django_assert_num_queries` / `django_assert_max_num_queries` (pytest-django)** check one block against a number you write by hand in each test. The guard keeps the numbers in one generated file, per view, plus similar queries and template renders, and lets them go down without editing tests.
- **[django-zeal](https://github.com/taobojlen/django-zeal)** detects N+1 at the ORM level (it knows it was `Book.author` in a loop) and raises immediately. Use it together with this guard: zeal catches the N+1 pattern; the guard catches a view that got heavier than it was, in any SQL — `raw()`, managers, third-party code — and shows where it ran.
- **[django-perf-rec](https://github.com/adamchainz/django-perf-rec)** records the full list of queries per test and fails on any change. The guard records three numbers per view and fails only when one goes up.

### Example project and agent evaluation

The repository (not the package) has a small Django project with eight planted N+1s (four basic ones: ForeignKey, ManyToMany, reverse ForeignKey and template; four harder ones: nested loops, a `Prefetch` with its own queryset, a paginated page and a model property), one test each, and a harness that evaluates a model on fixing them with the MCP tools: tool calls, queries before and after, the suite green, tokens per second. See [examples/README.md](https://github.com/JoseTorquato/django-dev-insights/blob/main/examples/README.md).

```bash
pip install -e ".[mcp]" pytest
cd examples/n_plus_one_shop && pytest                       # 8 passed, N+1s included
cd ../.. && python examples/eval/harness.py --dry-run --workdir <dir> --out results.json
```

`--dry-run` (the default) drives the same loop with a scripted agent, no model and no network. With `--live`, the code the model writes is **executed** by pytest: run it in a throwaway account, VM or container.

---

## Tips

- The middleware only runs when `DEBUG = True` — it depends on `connection.queries`. To measure without `DEBUG` (in tests, for example), use `QueryRecorder` (above).
- Keep `ENABLE_TRACEBACKS` disabled by default — enable only when actively debugging.
- Use `EXCLUDE_PATHS` to filter static files and health checks from the output.
- The HTML panel stores metrics in memory only — data is cleared on server restart.

---

## Contributing

Contributions are welcome. Please open an issue or PR with a clear description and tests.

---

## License

MIT — see [LICENSE](https://github.com/JoseTorquato/django-dev-insights/blob/main/LICENSE) for details.
