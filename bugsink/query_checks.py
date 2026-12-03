"""Fail tests on repeated SELECTs with the same SQL and application calling path."""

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
_ignored = ContextVar("ignore_n_plus_one", default=False)

# An experimental cutoff: distinguish callers without retaining the whole stack.
MAX_APPLICATION_FRAMES = 8

# immediate_atomic acquires the single-writer lock with this SELECT on MySQL/PostgreSQL.
# Like SQLite's BEGIN IMMEDIATE, this is transaction setup rather than an application lookup.
IMMEDIATE_ATOMIC_LOCK_SQL = (
    'SELECT "django_content_type"."id", "django_content_type"."app_label", "django_content_type"."model" '
    'FROM "django_content_type" ORDER BY "django_content_type"."id" ASC LIMIT 1 FOR UPDATE'
)


def application_call_path():
    application_modules = {"bugsink", *settings.BUGSINK_APPS} - {"performance"}
    path = []
    frame = sys._getframe(1)
    try:
        while frame is not None and len(path) < MAX_APPLICATION_FRAMES:
            module = frame.f_globals.get("__name__", "")
            if module == "bugsink.test_runner" and frame.f_code.co_name in {"checked", "BaseHandler__get_response"}:
                break
            if module.split(".")[0] in application_modules and module not in {
                    __name__, "bugsink.test_runner", "bugsink.transaction"}:
                filename = Path(frame.f_code.co_filename)
                if "tests" in module.split(".") or filename.stem.startswith(("test_", "tests")):
                    break
                # The instruction position also distinguishes two calls written on one source line.
                path.append((str(filename), frame.f_lineno, frame.f_lasti))
            frame = frame.f_back
    finally:
        del frame
    return tuple(path)


class QueryLocations:
    def __init__(self):
        self.counts = Counter()
        self.limits = {}

    def __call__(self, execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if _active_counter.get() is self and not _ignored.get() and sql.lstrip().upper().startswith("SELECT"):
            if sql.replace('`', '"') == IMMEDIATE_ATOMIC_LOCK_SQL:
                return result
            path = application_call_path()
            if path:
                key = (context["connection"].alias, path, sql)
                self.counts[key] += 1
                limit = _location_limit.get() or 1
                self.limits[key] = max(limit, self.limits.get(key, limit))
        return result

    def report(self, description):
        messages = []
        for (alias, path, sql), count in sorted(self.counts.items()):
            filename, line, _ = path[0]
            limit = self.limits[(alias, path, sql)]
            if count > limit:
                source = linecache.getline(filename, line).strip()
                # This formats a diagnostic, not SQL for execution.
                message = (
                    f"{description}: {count} SELECT queries on '{alias}' from {filename}:{line} "  # nosec B608
                    f"(limit {limit}).\n    {source}\n    SQL: {sql}"
                )
                if len(path) > 1:
                    message += "\n    Called through: " + " -> ".join(f"{file}:{row}" for file, row, _ in path[1:])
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
    ignore_token = _ignored.set(False)
    try:
        with ExitStack() as stack:
            for connection in connections.all():
                stack.enter_context(connection.execute_wrapper(counter))
            yield
    finally:
        _ignored.reset(ignore_token)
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



@contextmanager
def ignore_n_plus_one():
    """Exempt deliberate or deferred work; record the reason beside the use."""
    token = _ignored.set(True)
    try:
        yield
    finally:
        _ignored.reset(token)
