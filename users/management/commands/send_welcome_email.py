from django.core.management.base import BaseCommand, CommandError
from django.contrib.auth import get_user_model

from bugsink.transaction import delay_on_commit, immediate_atomic
from users.models import EmailVerification
from users.tasks import send_welcome_email

User = get_user_model()


class Command(BaseCommand):
    help = "Send a welcome email to a user; allowing them to set their password."

    def add_arguments(self, parser):
        parser.add_argument("--email", type=str, required=True)
        parser.add_argument(
            "--reason", type=str, required=True,
            help="The reason the user was added; will be the first line of the email body.")

    def handle(self, *args, **options):
        email = options["email"]
        with immediate_atomic():
            user = User.objects.get(email=email)

            if user.is_deactivated:
                raise CommandError("Reactivate or reinvite this user before sending a welcome email")

            # copy/paste from views.py (excluding the comments)
            verification = EmailVerification.objects.create(user=user, email=user.username)
            delay_on_commit(send_welcome_email, user.email, verification.token, options["reason"])

        print("Email sent successfully (delayed task)")
