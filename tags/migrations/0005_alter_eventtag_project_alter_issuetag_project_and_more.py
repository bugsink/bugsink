from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('releases', '0003_alter_release_project'),  # Topological order
        ("tags", "0004_alter_do_nothing"),  # App predecessor
    ]

    operations = [
        migrations.AlterField(
            model_name="eventtag",
            name="project",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.DO_NOTHING, to="projects.project"
            ),
        ),
        migrations.AlterField(
            model_name="issuetag",
            name="project",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.DO_NOTHING, to="projects.project"
            ),
        ),
        migrations.AlterField(
            model_name="tagkey",
            name="project",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.DO_NOTHING, to="projects.project"
            ),
        ),
        migrations.AlterField(
            model_name="tagvalue",
            name="project",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.DO_NOTHING, to="projects.project"
            ),
        ),
    ]
