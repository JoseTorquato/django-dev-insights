"""Concurrent requests through the middleware, as runserver's threads run
them. Run in its own process by tests/test_concurrency.py (Django settings
of its own, a SQLite file: an in-memory test database ignores close()).

    python _concurrent_requests.py <sqlite file> <scenario>

Prints a JSON object: request path -> the metrics the middleware recorded.
"""

import json
import sys
import threading

from django.conf import settings

settings.configure(
    DEBUG=True,
    DATABASES={
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": sys.argv[1],
            "CONN_MAX_AGE": 600,
        }
    },
    INSTALLED_APPS=[],
    TEMPLATES=[{"BACKEND": "django.template.backends.django.DjangoTemplates"}],
    DEV_INSIGHTS_CONFIG={"ENABLED_COLLECTORS": ["db", "connection", "template"]},
)

import django  # noqa: E402

django.setup()

from django.db import connection  # noqa: E402
from django.http import HttpResponse  # noqa: E402
from django.template import Context, Template  # noqa: E402
from django.test import RequestFactory  # noqa: E402

import dev_insights.store  # noqa: E402
from dev_insights.middleware import DevInsightsMiddleware  # noqa: E402

recorded = {}
lock = threading.Lock()


def record(metrics):
    with lock:
        recorded[metrics["path"]] = {
            "queries": metrics["db_metrics"]["query_count"],
            "templates": metrics["template_metrics"]["template_count"],
            "reopens": metrics["connection_metrics"]["connection_reopens"],
        }


dev_insights.store.record_metrics = record


def query(n=1):
    for i in range(n):
        with connection.cursor() as cursor:
            cursor.execute("SELECT %s", [i])


def render(n):
    for i in range(n):
        Template("{{ i }}").render(Context({"i": i}))


def run(requests):
    """``requests``: ``[(path, view)]``, one thread each, every thread with
    its connection already open by earlier queries (a previous request of
    that thread): a different number per thread, so a request that read
    another's start count would count wrong."""
    middleware = DevInsightsMiddleware(lambda request: request.view(request))
    factory = RequestFactory()

    def worker(path, view, before):
        query(before)  # this thread's persistent connection, open before
        request = factory.get(path)
        request.view = view
        try:
            middleware(request)
        finally:
            connection.close()

    threads = [
        threading.Thread(target=worker, args=(path, view, 1 + 3 * i))
        for i, (path, view) in enumerate(requests)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


def overlapping(reopens):
    """A and B both started; A runs and finishes first, then B. ``reopens``
    names who closes and reopens its connection: "a", "b" or "none"."""
    both_started = threading.Barrier(2)
    a_done = threading.Event()

    def work(reopen):
        query()
        if reopen:
            connection.close()
            query()

    def view_a(request):
        both_started.wait()
        work(reopens == "a")
        a_done.set()
        return HttpResponse()

    def view_b(request):
        both_started.wait()
        a_done.wait()
        work(reopens == "b")
        return HttpResponse()

    run([("/a/", view_a), ("/b/", view_b)])


def many(n=20):
    """n requests at once, every other one reopens; request i runs i + 1
    queries before (and i % 4 template renders)."""
    started = threading.Barrier(n)

    def make(i):
        def view(request):
            started.wait()
            query(i + 1)
            render(i % 4)
            if i % 2:
                connection.close()
                query()
            return HttpResponse()

        return view

    run([(f"/r{i}/", make(i)) for i in range(n)])


scenario = sys.argv[2]
if scenario == "many":
    many()
else:  # overlapping-a, overlapping-b, overlapping-none
    overlapping(scenario.split("-", 1)[1])
print(json.dumps(recorded, sort_keys=True))
