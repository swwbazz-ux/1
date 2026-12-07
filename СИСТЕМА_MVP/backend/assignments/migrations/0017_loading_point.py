from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('assignments', '0016_assignment_watch_period'),
    ]

    operations = [
        migrations.AddField(
            model_name='excavatorplacement',
            name='loading_point',
            field=models.CharField(blank=True, default='', max_length=64, verbose_name='Точка отгрузки'),
        ),
    ]
