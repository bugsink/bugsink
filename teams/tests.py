from datetime import datetime, timedelta, timezone

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import override_settings
from django.urls import reverse

from bugsink.app_settings import CB_ADMINS, get_settings, override_settings as override_bugsink_settings
from bugsink.test_utils import TransactionTestCase25251 as TransactionTestCase
from projects.models import Project, ProjectMembership, ProjectRole
from users.models import EmailVerification

from .models import Team, TeamMembership, TeamRole, TeamVisibility

User = get_user_model()


class TeamAccessTestCase(TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username="team-user", password="test")
        self.superuser = User.objects.create_user(
            username="team-superuser",
            password="test",
            is_superuser=True,
        )

    def test_only_superusers_can_create_teams_when_creation_is_admin_only(self):
        with override_bugsink_settings(TEAM_CREATION=CB_ADMINS):
            self.client.force_login(self.user)
            self.assertEqual(403, self.client.get(reverse("team_new")).status_code)

            self.client.force_login(self.superuser)
            self.assertEqual(200, self.client.get(reverse("team_new")).status_code)

    def test_only_superusers_see_teams_hidden_from_non_members(self):
        team = Team.objects.create(name="Hidden team", visibility=TeamVisibility.HIDDEN)

        self.client.force_login(self.user)
        response = self.client.get(reverse("team_list_other"))
        self.assertNotContains(response, team.name)

        self.client.force_login(self.superuser)
        response = self.client.get(reverse("team_list_other"))
        self.assertContains(response, team.name)


class TeamInviteLinkTestCase(TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_user(
            username="team-admin@example.com",
            email="team-admin@example.com",
            password="test",
        )
        self.team = Team.objects.create(name="Invite Team")
        TeamMembership.objects.create(team=self.team, user=self.admin, role=TeamRole.ADMIN, accepted=True)
        self.client.force_login(self.admin)

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_reinvite_requires_pending_team_membership(self):
        user = User.objects.create_user(username="invitee@example.com", email="invitee@example.com", is_active=False)
        other_team = Team.objects.create(name="Other team")
        TeamMembership.objects.create(team=other_team, user=user, accepted=False)
        url = reverse("team_members", kwargs={"team_pk": self.team.pk})

        self.assertEqual(self.client.post(url, {"action": f"reinvite:{user.pk}"}).status_code, 404)
        self.assertEqual(self.client.post(url, {"action": f"reinvite:{self.admin.pk}"}).status_code, 404)
        self.assertEqual(len(mail.outbox), 0)
        self.assertFalse(EmailVerification.objects.filter(user=user).exists())

        TeamMembership.objects.create(team=self.team, user=user, accepted=False)
        response = self.client.post(url, {"action": f"reinvite:{user.pk}"})
        self.assertContains(response, f"Invitation resent to {user.email}")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [user.email])

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_deactivated_user_can_accept_a_new_team_invitation(self):
        user = User.objects.create_user(
            username="returning-team-member@example.com", email="returning-team-member@example.com", password="test")
        old_team = Team.objects.create(name="Old team")
        old_project = Project.objects.create(name="Old project", team=old_team)
        TeamMembership.objects.create(team=old_team, user=user, role=TeamRole.ADMIN, accepted=True)
        ProjectMembership.objects.create(project=old_project, user=user, role=ProjectRole.ADMIN, accepted=True)
        user.deactivate()

        response = self.client.post(reverse("team_members_invite", kwargs={"team_pk": self.team.pk}), {
            "email": user.email, "role": TeamRole.MEMBER, "action": "invite",
        })

        self.assertEqual(response.status_code, 302)
        verification = EmailVerification.objects.get(user=user)
        self.client.logout()
        response = self.client.get(reverse("team_members_accept_new_user", kwargs={
            "team_pk": self.team.pk, "token": verification.token,
        }))
        self.assertEqual(response.status_code, 302)
        response = self.client.get(response["Location"], follow=True)
        self.assertEqual(response.status_code, 200)
        response = self.client.post(response.request["PATH_INFO"], {
            "new_password1": "NewSecurePassw0rd!", "new_password2": "NewSecurePassw0rd!",
        })
        self.assertEqual(response.status_code, 302)
        response = self.client.post(reverse("team_members_accept", kwargs={"team_pk": self.team.pk}), {
            "action": "accept",
        })
        self.assertEqual(response.status_code, 302)
        user.refresh_from_db()
        self.assertTrue(user.is_active)
        self.assertFalse(user.is_deactivated)
        membership = TeamMembership.objects.get(user=user)
        self.assertEqual(membership.team, self.team)
        self.assertEqual(membership.role, TeamRole.MEMBER)
        self.assertTrue(membership.accepted)
        self.assertFalse(ProjectMembership.objects.filter(user=user).exists())

    def test_expired_new_user_invite_token_is_rejected(self):
        user = User.objects.create_user(
            username="expired-team-invite@example.com",
            email="expired-team-invite@example.com",
            is_active=False,
        )
        TeamMembership.objects.create(team=self.team, user=user, accepted=False)
        verification = EmailVerification.objects.create(user=user, email=user.email)
        EmailVerification.objects.filter(pk=verification.pk).update(
            created_at=datetime.now(timezone.utc) - timedelta(seconds=61))

        get_settings()
        with override_bugsink_settings(USER_REGISTRATION_VERIFY_EMAIL_EXPIRY=60):
            response = self.client.get(reverse("team_members_accept_new_user", kwargs={
                "team_pk": self.team.pk,
                "token": verification.token,
            }))

        self.assertEqual(response.status_code, 404)
        self.assertFalse(TeamMembership.objects.get(team=self.team, user=user).accepted)

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.dummy.EmailBackend")
    def test_invite_shows_link_on_members_page_when_email_backend_does_not_deliver(self):
        response = self.client.post(reverse("team_members_invite", kwargs={"team_pk": self.team.pk}), {
            "email": "new-team-member@example.com",
            "role": TeamRole.MEMBER,
            "action": "invite",
        })

        user = User.objects.get(username="new-team-member@example.com")
        verification = EmailVerification.objects.get(user=user)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Invitation not sent")
        self.assertContains(
            response,
            "No invitation was sent because email is not set up. "
            "Hand out the following link to new-team-member@example.com yourself:",
        )
        self.assertContains(response, f"Members · {self.team.name}")
        self.assertContains(response, reverse("team_members_accept_new_user", kwargs={
            "team_pk": self.team.pk,
            "token": verification.token,
        }))
        self.assertNotContains(response, "Invitation sent")
        self.assertTrue(TeamMembership.objects.filter(team=self.team, user=user, accepted=False).exists())

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.dummy.EmailBackend")
    def test_invite_and_add_another_stays_on_invite_page_when_email_backend_does_not_deliver(self):
        response = self.client.post(reverse("team_members_invite", kwargs={"team_pk": self.team.pk}), {
            "email": "another-team-member@example.com",
            "role": TeamRole.MEMBER,
            "action": "invite_and_add_another",
        })

        user = User.objects.get(username="another-team-member@example.com")
        verification = EmailVerification.objects.get(user=user)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Invitation not sent")
        self.assertContains(
            response,
            "No invitation was sent because email is not set up. "
            "Hand out the following link to another-team-member@example.com yourself:",
        )
        self.assertContains(response, "Invite members")
        self.assertContains(response, reverse("team_members_accept_new_user", kwargs={
            "team_pk": self.team.pk,
            "token": verification.token,
        }))
        self.assertNotContains(response, "Invitation sent")
        self.assertTrue(TeamMembership.objects.filter(team=self.team, user=user, accepted=False).exists())

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.dummy.EmailBackend")
    def test_members_page_shows_invite_link_for_active_user_when_email_backend_does_not_deliver(self):
        user = User.objects.create_user(
            username="pending-team-member@example.com",
            email="pending-team-member@example.com",
        )
        TeamMembership.objects.create(team=self.team, user=user, accepted=False)

        response = self.client.get(reverse("team_members", kwargs={"team_pk": self.team.pk}))

        self.assertContains(response, "Show invite link")
        self.assertNotContains(response, "Reinvite")

        response = self.client.post(reverse("team_members", kwargs={"team_pk": self.team.pk}), {
            "action": f"copy_invite_link:{user.id}",
        })

        self.assertContains(response, "Hand out the following link to pending-team-member@example.com yourself:")
        self.assertNotContains(response, "Invitation not sent")
        self.assertContains(response, reverse("team_members_accept", kwargs={"team_pk": self.team.pk}))
        self.assertFalse(EmailVerification.objects.filter(user=user).exists())

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.dummy.EmailBackend")
    def test_members_page_shows_disabled_reinvite_for_inactive_user_when_email_backend_does_not_deliver(self):
        user = User.objects.create_user(
            username="inactive-team-member@example.com",
            email="inactive-team-member@example.com",
            is_active=False,
        )
        TeamMembership.objects.create(team=self.team, user=user, accepted=False)

        response = self.client.get(reverse("team_members", kwargs={"team_pk": self.team.pk}))

        self.assertNotContains(response, "Show invite link")
        self.assertContains(response, "Reinvite")
        self.assertContains(response, "disabled")
        self.assertContains(response, "cursor-not-allowed")
        self.assertFalse(EmailVerification.objects.filter(user=user).exists())

        response = self.client.post(reverse("team_members", kwargs={"team_pk": self.team.pk}), {
            "action": f"copy_invite_link:{user.id}",
        })

        self.assertEqual(response.status_code, 403)
        self.assertFalse(EmailVerification.objects.filter(user=user).exists())

        response = self.client.post(reverse("team_members", kwargs={"team_pk": self.team.pk}), {
            "action": f"reinvite:{user.id}",
        })

        self.assertEqual(response.status_code, 200)
        self.assertFalse(EmailVerification.objects.filter(user=user).exists())

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.dummy.EmailBackend")
    def test_invite_existing_inactive_user_does_not_create_invite_link(self):
        user = User.objects.create_user(
            username="existing-inactive-team-member@example.com",
            email="existing-inactive-team-member@example.com",
            is_active=False,
        )

        response = self.client.post(reverse("team_members_invite", kwargs={"team_pk": self.team.pk}), {
            "email": "existing-inactive-team-member@example.com",
            "role": TeamRole.MEMBER,
            "action": "invite",
        }, follow=True)

        self.assertContains(
            response,
            "Invitation created for existing-inactive-team-member@example.com, "
            "but no email was sent because email is not set up.",
        )
        self.assertNotContains(response, "Invitation sent")
        self.assertFalse(EmailVerification.objects.filter(user=user).exists())
        self.assertTrue(TeamMembership.objects.filter(team=self.team, user=user, accepted=False).exists())


class TeamScopedActionTestCase(TransactionTestCase):

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username="team-admin", password="test")
        self.team = Team.objects.create(name="owned")
        TeamMembership.objects.create(team=self.team, user=self.user, role=TeamRole.ADMIN, accepted=True)
        self.client.force_login(self.user)

    def test_member_remove_scopes_to_team(self):
        other_user = User.objects.create_user(username="other", password="test")
        other_team = Team.objects.create(name="other")
        other_membership = TeamMembership.objects.create(team=other_team, user=other_user)

        response = self.client.post(
            f"/teams/{self.team.id}/members/",
            {"action": f"remove:{other_user.id}"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(TeamMembership.objects.filter(id=other_membership.id).exists())


class TeamLeaveTestCase(TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_user(username="leave-admin", password="test")
        self.other = User.objects.create_user(username="leave-other", password="test")
        self.team = Team.objects.create(name="Leave team")
        self.admin_membership = TeamMembership.objects.create(
            team=self.team, user=self.admin, role=TeamRole.ADMIN, accepted=True)
        self.url = reverse("team_list_mine")
        self.leave = {"action": f"leave:{self.team.id}"}

    def test_member_can_leave(self):
        TeamMembership.objects.create(team=self.team, user=self.other, role=TeamRole.MEMBER, accepted=True)
        self.client.force_login(self.other)

        response = self.client.get(self.url)
        self.assertContains(response, 'data-leave-action="leave:%s"' % self.team.id)

        response = self.client.post(self.url, self.leave, follow=True)
        self.assertContains(response, "You have left the team")
        self.assertFalse(TeamMembership.objects.filter(team=self.team, user=self.other).exists())

    def test_last_admin_cannot_leave(self):
        TeamMembership.objects.create(team=self.team, user=self.other, role=TeamRole.MEMBER, accepted=True)
        self.client.force_login(self.admin)

        response = self.client.post(self.url, self.leave, follow=True)
        self.assertContains(response, "last admin")
        self.assertTrue(TeamMembership.objects.filter(id=self.admin_membership.id).exists())

    def test_admin_can_leave_when_another_admin_exists(self):
        TeamMembership.objects.create(team=self.team, user=self.other, role=TeamRole.ADMIN, accepted=True)
        self.client.force_login(self.admin)

        self.client.post(self.url, self.leave)
        self.assertFalse(TeamMembership.objects.filter(id=self.admin_membership.id).exists())

    def test_last_admin_cannot_leave_from_members_page(self):
        self.client.force_login(self.admin)

        response = self.client.get(reverse("team_members", kwargs={"team_pk": self.team.id}))
        self.assertContains(response, 'data-leave-action="remove:%s"' % self.admin.id)

        response = self.client.post(
            reverse("team_members", kwargs={"team_pk": self.team.id}),
            {"action": f"remove:{self.admin.id}"},
            follow=True,
        )
        self.assertContains(response, "last admin")
        self.assertTrue(TeamMembership.objects.filter(id=self.admin_membership.id).exists())

    def test_admin_can_leave_from_members_page_when_another_admin_exists(self):
        TeamMembership.objects.create(team=self.team, user=self.other, role=TeamRole.ADMIN, accepted=True)
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse("team_members", kwargs={"team_pk": self.team.id}),
            {"action": f"remove:{self.admin.id}"},
            follow=True,
        )
        self.assertContains(response, "You have left the team")
        self.assertFalse(TeamMembership.objects.filter(id=self.admin_membership.id).exists())

    def test_non_member_cannot_leave(self):
        self.client.force_login(self.other)
        self.assertEqual(404, self.client.post(self.url, self.leave).status_code)
