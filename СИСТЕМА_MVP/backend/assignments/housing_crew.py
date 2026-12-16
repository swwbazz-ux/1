"""Crew drafts for the clerk's housing preparation, separate from daily plans."""

from urllib.parse import urlencode

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Q
from django.http import Http404
from django.urls import reverse
from django.utils import timezone

from settlement.models import HousingPreparation
from users.active_role import active_access_for_employee_role
from users.deputy_seats import employee_seat, seat_holder
from users.models import DeputySeat

from .crew_categories import CATEGORY_LABELS
from .models import CrewPlan, CrewPlanSlot, CrewPlanStatus
from .services import _sync_crew_draft_equipment_slots, get_or_create_crew_draft, production_work_date, update_crew_draft_slot


def housing_workspaces(*, lock=False):
    live = HousingPreparation.objects.exclude(state=HousingPreparation.State.ARCHIVED)
    if lock:
        # Serialize the ownership check with both activation and the equipment handover.
        live = live.select_for_update(of=('self',)).order_by('pk')
    boards = {board.state: board for board in live.select_related('incoming_deputy', 'outgoing_deputy')}
    return boards.get(HousingPreparation.State.ACTIVE), boards.get(HousingPreparation.State.DRAFT)


def unseated_placement_admin(employee):
    # The caller already checked the deputy session. Never inherit observer privileges.
    return bool(
        employee and active_access_for_employee_role(employee, 'admin')
        and active_access_for_employee_role(employee, 'deputy_mining_manager')
    )


def _owns_housing_crew(employee, board, *, lock=False):
    if not board.incoming_watch_seat or board.state == HousingPreparation.State.ARCHIVED:
        return False
    if lock:
        list(DeputySeat.objects.select_for_update().filter(code=board.incoming_watch_seat))
    seat = employee_seat(employee)
    return seat == board.incoming_watch_seat if seat else unseated_placement_admin(employee)


def can_open_housing_crew(access, board):
    return _owns_housing_crew(access.employee, board)


def get_housing_workspace(access, value, *, lock=False):
    if not value.isascii() or not value.isdecimal() or len(value) > 18:
        raise Http404
    boards = HousingPreparation.objects.exclude(state=HousingPreparation.State.ARCHIVED)
    if lock:
        boards = boards.select_for_update()
    board = boards.filter(pk=value).first()
    if board is None or not _owns_housing_crew(access.employee, board, lock=lock):
        raise Http404
    return board


def housing_roster(board, *, include_declined=False):
    """Return (manual candidates, confirmed arrivals) for this watch only."""
    candidates, confirmed, _ = housing_roster_with_extensions(board, include_declined=include_declined)
    return candidates, confirmed


def housing_roster_with_extensions(board, *, include_declined=False):
    """Use one snapshot of the clerk's decisions for membership and extension badges."""
    from rotations.employee_watch_profile_changes import watch_profiles_on_date
    from settlement.preparation_import import preparation_queue
    from settlement.preparation_people import _identified_ids, _personnel, preparation_excluded_people
    from .deputy_scope import _deputy_extensions

    queue = preparation_queue(board) or {}
    excluded = preparation_excluded_people(queue)
    # A previous bed alone does not confirm this arrival for the deputy.
    arrived = {seat['employee'] for seat in board.beds.values() if seat.get('employee') and not seat.get('carried')}
    carried = {seat['employee'] for seat in board.beds.values() if seat.get('carried')}
    arrived.update(carried & _identified_ids(queue.get('placed', ())))
    arrived.update(_identified_ids(queue.get('rows', ())))
    # Deferring a bed does not revoke a verified arrival in the imported roster.
    arrived.update(_identified_ids(queue.get('held', ())))
    people = set(_personnel(board).exclude(pk__in=excluded).values_list('pk', flat=True))
    profiles = watch_profiles_on_date(board.arrival_from, people)
    own = {pk for pk, profile in profiles.items()
           if profile.watch_seat and profile.watch_seat == board.incoming_watch_seat}
    extensions = _deputy_extensions(
        seat_holder(board.incoming_watch_seat), board.arrival_from, employee_ids=people, housing=board,
    )
    declined = {int(pk) for pk, decision in board.arrival_decisions.items() if decision['coming'] is False}
    arrived.update(int(pk) for pk, decision in board.arrival_decisions.items() if decision['coming'])
    candidates = own | extensions.keys()
    confirmed = ((own & arrived) | extensions.keys()) - declined
    return (candidates if include_declined else candidates - declined), confirmed, extensions


def housing_crew_member_ids(board):
    return housing_roster(board)[0]


def housing_crew_shifts(board_ids):
    shifts = {}
    slots = CrewPlanSlot.objects.filter(plan__housing_preparation_id__in=board_ids).filter(
        Q(employee__isnull=False) | Q(secondary_employee__isnull=False),
    ).values_list('plan__housing_preparation_id', 'shift_type', 'employee_id', 'secondary_employee_id')
    for board_id, shift, employee_id, secondary_id in slots:
        for person_id in (employee_id, secondary_id):
            if person_id is not None:
                shifts[board_id, person_id] = shift
    return shifts


def housing_crew_assignment_labels(board_ids):
    labels = {}
    slots = CrewPlanSlot.objects.filter(
        plan__housing_preparation_id__in=board_ids,
    ).filter(Q(employee__isnull=False) | Q(secondary_employee__isnull=False)).select_related(
        'plan', 'equipment__equipment_type',
    ).order_by('equipment_id', 'shift_type', 'pk')
    for slot in slots:
        shift = {'day': 'День', 'night': 'Ночь'}.get(slot.shift_type, '')
        label = ' · '.join(filter(None, (str(slot.equipment), shift)))
        for employee_id in (slot.employee_id, slot.secondary_employee_id):
            if employee_id:
                labels.setdefault((slot.plan.housing_preparation_id, employee_id), []).append((label, shift))
    return labels


def housing_crew_url(role_code, *, board=None):
    query = {'role': role_code}
    if board:
        query['housing'] = board.pk
    return reverse('deputy_mining_manager_placement') + '?' + urlencode(query)


@transaction.atomic
def open_housing_crew(board, *, role, actor):
    board = HousingPreparation.objects.select_for_update().get(pk=board.pk)
    if not _owns_housing_crew(actor, board, lock=True):
        raise Http404
    plan, created = CrewPlan.objects.get_or_create(
        housing_preparation=board, role=role,
        defaults={
            'work_date': board.arrival_from, 'status': CrewPlanStatus.PREPARATION,
            'created_by': actor, 'updated_by': actor,
        },
    )
    if plan.preparation_transferred_at is None:
        _sync_crew_draft_equipment_slots(plan, actor=actor, bump_version=not created)
    return plan


def check_housing_member(employee, board, *, members=None):
    if employee.pk not in (housing_crew_member_ids(board) if members is None else members):
        raise ValidationError(f'{employee.full_name} не входит в состав этой вахты на дату заезда.')


def can_transfer_housing_crew(plan, board, today):
    return (
        board.state == HousingPreparation.State.ACTIVE and today >= board.arrival_from
        and plan.preparation_transferred_at is None
    )


def housing_watch_preview(board, today):
    rows = list(CrewPlan.objects.filter(
        housing_preparation=board, status=CrewPlanStatus.PREPARATION,
    ).annotate(
        seats=Count('slots__employee') + Count('slots__secondary_employee') + Count('slots__reported_employee'),
    ).values('pk', 'version', 'seats', 'preparation_transferred_at').order_by('role_id'))
    pending = [row for row in rows if row['seats'] and row['preparation_transferred_at'] is None]
    count = sum(row['seats'] for row in pending)
    if board.state != HousingPreparation.State.ACTIVE:
        reason = 'Сначала делопроизводитель должен активировать карту расселения этой вахты.'
    elif today < board.arrival_from:
        reason = f'Перенос доступен с начала заезда, {board.arrival_from:%d.%m.%Y}.'
    elif not pending and any(row['preparation_transferred_at'] for row in rows):
        reason = 'Все подготовленные назначения уже перенесены.'
    elif not pending:
        reason = 'В плане этой вахты пока нет назначений на технику.'
    else:
        reason = ''
    return {
        'board_id': board.pk, 'assignment_count': count, 'category_count': len(pending), 'reason': reason,
        'snapshot': {
            'board': board.pk, 'revision': board.revision, 'date': today.isoformat(),
            'versions': {str(row['pk']): row['version'] for row in pending},
        },
    }


@transaction.atomic
def transfer_housing_watch(board_id, *, access, snapshot=None, legacy_plan=None):
    board = get_housing_workspace(access, str(board_id), lock=True)
    today = production_work_date()
    preview = housing_watch_preview(board, today)
    if preview['reason']:
        raise ValidationError(preview['reason'])
    versions = preview['snapshot']['versions']
    # An older installed PWA confirmed only its open category.
    if legacy_plan is not None:
        if versions != legacy_plan:
            raise ValidationError('Откройте свежую расстановку и подтвердите перенос всей вахты.', code='stale_version')
    elif snapshot != preview['snapshot']:
        raise ValidationError('План вахты изменился. Откройте перенос ещё раз.', code='stale_version')

    plans = CrewPlan.objects.select_for_update(of=('self',)).select_related('role').filter(
        housing_preparation=board, pk__in=versions,
    ).order_by('role_id')
    members = housing_crew_member_ids(board)
    for plan in plans:
        try:
            _copy_housing_category(plan, board, today, access.employee, members)
        except ValidationError as error:
            category = CATEGORY_LABELS.get(plan.role.code, plan.role.name)
            raise ValidationError(
                f'{category}. {error.messages[0]} Перенос всей вахты отменён.', code=getattr(error, 'code', None),
            ) from error
    return preview


def _copy_housing_category(plan, board, today, actor, members):
    slots = plan.slots.filter(
        Q(employee__isnull=False) | Q(secondary_employee__isnull=False) | Q(reported_employee__isnull=False),
    ).select_related('employee', 'secondary_employee', 'equipment').order_by('equipment_id', 'shift_type')
    daily, _ = get_or_create_crew_draft(role=plan.role, work_date=today, actor=actor)
    # Keep the existing approved-arrival transfer and its publication contract independent.
    from settlement.watch_arrival_transfer import transferred_project
    if transferred_project(daily):
        raise ValidationError('В текущем черновике уже есть проект заезда. Сначала завершите его.')
    targets = {(slot.equipment_id, slot.shift_type): slot for slot in daily.slots.all()}
    for slot in slots:
        if slot.reported_employee_id:
            raise ValidationError(f'Техника № {slot.equipment.garage_number}: проверьте фактическое назначение в плане вахты.')
        target = targets.get((slot.equipment_id, slot.shift_type))
        if not target:
            raise ValidationError('Состав техники изменился. Обновите подготовительную расстановку.')
        for field, position in (('employee', 'primary'), ('secondary_employee', 'secondary')):
            employee = getattr(slot, field)
            if not employee:
                continue
            check_housing_member(employee, board, members=members)
            existing = getattr(target, field + '_id')
            if (position == 'primary' and target.reported_employee_id) or existing not in (None, employee.pk):
                raise ValidationError(
                    f'Техника № {slot.equipment.garage_number}, {slot.get_shift_type_display().lower()}. '
                    'В текущем черновике место занято. Сверьте обе расстановки перед переносом.',
                    code='occupied_draft_slot',
                )
            if existing == employee.pk:
                continue
            if daily.slots.filter(Q(employee=employee) | Q(secondary_employee=employee) | Q(reported_employee=employee)).exists():
                raise ValidationError(f'{employee.full_name}: в текущем черновике уже есть другое место.')
            daily = update_crew_draft_slot(
                plan=daily, equipment=slot.equipment, shift_type=slot.shift_type, position=position,
                employee=employee, expected_version=daily.version, actor=actor,
            )
    plan.preparation_transferred_at = timezone.now()
    plan.save(update_fields=['preparation_transferred_at'])
