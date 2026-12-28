from django.contrib.auth.hashers import make_password
from django.db import migrations


def clear_pending_passwords(apps, schema_editor):
    users = apps.get_model("users", "User").objects.using(schema_editor.connection.alias)
    users.filter(is_active=False, is_deactivated=False).update(password=make_password(None))


class Migration(migrations.Migration):
    dependencies = [
        ("bsmain", "0009_normalize_debug_ids"),
    ]

    operations = [
        migrations.RunPython(clear_pending_passwords, migrations.RunPython.noop),
    ]
