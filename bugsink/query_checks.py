"""Fail tests on repeated SELECTs with the same SQL and application location."""

from collections import Counter
from contextlib import contextmanager, ExitStack
from contextvars import ContextVar
import linecache
from pathlib import Path
import sys

from django.conf import settings
from django.db import connections


_enabled = False  # The test runner enables checking in task worker threads too.
_active_counter = ContextVar("query_location_counter", default=None)
_location_limit = ContextVar("query_location_limit", default=None)


def application_location():
    application_modules = {"bugsink", *settings.BUGSINK_APPS} - {"performance"}
    frame = sys._getframe(1)
    try:
        while frame is not None:
            module = frame.f_globals.get("__name__", "")
            if module.split(".")[0] in application_modules and module not in {
                    __name__, "bugsink.test_runner", "bugsink.transaction"}:
                path = Path(frame.f_code.co_filename)
                if "tests" in path.parts or path.stem.startswith(("test_", "tests")):
                    return None
                return str(path), frame.f_lineno
            frame = frame.f_back
    finally:
        del frame


class QueryLocations:
    def __init__(self):
        self.counts = Counter()
        self.limits = {}

    def __call__(self, execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if _active_counter.get() is self and sql.lstrip().upper().startswith("SELECT"):
            location = application_location()
            if location is not None:
                key = (context["connection"].alias, *location, sql)
                self.counts[key] += 1
                limit = _location_limit.get() or 1
                self.limits[key] = max(limit, self.limits.get(key, limit))
        return result

    def report(self, description):
        messages = []
        for (alias, filename, line, sql), count in sorted(self.counts.items()):
            limit = self.limits[(alias, filename, line, sql)]
            if count > limit:
                source = linecache.getline(filename, line).strip()
                message = (
                    f"{description}: {count} SELECT queries on '{alias}' from {filename}:{line} "
                    f"(limit {limit}).\n    {source}\n    SQL: {sql}"
                )
                messages.append(message)
        if messages:
            raise AssertionError("Repeated queries:\n" + "\n".join(messages))


@contextmanager
def enable_query_checks():
    global _enabled
    previous = _enabled
    _enabled = True
    try:
        yield
    finally:
        _enabled = previous


@contextmanager
def count_query_locations(description):
    if not _enabled:
        yield
        return

    counter = QueryLocations()
    token = _active_counter.set(counter)
    limit_token = _location_limit.set(None)
    try:
        with ExitStack() as stack:
            for connection in connections.all():
                stack.enter_context(connection.execute_wrapper(counter))
            yield
    finally:
        _location_limit.reset(limit_token)
        _active_counter.reset(token)
    counter.report(description() if callable(description) else description)


@contextmanager
def query_location_limit(limit):
    """Limit repetitions of each query at each location; explain the bound beside the allowance."""
    if limit < 1:
        raise ValueError("A local query limit must be positive.")
    token = _location_limit.set(limit)
    try:
        yield
    finally:
        _location_limit.reset(token)
