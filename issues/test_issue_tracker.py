import urllib.parse

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import SimpleTestCase
from django.urls import reverse

from bugsink.app_settings import get_settings
from bugsink.test_utils import TransactionTestCase25251 as TransactionTestCase
from events.factories import create_event
from events.markdown_stacktrace import render_stacktrace_md
from projects.forms import ProjectForm
from projects.models import Project, ProjectMembership
from rest_framework.test import APIClient

from bsmain.models import AuthToken
from teams.models import Team

from .factories import denormalized_issue_fields
from .issue_tracker import (
    MAX_STACKTRACE_LENGTH, _truncate_quoted, build_issue_tracker_url, validate_issue_tracker_url_template)
from .models import Issue


def _create_issue_with_event(project, event_data=None, digest_order=1):
    event = create_event(project=project, event_data=event_data)
    issue = event.issue
    issue.calculated_type = "ValueError"
    issue.calculated_value = "invalid value & <stuff>"
    issue.digest_order = digest_order
    issue.save()
    return issue


class TruncateQuotedTestCase(SimpleTestCase):
    def test_no_truncation_below_max(self):
        self.assertEqual("abc", _truncate_quoted("abc", 10))

    def test_truncated_to_max(self):
        self.assertEqual(10, len(_truncate_quoted("a" * 100, 10)))

    def test_no_partial_escape_left_behind(self):
        # "a%20b%20c%20d" cut to 7 chars would end in "%2"; the partial escape is dropped instead
        self.assertEqual("a%20b", _truncate_quoted("a%20b%20c%20d", 7))

    def test_escape_right_at_the_boundary_is_kept(self):
        self.assertEqual("ab%20", _truncate_quoted("ab%20cd", 5))


class ValidateIssueTrackerUrlTemplateTestCase(SimpleTestCase):
    def test_valid_template_passes(self):
        validate_issue_tracker_url_template("https://tracker.example/new?title={title}&body={stacktrace}")

    def test_empty_template_passes(self):
        validate_issue_tracker_url_template("")

    def test_non_http_scheme_is_rejected(self):
        with self.assertRaises(ValidationError):
            validate_issue_tracker_url_template("ftp://tracker.example/new")

    def test_unknown_placeholder_is_rejected(self):
        with self.assertRaises(ValidationError):
            validate_issue_tracker_url_template("https://tracker.example/new?x={nope}")

    def test_unclosed_placeholder_is_rejected(self):
        with self.assertRaises(ValidationError):
            validate_issue_tracker_url_template("https://tracker.example/new?x={title")


class BuildIssueTrackerUrlTestCase(TransactionTestCase):
    def setUp(self):
        self.project = Project.objects.create(
            name="Issue tracker tests",
            slug="itt",
            issue_tracker_url_template=(
                "https://tracker.example/new?project=PRJ&summary={title}&fid={friendly_id}"
                "&description={issue_url}%0A{stacktrace}"),
        )
        self.issue = _create_issue_with_event(self.project, event_data={"platform": "python"})

    def test_empty_template_yields_empty_string(self):
        self.project.issue_tracker_url_template = ""
        self.assertEqual("", build_issue_tracker_url(self.issue))

    def test_title_is_substituted_and_quoted(self):
        url = build_issue_tracker_url(self.issue)
        expected = urllib.parse.quote(self.issue.title())
        self.assertIn(f"summary={expected}", url)

    def test_friendly_id_is_substituted(self):
        url = build_issue_tracker_url(self.issue)
        self.assertIn(f"fid={urllib.parse.quote(self.issue.friendly_id())}", url)

    def test_issue_url_is_absolute(self):
        url = build_issue_tracker_url(self.issue)
        issue_url = get_settings().BASE_URL + self.issue.get_absolute_url()
        self.assertIn(f"description={urllib.parse.quote(issue_url)}", url)

    def test_stacktrace_is_present_and_url_encoded(self):
        last_event = self.issue.event_set.order_by("-digest_order").first()
        expected = urllib.parse.quote(render_stacktrace_md(last_event, in_app_only=False, include_locals=False))
        self.assertIn(f"%0A{expected[:100]}", build_issue_tracker_url(self.issue))

    def test_stacktrace_is_truncated(self):
        frames = [{"filename": f"file_{i}.py", "function": f"func_{i}", "lineno": i,
                   "context_line": "x" * 120} for i in range(60)]
        event_data = {"platform": "python", "exception": {"values": [{
            "type": "ValueError", "value": "boom", "stacktrace": {"frames": frames}}]}}
        issue = _create_issue_with_event(self.project, event_data=event_data, digest_order=2)

        stacktrace_in_url = build_issue_tracker_url(issue).split("description=")[1].split("%0A")[1]
        self.assertGreater(len(stacktrace_in_url), 0)
        self.assertLessEqual(len(stacktrace_in_url), MAX_STACKTRACE_LENGTH)

    def test_no_event_still_builds_url_with_empty_stacktrace(self):
        issue = Issue.objects.create(project=self.project, **denormalized_issue_fields())
        self.assertTrue(build_issue_tracker_url(issue).startswith("https://tracker.example/new?"))


class ProjectFormIssueTrackerTemplateTestCase(TransactionTestCase):
    # the error messages surface via the model-field validator, so this also covers the API write path

    def _form_data(self, template):
        project = Project.objects.create(name="Form test", slug="formtest")
        return project, {
            "name": "Form test",
            "visibility": project.visibility,
            "retention_max_event_count": project.retention_max_event_count,
            "grouping_mechanism": project.grouping_mechanism,
            "issue_tracker_url_template": template,
        }

    def test_valid_template_is_saved(self):
        project, data = self._form_data("https://tracker.example/new?summary={title}&body={issue_url}")
        form = ProjectForm(data, instance=project)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        project.refresh_from_db()
        self.assertEqual("https://tracker.example/new?summary={title}&body={issue_url}",
                         project.issue_tracker_url_template)

    def test_empty_template_is_allowed(self):
        project, data = self._form_data("")
        form = ProjectForm(data, instance=project)
        self.assertTrue(form.is_valid(), form.errors)

    def test_non_http_template_is_rejected(self):
        project, data = self._form_data("ftp://tracker.example/new")
        form = ProjectForm(data, instance=project)
        self.assertFalse(form.is_valid())
        self.assertIn("issue_tracker_url_template", form.errors)

    def test_malformed_template_is_rejected(self):
        project, data = self._form_data("https://tracker.example/new?x={nope}")
        form = ProjectForm(data, instance=project)
        self.assertFalse(form.is_valid())
        self.assertIn("issue_tracker_url_template", form.errors)


class ProjectApiIssueTrackerTemplateTestCase(TransactionTestCase):
    def setUp(self):
        self.client = APIClient()
        token = AuthToken.objects.create(projects_read=True, projects_manage=True)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token.token}")
        self.team = Team.objects.create(name="Engineering")
        self.project = Project.objects.create(team=self.team, name="Api template test")

    def test_malformed_template_is_rejected_via_api(self):
        r = self.client.patch(
            reverse("api:project-detail", args=[self.project.id]),
            {"issue_tracker_url_template": "https://tracker.example/new?x={nope}"},
            format="json")
        self.assertEqual(400, r.status_code)
        self.assertIn("issue_tracker_url_template", r.json())

    def test_valid_template_is_stored_via_api(self):
        r = self.client.patch(
            reverse("api:project-detail", args=[self.project.id]),
            {"issue_tracker_url_template": "https://tracker.example/new?summary={title}"},
            format="json")
        self.assertEqual(200, r.status_code)
        self.project.refresh_from_db()
        self.assertEqual("https://tracker.example/new?summary={title}", self.project.issue_tracker_url_template)


class IssuePageButtonAndRedirectTestCase(TransactionTestCase):
    TEMPLATE = "https://tracker.example/new?summary={title}"

    def setUp(self):
        self.user = get_user_model().objects.create_user(username="test")
        self.project = Project.objects.create(name="Button tests")
        ProjectMembership.objects.create(project=self.project, user=self.user, accepted=True)
        self.client.force_login(self.user)
        self.issue = _create_issue_with_event(self.project, event_data={"platform": "python"})

    def _get_issue_page(self):
        return self.client.get(f"/issues/issue/{self.issue.id}/event/last/")

    def test_button_links_to_redirect_endpoint_when_template_set(self):
        self.project.issue_tracker_url_template = self.TEMPLATE
        self.project.save()

        response = self._get_issue_page()
        self.assertContains(response, "Create external issue")
        self.assertContains(response, f"/issues/issue/{self.issue.id}/tracker/")

    def test_button_not_shown_when_template_empty(self):
        self.assertNotContains(self._get_issue_page(), "Create external issue")

    def test_redirect_builds_the_external_url(self):
        self.project.issue_tracker_url_template = self.TEMPLATE
        self.project.save()

        response = self.client.get(reverse("issue_tracker_redirect", args=[self.issue.pk]))
        self.assertEqual(302, response.status_code)
        self.assertEqual("https://tracker.example/new?summary=" + urllib.parse.quote(self.issue.title()),
                         response["Location"])

    def test_redirect_404_when_no_template(self):
        response = self.client.get(reverse("issue_tracker_redirect", args=[self.issue.pk]))
        self.assertEqual(404, response.status_code)
