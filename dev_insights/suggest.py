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


# ``a.b.c`` attribute chains on a line of code
_CHAIN = re.compile(r"[A-Za-z_]\w*(?:\s*\.\s*[A-Za-z_]\w*)+")
# manager / queryset methods that always run their own query: a prefetch
# would not be used by them (author.book_set.filter(...) after
# prefetch_related("book_set") still queries, one more time)
_QUERYING = frozenset(
    "filter exclude first last get latest earliest order_by values values_list "
    "count exists aggregate annotate distinct reverse in_bulk iterator only "
    "defer select_related prefetch_related extra raw get_or_create create "
    "update delete union intersection difference".split()
)


def _relation_index(models):
    """Every relation by attribute name: ``[(owner, name, target, many)]``.

    ``owner.<name>`` leads to ``target``; ``many`` when it is a manager
    (reverse FK, ManyToMany) rather than one object."""
    index = []
    for model in models:
        for field in model._meta.get_fields():
            if not field.is_relation or field.related_model is None:
                continue
            target = field.related_model._meta.concrete_model
            if field.auto_created and not getattr(field, "concrete", False):
                # reverse side: the accessor on this model
                if _hidden(field):
                    continue
                name = field.get_accessor_name()
                many = field.one_to_many or field.many_to_many
            elif field.many_to_many:
                name, many = field.name, True
            elif field.many_to_one or field.one_to_one:
                name, many = field.name, False
            else:
                continue  # GenericForeignKey and friends
            if name:
                index.append((model._meta.concrete_model, name, target, many))
    return index


def _resolve(candidate, chain, position, index):
    """The fix for ``candidate`` named at ``chain[position]``, walking back
    the relations before it (``note.article.author`` -> ``article__author``
    on Note). None if a step before it is not a relation that leads there."""
    model, name, method, relation = candidate
    path = [name]
    many = method == "prefetch_related"
    current = model._meta.concrete_model if model is not None else None
    for attr in reversed(chain[1:position]):
        if current is None:
            return None
        owners = {
            owner
            for owner, rel_name, target, rel_many in index
            if rel_name == attr and target is current
        }
        steps = {
            rel_many
            for owner, rel_name, target, rel_many in index
            if rel_name == attr and target is current
        }
        if len(owners) != 1 or len(steps) != 1:
            return None  # not a relation, or ambiguous: do not guess
        current = owners.pop()
        many = many or steps.pop()
        path.insert(0, attr)
    method = "prefetch_related" if many else "select_related"
    return (current if position > 1 else model, "__".join(path), method, relation)


def _named_on_line(candidates, line, index):
    """Resolutions of the candidates the line names (a list), or None when
    the line uses a prefetch candidate with a querying method."""
    found = []
    for chain_text in _CHAIN.findall(line):
        chain = [part.strip() for part in chain_text.split(".")]
        for position in range(1, len(chain)):
            for candidate in candidates:
                if chain[position] != candidate[1]:
                    continue
                after = chain[position + 1] if position + 1 < len(chain) else ""
                resolved = _resolve(candidate, chain, position, index)
                if resolved is None:
                    continue
                if resolved[2] == "prefetch_related" and after in _QUERYING:
                    return None  # .filter() / .first()...: prefetch would not help
                found.append(resolved)
    return list(dict.fromkeys(found))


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


def _pick(candidates, origins, index):
    """Every origin line must name a relation; their fixes are merged.

    One group can come from several lines (a serializer that reads
    ``a.writer`` and ``a.editor``, two FKs to the same table): the fix covers
    all of them, ``select_related("writer", "editor")``, or there is none."""
    unique = list(dict.fromkeys(candidates))
    picks = []
    for origin in origins:
        line = _source_line(origin)
        if not line:
            return None
        named = _named_on_line(unique, line, index)
        if not named:
            return None  # this line names no relation: the fix would not cover it
        picks.extend(named)
    picks = list(dict.fromkeys(picks))
    relations = {p[3] for p in picks}
    relation = relations.pop() if len(relations) == 1 else None
    # one model, one method: every named field in one call
    if len({p[0] for p in picks}) == 1 and len({p[2] for p in picks}) == 1:
        fields = list(dict.fromkeys(p[1] for p in picks))
        return (picks[0][0], fields, picks[0][2], relation)
    # several models, the same fix (two models with an "author" FK)
    agreed = _agree(picks)
    if agreed is not None:
        return (None, [agreed[1]], agreed[2], relation)
    return None


_PREFETCH_UNSAFE = re.compile(r"\bWHERE\b.*\bAND\b|\bLIMIT\b", re.IGNORECASE | re.S)


def suggest(signature, origin=None, origins=None):
    """A fix for an N+1 group, or None when it cannot be told for sure.

    ``origins`` (or a single ``origin``): the distinct lines of your code that
    ran the queries of the group, each ``{"file", "line", "func"}``. Every
    one of them must name the relation (``book.author``,
    ``note.article.author``); the relation is followed back through the
    attribute chain on the line, and the fixes of all lines are merged.
    ``prefetch_related`` is not suggested when the query has more conditions
    or a ``LIMIT`` (``.filter()``, ``.first()``), or when the line calls such
    a method on the manager: a prefetch would add a query, not remove one.
    """
    if origins is None:
        origins = [origin] if origin else []
    origins = [o for o in origins if o]
    try:
        from django.apps import apps

        if not apps.ready or not origins:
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
        if not candidates:
            return None
        choice = _pick(candidates, origins, _relation_index(models))
    except Exception:
        return None
    if choice is None:
        return None
    model, fields, method, relation = choice
    if method == "prefetch_related" and _PREFETCH_UNSAFE.search(signature):
        return None
    owner = f"{_label(model)}.objects" if model is not None else "queryset"
    args = ", ".join(f'"{f}"' for f in fields)
    return {
        "method": method,
        "model": f"{model._meta.app_label}.{_label(model)}" if model else None,
        "field": fields[0],
        "fields": fields,
        "relation": relation,
        "code": f"{owner}.{method}({args})",
    }


def format_suggestion(suggestion):
    """``try Book.objects.select_related("author")``, or an empty string."""
    if not suggestion:
        return ""
    return f"try {suggestion['code']} on the queryset that loads the rows"
