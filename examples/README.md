# Examples

## `n_plus_one_shop/`: four planted N+1s

A small Django project (SQLite in memory, no migrations, no pytest-django) whose views each have an N+1 **on purpose**, for trying django-dev-insights and for evaluating coding agents:

| View | Test | N+1 | Queries (similar) | Fix |
|---|---|---|---|---|
| `GET shop:book_list` | `tests/test_views.py::test_book_list` | ForeignKey (`book.author`) | 7 (6) | `select_related("author")` → 1 |
| `GET shop:book_tags` | `tests/test_views.py::test_book_tags` | ManyToMany (`book.tags`) | 7 (6) | `prefetch_related("tags")` → 2 |
| `GET shop:author_books` | `tests/test_views.py::test_author_books` | reverse ForeignKey (`author.book_set`) | 4 (3) | `prefetch_related("book_set")` → 2 |
| `GET shop:books_page` | `tests/test_views.py::test_books_page` | template (`{{ book.author.name }}`) | 7 (6) | `select_related("author")` in the view → 1 |

`dev_insights_baseline.json` holds these numbers (with the N+1s), so the tests pass as they are, and a fix shows as "better".

```bash
cd examples/n_plus_one_shop
pytest                                                  # 4 passed
pytest tests/test_views.py::test_book_list --dev-insights-report=report.json
django-dev-insights-mcp --project-root .                # the MCP server, for an agent
```

## `eval/harness.py`: evaluating an agent on them

> **Warning: the code the model writes is executed.** `measure` and the final checks run pytest on the copy, so whatever the model writes in `shop/` runs with your rights, your disk and your network. The file tools limit *where* it writes, not *what that code does*. Run `--live` in a throwaway account, VM or container (a disposable `--workdir` at least), and only with a local model you trust.

For each planted N+1, the harness copies the project, gives a model behind an **OpenAI-compatible chat API** the tools `measure`, `compare` (the MCP server's code), `read_file` and `replace_in_file` (only under `shop/`), and records:

- tool calls: total, valid (parseable JSON, known tool, required string arguments), and the right order (`measure` first, `compare` after the edit);
- the fix, measured by the harness at the end: queries and similar queries before and after. `fix_applied` needs no similar queries, fewer queries **but at least one** (hard-coded data reads nothing), the whole suite green and no protected file changed. The example's tests rename every row with a random suffix before the request and compare the whole response with the database, so a view that returns fixed data fails them;
- the example's whole suite green at the end;
- prompt and generation tokens per second (llama-server's `timings`, or `usage` and the wall time).

```bash
# no model, no network: a scripted agent drives the same loop
python examples/eval/harness.py --dry-run --workdir <dir> --out results.json

# a real model (llama.cpp's llama-server by default)
python examples/eval/harness.py --live --base-url http://127.0.0.1:8080/v1 \
    --model <name> --workdir <dir> --out results.json
```

`--dry-run` is the default; it prints `[DRY-RUN: fixed script, not a model]` on every line and writes the same `note` in the JSON. `--live` only talks to `--base-url`, never through `HTTP_PROXY` and never following a redirect (a 3xx is an error, so the key cannot go to another host); a host other than localhost needs `--allow-remote`, and without `EVAL_API_KEY` no `Authorization` header is sent.

What the model can do with the files:
- `replace_in_file` edits only `shop/*.py` and the templates under `shop/templates/`; `old` must be non-empty and appear exactly once; files and results are capped at 1 MB (`read_file` too);
- `tests/`, `conftest.py` (the settings), `pytest.ini`, `urls.py` and the baseline are hashed when the copy is made and checked before and after every `measure` and the final suite: if code run by pytest changed them, the task fails (`tampered: true`).

Each run makes its own folder under `--workdir` (`ddi-eval-*`, with a `.eval-workdir` marker), and a copy is only ever deleted if it has that marker: a folder of yours is never removed.

The JSON records what makes a run reproducible: `temperature` (0), `seed` (`--seed`, default 42, sent to the server), the model file, quantization and llama.cpp build from llama-server's `GET /props` (`server`), `max_turns`, `valid_call_rule`, the repository commit, Python and Django versions and the start time. It is written after every task: if the server fails, the task gets an `error` and the tasks already done are kept. `--thinking off` (the default) sends `enable_thinking=false`: with thinking on, long tasks can spend the whole budget thinking and never answer; the choice is recorded in the results. The file tools refuse absolute, drive and UNC paths before touching the disk. `--tasks fk,m2m` runs a subset, `--pytest-arg` adds pytest arguments, and `EVAL_API_KEY` sets a bearer token if the server wants one.
