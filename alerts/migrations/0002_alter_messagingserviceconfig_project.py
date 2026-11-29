from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('projects', '0014_alter_projectmembership_project'),  # Topological order
        ("alerts", "0001_initial"),  # App predecessor
    ]

    operations = [
        migrations.AlterField(
            model_name="messagingserviceconfig",
            name="project",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="service_configs",
                to="projects.project",
            ),
        ),
    ]
