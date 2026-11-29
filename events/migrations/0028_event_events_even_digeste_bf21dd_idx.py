from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('bsmain', '0003_add_description_to_authtoken'),  # Topological order
        ("events", "0027_event_project_digest_order"),  # App predecessor
    ]

    operations = [
        migrations.AddIndex(
            model_name="event",
            index=models.Index(
                fields=["digested_at", "digest_order"],
                name="events_even_digeste_bf21dd_idx",
            ),
        ),
    ]
