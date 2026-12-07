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

For each planted N+1, the harness copies the project, gives a model behind an **OpenAI-compatible chat API** the tools `measure`, `compare` (the MCP server's code), `read_file` and `replace_in_file` (only under `shop/`), and records:

- tool calls: total, valid (parseable JSON, known tool, required string arguments), and the right order (`measure` first, `compare` after the edit);
- the fix, measured by the harness at the end: queries and similar queries before and after;
- the example's whole suite green at the end;
- prompt and generation tokens per second (llama-server's `timings`, or `usage` and the wall time).

```bash
# no model, no network: a scripted agent drives the same loop
python examples/eval/harness.py --dry-run --workdir <dir> --out results.json

# a real model (llama.cpp's llama-server by default)
python examples/eval/harness.py --live --base-url http://127.0.0.1:8080/v1 \
    --model <name> --workdir <dir> --out results.json
```

`--dry-run` is the default. `--live` only talks to `--base-url` (never through `HTTP_PROXY`); a host other than localhost needs `--allow-remote`. `--thinking off` (the default) sends `enable_thinking=false`: with thinking on, long tasks can spend the whole budget thinking and never answer; the choice is recorded in the results. The file tools refuse absolute, drive and UNC paths before touching the disk. `--tasks fk,m2m` runs a subset, `--pytest-arg` adds pytest arguments, and `EVAL_API_KEY` sets a bearer token if the server wants one.
