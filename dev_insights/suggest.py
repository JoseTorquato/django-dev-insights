"""Suggest ``select_related`` / ``prefetch_related`` for an N+1 group.

An N+1 is a query run once per row with a different id. Its signature tells
which table was filtered by which column, and Django's model metadata
(``_meta``) tells which relation produces exactly that query:

- ``FROM t WHERE t.pk = ?``: forward FK / OneToOne to ``t``
  -> ``select_related``;
- ``FROM t WHERE t.<unique fk col> = ?``: reverse OneToOne
  -> ``select_related``;
- ``FROM t WHERE t.<fk col> = ?``: reverse FK -> ``prefetch_related``;
- ``... WHERE <m2m table>.<col> = ?``: ManyToMany, either side
  -> ``prefetch_related``.

A suggestion is given only when the line of your code that ran the query
**names the relation** (``book.author``, ``author.book_set``): a query of the
right shape is not enough, because ``Author.objects.get(pk=i)`` in a loop or
``Book.objects.filter(author_id=i).count()`` produce the same shape and are
not fixed by ``select_related`` / ``prefetch_related``. So there is no
suggestion (``None``) when:

- the SQL does not match one of the shapes above, or is a ``COUNT`` /
  ``EXISTS`` (``SELECT 1 AS``);
- the table or column is not a model's;
- there is no origin line (an N+1 from a template: the origin is the
  ``render(...)`` line), or it names none of the candidate relations, or it
  names several that need different fixes.

Several candidates named on the line that need the same fix
(``.select_related("author")``) give that fix without a model.
"""

import linecache
import re

# "table"."column" with Django's quoting (double quotes or backticks)
_Q = r"[\"`]"
_IDENT = rf"{_Q}?(\w+){_Q}?"
_FROM = re.compile(rf"\bFROM\s+{_IDENT}", re.IGNORECASE)
_WHERE = re.compile(
    rf"\bWHERE\s+\(?\s*{_IDENT}\.{_IDENT}\s*(?:=\s*\?|IN\s*\()", re.IGNORECASE
)


_AGGREGATE = re.compile(
    r"^\s*SELECT\s+(?:DISTINCT\s+)?(?:COUNT\s*\(|1\s+AS\b|\(?\s*EXISTS\b)"
    r"|\bEXISTS\s*\(",
    re.IGNORECASE,
)


def _parse(signature):
    sql = signature or ""
    if not sql.lstrip().upper().startswith("SELECT"):
        return None
    if _AGGREGATE.search(sql):  # .count() / .exists(): not loading related rows
        return None
    from_match = _FROM.search(sql)
    where_match = _WHERE.search(sql)
    if not from_match or not where_match:
        return None
    return from_match.group(1), where_match.group(1), where_match.group(2)


def _hidden(rel):
    """A relation with no reverse accessor (``related_name="+"``).
    ``hidden`` since Django 5.1, ``is_hidden()`` before."""
    if hasattr(rel, "hidden"):
        return bool(rel.hidden)
    return rel.is_hidden()


def _label(model):
    return model.__name__


def _forward_candidates(models, table, column):
    """Forward FK / OneToOne fields whose target is ``table``.``column``."""
    target = next(
        (m for m in models if m._meta.db_table == table and not m._meta.proxy), None
    )
    if target is None:
        return []
    found = []
    for model in models:
        for field in model._meta.get_fields():
            if not getattr(field, "concrete", False) or not field.is_relation:
                continue
            if not (field.many_to_one or field.one_to_one):
                continue
            related = field.related_model
            # a FK to a proxy model reads the concrete model's table
            if related is None or related._meta.concrete_model is not target:
                continue
            if field.target_field.column != column:
                continue
            kind = "one_to_one" if field.one_to_one else "fk"
            found.append((model, field.name, "select_related", kind))
    return found


def _reverse_candidates(models, from_table, table, column):
    """Reverse FK / OneToOne: ``table`` filtered by one of its FK columns."""
    if from_table != table:
        return []
    model = next((m for m in models if m._meta.db_table == table), None)
    if model is None:
        return []
    found = []
    for field in model._meta.get_fields():
        if not getattr(field, "concrete", False) or not field.is_relation:
            continue
        if not (field.many_to_one or field.one_to_one):
            continue
        if field.column != column:
            continue
        accessor = field.remote_field.get_accessor_name()
        if not accessor or _hidden(field.remote_field):
            continue
        # a unique ForeignKey still gives a manager (author.badge_set):
        # only a OneToOneField gives one object
        if field.one_to_one:
            found.append(
                (field.related_model, accessor, "select_related", "reverse_one_to_one")
            )
        else:
            found.append(
                (field.related_model, accessor, "prefetch_related", "reverse_fk")
            )
    return found


def _m2m_candidates(models, table, column):
    """ManyToMany through table ``table`` filtered by one of its two columns."""
    found = []
    for model in models:
        for field in model._meta.get_fields():
            # the field declared on the model (not the reverse ManyToManyRel);
            # not "concrete": Django 6 says an M2M field is not concrete
            if not field.many_to_many or field.auto_created:
                continue
            if not hasattr(field, "m2m_db_table"):
                continue
            if field.m2m_db_table() != table:
                continue
            if column == field.m2m_column_name():
                found.append((model, field.name, "prefetch_related", "m2m"))
            elif column == field.m2m_reverse_name():
                accessor = field.remote_field.get_accessor_name()
                if accessor and not _hidden(field.remote_field):
                    found.append(
                        (
                            field.related_model,
                            accessor,
                            "prefetch_related",
                            "reverse_m2m",
                        )
                    )
    return found


def _source_line(origin):
    if not origin or not origin.get("file"):
        return ""
    return linecache.getline(origin["file"], origin["line"]) or ""


def _agree(candidates):
    """One answer for several candidates, if they all mean the same fix.

    Two models with an ``author`` FK to the same table run the same query;
    ``.select_related("author")`` is right for either, so the fix is given
    without the model. Different fields or methods: no answer."""
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    fixes = {(c[1], c[2]) for c in candidates}
    if len(fixes) != 1:
        return None
    relations = {c[3] for c in candidates}
    field, method = fixes.pop()
    return (None, field, method, relations.pop() if len(relations) == 1 else None)


def _pick(candidates, origin):
    unique = list(dict.fromkeys(candidates))
    # always: the line that ran the query must follow the relation by name
    line = _source_line(origin)
    if not line:
        return None
    named = [c for c in unique if re.search(rf"\.{re.escape(c[1])}\b", line)]
    return _agree(named)


def suggest(signature, origin=None):
    """A fix for an N+1 group, or None when it cannot be told for sure.

    ``origin`` (optional, ``{"file", "line", "func"}``) is only used to choose
    between several relations that would run the same query: the one whose
    name appears as ``.name`` on that line.
    """
    try:
        from django.apps import apps

        if not apps.ready:
            return None
        parsed = _parse(signature)
        if parsed is None:
            return None
        from_table, table, column = parsed
        models = apps.get_models()
        candidates = (
            _forward_candidates(models, table, column)
            + _reverse_candidates(models, from_table, table, column)
            + _m2m_candidates(models, table, column)
        )
        choice = _pick(candidates, origin)
    except Exception:
        return None
    if choice is None:
        return None
    model, field, method, relation = choice
    owner = f"{_label(model)}.objects" if model is not None else "queryset"
    return {
        "method": method,
        "model": f"{model._meta.app_label}.{_label(model)}" if model else None,
        "field": field,
        "relation": relation,
        "code": f'{owner}.{method}("{field}")',
    }


def format_suggestion(suggestion):
    """``try Book.objects.select_related("author")``, or an empty string."""
    if not suggestion:
        return ""
    return f"try {suggestion['code']} on the queryset that loads the rows"
