from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('phonehome', '0005_reset_quota_exceeded_until'),  # Topological order
        ("events", "0025_fix_never_evict"),  # App predecessor
    ]

    operations = [
        migrations.AddIndex(
            model_name="event",
            index=models.Index(
                fields=["project", "digested_at"], name="events_even_project_625413_idx"
            ),
        ),
    ]
