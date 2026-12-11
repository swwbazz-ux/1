from collections import Counter
from hashlib import sha256

from django.db import migrations, models
from django.utils import timezone


# The previous release identified exactly these two people by number and full name.
# Historical mapping is deliberately frozen here. Replacements use the seat itself.
INITIAL_SEATS = {
    '660112ee99e947cc8162b7d7ce55f4e6925a37e61e2e03e05b39833ad9df786c': 'a',
    '715f708a9e6c05675b70bcbb7fdc9f10fcfa2728f141d19f90da63467c632bfe': 'b',
}


def seed_seats(apps, schema_editor):
    using = schema_editor.connection.alias
    employees = apps.get_model('users', 'Employee').objects.using(using)
    seats = apps.get_model('users', 'DeputySeat').objects.using(using)
    active = employees.filter(is_active=True, status='active').values_list(
        'pk', 'personnel_number', 'full_name', 'hired_at', 'dismissed_at',
    )
    today = timezone.localdate()
    numbers, matches = Counter(), {}
    for pk, number, name, hired, dismissed in active.iterator():
        number = (number or '').strip()
        if not number:
            continue
        numbers[number] += 1
        identity = f'{number}|{" ".join(name.casefold().split())}'
        code = INITIAL_SEATS.get(sha256(identity.encode()).hexdigest())
        if code and not (hired and hired > today or dismissed and dismissed < today):
            matches[code] = pk, number
    for code in ('a', 'b'):
        seat, _ = seats.get_or_create(code=code)
        if seat.employee_id or seat.revision or code not in matches:
            continue
        pk, number = matches[code]
        if numbers[number] == 1 and not seats.filter(employee_id=pk).exists():
            seats.filter(pk=code, employee__isnull=True, revision=0).update(employee_id=pk, revision=1)


def install_vacancy_trigger(apps, schema_editor):
    # HR entry points include bulk updates. Release the seat inside the same write as
    # the dismissal so a subsequent rehire cannot silently regain the deputy's scope.
    release = """
        UPDATE users_deputyseat SET employee_id = NULL, revision = revision + 1
        WHERE employee_id = NEW.id;
    """
    inactive = """(NOT NEW.is_active OR NEW.status <> 'active'
        OR NEW.dismissed_at < CURRENT_DATE OR OLD.dismissed_at < CURRENT_DATE)"""
    if schema_editor.connection.vendor == 'postgresql':
        schema_editor.execute(f"""
            CREATE FUNCTION users_release_deputy_seat() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN {release} RETURN NEW; END; $$
        """)
        schema_editor.execute(f"""
            CREATE TRIGGER users_deputy_seat_after_dismissal
            AFTER UPDATE OF is_active, status, dismissed_at ON users_employee
            FOR EACH ROW WHEN {inactive} EXECUTE FUNCTION users_release_deputy_seat()
        """)
    elif schema_editor.connection.vendor == 'sqlite':
        schema_editor.execute(f"""
            CREATE TRIGGER users_deputy_seat_after_dismissal
            AFTER UPDATE OF is_active, status, dismissed_at ON users_employee
            FOR EACH ROW WHEN {inactive} BEGIN {release} END
        """)


def remove_vacancy_trigger(apps, schema_editor):
    if schema_editor.connection.vendor == 'postgresql':
        schema_editor.execute('DROP TRIGGER users_deputy_seat_after_dismissal ON users_employee')
        schema_editor.execute('DROP FUNCTION users_release_deputy_seat()')
    elif schema_editor.connection.vendor == 'sqlite':
        schema_editor.execute('DROP TRIGGER users_deputy_seat_after_dismissal')


class Migration(migrations.Migration):
    dependencies = [('users', '0031_personnel_position_requires_equipment')]

    operations = [
        migrations.CreateModel(
            name='DeputySeat',
            fields=[
                ('code', models.CharField(max_length=1, primary_key=True, serialize=False, verbose_name='Код места')),
                ('employee', models.OneToOneField(blank=True, null=True, on_delete=models.SET_NULL,
                                                  related_name='deputy_seat', to='users.employee',
                                                  verbose_name='Сотрудник')),
                ('revision', models.PositiveBigIntegerField(db_default=0, default=0, verbose_name='Версия назначения')),
            ],
            options={
                'verbose_name': 'Должность заместителя начальника участка',
                'verbose_name_plural': 'Должности заместителей начальника участка',
                'constraints': [
                    models.CheckConstraint(condition=models.Q(code__in=('a', 'b')), name='users_deputy_seat_valid_code'),
                ],
            },
        ),
        migrations.RunPython(seed_seats, migrations.RunPython.noop),
        migrations.RunPython(install_vacancy_trigger, remove_vacancy_trigger),
    ]
