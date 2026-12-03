import sys
from collections import namedtuple

from django import apps
from django.http import HttpResponseServerError, HttpResponseBadRequest, HttpResponseRedirect
from django.template import TemplateDoesNotExist, loader
from django.views.decorators.csrf import requires_csrf_token
from django.views.defaults import (
    ERROR_500_TEMPLATE_NAME, ERROR_PAGE_TEMPLATE, ERROR_400_TEMPLATE_NAME, ERROR_403_TEMPLATE_NAME,
    ERROR_404_TEMPLATE_NAME
)
from django.shortcuts import redirect
from django.conf import settings
from django.db.utils import OperationalError

from django.template.defaultfilters import filesizeformat
from django.views.decorators.http import require_GET, require_POST
from django.views.decorators.cache import cache_control
from django.views.defaults import permission_denied as django_permission_denied, page_not_found as django_page_not_found
from django.http import FileResponse, HttpRequest, HttpResponse
from django.contrib.auth.decorators import user_passes_test
from django.shortcuts import render
from django.views import debug

from snappea.settings import get_settings as get_snappea_settings

from bugsink.query_checks import ignore_n_plus_one
from bugsink.version import __version__
from bugsink.decorators import login_exempt
from bugsink.app_settings import get_settings as get_bugsink_settings
from bugsink.decorators import atomic_for_request_method
from bugsink.transaction import durable_atomic
from bugsink.timed_sqlite_backend.base import different_runtime_limit
from bugsink.utils import is_safe_next_url

from phonehome.utils import phone_home
from phonehome.models import Installation, RemoteMessage

from ingest.views import BaseIngestAPIView
from bsmain.models import CachedModelCount
from bsmain.tasks import count_model


AnnotatedCount = namedtuple("AnnotatedCount", ["count", "timestamp"])


def cors_for_api_view(view):
    def inner(request, *args, **kwargs):
        response = view(request, *args, **kwargs)
        if request.path.startswith("/api/"):
            return BaseIngestAPIView._set_cors_headers(response)
        return response
    return inner


# The below lines monkey-patch the debug views to add CORS headers for API views in DEBUG=True mode; a small convenience
# to not get distracted by CORS errors in the browser console when there's a bug in the API view. Though I generally
# avoid monkey-patching, this will only affect me (DEBUG=True) so it should be OK.
debug.technical_404_response = cors_for_api_view(debug.technical_404_response)
debug.technical_500_response = cors_for_api_view(debug.technical_500_response)


def _exception_for_error_page(exception):
    if get_bugsink_settings().MINIMIZE_INFORMATION_EXPOSURE:
        return Exception("")
    return exception


@phone_home
@durable_atomic()
def home(request):
    accepted_projects = request.user.project_set.filter(projectmembership__accepted=True).distinct()
    if accepted_projects.count() == 1:
        # if the user has exactly one project, we redirect them to that project
        project = accepted_projects.get()
        return redirect("issue_list_open", project_pk=project.id)

    if request.user.project_set.all().distinct().count() > 0:
        # note: no filter on projectmembership__accepted=True here; if there is _any_ project, we show the project list
        return redirect("project_list")

    if get_bugsink_settings().SINGLE_TEAM:
        # in single-team mode, there's is no (meaningful) team list. We redirect to the (empty) project list instead
        return redirect("project_list")

    # final fallback: show the team list.
    # (the assumption is: if there are no projects, the team-list is the most useful page to show, because if there are
    # no teams, this is where you can create one, and if there are teams, this is where you can select one)
    return redirect("team_list")


@login_exempt
def health_check_ready(request):
    """
    A simple health check that returns 200 if the server is up and running. To be used in containerized environments
    in a way that 'makes sense to you', e.g. as a readiness probe in Kubernetes.

    What this "proves" is that the application server is up and accepting requests.

    By design, this health check does not check the database connection; we only make a statement about _our own
    health_; this is to avoid killing the app-server if the database is down.
    """
    return HttpResponse("OK", content_type="text/plain")


@login_exempt
def trigger_error(request):
    raise Exception("Exception triggered on purpose to debug error handling")


@require_GET
@cache_control(max_age=60 * 60 * 24, immutable=True, public=True)
@login_exempt
def favicon(request: HttpRequest) -> HttpResponse:
    file = (settings.BASE_DIR / "static" / "favicon.ico").open("rb")
    return FileResponse(file)


@user_passes_test(lambda u: u.is_superuser)
def settings_view(request):
    if get_bugsink_settings().MINIMIZE_INFORMATION_EXPOSURE:
        raise PermissionError("This view is disabled because MINIMIZE_INFORMATION_EXPOSURE=True")

    def get_setting(settings, key):
        value = getattr(settings, key, None)
        if key in ["EMAIL_HOST_PASSWORD", "EMAIL_HOST_USER"]:
            return "********" if value else ""
        return value

    def round_values(settings):
        def maybe_round(v):
            if isinstance(v, int) and v > 0 and v % 1024 == 0:
                return "%s (%s)" % (v, filesizeformat(v))
            return v
        return {k: maybe_round(v) for k, v in settings.items()}

    misc_settings = {
        k: get_setting(settings, k) for k in (
            "ALLOWED_HOSTS",
            "SECURE_PROXY_SSL_HEADER",
            "USE_X_REAL_IP",
            "USE_X_FORWARDED_FOR",
            "X_FORWARDED_FOR_PROXY_COUNT",
            "TIME_ZONE",
            "EMAIL_HOST",
            "EMAIL_HOST_USER",
            "EMAIL_HOST_PASSWORD",
            "EMAIL_PORT",
            "EMAIL_USE_TLS",
            "EMAIL_USE_SSL",
            "EMAIL_BACKEND",
            "DEFAULT_FROM_EMAIL",
        )
    }

    return render(request, "bugsink/settings.html", {
        "bugsink_settings": round_values(get_bugsink_settings()),
        "snappea_settings": get_snappea_settings(),
        "misc_settings": misc_settings,
        "version": __version__,
    })


@user_passes_test(lambda u: u.is_superuser)
@atomic_for_request_method  # get a consistent view (barring cached, which are marked as such)
def counts(request):
    # See also: modelcounts management command.
    interesting_apps = [
        # "admin",
        # "auth",
        "bsmain",
        # "contenttypes",
        "events",
        "files",
        "ingest",
        "issues",
        # "phonehome",
        "projects",
        "releases",
        # "sessions",
        "snappea",
        "tags",
        "teams",
        "users",
    ]

    counts = {}

    # when you have some 7 - 10 models (tag-related, events, issues) that can have many instances, spending max .3 on
    # each before giving up would seem reasonable to stay below th 5s limit; the rest is via the caches anyway.
    for app_label in interesting_apps:
        # NOTE: the limit_runtime approach here doesn't actually work, presumably because the VM-instruction-based
        # approach doesn't work for COUNT queries. See https://sqlite.org/forum/forumpost/fa65709226a6a263
        # maybe we can swap out sqlite3 for APSW, see https://sqlite.org/forum/forumpost/3e59895b85ddfa10
        with different_runtime_limit(0.3, using="snappea" if app_label == "snappea" else "default"):
            counts[app_label] = {}
            app_config = apps.apps.get_app_config(app_label)
            for model in app_config.get_models():
                if model.__name__ == "CachedModelCount":
                    continue  # skip the CachedModelCount model itself

                try:
                    counts[app_label][model.__name__] = AnnotatedCount(model.objects.count(), None)
                except OperationalError as e:
                    if e.args[0] != "interrupted":
                        raise

                    # too many to quickly count; schedule a recount, and display any we might have.
                    count_model.delay(app_label, model.__name__)

                    try:
                        # This diagnostic falls back to one cached count per table when counting times out.
                        with ignore_n_plus_one():
                            cached = CachedModelCount.objects.get(app_label=app_label, model_name=model.__name__)
                        counts[app_label][model.__name__] = AnnotatedCount(cached.count, cached.last_updated)
                    except CachedModelCount.DoesNotExist:
                        counts[app_label][model.__name__] = AnnotatedCount("too many; count scheduled in snappea", None)

    return render(request, "bugsink/counts.html", {
        "counts": counts,
    })


@user_passes_test(lambda u: u.is_superuser)
@require_POST
@atomic_for_request_method
def silence_email_system_warning(request):
    installation = Installation.objects.get()
    installation.silence_email_system_warning = True
    installation.save()

    next_url = request.POST.get("next", "/")
    if not is_safe_next_url(next_url, request):
        next_url = "/"
    return HttpResponseRedirect(next_url)


@user_passes_test(lambda u: u.is_superuser)
@require_POST
@atomic_for_request_method
def silence_remote_message(request, message_id):
    RemoteMessage.objects.filter(key=message_id).update(silenced=True)

    next_url = request.POST.get("next", "/")
    if not is_safe_next_url(next_url, request):
        next_url = "/"
    return HttpResponseRedirect(next_url)


@requires_csrf_token
@cors_for_api_view
def bad_request(request, exception, template_name=ERROR_400_TEMPLATE_NAME):
    # verbatim copy of Django's default bad_request view, but with "exception" in the context
    # (unless MINIMIZE_INFORMATION_EXPOSURE is enabled).
    if request.path.startswith("/api/"):
        template_name = "4xx_5xx_api.txt"

    try:
        template = loader.get_template(template_name)
    except TemplateDoesNotExist:
        if template_name != ERROR_400_TEMPLATE_NAME:
            # Reraise if it's a missing custom template.
            raise
        return HttpResponseBadRequest(
            ERROR_PAGE_TEMPLATE % {"title": "Bad Request (400)", "details": ""},
        )

    return HttpResponseBadRequest(template.render({"exception": _exception_for_error_page(exception)}))


@requires_csrf_token
@cors_for_api_view
def server_error(request, template_name=ERROR_500_TEMPLATE_NAME):
    # verbatim copy of Django's default server_error view, but with "exception" in the context
    # (unless MINIMIZE_INFORMATION_EXPOSURE is enabled).
    _, exception, _ = sys.exc_info()

    if request.path.startswith("/api/"):
        template_name = "4xx_5xx_api.txt"

    try:
        template = loader.get_template(template_name)
    except TemplateDoesNotExist:
        if template_name != ERROR_500_TEMPLATE_NAME:
            # Reraise if it's a missing custom template.
            raise
        return HttpResponseServerError(
            ERROR_PAGE_TEMPLATE % {"title": "Server Error (500)", "details": ""},
        )

    return HttpResponseServerError(template.render({"exception": _exception_for_error_page(exception)}))


@requires_csrf_token
@cors_for_api_view
def permission_denied(request, exception, template_name=ERROR_403_TEMPLATE_NAME):
    # (this remark applies 4 times, for 400, 403, 404 and 500):
    # the check for /api/ is a UX improvement such that we get slightly easier-to-read errors on screen in our own
    # debugging tools. we don't
    # * try to be smart about a text/json distinction (based on e.g. request content-type)
    # * try to give a correct content-type on-response
    if request.path.startswith("/api/"):
        template_name = "4xx_5xx_api.txt"
    return django_permission_denied(request, _exception_for_error_page(exception), template_name)


@requires_csrf_token
@cors_for_api_view
def page_not_found(request, exception, template_name=ERROR_404_TEMPLATE_NAME):
    if request.path.startswith("/api/"):
        template_name = "4xx_5xx_api.txt"
    return django_page_not_found(request, _exception_for_error_page(exception), template_name)
