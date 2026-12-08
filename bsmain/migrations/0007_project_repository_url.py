from django.db import migrations, models

from bugsink.migration_operations import ForApp


class Migration(migrations.Migration):

    dependencies = [
        ("bsmain", "0006_c_squashed_main"),
        ("bsmain", "0005_populate_legacy_auth_tokens"),
    ]

    operations = [
        ForApp("projects", migrations.AddField(
            model_name="project",
            name="repository_url",
            field=models.CharField(
                blank=True, default="", help_text="Stored for reference; no integration.", max_length=1000,
                verbose_name="Repository URL"),
        )),
    ]
