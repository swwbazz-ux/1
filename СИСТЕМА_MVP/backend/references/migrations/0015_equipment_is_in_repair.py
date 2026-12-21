from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('references', '0014_equipment_garage_number_by_type')]

    operations = [
        migrations.AddField(
            model_name='equipment',
            name='is_in_repair',
            field=models.BooleanField('В ремонте', default=False, db_default=False, editable=False),
        ),
    ]
