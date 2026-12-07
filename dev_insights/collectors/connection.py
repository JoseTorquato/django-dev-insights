from django.db import connections
from django.db.backends.signals import connection_created

SETUP_PREFIXES = (
    "set ",
    "select version",
    "show ",
)


class ConnectionCollector:
    """Connection-agnostic collector.

    Collects setup queries executed on each connection (like `SET search_path`,
    `SELECT VERSION`, etc.) and detects if a connection was reopened during the
    request.

    A reopen is a connection opened while the request already had one: Django's
    ``connection_created`` fired twice for the alias (opened, closed, opened
    again), or once while the connection was already open when the request
    started (an open connection replaced by another). Opening a connection
    that was closed when the request started (the first request of a process,
    or every request with ``CONN_MAX_AGE = 0``) is the normal first connection,
    not a reopen. The underlying objects are compared with ``is``, never by
    ``id()``: CPython reuses the address of a freed connection, so the new
    one can have the same id as the old one.

    One instance per request (the middleware creates new collectors for every
    request): its state is that request's only.
    """

    def __init__(self):
        self.stats = {}
        self._start = {}
        self._created = {}

    def _on_connection_created(self, sender, connection, **kwargs):
        # the signal is global: every concurrent request's receiver sees every
        # connection opened in the process. Django's wrappers are per thread,
        # so counting only the wrapper this request started with (its thread's)
        # leaves out the connections of requests running in other threads.
        alias = getattr(connection, "alias", None)
        start = self._start.get(alias)
        if start is not None and start["wrapper"] is connection:
            self._created[alias] = self._created.get(alias, 0) + 1

    def start_collect(self):
        # Record initial state for each connection alias
        self._start = {}
        self._created = {}
        for alias in connections:
            conn = connections[alias]
            self._start[alias] = {
                "start_query_count": len(getattr(conn, "queries", [])),
                "wrapper": conn,
                "start_conn": getattr(conn, "connection", None),
            }
        connection_created.connect(self._on_connection_created, weak=False)

    def finish_collect(self):
        connection_created.disconnect(self._on_connection_created)
        total_setup = 0
        setup_queries = {}
        reopens = []

        for alias in connections:
            conn = connections[alias]
            start = self._start.get(
                alias, {"start_query_count": 0, "wrapper": None, "start_conn": None}
            )
            queries = getattr(conn, "queries", [])[start["start_query_count"] :]

            alias_setup = []
            for q in queries:
                sql = (q.get("sql") or "").strip()
                if not sql:
                    continue
                low = sql.lower()
                # simple heuristic: queries starting with known prefixes are
                # treated as setup queries.
                if low.startswith(SETUP_PREFIXES) or "set search_path" in low:
                    item = {"sql": sql}
                    # captured at execution by sql_trace (ENABLE_TRACEBACKS),
                    # not here, where the stack is the middleware's
                    if q.get("traceback"):
                        item["traceback"] = q["traceback"]
                    alias_setup.append(item)

            setup_queries[alias] = alias_setup
            total_setup += len(alias_setup)

            if self._reopened(alias, conn, start):
                reopens.append(alias)

        # no reference to the old connection objects is kept past the request
        self._start = {}
        self._created = {}
        self.stats = {
            "total_setup_query_count": total_setup,
            "setup_queries": setup_queries,
            "connection_reopens": reopens,
        }

    def _reopened(self, alias, conn, start):
        start_conn = start.get("start_conn")
        was_open = start_conn is not None
        created = self._created.get(alias, 0)
        if created >= 2 or (created >= 1 and was_open):
            return True
        # replaced without the signal (a backend that sets the attribute
        # itself): an open connection that is now another object
        current = getattr(conn, "connection", None)
        return was_open and current is not None and current is not start_conn

    def get_metrics(self):
        return self.stats
