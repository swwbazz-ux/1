from django import forms
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from users.models import Employee, EmployeeAccess

from .models import HousingPreparation, PhysicalBed, PhysicalRoom


SHIFT_LABELS = {'day': 'День', 'night': 'Ночь'}


def responsible_employees():
    return Employee.objects.filter(is_active=True, status=Employee.Status.ACTIVE).filter(
        Q(accesses__role__code__in=('deputy_mining_manager', 'site_manager'),
          accesses__is_active=True, accesses__status=EmployeeAccess.Status.ACTIVATED)
        | Q(personnel_position__name__icontains='начальника горного участка')
        | Q(personnel_position__name__icontains='начальник горного участка'),
    ).distinct().order_by('full_name', 'pk')


class PreparationSetupForm(forms.Form):
    outgoing_deputy = forms.ModelChoiceField(label='Действующая вахта', queryset=Employee.objects.none())
    incoming_deputy = forms.ModelChoiceField(label='Следующий заезд', queryset=Employee.objects.none())
    arrival_from = forms.DateField(label='Первый день заезда', widget=forms.DateInput(attrs={'type': 'date'}))
    arrival_until = forms.DateField(label='Последний день заезда', widget=forms.DateInput(attrs={'type': 'date'}))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        choices = responsible_employees()
        for field in ('outgoing_deputy', 'incoming_deputy'):
            self.fields[field].queryset = choices

    def clean(self):
        data = super().clean()
        if self.errors:
            return data
        if data['outgoing_deputy'] == data['incoming_deputy']:
            raise ValidationError('Выберите разных руководителей для действующей и следующей вахты.')
        if data['arrival_from'] > data['arrival_until']:
            raise ValidationError('Последний день заезда должен быть не раньше первого.')
        return data


class PreparationBedForm(forms.Form):
    revision = forms.IntegerField(min_value=1)
    bed = forms.CharField(max_length=64)
    employee = forms.IntegerField(min_value=1, max_value=2**63 - 1, required=False)
    shift = forms.ChoiceField(choices=list(SHIFT_LABELS.items()), required=False)


def watch_label(employee):
    return 'Вахта · ' + employee.full_name.split()[0]


def preparation_context(rooms):
    boards = {
        board.state: board for board in HousingPreparation.objects.exclude(
            state=HousingPreparation.State.ARCHIVED,
        ).select_related('outgoing_deputy', 'incoming_deputy')
    }
    draft = boards.get(HousingPreparation.State.DRAFT)
    active = boards.get(HousingPreparation.State.ACTIVE)
    current_label = (
        watch_label(draft.outgoing_deputy) if draft else watch_label(active.incoming_deputy) if active else ''
    )
    employees = Employee.objects.in_bulk({
        seat['employee'] for board in boards.values() for seat in board.beds.values()
    })
    for room in rooms:
        for bed in room.beds.all():
            bed.prepared_next = _seat_display(draft.beds.get(bed.stable_id), employees) if draft else None
            bed.prepared_active = _seat_display(active.beds.get(bed.stable_id), employees) if active else None
    return {
        'draft': draft, 'active': active, 'current_label': current_label,
        'next_label': watch_label(draft.incoming_deputy) if draft else '',
        'setup_form': PreparationSetupForm() if not draft else None,
    }


def _seat_display(seat, employees):
    employee = employees.get(seat['employee']) if seat else None
    if employee is None:
        return None
    parts = employee.full_name.split()
    return {
        'id': employee.pk, 'name': employee.full_name, 'personnel_number': employee.personnel_number or '',
        'initials': ''.join(part[0] for part in parts[:2]).upper(),
        'shift': seat['shift'], 'shift_label': SHIFT_LABELS.get(seat['shift'], 'Смена не указана'),
    }


def make_preparation(*, data, access):
    try:
        with transaction.atomic():
            return HousingPreparation.objects.create(**data, created_by=access)
    except IntegrityError as error:
        if HousingPreparation.objects.filter(state=HousingPreparation.State.DRAFT).exists():
            raise ValidationError('Карта следующего заезда уже создана. Откройте её в шапке.') from error
        raise


@transaction.atomic
def assign_preparation_bed(*, board_id, data):
    board = HousingPreparation.objects.select_for_update().filter(
        pk=board_id, state=HousingPreparation.State.DRAFT,
    ).first()
    if not board or board.revision != data['revision']:
        raise ValidationError('Карта изменилась в другой вкладке. Обновите её и повторите.')
    code = data['bed']
    if not PhysicalBed.objects.filter(
        stable_id=code, room__dormitory__number__in=('5', '6'), room__dormitory__is_active=True,
        room__dormitory__kind='own', room__transfer_status=PhysicalRoom.TransferStatus.TRANSFERRED,
    ).exists():
        raise ValidationError('Койка недоступна на плане подготовки.')
    employee = None
    if data['employee']:
        employee = Employee.objects.filter(
            pk=data['employee'], is_active=True, status=Employee.Status.ACTIVE,
        ).first()
        if employee is None:
            raise ValidationError('Выберите действующего сотрудника из справочника.')
        if any(seat['employee'] == employee.pk for key, seat in board.beds.items() if key != code):
            raise ValidationError('Этот сотрудник уже есть на другой койке в плане.')
    new_seat = {'employee': employee.pk, 'shift': data['shift']} if employee else None
    if board.beds.get(code) != new_seat:
        if new_seat:
            board.beds[code] = new_seat
        else:
            board.beds.pop(code, None)
        board.revision += 1
        board.save(update_fields=['beds', 'revision'])
    return board, _seat_display(new_seat, {employee.pk: employee} if employee else {})


@transaction.atomic
def activate_preparation(*, board_id, revision, access):
    boards = list(HousingPreparation.objects.select_for_update().exclude(
        state=HousingPreparation.State.ARCHIVED,
    ).order_by('pk'))
    board = next((board for board in boards if board.pk == board_id), None)
    if board and board.state == HousingPreparation.State.ACTIVE and board.revision == revision + 1:
        return board
    if not board or board.state != HousingPreparation.State.DRAFT or board.revision != revision:
        raise ValidationError('Подготовительная карта изменилась. Откройте свежую версию.')
    if not board.beds:
        raise ValidationError('Добавьте жильцов на подготовительную карту.')
    HousingPreparation.objects.filter(state=HousingPreparation.State.ACTIVE).update(
        state=HousingPreparation.State.ARCHIVED,
    )
    board.state = HousingPreparation.State.ACTIVE
    board.revision += 1
    board.activated_at = timezone.now()
    board.activated_by = access
    board.save(update_fields=['state', 'revision', 'activated_at', 'activated_by'])
    return board
