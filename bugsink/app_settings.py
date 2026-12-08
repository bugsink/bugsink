# approach as in snappea/settings.py
# alternative would be: just put "everything" in the big settings.py (or some mix-using-imports version of that).
# but for now I like the idea of keeping the bugsink-as-an-app stuff separate from the regular Django/db/global stuff.
import os
from contextlib import contextmanager

from django.conf import settings
from bugsink.utils import assert_


_KIBIBYTE = 1024
_MEBIBYTE = 1024 * _KIBIBYTE
_GIBIBYTE = 1024 * _MEBIBYTE


# CB means "create by"
CB_ANYBODY = "CB_ANYBODY"
CB_MEMBERS = "CB_MEMBERS"
CB_ADMINS = "CB_ADMINS"
CB_NOBODY = "CB_NOBODY"


_PORT = os.environ.get("PORT", "8000")


DEFAULTS = {
    "BASE_URL": f"http://localhost:{_PORT}",  # no trailing slash
    "UPLOAD_BASE_URL": None,  # defaults to BASE_URL; override when upload clients need a different address
    "SITE_TITLE": "Bugsink",  # you can customize this as e.g. "My Bugsink" or "Bugsink for My Company"
    "TRACE_URL_TEMPLATE": None,  # e.g. "https://jaeger.example.com/trace/{trace_id}"; links events to their trace

    # Users, teams, projects
    # if True, there is only one user, and all projects are owned by that user; this is somewhat implied by
    # USER_REGISTRATION: CB_NOBODY, but I'd rather be even more explicit than that. e.g. SINGLE_USER obviously implies
    # that project members are not a thing, but USER_REGISTRATION: CB_NOBODY might still mean "you can create users in
    # the DB/AD/whatever, which could then be added to projects".
    "SINGLE_USER": False,

    "USER_REGISTRATION": CB_MEMBERS,  # who can register new users. default: members, i.e. any user can invite others
    "USER_REGISTRATION_VERIFY_EMAIL": True,
    "USER_REGISTRATION_VERIFY_EMAIL_EXPIRY": 3 * 24 * 60 * 60,  # 3 days

    # if True, there is only one team, and all projects are in that team
    "SINGLE_TEAM": False,
    "TEAM_CREATION": CB_MEMBERS,  # who can create new teams. default: members, which means "any member of the site"

    # System inner workings:
    "VALIDATE_ON_DIGEST": "none",  # other legal values are "warn" and "strict"
    "KEEP_ENVELOPES": 0,  # set to a number to store that many; 0 means "store none". This is for debugging.
    "API_LOG_UNIMPLEMENTED_CALLS": False,  # if True, log unimplemented API calls; see #153
    "KEEP_ARTIFACT_BUNDLES": False,  # if True, artifact bundles are kept in the database on-upload (for debugging)

    # MAX* below mirror the (current) values for the Sentry Relay
    "MAX_EVENT_SIZE": _MEBIBYTE,
    "MAX_ATTACHMENT_SIZE": 100 * _MEBIBYTE,
    "MAX_EVENT_COMPRESSED_SIZE": 200 * _KIBIBYTE,  # Note: this only applies to the deprecated "store" endpoint.
    "MAX_ENVELOPE_SIZE": 100 * _MEBIBYTE,
    "MAX_ENVELOPE_COMPRESSED_SIZE": 20 * _MEBIBYTE,
    "MAX_FILE_SIZE": 2 * _GIBIBYTE,

    # CSP violation reports are tiny by design. The spec doesn't pin a number, but real-world reports are <2KiB; we cap
    # at 64KiB to leave headroom for unusual policies/URIs while still rejecting anything that looks like abuse.
    "MAX_CSP_REPORT_SIZE": 64 * _KIBIBYTE,

    # Bugsink-specific limits:
    # The default values are 1_000, 5_000, 1M respectively; which corresponds to ~6%, ~2.7%, .8% of the total capacity
    # of 50/s (ingestion) on low-grade hardware that I measured.
    "MAX_EVENTS_PER_PROJECT_PER_5_MINUTES": 1_000,
    "MAX_EVENTS_PER_PROJECT_PER_HOUR": 5_000,
    "MAX_EVENTS_PER_PROJECT_PER_MONTH": 1_000_000,

    "MAX_EVENTS_PER_5_MINUTES": 1_000,
    "MAX_EVENTS_PER_HOUR": 5_000,
    "MAX_EVENTS_PER_MONTH": 1_000_000,

    # Sending more than 1 email per minute sustained is self-spam territory, and should require explicit configuration.
    # Extra benefit of this default: it avoids hogging Snappea workers accidentally.
    "MAX_EMAILS_PER_HOUR": 60,
    "MAX_EMAILS_PER_MONTH": None,  # None means "no limit"; for non-None values, the quota is per calendar month

    "MAX_RETENTION_PER_PROJECT_EVENT_COUNT": None,  # None means "no limit"
    "MAX_RETENTION_EVENT_COUNT": None,  # None means "no limit"
    "MAX_EVENT_AGE_DAYS": None,  # None means "disabled"
    "MAX_STORED_FILE_COUNT": None,  # None means "no max"
    "MAX_STORED_FILE_BYTES": None,  # None means "no max"

    # Max decompressed size of a single source file in a source bundle.
    "MAX_SOURCE_CONTEXT_FILE_SIZE": 10 * _MEBIBYTE,

    # I don't think Sentry specifies this one, but we do: given the spec 8KiB should be enough by an order of magnitude.
    "MAX_HEADER_SIZE": 8 * _KIBIBYTE,

    # Cap on the number of tags stored per event. Without it, a single event with very many tags becomes ~4x that
    # many row-writes inside the (single-writer) digest transaction. 100 is well above any realistic event.
    "MAX_EVENT_TAGS": 100,

    # Locations of files & directories:
    # no_bandit_expl: the usage of this path (via get_filename_for_event_id) is protected with `b108_makedirs`
    "INGEST_STORE_BASE_DIR": "/tmp/bugsink/ingestion",  # nosec
    "EVENT_STORAGES": {},
    "OBJECT_STORAGES": {},

    # Security:
    "MINIMIZE_INFORMATION_EXPOSURE": False,
    "PHONEHOME": True,
    # Webhook outbound policy:
    # * open            : allow by default unless denied
    # * allowlist_only  : deny by default unless allow-matched
    "ALERTS_WEBHOOK_OUTBOUND_MODE": "open",
    "ALERTS_WEBHOOK_ALLOW_LIST": [],
    "ALERTS_WEBHOOK_DENY_LIST": [],
    "ALERTS_WEBHOOK_DENY_NON_GLOBAL": True,

    # Feature flags:
    "FEATURE_BROTLI": True,

    # Private/undocumented extension API:
    "EXTRA_URLCONF_MODULES": [],
    "SYSTEM_WARNING_PROVIDERS": [],
    # Called with (now, usage, (period_name, nr_of_periods, quota_limit))
    "INSTALLATION_QUOTA_CHECK_HOOK": None,
}


class AttrLikeDict(dict):
    def __hasattr__(self, item):
        return item in self

    def __getattr__(self, item):
        # attribute errors are to be understood at the call site; as they are for regular object's missing attributes.
        __tracebackhide__ = True

        try:
            return self[item]
        except KeyError:
            # "from None": this is so directly caused by the KeyError that cause and effect are the same and cause must
            # be hidden.
            raise AttributeError(item) from None


_settings = None


def _sanitize(settings):
    """ 'sanitize' the settings, i.e. fixes common mistakes in the settings. """

    if settings["BASE_URL"].endswith("/"):
        settings["BASE_URL"] = settings["BASE_URL"][:-1]

    if settings["UPLOAD_BASE_URL"] and settings["UPLOAD_BASE_URL"].endswith("/"):
        settings["UPLOAD_BASE_URL"] = settings["UPLOAD_BASE_URL"][:-1]

    if settings["SINGLE_USER"]:
        # this is implemented as a "hard imply". Pro: 'it just works' even when configurations are half-baked; con: may
        # be confusing if you run into the "I thought I set that like so" case. On balance: I'd rather "just fix it"
        # than raise some warning/error and have people deal with that.
        settings["SINGLE_TEAM"] = True
        settings["USER_REGISTRATION"] = CB_NOBODY
        settings["TEAM_CREATION"] = CB_NOBODY

    settings["ALERTS_WEBHOOK_OUTBOUND_MODE"] = settings["ALERTS_WEBHOOK_OUTBOUND_MODE"].lower()
    assert_(
        settings["ALERTS_WEBHOOK_OUTBOUND_MODE"] in ["open", "allowlist_only"],
        "ALERTS_WEBHOOK_OUTBOUND_MODE must be one of: open, allowlist_only"
    )

    assert_(
        not settings["TRACE_URL_TEMPLATE"] or "{trace_id}" in settings["TRACE_URL_TEMPLATE"],
        "TRACE_URL_TEMPLATE must contain {trace_id}"
    )


def get_settings():
    global _settings
    if _settings is None:
        _settings = AttrLikeDict()
        _settings.update(DEFAULTS)
        _settings.update(getattr(settings, "BUGSINK", {}))

        _sanitize(_settings)

    return _settings


@contextmanager
def override_settings(**new_settings):
    global _settings
    old_settings = _settings
    _settings = AttrLikeDict()
    _settings.update(old_settings)
    for k in new_settings:
        assert_(k in old_settings, "Unknown setting (likely error in tests): %s" % k)
    _settings.update(new_settings)
    _sanitize(_settings)
    try:
        yield
    finally:
        _settings = old_settings
