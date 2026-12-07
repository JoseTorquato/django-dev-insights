"""Record queries without depending on ``DEBUG``.

Django only fills ``connection.queries`` when ``DEBUG=True``, and test runners
(Django's own and pytest-django) force ``DEBUG=False``. ``QueryRecorder`` uses
``connection.execute_wrapper`` instead, which runs for every query on every
connection of the current thread, whatever the value of ``DEBUG``.

    from dev_insights.recorder import QueryRecorder

    with QueryRecorder() as rec:
        client.get("/books/")
    rec.metrics()["similar_query_count"]

The origin of each query (the innermost frame of your project, skipping Django
and this library) is captured at execution time, for the first
``origins_per_signature`` executions of each signature (default 50): one
group of similar queries can come from several lines (a serializer reading
two foreign keys), and in a loop those lines repeat from the first
iterations on. Walking the stack costs about 5 to 15 microseconds; with the
cap, an N+1 of 5,000 queries pays it 50 times, not 5,000.

The middleware does not use this class: in development it keeps reading
``connection.queries``, exactly as before.
"""

import time
from contextlib import ExitStack

from django.db import connections

from .analysis import summarize
from .signature import sql_signature
from .trace import capture_context


def _display_sql(context, sql, params):
    """SQL with parameters interpolated, as ``connection.queries`` shows it."""
    try:
        conn = context["connection"]
        cursor = context["cursor"]
        return conn.ops.last_executed_query(cursor, sql, params)
    except Exception:
        return sql if params is None else f"{sql} -- params={params!r}"


class QueryRecorder:
    def __init__(self, using=None, capture_origins=True, origins_per_signature=50):
        self.using = using
        self.capture_origins = capture_origins
        self.origins_per_signature = origins_per_signature
        self.entries = []
        self._origins_taken = {}
        self._seen = {}
        self._stack = None

    def _aliases(self):
        if self.using is not None:
            return [self.using] if isinstance(self.using, str) else list(self.using)
        return list(connections)

    def __enter__(self):
        self._stack = ExitStack()
        for alias in self._aliases():
            self._stack.enter_context(connections[alias].execute_wrapper(self._wrap))
        return self

    def __exit__(self, *exc):
        stack, self._stack = self._stack, None
        return stack.__exit__(*exc)

    def _wrap(self, execute, sql, params, many, context):
        start = time.perf_counter()
        try:
            return execute(sql, params, many, context)
        finally:
            elapsed_ms = (time.perf_counter() - start) * 1000
            self._record(sql, params, many, context, elapsed_ms)

    def _record(self, sql, params, many, context, elapsed_ms):
        signature = sql_signature(sql)
        entry = {
            "sql": sql if many else _display_sql(context, sql, params),
            "time_ms": elapsed_ms,
            "signature": signature,
            "alias": getattr(context.get("connection"), "alias", None),
        }
        if self.capture_origins:
            seen = self._seen[signature] = self._seen.get(signature, 0) + 1
            taken = self._origins_taken.get(signature, 0)
            limit = self.origins_per_signature
            # the first ``limit`` executions, then the 64th, 128th, 256th...:
            # a line that only shows up late is still seen, for a few walks
            if limit is None or taken < limit or seen & (seen - 1) == 0:
                self._origins_taken[signature] = taken + 1
                # loaded_by is always set when the stack was read ({} when
                # plainly): its absence means "not known", see suggest.py
                entry["origin"], entry["loaded_by"] = capture_context()
        self.entries.append(entry)

    def mark(self, new_origins=False):
        """Position to slice the entries recorded from now on. With
        ``new_origins``, the per-signature origin count starts again, so a
        block (one request) gets its own origins."""
        if new_origins:
            self._origins_taken = {}
            self._seen = {}
        return len(self.entries)

    def metrics(self, start=0, end=None, slow_threshold_ms=None):
        if slow_threshold_ms is None:
            from .config import SLOW_QUERY_THRESHOLD_MS

            slow_threshold_ms = SLOW_QUERY_THRESHOLD_MS
        return summarize(self.entries[start:end], slow_threshold_ms)
