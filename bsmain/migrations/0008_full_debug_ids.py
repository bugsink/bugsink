from django.db import migrations, models

from bugsink.migration_operations import ForApp


class Migration(migrations.Migration):

    dependencies = [
        ("bsmain", "0007_project_repository_url"),
    ]

    operations = [
        ForApp("files", migrations.AlterField(
            model_name="difassembly",
            name="debug_id",
            field=models.CharField(blank=True, max_length=64, null=True),
        )),
        ForApp("files", migrations.AlterField(
            model_name="filemetadata",
            name="debug_id",
            field=models.CharField(blank=True, max_length=64, null=True),
        )),
    ]
