from unittest import TestCase
from unittest.mock import patch

from .context_managers import QueryCounter


class QueryCounterTests(TestCase):
    def test_accumulates_duration_including_failed_queries(self):
        counter = QueryCounter()

        def execute(sql, params, many, context):
            if sql == "fails":
                raise ValueError("query failed")
            return "result"

        with patch("performance.context_managers.time.perf_counter", side_effect=[0, 0.25, 1, 1.5]):
            self.assertEqual("result", counter(execute, "works", None, False, {}))
            with self.assertRaisesRegex(ValueError, "query failed"):
                counter(execute, "fails", None, True, {})

        self.assertEqual(2, counter.count)
        self.assertEqual(0.75, counter.duration)
