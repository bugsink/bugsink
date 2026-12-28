import os
from glob import glob
import json
import io
import uuid
import time
import tempfile
import gzip  # intentionally uses C-zlib to test compatibility with the Rust codec
import struct
import brotli_rs as brotli
from hashlib import sha1

import datetime
import symalot
from unittest.mock import patch
from unittest import TestCase as RegularTestCase
from dateutil.relativedelta import relativedelta

from django.test import tag
from django.contrib.auth import get_user_model
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django.test.client import RequestFactory, BOUNDARY, MULTIPART_CONTENT, encode_multipart
from django.core.exceptions import ValidationError
from django.db import connection

from bugsink.test_utils import TransactionTestCase25251 as TransactionTestCase
from bugsink.transaction import immediate_atomic
from projects.models import Project, ProjectMembership
from events.factories import create_event_data, create_event
from events.retention import evict_for_max_events
from events.storage_registry import override_event_storages
from events.models import InstallationEventCountsPerHour, IssueEventCountsPerHour, ProjectEventCountsPerHour, Event
from events.usage import hour_bucket
from issues.factories import get_or_create_issue
from issues.grouping_mechanisms import (
    GROUPING_TRANSITION_PERIOD,
    CURRENT_GROUPING_MECHANISM,
    BUGSINK_GROUPING_V2,
    BUGSINK_GROUPING_V1,
    GROUPING_MECHANISMS,
    GroupingMechanism,
    MECHANISM_INDEPENDENT_GROUPING,
)
from issues.models import IssueStateManager, Issue, TurningPoint, TurningPointKind, Grouping
from issues.utils import get_values
from bugsink.app_settings import override_settings
from bugsink.streams import UnclosableBytesIO
from compat.timestamp import format_timestamp
from compat.dsn import get_header_value
from bsmain.models import AuthToken
from bsmain.management.commands.send_json import Command as SendJsonCommand
from phonehome.models import Installation
from snappea.models import Task, queue_is_full
from snappea.settings import get_settings as get_snappea_settings
from files.models import File, FileMetadata
from sentry.minidump import merge_minidump_event

from .views import IngestSecurityAPIView, MinidumpAPIView
from .digestion import (
    count_installation_periods_and_act_on_it,
    count_project_periods_and_act_on_it,
)
from .parsers import readuntil, NewlineFinder, ParseError, LengthFinder, StreamingEnvelopeParser
from .event_counter import check_for_thresholds
from .filestore import get_filename_for_event_id
from .tasks import digest, digest_event_atomically
from .header_validators import (
    validate_envelope_headers, validate_item_headers, validate_sent_at, filter_valid_item_headers,
    filter_valid_envelope_headers)


def _digest_params(event_data, project, request, now=None):
    if now is None:
        now = datetime.datetime.now(datetime.timezone.utc)

    # adapter to quickly reuse existing tests on refactored code. let's see where the code ends up before spending
    # considerable time on rewriting the tests
    return {
        "event_metadata": {
            "event_id": event_data["event_id"],
            "project_id": project.id,
            "ingested_at": format_timestamp(now),
        },
        "event_data": event_data,
        "digested_at": now,
    }


def _readlines(filename):
    with open(filename) as f:
        return f.readlines()


class IngestQueueLimitTestCase(TransactionTestCase):
    databases = {"default", "snappea"}

    def test_ingestion_stops_at_queue_limit(self):
        project = Project.objects.create(name="test")

        def post(endpoint, data, content_type):
            return self.client.post(f"/api/{project.pk}/{endpoint}/?sentry_key={project.sentry_key.hex}",
                                    data=data, content_type=content_type)

        with (tempfile.TemporaryDirectory() as tempdir, override_settings(INGEST_STORE_BASE_DIR=tempdir),
              patch.dict(get_snappea_settings(), QUEUE_SIZE=1, TASK_ALWAYS_EAGER=False, WAKEUP_CALLS_DIR=tempdir)):
            self.assertEqual(post("store", b"{}", "application/json").status_code, 200)
            files = os.listdir(tempdir)
            for endpoint, body, content_type in [
                    ("store", b"{}", "application/json"), ("envelope", b"{}\n", "application/x-sentry-envelope"),
                    ("security", b'{"csp-report": {}}', "application/csp-report"), ("minidump", {}, MULTIPART_CONTENT)]:
                with self.subTest(endpoint=endpoint):
                    self.assertEqual(post(endpoint, body, content_type).status_code, 429)
            self.assertCountEqual(files, os.listdir(tempdir))
            self.assertEqual(Task.objects.count(), 1)

    def test_queue_limit_with_gaps(self):
        Task.objects.create(id=20, task_name="first")
        Task.objects.create(id=22, task_name="last")
        with patch.dict(get_snappea_settings(), QUEUE_SIZE=3, TASK_ALWAYS_EAGER=False):
            self.assertTrue(queue_is_full())
            Task.objects.filter(id=20).delete()
            self.assertFalse(queue_is_full())
        with patch.dict(get_snappea_settings(), QUEUE_SIZE=1, TASK_ALWAYS_EAGER=True):
            self.assertFalse(queue_is_full())


class IngestViewTestCase(TransactionTestCase):
    # this TestCase started out as focussed on alert-sending, but has grown beyond that. Sometimes simply by extending
    # existing tests. This is not a problem in itself, but may be slightly confusing if you don't realize that.

    # We use TransactionTestCase because of the following:
    #
    # > Django’s TestCase class wraps each test in a transaction and rolls back that transaction after each test, in
    # > order to provide test isolation. This means that no transaction is ever actually committed, thus your
    # > on_commit() callbacks will never be run.
    # > [..]
    # > Another way to overcome the limitation is to use TransactionTestCase instead of TestCase. This will mean your
    # > transactions are committed, and the callbacks will run. However [..] significantly slower [..]

    def setUp(self):
        super().setUp()

        # RequestFactory builds `Request` objects for us to pass to the view methods during tests
        self.request_factory = RequestFactory()

        # the existence of loud/quiet reflect that parts of this test focusses on alert-sending
        self.loud_project = Project.objects.create(
            name="loud",
            alert_on_new_issue=True,
            alert_on_regression=True,
            alert_on_unmute=True,
        )
        self.quiet_project = Project.objects.create(
            name="quiet",
            alert_on_new_issue=False,
            alert_on_regression=False,
            alert_on_unmute=False,
        )

    @patch("ingest.tasks.send_new_issue_alert")
    @patch("ingest.tasks.send_regression_alert")
    @patch("issues.models.send_unmute_alert")
    def test_ingest_view_new_issue_alert(self, send_unmute_alert, send_regression_alert, send_new_issue_alert):
        request = self.request_factory.post("/api/1/store/")

        digest_event_atomically(**_digest_params(create_event_data(), self.loud_project, request))

        self.assertTrue(send_new_issue_alert.delay.called)
        self.assertFalse(send_regression_alert.delay.called)
        self.assertFalse(send_unmute_alert.delay.called)
        self.assertEqual(1, Issue.objects.count())
        self.assertEqual("\n", Issue.objects.get().events_at)
        self.assertEqual(1, TurningPoint.objects.count())
        self.assertEqual(TurningPointKind.FIRST_SEEN, TurningPoint.objects.first().kind)

    @patch("ingest.tasks.count_project_periods_and_act_on_it")
    @patch("ingest.tasks.count_installation_periods_and_act_on_it")
    @patch("ingest.tasks.evict_for_max_events")
    @patch("events.tasks.delete_by_age_until_under_retention_max.delay")
    def test_ingest_view_zero_retention_short_circuits(
            self, cleanup_delay, evict_for_max_events, count_installation, count_project):
        self.quiet_project.retention_max_event_count = 0
        self.quiet_project.save(update_fields=["retention_max_event_count"])

        request = self.request_factory.post("/api/1/store/")

        digest_event_atomically(**_digest_params(create_event_data(), self.quiet_project, request))

        self.assertFalse(count_installation.called)
        self.assertFalse(count_project.called)
        self.assertFalse(evict_for_max_events.called)
        self.assertFalse(cleanup_delay.called)
        self.assertEqual(0, Event.objects.filter(project=self.quiet_project).count())
        self.assertEqual(0, Issue.objects.filter(project=self.quiet_project).count())

    @patch("ingest.tasks.send_new_issue_alert")
    @patch("ingest.tasks.send_regression_alert")
    @patch("issues.models.send_unmute_alert")
    def test_ingest_view_regression_alert(self, send_unmute_alert, send_regression_alert, send_new_issue_alert):
        event_data = create_event_data()

        issue, _ = get_or_create_issue(self.loud_project, event_data)
        issue.is_resolved = True
        issue.save()

        request = self.request_factory.post("/api/1/store/")

        digest_event_atomically(**_digest_params(event_data, self.loud_project, request))

        self.assertFalse(send_new_issue_alert.delay.called)
        self.assertTrue(send_regression_alert.delay.called)
        self.assertFalse(send_unmute_alert.delay.called)
        self.assertEqual(1, TurningPoint.objects.count())
        self.assertEqual(TurningPointKind.REGRESSED, TurningPoint.objects.first().kind)

    @patch("ingest.tasks.send_new_issue_alert")
    @patch("ingest.tasks.send_regression_alert")
    @patch("issues.models.send_unmute_alert")
    def test_ingest_view_funny_state(self, send_unmute_alert, send_regression_alert, send_new_issue_alert):
        # "funny", because we build an issue with a funny state (muted, resolved) on purpose to check that only a
        # regression alert is sent.
        event_data = create_event_data()

        issue, _ = get_or_create_issue(self.loud_project, event_data)

        # creation of the funny state:
        IssueStateManager.mute(issue, "[{\"period\": \"day\", \"nr_of_periods\": 1, \"volume\": 1}]")
        issue.is_resolved = True  # by setting this manually, we avoid the state-sanitizer code in IssueStateManager
        issue.save()

        request = self.request_factory.post("/api/1/store/")

        digest_event_atomically(**_digest_params(event_data, self.loud_project, request))

        self.assertFalse(send_new_issue_alert.delay.called)
        self.assertTrue(send_regression_alert.delay.called)
        self.assertFalse(send_unmute_alert.delay.called)
        self.assertEqual(1, TurningPoint.objects.count())
        self.assertEqual(TurningPointKind.REGRESSED, TurningPoint.objects.first().kind)

    @patch("ingest.tasks.send_new_issue_alert")
    @patch("ingest.tasks.send_regression_alert")
    @patch("issues.models.send_unmute_alert")
    def test_ingest_view_unmute_alert_for_vbc(self, send_unmute_alert, send_regression_alert, send_new_issue_alert):
        event_data = create_event_data()

        issue, _ = get_or_create_issue(self.loud_project, event_data)

        IssueStateManager.mute(issue, "[{\"period\": \"day\", \"nr_of_periods\": 1, \"volume\": 1}]")
        issue.save()

        request = self.request_factory.post("/api/1/store/")

        digest_event_atomically(**_digest_params(event_data, self.loud_project, request))

        self.assertFalse(send_new_issue_alert.delay.called)
        self.assertFalse(send_regression_alert.delay.called)
        self.assertTrue(send_unmute_alert.delay.called)
        self.assertEqual(1, TurningPoint.objects.count())
        self.assertEqual(TurningPointKind.UNMUTED, TurningPoint.objects.first().kind)
        self.assertEqual(send_unmute_alert.delay.call_args[0][0], str(issue.id))
        self.assertEqual(
            send_unmute_alert.delay.call_args[0][1], "More than 1 events per 1 day occurred, unmuting the issue.")

    @patch("ingest.tasks.send_new_issue_alert")
    @patch("ingest.tasks.send_regression_alert")
    @patch("issues.models.send_unmute_alert")
    def test_ingest_view_unmute_alert_after_time(self, send_unmute_alert, send_regression_alert, send_new_issue_alert):
        event_data = create_event_data()

        issue, _ = get_or_create_issue(self.loud_project, event_data)

        IssueStateManager.mute(issue, unmute_after=timezone.now() + datetime.timedelta(days=1))
        issue.save()

        request = self.request_factory.post("/api/1/store/")

        digest_event_atomically(**_digest_params(
            event_data,
            self.loud_project,
            request,
            now=timezone.now() + datetime.timedelta(days=2),
        ))
        self.assertFalse(send_new_issue_alert.delay.called)
        self.assertFalse(send_regression_alert.delay.called)
        self.assertTrue(send_unmute_alert.delay.called)
        self.assertEqual(1, TurningPoint.objects.count())
        self.assertEqual(TurningPointKind.UNMUTED, TurningPoint.objects.first().kind)
        self.assertEqual(send_unmute_alert.delay.call_args[0][0], str(issue.id))
        self.assertTrue("An event was observed after the mute-deadline of" in send_unmute_alert.delay.call_args[0][1])

    @patch("ingest.tasks.count_project_periods_and_act_on_it")
    @patch("ingest.tasks.count_installation_periods_and_act_on_it")
    @patch("ingest.tasks.evict_for_max_events")
    @patch("events.tasks.delete_by_age_until_under_retention_max.delay")
    def test_ingest_view_zero_retention_schedules_cleanup_for_stored_events(
            self, cleanup_delay, evict_for_max_events, count_installation, count_project):
        self.quiet_project.retention_max_event_count = 0
        self.quiet_project.save(update_fields=["retention_max_event_count"])

        event_data = create_event_data()
        issue, _ = get_or_create_issue(self.quiet_project, event_data)
        create_event(self.quiet_project, issue, event_data=event_data)
        issue.stored_event_count = 1
        issue.save(update_fields=["stored_event_count"])
        self.quiet_project.stored_event_count = 1
        self.quiet_project.save(update_fields=["stored_event_count"])

        request = self.request_factory.post("/api/1/store/")

        digest_event_atomically(**_digest_params(event_data, self.quiet_project, request))

        self.assertFalse(count_installation.called)
        self.assertFalse(count_project.called)
        self.assertFalse(evict_for_max_events.called)
        cleanup_delay.assert_called_once_with(self.quiet_project.id)

    @patch("ingest.tasks.send_new_issue_alert")
    @patch("ingest.tasks.send_regression_alert")
    @patch("issues.models.send_unmute_alert")
    def test_ingest_view_no_alerts(self, send_unmute_alert, send_regression_alert, send_new_issue_alert):
        request = self.request_factory.post("/api/1/store/")

        # the thing we want to test here is "are no alerts sent when alerting is turned off"; but to make sure our test
        # doesn't silently break we've included the positive case in the loop here.
        for (expected_called, project) in [(False, self.quiet_project), (True, self.loud_project)]:
            # new event
            digest_event_atomically(**_digest_params(create_event_data(), project, request))

            self.assertEqual(expected_called, send_new_issue_alert.delay.called)

            issue = Issue.objects.get(project=project)
            issue.is_resolved = True
            issue.save()

            # regression
            digest_event_atomically(**_digest_params(create_event_data(), project, request))

            self.assertEqual(expected_called, send_regression_alert.delay.called)

            # mute
            issue = Issue.objects.get(project=project)
            IssueStateManager.mute(issue, "[{\"period\": \"day\", \"nr_of_periods\": 1, \"volume\": 3}]")
            issue.save()

            # unmute via API
            digest_event_atomically(**_digest_params(create_event_data(), project, request))

            self.assertEqual(expected_called, send_unmute_alert.delay.called)

    def test_regression_on_first_event_for_release_when_declared_as_resolved_by_next(self):
        # a "regression" test about regressions: when the first event of a release is a regression, it should be
        # detected but this wasn't the case in the past.

        project = Project.objects.create(name="test")
        request = self.request_factory.post("/api/1/store/")

        # new event
        digest_event_atomically(**_digest_params(create_event_data(), project, request))

        issue = Issue.objects.get(project=project)
        issue.is_resolved = True
        issue.is_resolved_by_next_release = True
        issue.save()

        # regression, on new release
        event_data = create_event_data()
        event_data["release"] = "1.0"
        digest_event_atomically(**_digest_params(event_data, project, request))

        issue = Issue.objects.get(project=project)
        self.assertEqual(False, issue.is_resolved)

    def test_deal_with_double_event_ids(self):
        request = self.request_factory.post("/api/1/store/")

        project = self.quiet_project

        event_data = create_event_data()

        # first time
        digest_event_atomically(**_digest_params(event_data, project, request))

        with self.assertRaises(ValidationError):
            # second time
            digest_event_atomically(**_digest_params(event_data, project, request))

    def test_ingest_view_stores_events_at(self):
        request = self.request_factory.post("/api/1/store/")

        event_data = create_event_data()
        event_data["release"] = "1.0"

        digest_event_atomically(**_digest_params(event_data, self.loud_project, request))

        self.assertEqual(1, Issue.objects.count())
        self.assertEqual("1.0\n", Issue.objects.get().events_at)

    @tag("samples")
    def test_envelope_endpoint(self):
        # dirty copy/paste from the integration test, let's start with "something", we can always clean it later.
        project = Project.objects.create(name="test")

        sentry_auth_header = get_header_value(f"http://{ project.sentry_key }@hostisignored/{ project.id }")

        SAMPLES_DIR = os.getenv("SAMPLES_DIR", "../event-samples")

        filename = glob(SAMPLES_DIR + "/bugsink/contexts.json")[0]  # pick a fixed one for reproducibility

        for i, include_event_id in enumerate([True, False]):
            with open(filename) as f:
                data = json.loads(f.read())

            data["event_id"] = uuid.uuid4().hex  # for good measure we reset this to avoid duplicates.

            if "timestamp" not in data:
                # as per send_json command ("weirdly enough a large numer of sentry test data don't actually...")
                data["timestamp"] = time.time()

            event_id = data["event_id"]
            if not include_event_id:
                del data["event_id"]

            data_bytes = json.dumps(data).encode("utf-8")
            data_bytes = (
                b'{"event_id": "%s"}\n{"type": "event"}\n' % event_id.encode("utf-8") + data_bytes)

            response = self.client.post(
                f"/api/{ project.id }/envelope/",
                content_type="application/json",
                headers={
                    "X-Sentry-Auth": sentry_auth_header,
                },
                data=data_bytes,
            )
            self.assertEqual(
                200, response.status_code, response.content if response.status_code != 302 else response.url)
            self.assertEqual({"id": event_id}, response.json())

            self.assertEqual(1 + i, Event.objects.count())

    @tag("samples")
    def test_envelope_endpoint_event_and_minidump(self):
        # dirty copy/paste from the integration test, let's start with "something", we can always clean it later.
        project = Project.objects.create(name="test")

        sentry_auth_header = get_header_value(f"http://{ project.sentry_key }@hostisignored/{ project.id }")

        SAMPLES_DIR = os.getenv("SAMPLES_DIR", "../event-samples")

        filename = glob(SAMPLES_DIR + "/bugsink/contexts.json")[0]  # pick a fixed one for reproducibility
        with open(filename) as f:
            data = json.loads(f.read())

        data["event_id"] = uuid.uuid4().hex  # for good measure we reset this to avoid duplicates.

        if "timestamp" not in data:
            # as per send_json command ("weirdly enough a large numer of sentry test data don't actually...")
            data["timestamp"] = time.time()

        filename = glob(SAMPLES_DIR + "/minidumps/linux_overflow.dmp")[0]  # pick a fixed one for reproducibility
        with open(filename, 'rb') as f:
            minidump_bytes = f.read()

        event_id = data["event_id"]

        event_bytes = json.dumps(data).encode("utf-8")
        data_bytes = (
            b'{"event_id": "%s"}\n' % event_id.encode("utf-8") +
            b'{"type": "event"}\n' + event_bytes + b"\n" +
            b'{"type": "attachment", "attachment_type": "event.minidump", "length": %d}\n' % len(minidump_bytes) +
            minidump_bytes
            )

        response = self.client.post(
            f"/api/{ project.id }/envelope/",
            content_type="application/json",
            headers={
                "X-Sentry-Auth": sentry_auth_header,
            },
            data=data_bytes,
        )
        self.assertEqual(
            200, response.status_code, response.content if response.status_code != 302 else response.url)

        self.assertEqual(1, Event.objects.count())
        event = Event.objects.get()
        self.assertTrue("prod" in ([tag.value.value for tag in event.tags.all()]))  # from the sample event

        self.assertEqual('SIGABRT: Fatal Error: SIGABRT', Event.objects.get().title())

    @tag("samples")
    def test_envelope_endpoint_minidump_only(self):
        # dirty copy/paste from the integration test, let's start with "something", we can always clean it later.
        project = Project.objects.create(name="test")

        sentry_auth_header = get_header_value(f"http://{ project.sentry_key }@hostisignored/{ project.id }")

        SAMPLES_DIR = os.getenv("SAMPLES_DIR", "../event-samples")

        filename = glob(SAMPLES_DIR + "/minidumps/linux_overflow.dmp")[0]  # pick a fixed one for reproducibility
        with open(filename, 'rb') as f:
            minidump_bytes = f.read()

        event_id = uuid.uuid4().hex  # required at the envelope level so we provide it.

        data_bytes = (
            b'{"event_id": "%s"}\n' % event_id.encode("utf-8") +
            b'{"type": "attachment", "attachment_type": "event.minidump", "length": %d}\n' % len(minidump_bytes) +
            minidump_bytes
            )

        with tempfile.TemporaryDirectory() as tempdir, override_settings(INGEST_STORE_BASE_DIR=tempdir):
            response = self.client.post(
                f"/api/{ project.id }/envelope/",
                content_type="application/json",
                headers={
                    "X-Sentry-Auth": sentry_auth_header,
                },
                data=data_bytes,
            )
            self.assertEqual(
                200, response.status_code, response.content if response.status_code != 302 else response.url)

            self.assertEqual(1, Event.objects.count())
            event = Event.objects.get()
            self.assertFalse("prod" in ([tag.value.value for tag in event.tags.all()]))  # no sample event, so False

            self.assertEqual('SIGABRT: Fatal Error: SIGABRT', Event.objects.get().title())
            self.assertEqual([], os.listdir(tempdir))

    def test_envelope_endpoint_unsupported_type(self):
        # dirty copy/paste from the integration test, let's start with "something", we can always clean it later.
        project = Project.objects.create(name="test")

        sentry_auth_header = get_header_value(f"http://{ project.sentry_key }@hostisignored/{ project.id }")

        for i, include_event_id in enumerate([True, False]):
            data = {}
            event_id = uuid.uuid4().hex

            data_bytes = json.dumps(data).encode("utf-8")
            data_bytes = (
                b'{"event_id": "%s"}\n{"type": "unsupported_type"}\n' % event_id.encode("utf-8") + data_bytes)

            response = self.client.post(
                f"/api/{ project.id }/envelope/",
                content_type="application/json",
                headers={
                    "X-Sentry-Auth": sentry_auth_header,
                },
                data=data_bytes,
            )
            self.assertEqual(
                200, response.status_code, response.content if response.status_code != 302 else response.url)
            self.assertEqual(
                "86400:transaction;span:organization",
                response["X-Sentry-Rate-Limits"],
            )
            self.assertEqual("X-Sentry-Rate-Limits", response["Access-Control-Expose-Headers"])

            self.assertEqual(0, Event.objects.count())

    @override_settings(MAX_EVENTS_PER_5_MINUTES=1)
    def test_envelope_endpoint_rate_limit_headers_when_quota_exceeded(self):
        project = Project.objects.create(name="test")
        installation = Installation.objects.get()
        installation.quota_exceeded_until = timezone.now() + relativedelta(minutes=5)
        installation.quota_exceeded_reason = json.dumps(["minute", 5, 1])
        installation.save(update_fields=["quota_exceeded_until", "quota_exceeded_reason"])

        sentry_auth_header = get_header_value(f"http://{ project.sentry_key }@hostisignored/{ project.id }")
        response = self.client.post(
            f"/api/{ project.id }/envelope/",
            content_type="application/json",
            headers={"X-Sentry-Auth": sentry_auth_header},
            data=b'{}\n{"type": "transaction"}\n{}',
        )

        self.assertEqual(429, response.status_code)
        self.assertEqual(
            "60::key, 86400:transaction;span:organization",
            response["X-Sentry-Rate-Limits"],
        )
        self.assertEqual("X-Sentry-Rate-Limits", response["Access-Control-Expose-Headers"])

    def test_envelope_endpoint_unsupported_type_without_event_id(self):
        # dirty copy/paste from the integration test, let's start with "something", we can always clean it later.
        project = Project.objects.create(name="test")

        sentry_auth_header = get_header_value(f"http://{ project.sentry_key }@hostisignored/{ project.id }")

        for i, include_event_id in enumerate([True, False]):
            data = {}

            data_bytes = json.dumps(data).encode("utf-8")
            data_bytes = (
                b'{}\n{"type": "unsupported_type"}\n' + data_bytes)

            response = self.client.post(
                f"/api/{ project.id }/envelope/",
                content_type="application/json",
                headers={
                    "X-Sentry-Auth": sentry_auth_header,
                },
                data=data_bytes,
            )
            self.assertEqual(
                200, response.status_code, response.content if response.status_code != 302 else response.url)

            self.assertEqual(0, Event.objects.count())

    def test_store_endpoint_generates_event_id_when_missing(self):
        # The legacy /store/ endpoint must accept payloads without `event_id` and generate one server-side
        # (matching real Sentry behavior). utopia-php/logger — used by Appwrite 1.9.0 — posts without `event_id`.
        project = Project.objects.create(name="test")

        sentry_auth_header = get_header_value(f"http://{ project.sentry_key }@hostisignored/{ project.id }")

        data = {
            "timestamp": time.time(),
            "platform": "php",
            "level": "error",
            "logger": "app",
            "message": {"message": "test"},
            "exception": {"values": [{"type": "TestError", "stacktrace": {"frames": []}}]},
        }
        data_bytes = json.dumps(data).encode("utf-8")

        response = self.client.post(
            f"/api/{ project.id }/store/",
            content_type="application/json",
            headers={
                "X-Sentry-Auth": sentry_auth_header,
            },
            data=data_bytes,
        )
        self.assertEqual(
            200, response.status_code, response.content if response.status_code != 302 else response.url)
        self.assertEqual(1, Event.objects.count())
        # server-generated event_id is echoed back per the Sentry response contract; we can't predict it but it must
        # be a valid UUID hex string.
        self.assertIn("id", response.json())
        uuid.UUID(response.json()["id"])

    def test_envelope_endpoint_cleans_up_oversized_event_file(self):
        project = Project.objects.create(name="test")
        sentry_auth_header = get_header_value(f"http://{ project.sentry_key }@hostisignored/{ project.id }")
        event_id = uuid.uuid4().hex

        event_bytes = json.dumps({"event_id": event_id, "message": "x" * 2000}).encode("utf-8")
        data_bytes = (
            b'{"event_id": "%s"}\n' % event_id.encode("utf-8") +
            b'{"type": "event", "length": %d}\n' % len(event_bytes) +
            event_bytes
        )

        with tempfile.TemporaryDirectory() as tempdir, override_settings(
                INGEST_STORE_BASE_DIR=tempdir, MAX_EVENT_SIZE=1500):
            response = self.client.post(
                f"/api/{ project.id }/envelope/",
                content_type="application/json",
                headers={
                    "X-Sentry-Auth": sentry_auth_header,
                },
                data=data_bytes,
            )

            self.assertEqual(413, response.status_code)
            self.assertEqual([], os.listdir(tempdir))

    def test_envelope_endpoint_cleans_up_multiple_event_files(self):
        project = Project.objects.create(name="test")
        sentry_auth_header = get_header_value(f"http://{ project.sentry_key }@hostisignored/{ project.id }")
        event_id = uuid.uuid4().hex
        event_bytes = json.dumps({"event_id": event_id, "message": "hello"}).encode("utf-8")

        data_bytes = (
            b'{"event_id": "%s"}\n' % event_id.encode("utf-8") +
            b'{"type": "event", "length": %d}\n' % len(event_bytes) +
            event_bytes + b"\n" +
            b'{"type": "event", "length": %d}\n' % len(event_bytes) +
            event_bytes
        )

        with tempfile.TemporaryDirectory() as tempdir, override_settings(INGEST_STORE_BASE_DIR=tempdir):
            response = self.client.post(
                f"/api/{ project.id }/envelope/",
                content_type="application/json",
                headers={
                    "X-Sentry-Auth": sentry_auth_header,
                },
                data=data_bytes,
            )

            self.assertEqual(200, response.status_code)
            self.assertEqual([], os.listdir(tempdir))
            self.assertEqual(0, Event.objects.count())

    @tag("samples")
    def test_envelope_endpoint_reused_ids_different_exceptions(self):
        # dirty copy/paste from test_envelope_endpoint,
        project = Project.objects.create(name="test")

        sentry_auth_header = get_header_value(f"http://{ project.sentry_key }@hostisignored/{ project.id }")

        SAMPLES_DIR = os.getenv("SAMPLES_DIR", "../event-samples")

        filename = glob(SAMPLES_DIR + "/sentry/mobile1-xen.json")[0]  # this one has 'exception.values[0].type'

        with open(filename) as f:
            data = json.loads(f.read())
        data["event_id"] = uuid.uuid4().hex  # we set it once, before the loop.

        for type_ in ["Foo", "Bar"]:  # forces different groupers, leading to separate Issue objects
            data['exception']['values'][0]['type'] = type_

            if "timestamp" not in data:
                # as per send_json command ("weirdly enough a large numer of sentry test data don't actually...")
                data["timestamp"] = time.time()

            event_id = data["event_id"]

            data_bytes = json.dumps(data).encode("utf-8")
            data_bytes = (
                b'{"event_id": "%s"}\n{"type": "event"}\n' % event_id.encode("utf-8") + data_bytes)

            def check():
                response = self.client.post(
                    f"/api/{ project.id }/envelope/",
                    content_type="application/json",
                    headers={
                        "X-Sentry-Auth": sentry_auth_header,
                    },
                    data=data_bytes,
                )
                self.assertEqual(
                    200, response.status_code, response.content if response.status_code != 302 else response.url)

            if type_ == "Foo":
                check()
            else:
                with self.assertLogs("bugsink.ingest", level="WARNING") as logs:
                    check()
                self.assertIn("ValidationError in digest", logs.output[0])

        self.assertEqual(1, Issue.objects.filter(project=project).count())
        self.assertEqual(1, Event.objects.filter(project=project).count())

    def test_envelope_endpoint_brotli_bomb(self):
        project = Project.objects.create(name="test")
        sentry_auth_header = get_header_value(f"http://{ project.sentry_key }@hostisignored/{ project.id }")

        data_bytes = BROTLI_BOMB_4G

        t0 = time.time()
        response = self.client.post(
            f"/api/{ project.id }/envelope/",
            content_type="application/json",
            headers={
                "X-Sentry-Auth": sentry_auth_header,
                "Content-Encoding": "br",
            },
            data=data_bytes,
        )

        if time.time() - t0 > 5:
            # in practice, locally: sub-second post-fix.
            # the failing version is well above 5s (I just stopped the process after ~30s)
            self.fail("Brotli bomb caused excessive processing time: %d seconds" % (time.time() - t0))

        self.assertTrue(b"Max length" in response.content, response.content)
        self.assertTrue(b"exceeded" in response.content, response.content)

    @override_settings(FEATURE_BROTLI=False)
    def test_envelope_endpoint_brotli_disabled(self):
        project = Project.objects.create(name="test")
        sentry_auth_header = get_header_value(f"http://{ project.sentry_key }@hostisignored/{ project.id }")

        response = self.client.post(
            f"/api/{ project.id }/envelope/",
            content_type="application/json",
            headers={
                "X-Sentry-Auth": sentry_auth_header,
                "Content-Encoding": "br",
            },
            data=brotli.compress(b"{}"),
        )

        self.assertEqual(400, response.status_code)
        self.assertTrue(b"Brotli content encoding is disabled" in response.content, response.content)
        self.assertEqual(0, Event.objects.count())

    @tag("samples")
    def test_filestore(self):
        # quick & dirty way to test the filestore; in absence of a proper test for it, we just run a more-or-less
        # integration test with the FileEventStorage activated. This will at least show the absence of the most obvious
        # errors. We then run eviction to make sure that the eviction removes the files as expected.
        with tempfile.TemporaryDirectory() as tempdir:
            with override_event_storages({"local_flat_files": {
                        "STORAGE": "events.storage.FileEventStorage",
                        "OPTIONS": {
                            "basepath": tempdir,
                        },
                        "USE_FOR_WRITE": True,
                    },
                    }):
                self.test_envelope_endpoint()
                [e.get_parsed_data() for e in Event.objects.all()]  # force reading from filestore
                self.assertEqual(len(os.listdir(tempdir)), 2)  # test_envelope_endpoint creates 2 events

                with immediate_atomic():
                    project = Project.objects.get(name="test")
                    project.retention_max_event_count = 1
                    evict_for_max_events(project, timezone.now(), stored_event_count=2)

                self.assertEqual(len(os.listdir(tempdir)), 1)  # we set the max to 1, so one should remain

    @tag("samples")
    def test_filestore_get_basepath(self):
        # exact copy of test_filestore but using get_basepath option variant
        with tempfile.TemporaryDirectory() as tempdir:
            with override_event_storages({"local_flat_files": {
                        "STORAGE": "events.storage.FileEventStorage",
                        "OPTIONS": {
                            "get_basepath": lambda: tempdir,
                        },
                        "USE_FOR_WRITE": True,
                    },
                    }):
                self.test_envelope_endpoint()
                [e.get_parsed_data() for e in Event.objects.all()]  # force reading from filestore
                self.assertEqual(len(os.listdir(tempdir)), 2)  # test_envelope_endpoint creates 2 events

                with immediate_atomic():
                    project = Project.objects.get(name="test")
                    project.retention_max_event_count = 1
                    evict_for_max_events(project, timezone.now(), stored_event_count=2)

                self.assertEqual(len(os.listdir(tempdir)), 1)  # we set the max to 1, so one should remain

    @tag("samples")
    def test_filestore_br(self):
        with tempfile.TemporaryDirectory() as tempdir:
            # exact copy of test_filestore but using brotli compression
            with override_event_storages({"local_flat_files": {
                        "STORAGE": "events.storage.FileEventStorage",
                        "OPTIONS": {
                            "basepath": tempdir,
                            "compression_algorithm": "br",
                            "compression_level": 7,
                        },
                        "USE_FOR_WRITE": True,
                    },
                    }):
                self.test_envelope_endpoint()
                [e.get_parsed_data() for e in Event.objects.all()]  # force reading from filestore
                self.assertEqual(len(os.listdir(tempdir)), 2)  # test_envelope_endpoint creates 2 events

                with immediate_atomic():
                    project = Project.objects.get(name="test")
                    project.retention_max_event_count = 1
                    evict_for_max_events(project, timezone.now(), stored_event_count=2)

                self.assertEqual(len(os.listdir(tempdir)), 1)  # we set the max to 1, so one should remain

    @tag("samples")
    def test_filestore_gzip(self):
        with tempfile.TemporaryDirectory() as tempdir:
            # exact copy of test_filestore but using gzip compression
            with override_event_storages({"local_flat_files": {
                        "STORAGE": "events.storage.FileEventStorage",
                        "OPTIONS": {
                            "basepath": tempdir,
                            "compression_algorithm": "gzip",
                            "compression_level": 7,
                        },
                        "USE_FOR_WRITE": True,
                    },
                    }):
                self.test_envelope_endpoint()
                [e.get_parsed_data() for e in Event.objects.all()]  # force reading from filestore
                self.assertEqual(len(os.listdir(tempdir)), 2)  # test_envelope_endpoint creates 2 events

                with immediate_atomic():
                    project = Project.objects.get(name="test")
                    project.retention_max_event_count = 1
                    evict_for_max_events(project, timezone.now(), stored_event_count=2)

                self.assertEqual(len(os.listdir(tempdir)), 1)  # we set the max to 1, so one should remain

    @tag("samples")
    def test_ingest_eviction(self):
        # dirty copy/paste from the test_envelope_endpoint, but with a focus on the eviction part.
        # ("the simplest copy/pasta that could prove a problem")

        project = Project.objects.create(name="test")
        project.retention_max_event_count = 10
        project.save()

        sentry_auth_header = get_header_value(f"http://{ project.sentry_key }@hostisignored/{ project.id }")

        # first, we ingest many issues
        command = SendJsonCommand()
        command.stdout = io.StringIO()
        command.stderr = io.StringIO()

        SAMPLES_DIR = os.getenv("SAMPLES_DIR", "../event-samples")

        event_samples = glob(SAMPLES_DIR + "/sentry/mobile1-xen.json")  # this one has 'exception.values[0].type'

        known_broken = [SAMPLES_DIR + "/" + s.strip() for s in _readlines(SAMPLES_DIR + "/KNOWN-BROKEN")]

        if len(event_samples) == 0:
            raise Exception(f"No event samples found in {SAMPLES_DIR}; I insist on having some to test with.")

        filename = [sample for sample in event_samples if sample not in known_broken][0]  # one is enough
        with open(filename) as f:
            data = json.loads(f.read())

        for taipe in ["one", "two", "three", "four", "five"]:
            for i in range(5):
                data["event_id"] = uuid.uuid4().hex  # for good measure we reset this to avoid duplicates.
                values = get_values(data["exception"])
                values[0]["type"] = taipe

                if "timestamp" not in data:
                    # as per send_json command ("weirdly enough a large numer of sentry test data don't actually...")
                    data["timestamp"] = time.time()

                event_id = data["event_id"]

                data_bytes = json.dumps(data).encode("utf-8")
                data_bytes = (
                    b'{"event_id": "%s"}\n{"type": "event"}\n' % event_id.encode("utf-8") + data_bytes)

                response = self.client.post(
                    f"/api/{ project.id }/envelope/",
                    content_type="application/json",
                    headers={
                        "X-Sentry-Auth": sentry_auth_header,
                    },
                    data=data_bytes,
                )
                self.assertEqual(
                    200, response.status_code, response.content if response.status_code != 302 else response.url)

        for issue in Issue.objects.all():
            # even though, because of the nature of random irrelevances, the below is not actually deterministic, it's
            # deterministic enough to prove the original problem that this test was written for, because when this test
            # was written the resulting stored_event_count values were [5, 5, 0, 0, 0] (eviction always led to
            # subtracting the full deletion count from event.issue); thus, as a regression test this is good enough.
            self.assertEqual(issue.stored_event_count, issue.event_set.all().count())

    @override_settings(MAX_EVENTS_PER_PROJECT_PER_5_MINUTES=0)
    @patch("ingest.digestion.check_for_thresholds")
    def test_count_project_periods_and_act_on_it_zero(self, patched_check_for_thresholds):
        # actually having a 0-quota would be nonsensical but let's at least not crash for that case

        patched_check_for_thresholds.side_effect = check_for_thresholds  # the patch is only there to count calls
        now = timezone.now()

        project = Project.objects.create(name="test")

        count_project_periods_and_act_on_it(project, now)

        # I don't care much for the exact handling of the nonsensical case, as long as "quota_exceeded" gets marked
        self.assertEqual(now + relativedelta(minutes=5), project.quota_exceeded_until)

    @override_settings(MAX_EVENTS_PER_PROJECT_PER_5_MINUTES=3)
    @patch("ingest.digestion.check_for_thresholds")
    def test_count_project_periods_and_act_on_it_simple_case(self, patched_check_for_thresholds):
        patched_check_for_thresholds.side_effect = check_for_thresholds  # the patch is only there to count calls
        now = timezone.now()

        project = Project.objects.create(name="test")

        # first call
        result = count_project_periods_and_act_on_it(project, now)

        self.assertEqual(True, result)
        self.assertEqual(1, project.digested_event_count)
        self.assertIsNone(project.quota_exceeded_until)
        self.assertEqual(1, patched_check_for_thresholds.call_count)

        create_event(project, timestamp=now, project_digest_order=1)  # result was True, proceed accordingly

        # second call
        result = count_project_periods_and_act_on_it(project, now)

        self.assertEqual(True, result)
        self.assertEqual(2, project.digested_event_count)
        self.assertIsNone(project.quota_exceeded_until)
        self.assertEqual(1, patched_check_for_thresholds.call_count)  # no new call to the expensive check is done

        create_event(project, timestamp=now, project_digest_order=2)  # result was True, proceed accordingly

        # third call (equals but does not exceed quota, so this event should still be accepted, but the door should be
        # closed right after it)
        result = count_project_periods_and_act_on_it(project, now)

        self.assertEqual(True, result)
        self.assertEqual(3, project.digested_event_count)
        self.assertEqual(now + relativedelta(minutes=5), project.quota_exceeded_until)
        self.assertEqual(2, patched_check_for_thresholds.call_count)  # the check was done right at the lower bound

        create_event(project, timestamp=now, project_digest_order=3)  # result was True, proceed accordingly

        # fourth call
        result = count_project_periods_and_act_on_it(project, now)

        self.assertEqual(False, result)  # should be droped immediately
        self.assertEqual(3, project.digested_event_count)  # nothing is digested
        self.assertEqual(now + relativedelta(minutes=5), project.quota_exceeded_until)  # unchanged
        self.assertEqual(2, patched_check_for_thresholds.call_count)  # no expensive check (use quota_exceeded_until)

        # xth call (after a while)
        result = count_project_periods_and_act_on_it(project, now + relativedelta(minutes=6))

        self.assertEqual(True, result)
        self.assertEqual(4, project.digested_event_count)
        self.assertIsNone(project.quota_exceeded_until)
        self.assertEqual(3, patched_check_for_thresholds.call_count)  # the check is done on "re-enter"

    @override_settings(MAX_EVENTS_PER_PROJECT_PER_5_MINUTES=100)
    @patch("ingest.digestion.check_for_thresholds")
    def test_count_project_periods_and_act_on_it_in_face_of_evication(self, patched_check_for_thresholds):
        patched_check_for_thresholds.side_effect = check_for_thresholds  # the patch is only there to count calls
        now = timezone.now()

        project = Project.objects.create(name="test")

        # first call
        result = count_project_periods_and_act_on_it(project, now)

        self.assertEqual(True, result)
        self.assertEqual(1, project.digested_event_count)
        self.assertIsNone(project.quota_exceeded_until)
        self.assertEqual(1, patched_check_for_thresholds.call_count)
        create_event(project, timestamp=now, project_digest_order=1)  # result was True, proceed accordingly

        # calls 2 - 98 are eluded here; this mimicks eviction; we do manually update project.digested_event_count though
        project.digested_event_count = 98
        result = count_project_periods_and_act_on_it(project, now)

        self.assertEqual(True, result)
        self.assertEqual(99, project.digested_event_count)
        self.assertIsNone(project.quota_exceeded_until)

        create_event(project, timestamp=now, project_digest_order=99)  # result was True, proceed accordingly

        # 100th call (equals but does not exceed quota, so this event should still be accepted, but the door should be
        # closed right after it)
        result = count_project_periods_and_act_on_it(project, now)

        self.assertEqual(True, result)
        self.assertEqual(100, project.digested_event_count)
        self.assertEqual(now + relativedelta(minutes=5), project.quota_exceeded_until)

        create_event(project, timestamp=now, project_digest_order=100)  # result was True, proceed accordingly

    @override_settings(MAX_EVENTS_PER_PROJECT_PER_5_MINUTES=3)
    @patch("ingest.digestion.check_for_thresholds")
    def test_count_project_periods_and_act_on_it_new_check_done_but_below_threshold(self, patched_check_for_thresholds):
        patched_check_for_thresholds.side_effect = check_for_thresholds  # the patch is only there to count calls
        now = timezone.now()

        project = Project.objects.create(name="test")

        # first and second call as in "simple_case" test
        count_project_periods_and_act_on_it(project, now)
        create_event(project, timestamp=now, project_digest_order=1)  # result was True, proceed accordingly

        count_project_periods_and_act_on_it(project, now)
        create_event(project, timestamp=now, project_digest_order=2)  # result was True, proceed accordingly

        # third call must trigger the check; if it happens outside of the 5-minute period the result should be OK though
        result = count_project_periods_and_act_on_it(project, now + relativedelta(minutes=6))

        self.assertEqual(True, result)
        self.assertIsNone(project.quota_exceeded_until)
        self.assertEqual(2, patched_check_for_thresholds.call_count)  # the check was done right at the lower bound

    @override_settings(MAX_EVENTS_PER_PROJECT_PER_5_MINUTES=3)
    @patch("ingest.digestion.check_for_thresholds")
    def test_count_project_periods_and_act_on_it_immediate_overshoot(self, patched_check_for_thresholds):
        # a test that documents the current behavior for an edge case, rather than make a value-judgement about it. The
        # scenario is: what if an event comes into the digestion pipeline that is over budget (as opposed to being the
        # last in-budget item) while the project is still in accepting (quota_exceeded_until is None) state? Because we
        # digest serially, I don't see how this could happen except by changing the quota in flight or through a
        # programming error; in any case, the current test documents what happens in that case.
        patched_check_for_thresholds.side_effect = check_for_thresholds  # the patch is only there to count calls
        now = timezone.now()

        project = Project.objects.create(name="test")

        # first call (assertions implied, as in simple_case)
        result = count_project_periods_and_act_on_it(project, now)
        create_event(project, timestamp=now, project_digest_order=1)  # result was True, proceed accordingly

        with override_settings(MAX_EVENTS_PER_PROJECT_PER_5_MINUTES=1):
            # the path described in this test only works if the next_quota_check are simultaneously reset
            project.next_quota_check = 0
            project.save()

            # second call, with down-tuned quota; the 2nd event would be immediately over-quota
            result = count_project_periods_and_act_on_it(project, now)

            # despite being over-quota, we still accept it. This is the "document without value judgement" part of the
            # test.
            self.assertEqual(True, result)
            self.assertEqual(2, project.digested_event_count)

            # but at least this closes the door for the next event
            self.assertEqual(now + relativedelta(minutes=5), project.quota_exceeded_until)

    @override_settings(MAX_EVENTS_PER_5_MINUTES=1_000, MAX_EVENTS_PER_HOUR=1_000, MAX_EVENTS_PER_MONTH=3)
    def test_count_installation_periods_and_act_on_it_sums_project_spans(self):
        now = timezone.now()
        installation = Installation.objects.get()

        project_a = Project.objects.create(name="installation-a")
        project_b = Project.objects.create(name="installation-b")

        create_event(project_a, timestamp=now, project_digest_order=100)
        create_event(project_b, timestamp=now + relativedelta(seconds=1), project_digest_order=1)

        project_a.digested_event_count = 1
        project_a.save(update_fields=["digested_event_count"])
        project_b.digested_event_count = 1
        project_b.save(update_fields=["digested_event_count"])

        result = count_installation_periods_and_act_on_it(
            installation,
            now + relativedelta(seconds=2),
        )

        installation.refresh_from_db()

        self.assertEqual(True, result)
        self.assertEqual(now + relativedelta(months=1), installation.quota_exceeded_until)
        self.assertEqual('["month", 1, 3]', installation.quota_exceeded_reason)

    @override_settings(MAX_EVENTS_PER_5_MINUTES=15_000, MAX_EVENTS_PER_HOUR=15_000)
    def test_installation_quota_checks_aim_for_five_percent_boundaries(self):
        now = timezone.now()
        installation = Installation.objects.get()
        project = self.quiet_project
        create_event(project, timestamp=now - datetime.timedelta(days=1), project_digest_order=1)
        last_event = create_event(project, timestamp=now - datetime.timedelta(minutes=1), project_digest_order=2)

        for limit, existing_count, expected_next_check in [
            (15_000, 11_850, 12_000),  # approaching 80%
            (15_000, 11_999, 12_750),  # at 80%, aim for 85%
            (23, 17, 19),  # 80% of 23 is 18.4: check at event 19
        ]:
            with self.subTest(limit=limit, existing_count=existing_count):
                last_event.project_digest_order = existing_count
                last_event.save()
                project.digested_event_count = existing_count
                project.save()
                installation.next_quota_check = 0
                installation.save()

                with override_settings(MAX_EVENTS_PER_MONTH=limit):
                    self.assertTrue(count_installation_periods_and_act_on_it(installation, now))

                installation.refresh_from_db()
                self.assertEqual(expected_next_check, installation.next_quota_check)
                self.assertIsNone(installation.quota_exceeded_until)

    @override_settings(MAX_EVENTS_PER_5_MINUTES=3, MAX_EVENTS_PER_HOUR=15_000, MAX_EVENTS_PER_MONTH=15_000)
    def test_installation_quota_checks_do_not_skip_a_nearer_short_term_limit(self):
        now = timezone.now()
        installation = Installation.objects.get()
        project = self.quiet_project
        create_event(project, timestamp=now - datetime.timedelta(seconds=1), project_digest_order=1)
        project.digested_event_count = 1
        project.save()

        self.assertTrue(count_installation_periods_and_act_on_it(installation, now))

        installation.refresh_from_db()
        self.assertEqual(3, installation.next_quota_check)
        self.assertIsNone(installation.quota_exceeded_until)

    @override_settings(
        MAX_EVENTS_PER_5_MINUTES=15_000,
        MAX_EVENTS_PER_HOUR=15_000,
        MAX_EVENTS_PER_MONTH=15_000,
        INSTALLATION_QUOTA_CHECK_HOOK="quota.check",
    )
    @patch("ingest.digestion.import_string")
    def test_installation_quota_hook_receives_usage_only_when_recounted(self, import_string):
        now = timezone.now()
        installation = Installation.objects.get()
        project = self.quiet_project
        create_event(project, timestamp=now - datetime.timedelta(seconds=1), project_digest_order=1)
        project.digested_event_count = 1
        project.save()

        count_installation_periods_and_act_on_it(installation, now)

        callback = import_string.return_value
        callback.assert_any_call(now=now, usage=2, quota=("month", 1, 15_000))
        self.assertEqual(3, callback.call_count)

        callback.reset_mock()
        count_installation_periods_and_act_on_it(installation, now)
        callback.assert_not_called()

    def test_ingest_updates_stored_event_counts(self):
        request = self.request_factory.post("/api/1/store/")
        first_hour = datetime.datetime(2026, 6, 14, 12, 34, tzinfo=datetime.timezone.utc)
        second_event = first_hour + datetime.timedelta(minutes=1)

        digest_event_atomically(**_digest_params(create_event_data(), self.quiet_project, request, first_hour))

        self.assertEqual(1, Issue.objects.count())
        self.assertEqual(1, Issue.objects.get().stored_event_count)
        self.assertEqual(1, Project.objects.get(id=self.quiet_project.id).issue_count)
        self.assertEqual(1, Project.objects.get(id=self.quiet_project.id).stored_event_count)
        self.assertEqual(1, InstallationEventCountsPerHour.objects.get(bucket=hour_bucket(first_hour)).count)
        self.assertEqual(
            1,
            ProjectEventCountsPerHour.objects.get(project=self.quiet_project, bucket=hour_bucket(first_hour)).count,
        )
        self.assertEqual(
            1,
            IssueEventCountsPerHour.objects.get(issue=Issue.objects.get(), bucket=hour_bucket(first_hour)).count,
        )

        digest_event_atomically(
            **_digest_params(create_event_data(), self.quiet_project, request, second_event))
        self.assertEqual(1, Project.objects.get(id=self.quiet_project.id).issue_count)
        self.assertEqual(2, Issue.objects.get().stored_event_count)
        self.assertEqual(2, Project.objects.get(id=self.quiet_project.id).stored_event_count)
        self.assertEqual(2, InstallationEventCountsPerHour.objects.get(bucket=hour_bucket(first_hour)).count)
        self.assertEqual(
            2,
            ProjectEventCountsPerHour.objects.get(project=self.quiet_project, bucket=hour_bucket(first_hour)).count,
        )
        self.assertEqual(
            2,
            IssueEventCountsPerHour.objects.get(issue=Issue.objects.get(), bucket=hour_bucket(first_hour)).count,
        )

    def test_ingest_stores_current_grouping_mechanism(self):
        request = self.request_factory.post("/api/1/store/")

        digest_event_atomically(**_digest_params(create_event_data(), self.quiet_project, request))

        self.assertEqual(CURRENT_GROUPING_MECHANISM, Grouping.objects.get().grouping_mechanism)

    def test_ingest_stores_mechanism_independent_grouping_for_explicit_fingerprint(self):
        request = self.request_factory.post("/api/1/store/")
        event_data = create_event_data()
        event_data["fingerprint"] = ["shared-fingerprint"]

        digest_event_atomically(**_digest_params(event_data, self.quiet_project, request))

        self.assertEqual(MECHANISM_INDEPENDENT_GROUPING, Grouping.objects.get().grouping_mechanism)

    def test_grouping_transition_links_old_issue_to_new_mechanism(self):
        request = self.request_factory.post("/api/1/store/")
        now = datetime.datetime(2026, 6, 14, 12, 34, tzinfo=datetime.timezone.utc)
        project = Project.objects.create(
            name="transition",
            grouping_mechanism=BUGSINK_GROUPING_V1,
            alert_on_new_issue=False,
            alert_on_regression=False,
            alert_on_unmute=False,
        )
        first = create_event_data(exception_type="TransitionError")

        digest_event_atomically(**_digest_params(first, project, request, now))
        old_issue = Issue.objects.get()

        project.grouping_mechanism = BUGSINK_GROUPING_V2
        project.previous_grouping_mechanism = BUGSINK_GROUPING_V1
        project.grouping_mechanism_upgraded_at = now
        project.save()

        second = create_event_data(exception_type="TransitionError")
        digest_event_atomically(
            **_digest_params(second, project, request, now + datetime.timedelta(minutes=1)))

        self.assertEqual(1, Issue.objects.count())
        self.assertEqual(2, Grouping.objects.count())
        self.assertEqual(
            {BUGSINK_GROUPING_V1, BUGSINK_GROUPING_V2},
            set(Grouping.objects.values_list("grouping_mechanism", flat=True)),
        )
        self.assertEqual({old_issue.id}, set(Grouping.objects.values_list("issue_id", flat=True)))

    def test_grouping_transition_handles_switching_back_to_previous_mechanism(self):
        # simple test for the "back-and-forth" case, where a project switches to another mechanism and then back again.
        # At least this proves that it works correctly for the simple case, I can't really think of a more
        # complex scenario that would be worth testing for so we'll leave it at that for now.

        request = self.request_factory.post("/api/1/store/")
        now = datetime.datetime(2026, 6, 14, 12, 34, tzinfo=datetime.timezone.utc)
        project = Project.objects.create(
            name="back-and-forth-transition",
            grouping_mechanism=BUGSINK_GROUPING_V1,
            alert_on_new_issue=False,
            alert_on_regression=False,
            alert_on_unmute=False,
        )

        digest_event_atomically(
            **_digest_params(create_event_data(exception_type="BackAndForthError"), project, request, now))
        old_issue = Issue.objects.get()

        project.grouping_mechanism = BUGSINK_GROUPING_V2
        project.previous_grouping_mechanism = BUGSINK_GROUPING_V1
        project.grouping_mechanism_upgraded_at = now
        project.save()
        digest_event_atomically(**_digest_params(
            create_event_data(exception_type="BackAndForthError"),
            project,
            request,
            now + datetime.timedelta(minutes=1),
        ))

        project.grouping_mechanism = BUGSINK_GROUPING_V1
        project.previous_grouping_mechanism = BUGSINK_GROUPING_V2
        project.grouping_mechanism_upgraded_at = now + datetime.timedelta(minutes=2)
        project.save()
        digest_event_atomically(**_digest_params(
            create_event_data(exception_type="BackAndForthError"),
            project,
            request,
            now + datetime.timedelta(minutes=3),
        ))

        self.assertEqual(1, Issue.objects.count())
        self.assertEqual(2, Grouping.objects.count())
        self.assertEqual(3, Event.objects.count())
        self.assertEqual(3, Issue.objects.get().digested_event_count)
        self.assertEqual(
            {BUGSINK_GROUPING_V1, BUGSINK_GROUPING_V2},
            set(Grouping.objects.values_list("grouping_mechanism", flat=True)),
        )
        self.assertEqual({old_issue.id}, set(Grouping.objects.values_list("issue_id", flat=True)))

    def test_expired_grouping_transition_creates_new_issue(self):
        request = self.request_factory.post("/api/1/store/")
        now = datetime.datetime(2026, 6, 14, 12, 34, tzinfo=datetime.timezone.utc)
        project = Project.objects.create(
            name="expired-transition",
            grouping_mechanism=BUGSINK_GROUPING_V1,
            alert_on_new_issue=False,
            alert_on_regression=False,
            alert_on_unmute=False,
        )
        first = create_event_data(exception_type="ExpiredTransitionError")

        digest_event_atomically(**_digest_params(first, project, request, now))

        project.grouping_mechanism = BUGSINK_GROUPING_V2
        project.previous_grouping_mechanism = BUGSINK_GROUPING_V1
        project.grouping_mechanism_upgraded_at = now - GROUPING_TRANSITION_PERIOD - datetime.timedelta(seconds=1)
        project.save()

        second = create_event_data(exception_type="ExpiredTransitionError")
        digest_event_atomically(
            **_digest_params(second, project, request, now + datetime.timedelta(minutes=1)))

        self.assertEqual(2, Issue.objects.count())
        self.assertEqual(2, Grouping.objects.count())

    def test_ingest_refreshes_issue_calculated_fields_on_subsequent_events(self):
        # When a fingerprint groups events whose exception type/value differ, the issue's denormalized
        # calculated_type/calculated_value should reflect the latest event so that the displayed title
        # tracks reality instead of staying frozen on the first event.
        request = self.request_factory.post("/api/1/store/")

        first = create_event_data()
        first["exception"] = {"values": [{"type": "FirstError", "value": "first message"}]}
        first["fingerprint"] = ["shared-fingerprint"]
        digest_event_atomically(**_digest_params(first, self.quiet_project, request))

        issue = Issue.objects.get()
        self.assertEqual("FirstError", issue.calculated_type)
        self.assertEqual("first message", issue.calculated_value)

        second = create_event_data()
        second["exception"] = {"values": [{"type": "SecondError", "value": "second message"}]}
        second["fingerprint"] = ["shared-fingerprint"]
        digest_event_atomically(**_digest_params(second, self.quiet_project, request))

        # still a single issue (same fingerprint), but its title fields now reflect the most recent event
        self.assertEqual(1, Issue.objects.count())
        issue.refresh_from_db()
        self.assertEqual("SecondError", issue.calculated_type)
        self.assertEqual("second message", issue.calculated_value)
        self.assertEqual(2, issue.digested_event_count)

    def test_grouping_key_and_display_title_are_calculated_separately(self):
        # Proves that the calculated_type/calculated_value used for the grouping mechanism are not the same as the
        # calculated_type/calculated_value used for the issue title. This was made so that future changes to the one
        # used for the display value/title won't break the grouping mechanism.
        request = self.request_factory.post("/api/1/store/")
        event_data = create_event_data()
        event_data["exception"] = {
            "values": [{
                "type": "DisplayError",
                "value": "display value",
            }],
        }

        mocked_grouping_mechanism = GroupingMechanism(
            "test-grouping-mechanism",  # should not show up
            "Test grouping mechanism",  # should not show up
            lambda data: ("GroupingError", "grouping value"),
            lambda data, calculated_type, calculated_value: calculated_type + " + " + calculated_value,
        )
        self.quiet_project.grouping_mechanism = mocked_grouping_mechanism.identifier
        self.quiet_project.save()

        with patch("issues.grouping_mechanisms.GROUPING_MECHANISMS", GROUPING_MECHANISMS + [mocked_grouping_mechanism]):
            digest_event_atomically(**_digest_params(event_data, self.quiet_project, request))

        issue = Issue.objects.get()
        self.assertEqual("DisplayError", issue.calculated_type)
        self.assertEqual("display value", issue.calculated_value)
        self.assertEqual("GroupingError + grouping value", Grouping.objects.get().grouping_key)  # proves actual use


class DigestInvalidInputTestCase(TransactionTestCase):
    def test_invalid_event_is_discarded_with_its_minidump(self):
        project = Project.objects.create(name="test", alert_on_new_issue=False)
        for payload in [b'{}\\n', b'{"message":"\xff"}', b'null', b'[]']:
            with self.subTest(payload=payload):
                with tempfile.TemporaryDirectory() as tempdir, override_settings(INGEST_STORE_BASE_DIR=tempdir):
                    metadata = {
                        "event_id": str(uuid.uuid4()),
                        "ingestion_id": str(uuid.uuid4()),
                        "project_id": project.id,
                        "ingested_at": format_timestamp(timezone.now()),
                        "has_minidump": True,
                    }
                    with open(get_filename_for_event_id(metadata["ingestion_id"]), "wb") as f:
                        f.write(payload)
                    with open(get_filename_for_event_id(metadata["ingestion_id"], filetype="minidump"), "wb") as f:
                        f.write(b"unread minidump")

                    with self.assertLogs("bugsink.ingest", level="WARNING") as logs:
                        digest(metadata["event_id"], metadata)

                    self.assertIn("ValidationError in digest", logs.output[0])
                    self.assertEqual([], os.listdir(tempdir))

        self.assertEqual(0, Event.objects.count())


class DigestQuotaTestCase(TransactionTestCase):
    # LLM-generated; not deeply inspected, but they do seem to cover the main cases we care about.

    def setUp(self):
        super().setUp()
        self.project = Project.objects.create(name="test", alert_on_new_issue=False)

    def exceed_quota(self, obj):
        obj.quota_exceeded_until = timezone.now() + datetime.timedelta(minutes=5)
        obj.quota_exceeded_reason = json.dumps(["minute", 5, 1])
        obj.save()

    def write_queued_event(self):
        data = create_event_data()
        metadata = {
            "event_id": data["event_id"],
            "ingestion_id": str(uuid.uuid4()),
            "project_id": self.project.id,
            "ingested_at": format_timestamp(timezone.now()),
        }
        with open(get_filename_for_event_id(metadata["ingestion_id"]), "w") as f:
            json.dump(data, f)
        return metadata

    @override_settings(MAX_EVENTS_PER_PROJECT_PER_5_MINUTES=1)
    def test_project_quota_sheds_without_transaction(self):
        self.exceed_quota(self.project)

        with tempfile.TemporaryDirectory() as tempdir, override_settings(INGEST_STORE_BASE_DIR=tempdir):
            metadata = self.write_queued_event()
            with CaptureQueriesContext(connection) as queries:
                digest(metadata["event_id"], metadata)
            self.assertEqual([], os.listdir(tempdir))

        self.assertEqual([], [1 for q in queries.captured_queries if q["sql"].startswith("BEGIN")])
        self.assertEqual(0, Event.objects.count())

    @override_settings(MAX_EVENTS_PER_5_MINUTES=1)
    def test_installation_quota_sheds_without_transaction(self):
        self.exceed_quota(Installation.objects.get())

        with tempfile.TemporaryDirectory() as tempdir, override_settings(INGEST_STORE_BASE_DIR=tempdir):
            metadata = self.write_queued_event()
            with CaptureQueriesContext(connection) as queries:
                digest(metadata["event_id"], metadata)
            self.assertEqual([], os.listdir(tempdir))

        self.assertEqual([], [1 for q in queries.captured_queries if q["sql"].startswith("BEGIN")])
        self.assertEqual(0, Event.objects.count())

    @override_settings(MAX_EVENTS_PER_PROJECT_PER_5_MINUTES=1)
    def test_zero_retention_still_schedules_cleanup_when_over_quota(self):
        create_event(self.project)
        self.project.stored_event_count = 1
        self.project.retention_max_event_count = 0
        self.exceed_quota(self.project)

        with tempfile.TemporaryDirectory() as tempdir, override_settings(INGEST_STORE_BASE_DIR=tempdir):
            metadata = self.write_queued_event()
            with patch("events.tasks.delete_by_age_until_under_retention_max.delay") as cleanup_delay:
                digest(metadata["event_id"], metadata)
            self.assertEqual([], os.listdir(tempdir))

        cleanup_delay.assert_called_once_with(self.project.id)
        self.assertEqual(1, Event.objects.count())  # No incoming event was stored; deletion is queued.


class IngestSecurityViewTestCase(TransactionTestCase):
    # Tests for the CSP report endpoint (POST /api/<project_pk>/security/). Goes through self.client so we exercise the
    # full URL routing, content-type check, auth, parse, digest path. TransactionTestCase because
    # digest.delay() relies on on_commit() callbacks (TASK_ALWAYS_EAGER is on for tests but the real task
    # still calls into digest_event_atomically which itself runs inside immediate_atomic).

    SAMPLE_REPORT = {
        "csp-report": {
            "document-uri": "https://example.com/page",
            "referrer": "https://example.com/",
            "violated-directive": "script-src 'self'",
            "effective-directive": "script-src",
            "original-policy": "default-src 'self'; script-src 'self'; report-uri /api/1/security/",
            "blocked-uri": "https://evil.example.com/x.js",
            "source-file": "https://example.com/page",
            "line-number": 12,
            "column-number": 7,
            "status-code": 200,
        },
    }

    def setUp(self):
        super().setUp()
        self.project = Project.objects.create(name="csp-test")

    def _post_report(self, body, sentry_key=None, content_type="application/csp-report"):
        if sentry_key is None:
            sentry_key = self.project.sentry_key
        url = "/api/%d/security/?sentry_key=%s" % (self.project.id, sentry_key)
        if isinstance(body, (dict, list)):
            body = json.dumps(body)
        if isinstance(body, str):
            body = body.encode("utf-8")
        return self.client.post(url, data=body, content_type=content_type)

    def test_happy_path_creates_event(self):
        response = self._post_report(self.SAMPLE_REPORT)

        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(1, Event.objects.count())
        self.assertEqual(1, Issue.objects.count())

        issue = Issue.objects.get()
        self.assertEqual("CSP: blocked https://evil.example.com/x.js (script-src)", issue.title())

    def test_groups_by_directive_and_blocked_uri(self):
        # Two reports with the same (effective-directive, blocked-uri) but different document-uri should collapse to one
        # issue. The whole point: don't drown in one-issue-per-page noise.
        self._post_report(self.SAMPLE_REPORT)

        second = json.loads(json.dumps(self.SAMPLE_REPORT))
        second["csp-report"]["document-uri"] = "https://example.com/other-page"
        self._post_report(second)

        self.assertEqual(2, Event.objects.count())
        self.assertEqual(1, Issue.objects.count())

    def test_different_blocked_uris_create_separate_issues(self):
        self._post_report(self.SAMPLE_REPORT)

        other = json.loads(json.dumps(self.SAMPLE_REPORT))
        other["csp-report"]["blocked-uri"] = "https://other.example.com/y.js"
        self._post_report(other)

        self.assertEqual(2, Event.objects.count())
        self.assertEqual(2, Issue.objects.count())

    def test_falls_back_to_violated_directive_when_no_effective_directive(self):
        # Older browsers (e.g. some Safari versions) only send violated-directive. We should still group cleanly.
        report = json.loads(json.dumps(self.SAMPLE_REPORT))
        del report["csp-report"]["effective-directive"]
        report["csp-report"]["violated-directive"] = "script-src 'self' https://cdn.example.com"

        response = self._post_report(report)
        self.assertEqual(200, response.status_code, response.content)

        issue = Issue.objects.get()
        self.assertEqual("CSP: blocked https://evil.example.com/x.js (script-src)", issue.title())

    def test_csp_context_contains_report_fields(self):
        self._post_report(self.SAMPLE_REPORT)

        event = Event.objects.get()
        data = json.loads(event.data)
        csp_ctx = data["contexts"]["csp"]
        self.assertEqual("https://evil.example.com/x.js", csp_ctx["blocked-uri"])
        self.assertEqual("script-src", csp_ctx["effective-directive"])
        self.assertEqual(12, csp_ctx["line-number"])
        self.assertEqual(7, csp_ctx["column-number"])
        self.assertEqual(
            "default-src 'self'; script-src 'self'; report-uri /api/1/security/",
            csp_ctx["original-policy"],
        )

    def test_missing_sentry_key_returns_403(self):
        url = "/api/%d/security/" % self.project.id  # no ?sentry_key=
        response = self.client.post(url, data=json.dumps(self.SAMPLE_REPORT), content_type="application/csp-report")
        self.assertEqual(403, response.status_code)
        self.assertEqual(0, Event.objects.count())

    def test_wrong_sentry_key_returns_403(self):
        # A syntactically valid UUID that doesn't match any project. (A non-UUID-shaped key would fail UUIDField
        # validation upstream and be returned as 400; that's a separate behavior we don't try to specifically test.)
        response = self._post_report(self.SAMPLE_REPORT, sentry_key=str(uuid.uuid4()))
        self.assertEqual(403, response.status_code)
        self.assertEqual(0, Event.objects.count())

    def test_wrong_content_type_returns_400(self):
        response = self._post_report(self.SAMPLE_REPORT, content_type="application/json")
        self.assertEqual(400, response.status_code)
        self.assertEqual(0, Event.objects.count())

    def test_oversized_body_returns_413(self):
        with override_settings(MAX_CSP_REPORT_SIZE=200):
            big = json.loads(json.dumps(self.SAMPLE_REPORT))
            big["csp-report"]["original-policy"] = "x" * 1000
            response = self._post_report(big)
        self.assertEqual(413, response.status_code)
        self.assertEqual(0, Event.objects.count())

    def test_malformed_json_returns_400(self):
        response = self._post_report(b"{not json")
        self.assertEqual(400, response.status_code)
        self.assertEqual(0, Event.objects.count())

    def test_non_utf8_json_returns_400(self):
        response = self._post_report(b"\xff")
        self.assertEqual(400, response.status_code)
        self.assertEqual(0, Event.objects.count())

    def test_missing_csp_report_key_returns_400(self):
        response = self._post_report({"something-else": {}})
        self.assertEqual(400, response.status_code)
        self.assertEqual(0, Event.objects.count())

    def test_csp_report_not_an_object_returns_400(self):
        response = self._post_report({"csp-report": "not an object"})
        self.assertEqual(400, response.status_code)
        self.assertEqual(0, Event.objects.count())

    def test_content_type_with_charset_is_accepted(self):
        # Some browsers/proxies append "; charset=utf-8". Django strips parameters off request.content_type, so this
        # should still work; this test guards against a future regression where we start matching the raw header.
        response = self._post_report(self.SAMPLE_REPORT, content_type="application/csp-report; charset=utf-8")
        self.assertEqual(200, response.status_code, response.content)


class IngestSecurityViewUnitTestCase(RegularTestCase):
    # Pure unit tests against the report->event_data translator. No DB, no client, just the shape contract.

    def test_event_shape(self):
        ingested_at = datetime.datetime(2026, 4, 23, 12, 0, 0, tzinfo=datetime.timezone.utc)
        report = {
            "document-uri": "https://example.com/p",
            "violated-directive": "img-src 'self'",
            "effective-directive": "img-src",
            "blocked-uri": "data:image/png;base64,xxx",
            "original-policy": "img-src 'self'",
            "referrer": "",
        }
        event_id = "0" * 32

        result = IngestSecurityAPIView._csp_report_to_event_data(event_id, report, ingested_at)

        self.assertEqual(event_id, result["event_id"])
        self.assertEqual("javascript", result["platform"])
        self.assertEqual("warning", result["level"])
        self.assertEqual("CSP", result["exception"]["values"][0]["type"])
        self.assertEqual(
            "blocked data:image/png;base64,xxx (img-src)",
            result["exception"]["values"][0]["value"],
        )
        self.assertEqual(["csp", "img-src", "data:image/png;base64,xxx"], result["fingerprint"])
        self.assertEqual("https://example.com/p", result["request"]["url"])
        # empty referrer -> no Referer header attached
        self.assertNotIn("headers", result["request"])

    def test_event_shape_with_referrer(self):
        ingested_at = datetime.datetime(2026, 4, 23, 12, 0, 0, tzinfo=datetime.timezone.utc)
        report = {
            "document-uri": "https://example.com/p",
            "referrer": "https://example.com/r",
            "effective-directive": "script-src",
            "blocked-uri": "https://evil.example.com/x.js",
        }

        result = IngestSecurityAPIView._csp_report_to_event_data("0" * 32, report, ingested_at)

        self.assertEqual({"Referer": "https://example.com/r"}, result["request"]["headers"])

    def test_unknown_blocked_uri_falls_back_gracefully(self):
        ingested_at = datetime.datetime(2026, 4, 23, 12, 0, 0, tzinfo=datetime.timezone.utc)

        result = IngestSecurityAPIView._csp_report_to_event_data("0" * 32, {}, ingested_at)

        self.assertEqual("CSP", result["exception"]["values"][0]["type"])
        self.assertEqual("blocked <unknown> (<unknown>)", result["exception"]["values"][0]["value"])
        self.assertEqual(["csp", "<unknown>", "<unknown>"], result["fingerprint"])
        self.assertNotIn("request", result)

    def test_unexpected_report_value_types_are_stringified(self):
        ingested_at = datetime.datetime(2026, 4, 23, 12, 0, 0, tzinfo=datetime.timezone.utc)
        report = {
            "document-uri": 123,
            "violated-directive": ["script-src", "'self'"],
            "blocked-uri": {"uri": "https://evil.example.com/x.js"},
        }

        result = IngestSecurityAPIView._csp_report_to_event_data("0" * 32, report, ingested_at)

        self.assertEqual(["csp", "['script-src',", "{'uri': 'https://evil.example.com/x.js'}"], result["fingerprint"])
        self.assertEqual("123", result["request"]["url"])


@tag("samples")
class MinidumpIngestRegressionTestCase(TransactionTestCase):
    # These tests use Snappea's TASK_ALWAYS_EAGER test setting. In production the response is returned before digest;
    # here the request also proves that the queued digest succeeds and cleans up its ingestion files.

    def setUp(self):
        super().setUp()
        self.project = Project.objects.create(name="minidump-test")
        self.sentry_auth_header = get_header_value(
            f"http://{self.project.sentry_key}@hostisignored/{self.project.id}")
        self.minidump_filename = os.path.join(
            os.getenv("SAMPLES_DIR", "../event-samples"), "minidumps", "linux_overflow.dmp")

    @patch("ingest.views.digest.delay")
    def test_direct_minidump_rejects_bad_signature(self, digest_delay):
        with tempfile.TemporaryDirectory() as tempdir, override_settings(INGEST_STORE_BASE_DIR=tempdir):
            response = self.client.post(
                f"/api/{self.project.id}/minidump/",
                data={"upload_file_minidump": io.BytesIO(b"MDM")},
                headers={"X-Sentry-Auth": self.sentry_auth_header},
            )

            self.assertEqual(400, response.status_code)
            self.assertEqual({"detail": "Invalid minidump signature"}, response.json())
            digest_delay.assert_not_called()
            self.assertEqual([], os.listdir(tempdir))

    @patch("ingest.views.digest.delay")
    def test_envelope_rejects_bad_minidump_signature_with_event(self, digest_delay):
        envelope = (
            b'{"event_id": "%s"}\n' % uuid.uuid4().hex.encode() +
            b'{"type": "event"}\n{"message": "A crash"}\n' +
            b'{"type": "attachment", "attachment_type": "event.minidump"}\nnot a minidump'
        )
        with tempfile.TemporaryDirectory() as tempdir, override_settings(INGEST_STORE_BASE_DIR=tempdir):
            response = self.client.post(
                f"/api/{self.project.id}/envelope/",
                data=envelope,
                content_type="application/json",
                headers={"X-Sentry-Auth": self.sentry_auth_header},
            )

            self.assertEqual(400, response.status_code)
            self.assertEqual({"message": "Invalid minidump signature"}, response.json())
            digest_delay.assert_not_called()
            self.assertEqual([], os.listdir(tempdir))

    @override_settings(VALIDATE_ON_DIGEST="strict")
    def test_envelope_saves_event_when_minidump_cannot_be_processed(self):
        # A complete header with no streams. Symalot can read its module list but cannot unwind a thread.
        minidump = struct.pack("<4sIIIIIQ", b"MDMP", 0xA793, 0, 32, 0, 0, 0)
        envelope = (
            b'{"event_id": "%s"}\n' % uuid.uuid4().hex.encode() +
            b'{"type": "event"}\n{"exception": {"values": [{"type": "Crash", "value": "A crash"}]}, '
            b'"errors": [{"type": "invalid_data"}]}\n' +
            b'{"type": "attachment", "attachment_type": "event.minidump", "length": %d}\n' % len(minidump) +
            minidump
        )
        with tempfile.TemporaryDirectory() as tempdir, override_settings(INGEST_STORE_BASE_DIR=tempdir):
            response = self.client.post(
                f"/api/{self.project.id}/envelope/",
                data=envelope,
                content_type="application/json",
                headers={"X-Sentry-Auth": self.sentry_auth_header},
            )

            self.assertEqual(200, response.status_code, response.content)
            self.assertEqual([], os.listdir(tempdir))

        event = Event.objects.get(event_id=response.json()["id"])
        self.assertIn("A crash", event.title())
        self.assertEqual(
            [{"type": "invalid_data"}, {"type": "minidump_processing_failed"}], event.get_parsed_data()["errors"])

        user = get_user_model().objects.create_user(username="minidump-reader")
        ProjectMembership.objects.create(project=self.project, user=user, accepted=True)
        self.client.force_login(user)
        response = self.client.get(event.get_absolute_url() + "details/")
        self.assertContains(response, "Event Processing Errors")
        self.assertContains(response, "Could not process the minidump.")
        self.assertLess(response.content.index(b"Event Processing Errors"), response.content.index(b"Key info"))
        self.assertNotContains(self.client.get(event.get_absolute_url()), "Event Processing Errors")

    def test_direct_minidump_discards_unparseable_dump(self):
        with tempfile.TemporaryDirectory() as tempdir, override_settings(INGEST_STORE_BASE_DIR=tempdir):
            with self.assertLogs("bugsink.ingest", level="WARNING") as logs:
                response = self.client.post(
                    f"/api/{self.project.id}/minidump/",
                    data={"upload_file_minidump": io.BytesIO(b"MDMP")},
                    headers={"X-Sentry-Auth": self.sentry_auth_header},
                )

            self.assertEqual(200, response.status_code, response.content)
            self.assertIn("Could not process minidump", logs.output[0])
            self.assertFalse(Event.objects.exists())
            self.assertEqual([], os.listdir(tempdir))

    @patch("sentry.minidump.symalot.process_minidump", side_effect=symalot.SymbolError("Invalid CFI"))
    def test_envelope_propagates_invalid_cfi(self, _process):
        minidump = struct.pack("<4sIIIIIQ", b"MDMP", 0xA793, 0, 32, 0, 0, 0)
        envelope = (
            b'{"event_id": "%s"}\n' % uuid.uuid4().hex.encode() +
            b'{"type": "event"}\n{"message": "A crash"}\n' +
            b'{"type": "attachment", "attachment_type": "event.minidump", "length": %d}\n' % len(minidump) +
            minidump
        )
        with tempfile.TemporaryDirectory() as tempdir, override_settings(INGEST_STORE_BASE_DIR=tempdir):
            with self.assertRaises(symalot.SymbolError):
                self.client.post(
                    f"/api/{self.project.id}/envelope/",
                    data=envelope,
                    content_type="application/json",
                    headers={"X-Sentry-Auth": self.sentry_auth_header},
                )

            self.assertFalse(Event.objects.exists())
            self.assertEqual([], os.listdir(tempdir))

    @override_settings(VALIDATE_ON_DIGEST="strict", MAX_ATTACHMENT_SIZE=64 * 1024)
    def test_direct_minidump_endpoint_parses_without_transaction(self):
        def merge_without_transaction(*args):
            self.assertFalse(connection.in_atomic_block)
            return merge_minidump_event(*args)

        with tempfile.TemporaryDirectory() as tempdir, override_settings(INGEST_STORE_BASE_DIR=tempdir):
            with patch("ingest.tasks.merge_minidump_event", side_effect=merge_without_transaction) as merge:
                with open(self.minidump_filename, "rb") as minidump:
                    response = self.client.post(
                        f"/api/{self.project.id}/minidump/",
                        data={"upload_file_minidump": minidump},
                        headers={"X-Sentry-Auth": self.sentry_auth_header},
                    )

            self.assertEqual(200, response.status_code, response.content)
            merge.assert_called_once()
            self.assertEqual("SIGABRT: Fatal Error: SIGABRT", Event.objects.get().title())
            self.assertEqual([], os.listdir(tempdir))

    def test_windows_minidump_uses_symbols_for_the_matching_pdb_age(self):
        debug_id = "5a9832e5-2872-41c1-838e-d98914e9b7ff"
        token = AuthToken.objects.create(debug_files_upload=True)
        for age, function in (("1", "CrashFunction"), ("2", "OtherRevision")):
            contents = (
                f"MODULE windows x86 5A9832E5287241C1838ED98914E9B7FF{age} test_app.pdb\n"
                f"FILE 0 test_app.cc\nFUNC 4290 20 0 {function}\n4290 20 58 0\n"
            ).encode()
            checksum = sha1(contents, usedforsecurity=False).hexdigest()
            upload = io.BytesIO(contents)
            upload.name = checksum
            headers = {"Authorization": f"Bearer {token.token}"}
            response = self.client.post(
                "/api/0/organizations/anyorg/chunk-upload/", {"file": upload}, headers=headers)
            self.assertEqual(200, response.status_code)
            response = self.client.post(
                f"/api/0/projects/anyorg/{self.project.slug}/files/difs/assemble/",
                {checksum: {"name": "test_app.sym", "debug_id": f"{debug_id}-{age}", "chunks": [checksum]}},
                content_type="application/json", headers=headers,
            )
            self.assertEqual(200, response.status_code, response.content)
            response = self.client.post(
                f"/api/0/projects/anyorg/{self.project.slug}/files/difs/assemble/",
                {checksum: {"name": "test_app.sym", "debug_id": f"{debug_id.replace('-', '').upper()}{age}",
                            "chunks": []}},
                content_type="application/json", headers=headers,
            )
            self.assertEqual(200, response.status_code, response.content)
            self.assertEqual("ok", response.json()[checksum]["state"])

        filename = os.path.join(os.getenv("SAMPLES_DIR", "../event-samples"), "minidumps", "minidump2.dmp")
        with tempfile.TemporaryDirectory() as tempdir, override_settings(INGEST_STORE_BASE_DIR=tempdir):
            with open(filename, "rb") as minidump:
                response = self.client.post(
                    f"/api/{self.project.id}/minidump/",
                    {"upload_file_minidump": minidump},
                    headers={"X-Sentry-Auth": self.sentry_auth_header},
                )
            self.assertEqual(200, response.status_code, response.content)
            event = Event.objects.get()
            exception = event.get_parsed_data()["exception"]["values"][0]
            frame = next(frame for frame in exception["stacktrace"]["frames"]
                         if frame["instruction_addr"] == "0x40429e")
            self.assertEqual("CrashFunction", frame["function"])
            self.assertEqual(58, frame["lineno"])
            self.assertEqual([], os.listdir(tempdir))
        self.assertEqual(2, FileMetadata.objects.filter(project=self.project, file_type="dbg").count())

    @override_settings(MAX_ATTACHMENT_SIZE=64 * 1024)
    def test_direct_minidump_endpoint_records_debug_file_access(self):
        debug_id = "B0E1FC01EF48E39CAF5C881D2DF0C3840"
        data = b"MODULE Linux x86_64 B0E1FC01EF48E39CAF5C881D2DF0C3840 overflow\n"
        file = File.objects.create(
            checksum=sha1(data, usedforsecurity=False).hexdigest(), filename="overflow.sym", size=len(data), data=data)
        FileMetadata.objects.create(
            project=self.project,
            debug_id=symalot.normalize_debug_id(debug_id),
            file_type="dbg",
            file=file,
            data="{}",
        )
        old_accessed_at = timezone.now() - datetime.timedelta(days=91)
        File.objects.filter(id=file.id).update(accessed_at=old_accessed_at)

        with tempfile.TemporaryDirectory() as tempdir, override_settings(INGEST_STORE_BASE_DIR=tempdir):
            with open(self.minidump_filename, "rb") as minidump:
                response = self.client.post(
                    f"/api/{self.project.id}/minidump/",
                    data={"upload_file_minidump": minidump},
                    headers={"X-Sentry-Auth": self.sentry_auth_header},
                )

        self.assertEqual(200, response.status_code, response.content)
        file.refresh_from_db()
        self.assertGreater(file.accessed_at, old_accessed_at)

    @override_settings(MAX_ATTACHMENT_SIZE=64 * 1024)
    def test_direct_minidump_endpoint_accepts_compressed_upload(self):
        with open(self.minidump_filename, "rb") as minidump:
            body = encode_multipart(BOUNDARY, {
                "upload_file_minidump": minidump,
                "sentry": json.dumps({"release": "1.2.3"}),
            })

        with tempfile.TemporaryDirectory() as tempdir, override_settings(INGEST_STORE_BASE_DIR=tempdir):
            response = self.client.generic(
                "POST",
                f"/api/{self.project.id}/minidump/",
                data=gzip.compress(body),
                content_type=MULTIPART_CONTENT,
                headers={"X-Sentry-Auth": self.sentry_auth_header, "Content-Encoding": "gzip"},
            )

            self.assertEqual(200, response.status_code, response.content)
            event = Event.objects.get()
            self.assertEqual("SIGABRT: Fatal Error: SIGABRT", event.title())
            self.assertEqual("1.2.3", json.loads(event.get_raw_data())["release"])
            self.assertEqual([], os.listdir(tempdir))

    # These two tests are LLM-generated; not deeply inspected, but they do seem to cover the main cases we care about.
    @override_settings(MAX_EVENTS_PER_5_MINUTES=1)
    @patch("ingest.views.digest.delay")
    def test_direct_minidump_endpoint_rejects_over_installation_quota(self, digest_delay):
        installation = Installation.objects.get()
        installation.quota_exceeded_until = timezone.now() + relativedelta(minutes=5)
        installation.quota_exceeded_reason = json.dumps(["minute", 5, 1])
        installation.save()

        with tempfile.TemporaryDirectory() as tempdir, override_settings(INGEST_STORE_BASE_DIR=tempdir):
            with open(self.minidump_filename, "rb") as minidump:
                response = self.client.post(
                    f"/api/{self.project.id}/minidump/",
                    data={"upload_file_minidump": minidump},
                    headers={"X-Sentry-Auth": self.sentry_auth_header},
                )

            self.assertEqual(429, response.status_code)
            self.assertEqual([], os.listdir(tempdir))
            digest_delay.assert_not_called()

    @override_settings(MAX_EVENTS_PER_PROJECT_PER_5_MINUTES=1)
    @patch("ingest.views.digest.delay")
    def test_direct_minidump_endpoint_rejects_over_project_quota(self, digest_delay):
        self.project.quota_exceeded_until = timezone.now() + relativedelta(minutes=5)
        self.project.quota_exceeded_reason = json.dumps(["minute", 5, 1])
        self.project.save()

        with tempfile.TemporaryDirectory() as tempdir, override_settings(INGEST_STORE_BASE_DIR=tempdir):
            with open(self.minidump_filename, "rb") as minidump:
                response = self.client.post(
                    f"/api/{self.project.id}/minidump/",
                    data={"upload_file_minidump": minidump},
                    headers={"X-Sentry-Auth": self.sentry_auth_header},
                )

            self.assertEqual(429, response.status_code)
            self.assertEqual([], os.listdir(tempdir))
            digest_delay.assert_not_called()

    @override_settings(MAX_ATTACHMENT_SIZE=10 * 1024)
    @patch("ingest.views.capture_or_log_exception")
    def test_direct_minidump_endpoint_rejects_oversized_upload(self, capture):
        with tempfile.TemporaryDirectory() as tempdir, override_settings(INGEST_STORE_BASE_DIR=tempdir):
            with open(self.minidump_filename, "rb") as minidump:
                response = self.client.post(
                    f"/api/{self.project.id}/minidump/",
                    data={"upload_file_minidump": minidump},
                    headers={"X-Sentry-Auth": self.sentry_auth_header},
                )

            self.assertEqual(413, response.status_code, response.content)
            self.assertIn("MAX_ATTACHMENT_SIZE", response.json()["detail"])
            self.assertEqual(0, Event.objects.count())
            self.assertEqual([], os.listdir(tempdir))
            capture.assert_not_called()

    @override_settings(MAX_ATTACHMENT_SIZE=10 * 1024)
    @patch("ingest.views.capture_or_log_exception")
    def test_direct_minidump_endpoint_rejects_oversized_compressed_upload(self, capture):
        with open(self.minidump_filename, "rb") as minidump:
            body = gzip.compress(encode_multipart(BOUNDARY, {"upload_file_minidump": minidump}))
        self.assertLess(len(body), 10 * 1024)

        with tempfile.TemporaryDirectory() as tempdir, override_settings(INGEST_STORE_BASE_DIR=tempdir):
            response = self.client.generic(
                "POST",
                f"/api/{self.project.id}/minidump/",
                data=body,
                content_type=MULTIPART_CONTENT,
                headers={"X-Sentry-Auth": self.sentry_auth_header, "Content-Encoding": "gzip"},
            )

            self.assertEqual(413, response.status_code, response.content)
            self.assertIn("MAX_ATTACHMENT_SIZE", response.json()["detail"])
            self.assertEqual(0, Event.objects.count())
            self.assertEqual([], os.listdir(tempdir))
            capture.assert_not_called()

    @override_settings(VALIDATE_ON_DIGEST="strict")
    def test_invalid_event_is_rejected_before_minidump_parsing(self):
        with tempfile.TemporaryDirectory() as tempdir, override_settings(INGEST_STORE_BASE_DIR=tempdir):
            with patch("ingest.tasks.merge_minidump_event") as merge:
                with open(self.minidump_filename, "rb") as minidump, self.assertLogs("bugsink.ingest", level="WARNING"):
                    response = self.client.post(
                        f"/api/{self.project.id}/minidump/",
                        data={
                            "upload_file_minidump": minidump,
                            "sentry": json.dumps({"level": "not-a-level"}),
                        },
                        headers={"X-Sentry-Auth": self.sentry_auth_header},
                    )

            self.assertEqual(200, response.status_code, response.content)
            merge.assert_not_called()
            self.assertEqual(0, Event.objects.count())
            self.assertEqual([], os.listdir(tempdir))

    @override_settings(VALIDATE_ON_DIGEST="strict")
    def test_zero_retention_schedules_cleanup_despite_invalid_payload(self):
        existing_event = create_event(self.project)
        self.project.stored_event_count = 1
        self.project.retention_max_event_count = 0
        self.project.save()

        with tempfile.TemporaryDirectory() as tempdir, override_settings(INGEST_STORE_BASE_DIR=tempdir):
            with patch("events.tasks.delete_by_age_until_under_retention_max.delay") as cleanup_delay:
                response = self.client.post(
                    f"/api/{self.project.id}/minidump/",
                    data={
                        "upload_file_minidump": io.BytesIO(b"MDMP"),
                        "sentry": json.dumps({"level": "not-a-level"}),
                    },
                    headers={"X-Sentry-Auth": self.sentry_auth_header},
                )

            self.assertEqual(200, response.status_code, response.content)
            cleanup_delay.assert_called_once_with(self.project.id)
            self.assertEqual(existing_event.pk, Event.objects.get().pk)
            self.assertEqual([], os.listdir(tempdir))

    def test_minidump_only_envelope_does_not_duplicate_exceptions_regression(self):
        # Regression test: minidump-only envelopes used to merge the dump before and during digest.
        with open(self.minidump_filename, "rb") as minidump:
            minidump_bytes = minidump.read()

        event_id = uuid.uuid4().hex
        envelope = (
            b'{"event_id": "%s"}\n' % event_id.encode("utf-8") +
            b'{"type": "attachment", "attachment_type": "event.minidump", "length": %d}\n'
            % len(minidump_bytes) +
            minidump_bytes
        )

        response = self.client.post(
            f"/api/{self.project.id}/envelope/",
            content_type="application/json",
            headers={"X-Sentry-Auth": self.sentry_auth_header},
            data=envelope,
        )

        self.assertEqual(200, response.status_code, response.content)
        event_data = json.loads(Event.objects.get().get_raw_data())
        self.assertEqual(1, len(event_data["exception"]["values"]))


class MinidumpAPIViewTestCase(TransactionTestCase):
    # Actual minidump processing is covered by MinidumpIngestRegressionTestCase; these are unit tests for POST data.

    def setUp(self):
        super().setUp()
        self.request_factory = RequestFactory()

    def test_plain_extra_fields(self):
        request = self.request_factory.post("ignored", data={"custom_field": "value"})
        result = MinidumpAPIView._minidump_post_data(request)
        self.assertEqual(result, {"extra": {"custom_field": "value"}})

    def test_json_sentry_field(self):
        request = self.request_factory.post(
            "ignored",
            data={"sentry": '{"release":"1.2.3","tags":{"a":"b"}}'}
        )
        result = MinidumpAPIView._minidump_post_data(request)
        self.assertEqual(result, {"release": "1.2.3", "tags": {"a": "b"}})

    def test_flattened_sentry_brackets(self):
        request = self.request_factory.post(
            "ignored",
            data={
                "sentry[release]": "1.2.3",
                "sentry[tags][a]": "b",
            },
        )
        result = MinidumpAPIView._minidump_post_data(request)
        self.assertEqual(result, {"release": "1.2.3", "tags": {"a": "b"}})


class TestParser(RegularTestCase):

    def test_readuntil_newline_everything_in_initial_chunk(self):
        input_stream = io.BytesIO(b"line 2\nline 3\n")
        initial_chunk = b"line 0\nline 1\n"
        input_stream.seek(0)

        output_stream = UnclosableBytesIO()
        remainder, at_eof = readuntil(input_stream, initial_chunk, NewlineFinder(), output_stream, 3)

        self.assertFalse(at_eof)
        self.assertEqual(b"line 0", output_stream.getvalue())
        self.assertEqual(b"line 1\n", remainder)
        self.assertEqual(b"line 2\nline 3\n", input_stream.read())

    def test_readuntil_newline_with_initial_chunk(self):
        input_stream = io.BytesIO(b"e 0\nline 1\nline 2\nline 3\n")
        initial_chunk = b"lin"
        input_stream.seek(0)

        output_stream = UnclosableBytesIO()
        remainder, at_eof = readuntil(input_stream, initial_chunk, NewlineFinder(), output_stream, 3)

        self.assertFalse(at_eof)
        self.assertEqual(b"line 0", output_stream.getvalue())
        self.assertEqual(b"li", remainder)
        self.assertEqual(b"ne 1\nline 2\nline 3\n", input_stream.read())

    def test_readuntil_newline_no_initial_chunk(self):
        input_stream = io.BytesIO(b"line 0\nline 1\nline 2\nline 3\n")
        initial_chunk = b""
        input_stream.seek(0)

        output_stream = UnclosableBytesIO()
        remainder, at_eof = readuntil(input_stream, initial_chunk, NewlineFinder(), output_stream, 3)

        self.assertFalse(at_eof)
        self.assertEqual(b"line 0", output_stream.getvalue())
        self.assertEqual(b"li", remainder)
        self.assertEqual(b"ne 1\nline 2\nline 3\n", input_stream.read())

    def test_readuntil_newline_until_eof(self):
        input_stream = io.BytesIO(b"line 0")
        initial_chunk = b""
        input_stream.seek(0)

        output_stream = UnclosableBytesIO()
        remainder, at_eof = readuntil(input_stream, initial_chunk, NewlineFinder(), output_stream, 3)

        self.assertTrue(at_eof)
        self.assertEqual(b"line 0", output_stream.getvalue())
        self.assertEqual(b"", remainder)
        self.assertEqual(b"", input_stream.read())

    def test_readuntil_newline_bigger_chunk(self):
        input_stream = io.BytesIO(b"e 0\nline 1\nline 2\nline 3\n")
        initial_chunk = b"lin"
        input_stream.seek(0)

        output_stream = UnclosableBytesIO()
        remainder, at_eof = readuntil(input_stream, initial_chunk, NewlineFinder(), output_stream, 1024)

        self.assertFalse(at_eof)
        self.assertEqual(b"line 0", output_stream.getvalue())
        self.assertEqual(b"line 1\nline 2\nline 3\n", remainder)
        self.assertEqual(b"", input_stream.read())

    def test_readuntil_length(self):
        input_stream = io.BytesIO(b"e 0\nline 1\nline 2\nline 3\n")
        initial_chunk = b"lin"
        input_stream.seek(0)

        output_stream = UnclosableBytesIO()
        remainder, at_eof = readuntil(input_stream, initial_chunk, LengthFinder(10, "eof not ok"), output_stream, 3)

        self.assertFalse(at_eof)
        self.assertEqual(b"line 0\nlin", output_stream.getvalue())
        self.assertEqual(b"e ", remainder)
        self.assertEqual(b"1\nline 2\nline 3\n", input_stream.read())

    def test_readuntil_length_eof_is_exception(self):
        input_stream = io.BytesIO(b"e 0\nline 1\nline 2\nline 3\n")
        initial_chunk = b"lin"
        input_stream.seek(0)

        output_stream = UnclosableBytesIO()
        with self.assertRaises(ParseError):
            remainder, at_eof = readuntil(input_stream, initial_chunk, LengthFinder(100, "EOF"), output_stream, 1000)

    # The "full examples" below are from the Sentry developer documentation; we should at least be able to parse those

    def test_full_example_envelope_with_2_items(self):
        # Note that the attachment contains a Windows newline at the end of its
        # payload which is included in `length`:

        parser = StreamingEnvelopeParser(io.BytesIO(b"""{"event_id":"9ec79c33ec9942ab8353589fcb2e04dc","dsn":"https://e12d836b15bb49d7bbf99e64295d995b:@sentry.io/42"}\n{"type":"attachment","length":10,"content_type":"text/plain","filename":"hello.txt"}\n\xef\xbb\xbfHello\r\n\n{"type":"event","length":41,"content_type":"application/json","filename":"application.log"}\n{"message":"hello world","level":"error"}\n"""))  # noqa

        envelope_headers = parser.get_envelope_headers()
        self.assertEqual(
            {"event_id": "9ec79c33ec9942ab8353589fcb2e04dc",
             "dsn": "https://e12d836b15bb49d7bbf99e64295d995b:@sentry.io/42"},
            envelope_headers)

        items = parser.get_items_directly()

        header, item = next(items)
        self.assertEqual(
            {"type": "attachment", "length": 10, "content_type": "text/plain", "filename": "hello.txt"},
            header)  # we check item-header parsing once, should be enough.
        self.assertEqual(b"\xef\xbb\xbfHello\r\n", item)

        header, item = next(items)
        self.assertEqual(b'{"message":"hello world","level":"error"}', item)

        with self.assertRaises(StopIteration):
            next(items)

    def test_envelope_with_2_items_last_newline_omitted(self):
        parser = StreamingEnvelopeParser(io.BytesIO(b"""{"event_id":"9ec79c33ec9942ab8353589fcb2e04dc","dsn":"https://e12d836b15bb49d7bbf99e64295d995b:@sentry.io/42"}\n{"type":"attachment","length":10,"content_type":"text/plain","filename":"hello.txt"}\n\xef\xbb\xbfHello\r\n\n{"type":"event","length":41,"content_type":"application/json","filename":"application.log"}\n{"message":"hello world","level":"error"}"""))  # noqa

        items = parser.get_items_directly()

        header, item = next(items)
        self.assertEqual(b"\xef\xbb\xbfHello\r\n", item)

        header, item = next(items)
        self.assertEqual(b'{"message":"hello world","level":"error"}', item)

        with self.assertRaises(StopIteration):
            next(items)

    def test_envelope_with_2_empty_attachments(self):
        parser = StreamingEnvelopeParser(io.BytesIO(b"""{"event_id":"9ec79c33ec9942ab8353589fcb2e04dc"}\n{"type":"attachment","length":0}\n\n{"type":"attachment","length":0}\n\n"""))  # noqa

        items = parser.get_items_directly()

        header, item = next(items)
        self.assertEqual(b"", item)

        header, item = next(items)
        self.assertEqual(b"", item)

        with self.assertRaises(StopIteration):
            next(items)

    def test_envelope_with_2_empty_attachments_last_newline_omitted(self):
        parser = StreamingEnvelopeParser(io.BytesIO(b"""{"event_id":"9ec79c33ec9942ab8353589fcb2e04dc"}\n{"type":"attachment","length":0}\n\n{"type":"attachment","length":0}\n"""))  # noqa

        items = parser.get_items_directly()

        header, item = next(items)
        self.assertEqual(b"", item)

        header, item = next(items)
        self.assertEqual(b"", item)

        with self.assertRaises(StopIteration):
            next(items)

    def test_item_with_implicit_length_terminated_by_newline(self):
        parser = StreamingEnvelopeParser(io.BytesIO(b"""{"event_id":"9ec79c33ec9942ab8353589fcb2e04dc"}\n{"type":"attachment"}\nhelloworld\n"""))  # noqa

        items = parser.get_items_directly()

        header, item = next(items)
        self.assertEqual(b"helloworld", item)

        with self.assertRaises(StopIteration):
            next(items)

    def test_item_with_implicit_length_last_newline_omitted_terminated_by_eof(self):
        parser = StreamingEnvelopeParser(io.BytesIO(b"""{"event_id":"9ec79c33ec9942ab8353589fcb2e04dc"}\n{"type":"attachment"}\nhelloworld"""))  # noqa

        items = parser.get_items_directly()

        header, item = next(items)
        self.assertEqual(b"helloworld", item)

        with self.assertRaises(StopIteration):
            next(items)

    def test_envelope_without_headers_implicit_length_last_newline_omitted_terminated_by_eof(self):
        parser = StreamingEnvelopeParser(io.BytesIO(b"""{}\n{"type":"session"}\n{"started": "2020-02-07T14:16:00Z","attrs":{"release":"sentry-test@1.0.0"}}"""))  # noqa

        items = parser.get_items_directly()

        header, item = next(items)
        self.assertEqual(b'{"started": "2020-02-07T14:16:00Z","attrs":{"release":"sentry-test@1.0.0"}}', item)

        with self.assertRaises(StopIteration):
            next(items)

    # Below: not from documenation, but inpsired by it

    def test_missing_content_aka_length_too_long(self):
        # based on test_envelope_with_2_items_last_newline_omitted, but with length "41" replaced by "42"

        # > If length cannot be consumed, that is, the Envelope is EOF before the number of bytes has been consumed,
        # > then the Envelope is malformed.
        parser = StreamingEnvelopeParser(io.BytesIO(b"""{"event_id":"9ec79c33ec9942ab8353589fcb2e04dc","dsn":"https://e12d836b15bb49d7bbf99e64295d995b:@sentry.io/42"}\n{"type":"event","length":42,"content_type":"application/json","filename":"application.log"}\n{"message":"hello world","level":"error"}"""))  # noqa

        items = parser.get_items_directly()

        with self.assertRaises(ParseError) as e:
            header, item = next(items)
        self.assertEqual("EOF while reading item with explicitly specified length", str(e.exception))

    def test_too_much_content_aka_length_too_short(self):
        # based on test_envelope_with_2_items_last_newline_omitted, but with length "41" replaced by "40"

        # > Length-prefixed payloads must terminate with \n or EOF. The newline is not considered part of the payload.
        # > Any other character, including whitespace, means the Envelope is malformed.
        parser = StreamingEnvelopeParser(io.BytesIO(b"""{"event_id":"9ec79c33ec9942ab8353589fcb2e04dc","dsn":"https://e12d836b15bb49d7bbf99e64295d995b:@sentry.io/42"}\n{"type":"event","length":40,"content_type":"application/json","filename":"application.log"}\n{"message":"hello world","level":"error"}"""))  # noqa

        items = parser.get_items_directly()

        with self.assertRaises(ParseError) as e:
            header, item = next(items)
        self.assertEqual("Item with explicit length not terminated by newline/EOF", str(e.exception))

    def test_non_json_header(self):
        parser = StreamingEnvelopeParser(io.BytesIO(b"""{"event_id":"9ec79c33ec9942ab8353589fcb2e04dc","dsn":"https://e12d836b15bb49d7bbf99e64295d995b:@sentry.io/42"}\nTHIS IS NOT JSON\n{"message":"hello world","level":"error"}"""))  # noqa

        items = parser.get_items_directly()

        with self.assertRaises(ParseError) as e:
            header, item = next(items)
        self.assertEqual("Header not JSON", str(e.exception))

    def test_non_object_envelope_headers(self):
        for headers in (b'[{"message":"probe"}]', b'null', b'1', b'"headers"', b'true'):
            with self.subTest(headers=headers):
                parser = StreamingEnvelopeParser(io.BytesIO(headers))

                with self.assertRaises(ParseError) as e:
                    parser.get_envelope_headers()
                self.assertEqual("Headers must be a JSON object", str(e.exception))

    def test_non_object_item_headers(self):
        for headers in (b'[]', b'null'):
            with self.subTest(headers=headers):
                parser = StreamingEnvelopeParser(io.BytesIO(b'{}\n' + headers + b'\n{}\n'))

                with self.assertRaises(ParseError) as e:
                    next(parser.get_items_directly())
                self.assertEqual("Headers must be a JSON object", str(e.exception))

    def test_non_utf8_header(self):
        parser = StreamingEnvelopeParser(io.BytesIO(b"\x8b"))

        with self.assertRaises(ParseError) as e:
            parser.get_envelope_headers()
        self.assertEqual("Header not UTF-8", str(e.exception))

    def test_eof_after_envelope_headers(self):
        # whether this is valid or not: not entirely clear from the docs. It won't matter in practice, of course
        # (because nothing interesting is contained)
        # hints in the documentation that this is correct:
        # > Header-only Example:  <= this implies such an example might be seen in the wild
        # > There can be an arbitrary number of Items in an Envelope   <= 0 is an arbitrary number
        parser = StreamingEnvelopeParser(io.BytesIO(b"""{}"""))

        items = parser.get_items_directly()
        with self.assertRaises(StopIteration):
            header, item = next(items)

    def test_eof_after_item_headers(self):
        parser = StreamingEnvelopeParser(io.BytesIO(b"""{}\n{}"""))

        items = parser.get_items_directly()

        with self.assertRaises(ParseError) as e:
            header, item = next(items)
        self.assertEqual("EOF when reading headers; what is this a header for then?", str(e.exception))

    def test_item_headers_but_no_item(self):
        # another edge case that we don't care about much (no data)
        # as per test_item_with_implicit_length_last_newline_omitted_terminated_by_eof, "implicit lenght and last
        # newline omitted" is a valid combination. We make explicit that this is also the case for 0-length item
        parser = StreamingEnvelopeParser(io.BytesIO(b"""{}\n{}\n"""))

        items = parser.get_items_directly()

        header, item = next(items)
        self.assertEqual(b"", item)

        with self.assertRaises(StopIteration):
            header, item = next(items)

    def test_garbage_sent_at(self):
        # based on test_envelope_with_2_items_last_newline_omitted, but with a garbage sent_at value
        parser = StreamingEnvelopeParser(io.BytesIO(b"""{"event_id":"9ec79c33ec9942ab8353589fcb2e04dc","dsn":"https://e12d836b15bb49d7bbf99e64295d995b:@sentry.io/42","sent_at":"garbage"}\n{"type":"attachment","length":10,"content_type":"text/plain","filename":"hello.txt"}\n\xef\xbb\xbfHello\r\n\n{"type":"event","length":41,"content_type":"application/json","filename":"application.log"}\n{"message":"hello world","level":"error"}\n"""))  # noqa

        envelope_headers = parser.get_envelope_headers()

        # note: sent_at filtered out
        self.assertEqual(
            {"event_id": "9ec79c33ec9942ab8353589fcb2e04dc",
             "dsn": "https://e12d836b15bb49d7bbf99e64295d995b:@sentry.io/42"},
            envelope_headers)

        # the rest of the test is not repeated here


class HeaderValidationTest(RegularTestCase):
    # incomplete: regression-based-first (we'll add more later)

    def test_sent_at_trailing_zeros(self):
        # regression test for #179
        validate_envelope_headers({"sent_at": "2025-07-31T23:05:37.0926585+00:00"})
        validate_envelope_headers({"sent_at": "2025-07-31T23:05:37.0926585Z"})

        with self.assertRaises(ParseError):
            validate_envelope_headers({"sent_at": "garbage"})

        with self.assertRaises(ParseError):
            validate_envelope_headers({"sent_at": "2025-07-31T23:05:37.0926585032123+00:00"})

        with self.assertRaises(ParseError):
            validate_envelope_headers({"sent_at": "2025-07-31T23:05:37.0926+12:00"})

    def test_sent_at_nanoseconds(self):
        expected = datetime.datetime(2025, 7, 31, 23, 5, 37, 123456, tzinfo=datetime.timezone.utc)
        for offset in ("Z", "+00:00"):
            self.assertEqual(validate_sent_at("2025-07-31T23:05:37.123456789" + offset), expected)

        with self.assertRaises(ParseError):
            validate_sent_at("2025-07-31T23:05:37.123456٧Z")

    def test_dsn(self):
        validate_envelope_headers({"dsn": "https://public@example.com/1"})
        with self.assertRaises(ParseError):
            validate_envelope_headers({"dsn": "not-a-dsn"})

    def test_sdk(self):
        validate_envelope_headers({"sdk": {}})
        with self.assertRaises(ParseError):
            validate_envelope_headers({"sdk": "1.0"})

    def test_event_id(self):
        valid32 = "a" * 32
        valid36 = "123e4567-e89b-12d3-a456-426614174000"
        validate_envelope_headers({"event_id": valid32})
        validate_envelope_headers({"event_id": valid36})

        with self.assertRaises(ParseError):
            validate_envelope_headers({"event_id": "xyz"})

        with self.assertRaises(ParseError):
            validate_envelope_headers({"event_id": "g" * 32})

        for event_id in (valid32, valid36):
            with self.subTest(event_id=event_id):
                self.assertEqual(filter_valid_envelope_headers({"event_id": event_id + "\n"}), {})

    def test_filter_valid_envelope_headers(self):
        headers = {
            "dsn": "bad",
            "sent_at": "2025-08-02T00:00:00Z",
            "sdk": "bad",
            "event_id": "deadbeefdeadbeefdeadbeefdeadbeef"
        }

        self.assertEqual(filter_valid_envelope_headers(headers), {
            "sent_at": "2025-08-02T00:00:00Z",
            "event_id": "deadbeefdeadbeefdeadbeefdeadbeef",
        })

    def test_validate_item_headers_non_event_doesnt_raise(self):
        validate_item_headers({"type": "transaction", "length": -1})

    def test_validate_item_headers(self):
        validate_item_headers({"type": "event", "length": 0})

        with self.assertRaises(ParseError):
            validate_item_headers({"type": "event", "length": -1})

    def test_filter_valid_item_headers_non_event(self):
        header = {"type": "transaction", "length": -1}
        self.assertIs(filter_valid_item_headers(header), header)

    def test_filter_valid_item_headers_event(self):
        self.assertEqual(filter_valid_item_headers(
            {"type": "event", "length": 3, "foo": 1}),
            {"type": "event", "length": 3})


BROTLI_BOMB_4G = (
    b"\xcb\xff\xff?\x00\xe6r\x1by%\xed>\xcf\xbc\x15\xdc\x13\x87N\x0e\x98\xff\x95%-\xb00\xa00\xc1\x1c\x03\xb6\xf4d"
    b"\x13\x12\xc2\x7fs!\x89\x0f\xd8'\xf9\xd8@\x02\xedZ\x1f\x1b\xef[\xdd\x06\x13\xbd)\xab\xe8*\xabB\xebBgd\x16\xfc"
    b"\xe8\x83[\x81?\xacm 8,\xe7\x18\x9e\xcd\x0f\x15\xb2y\xd7\x83(\x9b\x01oFE\x13\x9dW\x1d\x08/G\x1f\xd4\xe9\xef"
    b"\xf4\xce\x1a\xc5\x83\xdc\xff\xfd(+\xfc\xff\xff\x83\x7f\x02 \x0e\x8b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c"
    b"\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff"
    b"\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0"
    b"\x9f\x00\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 "
    b"\x0e\x0b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0"
    b"\xbd\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff"
    b"\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01"
    b"\x10\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16"
    b"\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7"
    b"\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f"
    b"\x00\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e"
    b"\x0b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd"
    b"\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f"
    b"\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10"
    b"\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00"
    b"\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff"
    b"\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00"
    b"\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b"
    b"\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff"
    b"\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O"
    b"\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87"
    b"\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8"
    b"\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?"
    b"\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88"
    b"\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t"
    b"\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff"
    b"\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a"
    b"\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00"
    b"\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff"
    b"\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00"
    b"\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02"
    b"\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff"
    b"\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f"
    b"\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80"
    b"\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7"
    b"\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff"
    b"\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0"
    b"\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd"
    b"\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff"
    b"\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13"
    b"\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd"
    b"\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc"
    b"\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f"
    b"\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@"
    b"\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?"
    b"\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff"
    b"\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13"
    b"\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd"
    b"\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc"
    b"\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f"
    b"\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@"
    b"\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?"
    b"\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff"
    b"\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13"
    b"\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd"
    b"\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc"
    b"\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f"
    b"\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@"
    b"\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?"
    b"\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff"
    b"\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13"
    b"\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd"
    b"\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc"
    b"\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f"
    b"\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@"
    b"\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?"
    b"\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff"
    b"\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13"
    b"\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd"
    b"\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc"
    b"\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f"
    b"\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@"
    b"\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?"
    b"\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff"
    b"\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13"
    b"\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd"
    b"\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc"
    b"\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f"
    b"\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@"
    b"\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?"
    b"\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff"
    b"\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13"
    b"\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd"
    b"\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc"
    b"\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f"
    b"\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@"
    b"\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?"
    b"\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff"
    b"\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13"
    b"\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd"
    b"\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc"
    b"\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f"
    b"\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@"
    b"\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?"
    b"\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff"
    b"\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13"
    b"\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd"
    b"\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc"
    b"\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f"
    b"\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@"
    b"\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?"
    b"\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff"
    b"\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13"
    b"\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd"
    b"\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc"
    b"\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f"
    b"\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@"
    b"\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?"
    b"\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff"
    b"\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13"
    b"\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd"
    b"\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc"
    b"\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f"
    b"\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@"
    b"\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?"
    b"\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff"
    b"\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13"
    b"\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd"
    b"\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc"
    b"\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f"
    b"\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@"
    b"\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?"
    b"\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff"
    b"\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13"
    b"\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd"
    b"\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc"
    b"\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f"
    b"\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@"
    b"\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?"
    b"\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff"
    b"\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13"
    b"\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd"
    b"\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc"
    b"\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f"
    b"\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@"
    b"\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?"
    b"\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff"
    b"\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13"
    b"\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd"
    b"\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc"
    b"\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f"
    b"\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@"
    b"\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?"
    b"\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff"
    b"\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13"
    b"\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd"
    b"\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc"
    b"\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f"
    b"\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@"
    b"\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?"
    b"\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff"
    b"\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13"
    b"\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd"
    b"\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc"
    b"\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f"
    b"\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@"
    b"\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?"
    b"\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff"
    b"\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13"
    b"\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd"
    b"\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc"
    b"\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f"
    b"\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@"
    b"\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?"
    b"\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff"
    b"\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13"
    b"\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd"
    b"\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc"
    b"\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f"
    b"\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@"
    b"\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?"
    b"\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff"
    b"\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13"
    b"\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd"
    b"\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc"
    b"\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f"
    b"\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@"
    b"\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?"
    b"\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff"
    b"\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13"
    b"\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd"
    b"\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc"
    b"\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f"
    b"\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@"
    b"\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?"
    b"\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff"
    b"\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13"
    b"\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd"
    b"\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc"
    b"\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f"
    b"\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@"
    b"\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?"
    b"\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff"
    b"\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13"
    b"\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd"
    b"\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc"
    b"\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f"
    b"\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@"
    b"\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?"
    b"\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff"
    b"\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13"
    b"\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd"
    b"\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc"
    b"\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f"
    b"\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@"
    b"\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?"
    b"\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff"
    b"\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13"
    b"\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd"
    b"\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc"
    b"\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f"
    b"\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@"
    b"\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?"
    b"\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff"
    b"\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13"
    b"\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd"
    b"\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc"
    b"\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f"
    b"\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@"
    b"\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb?"
    b"\xfe\xff\xff\xc1?\x01\x10\x87\x05\x00\xba\xf7\x7f\xfc\xff\xff\x83\x7f\x02 \x0e\x0b\x00t\xef\xff\xf8\xff\xff"
    b"\x07\xff\x04@\x1c\x16\x00\xe8\xde\xff\xf1\xff\xff\x0f\xfe\t\x808,\x00\xd0\xbd\xff\xe3\xff\xff\x1f\xfc\x13"
    b"\x00qX\x00\xa0{\xff\xc7\xff\xff?\xf8'\x00\xe2\xb0\x00@\xf7\xfe\x8f\xff\xff\x7f\xf0O\x00\xc4a\x01\x80\xee\xfd"
    b"\x1f\xff\xff\xff\xe0\x9f\x00\x88\xc3\x02\x00\xdd\xfb\xbf\xc0\x04\xc0?\x01\x10\x82\x05"
    b"\x00\x13")
