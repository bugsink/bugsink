from django.test import SimpleTestCase
from unittest.mock import patch, Mock
from contextlib import contextmanager
import io
import ipaddress
import json
import requests
import socket
from socket import gaierror
from urllib3.exceptions import ProtocolError

from django.core import mail
from django.contrib.auth import get_user_model
from django.template.loader import get_template
from django.utils import timezone

from issues.factories import get_or_create_issue
from projects.models import Project, ProjectMembership
from events.factories import create_event
from teams.models import Team, TeamMembership

from .models import MessagingServiceConfig
from .service_backends.base import BaseWebhookBackend, MAX_WEBHOOK_RESPONSE_BYTES
from .service_backends.slack import slack_backend_send_test_message, slack_backend_send_alert
from .service_backends.discord import discord_backend_send_test_message, discord_backend_send_alert
from .service_backends.discord import DiscordConfigForm
from .service_backends.mattermost import MattermostConfigForm
from .service_backends.msteams import msteams_backend_send_test_message, msteams_backend_send_alert
from .service_backends.msteams import MsTeamsConfigForm
from .service_backends.slack import SlackConfigForm
from .service_backends.telegram import (
    MASKED,
    TelegramBackend,
    TelegramConfigForm,
    telegram_backend_send_alert,
    telegram_backend_send_test_message,
)
from .service_backends.google_chat import (
    GoogleChatConfigForm,
    google_chat_backend_send_alert,
    google_chat_backend_send_test_message,
)
from .service_backends.custom import CustomBackendForm, custom_backend_send_test_message, custom_backend_send_alert
from .service_backends.webhook_security import _embedded_ipv4_addresses, validate_webhook_url
from .tasks import send_new_issue_alert, send_regression_alert, send_unmute_alert, _get_users_for_email_alert
from .views import DEBUG_CONTEXTS
from bugsink.app_settings import override_settings as override_bugsink_settings
from bugsink.test_utils import TransactionTestCase25251 as TransactionTestCase
from bugsink.transaction import immediate_atomic

User = get_user_model()


class TestAlertSending(TransactionTestCase):

    def test_send_new_issue_alert(self):
        project = Project.objects.create(name="Test project")

        user = User.objects.create_user(username="testuser", email="test@example.org")
        ProjectMembership.objects.create(
            project=project,
            user=user,
            send_email_alerts=True,
            accepted=True,
        )

        issue, _ = get_or_create_issue(project=project)
        create_event(project=project, issue=issue)

        send_new_issue_alert(issue.id)

        self.assertEqual(len(mail.outbox), 1)

    def test_send_regression_alert(self):
        project = Project.objects.create(name="Test project")

        user = User.objects.create_user(username="testuser", email="test@example.org")
        ProjectMembership.objects.create(
            project=project,
            user=user,
            send_email_alerts=True,
            accepted=True,
        )

        issue, _ = get_or_create_issue(project=project)
        create_event(project=project, issue=issue)

        send_regression_alert(issue.id)

        self.assertEqual(len(mail.outbox), 1)

    def test_send_unmute_alert(self):
        project = Project.objects.create(name="Test project")

        user = User.objects.create_user(username="testuser", email="test@example.org")
        ProjectMembership.objects.create(
            project=project,
            user=user,
            send_email_alerts=True,
            accepted=True,
        )

        issue, _ = get_or_create_issue(project=project)
        create_event(project=project, issue=issue)

        send_unmute_alert(issue.id, "Some unumte reason")

        self.assertEqual(len(mail.outbox), 1)

    def test_alert_subject_includes_environment(self):
        project = Project.objects.create(name="Test project")
        user = User.objects.create_user(username="testuser", email="test@example.org")
        ProjectMembership.objects.create(project=project, user=user, send_email_alerts=True, accepted=True)

        issue, _ = get_or_create_issue(project=project)
        create_event(project=project, issue=issue, environment="production")

        send_new_issue_alert(issue.id)

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("[production]", mail.outbox[0].subject)

    def test_alert_subject_omits_empty_environment(self):
        project = Project.objects.create(name="Test project")
        user = User.objects.create_user(username="testuser", email="test@example.org")
        ProjectMembership.objects.create(project=project, user=user, send_email_alerts=True, accepted=True)

        issue, _ = get_or_create_issue(project=project)
        create_event(project=project, issue=issue)  # no environment

        send_new_issue_alert(issue.id)

        self.assertEqual(len(mail.outbox), 1)
        self.assertNotIn("[", mail.outbox[0].subject)

    def test_txt_and_html_have_relevant_variables_defined(self):
        example_context = DEBUG_CONTEXTS["issue_alert"]
        html_template = get_template("mails/issue_alert.html")
        text_template = get_template("mails/issue_alert.txt")

        unused_in_text = [
            "base_url",  # link to the site is not included at the top of the text template
        ]

        for type_, template in [("html", html_template), ("text", text_template)]:
            for variable in example_context.keys():
                if type_ == "text" and variable in unused_in_text:
                    continue

                self.assertTrue(
                    "{{ %s" % variable in template.template.source, "'{{ %s ' not in %s template" % (variable, type_))

    def test_get_users_for_email_alert(self):
        team = Team.objects.create(name="Test team")
        project = Project.objects.create(name="Test project", team=team)
        user = User.objects.create_user(username="testuser", email="test@example.org", send_email_alerts=True)
        issue, _ = get_or_create_issue(project=project)

        # no ProjectMembership, user should not be included
        self.assertEqual(list(_get_users_for_email_alert(issue)), [])

        # ProjectMembership w/ send=False, should not be included
        pm = ProjectMembership.objects.create(project=project, user=user, send_email_alerts=False, accepted=True)
        self.assertEqual(list(_get_users_for_email_alert(issue)), [])

        # ProjectMembership w/ send=True, should be included
        pm.send_email_alerts = True
        pm.save()
        self.assertEqual(list(_get_users_for_email_alert(issue)), [user])

        # Set send=None, fall back to User (which has True)
        pm.send_email_alerts = None
        pm.save()
        self.assertEqual(list(_get_users_for_email_alert(issue)), [user])

        # (User has False)
        user.send_email_alerts = False
        user.save()
        self.assertEqual(list(_get_users_for_email_alert(issue)), [])

        # Insert TeamMembership - this provides an intermediate layer of configuration between User and
        # ProjectMembership; we start with send=True at the tm level and expect the user to be included
        tm = TeamMembership.objects.create(team=team, user=user, send_email_alerts=True, accepted=True)
        self.assertEqual(list(_get_users_for_email_alert(issue)), [user])

        # Set send=False at the tm level, user should not be included
        tm.send_email_alerts = False
        tm.save()
        self.assertEqual(list(_get_users_for_email_alert(issue)), [])

        # Set send=None at the tm level, back to the user level (which is False)
        tm.send_email_alerts = None
        tm.save()
        self.assertEqual(list(_get_users_for_email_alert(issue)), [])

        # Set send=True at the user level, user should be included
        user.send_email_alerts = True
        user.save()
        self.assertEqual(list(_get_users_for_email_alert(issue)), [user])


class TestSlackBackendErrorHandling(TransactionTestCase):
    def setUp(self):
        self.project = Project.objects.create(name="Test project")
        self.config = MessagingServiceConfig.objects.create(
            project=self.project,
            display_name="Test Slack",
            kind="slack",
            config=json.dumps({"webhook_url": "https://hooks.slack.com/test"}),
        )

    @patch('alerts.service_backends.base.BaseWebhookBackend.safe_post')
    def test_slack_test_message_success_clears_failure_status(self, mock_post):
        # Set up existing failure status
        self.config.last_failure_timestamp = timezone.now()
        self.config.last_failure_status_code = 500
        self.config.last_failure_response_text = "Server Error"
        self.config.save()

        # Mock successful response
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.raise_for_status.return_value = None
        mock_post.return_value = mock_response

        # Send test message
        slack_backend_send_test_message(
            "Test project",
            "Test Slack",
            self.config.id
        )

        # Verify failure status was cleared
        self.config.refresh_from_db()
        self.assertIsNone(self.config.last_failure_timestamp)
        self.assertIsNone(self.config.last_failure_status_code)
        self.assertIsNone(self.config.last_failure_response_text)

    @patch('alerts.service_backends.base.BaseWebhookBackend.safe_post')
    def test_slack_test_message_http_error_stores_failure(self, mock_post):
        # Mock HTTP error response
        mock_response = Mock()
        mock_response.status_code = 404
        mock_response.text = '{"error": "webhook_not_found"}'

        # Create the HTTPError with response attached
        http_error = requests.HTTPError()
        http_error.response = mock_response
        mock_response.raise_for_status.side_effect = http_error

        mock_post.return_value = mock_response

        # Send test message
        slack_backend_send_test_message(
            "Test project",
            "Test Slack",
            self.config.id
        )

        # Verify failure status was stored
        self.config.refresh_from_db()
        self.assertIsNotNone(self.config.last_failure_timestamp)
        self.assertEqual(self.config.last_failure_status_code, 404)
        self.assertEqual(self.config.last_failure_response_text, '{"error": "webhook_not_found"}')
        self.assertTrue(self.config.last_failure_is_json)
        self.assertEqual(self.config.last_failure_error_type, "HTTPError")

    @patch('alerts.service_backends.base.BaseWebhookBackend.safe_post')
    def test_slack_test_message_non_json_error_stores_failure(self, mock_post):
        # Mock HTTP error response with non-JSON text
        mock_response = Mock()
        mock_response.status_code = 500
        mock_response.text = 'Internal Server Error'

        # Create the HTTPError with response attached
        http_error = requests.HTTPError()
        http_error.response = mock_response
        mock_response.raise_for_status.side_effect = http_error

        mock_post.return_value = mock_response

        # Send test message and expect it to raise
        slack_backend_send_test_message(
            "Test project",
            "Test Slack",
            self.config.id
        )

        # Verify failure status was stored
        self.config.refresh_from_db()
        self.assertIsNotNone(self.config.last_failure_timestamp)
        self.assertEqual(self.config.last_failure_status_code, 500)
        self.assertEqual(self.config.last_failure_response_text, 'Internal Server Error')
        self.assertFalse(self.config.last_failure_is_json)

    @patch('alerts.service_backends.base.BaseWebhookBackend.safe_post')
    def test_slack_test_message_connection_error_stores_failure(self, mock_post):
        # Mock connection error
        mock_post.side_effect = requests.ConnectionError("Connection failed")

        # Send test message
        slack_backend_send_test_message(
            "Test project",
            "Test Slack",
            self.config.id
        )

        # Verify failure status was stored
        self.config.refresh_from_db()
        self.assertIsNotNone(self.config.last_failure_timestamp)
        self.assertIsNone(self.config.last_failure_status_code)  # No HTTP response
        self.assertIsNone(self.config.last_failure_response_text)
        self.assertIsNone(self.config.last_failure_is_json)
        self.assertEqual(self.config.last_failure_error_type, "ConnectionError")
        self.assertEqual(self.config.last_failure_error_message, "Connection failed")

    @patch('alerts.service_backends.base.BaseWebhookBackend.safe_post')
    def test_slack_alert_message_success_clears_failure_status(self, mock_post):
        # Set up existing failure status
        self.config.last_failure_timestamp = timezone.now()
        self.config.last_failure_status_code = 500
        self.config.save()

        # Create issue
        issue, _ = get_or_create_issue(project=self.project)

        # Mock successful response
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.raise_for_status.return_value = None
        mock_post.return_value = mock_response

        # Send alert message
        slack_backend_send_alert(
            issue.id,
            "New issue",
            "a",
            "NEW",
            self.config.id
        )

        # Verify failure status was cleared
        self.config.refresh_from_db()
        self.assertIsNone(self.config.last_failure_timestamp)

    @patch('alerts.service_backends.base.requests.post')
    def test_slack_test_message_blocked_target_stores_failure_without_network_call(self, mock_post):
        self.config.config = json.dumps({"webhook_url": "http://10.0.0.42/hooks/test"})
        self.config.save()

        slack_backend_send_test_message(
            "Test project",
            "Test Slack",
            self.config.id,
        )

        mock_post.assert_not_called()
        self.config.refresh_from_db()
        self.assertEqual(self.config.last_failure_error_type, "ValueError")
        self.assertIn("non-global IP address", self.config.last_failure_error_message)

    def test_has_recent_failure_method(self):
        # Initially no failure
        self.assertFalse(self.config.has_recent_failure())

        # Set failure
        self.config.last_failure_timestamp = timezone.now()
        self.config.save()
        self.assertTrue(self.config.has_recent_failure())

        # Clear failure
        self.config.clear_failure_status()
        self.config.save()
        self.assertFalse(self.config.has_recent_failure())


class TestDiscordBackendErrorHandling(TransactionTestCase):
    def setUp(self):
        self.project = Project.objects.create(name="Test project")
        self.config = MessagingServiceConfig.objects.create(
            project=self.project,
            display_name="Test Discord",
            kind="discord",
            config=json.dumps({"webhook_url": "https://discord.com/api/webhooks/test"}),
        )

    @patch('alerts.service_backends.base.BaseWebhookBackend.safe_post')
    def test_discord_test_message_success_clears_failure_status(self, mock_post):
        # Set up existing failure status
        self.config.last_failure_timestamp = timezone.now()
        self.config.last_failure_status_code = 500
        self.config.last_failure_response_text = "Server Error"
        self.config.save()

        # Mock successful response
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.raise_for_status.return_value = None
        mock_post.return_value = mock_response

        # Send test message
        discord_backend_send_test_message(
            "Test project",
            "Test Discord",
            self.config.id
        )

        # Verify failure status was cleared
        self.config.refresh_from_db()
        self.assertIsNone(self.config.last_failure_timestamp)
        self.assertIsNone(self.config.last_failure_status_code)
        self.assertIsNone(self.config.last_failure_response_text)

    @patch('alerts.service_backends.base.BaseWebhookBackend.safe_post')
    def test_discord_test_message_http_error_stores_failure(self, mock_post):
        # Mock HTTP error response
        mock_response = Mock()
        mock_response.status_code = 404
        mock_response.text = '{"message": "Unknown Webhook", "code": 10015}'

        # Create the HTTPError with response attached
        http_error = requests.HTTPError()
        http_error.response = mock_response
        mock_response.raise_for_status.side_effect = http_error

        mock_post.return_value = mock_response

        # Send test message
        discord_backend_send_test_message(
            "Test project",
            "Test Discord",
            self.config.id
        )

        # Verify failure status was stored
        self.config.refresh_from_db()
        self.assertIsNotNone(self.config.last_failure_timestamp)
        self.assertEqual(self.config.last_failure_status_code, 404)
        self.assertEqual(self.config.last_failure_response_text, '{"message": "Unknown Webhook", "code": 10015}')
        self.assertTrue(self.config.last_failure_is_json)
        self.assertEqual(self.config.last_failure_error_type, "HTTPError")

    @patch('alerts.service_backends.base.BaseWebhookBackend.safe_post')
    def test_discord_test_message_non_json_error_stores_failure(self, mock_post):
        # Mock HTTP error response with non-JSON text
        mock_response = Mock()
        mock_response.status_code = 500
        mock_response.text = 'Internal Server Error'

        # Create the HTTPError with response attached
        http_error = requests.HTTPError()
        http_error.response = mock_response
        mock_response.raise_for_status.side_effect = http_error

        mock_post.return_value = mock_response

        # Send test message
        discord_backend_send_test_message(
            "Test project",
            "Test Discord",
            self.config.id
        )

        # Verify failure status was stored
        self.config.refresh_from_db()
        self.assertIsNotNone(self.config.last_failure_timestamp)
        self.assertEqual(self.config.last_failure_status_code, 500)
        self.assertEqual(self.config.last_failure_response_text, 'Internal Server Error')
        self.assertFalse(self.config.last_failure_is_json)

    @patch('alerts.service_backends.base.BaseWebhookBackend.safe_post')
    def test_discord_test_message_connection_error_stores_failure(self, mock_post):
        # Mock connection error
        mock_post.side_effect = requests.ConnectionError("Connection failed")

        # Send test message
        discord_backend_send_test_message(
            "Test project",
            "Test Discord",
            self.config.id
        )

        # Verify failure status was stored
        self.config.refresh_from_db()
        self.assertIsNotNone(self.config.last_failure_timestamp)
        self.assertIsNone(self.config.last_failure_status_code)  # No HTTP response
        self.assertIsNone(self.config.last_failure_response_text)
        self.assertIsNone(self.config.last_failure_is_json)
        self.assertEqual(self.config.last_failure_error_type, "ConnectionError")
        self.assertEqual(self.config.last_failure_error_message, "Connection failed")

    @patch('alerts.service_backends.base.BaseWebhookBackend.safe_post')
    def test_discord_alert_message_success_clears_failure_status(self, mock_post):
        # Set up existing failure status
        self.config.last_failure_timestamp = timezone.now()
        self.config.last_failure_status_code = 500
        self.config.save()

        # Create issue
        issue, _ = get_or_create_issue(project=self.project)

        # Mock successful response
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.raise_for_status.return_value = None
        mock_post.return_value = mock_response

        # Send alert message
        discord_backend_send_alert(
            issue.id,
            "New issue",
            "a",
            "NEW",
            self.config.id
        )

        # Verify failure status was cleared
        self.config.refresh_from_db()
        self.assertIsNone(self.config.last_failure_timestamp)

    def test_has_recent_failure_method(self):
        # Initially no failure
        self.assertFalse(self.config.has_recent_failure())

        # Set failure
        self.config.last_failure_timestamp = timezone.now()
        self.config.save()
        self.assertTrue(self.config.has_recent_failure())

        # Clear failure
        self.config.clear_failure_status()
        self.config.save()
        self.assertFalse(self.config.has_recent_failure())


class TestTelegramBackend(TransactionTestCase):
    def setUp(self):
        self.project = Project.objects.create(name="Test project")
        self.bot_token = "123456:ABCdef_test_token"
        self.chat_id = "-1001234567890"
        self.config = MessagingServiceConfig.objects.create(
            project=self.project,
            display_name="Test Telegram",
            kind="telegram",
            config=json.dumps(
                {
                    "bot_token": self.bot_token,
                    "chat_id": self.chat_id,
                    "message_thread_id": 123,
                }
            ),
        )

    def test_backend_class_is_registered(self):
        self.assertIsInstance(self.config.get_backend(), TelegramBackend)

    @patch("alerts.service_backends.base.BaseWebhookBackend.safe_post")
    def test_telegram_test_message_success_clears_failure_status(self, mock_post):
        self.config.last_failure_timestamp = timezone.now()
        self.config.last_failure_status_code = 500
        self.config.last_failure_response_text = "Server Error"
        self.config.save()

        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.raise_for_status.return_value = None
        mock_post.return_value = mock_response

        telegram_backend_send_test_message(
            "Test project",
            "Test Telegram",
            self.config.id,
        )

        self.config.refresh_from_db()
        self.assertIsNone(self.config.last_failure_timestamp)
        self.assertIsNone(self.config.last_failure_status_code)
        self.assertIsNone(self.config.last_failure_response_text)

        mock_post.assert_called_once()
        self.assertIn(f"/bot{self.bot_token}/sendMessage", mock_post.call_args.args[0])
        payload = json.loads(mock_post.call_args.kwargs["data"])
        self.assertEqual(payload["chat_id"], self.chat_id)
        self.assertEqual(payload["message_thread_id"], 123)
        self.assertEqual(payload["parse_mode"], "HTML")
        self.assertIn("Test message by Bugsink", payload["text"])

    @patch("alerts.service_backends.base.BaseWebhookBackend.safe_post")
    def test_telegram_alert_success_clears_failure_status(self, mock_post):
        self.config.last_failure_timestamp = timezone.now()
        self.config.last_failure_status_code = 500
        self.config.save()
        issue, _ = get_or_create_issue(project=self.project)

        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.raise_for_status.return_value = None
        mock_post.return_value = mock_response

        telegram_backend_send_alert(
            issue.id,
            "New issue",
            "a",
            "NEW",
            self.config.id,
            unmute_reason="Repeated failures after being muted.",
        )

        self.config.refresh_from_db()
        self.assertIsNone(self.config.last_failure_timestamp)

        payload = json.loads(mock_post.call_args.kwargs["data"])
        self.assertEqual(payload["message_thread_id"], 123)
        self.assertIn("<b>Project:</b>", payload["text"])
        self.assertIn("View on Bugsink", payload["text"])
        self.assertIn("Repeated failures after being muted.", payload["text"])

    @patch("alerts.service_backends.base.BaseWebhookBackend.safe_post")
    def test_telegram_http_error_masks_token_in_failure_details(self, mock_post):
        mock_response = Mock()
        mock_response.status_code = 401
        mock_response.text = json.dumps(
            {
                "ok": False,
                "description": f"Bad request for token {self.bot_token}",
            }
        )

        http_error = requests.HTTPError(
            f"401 Client Error: Unauthorized for url: https://api.telegram.org/bot{self.bot_token}/sendMessage"
        )
        http_error.response = mock_response
        mock_response.raise_for_status.side_effect = http_error
        mock_post.return_value = mock_response

        telegram_backend_send_test_message(
            "Test project",
            "Test Telegram",
            self.config.id,
        )

        self.config.refresh_from_db()
        self.assertEqual(self.config.last_failure_status_code, 401)
        self.assertEqual(self.config.last_failure_error_type, "HTTPError")
        self.assertIn(MASKED, self.config.last_failure_error_message)
        self.assertNotIn(self.bot_token, self.config.last_failure_error_message)
        self.assertIn(MASKED, self.config.last_failure_response_text)
        self.assertNotIn(self.bot_token, self.config.last_failure_response_text)
        self.assertTrue(self.config.last_failure_is_json)

    @patch("alerts.service_backends.base.BaseWebhookBackend.safe_post")
    def test_telegram_connection_error_masks_token_in_failure_details(self, mock_post):
        mock_post.side_effect = requests.ConnectionError(
            f"HTTPSConnectionPool(host='api.telegram.org', port=443): "
            f"Max retries exceeded with url: /bot{self.bot_token}/sendMessage"
        )

        telegram_backend_send_test_message(
            "Test project",
            "Test Telegram",
            self.config.id,
        )

        self.config.refresh_from_db()
        self.assertEqual(self.config.last_failure_error_type, "ConnectionError")
        self.assertIn(MASKED, self.config.last_failure_error_message)
        self.assertNotIn(self.bot_token, self.config.last_failure_error_message)

    @patch("alerts.service_backends.base.requests.post")
    def test_telegram_send_uses_outbound_policy(self, mock_post):
        with override_bugsink_settings(ALERTS_WEBHOOK_OUTBOUND_MODE="allowlist_only", ALERTS_WEBHOOK_ALLOW_LIST=[]):
            telegram_backend_send_test_message(
                "Test project",
                "Test Telegram",
                self.config.id,
            )

        mock_post.assert_not_called()
        self.config.refresh_from_db()
        self.assertEqual(self.config.last_failure_error_type, "ValueError")
        self.assertIn("not allowlisted", self.config.last_failure_error_message)
        self.assertNotIn(self.bot_token, self.config.last_failure_error_message)

    @patch("alerts.service_backends.base.BaseWebhookBackend.safe_post")
    def test_telegram_test_message_omits_thread_id_when_not_set(self, mock_post):
        config = json.loads(self.config.config)
        config.pop("message_thread_id")
        self.config.config = json.dumps(config)
        self.config.save()

        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.raise_for_status.return_value = None
        mock_post.return_value = mock_response

        telegram_backend_send_test_message(
            "Test project",
            "Test Telegram",
            self.config.id,
        )

        payload = json.loads(mock_post.call_args.kwargs["data"])
        self.assertNotIn("message_thread_id", payload)

    @patch("alerts.service_backends.base.BaseWebhookBackend.safe_post")
    def test_telegram_test_message_omits_thread_id_for_channel_username(self, mock_post):
        config = json.loads(self.config.config)
        config["chat_id"] = "@my_channel"
        self.config.config = json.dumps(config)
        self.config.save()

        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.raise_for_status.return_value = None
        mock_post.return_value = mock_response

        telegram_backend_send_test_message(
            "Test project",
            "Test Telegram",
            self.config.id,
        )

        payload = json.loads(mock_post.call_args.kwargs["data"])
        self.assertNotIn("message_thread_id", payload)


class TestCustomBackendErrorHandling(TransactionTestCase):
    def setUp(self):
        self.project = Project.objects.create(name="Test project")
        self.config = MessagingServiceConfig.objects.create(
            project=self.project,
            display_name="Test Custom",
            kind="custom",
            config=json.dumps({"webhook_url": "https://hooks.example.com/test"}),
        )

    @patch('alerts.service_backends.base.BaseWebhookBackend.safe_post')
    def test_custom_test_message_success_clears_failure_status(self, mock_post):
        # Set up existing failure status
        self.config.last_failure_timestamp = timezone.now()
        self.config.last_failure_status_code = 500
        self.config.last_failure_response_text = "Server Error"
        self.config.save()

        # Mock successful response
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.raise_for_status.return_value = None
        mock_post.return_value = mock_response

        # Send test message
        custom_backend_send_test_message(
            "Test project",
            "Test Custom",
            self.config.id
        )

        # Verify failure status was cleared
        self.config.refresh_from_db()
        self.assertIsNone(self.config.last_failure_timestamp)
        self.assertIsNone(self.config.last_failure_status_code)
        self.assertIsNone(self.config.last_failure_response_text)

    @patch('alerts.service_backends.base.BaseWebhookBackend.safe_post')
    def test_custom_test_message_http_error_stores_failure(self, mock_post):
        # Mock HTTP error response
        mock_response = Mock()
        mock_response.status_code = 404
        mock_response.text = '{"error": "not_found"}'

        # Create the HTTPError with response attached
        http_error = requests.HTTPError()
        http_error.response = mock_response
        mock_response.raise_for_status.side_effect = http_error

        mock_post.return_value = mock_response

        # Send test message
        custom_backend_send_test_message(
            "Test project",
            "Test Custom",
            self.config.id
        )

        # Verify failure status was stored
        self.config.refresh_from_db()
        self.assertIsNotNone(self.config.last_failure_timestamp)
        self.assertEqual(self.config.last_failure_status_code, 404)
        self.assertEqual(self.config.last_failure_response_text, '{"error": "not_found"}')
        self.assertTrue(self.config.last_failure_is_json)
        self.assertEqual(self.config.last_failure_error_type, "HTTPError")

    @patch('alerts.service_backends.base.BaseWebhookBackend.safe_post')
    def test_custom_test_message_non_json_error_stores_failure(self, mock_post):
        # Mock HTTP error response with non-JSON text
        mock_response = Mock()
        mock_response.status_code = 500
        mock_response.text = 'Internal Server Error'

        # Create the HTTPError with response attached
        http_error = requests.HTTPError()
        http_error.response = mock_response
        mock_response.raise_for_status.side_effect = http_error

        mock_post.return_value = mock_response

        # Send test message
        custom_backend_send_test_message(
            "Test project",
            "Test Custom",
            self.config.id
        )

        # Verify failure status was stored
        self.config.refresh_from_db()
        self.assertIsNotNone(self.config.last_failure_timestamp)
        self.assertEqual(self.config.last_failure_status_code, 500)
        self.assertEqual(self.config.last_failure_response_text, 'Internal Server Error')
        self.assertFalse(self.config.last_failure_is_json)

    @patch('alerts.service_backends.base.BaseWebhookBackend.safe_post')
    def test_custom_test_message_connection_error_stores_failure(self, mock_post):
        # Mock connection error
        mock_post.side_effect = requests.ConnectionError("Connection failed")

        # Send test message
        custom_backend_send_test_message(
            "Test project",
            "Test Custom",
            self.config.id
        )

        # Verify failure status was stored
        self.config.refresh_from_db()
        self.assertIsNotNone(self.config.last_failure_timestamp)
        self.assertIsNone(self.config.last_failure_status_code)  # No HTTP response
        self.assertIsNone(self.config.last_failure_response_text)
        self.assertIsNone(self.config.last_failure_is_json)
        self.assertEqual(self.config.last_failure_error_type, "ConnectionError")
        self.assertEqual(self.config.last_failure_error_message, "Connection failed")

    @patch('alerts.service_backends.base.BaseWebhookBackend.safe_post')
    def test_custom_alert_message_success_clears_failure_status(self, mock_post):
        # Set up existing failure status
        self.config.last_failure_timestamp = timezone.now()
        self.config.last_failure_status_code = 500
        self.config.save()

        # Create issue
        issue, _ = get_or_create_issue(project=self.project)

        # Mock successful response
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.raise_for_status.return_value = None
        mock_post.return_value = mock_response

        # Send alert message
        custom_backend_send_alert(
            issue.id,
            "New issue",
            "a",
            "NEW",
            self.config.id
        )

        # Verify failure status was cleared
        self.config.refresh_from_db()
        self.assertIsNone(self.config.last_failure_timestamp)

    @patch("alerts.service_backends.base.BaseWebhookBackend.safe_post")
    def test_custom_test_message_fields_match_alert_message(self, mock_post):
        mock_response = Mock()
        mock_response.raise_for_status.return_value = None
        mock_post.return_value = mock_response

        custom_backend_send_test_message(
            "Test project",
            "Test Custom",
            self.config.id,
        )
        test_payload = json.loads(mock_post.call_args.kwargs["data"])

        issue, _ = get_or_create_issue(project=self.project)
        custom_backend_send_alert(
            issue.id,
            "New issue",
            "a",
            "NEW",
            self.config.id,
        )
        alert_payload = json.loads(mock_post.call_args.kwargs["data"])

        self.assertEqual(set(test_payload), set(alert_payload))

    def test_has_recent_failure_method(self):
        # Initially no failure
        self.assertFalse(self.config.has_recent_failure())

        # Set failure
        self.config.last_failure_timestamp = timezone.now()
        self.config.save()
        self.assertTrue(self.config.has_recent_failure())

        # Clear failure
        self.config.clear_failure_status()
        self.config.save()
        self.assertFalse(self.config.has_recent_failure())


class TestMsTeamsBackend(TransactionTestCase):
    def setUp(self):
        self.project = Project.objects.create(name="Test project")
        self.config = MessagingServiceConfig.objects.create(
            project=self.project,
            display_name="Test Teams",
            kind="msteams",
            config=json.dumps({"webhook_url": "https://example.logic.azure.com/workflows/test"}),
        )

    def _get_card(self, mock_post):
        data = json.loads(mock_post.call_args.kwargs["data"])
        self.assertEqual(data["type"], "message")
        attachment = data["attachments"][0]
        self.assertEqual(attachment["contentType"], "application/vnd.microsoft.card.adaptive")
        return attachment["content"]

    @patch('alerts.service_backends.base.BaseWebhookBackend.safe_post')
    def test_msteams_test_message_sends_adaptive_card(self, mock_post):
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.raise_for_status.return_value = None
        mock_post.return_value = mock_response

        msteams_backend_send_test_message(
            "Test project",
            "Test Teams",
            self.config.id,
        )

        card = self._get_card(mock_post)
        self.assertEqual(card["type"], "AdaptiveCard")
        self.assertEqual(card["body"][0]["text"], "TEST issue")

        self.config.refresh_from_db()
        self.assertIsNone(self.config.last_failure_timestamp)

    @patch('alerts.service_backends.base.BaseWebhookBackend.safe_post')
    def test_msteams_alert_links_to_issue(self, mock_post):
        issue, _ = get_or_create_issue(project=self.project)

        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.raise_for_status.return_value = None
        mock_post.return_value = mock_response

        msteams_backend_send_alert(
            issue.id,
            "New issue",
            "a",
            "NEW",
            self.config.id,
        )

        card = self._get_card(mock_post)
        self.assertEqual(card["actions"][0]["type"], "Action.OpenUrl")
        self.assertTrue(card["actions"][0]["url"].endswith(issue.get_absolute_url()))
        self.assertEqual(card["body"][-1]["facts"], [{"title": "project", "value": "Test project"}])

    @patch('alerts.service_backends.base.BaseWebhookBackend.safe_post')
    def test_msteams_test_message_http_error_stores_failure(self, mock_post):
        mock_response = Mock()
        mock_response.status_code = 404
        mock_response.text = 'Not Found'

        http_error = requests.HTTPError()
        http_error.response = mock_response
        mock_response.raise_for_status.side_effect = http_error

        mock_post.return_value = mock_response

        msteams_backend_send_test_message(
            "Test project",
            "Test Teams",
            self.config.id,
        )

        self.config.refresh_from_db()
        self.assertIsNotNone(self.config.last_failure_timestamp)
        self.assertEqual(self.config.last_failure_status_code, 404)
        self.assertEqual(self.config.last_failure_error_type, "HTTPError")

class TestWebhookResponses(SimpleTestCase):
    @contextmanager
    def webhook_response(self, response_bytes):
        connection = Mock()
        with io.BytesIO(response_bytes) as stream:
            connection.makefile.return_value = stream
            with (
                override_bugsink_settings(ALERTS_WEBHOOK_OUTBOUND_MODE="open"),
                patch.dict("os.environ", {"NO_PROXY": "*", "no_proxy": "*"}),
                patch("alerts.service_backends.webhook_security._resolve_ip_addresses", return_value=["93.184.216.34"]),
                patch("urllib3.connection.HTTPConnection._new_conn", return_value=connection),
                patch.object(stream, "close") as close,
            ):
                yield stream, connection, close

    def test_pinned_request_uses_original_host_header(self):
        response_bytes = b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"
        with self.webhook_response(response_bytes) as (_, connection, _):
            response = BaseWebhookBackend.safe_post("http://hooks.example.com/test", json={"text": "hello"})

            self.assertEqual(response.request.url, "http://93.184.216.34/test")
            sent = b"".join(call.args[0] for call in connection.sendall.call_args_list)
            self.assertIn(b"Host: hooks.example.com\r\n", sent)

    def test_requests_and_accepts_identity_encoding(self):
        response_bytes = b"HTTP/1.1 200 OK\r\nContent-Encoding: Identity\r\nContent-Length: 2\r\n\r\nOK"
        with self.webhook_response(response_bytes) as (_, connection, _):
            response = BaseWebhookBackend.safe_post("http://hooks.example.com/test", json={"text": "hello"})

            sent = b"".join(call.args[0] for call in connection.sendall.call_args_list)
            self.assertIn(b"Accept-Encoding: identity\r\n", sent)
            self.assertEqual(response.text, "OK")

    def test_response_is_closed_when_reading_fails(self):
        response_bytes = b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n"
        with self.webhook_response(response_bytes) as (stream, _, close):
            with patch.object(stream, "read", side_effect=OSError("connection lost")):
                with self.assertRaises(ProtocolError):
                    BaseWebhookBackend.safe_post("http://hooks.example.com/test", json={"text": "hello"})
            close.assert_called()

    def test_compressed_responses_are_closed_without_reading_or_decoding(self):
        for encoding in (b"gzip", b"deflate", b"br", b"zstd", b"identity, gzip", b"unknown", b""):
            for status in (b"200 OK", b"400 Bad Request", b"302 Found"):
                with self.subTest(encoding=encoding, status=status):
                    headers = (
                        b"HTTP/1.1 " + status + b"\r\nContent-Encoding: " + encoding +
                        b"\r\nLocation: http://other.example.com/\r\nContent-Length: 4\r\n\r\n"
                    )
                    with self.webhook_response(headers + b"body") as (stream, _, close):
                        with patch("urllib3.response._get_decoder", side_effect=AssertionError("decoder invoked")):
                            with self.assertRaisesRegex(requests.RequestException, "Compressed webhook responses") as e:
                                BaseWebhookBackend.safe_post("http://hooks.example.com/test", json={"text": "hello"})

                        self.assertIsNone(e.exception.response)
                        self.assertEqual(stream.tell(), len(headers))
                        close.assert_called()

    def test_large_responses_are_truncated_before_requests_can_read_them(self):
        body = b"x" * (MAX_WEBHOOK_RESPONSE_BYTES * 2)
        for framing in (b"", b"Content-Length: 4000\r\n", b"Transfer-Encoding: chunked\r\n"):
            with self.subTest(framing=framing):
                headers = b"HTTP/1.1 302 Found\r\nLocation: http://other.example.com/\r\n" + framing + b"\r\n"
                wire_body = b"fa0\r\n" + body + b"\r\n0\r\n\r\n" if b"chunked" in framing else body
                with self.webhook_response(headers + wire_body) as (stream, connection, close):
                    response = BaseWebhookBackend.safe_post("http://hooks.example.com/test", json={"text": "hello"})

                    self.assertEqual(response.content, body[:MAX_WEBHOOK_RESPONSE_BYTES])
                    self.assertEqual(response.text, "x" * MAX_WEBHOOK_RESPONSE_BYTES)
                    self.assertLess(stream.tell(), len(headers + wire_body))
                    self.assertEqual(connection.makefile.call_count, 1)
                    close.assert_called()


class TestWebhookSecurityValidation(TransactionTestCase):
    def test_extracts_embedded_ipv4_addresses(self):
        cases = {
            "93.184.216.34": [],
            "::ffff:127.0.0.1": ["127.0.0.1"],
            "64:ff9b::a9fe:a9fe": ["169.254.169.254"],
            "2002:c0a8:0101::1": ["192.168.1.1"],
            "2001:0000:4136:e378:8000:63bf:3f57:fefe": ["65.54.227.120", "192.168.1.1"],
        }

        for address, expected in cases.items():
            with self.subTest(address=address):
                embedded = _embedded_ipv4_addresses(ipaddress.ip_address(address))
                self.assertEqual(expected, [str(item) for item in embedded])

    def test_safe_post_does_not_re_resolve_after_validation(self):
        original_getaddrinfo = socket.getaddrinfo
        calls = []

        def rebinding_getaddrinfo(host, port, *args, **kwargs):
            # Simulate a DNS rebinding attack by returning different IPs on different calls.
            if host == "rebind-ssrf.attacker.example":
                calls.append(host)
                ip = "93.184.216.34" if len(calls) == 1 else "127.0.0.1"
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]
            return original_getaddrinfo(host, port, *args, **kwargs)

        def reject_example_ip(sock, address):
            # Prove we connect to the validated public IP, not to a later rebound loopback address.
            if address[0] == "93.184.216.34":
                # The test is such that we expect safe_point to reach this point; we don't want to do actual network
                # connections to public IPs so we just raise and catch the exception to prove we reached this point.
                raise ConnectionRefusedError("refusing the validated public IP")
            raise AssertionError(f"unexpected connect target: {address!r}")

        with override_bugsink_settings(ALERTS_WEBHOOK_OUTBOUND_MODE="open"):
            with patch("socket.getaddrinfo", side_effect=rebinding_getaddrinfo):
                with patch.object(socket.socket, "connect", reject_example_ip):
                    with self.assertRaises(requests.RequestException):
                        BaseWebhookBackend.safe_post(
                            "http://rebind-ssrf.attacker.example:9999/admin/secret",
                            json={"text": "SSRF payload"},
                        )

        self.assertEqual(1, len(calls))

    def test_rejects_private_ip_target(self):
        with override_bugsink_settings(ALERTS_WEBHOOK_OUTBOUND_MODE="open"):
            with self.assertRaisesRegex(ValueError, "non-global IP address"):
                validate_webhook_url("http://10.0.0.42/hooks/example")

    def test_rejects_ipv4_mapped_ipv6_loopback_target(self):
        with override_bugsink_settings(ALERTS_WEBHOOK_OUTBOUND_MODE="open"):
            with self.assertRaisesRegex(ValueError, "non-global IP address"):
                validate_webhook_url("http://[::ffff:127.0.0.1]/hooks/example")

    @patch("alerts.service_backends.webhook_security._resolve_ip_addresses")
    def test_rejects_nat64_address_with_non_global_embedded_ipv4(self, mock_resolve):
        for address in ["64:ff9b::127.0.0.1", "64:ff9b::10.0.0.1", "64:ff9b::169.254.169.254"]:
            with self.subTest(address=address):
                mock_resolve.return_value = {address}
                with self.assertRaisesRegex(ValueError, "non-global IP address"):
                    validate_webhook_url("https://hooks.example.com/webhook")

    @patch("alerts.service_backends.webhook_security._resolve_ip_addresses")
    def test_allows_nat64_address_with_global_embedded_ipv4(self, mock_resolve):
        mock_resolve.return_value = {"64:ff9b::93.184.216.34"}

        validate_webhook_url("https://hooks.example.com/webhook")

    @patch("alerts.service_backends.webhook_security._resolve_ip_addresses")
    def test_rejects_hostname_that_resolves_to_private_ip(self, mock_resolve):
        mock_resolve.return_value = {"10.1.2.3"}
        with override_bugsink_settings(ALERTS_WEBHOOK_OUTBOUND_MODE="open"):
            with self.assertRaisesRegex(ValueError, "non-global IP address"):
                validate_webhook_url("https://webhook.internal.example/hooks/example")

    @patch("alerts.service_backends.webhook_security._resolve_ip_addresses")
    def test_rejects_hostname_when_any_resolved_ip_is_private(self, mock_resolve):
        mock_resolve.return_value = ["93.184.216.34", "10.1.2.3"]
        with override_bugsink_settings(ALERTS_WEBHOOK_OUTBOUND_MODE="open"):
            with self.assertRaisesRegex(ValueError, "non-global IP address"):
                validate_webhook_url("https://webhook.internal.example/hooks/example")

    @patch("alerts.service_backends.webhook_security._resolve_ip_addresses")
    def test_allowlist_only_denies_non_allowlisted_target(self, mock_resolve):
        mock_resolve.return_value = {"93.184.216.34"}
        with override_bugsink_settings(ALERTS_WEBHOOK_OUTBOUND_MODE="allowlist_only"):
            with self.assertRaisesRegex(ValueError, "not allowlisted"):
                validate_webhook_url("https://hooks.example.com/webhook")

    @patch("alerts.service_backends.webhook_security._resolve_ip_addresses")
    def test_allowlist_only_allows_allowlisted_hostname(self, mock_resolve):
        mock_resolve.return_value = {"93.184.216.34"}
        with override_bugsink_settings(
                ALERTS_WEBHOOK_OUTBOUND_MODE="allowlist_only",
                ALERTS_WEBHOOK_ALLOW_LIST=["hooks.example.com"]):
            validate_webhook_url("https://hooks.example.com/webhook")

    @patch("alerts.service_backends.webhook_security._resolve_ip_addresses")
    def test_allows_public_ip_target_in_open_mode(self, mock_resolve):
        mock_resolve.return_value = {"93.184.216.34"}
        validate_webhook_url("https://hooks.example.com/webhook")

    @patch("alerts.service_backends.webhook_security._validate_raw_url_characters")
    def test_rejects_backslash_exploit_that_tries_to_bypass_allowlist(self, mock_validate_raw_characters):
        # We can't think of an exploit that would exploit discrepancies between requests' parser and other parsers but
        # not already be caught by our raw character validation. Hence we need to turn off raw character validation in
        # the test to test against the case of mismatch-exploiting that we do know to exist.
        mock_validate_raw_characters.return_value = None

        with override_bugsink_settings(
                ALERTS_WEBHOOK_OUTBOUND_MODE="allowlist_only",
                ALERTS_WEBHOOK_ALLOW_LIST=["whitelist.com"]):
            with self.assertRaisesRegex(ValueError, "not allowlisted"):
                validate_webhook_url(r"http://127.0.0.1:6666\@whitelist.com")

    def test_rejects_raw_unicode_character(self):
        with self.assertRaisesRegex(ValueError, "must contain only ASCII URL characters"):
            validate_webhook_url("https://hooks.example.com/caf\xe9")

    def test_rejects_raw_backslash_character(self):
        with self.assertRaisesRegex(ValueError, "must contain only ASCII URL characters"):
            validate_webhook_url(r"https://hooks.example.com\path")

    @patch("alerts.service_backends.webhook_security._resolve_ip_addresses")
    def test_denied_when_allow_and_deny_both_match(self, mock_resolve):
        mock_resolve.return_value = {"93.184.216.34"}
        with override_bugsink_settings(
                ALERTS_WEBHOOK_ALLOW_LIST=["hooks.example.com"],
                ALERTS_WEBHOOK_DENY_LIST=["hooks.example.com"]):
            with self.assertRaisesRegex(ValueError, "matches ALERTS_WEBHOOK_DENY_LIST"):
                validate_webhook_url("https://hooks.example.com/webhook")

    @patch("alerts.service_backends.webhook_security._resolve_ip_addresses")
    def test_allow_cidr_matches_resolved_ip(self, mock_resolve):
        mock_resolve.return_value = {"93.184.216.34"}
        with override_bugsink_settings(
                ALERTS_WEBHOOK_OUTBOUND_MODE="allowlist_only",
                ALERTS_WEBHOOK_ALLOW_LIST=["93.184.216.0/24"]):
            validate_webhook_url("https://hooks.example.com/webhook")

    @patch("alerts.service_backends.webhook_security._resolve_ip_addresses")
    def test_deny_cidr_matches_resolved_ip(self, mock_resolve):
        mock_resolve.return_value = {"93.184.216.34"}
        with override_bugsink_settings(
                ALERTS_WEBHOOK_DENY_LIST=["93.184.216.0/24"]):
            with self.assertRaisesRegex(ValueError, "matches ALERTS_WEBHOOK_DENY_LIST"):
                validate_webhook_url("https://hooks.example.com/webhook")

    def test_non_global_can_be_allowed_when_toggle_disabled(self):
        with override_bugsink_settings(
                ALERTS_WEBHOOK_OUTBOUND_MODE="open",
                ALERTS_WEBHOOK_DENY_NON_GLOBAL=False):
            validate_webhook_url("http://10.0.0.42/hooks/example")

    @patch("alerts.service_backends.webhook_security._resolve_ip_addresses")
    def test_rejects_invalid_cidr_in_allow_list(self, mock_resolve):
        mock_resolve.return_value = {"93.184.216.34"}
        with override_bugsink_settings(ALERTS_WEBHOOK_ALLOW_LIST=["93.184.216.0/33"]):
            with self.assertRaisesRegex(ValueError, "Invalid entry in ALERTS_WEBHOOK_ALLOW_LIST"):
                validate_webhook_url("https://hooks.example.com/webhook")

    @patch("alerts.service_backends.webhook_security._resolve_ip_addresses")
    def test_rejects_invalid_cidr_in_deny_list(self, mock_resolve):
        mock_resolve.return_value = {"93.184.216.34"}
        with override_bugsink_settings(ALERTS_WEBHOOK_DENY_LIST=["93.184.216.0/33"]):
            with self.assertRaisesRegex(ValueError, "Invalid entry in ALERTS_WEBHOOK_DENY_LIST"):
                validate_webhook_url("https://hooks.example.com/webhook")

    @patch("alerts.service_backends.webhook_security._resolve_ip_addresses")
    def test_rejects_unresolvable_hostname(self, mock_resolve):
        mock_resolve.side_effect = gaierror("Name or service not known")
        with self.assertRaisesRegex(ValueError, "could not be resolved"):
            validate_webhook_url("https://hooks.example.com/webhook")


class TestWebhookConfigForms(TransactionTestCase):
    def test_slack_form_rejects_blocked_target(self):
        form = SlackConfigForm(data={"webhook_url": "http://10.0.0.42/hooks/test"})

        self.assertFalse(form.is_valid())
        self.assertIn("non-global IP address", form.errors["webhook_url"][0])

    @patch("alerts.service_backends.webhook_security._resolve_ip_addresses")
    def test_discord_form_accepts_public_target(self, mock_resolve):
        mock_resolve.return_value = {"93.184.216.34"}
        form = DiscordConfigForm(data={"webhook_url": "https://discord.com/api/webhooks/test"})

        self.assertTrue(form.is_valid())

    def test_msteams_form_rejects_blocked_target(self):
        form = MsTeamsConfigForm(data={"webhook_url": "http://10.0.0.42/workflows/test"})

        self.assertFalse(form.is_valid())
        self.assertIn("non-global IP address", form.errors["webhook_url"][0])

    @patch("alerts.service_backends.webhook_security._resolve_ip_addresses")
    def test_msteams_form_accepts_long_workflow_url(self, mock_resolve):
        mock_resolve.return_value = {"93.184.216.34"}
        form = MsTeamsConfigForm(data={
            "webhook_url": "https://prod-1.westeurope.logic.azure.com:443/workflows/" + ("a" * 300),
        })

        self.assertTrue(form.is_valid())

    def test_mattermost_form_rejects_blocked_target(self):
        form = MattermostConfigForm(data={"webhook_url": "http://10.0.0.42/hooks/test", "channel": "town-square"})

        self.assertFalse(form.is_valid())
        self.assertIn("non-global IP address", form.errors["webhook_url"][0])

    @patch("alerts.service_backends.webhook_security._resolve_ip_addresses")
    def test_telegram_form_accepts_public_target(self, mock_resolve):
        mock_resolve.return_value = {"149.154.167.220"}
        form = TelegramConfigForm(
            data={
                "bot_token": "123456:ABCdef_test_token",
                "chat_id": "-1001234567890",
                "message_thread_id": 99,
            }
        )

        self.assertTrue(form.is_valid())

    def test_telegram_form_rejects_invalid_chat_id(self):
        form = TelegramConfigForm(
            data={
                "bot_token": "123456:ABCdef_test_token",
                "chat_id": "bad-chat",
            }
        )

        self.assertFalse(form.is_valid())
        self.assertIn("numeric chat ID or @channelusername", form.errors["chat_id"][0])

    @patch("alerts.service_backends.webhook_security._resolve_ip_addresses")
    def test_telegram_form_accepts_channel_username(self, mock_resolve):
        mock_resolve.return_value = {"149.154.167.220"}
        form = TelegramConfigForm(
            data={
                "bot_token": "123456:ABCdef_test_token",
                "chat_id": "@my_channel",
            }
        )

        self.assertTrue(form.is_valid())

    @patch("alerts.service_backends.webhook_security._resolve_ip_addresses")
    def test_telegram_form_rejects_topic_id_for_channel_username(self, mock_resolve):
        mock_resolve.return_value = {"149.154.167.220"}
        form = TelegramConfigForm(
            data={
                "bot_token": "123456:ABCdef_test_token",
                "chat_id": "@my_channel",
                "message_thread_id": 99,
            }
        )

        self.assertFalse(form.is_valid())
        self.assertIn("Topic ID can only be used with numeric chat IDs.", form.errors["message_thread_id"][0])

    def test_telegram_form_requires_bot_token(self):
        form = TelegramConfigForm(
            data={
                "bot_token": "",
                "chat_id": "-1001234567890",
            }
        )

        self.assertFalse(form.is_valid())
        self.assertIn("This field is required.", form.errors["bot_token"][0])

    def test_custom_form_rejects_blocked_target(self):
        form = CustomBackendForm(data={"webhook_url": "http://10.0.0.42/hooks/test"})

        self.assertFalse(form.is_valid())
        self.assertIn("non-global IP address", form.errors["webhook_url"][0])

    def test_google_chat_form_rejects_blocked_target(self):
        form = GoogleChatConfigForm(data={"webhook_url": "http://10.0.0.42/hooks/test"})

        self.assertFalse(form.is_valid())
        self.assertIn("non-global IP address", form.errors["webhook_url"][0])


class TestGoogleChatBackendErrorHandling(TransactionTestCase):
    webhook_url = "https://chat.googleapis.com/v1/spaces/test/messages"

    def setUp(self):
        self.project = Project.objects.create(name="Test project")
        self.config = MessagingServiceConfig.objects.create(
            project=self.project,
            display_name="Test Google Chat",
            kind="google_chat",
            config=json.dumps({"webhook_url": self.webhook_url}),
        )

    def _send_test(self):
        google_chat_backend_send_test_message(
            "Test project", "Test Google Chat", self.config.id)

    def _ok_response(self):
        response = Mock(status_code=200)
        response.raise_for_status.return_value = None
        return response

    def _http_error(self, status_code, text):
        response = Mock(status_code=status_code, text=text)
        error = requests.HTTPError()
        error.response = response
        response.raise_for_status.side_effect = error
        return response

    @patch("alerts.service_backends.base.BaseWebhookBackend.safe_post")
    def test_google_chat_test_message_success_clears_failure_status(self, mock_post):
        self.config.last_failure_timestamp = timezone.now()
        self.config.last_failure_status_code = 500
        self.config.last_failure_response_text = "Server Error"
        self.config.save()
        mock_post.return_value = self._ok_response()

        self._send_test()

        self.config.refresh_from_db()
        self.assertIsNone(self.config.last_failure_timestamp)
        self.assertIsNone(self.config.last_failure_status_code)
        self.assertIsNone(self.config.last_failure_response_text)

    @patch("alerts.service_backends.base.BaseWebhookBackend.safe_post")
    def test_google_chat_test_message_http_error_stores_failure(self, mock_post):
        error_text = '{"error": {"code": 404, "message": "Space not found"}}'
        mock_post.return_value = self._http_error(404, error_text)

        self._send_test()

        self.config.refresh_from_db()
        self.assertIsNotNone(self.config.last_failure_timestamp)
        self.assertEqual(self.config.last_failure_status_code, 404)
        self.assertEqual(self.config.last_failure_response_text, error_text)
        self.assertTrue(self.config.last_failure_is_json)
        self.assertEqual(self.config.last_failure_error_type, "HTTPError")

    @patch("alerts.service_backends.base.BaseWebhookBackend.safe_post")
    def test_google_chat_test_message_non_json_error_stores_failure(self, mock_post):
        mock_post.return_value = self._http_error(500, "Internal Server Error")

        self._send_test()

        self.config.refresh_from_db()
        self.assertIsNotNone(self.config.last_failure_timestamp)
        self.assertEqual(self.config.last_failure_status_code, 500)
        self.assertEqual(self.config.last_failure_response_text, "Internal Server Error")
        self.assertFalse(self.config.last_failure_is_json)

    @patch("alerts.service_backends.base.BaseWebhookBackend.safe_post")
    def test_google_chat_test_message_connection_error_stores_failure(self, mock_post):
        mock_post.side_effect = requests.ConnectionError("Connection failed")

        self._send_test()

        self.config.refresh_from_db()
        self.assertIsNotNone(self.config.last_failure_timestamp)
        self.assertIsNone(self.config.last_failure_status_code)
        self.assertIsNone(self.config.last_failure_response_text)
        self.assertIsNone(self.config.last_failure_is_json)
        self.assertEqual(self.config.last_failure_error_type, "ConnectionError")
        self.assertEqual(self.config.last_failure_error_message, "Connection failed")

    @patch("alerts.service_backends.base.BaseWebhookBackend.safe_post")
    def test_google_chat_alert_message_success_clears_failure_status(self, mock_post):
        self.config.last_failure_timestamp = timezone.now()
        self.config.last_failure_status_code = 500
        self.config.save()
        issue, _ = get_or_create_issue(project=self.project)
        mock_post.return_value = self._ok_response()

        google_chat_backend_send_alert(
            issue.id, "New issue", "a", "NEW", self.config.id)

        self.config.refresh_from_db()
        self.assertIsNone(self.config.last_failure_timestamp)

    @patch("alerts.service_backends.base.requests.post")
    def test_google_chat_test_message_blocked_target_stores_failure_without_network_call(self, mock_post):
        self.config.config = json.dumps({"webhook_url": "http://10.0.0.42/hooks/test"})
        self.config.save()

        google_chat_backend_send_test_message(
            "Test project", "Test Google Chat", self.config.id)

        mock_post.assert_not_called()
        self.config.refresh_from_db()
        self.assertEqual(self.config.last_failure_error_type, "ValueError")
        self.assertIn("non-global IP address", self.config.last_failure_error_message)

    @patch("alerts.service_backends.base.BaseWebhookBackend.safe_post")
    def test_google_chat_alert_escapes_markdown_and_keeps_issue_link(self, mock_post):
        self.project.name = "Ops *on-call* <prod>"
        self.project.save()
        issue, _ = get_or_create_issue(project=self.project)
        mock_post.return_value = self._ok_response()

        google_chat_backend_send_alert(
            issue.id, "New issue", "a", "NEW", self.config.id,
            unmute_reason="matched *pattern*")

        payload = json.loads(mock_post.call_args.kwargs["data"])
        self.assertIn(r"Ops \*on-call\* \<prod\>", payload["text"])
        self.assertIn(r"matched \*pattern\*", payload["text"])
        self.assertRegex(payload["text"], r"<https?://.+\|view on Bugsink>")


class TestServiceBackendTaskArguments(TransactionTestCase):
    # Snappea stores the arguments of a delayed task in its queue and logs them when the task starts, so the secrets in
    # a service's config (webhook URLs, bot tokens) must not be among those arguments.
    configs = {
        "slack": {"webhook_url": "https://hooks.slack.com/services/T0/B0/s3cr3t"},
        "mattermost": {"webhook_url": "https://mattermost.example.com/hooks/s3cr3t", "channel": "alerts"},
        "discord": {"webhook_url": "https://discord.com/api/webhooks/1/s3cr3t"},
        "msteams": {"webhook_url": "https://example.logic.azure.com/workflows/1/triggers/manual?sig=s3cr3t"},
        "google_chat": {"webhook_url": "https://chat.googleapis.com/v1/spaces/1/messages?key=k&token=s3cr3t"},
        "custom": {"webhook_url": "https://hooks.example.com/s3cr3t"},
        "telegram": {"bot_token": "123456:s3cr3t", "chat_id": "-1001234567890"},
    }

    @patch("snappea.decorators.wakeup_server")
    @patch("snappea.decorators.Task.objects.create")
    @patch("snappea.decorators.get_settings", return_value=Mock(TASK_ALWAYS_EAGER=False))
    def test_secrets_are_not_passed_as_task_arguments(self, mock_get_settings, mock_task_create, mock_wakeup_server):
        project = Project.objects.create(name="Test project")
        issue, _ = get_or_create_issue(project=project)

        for kind, config in self.configs.items():
            with self.subTest(kind=kind):
                mock_task_create.reset_mock()
                service_config = MessagingServiceConfig.objects.create(
                    project=project, display_name=f"Test {kind}", kind=kind, config=json.dumps(config))

                backend = service_config.get_backend()
                backend.send_test_message()
                backend.send_alert(str(issue.id), "New issue", "a", "NEW")

                self.assertEqual(2, mock_task_create.call_count)
                for call in mock_task_create.call_args_list:
                    self.assertNotIn("s3cr3t", call.kwargs["args"] + call.kwargs["kwargs"])

    @patch("alerts.service_backends.base.BaseWebhookBackend.safe_post")
    @patch("snappea.decorators.wakeup_server")
    @patch("snappea.decorators.Task.objects.create")
    @patch("snappea.decorators.get_settings", return_value=Mock(TASK_ALWAYS_EAGER=False))
    def test_queued_messages_use_current_destination(self, mock_get_settings, mock_task_create,
                                                    mock_wakeup_server, mock_post):
        from snappea import registry

        project = Project.objects.create(name="Test project")
        issue, _ = get_or_create_issue(project=project)
        configs = {
            "telegram": (
                {"bot_token": "123456:old", "chat_id": "-111", "message_thread_id": 1},
                {"bot_token": "123456:new", "chat_id": "-222", "message_thread_id": 2},
                "https://api.telegram.org/bot123456:new/sendMessage",
                {"chat_id": "-222", "message_thread_id": 2},
            ),
            "mattermost": (
                {"webhook_url": "https://old.example.com/hooks/test", "channel": "old-channel"},
                {"webhook_url": "https://new.example.com/hooks/test", "channel": "new-channel"},
                "https://new.example.com/hooks/test",
                {"channel": "new-channel"},
            ),
        }

        for kind, (old_config, new_config, expected_url, expected_routing) in configs.items():
            with self.subTest(kind=kind):
                mock_task_create.reset_mock()
                service_config = MessagingServiceConfig.objects.create(
                    project=project, display_name=f"Test {kind}", kind=kind, config=json.dumps(old_config))
                backend = service_config.get_backend()
                backend.send_test_message()
                backend.send_alert(str(issue.id), "New issue", "a", "NEW")

                self.assertEqual(mock_task_create.call_count, 2)
                service_config.config = json.dumps(new_config)
                service_config.save()

                for call in mock_task_create.call_args_list:
                    mock_post.reset_mock()
                    task = call.kwargs
                    registry[task["task_name"]](*json.loads(task["args"]), **json.loads(task["kwargs"]))
                    mock_post.assert_called_once()
                    self.assertEqual(mock_post.call_args.args[0], expected_url)
                    payload = json.loads(mock_post.call_args.kwargs["data"])
                    for key, value in expected_routing.items():
                        self.assertEqual(payload[key], value)

    @patch("alerts.service_backends.base.BaseWebhookBackend.safe_post")
    def test_old_alert_failure_does_not_mark_new_settings_as_failing(self, mock_post):
        project = Project.objects.create(name="Test project")
        issue, _ = get_or_create_issue(project=project)
        create_event(project=project, issue=issue)

        for kind, settings_used in self.configs.items():
            with self.subTest(kind=kind):
                service = MessagingServiceConfig.objects.create(
                    project=project, display_name=f"Test {kind}", kind=kind, config=json.dumps(settings_used))
                key = "bot_token" if kind == "telegram" else "webhook_url"
                new_settings = {**settings_used, key: settings_used[key] + "-changed"}

                def change_settings_during_delivery(*args, **kwargs):
                    with immediate_atomic():
                        MessagingServiceConfig.objects.filter(pk=service.pk).update(config=json.dumps(new_settings))
                    response = Mock(status_code=503, text="Old destination failed")
                    response.raise_for_status.side_effect = requests.HTTPError(response=response)
                    return response

                mock_post.side_effect = change_settings_during_delivery
                service.get_backend().send_alert(str(issue.pk), "New issue", "a", "NEW")

                service.refresh_from_db()
                self.assertEqual(new_settings, json.loads(service.config))
                self.assertIsNone(service.last_failure_timestamp)
                self.assertIsNone(service.last_failure_error_message)

    @patch("alerts.service_backends.base.BaseWebhookBackend.safe_post")
    def test_old_test_message_success_does_not_clear_new_settings_failure(self, mock_post):
        project = Project.objects.create(name="Test project")

        for kind, settings_used in self.configs.items():
            with self.subTest(kind=kind):
                service = MessagingServiceConfig.objects.create(
                    project=project, display_name=f"Test {kind}", kind=kind, config=json.dumps(settings_used))
                key = "bot_token" if kind == "telegram" else "webhook_url"
                new_settings = {**settings_used, key: settings_used[key] + "-changed"}
                failed_at = timezone.now()

                def change_settings_during_delivery(*args, **kwargs):
                    with immediate_atomic():
                        MessagingServiceConfig.objects.filter(pk=service.pk).update(
                            config=json.dumps(new_settings), last_failure_timestamp=failed_at,
                            last_failure_status_code=503, last_failure_error_message="New destination failed")
                    response = Mock(status_code=200)
                    response.raise_for_status.return_value = None
                    return response

                mock_post.side_effect = change_settings_during_delivery
                service.get_backend().send_test_message()

                service.refresh_from_db()
                self.assertEqual(new_settings, json.loads(service.config))
                self.assertEqual(failed_at, service.last_failure_timestamp)
                self.assertEqual(503, service.last_failure_status_code)
                self.assertEqual("New destination failed", service.last_failure_error_message)

    @patch("alerts.service_backends.base.BaseWebhookBackend.safe_post")
    def test_task_for_removed_service_does_nothing(self, mock_post):
        project = Project.objects.create(name="Test project")
        service_config = MessagingServiceConfig.objects.create(
            project=project, display_name="Test Slack", kind="slack", config=json.dumps(self.configs["slack"]))
        service_config_id = service_config.id
        service_config.delete()

        slack_backend_send_test_message("Test project", "Test Slack", service_config_id)

        mock_post.assert_not_called()
