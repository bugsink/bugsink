from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('phonehome', '0003_installation_ingest_quotas'),  # Topological order
        ("projects", "0014_alter_projectmembership_project"),  # App predecessor
    ]

    operations = [
        migrations.AddField(
            model_name="project",
            name="quota_exceeded_reason",
            field=models.CharField(default="null", max_length=255),
        ),
    ]
