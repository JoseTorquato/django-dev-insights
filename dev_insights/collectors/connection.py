from django.db import connections

SETUP_PREFIXES = (
    "set ",
    "select version",
    "show ",
)


class ConnectionCollector:
    """Connection-agnostic collector.

    Collects setup queries executed on each connection (like `SET search_path`,
    `SELECT VERSION`, etc.) and detects if a connection was reopened during the
    request (an open `connection` object replaced by another one; opening a
    connection that was closed when the request started is not a reopen).
    """

    def __init__(self):
        self.stats = {}

    def start_collect(self):
        # Record initial state for each connection alias
        self._start = {}
        for alias in connections:
            conn = connections[alias]
            self._start[alias] = {
                "start_query_count": len(getattr(conn, "queries", [])),
                "start_conn_id": id(getattr(conn, "connection", None)),
                "start_was_open": getattr(conn, "connection", None) is not None,
            }

    def finish_collect(self):
        total_setup = 0
        setup_queries = {}
        reopens = []

        for alias in connections:
            conn = connections[alias]
            start = self._start.get(
                alias, {"start_query_count": 0, "start_conn_id": None}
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

            current_conn_id = id(getattr(conn, "connection", None))
            # a reopen is an open connection replaced by another one. A
            # connection that was closed at the start and opened by the
            # request (the first request of the process, or CONN_MAX_AGE=0)
            # is the normal first connection, not a reopen.
            was_open = start.get("start_was_open", True)
            is_open = getattr(conn, "connection", None) is not None
            if was_open and is_open and start.get("start_conn_id") != current_conn_id:
                reopens.append(alias)

        self.stats = {
            "total_setup_query_count": total_setup,
            "setup_queries": setup_queries,
            "connection_reopens": reopens,
        }

    def get_metrics(self):
        return self.stats
