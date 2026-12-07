"""Turn a list of executed queries into the DB metrics.

Shared by the middleware's DBCollector (which reads ``connection.queries``
under ``DEBUG=True``) and by the QueryRecorder (which works without DEBUG), so
both report exactly the same numbers.

Each entry is a dict with:

- ``sql``: the SQL as displayed (parameters interpolated when available);
- ``time_ms``: execution time in milliseconds;
- ``signature``: normalized signature (see ``dev_insights.signature``);
- ``origin`` (optional): ``{"file", "line", "func"}`` captured at execution;
- ``traceback`` (optional): formatted stack captured at execution.

Two different counts come out of it:

- **duplicates** (unchanged since 0.1): the very same SQL text, parameters
  included, executed more than once;
- **similar** (new in 0.4): the same signature executed more than once — the
  classic N+1, where each query differs only in its parameters. Every exact
  duplicate is also similar.
"""

from collections import OrderedDict

from .suggest import link_suggestions, suggest


def _first(entries, key):
    for entry in entries:
        value = entry.get(key)
        if value:
            return value
    return None


def _origins(entries):
    """The distinct lines that ran the queries of a group, in order."""
    seen, origins = set(), []
    for entry in entries:
        origin = entry.get("origin")
        if origin:
            key = (origin.get("file"), origin.get("line"))
            if key not in seen:
                seen.add(key)
                origins.append(origin)
    return origins


def _group(entries, key):
    groups = OrderedDict()
    for entry in entries:
        groups.setdefault(entry[key], []).append(entry)
    return groups


def summarize(entries, slow_threshold_ms):
    total_time_ms = 0.0
    slow_queries = []
    for entry in entries:
        total_time_ms += entry["time_ms"]
        if entry["time_ms"] > slow_threshold_ms:
            item = {"sql": entry["sql"], "time_ms": round(entry["time_ms"], 2)}
            for extra in ("traceback", "origin"):
                if entry.get(extra):
                    item[extra] = entry[extra]
            slow_queries.append(item)

    duplicate_sqls = []
    for sql, group in _group(entries, "sql").items():
        if len(group) > 1:
            item = {"sql": sql, "count": len(group)}
            for extra in ("traceback", "origin"):
                value = _first(group, extra)
                if value:
                    item[extra] = value
            duplicate_sqls.append(item)

    similar_sqls = []
    for signature, group in _group(entries, "signature").items():
        if len(group) > 1:
            item = {
                "signature": signature,
                "count": len(group),
                "example": group[0]["sql"],
            }
            for extra in ("traceback", "origin"):
                value = _first(group, extra)
                if value:
                    item[extra] = value
            suggestion = suggest(signature, origins=_origins(group))
            if suggestion:
                item["suggestion"] = suggestion
            similar_sqls.append(item)
    # the suggestions of one request, looked at together (deferred FKs,
    # loops inside loops, chains cut in two groups)
    positions = {}
    for i, entry in enumerate(entries):
        positions.setdefault(entry["signature"], []).append(i)
    link_suggestions(similar_sqls, positions, entries)
    # the origins are sampled: say so, other lines may run the query too
    groups = _group(entries, "signature")
    for item in similar_sqls:
        group = groups[item["signature"]]
        with_origin = sum(1 for e in group if e.get("origin"))
        if item.get("suggestion") and with_origin < len(group):
            item["suggestion"]["origins_sampled"] = {
                "queries": len(group),
                "with_origin": with_origin,
            }
    # most repeated first: that is the one worth looking at
    similar_sqls.sort(key=lambda item: -item["count"])

    return {
        "query_count": len(entries),
        "total_db_time_ms": round(total_time_ms, 2),
        "slow_queries": slow_queries,
        "slow_query_count": len(slow_queries),
        "duplicate_query_count": sum(item["count"] for item in duplicate_sqls),
        "duplicate_sqls": duplicate_sqls,
        "similar_query_count": sum(item["count"] for item in similar_sqls),
        "similar_sqls": similar_sqls,
    }
