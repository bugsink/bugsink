import json
import requests
from django.utils import timezone

from django import forms
from django.template.defaultfilters import truncatechars

from snappea.decorators import shared_task
from bugsink.app_settings import get_settings
from bugsink.transaction import immediate_atomic

from issues.models import Issue
from .base import BaseWebhookBackend, load_service_config
from .webhook_security import validate_webhook_url


class GoogleChatConfigForm(forms.Form):
    webhook_url = forms.URLField(required=True, assume_scheme="https")

    def __init__(self, *args, **kwargs):
        config = kwargs.pop("config", None)
        super().__init__(*args, **kwargs)
        if config:
            self.fields["webhook_url"].initial = config.get("webhook_url", "")

    def get_config(self):
        return {"webhook_url": self.cleaned_data.get("webhook_url")}

    def clean_webhook_url(self):
        webhook_url = self.cleaned_data["webhook_url"]
        try:
            validate_webhook_url(webhook_url)
        except ValueError as e:
            raise forms.ValidationError(str(e)) from e
        return webhook_url


def _safe_markdown(text):
    for character in "\\*_~`<>":
        text = text.replace(character, "\\" + character)
    return text


def _store_failure_info(service_config_id, settings_used, exception, response=None):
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
            if response is not None:
                config.last_failure_status_code = response.status_code
                config.last_failure_response_text = response.text[:2000]
                try:
                    json.loads(response.text)
                    config.last_failure_is_json = True
                except (json.JSONDecodeError, ValueError):
                    config.last_failure_is_json = False
            else:
                config.last_failure_status_code = None
                config.last_failure_response_text = None
                config.last_failure_is_json = None
            config.save()
        except MessagingServiceConfig.DoesNotExist:
            pass


def _store_success_info(service_config_id, settings_used):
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
            pass


def _post_text(webhook_url, text, service_config_id, settings_used):
    try:
        result = GoogleChatBackend.safe_post(
            webhook_url,
            data=json.dumps({"text": text}),
            headers={"Content-Type": "application/json"},
        )
        result.raise_for_status()
        _store_success_info(service_config_id, settings_used)
    except requests.RequestException as e:
        _store_failure_info(service_config_id, settings_used, e, getattr(e, "response", None))
    except Exception as e:
        _store_failure_info(service_config_id, settings_used, e)


@shared_task
def google_chat_backend_send_test_message(project_name, display_name, service_config_id):
    config = load_service_config(service_config_id)
    if config is None:
        return  # the service was removed after this task was queued
    webhook_url = config["webhook_url"]

    _post_text(
        webhook_url,
        (
            f"*TEST issue*\n"
            f"Test message by Bugsink to test the webhook setup.\n"
            f"• *Project*: {_safe_markdown(project_name)}\n"
            f"• *Message Backend*: {_safe_markdown(display_name)}"
        ),
        service_config_id,
        config,
    )


@shared_task
def google_chat_backend_send_alert(
        issue_id, state_description, alert_article, alert_reason, service_config_id, unmute_reason=None):
    config = load_service_config(service_config_id)
    if config is None:
        return  # the service was removed after this task was queued
    webhook_url = config["webhook_url"]

    issue = Issue.objects.get(id=issue_id)
    issue_url = get_settings().BASE_URL + issue.get_absolute_url()
    text = (
        f"*{_safe_markdown(truncatechars(issue.title(), 256))}*\n"
        f"{alert_reason} issue\n"
        f"• *Project*: {_safe_markdown(issue.project.name)}\n"
        f"<{issue_url}|view on Bugsink>"
    )
    if unmute_reason:
        text += f"\n*Unmute Reason*: {_safe_markdown(unmute_reason)}"
    _post_text(webhook_url, text, service_config_id, config)


class GoogleChatBackend(BaseWebhookBackend):
    def __init__(self, service_config):
        self.service_config = service_config

    @classmethod
    def get_form_class(cls):
        return GoogleChatConfigForm

    def send_test_message(self):
        google_chat_backend_send_test_message.delay(
            self.service_config.project.name,
            self.service_config.display_name,
            self.service_config.id,
        )

    def send_alert(self, issue_id, state_description, alert_article, alert_reason, **kwargs):
        google_chat_backend_send_alert.delay(
            issue_id,
            state_description,
            alert_article,
            alert_reason,
            self.service_config.id,
            **kwargs,
        )
