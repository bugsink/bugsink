"""Builds the "create issue in external tracker" link for an Issue.

The URL template is a per-project setting (Project.issue_tracker_url_template) in the style of
https://github.com/myorg/myrepo/issues/new?title={title}&body={issue_url}
The link opens in the browser of the user who clicks it (no server-to-server call, no auth here); the
actual URL is built on click via the issue_tracker_redirect view, so issue-page rendering stays cheap.
"""
import urllib.parse

from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from bugsink.app_settings import get_settings

URL_TEMPLATE_PLACEHOLDERS = ("title", "project", "friendly_id", "issue_url", "stacktrace")

MAX_TITLE_LENGTH = 200  # chars, applied before URL-encoding
# applied to the URL-encoded stacktrace: URIs beyond ~8K are commonly rejected by proxies and trackers
MAX_STACKTRACE_LENGTH = 3500


def validate_issue_tracker_url_template(template):
    """Field-level validator (runs for both the settings form and the API)."""
    if not template:
        return

    if not template.startswith(("http://", "https://")):
        raise ValidationError(_("Must be an http(s) URL."))

    try:
        template.format(**{name: "" for name in URL_TEMPLATE_PLACEHOLDERS})
    except (KeyError, IndexError, ValueError):
        raise ValidationError(
            _("Invalid template; available placeholders: %(placeholders)s."),
            params={"placeholders": ", ".join(URL_TEMPLATE_PLACEHOLDERS)},
        ) from None


def template_values(issue):
    """The raw (unquoted) values available as placeholders in the URL template."""
    from events.markdown_stacktrace import render_stacktrace_md  # avoid circular import (projects.models)

    last_event = issue.event_set.order_by("-digest_order").first()
    return {
        "title": issue.title()[:MAX_TITLE_LENGTH],
        "project": issue.project.name,
        "friendly_id": issue.friendly_id(),
        "issue_url": get_settings().BASE_URL + issue.get_absolute_url(),
        "stacktrace": (
            render_stacktrace_md(last_event, in_app_only=False, include_locals=False)
            if last_event else ""),
    }


def build_issue_tracker_url(issue):
    """The external-tracker URL for this issue, or "" when the project has no template set."""
    template = issue.project.issue_tracker_url_template
    if not template:
        return ""

    quoted = {key: urllib.parse.quote(value) for key, value in template_values(issue).items()}
    quoted["stacktrace"] = _truncate_quoted(quoted["stacktrace"], MAX_STACKTRACE_LENGTH)
    return template.format(**quoted)


def _truncate_quoted(value, max_length):
    if len(value) <= max_length:
        return value

    value = value[:max_length]
    # don't cut in the middle of a %-escape (after quote(), every "%" starts an escape; only the
    # final one can be cut into, so a single check suffices)
    last_escape = value.rfind("%")
    if last_escape != -1 and len(value) - last_escape < 3:
        value = value[:last_escape]
    return value
