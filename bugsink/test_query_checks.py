# test-the-test: these tests check that repeated queries make a test fail.
# They also check that separate requests and tasks don't get counted together,
# and that the limits we deliberately allow still work.
# They don't check whether application tests use enough rows to expose N+1s.
# LLM generated, basically unreviewed

from concurrent.futures import ThreadPoolExecutor
from unittest import TestCase as RegularTestCase
from unittest.mock import patch
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import connection
from django.urls import reverse

from bugsink.app_settings import override_settings as override_bugsink_settings
from bugsink.test_utils import TransactionTestCase25251 as TransactionTestCase
from bugsink.transaction import durable_atomic
from issues.factories import denormalized_issue_fields
from issues.models import Issue
from projects.models import Project
from snappea import registry
from snappea.decorators import shared_task

from . import query_checks
from .query_checks import count_query_locations, query_location_limit, ignore_n_plus_one


class QueryChecksTestCase(TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.project = Project.objects.create(name="Query checks")
        Issue.objects.bulk_create([
            Issue(project=self.project, digest_order=i, **denormalized_issue_fields()) for i in range(1, 5)
        ])

    def fresh_issues(self, count=2):
        return list(Issue.objects.filter(project=self.project).order_by("digest_order")[:count])

    def test_lazy_project_loads_fail_inside_a_read_transaction(self):
        issues = self.fresh_issues()
        with self.assertRaisesRegex(AssertionError, r"2 SELECT queries.*issues/models.py"):
            with count_query_locations("issue labels"), durable_atomic():
                for issue in issues:
                    issue.friendly_id()

    def test_session_and_user_lookups_are_different_queries(self):
        user = get_user_model().objects.create_user(username="query-checks@example.com")
        self.client.force_login(user)
        response = self.client.get(reverse("preferences"))
        self.assertEqual(200, response.status_code)

    def test_different_parameter_values_still_count_as_the_same_query(self):
        first = self.fresh_issues(1)[0]
        other_project = Project.objects.create(name="Other project")
        second = Issue.objects.create(project=other_project, digest_order=1, **denormalized_issue_fields())
        issues = list(Issue.objects.filter(pk__in=[first.pk, second.pk]))
        with self.assertRaisesRegex(AssertionError, r"2 SELECT queries.*issues/models.py"):
            with count_query_locations("issue labels"):
                for issue in issues:
                    issue.friendly_id()

    def test_loading_projects_with_issues_avoids_the_failure(self):
        issues = list(Issue.objects.filter(project=self.project).select_related("project"))
        with count_query_locations("issue labels"):
            for issue in issues:
                issue.friendly_id()

    def test_independent_operations_do_not_add_up(self):
        for issue in self.fresh_issues():
            with count_query_locations("one issue label"):
                issue.friendly_id()

    def test_nested_operations_count_their_own_queries(self):
        first, second, third, fourth = self.fresh_issues(4)
        with count_query_locations("outer"), query_location_limit(2):
            first.friendly_id()
            with count_query_locations("inner"), query_location_limit(2):
                second.friendly_id()
                third.friendly_id()
            fourth.friendly_id()

    def test_local_allowance_still_has_a_limit(self):
        with count_query_locations("two allowed"), query_location_limit(2):
            for issue in self.fresh_issues():
                issue.friendly_id()
        with self.assertRaisesMessage(AssertionError, "(limit 2)"):
            with count_query_locations("three is too many"), query_location_limit(2):
                for issue in self.fresh_issues(3):
                    issue.friendly_id()

    def test_nested_operation_does_not_inherit_its_callers_allowance(self):
        with count_query_locations("outer"), query_location_limit(100):
            with self.assertRaisesMessage(AssertionError, "(limit 1)"):
                with count_query_locations("inner"):
                    for issue in self.fresh_issues():
                        issue.friendly_id()

    def test_application_exception_is_not_replaced_by_a_query_failure(self):
        with self.assertRaisesMessage(ValueError, "original failure"):
            with count_query_locations("failing operation"):
                for issue in self.fresh_issues():
                    issue.friendly_id()
                raise ValueError("original failure")

    def test_command_is_checked_automatically(self):
        class Command(BaseCommand):
            def handle(self, *args, **options):
                for issue in Issue.objects.all():
                    issue.friendly_id()

        with self.assertRaisesRegex(AssertionError, r"4 SELECT queries"):
            call_command(Command())

    def test_direct_and_eager_task_calls_are_checked_automatically(self):
        with patch.dict(registry.registry):
            @shared_task
            def render_labels():
                for issue in Issue.objects.all():
                    issue.friendly_id()

            for invoke in (render_labels, render_labels.delay):
                with self.subTest(invoke=invoke):
                    with self.assertRaisesRegex(AssertionError, r"4 SELECT queries"):
                        invoke()

    def test_worker_thread_is_checked_automatically(self):
        def render_in_worker():
            try:
                with count_query_locations("worker"):
                    for issue in Issue.objects.all():
                        issue.friendly_id()
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=1) as executor:
            with self.assertRaisesRegex(AssertionError, r"4 SELECT queries"):
                executor.submit(render_in_worker).result()

    @patch("phonehome.tasks._send_message", return_value=None)
    def test_phonehome_due_checks_have_different_callers(self, send):
        from phonehome.models import OutboundMessage
        from phonehome.tasks import send_if_due

        with override_bugsink_settings(PHONEHOME=True):
            send_if_due()
        self.assertEqual(1, OutboundMessage.objects.count())
        send.assert_called_once()

    def test_exemption_does_not_hide_queries_after_the_block(self):
        with self.assertRaisesRegex(AssertionError, r"2 SELECT queries"):
            with count_query_locations("labels"):
                with ignore_n_plus_one():
                    for issue in self.fresh_issues():
                        issue.friendly_id()
                for issue in self.fresh_issues():
                    issue.friendly_id()

    def test_exemption_does_not_hide_a_nested_operation(self):
        with count_query_locations("outer"), ignore_n_plus_one():
            with self.assertRaisesRegex(AssertionError, r"2 SELECT queries"):
                with count_query_locations("inner"):
                    for issue in self.fresh_issues():
                        issue.friendly_id()


class TransactionLockQueryTests(RegularTestCase):
    def test_only_the_exact_content_type_lock_query_is_exempt(self):
        counter = query_checks.QueryLocations()
        token = query_checks._active_counter.set(counter)
        self.addCleanup(query_checks._active_counter.reset, token)
        context = {"connection": SimpleNamespace(alias="default")}
        sql = (
            'SELECT "django_content_type"."id", "django_content_type"."app_label", "django_content_type"."model" '
            'FROM "django_content_type" ORDER BY "django_content_type"."id" ASC LIMIT 1 FOR UPDATE'
        )
        with patch.object(query_checks, "application_call_path", return_value=((__file__, 1, 0),)):
            # PostgreSQL quotes identifiers with double quotes; MySQL uses backticks.
            for quoted_sql in (sql, sql.replace('"', '`')):
                for _ in range(2):
                    counter(lambda *args: None, quoted_sql, None, False, context)
            counter.report("transaction locks")

            # Ordinary reads of that same table must still be checked.
            for _ in range(2):
                counter(lambda *args: None, sql.removesuffix(" FOR UPDATE"), None, False, context)
            with self.assertRaisesRegex(AssertionError, "2 SELECT queries"):
                counter.report("application reads")
