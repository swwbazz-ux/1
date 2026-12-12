from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('settlement', '0034_housing_watch_seats')]
    operations = [
        migrations.AddField(
            model_name='housingpreparation',
            name='arrival_decisions',
            field=models.JSONField(default=dict, db_default={}, editable=False),
        ),
    ]
