from collections import Counter
from hashlib import sha256

from django.db import migrations, models
from django.db.models.deletion import PROTECT


# The original deputies were matched by both their personnel number and normalized full name.
HISTORICAL_SEATS = {
    '660112ee99e947cc8162b7d7ce55f4e6925a37e61e2e03e05b39833ad9df786c': 'a',
    '715f708a9e6c05675b70bcbb7fdc9f10fcfa2728f141d19f90da63467c632bfe': 'b',
}


def populate_watch_seats(apps, schema_editor):
    alias = schema_editor.connection.alias
    Board = apps.get_model('settlement', 'HousingPreparation')
    Seat = apps.get_model('users', 'DeputySeat')
    Employee = apps.get_model('users', 'Employee')
    boards = Board.objects.using(alias)
    if not boards.exists():
        return
    assigned = dict(Seat.objects.using(alias).filter(
        employee__is_active=True, employee__status='active',
    ).values_list('employee_id', 'code'))
    confirmed = {}
    counts = Counter()
    for pk, number, name in Employee.objects.using(alias).values_list('pk', 'personnel_number', 'full_name').iterator():
        number = (number or '').strip()
        if not number:
            continue
        counts[number] += 1
        identity = number + '|' + ' '.join(name.casefold().split())
        seat = HISTORICAL_SEATS.get(sha256(identity.encode()).hexdigest())
        if seat:
            confirmed[pk] = (number, seat)
    for board in boards.select_related('outgoing_deputy', 'incoming_deputy').iterator():
        seats = []
        for pk in (board.outgoing_deputy_id, board.incoming_deputy_id):
            if pk in confirmed:
                number, seat = confirmed[pk]
                seats.append(seat if counts[number] == 1 else '')
            else:
                seats.append(assigned.get(pk, '') if board.state != 'archived' else '')
        if seats[0] and seats[0] == seats[1]:
            # The outgoing and incoming crews cannot occupy one permanent seat.
            seats = ['', '']
        boards.filter(pk=board.pk).update(
            outgoing_watch_seat=seats[0], incoming_watch_seat=seats[1],
            outgoing_deputy_name=board.outgoing_deputy.full_name if board.outgoing_deputy_id else '',
            incoming_deputy_name=board.incoming_deputy.full_name if board.incoming_deputy_id else '',
        )


class Migration(migrations.Migration):
    dependencies = [
        ('settlement', '0033_housing_preparation'),
        ('users', '0032_deputy_seats'),
    ]
    operations = [
        migrations.AddField(
            model_name='housingpreparation', name='outgoing_watch_seat',
            field=models.CharField(max_length=1, blank=True, default='', db_default=''),
        ),
        migrations.AddField(
            model_name='housingpreparation', name='incoming_watch_seat',
            field=models.CharField(max_length=1, blank=True, default='', db_default=''),
        ),
        migrations.AddField(
            model_name='housingpreparation', name='outgoing_deputy_name',
            field=models.CharField(max_length=255, blank=True, default='', db_default=''),
        ),
        migrations.AddField(
            model_name='housingpreparation', name='incoming_deputy_name',
            field=models.CharField(max_length=255, blank=True, default='', db_default=''),
        ),
        migrations.AlterField(
            model_name='housingpreparation', name='outgoing_deputy',
            field=models.ForeignKey('users.Employee', on_delete=PROTECT, related_name='+', blank=True, null=True),
        ),
        migrations.AlterField(
            model_name='housingpreparation', name='incoming_deputy',
            field=models.ForeignKey('users.Employee', on_delete=PROTECT, related_name='+', blank=True, null=True),
        ),
        migrations.AddConstraint(
            model_name='housingpreparation',
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(incoming_watch_seat__in=('', 'a', 'b'), outgoing_watch_seat__in=('', 'a', 'b'))
                    & (models.Q(incoming_watch_seat='') | ~models.Q(incoming_watch_seat=models.F('outgoing_watch_seat')))
                    & (models.Q(incoming_deputy__isnull=False) | ~models.Q(incoming_watch_seat=''))
                    & (models.Q(outgoing_deputy__isnull=False) | ~models.Q(outgoing_watch_seat=''))
                ),
                name='housing_preparation_valid_watch_seats',
            ),
        ),
        migrations.RunPython(populate_watch_seats, migrations.RunPython.noop),
    ]
