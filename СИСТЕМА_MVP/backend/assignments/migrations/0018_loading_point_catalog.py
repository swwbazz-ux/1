import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('assignments', '0017_loading_point'),
        ('references', '0013_loading_point_catalog'),
    ]

    operations = [
        migrations.AddField(
            model_name='excavatorplacement',
            name='loading_point_ref',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='excavator_placements', to='references.loadingpoint', verbose_name='Точка отгрузки'),
        ),
    ]
