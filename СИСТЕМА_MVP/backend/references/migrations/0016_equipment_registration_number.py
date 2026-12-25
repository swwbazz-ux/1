from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('references', '0015_equipment_is_in_repair')]

    operations = [
        migrations.AddField(
            model_name='equipment',
            name='registration_number',
            field=models.CharField('Госномер', max_length=32, blank=True, default='', db_default=''),
        ),
    ]
