from unittest.mock import patch

from django.db import transaction
from django.test import override_settings

from alerts.service_backends.base import BaseWebhookBackend
from alerts.service_backends.webhook_security import validate_webhook_url
from phonehome.tasks import _send_message

from .test_utils import TransactionTestCase25251 as TransactionTestCase
from .transaction import assert_outside_immediate_atomic, durable_atomic, immediate_atomic
from .utils import send_rendered_email


class ExternalCommunicationTransactionTests(TransactionTestCase):
    databases = {"default", "snappea"}

    def test_autocommit_and_read_transaction_are_allowed(self):
        assert_outside_immediate_atomic()
        with durable_atomic():
            assert_outside_immediate_atomic()

    def test_write_transaction_on_either_database_is_rejected(self):
        for alias in ("default", "snappea"):
            with self.subTest(database=alias):
                with immediate_atomic(using=alias):
                    with self.assertRaisesMessage(AssertionError, f"database '{alias}'"):
                        assert_outside_immediate_atomic()

    def test_nested_block_does_not_hide_write_transaction(self):
        with immediate_atomic():
            with transaction.atomic():
                with self.assertRaisesMessage(AssertionError, "outside immediate_atomic"):
                    assert_outside_immediate_atomic()

    def test_post_commit_callback_is_allowed(self):
        with immediate_atomic():
            transaction.on_commit(assert_outside_immediate_atomic)

    def test_rollback_does_not_leave_guard_active(self):
        with self.assertRaises(ValueError):
            with immediate_atomic():
                raise ValueError("rollback")
        assert_outside_immediate_atomic()

    @override_settings(I_AM_RUNNING="GUNICORN")
    def test_guard_is_inactive_outside_tests(self):
        with immediate_atomic():
            assert_outside_immediate_atomic()

    def test_webhook_is_rejected_before_dns_or_delivery(self):
        with patch("alerts.service_backends.base.validate_webhook_destination") as resolve:
            with patch("alerts.service_backends.base.post_pinned") as post:
                with immediate_atomic():
                    with self.assertRaisesMessage(AssertionError, "outside immediate_atomic"):
                        BaseWebhookBackend.safe_post("https://example.com/webhook")
        resolve.assert_not_called()
        post.assert_not_called()

    def test_webhook_validation_is_rejected_before_dns(self):
        with patch("alerts.service_backends.webhook_security._resolve_ip_addresses",
                   return_value=["8.8.8.8"]) as resolve:
            with immediate_atomic():
                with self.assertRaisesMessage(AssertionError, "outside immediate_atomic"):
                    validate_webhook_url("https://example.com/webhook")
        resolve.assert_not_called()

    def test_email_is_rejected_before_quota_check_or_delivery(self):
        with patch("phonehome.models.Installation.check_and_inc_email_quota") as quota:
            with patch("bugsink.utils.EmailMultiAlternatives.send") as send:
                with immediate_atomic():
                    with self.assertRaisesMessage(AssertionError, "outside immediate_atomic"):
                        send_rendered_email("Subject", "mails/welcome_email", ["user@example.com"])
        quota.assert_not_called()
        send.assert_not_called()

    def test_phonehome_is_rejected_before_delivery(self):
        with patch("phonehome.tasks.requests.post") as post:
            with immediate_atomic():
                with self.assertRaisesMessage(AssertionError, "outside immediate_atomic"):
                    _send_message(None)
        post.assert_not_called()
