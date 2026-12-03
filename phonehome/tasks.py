import platform
import logging
import requests
import json
from urllib.parse import urlsplit
from semver import Version

from django.conf import settings
from django.utils import timezone
from django.contrib.auth import get_user_model
from django.db import connection

from bugsink.transaction import durable_atomic, immediate_atomic, assert_outside_immediate_atomic
from bugsink.version import __version__
from bugsink.app_settings import get_settings
from bugsink.query_checks import ignore_query_checks

from snappea.decorators import shared_task
from snappea.settings import get_settings as get_snappea_settings

from projects.models import Project
from teams.models import Team

from .models import Installation, OutboundMessage, RemoteMessage, RemoteMessagePart


logger = logging.getLogger("bugsink.phonehome")


User = get_user_model()



@shared_task
def send_if_due():
    from .utils import phone_home_is_due

    # considered: not sending if DEBUG=True. But why? Expectation is: I'm the sole user of that setting. Better send
    # also, to keep symmetry, and indirectly check whether my own phone-home still works.
    if not get_settings().PHONEHOME:
        return

    with durable_atomic():
        if not phone_home_is_due():
            return

    with immediate_atomic():
        if not phone_home_is_due():
            return

        # TODO: clean up old messages (perhaps older than 1 week)

        message = OutboundMessage.objects.create(
            # attempted_at is auto_now_add; will be filled in automatically
            message=json.dumps(_make_message_body()),
        )

    response = _send_message(message)
    if response is None:
        return

    try:
        remote_messages = _validate_remote_messages(response.json())
    except (KeyError, TypeError, ValueError) as e:
        logger.exception("Invalid phonehome response: %s", e)
        remote_messages = None

    with immediate_atomic():
        # a fresh transaction avoids hogging the DB while doing network I/O
        if remote_messages is not None:
            RemoteMessage.objects.update(active=False)
            # We control these notices, fetched at most hourly; a huge list would be a self-DoS.
            with ignore_query_checks():
                for position, remote_message in enumerate(remote_messages):
                    stored_message, _ = RemoteMessage.objects.update_or_create(
                        key=remote_message["id"],
                        defaults={
                            "applies_until_version": remote_message["applies_until_version"],
                            "position": position,
                            "active": True,
                        },
                    )
                    stored_message.parts.all().delete()
                    RemoteMessagePart.objects.bulk_create([
                        RemoteMessagePart(
                            message=stored_message,
                            position=part_position,
                            text=part["text"],
                            url=part.get("url", ""),
                        )
                        for part_position, part in enumerate(remote_message["parts"])
                    ])

        message.sent_at = timezone.now()
        message.save()


def _make_message_body():
    database_vendor = connection.vendor
    if database_vendor == "mysql":
        if connection.mysql_is_mariadb:
            database_vendor = "mariadb"

    return {
        "installation_id": str(Installation.objects.get().id),
        "version": __version__,
        "python_version": platform.python_version(),

        "settings": {
            # Settings that tell us "who you are", and are relevant in the context of licensing.
            "BASE_URL": str(get_settings().BASE_URL),
            "SITE_TITLE": get_settings().SITE_TITLE,
            "DEFAULT_FROM_EMAIL": settings.DEFAULT_FROM_EMAIL,

            # Settings that tell us a bit about how Bugsink is actually deployed. Useful for support.
            "SINGLE_USER": get_settings().SINGLE_USER,
            "SINGLE_TEAM": get_settings().SINGLE_TEAM,
            "EMAIL_BACKEND": settings.EMAIL_BACKEND,
            "TASK_ALWAYS_EAGER": get_snappea_settings().TASK_ALWAYS_EAGER,
            "IS_DOCKER": settings.IS_DOCKER,
            "DATABASE_ENGINE": settings.DATABASES["default"]["ENGINE"],
        },

        # non-settings that tell us a bit about the environment
        "runtime": {
            "database_vendor": database_vendor,
            "database_version": connection.get_database_version(),
            "machine": platform.machine(),
        },

        "usage": {
            "user_count": User.objects.count(),
            "active_user_count": User.objects.filter(is_active=True).count(),
            "project_count": Project.objects.count(),
            "team_count": Team.objects.count(),

            # event-counts [per some interval (e.g. 24 hours)] is a possible future enhancement. We've already seen that
            # such counts are expensive though, but if _make_message_body() is pulled out of the immediate_atomic()
            # block (which is OK, since there is no need for some kind of 'transactional consistency' to register this
            # simple metadata fact), then it might be OK to add some more expensive queries here.
        },
    }


def _send_message(message):
    assert_outside_immediate_atomic()

    url = "https://www.bugsink.com/phonehome/v1/"

    def post(timeout):
        response = requests.post(url, json=json.loads(message.message), timeout=timeout)
        response.raise_for_status()
        return response

    if get_snappea_settings().TASK_ALWAYS_EAGER:
        # Doing a switch on "am I running this in snappea or not" so deep in the code somehow feels wrong, but "if it
        # looks stupid but works, it ain't stupid" I guess. The point is: when doing http requests inline I want them to
        # be fast enough not to bother your flow and never fail loudly; in the async case you have a bit more time, and
        # failing loudly (which will be picked up, or not, in the usual ways) is actually a feature.

        try:
            # 1s max wait time each hour is deemed "OK"; (counterpoint: also would be on your _first_ visit)
            return post(timeout=1)
        except requests.RequestException as e:
            # This is a "soft" failure; we don't want to raise an exception, but we do want to log it.
            logger.exception("Failed to send phonehome message: %s", e)
            return None

    else:
        return post(timeout=5)


def _validate_remote_messages(response):
    remote_messages = response["messages"]
    for message in remote_messages:
        message["id"]
        if message["applies_until_version"]:
            Version.parse(message["applies_until_version"])

        for part in message["parts"]:
            part["text"]
            if "url" in part:
                url = part["url"]
                parsed_url = urlsplit(url) if isinstance(url, str) else None
                if parsed_url is None or parsed_url.scheme != "https" or not parsed_url.netloc:
                    raise ValueError("Invalid phonehome message URL")

    return remote_messages
