# Changelog

All notable changes to this project are documented in this file.

Format inspired by [Keep a Changelog](https://keepachangelog.com/). Versions follow simple semantic versioning (major.minor.patch).

## [Unreleased]

### Added
- **Four harder tasks in the example project and the evaluation harness** (in the repository, not in the package), where the fix is not one call on the queryset the origin line names: a two-level nested loop (`prefetch_related("book_set__tags")`), books loaded by a `Prefetch` with its own queryset (`select_related` inside it), a `Paginator` page, and a model property used by a template (`Book.average_stars`). Each has a test that compares the response with the database and a tested reference fix. `--tasks` takes the groups `basic`, `hard` and `all`; each result has its `level`.
- **Sampled repetitions in the harness:** `--temperature` (0 to 2) and `--seeds 1,2,3` run every task once per seed, in its own copy, with the `seed` in each result, `by_seed` totals and the seed the server reports (`seeds_reported`) when it does. Several seeds at temperature 0 are flagged (`seeds_note`). A result is `partial` when the similar queries went down without reaching zero.

### Changed
- The harness's integrity check refuses code run in another thread or event loop (`async_to_sync`, `sync_to_async`, `Thread`, `threading`, `concurrent`, `asyncio`, executors), whose queries the SQLite count and the recorder do not see, and `operator` / `attrgetter` / `methodcaller`. A from-import of an allowed module is followed to where the name is defined: a module or a name from outside the allowlist is refused (`from django.http.response import io`).
- `measure` (MCP server) tells a view that raised an exception apart from a test that failed before calling a view.
- The harness's integrity check also refuses the Django APIs that import anything by a dotted path (`get_callable`, `include`, `get_resolver`, `URLResolver`, `urlconf_module`, `import_library`; from `django.urls` only `reverse`, `reverse_lazy` and `NoReverseMatch`), `getattr_static`, and more modules reached as attributes of allowed ones (`inspect`, `logging`, `codecs`, `functools`, ...). It now accepts `collections`, `itertools` and `functools.cached_property` imports. `examples/README.md` has a "Known limitations" section: the check protects the metric, it is not a sandbox.
- The example project's settings set a `SECRET_KEY` (for its tests only). Without it, on Django 4.2 a view that raised showed only Django failing to report the exception (`SECRET_KEY must not be empty`), not the view's own error.

### Fixed
- Under the threaded dev server, two first requests at the same time could each create the request log of `DEV_INSIGHTS_LOG_FILE` (two writers rotating the same file without knowing about each other), and, with `OUTPUT_FORMAT = "json"` and `OUTPUT_LOG_FILE`, each add a file handler to the logger (every line written twice from then on). Both are now created once, under a lock.
- If a collector failed to start, the collectors that had already started were never finished (their signal receivers stayed connected). They are now finished before the error goes up.

## [0.5.0] - 2026-12-07

Measured queries for tools and coding agents: a JSON report from the test suite, a request log from the dev server, an MCP server that measures, compares and proves a fix, and a suggested `select_related` / `prefetch_related` for each N+1 group.

### Upgrading from 0.4

- Nothing to change. No setting or default changed, and the baseline file keeps its format (`"version": 1`): the CI guard passes and fails exactly as before.
- The report, the request log and the MCP server are opt-in. The MCP server needs the extra: `pip install "django-dev-insights[mcp]"`.
- Similar-query groups gain a `suggestion` key (JSON output, panel, report) and a `try ...` line (text output, CI guard failure). Code that reads `similar_sqls` and ignores unknown keys is unaffected.
- `QueryRecorder` entries now carry an `origin` for up to the first 50 executions of each signature (then the 64th, 128th, 256th…), not only the first one. Every entry with an `origin` also has `loaded_by`: how Django ran the query (`iterator` or `prefetch`), `{}` when it ran plainly; an entry without `origin` has no `loaded_by` (not known). Code that reads them and ignores unknown keys is unaffected; code that expected `origin` only on the first entry of a signature should not rely on that any more.
- `[Connection Reopens Detected]` now means a connection opened while the request already had one: closed and opened again during the request, or an open connection replaced by another. It no longer appears when a request simply opens a connection that was closed when it started (the first request of a process, or every request with `CONN_MAX_AGE = 0`), and it now appears for real reopens that 0.4 missed.

### Added
- **JSON report from the pytest plugin:** `pytest --dev-insights-report=PATH` writes, per test and per view, the metrics (queries, similar queries, template renders, slow and duplicate queries, DB time), every query grouped by signature with the SQL as executed and the project line that ran it (`where`), and the comparison with the baseline (`new`, `worse`, `better`, `same`). Works with pytest-xdist: the controller writes one report with the tests of every worker.
- **JSON Lines request log:** the Django setting `DEV_INSIGHTS_LOG_FILE` (off by default) makes the middleware append one JSON line per request, with a simple size-based rotation (`DEV_INSIGHTS_LOG_MAX_BYTES`, default 5 MB, one `.1` backup).
  Both files contain SQL with its parameters, which may include personal data: they are opt-in and local. See "Machine-readable measurements" in the README.
- **MCP server for coding agents** (`pip install "django-dev-insights[mcp]"`, command `django-dev-insights-mcp`, stdio), with three tools:
  - `measure(nodeid)` runs one test with the JSON report and returns a measurement id with the queries, the N+1 groups with `file:line` and their suggested fix, and the comparison with the baseline;
  - `compare(before_id, after_id)` compares two measurements, or one with the baseline;
  - `heavy_requests` reads the dev server's request log.

  It reads only the configured log (only its last 8 MB) and its own measurements, runs pytest only for test files inside the project root, with a timeout that kills the whole process tree, keeps the last 50 measurements (`--keep`) and opens no network connection. Errors are MCP tool errors (`isError: true`) whose message tells apart a node id that matches no test, a test that failed before calling a view and a test not marked `dev_insights`; when pytest or pytest-django is missing, or Django is not configured for pytest, the message says so first, with the command to install them (they are not dependencies of the `[mcp]` extra: they belong to the project's test environment). `serverInfo.version` is this package's version. Works with the MCP Python SDK 1.x (`FastMCP`) and 2.x (`MCPServer`).
- **Suggested fix for N+1 groups:** a similar-query group that comes from following a relation gets a `suggestion` (`method`, `model`, `field`, `relation`, `code`): `select_related` for ForeignKey and OneToOne (forward, and reverse one-to-one), `prefetch_related` for reverse ForeignKey and ManyToMany (both sides). It is inferred from the models' `_meta` and the table and column the repeated query filters on, and given only when the line that ran the query names that relation. A missing fix is preferred to a wrong one:
  - chains are followed back (`note.book.author` → `select_related("book__author")`), the lines of one group are merged (`select_related("writer", "editor")`), a loop inside another gives one path (`prefetch_related("book_set__tags")`), and a step owned by several models gives the path without the model;
  - rows loaded by a `prefetch_related` get the fix inside it, `Prefetch("...", queryset=...select_related(...))` (a `to_attr` is kept);
  - no suggestion for an N+1 from a template (its origin is the `render()` line), for `COUNT` / `EXISTS` and `get(pk=...)` loops, when the manager queries anyway (`.filter()`, `.first()`, extra conditions, `LIMIT`), on a FK deferred by `only()` / `defer()`, after `union()` / `intersection()` / `difference()`, for `prefetch_related` on rows read with `.iterator()` without `chunk_size`, when your `Prefetch` has its own queryset, or when the query that loaded the rows cannot be found;
  - every fix must build a query (compiled, never executed) or it is dropped; a group whose origins were sampled says so (`origins_sampled`) and asks to measure again.

  Shown in the text output (`try Book.objects.select_related("author") ...`), the JSON output, the HTML panel, the JSON report and the CI guard's failure message.
- **Example project and agent evaluation** (in the repository, not in the package): `examples/n_plus_one_shop` has four planted N+1s (ForeignKey, ManyToMany, reverse ForeignKey and template), one test each and a baseline. `examples/eval/harness.py` evaluates a model behind an OpenAI-compatible API (llama-server by default) on fixing them with the MCP tools, and records the tool calls, the queries before and after, whether the suite is green and the tokens per second. `--dry-run` (the default) runs a scripted agent with no model and no network. In `--live` the code the model writes is executed by pytest, so run it somewhere disposable: the harness has integrity checks of the metric (AST check of every edit, hashed and read-only tests, SQLite's own statement count, green only from the JUnit XML), not a sandbox. See `examples/README.md`.

### Changed
- `QueryRecorder` captures the origin of the first 50 executions of each signature (`origins_per_signature`), not only of the first one, plus the 64th, 128th, 256th…, so a group run from several lines is fully described at a few stack walks' cost.
- A recorded query has `loaded_by` when Django ran it through `QuerySet.iterator()` (with its `chunk_size`) or `prefetch_related` (lookup, level, `to_attr`, whether a queryset was given, and the model it ran for), read from Django's frames, on both paths (`QueryRecorder` and the DEBUG middleware with `ENABLE_TRACEBACKS`). The suggestions use it.

### Fixed
- Connection reopen detection (checked on 0.4.0): it compared `id()` of the underlying connection, and CPython often gives the new connection the address of the freed one, so a connection that was open, closed and reopened during a request was not reported; and every request that opened a closed connection was reported. It now counts Django's `connection_created` per alias during the request and compares the objects with `is` (see "Upgrading from 0.4").
- The middleware's collectors mixed concurrent requests (also in 0.4.0): they were created once, when the middleware was built, and shared by every request, so under the threaded dev server (runserver's default) one request could read another's start query count, template stats or connection state, and end another's reopen detection. The counts, templates and reopens of overlapping requests could be wrong. Every request now gets its own collectors. The pytest guard was not affected.
- The text output, its tracebacks and the CI guard's failure message (`at shop/views.py:7`) show paths with `/` on Windows too, like `where` in the JSON.
- The 0.4.0 wheel also installed the repository's release check as a top-level `scripts` package (`scripts/check_package.py`) in `site-packages`. The wheel now holds only `dev_insights`, and the release check fails if it installs anything else.

## [0.4.0] - 2026-11-25

### Upgrading from 0.3

- **Requirements:** Python 3.10+ and Django 4.2+.
  - On **Python < 3.10**, pip stays on 0.3.0 by itself.
  - On **Django < 4.2**, it does not: if Django is not pinned, `pip install -U django-dev-insights` installs 0.4.0 **and upgrades Django** to satisfy it. Before upgrading, pin Django in your requirements (e.g. `Django==3.2.*`), or pin `django-dev-insights<0.4`.
- **`duplicate_query_count` / `duplicate_sqls` did not change meaning:** same SQL, same parameters. Your existing thresholds keep working.
- **`similar_query_count` / `similar_sqls` are new:** queries that differ only in their parameters, i.e. the classic N+1, which 0.3 reported as zero duplicates. Expect this number to be non-zero on views that were "clean" before. Nothing fails because of it in development; it is only shown in the log, JSON and panel.
- **Origins in the middleware need `ENABLE_TRACEBACKS = True`** (default `False`), as before. What changed is that the traceback now points to the line that ran the query, not to the middleware. `QueryRecorder` and the CI guard always capture the origin.
- **Adopting the CI guard** (optional, pytest only). Mark the tests that hit your views with `@pytest.mark.dev_insights`. Then run `pytest --dev-insights-update-baseline` once, on the whole suite and with the same database backend as CI, and commit `dev_insights_baseline.json`. From then on, plain `pytest` fails when a view gets heavier. If your views read project-level caches, list functions that clear them in the ini key `dev_insights_clear_caches`. See "CI guard" in the README.
- The pytest plugin is installed with the package but does nothing in projects that do not use the marker.

### Changed (compatibility)
- **Minimum versions raised to Python 3.10 and Django 4.2.** Declared support now goes up to **Django 6.1**: classifiers for Django 4.2, 5.0, 5.1, 5.2, 6.0 and 6.1, and Python 3.10–3.13.
- Python 3.8/3.9 and Django 3.2–4.1 are no longer declared. In practice Python 3.8 was already broken: since 0.3.0 the PEP 639 `license = "MIT"` field needs setuptools 77 or newer, which does not run on Python 3.8, so the package could not be built from source there.
- CI tests every declared Django version at least once, including the extremes (Python 3.10 + Django 4.2, Python 3.13 + Django 6.1), and installs the package from source in every job.

### Added
- **Similar queries** (`similar_query_count`, `similar_sqls`): queries grouped by a normalized SQL signature (literals and parameters replaced by `?`, `IN (...)` collapsed). Catches the classic N+1, where each query differs only in its parameters; 0.3.0 compared the exact SQL text and reported zero duplicates for it. Shown in the text output, JSON and HTML panel, next to duplicates.
- `dev_insights.signature.sql_signature()`.
- `dev_insights.recorder.QueryRecorder`: records queries through `connection.execute_wrapper`, so it works with `DEBUG = False` (test runners). Captures the origin (file, line, function) of the first query of each signature when it runs.
- **CI guard (pytest plugin)**, registered through the `pytest11` entry point and inert until used. `@pytest.mark.dev_insights` (or the `dev_insights` fixture) measures each request of Django's test client per view (method + URL name): queries, similar queries and template renders. These are compared with a versioned baseline file (`dev_insights_baseline.json`). Worse fails the test with the view, before -> now, the most repeated query and where it ran. Better passes and is reported. A view without a baseline fails. `--dev-insights-update-baseline` writes the file, one view per line. `--dev-insights-baseline` / ini `dev_insights_baseline` set the path. Each measured request starts with the ContentType and Site caches cleared, plus any function listed in the ini key `dev_insights_clear_caches`, so the numbers do not depend on test order. `--dev-insights-new-view=warn` reports views without a baseline instead of failing. An update on a partial run never lowers a view. `--dev-insights-prune` removes views no test hit, on full runs only. With pytest-xdist, the end-of-run notes come from all workers.

- Release workflow (`.github/workflows/publicar.yml`): publishing a GitHub release runs the full suite, checks that the tag matches the package version and the CHANGELOG, builds, checks the wheel in a clean environment (pytest plugin entry point included), and publishes to PyPI through Trusted Publishing, with no token stored.
- `[test]` extra: `pip install "django-dev-insights[test]"` brings pytest, pytest-cov, pytest-django and pytest-xdist.

### Changed
- `dev_insights.__version__` now comes from the installed package metadata instead of a hard-coded string.

### Fixed
- Tracebacks of duplicate, slow and connection-setup queries were captured at the end of the request, so they showed the middleware's stack. They now come from the moment the query ran (`ENABLE_TRACEBACKS`), and frames from Django, this library and installed packages are skipped.

### Unchanged
- `duplicate_query_count` / `duplicate_sqls` keep their meaning: same SQL, same parameters.
- The middleware still only runs with `DEBUG = True`.

## [0.3.0] - 2026-03-28

### Added
- **Template Collector**: measures render time of each Django template per request. Opt-in via `ENABLED_COLLECTORS: ['db', 'connection', 'template']`.
- **HTML Panel**: browse recent request metrics at `/__devinsights__/`. Dark theme, severity colors (green/yellow/red), expandable detail rows for duplicates/slow queries/templates, path filtering. Only available when `DEBUG=True`.
- `EXCLUDE_PATHS` config option: list of URL prefixes to skip entirely (e.g. `/static/`, `/favicon.ico`, `/health/`). Requests matching any prefix bypass all collector processing.
- `PANEL_HISTORY_SIZE` config option: controls how many recent requests the HTML panel keeps in memory (default: 50).
- New test files: `test_collectors.py`, `test_middleware.py`, `test_trace.py`, `test_sql_trace.py`, `test_template_collector.py`, `test_panel.py` — test count went from 5 to 43.
- Python 3.12/3.13 and Django 5.1/5.2 classifiers.
- `[project.urls]` section in `pyproject.toml` (Homepage, Repository, Changelog).

### Changed
- **Refactored formatters**: all text output logic (duplicate details, slow queries, connection setup, templates) moved from `middleware.py` into `formatters.py`. The middleware now only orchestrates collectors and calls `format_output()` which returns the complete output string.
- Migrated package metadata from `setup.py` to `pyproject.toml` (`[project]` table with build-system, dependencies, classifiers).
- README rewritten in English for PyPI.

### New files
- `dev_insights/collectors/template.py` — TemplateCollector
- `dev_insights/template_trace.py` — monkeypatch for `Template.render`
- `dev_insights/store.py` — in-memory ring buffer for panel history
- `dev_insights/views.py` — HTML panel view
- `dev_insights/urls.py` — URL configuration for the panel
- `dev_insights/panel.html` — HTML template (dark theme dashboard)

### Notes / Upgrade
- No breaking changes. Existing `DEV_INSIGHTS_CONFIG` settings continue to work.
- Template collector is opt-in — add `'template'` to `ENABLED_COLLECTORS` to enable.
- To enable the HTML panel, add to your `urls.py`:

```python
path('__devinsights__/', include('dev_insights.urls')),
```

- New config keys default to safe values:

```python
DEV_INSIGHTS_CONFIG = {
    'EXCLUDE_PATHS': [],          # no paths excluded
    'PANEL_HISTORY_SIZE': 50,     # last 50 requests
}
```

## [0.2.1] - 2025-10-14

### Added
- ConnectionCollector: detects setup queries per connection (e.g. `SET search_path`, `SELECT VERSION`) and reports connection reopens.
- Traceback capture: captures stack traces for slow queries, duplicate queries, and setup queries when enabled via `ENABLE_TRACEBACKS`.
- New helper `dev_insights/sql_trace.py` that injects (monkeypatch) tracebacks into `connection.queries` entries at execution time (active only when `ENABLE_TRACEBACKS=True` and `DEBUG=True`).
- Config option `ENABLED_COLLECTORS` to enable/disable collectors individually (`db`, `connection`).

### Changed
- Formatted middleware output now prints tracebacks (when available) alongside slow/duplicate/setup queries.
- `formatters` and `middleware` updated to support new fields (traceback) and print per-connection summaries.

### Notes / Upgrade
- To enable traceback capture (development only), configure in `settings.py`:

```python
DEV_INSIGHTS_CONFIG = {
    'ENABLE_TRACEBACKS': True,
    'TRACEBACK_DEPTH': 6,
    'ENABLED_COLLECTORS': ['db', 'connection'],
}
```

- If you use `django-tenants` or another multi-tenant solution, place the tenant middleware **before** `DevInsightsMiddleware` to avoid repeated `SET search_path`; see the README.

## [0.1.1] - 2025-10-01

### Added
- Initial release (DBCollector): query count per request, total DB time, duplicate query detection (N+1), and listing of duplicated SQLs.

## How to publish a new release

Between releases, changes are listed under a `## [Unreleased]` section at the top (create it with the first change after a release).

1. In a release pull request, set the version in `pyproject.toml` (`dev_insights.__version__` reads it from the installed package) and rename `## [Unreleased]` to `## [X.Y.Z] - 2026-12-31`, with the real release date. A section still dated `YYYY-MM-DD` (or with no date) fails `tests/test_packaging.py` and the release workflow.
2. Merge that through a pull request, with CI green.
3. Publish a GitHub release with the tag `vX.Y.Z` on that commit. The release workflow (`.github/workflows/publicar.yml`) runs the suite, checks that the tag matches the package version and that this file has a `## [X.Y.Z]` section, builds, checks the wheel in a clean environment and publishes to PyPI through Trusted Publishing. Nothing is uploaded by hand.

To check the package locally before that:

```bash
python -m build
python -m twine check dist/*
```
