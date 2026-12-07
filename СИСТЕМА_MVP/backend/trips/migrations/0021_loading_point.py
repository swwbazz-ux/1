from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('trips', '0020_dispatcherdutytracking_history_from'),
    ]

    operations = [
        migrations.AddField(
            model_name='trip',
            name='loading_point',
            field=models.CharField(blank=True, default='', max_length=64, verbose_name='Точка отгрузки'),
        ),
    ]
