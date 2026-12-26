from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('users', '0035_employee_application_settings')]

    operations = [
        migrations.AddField(
            model_name='employeeaccess',
            name='mechanic_office',
            field=models.BooleanField(
                'Кабинет старшего механика', default=False, db_default=False, editable=False,
            ),
        ),
    ]
