from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('alerts', '0003_messagingserviceconfig_last_failure_error_message_and_more'),  # Topological order
        ("users", "0002_user_theme_preference"),  # App predecessor
    ]

    operations = [
        migrations.AddField(
            model_name="user",
            name="language",
            field=models.CharField(default="auto", max_length=10),
        ),
    ]
