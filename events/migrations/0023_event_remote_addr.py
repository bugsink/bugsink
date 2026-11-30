from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('files', '0002_chunk_created_at_file_accessed_at_file_created_at_and_more'),  # Topological order
        ('events', '0022_alter_event_project'),  # App predecessor
    ]

    operations = [
        migrations.AddField(
            model_name='event',
            name='remote_addr',
            field=models.GenericIPAddressField(blank=True, default=None, null=True),
        ),
    ]
