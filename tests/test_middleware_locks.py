"""The middleware's shared state under concurrent requests, and collectors that
fail to start.

The threaded dev server (runserver's default) runs requests at the same time,
so the state that requests create on first use (the JSON Lines request log, the
JSON logger's file handler) must be created once.
"""

import logging
import threading
import time

import pytest
from django.test import override_settings

THREADS = 8


def _at_once(target):
    """Run ``target`` in THREADS threads released together; return results."""
    barrier = threading.Barrier(THREADS)
    results, errors = [None] * THREADS, []

    def run(i):
        try:
            barrier.wait()
            results[i] = target()
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors
    return results


def test_request_log_is_created_once_under_concurrent_requests(tmp_path, monkeypatch):
    import dev_insights.middleware as mw
    import dev_insights.report as report

    created = []
    real = report.RequestLog

    class SlowRequestLog(real):
        def __init__(self, *args, **kwargs):
            created.append(args)
            time.sleep(0.05)  # widen the window between the check and the store
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(report, "RequestLog", SlowRequestLog)
    monkeypatch.setattr(mw, "_request_logs", {})
    with override_settings(
        DEBUG=True, DEV_INSIGHTS_LOG_FILE=str(tmp_path / "requests.jsonl")
    ):
        logs = _at_once(mw._request_log)
    assert len(created) == 1
    assert all(log is logs[0] for log in logs)


def test_json_logger_handler_is_added_once_under_concurrent_requests(
    tmp_path, monkeypatch
):
    import dev_insights.middleware as mw

    name = "dev_insights_test_lock"
    logfile = tmp_path / "out.log"
    added = []
    real = logging.FileHandler

    class SlowFileHandler(real):
        def __init__(self, *args, **kwargs):
            added.append(args)
            time.sleep(0.05)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(mw, "FileHandler", SlowFileHandler)
    monkeypatch.setattr(mw, "OUTPUT_LOGGER_NAME", name)
    monkeypatch.setattr(mw, "OUTPUT_LOG_FILE", str(logfile))
    logger = logging.getLogger(name)
    try:
        loggers = _at_once(mw._json_logger)
        assert all(lg is logger for lg in loggers)
        assert len(added) == 1 and len(logger.handlers) == 1
        logger.info("one line")
        logger.handlers[0].flush()
        assert logfile.read_text().splitlines() == ["one line"]
    finally:
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()


def test_collectors_that_started_are_finished_when_another_fails_to_start():
    import dev_insights.middleware as mw

    events = []

    def collector(name, fail=False):
        class _C:
            def start_collect(self):
                events.append(("start", name))
                if fail:
                    raise RuntimeError(f"{name} failed to start")

            def finish_collect(self):
                events.append(("finish", name))

            def get_metrics(self):
                return {}

        _C.__name__ = f"{name}Collector"
        return _C

    def get_response(request):
        events.append(("view", None))
        return "ok"

    with override_settings(DEBUG=True):
        middleware = mw.DevInsightsMiddleware(get_response)
        middleware.collector_classes = [
            collector("A"),
            collector("B"),
            collector("C", fail=True),
            collector("D"),
        ]

        class Req:
            path = "/x/"

        with pytest.raises(RuntimeError, match="C failed to start"):
            middleware(Req())
    # A and B started and are finished; C failed, D never started; the view
    # did not run
    assert events == [
        ("start", "A"),
        ("start", "B"),
        ("start", "C"),
        ("finish", "A"),
        ("finish", "B"),
    ]
