from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('users', '0002_user_theme_preference'),  # Topological order
        ("issues", "0017_issue_list_indexes_must_start_with_project"),  # App predecessor
    ]

    operations = [
        migrations.AddField(
            model_name="issue",
            name="is_deleted",
            field=models.BooleanField(default=False),
        ),
    ]
