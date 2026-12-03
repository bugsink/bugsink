"""Check write transaction usage and time spent outside queries during tests."""

from contextlib import contextmanager
from functools import wraps
from argparse import ArgumentTypeError
from math import isfinite
from time import perf_counter
from unittest.mock import patch
from bugsink.utils import assert_

from django.core.handlers.base import BaseHandler
from django.core.management.base import BaseCommand
from django.db import connections, transaction
from django.test import TestCase as DjangoTestCase
from django.test.runner import DiscoverRunner
from django.test.utils import iter_test_cases

from .transaction import ImmediateAtomic
from performance.context_managers import QueryCounter
from .query_checks import count_query_locations, enable_query_checks


def non_query_milliseconds(value):
    milliseconds = float(value)
    if not isfinite(milliseconds) or milliseconds <= 0:
        raise ArgumentTypeError("Must be a finite, positive number of milliseconds.")
    return milliseconds


@contextmanager
def check_transaction_durations(limit_ms):
    if limit_ms is None:
        yield
        return

    original_enter = ImmediateAtomic.__enter__
    original_exit = ImmediateAtomic.__exit__
    timings = {}

    def enter(atomic_block):
        result = original_enter(atomic_block)
        connection = transaction.get_connection(atomic_block.using)
        queries = QueryCounter()
        wrapper = connection.execute_wrapper(queries)
        wrapper.__enter__()
        timings[atomic_block] = queries, wrapper, perf_counter()
        return result

    def exit(atomic_block, exc_type, exc_value, traceback):
        queries, wrapper, started = timings.pop(atomic_block)
        took = perf_counter() - started
        wrapper.__exit__(exc_type, exc_value, traceback)
        non_query_ms = (took - queries.duration) * 1000
        result = original_exit(atomic_block, exc_type, exc_value, traceback)
        if exc_type is None and non_query_ms > limit_ms:
            connection = transaction.get_connection(atomic_block.using)
            raise AssertionError(
                f"immediate_atomic({connection.alias}) spent {non_query_ms:.1f} ms outside query execution "
                f"(limit {limit_ms:g} ms; body {took * 1000:.1f} ms; "
                f"{queries.count} queries took {queries.duration * 1000:.1f} ms)."
            )
        return result

    with patch.object(ImmediateAtomic, "__enter__", enter), patch.object(ImmediateAtomic, "__exit__", exit):
        yield


@contextmanager
def require_write_transaction():
    """Reject writes outside immediate_atomic while a request, command handler or task runs.

    SQLite's PRAGMA query_only applies to a connection: ON makes SQLite reject writes, including writes in implicit
    transactions and durable_atomic. The test runner temporarily turns it OFF while ImmediateAtomic is active.
    """
    application_connection = connections["default"]
    if application_connection.vendor != "sqlite":
        yield
        return

    # If we're already inside an immediate_atomic block, don't do anything. This can happen if a task/view/command is
    # called from application code; in practice/typically: in eagerly executed tasks.
    if any(isinstance(block, ImmediateAtomic) for block in application_connection.atomic_blocks):
        yield
        return

    application_connection.ensure_connection()  # Django opens connections lazily; the PRAGMA needs an open one.
    sqlite_connection = application_connection.connection
    pragma_query_only_to_restore = sqlite_connection.execute("PRAGMA query_only").fetchone()[0]
    try:
        sqlite_connection.execute("PRAGMA query_only=ON")
        yield
    finally:
        assert_(application_connection.connection is sqlite_connection, (
            "Application code closed or replaced the database connection during a transaction write check"
        ))
        sqlite_connection.execute(f"PRAGMA query_only={pragma_query_only_to_restore}")


def check_write_transactions(function):
    # An already checked function needs no second wrapper.
    if getattr(function, "_checks_write_transactions", False):
        return function

    @wraps(function)
    def checked(*args, **kwargs):
        with count_query_locations(f"{function.__module__}.{function.__qualname__}"), require_write_transaction():
            return function(*args, **kwargs)

    checked._checks_write_transactions = True
    return checked


class TransactionTestRunner(DiscoverRunner):
    """Require DB writes in requests, tasks and commands to be in an immediate_atomic block.

    Also check time outside queries in immediate_atomic and reject repeated SELECTs at the same location.

    Hooked up like so:

    * The runner wraps Django's request handling and command handlers by patching BaseHandler.get_response and
      BaseCommand.__init__ for the duration of the test run.

    * shared_task wraps tasks with check_write_transactions only when settings.I_AM_RUNNING == "TEST".
    """

    def __init__(self, *args, immediate_atomic_max_non_query_ms=200, skip_immediate_atomic_non_query=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.immediate_atomic_max_non_query_ms = (
            None if skip_immediate_atomic_non_query else immediate_atomic_max_non_query_ms
        )

    @classmethod
    def add_arguments(cls, parser):
        super().add_arguments(parser)
        parser.add_argument(
            "--immediate-atomic-max-non-query-ms", type=non_query_milliseconds, default=200,
            help="Fail immediate_atomic blocks above this time outside query execution (default: 200 ms).",
        )
        parser.add_argument(
            "--skip-immediate-atomic-non-query", action="store_true",
            help="Disable timing checks for immediate_atomic blocks.",
        )

    def build_suite(self, test_labels=None, **kwargs):
        suite = super().build_suite(test_labels, **kwargs)
        for test in iter_test_cases(suite):
            if isinstance(test, DjangoTestCase):
                test_class = type(test)
                raise RuntimeError(
                    f"{test_class.__module__}.{test_class.__qualname__} inherits django.test.TestCase, "
                    "which hides transaction boundaries. Use TransactionTestCase25251 for database tests "
                    "or SimpleTestCase for tests without database access."
                )
        return suite

    def run_tests(self, test_labels, **kwargs):
        original_ImmediateAtomic__enter__ = ImmediateAtomic.__enter__
        original_ImmediateAtomic__exit__ = ImmediateAtomic.__exit__
        original_BaseCommand__init__ = BaseCommand.__init__
        original_BaseHandler__get_response = BaseHandler.get_response

        def ImmediateAtomic__enter__(atomic_block):
            application_connection = transaction.get_connection(atomic_block.using)
            if application_connection.alias != "default" or application_connection.vendor != "sqlite":
                return original_ImmediateAtomic__enter__(atomic_block)

            application_connection.ensure_connection()  # The PRAGMA needs an open SQLite connection.
            sqlite_connection = application_connection.connection
            pragma_query_only_to_restore = sqlite_connection.execute("PRAGMA query_only").fetchone()[0]
            if not pragma_query_only_to_restore:
                return original_ImmediateAtomic__enter__(atomic_block)

            atomic_block._pragma_query_only_to_restore = pragma_query_only_to_restore
            sqlite_connection.execute("PRAGMA query_only=OFF")
            try:
                return original_ImmediateAtomic__enter__(atomic_block)
            except BaseException:
                sqlite_connection.execute(f"PRAGMA query_only={atomic_block._pragma_query_only_to_restore}")
                del atomic_block._pragma_query_only_to_restore
                raise

        def ImmediateAtomic__exit__(atomic_block, *args):
            # Restore query_only before calling the original __exit__, which may run on_commit callbacks.
            # Those callbacks run outside the transaction and must use their own immediate_atomic for writes.
            # This doesn't break COMMIT.
            if hasattr(atomic_block, "_pragma_query_only_to_restore"):
                application_connection = transaction.get_connection(atomic_block.using)
                sqlite_connection = application_connection.connection
                sqlite_connection.execute(f"PRAGMA query_only={atomic_block._pragma_query_only_to_restore}")
                del atomic_block._pragma_query_only_to_restore

            return original_ImmediateAtomic__exit__(atomic_block, *args)

        def BaseCommand__init__(command, *args, **kwargs):
            original_BaseCommand__init__(command, *args, **kwargs)

            if command.handle.__module__.startswith("django."):
                # Django's own commands (including migrations and fixture loading) don't use our transaction model.
                return

            command.handle = check_write_transactions(command.handle)

        def BaseHandler__get_response(handler, request):
            # This wraps the whole view, including middleware. This might expose Django pain, but that's the point.
            def description():
                match = request.resolver_match
                return f"{request.method} {match.view_name if match is not None else 'request'}"

            with count_query_locations(description), require_write_transaction():
                return original_BaseHandler__get_response(handler, request)

        with (
            patch.object(ImmediateAtomic, "__enter__", ImmediateAtomic__enter__),
            patch.object(ImmediateAtomic, "__exit__", ImmediateAtomic__exit__),
            patch.object(BaseCommand, "__init__", BaseCommand__init__),
            patch.object(BaseHandler, "get_response", BaseHandler__get_response),
            check_transaction_durations(self.immediate_atomic_max_non_query_ms),
            enable_query_checks(),
        ):
            return super().run_tests(test_labels, **kwargs)
