from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("issues", "0015_set_grouping_hash"),  # Topological order
    ]

    operations = [
        migrations.AlterUniqueTogether(
            name="grouping",
            unique_together={("project", "grouping_key_hash")},
        ),
    ]
