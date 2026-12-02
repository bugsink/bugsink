import json

import requests
from django import forms
from django.utils import timezone

from bugsink.app_settings import get_settings
from bugsink.transaction import immediate_atomic
from issues.models import Issue
from issues.serializers import IssueSerializer
from snappea.decorators import shared_task

from .base import BaseWebhookBackend, load_service_config
from .webhook_security import validate_webhook_url


class CustomBackendForm(forms.Form):
    webhook_url = forms.URLField(required=True, assume_scheme="https")

    def __init__(self, *args, **kwargs):
        config = kwargs.pop("config", None)

        super().__init__(*args, **kwargs)
        if config:
            self.fields["webhook_url"].initial = config.get("webhook_url", "")

    def get_config(self):
        return {
            "webhook_url": self.cleaned_data.get("webhook_url"),
        }

    def clean_webhook_url(self):
        webhook_url = self.cleaned_data["webhook_url"]
        try:
            validate_webhook_url(webhook_url)
        except ValueError as e:
            raise forms.ValidationError(str(e)) from e
        return webhook_url


def _store_failure_info(service_config_id, settings_used, exception, response=None):
    """Store failure information in the MessagingServiceConfig with immediate_atomic"""
    from alerts.models import MessagingServiceConfig

    with immediate_atomic(only_if_needed=True):
        try:
            config = MessagingServiceConfig.objects.get(id=service_config_id)
            # Ignore results from settings that changed while the message was being sent.
            if json.loads(config.config) != settings_used:
                return

            config.last_failure_timestamp = timezone.now()
            config.last_failure_error_type = type(exception).__name__
            config.last_failure_error_message = str(exception)

            # Handle requests-specific errors
            if response is not None:
                config.last_failure_status_code = response.status_code
                config.last_failure_response_text = response.text[:2000]  # Limit response text size

                # Check if response is JSON
                try:
                    json.loads(response.text)
                    config.last_failure_is_json = True
                except (json.JSONDecodeError, ValueError):
                    config.last_failure_is_json = False
            else:
                # Non-HTTP errors
                config.last_failure_status_code = None
                config.last_failure_response_text = None
                config.last_failure_is_json = None

            config.save()
        except MessagingServiceConfig.DoesNotExist:
            # Config was deleted while task was running
            pass


def _store_success_info(service_config_id, settings_used):
    """Clear failure information on successful operation"""
    from alerts.models import MessagingServiceConfig

    with immediate_atomic(only_if_needed=True):
        try:
            config = MessagingServiceConfig.objects.get(id=service_config_id)
            # Ignore results from settings that changed while the message was being sent.
            if json.loads(config.config) != settings_used:
                return
            config.clear_failure_status()
            config.save()
        except MessagingServiceConfig.DoesNotExist:
            # Config was deleted while task was running
            pass


@shared_task
def custom_backend_send_test_message(project_name, display_name, service_config_id):
    config = load_service_config(service_config_id)
    if config is None:
        return  # the service was removed after this task was queued
    webhook_url = config["webhook_url"]

    data = {
        "id": "497f6eca-6276-4993-bfeb-53cbbbba6f08",
        "friendly_id": "TEST-1",
        "project": 1,
        "digest_order": 1,
        "first_seen": "2024-01-10T08:15:00Z",
        "last_seen": "2024-01-15T10:30:00Z",
        "digested_event_count": 15,
        "stored_event_count": 15,
        "calculated_type": "ValueError",
        "calculated_value": "invalid literal for int()",
        "transaction": "/api/users/login",
        "is_resolved": False,
        "is_resolved_unconditionally": False,
        "is_resolved_by_next_release": False,
        "fixed_at": [],
        "events_at": [],
        "is_muted": False,
        "unmute_after": None,
        "unmute_on_volume_based_conditions": [],
        "title": "ValueError: invalid literal for int()",
        "project_name": project_name,
        "url": "https://bugsink.example.com/issues/497f6eca-6276-4993-bfeb-53cbbbba6f08/",
        "alert_reason": "TEST",
    }

    try:
        result = CustomBackend.safe_post(
            webhook_url,
            data=json.dumps(data),
            headers={"Content-Type": "application/json"},
        )

        result.raise_for_status()

        _store_success_info(service_config_id, config)
    except requests.RequestException as e:
        response = getattr(e, "response", None)
        _store_failure_info(service_config_id, config, e, response)

    except Exception as e:
        _store_failure_info(service_config_id, config, e)


@shared_task
def custom_backend_send_alert(
    issue_id, state_description, alert_article, alert_reason, service_config_id, unmute_reason=None
):
    config = load_service_config(service_config_id)
    if config is None:
        return  # the service was removed after this task was queued
    webhook_url = config["webhook_url"]

    issue = Issue.objects.get(id=issue_id)

    # Deliberately mirror the canonical issue API; a test keeps the test-message fields aligned with this payload.
    data = dict(IssueSerializer(issue).data)

    # Add additional convenience fields
    data["title"] = issue.title()
    data["project_name"] = issue.project.name
    data["url"] = get_settings().BASE_URL + issue.get_absolute_url()
    data["alert_reason"] = alert_reason

    if unmute_reason:
        data["unmute_reason"] = unmute_reason

    try:
        result = CustomBackend.safe_post(
            webhook_url,
            data=json.dumps(data),
            headers={"Content-Type": "application/json"},
        )

        result.raise_for_status()

        _store_success_info(service_config_id, config)
    except requests.RequestException as e:
        response = getattr(e, "response", None)
        _store_failure_info(service_config_id, config, e, response)

    except Exception as e:
        _store_failure_info(service_config_id, config, e)


class CustomBackend(BaseWebhookBackend):
    def __init__(self, service_config):
        self.service_config = service_config

    @classmethod
    def get_form_class(cls):
        return CustomBackendForm

    def send_test_message(self):
        custom_backend_send_test_message.delay(
            self.service_config.project.name,
            self.service_config.display_name,
            self.service_config.id,
        )

    def send_alert(self, issue_id, state_description, alert_article, alert_reason, **kwargs):
        custom_backend_send_alert.delay(
            issue_id,
            state_description,
            alert_article,
            alert_reason,
            self.service_config.id,
            **kwargs,
        )
