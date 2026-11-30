from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('issues', '0025_alter_grouping_project_alter_issue_project'),  # Topological order
        ("releases", "0002_release_releases_re_sort_ep_5c07c8_idx"),  # App predecessor
    ]

    operations = [
        migrations.AlterField(
            model_name="release",
            name="project",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.DO_NOTHING, to="projects.project"
            ),
        ),
    ]
