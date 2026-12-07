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
    currents = {model._meta.concrete_model} if model is not None else set()
    for attr in reversed(chain[1:position]):
        steps = [
            (owner, rel_many)
            for owner, rel_name, target, rel_many in index
            if rel_name == attr and target in currents
        ]
        if not steps:
            return None  # not a relation that leads there: do not guess
        manys = {rel_many for _, rel_many in steps}
        if len(manys) != 1:
            return None
        # several models can own the step (two models with an "article" FK):
        # the path is the same for all of them, only the model is unknown
        currents = {owner for owner, _ in steps}
        many = many or manys.pop()
        path.insert(0, attr)
    method = "prefetch_related" if many else "select_related"
    if position > 1:
        root = next(iter(currents)) if len(currents) == 1 else None
    else:
        root = model
    return (root, "__".join(path), method, relation)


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
    per_line = []
    for origin in origins:
        line = _source_line(origin)
        if not line:
            return None
        named = _named_on_line(unique, line, index)
        if not named:
            return None  # this line names no relation: the fix would not cover it
        per_line.append(named)
    if not per_line:
        return None
    picks = list(dict.fromkeys(p for named in per_line for p in named))
    methods = {p[2] for p in picks}
    if len(methods) != 1:
        return None
    method = methods.pop()
    relations = {p[3] for p in picks}
    relation = relations.pop() if len(relations) == 1 else None
    # a model that every line can use: its named fields, in one call
    # (letter.sender on one line, letter.receiver on another: Letter, even if
    # another model also has a "sender" FK)
    common = set.intersection(*({p[0] for p in named} for named in per_line))
    common.discard(None)
    if len(common) == 1:
        model = common.pop()
        fields = list(dict.fromkeys(p[1] for p in picks if p[0] is model))
        return (model, fields, method, relation)
    # several models (or none known), each needing the same fields
    fields = list(dict.fromkeys(p[1] for p in picks))
    by_model = {}
    for p in picks:
        by_model.setdefault(p[0], set()).add(p[1])
    if all(found == set(fields) for found in by_model.values()):
        return (None, fields, method, relation)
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
    return _as_suggestion(model, fields, method, relation, _relation_index(models))


def _target(model, path, index):
    """The model at the end of ``a__b__c`` from ``model``, or None."""
    current = model._meta.concrete_model
    for step in path.split("__"):
        targets = {
            target
            for owner, name, target, _ in index
            if owner is current and name == step
        }
        if len(targets) != 1:
            return None
        current = targets.pop()
    return current


def _valid(model, fields, method, index):
    """The safety net: the fix must build a query without errors. Nothing is
    executed: select_related is compiled to SQL (invalid or non-relational
    names raise FieldError), prefetch_related paths are walked in _meta."""
    if model is None:
        return True  # each step was checked when the chain was resolved
    try:
        if method == "select_related":
            str(model._default_manager.all().select_related(*fields).query)
            return True
        return all(_target(model, path, index) is not None for path in fields)
    except Exception:
        return False


def _as_suggestion(model, fields, method, relation, index):
    if not _valid(model, fields, method, index):
        return None
    owner = f"{_label(model)}.objects" if model is not None else "queryset"
    args = ", ".join(f'"{f}"' for f in fields)
    return {
        "method": method,
        "model": f"{model._meta.app_label}.{_label(model)}" if model else None,
        "field": fields[0],
        "fields": list(fields),
        "relation": relation,
        "code": f"{owner}.{method}({args})",
    }


# ---- the request as a whole ---------------------------------------------------------

_SELECT_LIST = re.compile(rf"^\s*SELECT\s+(.*?)\s+FROM\s+{_IDENT}", re.I | re.S)
_COLUMN = re.compile(rf"{_IDENT}\.{_IDENT}")


def _deferred_loads(signatures, models):
    """``{(model, fk name)}`` loaded one by one: a deferred FK (``only()`` /
    ``defer()`` without it). ``SELECT t.pk, t.<fk col> FROM t WHERE t.pk = ?``
    is Django loading that column for one row."""
    found = set()
    for signature in signatures:
        select = _SELECT_LIST.search(signature or "")
        parsed = _parse(signature)
        if not select or not parsed:
            continue
        _, table, where_column = parsed
        columns = [c[1] for c in _COLUMN.findall(select.group(1))]
        model = next(
            (m for m in models if m._meta.db_table == table and not m._meta.proxy), None
        )
        if model is None or len(columns) != 2:
            continue
        pk = model._meta.pk.column
        if where_column != pk or pk not in columns:
            continue
        other = [c for c in columns if c != pk][0]
        for field in model._meta.concrete_fields:
            if field.is_relation and field.column == other:
                found.add((model._meta.concrete_model, field.name))
    return found


def _interleaved(outer, inner):
    """``inner`` runs inside the loop of ``outer`` (positions in the request)."""
    return outer[0] < inner[0] < outer[-1]


def link_suggestions(groups, positions, entries=None):
    """Fix the suggestions of one request, looking at all its groups.

    ``groups``: the similar groups (dicts with ``signature`` and maybe
    ``suggestion``); ``positions``: signature -> indexes of its queries;
    ``entries``: the queries of the request, in order (to find the query
    that loaded the rows, see ``_check_loader``).

    - a deferred FK (only()/defer() without it): no select_related on it,
      Django would raise "cannot be both deferred and traversed";
    - a chain cut in two groups (``item`` and ``item__author``): the longer
      path covers both;
    - a loop inside another one (``for b in a.book_set.all(): b.tags``):
      one path from the outer rows, ``prefetch_related("book_set__tags")``.
    """
    try:
        from django.apps import apps

        models = apps.get_models()
        index = _relation_index(models)
    except Exception:
        return
    deferred = _deferred_loads([g["signature"] for g in groups], models)

    def model_of(s):
        if not s.get("model"):
            return None
        try:
            return apps.get_model(s["model"])._meta.concrete_model
        except Exception:
            return None

    def rebuild(group, model, fields, method, relation):
        suggestion = _as_suggestion(model, fields, method, relation, index)
        if suggestion is None:
            group.pop("suggestion", None)
        else:
            group["suggestion"] = suggestion

    with_fix = [g for g in groups if g.get("suggestion")]
    # deferred FK: drop the fix that would traverse it
    for g in with_fix:
        s = g["suggestion"]
        model = model_of(s)
        for path in s["fields"]:
            first = path.split("__")[0]
            if any(
                name == first and (model is None or owner is model)
                for owner, name in deferred
            ):
                g.pop("suggestion", None)
                break
    with_fix = [g for g in groups if g.get("suggestion")]
    # a loop inside another loop: one path from the outer rows
    for inner in with_fix:
        s_in = inner["suggestion"]
        inner_model = model_of(s_in)
        if inner_model is None:
            continue
        for outer in with_fix:
            if outer is inner or not outer.get("suggestion"):
                continue
            s_out = outer["suggestion"]
            outer_model = model_of(s_out)
            pos_out = positions.get(outer["signature"]) or []
            pos_in = positions.get(inner["signature"]) or []
            if outer_model is None or not pos_out or not pos_in:
                continue
            if not _interleaved(pos_out, pos_in):
                continue
            leads = [
                p
                for p in s_out["fields"]
                if _target(outer_model, p, index) is inner_model
            ]
            if len(leads) != 1:
                continue
            merged = [f"{leads[0]}__{p}" for p in s_in["fields"]]
            method = (
                "prefetch_related"
                if "prefetch_related" in (s_in["method"], s_out["method"])
                else "select_related"
            )
            fields = [p for p in s_out["fields"] if p != leads[0]] + merged
            rebuild(outer, outer_model, fields, method, s_out.get("relation"))
            if outer.get("suggestion"):
                inner["suggestion"] = dict(outer["suggestion"])
            break
    # a chain cut in two groups: the longer path covers the shorter one
    with_fix = [g for g in groups if g.get("suggestion")]
    original = {id(g): dict(g["suggestion"]) for g in with_fix}

    def covers(longer, shorter):
        same = (longer["model"], longer["method"]) == (
            shorter["model"],
            shorter["method"],
        )
        return same and all(
            any(q == p or q.startswith(p + "__") for q in longer["fields"])
            for p in shorter["fields"]
        )

    for short in with_fix:
        s = original[id(short)]
        best = max(
            (
                original[id(g)]
                for g in with_fix
                if g is not short and covers(original[id(g)], s)
            ),
            key=lambda c: sum(len(p) for p in c["fields"]),
            default=None,
        )
        if best is not None and best["fields"] != s["fields"]:
            short["suggestion"] = dict(best)
    # the query that loaded the rows: a union, an iterator, a prefetch
    if entries:
        skip = {g["signature"] for g in groups}
        for g in groups:
            if g.get("suggestion"):
                _check_loader(g, positions, entries, skip, index, model_of)


_SET_OPERATION = re.compile(r"\b(?:UNION|INTERSECT|EXCEPT)\b", re.IGNORECASE)
_LIMIT_1 = re.compile(r"\bLIMIT\s+1\b", re.IGNORECASE)


def _loader(entries, before, tables, skip):
    """Index of the query that loaded the rows of a group: the last SELECT
    on one of ``tables`` before its first query, that is not one of the N+1
    groups, a ``COUNT`` / ``EXISTS`` or a ``LIMIT 1`` (``.first()``)."""
    for i in range(min(before, len(entries)) - 1, -1, -1):
        signature = entries[i].get("signature") or ""
        if signature in skip or not signature.lstrip().upper().startswith("SELECT"):
            continue
        if _AGGREGATE.search(signature) or _LIMIT_1.search(signature):
            continue
        found = _FROM.search(signature)
        if found and found.group(1) in tables:
            return i
    return None


def _check_loader(group, positions, entries, skip, index, model_of):
    """The fix goes on the queryset that loaded the rows; check that query.
    When it cannot be told for sure, there is no fix.

    - not found, or recorded without knowing how Django ran it (sampled
      out, or a path that does not record ``loaded_by``): no fix;
    - a ``union()`` / ``intersection()`` / ``difference()``: Django refuses
      ``select_related`` / ``prefetch_related`` on it (NotSupportedError);
    - read by ``.iterator()`` without ``chunk_size`` (seen in Django's
      frames, not in the text of a line): ``prefetch_related`` is ignored
      (Django 4.2) or raises (5.x+), no prefetch fix;
    - loaded by a ``prefetch_related``: see ``_prefetch_fix``.
    """
    s = group["suggestion"]
    first = (positions.get(group["signature"]) or [None])[0]
    if first is None:
        return
    model = model_of(s)
    if model is not None:
        owners = {model}
    else:
        step = s["fields"][0].split("__")[0]
        owners = {owner for owner, name, _, _ in index if name == step}
    tables = {o._meta.db_table for o in owners}
    i = _loader(entries, first, tables, skip)
    if i is None or "loaded_by" not in entries[i]:
        group.pop("suggestion", None)
        return
    loader = entries[i]
    loaded_by = loader.get("loaded_by") or {}
    if _SET_OPERATION.search(loader.get("signature") or ""):
        group.pop("suggestion", None)
        return
    iterator = loaded_by.get("iterator")
    if (
        s["method"] == "prefetch_related"
        and iterator is not None
        and not iterator.get("chunk_size")
    ):
        group.pop("suggestion", None)
        return
    if "prefetch" not in loaded_by:
        return
    fix = _prefetch_fix(s, model, loaded_by["prefetch"], index)
    if fix is None:
        group.pop("suggestion", None)
    else:
        group["suggestion"] = fix


def _prefetch_fix(s, model, prefetch, index):
    """Rows loaded by ``prefetch_related``: the fix goes inside it,
    ``Root.objects.prefetch_related(Prefetch(lookup, queryset=...))``.

    Only when the whole original can be kept: a plain lookup, or a
    ``Prefetch`` with only ``to_attr`` (kept). Its own ``queryset`` (a
    filter, an order) cannot be rebuilt, so then there is no fix; nor when
    the rows are an intermediate level of a longer lookup."""
    from django.apps import apps

    if model is None or prefetch.get("queryset"):
        return None
    lookup, level, root = (prefetch.get(k) for k in ("lookup", "level", "root"))
    if not lookup or root is None or level != len(lookup.split("__")) - 1:
        return None
    try:
        root = apps.get_model(root)._meta.concrete_model
    except Exception:
        return None
    if _target(root, lookup, index) is not model:
        return None
    to_attr = prefetch.get("to_attr")
    if to_attr is not None and not re.fullmatch(r"[A-Za-z_]\w*", str(to_attr)):
        return None
    inner = s["code"]
    extra = f', to_attr="{to_attr}"' if to_attr else ""
    return {
        "method": "prefetch_related",
        "model": f"{root._meta.app_label}.{_label(root)}",
        "field": lookup,
        "fields": [lookup],
        # the relation of the inner fix (what runs once per row)
        "relation": s.get("relation"),
        "queryset": inner,
        **({"to_attr": to_attr} if to_attr else {}),
        "code": (
            f"{_label(root)}.objects.prefetch_related("
            f'Prefetch("{lookup}", queryset={inner}{extra}))'
        ),
    }


def format_suggestion(suggestion):
    """``try Book.objects.select_related("author")``, or an empty string."""
    if not suggestion:
        return ""
    text = f"try {suggestion['code']} on the queryset that loads the rows"
    sampled = suggestion.get("origins_sampled")
    if sampled:
        text += (
            f" (lines sampled from {sampled['with_origin']} of "
            f"{sampled['queries']} queries: other lines may run it too, "
            "measure again after the fix)"
        )
    return text
