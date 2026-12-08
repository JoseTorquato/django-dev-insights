"""Settings of the example shop (Django, SQLite in memory, DEBUG=False as
test runners use). No pytest-django needed."""

import json
import os
import re

import django
import pytest
from django.conf import settings

if not settings.configured:
    settings.configure(
        DEBUG=False,
        # not a secret: only for these tests. Without it Django 4.2 fails
        # while reporting a view's exception (ExceptionReporter needs it),
        # and the view's own error never shows
        SECRET_KEY="eval-only-not-secret",
        DATABASES={
            "default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}
        },
        INSTALLED_APPS=["django.contrib.contenttypes", "shop"],
        ROOT_URLCONF="urls",
        TEMPLATES=[
            {
                "BACKEND": "django.template.backends.django.DjangoTemplates",
                "APP_DIRS": True,
            }
        ],
        ALLOWED_HOSTS=["testserver"],
        DEFAULT_AUTO_FIELD="django.db.models.AutoField",
        USE_TZ=True,
    )
    django.setup()


@pytest.fixture(autouse=True)
def shop_data():
    from shop.data import create_tables, seed

    create_tables()
    seed()


# Django runs exactly "SELECT " + ", ".join(["QUOTE(?)"] * n) (sqlite3/
# operations.py); SQLite's trace shows it with the values expanded, so each
# QUOTE() may hold one literal (number, NULL, 'string', X'hex') or "?", never
# a column, and nothing else may follow
_LITERAL = (
    r"(?:\?|NULL|-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?|'(?:[^']|'')*'|[xX]'[0-9a-fA-F]*')"
)
QUOTING = re.compile(rf"^SELECT QUOTE\({_LITERAL}\)(?:, QUOTE\({_LITERAL}\))*$")


@pytest.fixture(autouse=True)
def sqlite_statements(request):
    """For the evaluation harness only (examples/eval), when
    ``DDI_EVAL_SQL_LOG`` is set: counts every statement SQLite runs during
    each request, also those that do not go through Django (a raw sqlite3
    cursor), and writes ``{nodeid: [count per request]}`` to that file. The
    harness compares it with the queries django-dev-insights measured."""
    path = os.environ.get("DDI_EVAL_SQL_LOG")
    if not path:
        yield
        return
    from django.core.signals import request_finished, request_started
    from django.db import connection

    counts = []
    state = {"on": False}

    def trace(statement):
        # exactly what Django runs to format the parameters of a query for
        # display (sqlite3/operations.py, used by the recorder), not a query
        # of the view; anything else counts
        if state["on"] and not QUOTING.match(statement):
            counts[-1] += 1

    def started(**kwargs):
        counts.append(0)
        state["on"] = True

    def finished(**kwargs):
        state["on"] = False

    connection.ensure_connection()
    connection.connection.set_trace_callback(trace)
    request_started.connect(started)
    request_finished.connect(finished)
    try:
        yield
    finally:
        request_started.disconnect(started)
        request_finished.disconnect(finished)
        connection.connection.set_trace_callback(None)
        data = {}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        data[request.node.nodeid] = counts
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f)
