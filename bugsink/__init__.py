import os
import sys

from django.db.backends.signals import connection_created
from django.contrib.auth.management.commands.createsuperuser import Command as CreateSuperUserCommand


def set_pragmas(sender, connection, **kwargs):
    # It appears these pragmas don't persist across connections, so we need to set them on each new connection.

    if connection.vendor == 'sqlite':
        with connection.cursor() as cursor:
            # Documentation (https://www.sqlite.org/pragma.html#pragma_synchronous), non-WAL removed, emphasis mine:
            #
            # > When synchronous is NORMAL (1), the SQLite database engine will still sync at the most critical moments,
            # > but less often than in FULL mode. [..]  WAL mode is safe from corruption with synchronous=NORMAL [..]
            # > WAL mode is always consistent with synchronous=NORMAL, but WAL mode does lose durability. A transaction
            # > committed in WAL mode with synchronous=NORMAL might roll back following a power loss or system crash.
            # > Transactions are durable across application crashes regardless of the synchronous setting or journal
            # > mode. **The synchronous=NORMAL setting is a good choice for most applications running in WAL mode.**
            #
            # (the default is FULL, which is the most conservative setting and one that comes with a performance cost)
            #
            # Note: while searching for the reason .wal files were kept around, the execution of out-of-transaction SQL
            # became a suspect briefly. I tried to push this into the transaction, but that fails ("Safety level may not
            # be changed inside a transaction") and it seemed that this particular query was not at fault anyhow.
            cursor.execute('PRAGMA synchronous = NORMAL;')


connection_created.connect(set_pragmas)


# Bugsink uses email as username (see users/forms.py); prompt only for email in createsuperuser
# and use it for both username and email so they cannot diverge.
def _createsuperuser_handle(self, *args, **options):
    username_field_name = self.UserModel.USERNAME_FIELD
    if options["interactive"]:
        if not (hasattr(self.stdin, "isatty") and not self.stdin.isatty()):
            database = options["database"]
            email_field = self.UserModel._meta.get_field("email")
            email = options.get("email")
            username = options.get(username_field_name)

            if email is None and username is not None:
                email = username
            if email is None:
                try:
                    while email is None:
                        email = self.get_input_data(email_field, "Email: ")
                        if email == "":
                            self.stderr.write("Error: Email cannot be blank.")
                            email = None
                            continue
                        if email:
                            error_msg = self._validate_username(email, "email", database)
                            if error_msg:
                                self.stderr.write(error_msg)
                                email = None
                except KeyboardInterrupt:
                    self.stderr.write("\nOperation cancelled.")
                    sys.exit(1)

            options["email"] = email
            if username is None:
                options[username_field_name] = email
    else:
        email = options.get("email") or os.environ.get("DJANGO_SUPERUSER_EMAIL")
        username = options.get(username_field_name) or os.environ.get(
            "DJANGO_SUPERUSER_" + username_field_name.upper()
        )
        if email and not username:
            options[username_field_name] = email
        elif username and not email:
            options["email"] = username

    return unpatched_createsuperuser_handle(self, *args, **options)


unpatched_createsuperuser_handle = CreateSuperUserCommand.handle
CreateSuperUserCommand.handle = _createsuperuser_handle
