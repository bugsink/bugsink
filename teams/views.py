from datetime import timedelta

from django.db import models
from django.shortcuts import get_object_or_404, render, redirect
from django.contrib.auth import get_user_model
from django.http import Http404, HttpResponseRedirect
from django.core.exceptions import PermissionDenied
from django.utils import timezone
from django.urls import reverse
from django.contrib import messages
from django.contrib.auth import logout
from django.utils.translation import gettext_lazy as _

from users.models import EmailVerification
from bugsink.app_settings import get_settings, CB_ANYBODY, CB_ADMINS, CB_MEMBERS
from bugsink.decorators import login_exempt, atomic_for_request_method
from bugsink.invite_links import email_not_sent_invite_link_notice, manual_invite_link_notice
from bugsink.transaction import delay_on_commit, immediate_atomic
from bugsink.utils import email_backend_delivers_mail

from .models import (
    Team,
    TeamMembership,
    TeamRole,
    teams_visible_to_user,
    user_can_create_team,
    user_is_team_admin,
)
from .forms import TeamMemberInviteForm, TeamMembershipForm, MyTeamMembershipForm, TeamForm
from .tasks import send_team_invite_email, send_team_invite_email_new_user

User = get_user_model()


def _leave_team(request, membership, team_pk):
    # a team without admins can't be managed anymore, so the last admin has to promote someone else first
    other_admins = TeamMembership.objects.filter(
        team=team_pk, role=TeamRole.ADMIN, accepted=True).exclude(id=membership.id)
    if membership.accepted and membership.is_admin() and not other_admins.exists():
        messages.warning(
            request, _("You are the last admin of this team. Promote another member or delete the team first."))
    else:
        membership.delete()
        messages.success(request, _('You have left the team "%s"') % membership.team.name)


@atomic_for_request_method
def team_list(request, ownership_filter=None):
    my_memberships = TeamMembership.objects.filter(user=request.user)
    visible_teams = teams_visible_to_user(Team.objects.all(), request.user)

    # using `id__in` here to ensure the member_count later on is not restricted to our own memberships (at most 1)
    my_teams = visible_teams.filter(id__in=TeamMembership.objects.filter(user=request.user).values('team_id'))

    other_teams = visible_teams \
        .exclude(teammembership__in=my_memberships) \
        .order_by('name').distinct()

    if ownership_filter is None:
        # if no tab is provided, we redirect to the most informative one. generally we prefer "mine", but not when empty
        if my_teams.exists() or not other_teams.exists():
            # "or not other": if there are no teams at all, an empty "mine" is more informative than an empty "other"
            return redirect('team_list_mine')
        return redirect('team_list_other')

    if request.method == 'POST':
        full_action_str = request.POST.get('action')
        action, team_pk = full_action_str.split(":", 1)
        if action == "leave":
            membership = get_object_or_404(TeamMembership, team=team_pk, user=request.user, accepted=True)
            _leave_team(request, membership, team_pk)
            return redirect('team_list_mine')
        elif action == "join":
            team = Team.objects.get(id=team_pk)
            if not team.is_joinable() and not request.user.is_superuser:
                raise PermissionDenied("This team is not joinable")

            messages.success(request, _('You have joined the team "%s"') % team.name)
            TeamMembership.objects.create(team_id=team_pk, user_id=request.user.id, role=TeamRole.MEMBER, accepted=True)
            return redirect('team_member_settings', team_pk=team_pk, user_pk=request.user.id)

    if ownership_filter == "mine":
        base_qs = my_teams
    elif ownership_filter == "other":
        base_qs = other_teams
    else:
        raise ValueError("Invalid ownership_filter")

    team_list = base_qs.annotate(
        project_count=models.Count('project', distinct=True),
        member_count=models.Count('teammembership', distinct=True, filter=models.Q(teammembership__accepted=True)),
    )

    if ownership_filter == "mine":
        # Perhaps there's some Django-native way of doing this, but I can't figure it out soon enough, and this also
        # works:
        my_memberships_dict = {m.team_id: m for m in my_memberships}

        team_list_2 = []
        for team in team_list:
            team.member = my_memberships_dict.get(team.id)
            team_list_2.append(team)
        team_list = team_list_2

    return render(request, 'teams/team_list.html', {
        'can_create': user_can_create_team(request.user),
        'ownership_filter': ownership_filter,
        'team_list': team_list,
    })


@atomic_for_request_method
def team_new(request):
    if not user_can_create_team(request.user):
        raise PermissionDenied("You are not allowed to create teams")

    if request.method == 'POST':
        form = TeamForm(request.POST)

        if form.is_valid():
            team = form.save()

            # the user who creates the team is automatically an (accepted) admin of the team
            TeamMembership.objects.create(team=team, user=request.user, role=TeamRole.ADMIN, accepted=True)
            return redirect('team_members', team_pk=team.id)

    else:
        form = TeamForm()

    return render(request, 'teams/team_new.html', {
        'form': form,
    })


@atomic_for_request_method
def team_edit(request, team_pk):
    team = Team.objects.get(id=team_pk)
    if not user_is_team_admin(request.user, team):
        raise PermissionDenied("You are not an admin of this team")

    if request.method == 'POST':
        action = request.POST.get('action')

        if action == 'delete':
            # Double-check that the user is an admin or superuser
            if not user_is_team_admin(request.user, team):
                raise PermissionDenied("Only team admins can delete teams")

            # Delete all associated projects first
            team.project_set.all().delete()
            # Delete the team itself
            team.delete()
            messages.success(request, f'Team "{team.name}" has been deleted successfully.')
            return redirect('team_list')

        form = TeamForm(request.POST, instance=team)
        if form.is_valid():
            form.save()
            return redirect('team_members', team_pk=team.id)

    else:
        form = TeamForm(instance=team)

    return render(request, 'teams/team_edit.html', {
        'team': team,
        'form': form,
    })


@atomic_for_request_method
def team_members(request, team_pk):
    team = Team.objects.get(id=team_pk)
    if not user_is_team_admin(request.user, team):
        raise PermissionDenied("You are not an admin of this team")
    invite_link_notice = None

    if request.method == 'POST':
        full_action_str = request.POST.get('action')
        action, user_id = full_action_str.split(":", 1)
        if action == "remove":
            if str(user_id) == str(request.user.id):
                membership = get_object_or_404(TeamMembership, team=team_pk, user=request.user)
                _leave_team(request, membership, team_pk)
                return redirect('team_list_mine')
            TeamMembership.objects.filter(team=team_pk, user=user_id).delete()
        elif action == "copy_invite_link" and not email_backend_delivers_mail():
            membership = get_object_or_404(
                TeamMembership.objects.select_related("user"), team=team, user_id=user_id, accepted=False)
            invite_link = _create_team_invite_link(membership.user, team_pk, create_account_setup_link=False)
            if invite_link is None:
                raise PermissionDenied("Cannot show an account setup link for an existing inactive user")
            invite_link_notice = manual_invite_link_notice(invite_link, membership.user.email)
        elif action == "reinvite" and email_backend_delivers_mail():
            membership = get_object_or_404(
                TeamMembership.objects.select_related("user"), team=team, user_id=user_id, accepted=False)
            _send_team_invite_email(membership.user, team_pk)
            messages.success(request, f"Invitation resent to {membership.user.email}")

    return _render_team_members(request, team, invite_link_notice)


def _render_team_members(request, team, invite_link_notice=None):
    return render(request, 'teams/team_members.html', {
        'team': team,
        'members': team.teammembership_set.all().select_related('user'),
        'can_send_invites': email_backend_delivers_mail(),
        'can_copy_invite_links': not email_backend_delivers_mail(),
        'invite_link_notice': invite_link_notice,
    })


def _send_team_invite_email(user, team_pk):
    """Send an email to a user inviting them to a team; (for new users this includes the email-verification link)"""
    if user.is_active:
        delay_on_commit(send_team_invite_email, user.email, team_pk)
    else:
        # this happens for new (in this view) users, but also for users who have been invited before but have
        # not yet accepted the invite. In the latter case, we just send a fresh email
        verification = EmailVerification.objects.create(user=user, email=user.username)
        delay_on_commit(send_team_invite_email_new_user, user.email, team_pk, verification.token)


def _create_team_invite_link(user, team_pk, create_account_setup_link):
    if user.is_active:
        return get_settings().BASE_URL + reverse("team_members_accept", kwargs={"team_pk": team_pk})

    if not create_account_setup_link:
        return None

    verification = EmailVerification.objects.create(user=user, email=user.username)
    return get_settings().BASE_URL + reverse("team_members_accept_new_user", kwargs={
        "team_pk": team_pk,
        "token": verification.token,
    })


@atomic_for_request_method
def team_members_invite(request, team_pk):
    team = Team.objects.get(id=team_pk)
    if not user_is_team_admin(request.user, team):
        raise PermissionDenied("You are not an admin of this team")

    if get_settings().USER_REGISTRATION in [CB_ANYBODY, CB_MEMBERS]:
        user_must_exist = False
    elif get_settings().USER_REGISTRATION == CB_ADMINS and request.user.is_superuser:
        user_must_exist = False
    else:
        user_must_exist = True

    if request.method == 'POST':
        form = TeamMemberInviteForm(user_must_exist, request.POST)

        if form.is_valid():
            # because we do validation in the form (which takes user_must_exist as a param), we know we can create the
            # user if needed if this point is reached.
            email = form.cleaned_data['email']

            user, user_created = User.objects.get_or_create(
                email=email, defaults={'username': email, 'is_active': False})

            was_deactivated = user.is_deactivated
            if was_deactivated:
                user.is_deactivated = False
                user.save(update_fields=["is_deactivated"])

            if email_backend_delivers_mail():
                _send_team_invite_email(user, team_pk)
                invite_link = None
            else:
                invite_link = _create_team_invite_link(
                    user, team_pk, create_account_setup_link=user_created or was_deactivated)

            _, membership_created = TeamMembership.objects.get_or_create(team=team, user=user, defaults={
                'role': form.cleaned_data['role'],
                'accepted': False,
            })

            if invite_link is not None:
                invite_link_notice = email_not_sent_invite_link_notice(invite_link, user.email)
                form = TeamMemberInviteForm(user_must_exist)
                if request.POST.get('action') == "invite_and_add_another":
                    return render(request, 'teams/team_members_invite.html', {
                        'team': team,
                        'form': form,
                        'invite_link_notice': invite_link_notice,
                    })
                return _render_team_members(request, team, invite_link_notice)

            if membership_created:
                if email_backend_delivers_mail():
                    messages.success(request, f"Invitation sent to {email}")
                else:
                    messages.success(
                        request, f"Invitation created for {email}, but no email was sent because email is not set up.")
            else:
                if email_backend_delivers_mail():
                    messages.success(
                        request, f"Invitation resent to {email} (it was previously sent and we just sent it again)")
                else:
                    messages.success(request, (
                        f"Invitation already exists for {email}, but no email was sent because email is not set up."))

            if request.POST.get('action') == "invite_and_add_another":
                return redirect('team_members_invite', team_pk=team_pk)

            # I think this is enough feedback, as the user will just show up there
            return redirect('team_members', team_pk=team_pk)

    else:
        form = TeamMemberInviteForm(user_must_exist)

    return render(request, 'teams/team_members_invite.html', {
        'team': team,
        'form': form,
    })


@atomic_for_request_method
def team_member_settings(request, team_pk, user_pk):
    try:
        your_membership = TeamMembership.objects.get(team=team_pk, user=request.user)
    except TeamMembership.DoesNotExist:
        raise PermissionDenied("You are not a member of this team")

    if not your_membership.accepted:
        return redirect("team_members_accept", team_pk=team_pk)

    this_is_you = str(user_pk) == str(request.user.id)
    if not this_is_you:
        if not request.user.is_superuser or not your_membership.role == TeamRole.ADMIN:
            raise PermissionDenied("You are not an admin of this team")

        membership = TeamMembership.objects.get(team=team_pk, user=user_pk)
        create_form = lambda data: TeamMembershipForm(data, instance=membership)  # noqa
    else:
        edit_role = your_membership.role == TeamRole.ADMIN or request.user.is_superuser
        create_form = lambda data: MyTeamMembershipForm(data=data, instance=your_membership, edit_role=edit_role)  # noqa

    if request.method == 'POST':
        form = create_form(request.POST)

        if form.is_valid():
            form.save()
            if this_is_you:
                # assumption (not always true): when editing yourself, you came from the team list not the team members
                return redirect('team_list')
            return redirect('team_members', team_pk=team_pk)

    else:
        form = create_form(None)

    return render(request, 'teams/team_member_settings.html', {
        'this_is_you': this_is_you,
        'user': User.objects.get(id=user_pk),
        'team': Team.objects.get(id=team_pk),
        'form': form,
    })


@immediate_atomic()
@login_exempt  # no login is required, the token is what identifies the user
def team_members_accept_new_user(request, team_pk, token):
    # There is a lot of overlap with the email-verification flow here; security-wise we make the same assumptions as we
    # do over there, namely: access to email implies control over the account. This is also the reason we reuse that
    # app's `EmailVerification` model.

    cutoff = timezone.now() - timedelta(seconds=get_settings().USER_REGISTRATION_VERIFY_EMAIL_EXPIRY)
    if request.method == 'POST':
        # clean up expired tokens; doing this on POST requests is just fine, it saves us from having to run a cron
        # job-like thing
        EmailVerification.objects.filter(created_at__lt=cutoff).delete()

    try:
        verification = EmailVerification.objects.get(
            token=token, email=models.F("user__username"), created_at__gte=cutoff)
    except EmailVerification.DoesNotExist:
        # good enough (though a special page might be prettier)
        raise Http404("Invalid or expired token")

    user = verification.user
    if user.is_deactivated:
        raise Http404("This account has been deactivated.")

    if not user.has_usable_password() or not user.is_active:
        # NOTE: we make the had assumption here that users without a password can self-upgrade to become users with a
        # password. In the future (e.g. LDAP) this may not be what we want, and we'll have to implement a separate field
        # to store whether we're dealing with "created by email invite, password must still be set" or "created by
        # external system, password is managed externally". For now, we're good.
        # In the above we take the (perhaps redundant) approach of checking for either of 2 login-blocking conditions.

        return HttpResponseRedirect(reverse("reset_password", kwargs={"token": token}) + "?next=" + reverse(
            team_members_accept, kwargs={"team_pk": team_pk})
        )

    # the above "set_password" branch is the "main flow"/"whole point" of this view: auto-login using a token and
    # subsequent password-set because no (active) user exists yet. However, it is possible that a user ends up here
    # while already having completed registration, e.g. when multiple invites have been sent in a row. In that case, the
    # password-setting may be skipped and we can just skip straight to the actual team-accept.

    # to remove some of the confusion mentioned in "team_members_accept", we at least log you out if the verification
    # you've clicked on is for a different user than the one you're logged in as.
    if request.user.is_authenticated and request.user != user:
        logout(request)
        return redirect(reverse("login"))  # not perfect (not to the accept page) but at least not so confusing

    # In this case, we clean up the no-longer-required verification object (we make somewhat of an exception to the
    # "don't change stuff on GET" rule, because it's immaterial here).
    verification.delete()

    # And we just redirect to the regular "accept" page. No auto-login, because we're not in a POST request here. (at a
    # small cost in UX in the case you reach this page in a logged-out state).
    return redirect("team_members_accept", team_pk=team_pk)


@atomic_for_request_method
def team_members_accept(request, team_pk):
    # NOTE: in principle it is confusingly possible to reach this page while logged in as user A, while having been
    # invited as user B. Security-wise this is fine, but UX-wise it could be confusing. However, I'm in the assumption
    # here that normal people (i.e. not me) don't have multiple accounts, so I'm not going to bother with this.

    team = Team.objects.get(id=team_pk)
    membership = TeamMembership.objects.get(team=team, user=request.user)

    if membership.accepted:
        # i.e. the user has already accepted the invite, we just silently redirect as if they had just done so
        return redirect("team_member_settings", team_pk=team_pk, user_pk=request.user.id)

    if request.method == 'POST':
        # no need for a form, it's just a pair of buttons
        if request.POST["action"] == "decline":
            membership.delete()
            return redirect("home")

        if request.POST["action"] == "accept":
            membership.accepted = True
            membership.save()
            return redirect("team_member_settings", team_pk=team_pk, user_pk=request.user.id)

        raise Http404("Invalid action")

    return render(request, "teams/team_members_accept.html", {"team": team, "membership": membership})


DEBUG_CONTEXTS = {
    "team_membership_invite_new_user": {
        "site_title": get_settings().SITE_TITLE,
        "base_url": get_settings().BASE_URL + "/",
        "team_name": "Some team",
        "url": "http://example.com/confirm-email/1234567890abcdef",  # nonsense to avoid circular import
    },
    "team_membership_invite": {
        "site_title": get_settings().SITE_TITLE,
        "base_url": get_settings().BASE_URL + "/",
        "team_name": "Some team",
        "url": "http://example.com/confirm-email/1234567890abcdef",  # nonsense to avoid circular import
    },
}


def debug_email(request, template_name):
    return render(request, "mails/" + template_name + ".html", DEBUG_CONTEXTS[template_name])
