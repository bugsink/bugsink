from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('issues', '0031_grouping_mechanism_unique'),  # Topological order
        ("phonehome", "0006_recalculate_installation_next_quota_check"),  # App predecessor
    ]

    operations = [
        migrations.AddField(
            model_name="installation",
            name="email_sending_diagnostics",
            field=models.TextField(default='{"attempts": []}'),
        ),
    ]
