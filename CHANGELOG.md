# Changelog

All notable changes to this project are documented in this file.

Format inspired by [Keep a Changelog](https://keepachangelog.com/). Versions follow simple semantic versioning (major.minor.patch).

## [Unreleased]

### Added
- **JSON report from the pytest plugin:** `pytest --dev-insights-report=PATH` writes, per test and per view, the metrics (queries, similar queries, template renders, slow and duplicate queries, DB time), every query grouped by signature with the SQL as executed and the project line that ran it (`where`), and the comparison with the baseline (`new`, `worse`, `better`, `same`). Works with pytest-xdist: the controller writes one report with the tests of every worker.
- **JSON Lines request log:** the Django setting `DEV_INSIGHTS_LOG_FILE` (off by default) makes the middleware append one JSON line per request, with a simple size-based rotation (`DEV_INSIGHTS_LOG_MAX_BYTES`, default 5 MB, one `.1` backup).
- Both files contain SQL with its parameters, which may include personal data: they are opt-in and local. See "Machine-readable measurements" in the README.
- **MCP server for coding agents** (`pip install "django-dev-insights[mcp]"`, command `django-dev-insights-mcp`, stdio). Tools: `measure(nodeid)` runs one test with the JSON report and returns a measurement id with the queries, N+1 groups with `file:line` and the comparison with the baseline; `compare(before_id, after_id)` compares two measurements (or one with the baseline); `heavy_requests` reads the dev-server request log. It reads only the configured log and its own measurements, runs pytest only for test files inside the project root, with a timeout, and opens no network connection. Works with the MCP Python SDK 1.x (`FastMCP`) and 2.x (`MCPServer`). Tool errors are MCP tool errors (`isError: true`), with a message that tells a node id that matches no test from a test that failed before calling a view and from one not marked `dev_insights`. It keeps the last 50 measurements (`--keep`), reads only the end of the log, and kills the whole process tree on timeout.
- **Suggested fix for N+1 groups:** each similar-query group that comes from following a relation gets a `suggestion` (`method`, `model`, `field`, `relation`, `code`). `select_related` is suggested for ForeignKey and OneToOne (forward and reverse one-to-one), `prefetch_related` for reverse ForeignKey and ManyToMany (both sides). It is inferred from the models' `_meta` and the table and column the repeated query filters on, and is given only when the line that ran the query names that relation (so an N+1 from a template, whose origin is the `render()` line, gets none; `COUNT` / `EXISTS` and `get(pk=...)` loops get none). Chains are followed back (`note.book.author` → `select_related("book__author")`), the lines of one group are merged (`select_related("writer", "editor")`), and `prefetch_related` is not suggested when the manager queries anyway (`.filter()`, `.first()`, extra conditions or `LIMIT`). The suggestions of one request are looked at together: no `select_related` on a FK deferred by `only()`/`defer()`, a loop inside another merges into one path (`prefetch_related("book_set__tags")`), a chain step owned by several models gives the path without the model, and every fix must build a query (compiled, never executed) or it is dropped. The query that loaded the rows is checked, with how Django ran it read from its frames (`loaded_by`: iterator and `chunk_size`, prefetch lookup, options and owner): none after a `union()` / `intersection()` / `difference()` or when that query cannot be found, no `prefetch_related` on rows read with `.iterator()` without `chunk_size`, and rows loaded by `prefetch_related` get `Prefetch("...", queryset=...select_related(...))` on the queryset that ran it (none when the user's `Prefetch` has its own queryset; a `to_attr` is kept). A suggestion for a group whose origins were sampled says so (`origins_sampled`) and asks to measure again.
- **Example project and agent evaluation** (in the repository, not in the package): `examples/n_plus_one_shop` has four planted N+1s (ForeignKey, ManyToMany, reverse ForeignKey and template), one test each and a baseline; `examples/eval/harness.py` evaluates a model behind an OpenAI-compatible API (llama-server by default, `http://127.0.0.1:8080/v1`) on fixing them with the MCP tools, and records valid tool calls, the right tools, queries before and after, the suite green and tokens per second. `--dry-run` (the default) runs a scripted agent with no model and no network. The code the model writes is executed by pytest (run `--live` somewhere disposable); `fix_applied` needs at least one query left and the suite green (the tests compare the response with the database), protected files are hashed (`tampered`), edits are checked by AST before they are written (imports only from an explicit list of Django modules an ORM fix needs and the app, no `open`/`exec`/`os`/`atexit`/dunders/raw SQL/own cursors, no module reached as an attribute of an allowed one; counted apart as `rejected_edits`, `fix_applied` looks at the final state), protected files are read-only while the model's code runs and their hash covers new files under `tests/` (also `.pyc`; the runs write no bytecode), an edit that breaks the app is `fix_applied: false` with `after_error` (not a run error), SQLite's own statement count must match the recorder's (`unmeasured_queries_after`), the suite is green only from its JUnit XML (integrity checks of the metric, not a sandbox), `--live` follows no redirect and no proxy, each run gets its own marked folder, and the JSON records temperature, seed, `/props` (model file, quantization, build), commit and versions, written after every task.

### Changed
- `QueryRecorder` captures the origin of the first 50 executions of each signature (`origins_per_signature`), not only of the first one, so a group run from several lines is fully described; an N+1 of 5,000 queries pays the stack walk 50 times, plus the 64th, 128th, 256th… execution (a few more walks), so a line that only shows up late is still seen. A recorded query has `loaded_by` when Django ran it through `QuerySet.iterator()` (with its `chunk_size`) or `prefetch_related` (lookup, level, `to_attr`, whether a queryset was given, and the model it ran for), read from Django's frames, also when the query has no origin in your code, on both paths (`QueryRecorder` and the DEBUG middleware with `ENABLE_TRACEBACKS`); without it, no suggestion is given on the rows that query loaded. Shown in the text output (`try Book.objects.select_related("author") ...`), the JSON output, the HTML panel and the CI guard's failure message.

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

1. Update the version in `pyproject.toml` and `dev_insights/__init__.py`.
2. Commit and tag:

```bash
git add CHANGELOG.md pyproject.toml dev_insights/__init__.py
git commit -m "chore(release): 0.3.0"
git tag -a v0.3.0 -m "v0.3.0"
git push origin main --tags
```

3. Build and upload to PyPI:

```bash
python -m build
twine upload dist/*
```
