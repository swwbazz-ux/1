from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('references', '0012_equipment_catalog_archive'),
    ]

    operations = [
        migrations.CreateModel(
            name='LoadingPoint',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('name', models.CharField(max_length=64, unique=True, verbose_name='Точка отгрузки')),
                ('is_active', models.BooleanField(default=True, verbose_name='Активна')),
            ],
            options={
                'verbose_name': 'Точка отгрузки',
                'verbose_name_plural': 'Точки отгрузки',
                'ordering': ['name'],
            },
        ),
    ]
