from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('references', '0013_loading_point_catalog'),
    ]

    operations = [
        migrations.AddConstraint(
            model_name='equipment',
            constraint=models.UniqueConstraint(
                fields=('equipment_type', 'garage_number'),
                name='equipment_type_garage_number_uniq',
                violation_error_message='Техника этого вида с таким гаражным номером уже существует.',
            ),
        ),
        migrations.AlterField(
            model_name='equipment',
            name='garage_number',
            field=models.CharField('Гаражный номер', max_length=64),
        ),
    ]
