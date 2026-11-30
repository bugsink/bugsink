from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('bsmain', '0002_cachedmodelcount'),  # Topological order
        ("issues", "0013_fix_issue_stored_event_counts"),  # App predecessor
    ]

    operations = [
        migrations.AddField(
            model_name="grouping",
            name="grouping_key_hash",
            field=models.CharField(default="", max_length=64),
            preserve_default=False,
        ),
    ]
