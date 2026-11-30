from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('projects', '0016_reset_quota_exceeded_until'),  # Topological order
        ("phonehome", "0003_installation_ingest_quotas"),  # App predecessor
    ]

    operations = [
        migrations.AddField(
            model_name="installation",
            name="quota_exceeded_reason",
            field=models.CharField(default="null", max_length=255),
        ),
    ]
