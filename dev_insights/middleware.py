import time
import logging
from logging import FileHandler

from django.conf import settings

from .collectors.db import DBCollector
from .collectors.connection import ConnectionCollector
from .collectors.template import TemplateCollector
from .formatters import format_output
from .sql_trace import patch_cursor_debug_wrapper
from .template_trace import patch_template_render
from .config import (
    OUTPUT_FORMAT,
    OUTPUT_LOGGER_NAME,
    OUTPUT_LOG_FILE,
    EXCLUDE_PATHS,
)

_request_logs = {}


def _request_log():
    """The JSONL request log, if ``settings.DEV_INSIGHTS_LOG_FILE`` is set.

    Read on every request (cheap), so the setting can change at runtime and in
    tests. ``DEV_INSIGHTS_LOG_MAX_BYTES`` sets the rotation size.
    """
    path = getattr(settings, "DEV_INSIGHTS_LOG_FILE", None)
    if not path:
        return None
    from .report import DEFAULT_LOG_MAX_BYTES, RequestLog

    max_bytes = getattr(settings, "DEV_INSIGHTS_LOG_MAX_BYTES", None)
    key = (str(path), max_bytes or DEFAULT_LOG_MAX_BYTES)
    log = _request_logs.get(key)
    if log is None:
        log = _request_logs[key] = RequestLog(*key)
    return log


class DevInsightsMiddleware:
    """
    Middleware that orchestrates collection of performance metrics.
    """

    def __init__(self, get_response):
        self.get_response = get_response
        from dev_insights.config import ENABLED_COLLECTORS

        collectors_map = {
            "db": DBCollector,
            "connection": ConnectionCollector,
            "template": TemplateCollector,
        }

        # classes, not instances: every request gets its own collectors. The
        # middleware is built once per process and the threaded dev server
        # (runserver's default) runs requests at the same time, so state kept
        # on a shared collector (start counts, receivers, stats) would mix
        # requests.
        self.collector_classes = [
            collectors_map[name]
            for name in ENABLED_COLLECTORS or []
            if name in collectors_map
        ]

        # Apply monkeypatches when DEBUG
        try:
            from django.conf import settings as _settings

            if getattr(_settings, "DEBUG", False):
                from dev_insights.config import ENABLE_TRACEBACKS as _enable_tb

                if _enable_tb:
                    patch_cursor_debug_wrapper()
                if "template" in (ENABLED_COLLECTORS or []):
                    patch_template_render()
        except Exception:
            pass

    def __call__(self, request):
        if not settings.DEBUG:
            return self.get_response(request)

        if EXCLUDE_PATHS and any(request.path.startswith(p) for p in EXCLUDE_PATHS):
            return self.get_response(request)

        request_start_time = time.time()

        collectors = []
        for cls in self.collector_classes:
            try:
                collectors.append(cls())
            except Exception:
                pass
        for collector in collectors:
            collector.start_collect()

        try:
            response = self.get_response(request)
        finally:
            for collector in collectors:
                collector.finish_collect()

        total_request_time = (time.time() - request_start_time) * 1000

        # Aggregate metrics
        final_metrics = {
            "path": request.path,
            "total_time_ms": round(total_request_time, 2),
        }
        for collector in collectors:
            collector_name = collector.__class__.__name__.replace(
                "Collector", ""
            ).lower()
            final_metrics[f"{collector_name}_metrics"] = collector.get_metrics()

        # Store metrics for the HTML panel
        from .store import record_metrics

        record_metrics(final_metrics)

        # Optional JSON Lines log, for tools that run in another process
        log = _request_log()
        if log is not None:
            from .report import log_record

            try:
                log.write(log_record(request, response, final_metrics))
            except Exception as exc:  # never break the request for the log
                print(f"dev-insights: could not write {log.path}: {exc}")

        # Format complete output (text or JSON)
        output_str = format_output(final_metrics)

        # If configured to emit JSON to a logger, do that instead of plain print
        if OUTPUT_FORMAT == "json" and OUTPUT_LOGGER_NAME:
            try:
                logger = logging.getLogger(OUTPUT_LOGGER_NAME)
                if not logger.handlers and OUTPUT_LOG_FILE:
                    fh = FileHandler(OUTPUT_LOG_FILE)
                    fh.setLevel(logging.INFO)
                    fh.setFormatter(logging.Formatter("%(message)s"))
                    logger.addHandler(fh)
                    logger.setLevel(logging.INFO)
                logger.info(output_str)
            except Exception:
                print(output_str)
        else:
            print(output_str)

        return response
