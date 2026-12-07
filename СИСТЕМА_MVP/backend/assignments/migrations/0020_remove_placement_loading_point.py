from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [('assignments', '0019_migrate_loading_point_names')]
    operations = [migrations.RemoveField(model_name='excavatorplacement', name='loading_point')]
