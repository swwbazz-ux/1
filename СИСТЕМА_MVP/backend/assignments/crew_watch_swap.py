"""Archive the outgoing watch and publish the incoming fleet as one handover."""
import json
from datetime import date

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.http import Http404
from django.utils import timezone
from django.utils.crypto import salted_hmac

from references.models import Equipment
from settlement.models import HousingPreparation
from users.deputy_seats import employee_seat
from users.models import AdminActionLog, Employee, Role

from .crew_categories import CATEGORY_LABELS
from .crew_shift_swap import OCCUPANT_FIELDS
from .housing_crew import (
    get_housing_workspace, housing_crew_member_ids, housing_roster_with_extensions, housing_watch_preview,
    open_housing_crew, unseated_placement_admin,
)
from .models import CrewPlan, CrewPlanSlot, CrewPlanStatus
from .off_equipment import blocked_off_equipment_ids, validate_off_equipment_assignment
from .services import (
    _validate_crew_employee, crew_export_slots, get_or_create_crew_draft, production_work_date,
    publish_crew_handover, validate_employee_equipment_organization,
)


SWAP_ACTION = 'deputy_crew_watches_swapped'


def saved_handover(board):
    if not board or board.state != HousingPreparation.State.ACTIVE:
        return None
    return AdminActionLog.objects.filter(
        action_code=SWAP_ACTION, object_type='HousingPreparation', object_id=str(board.pk),
    ).order_by('-pk').first()


def can_view_return(employee, board):
    seat = employee_seat(employee)
    return seat == board.outgoing_watch_seat if seat else unseated_placement_admin(employee)


def pending_handover(board):
    return bool(board and board.crew_plans.filter(
        preparation_transferred_at__isnull=True,
    ).filter(
        Q(slots__employee__isnull=False) | Q(slots__secondary_employee__isnull=False)
        | Q(slots__reported_employee__isnull=False),
    ).exists())


def _rows(slots):
    return sorted([
        [s.equipment_id, s.shift_type, s.employee_id, s.secondary_employee_id, s.reported_employee_id]
        for s in slots
    ])


def _count(rows):
    return sum(bool(person) for row in rows for person in row[2:])


def _stale():
    return ValidationError('Расстановка изменилась. Проверьте обе вахты и повторите обмен.', code='stale_version')


def _inspect(board, access, today, *, lock=False):
    from settlement.watch_arrival_transfer import transferred_project

    preview = housing_watch_preview(board, today)
    if preview['reason']:
        return preview, None
    prepared = board.crew_plans.select_related('role').order_by('role_id')
    drafts = CrewPlan.objects.filter(
        work_date=today, status=CrewPlanStatus.DRAFT, role__code__in=CATEGORY_LABELS,
    ).order_by('role_id')
    if lock:
        prepared = prepared.select_for_update(of=('self',))
        drafts = drafts.select_for_update()
    prepared = list(prepared)
    roles = list(Role.objects.filter(code__in=CATEGORY_LABELS, is_active=True).order_by('pk'))
    daily = {plan.role_id: plan for plan in drafts}
    if not board.outgoing_watch_seat or not board.incoming_watch_seat:
        raise ValidationError('Сначала укажите обе вахты на карте расселения.')
    if any(plan.preparation_transferred_at for plan in prepared) or saved_handover(board):
        raise ValidationError('Часть плана уже переносили. Повторный обмен может затереть изменения.')
    if any(transferred_project(plan) for plan in daily.values()):
        raise ValidationError('В рабочем черновике есть проект заезда. Сначала завершите его.')
    role_ids = {role.pk for role in roles}
    if daily.keys() - role_ids or any(plan.role_id not in role_ids for plan in prepared):
        raise ValidationError('Состав категорий техники изменился. Проверьте обе вахты.')

    # Include inherited seats even when no one opened this category today. GET never creates drafts.
    outgoing, incoming = {}, {}
    for role in roles:
        draft = daily.get(role.pk)
        slots = list(draft.slots.all()) if draft else []
        projected = crew_export_slots(draft or CrewPlan(work_date=today, role=role), slots)
        outgoing[role.code] = _rows(projected)
        keys = {(row[0], row[1]) for row in outgoing[role.code]}
        if any((s.equipment_id, s.shift_type) not in keys and
               any(getattr(s, key) for key in OCCUPANT_FIELDS) for s in slots):
            raise ValidationError(f'{CATEGORY_LABELS[role.code]}. Проверьте назначения на выбывшей технике.')
    for plan in prepared:
        incoming[plan.role.code] = _rows(plan.slots.all())
    preview.update(
        publish_all=True,
        equipment_count=sum(len({row[0] for row in rows}) for rows in outgoing.values()),
        incoming=board.incoming_watch_short_name,
        outgoing=board.watch_leader_name(incoming=False, short=True),
        outgoing_count=sum(map(_count, outgoing.values())),
        emptied=[CATEGORY_LABELS[code] for code, rows in outgoing.items()
                 if _count(rows) and not _count(incoming.get(code, []))],
    )
    state = [
        access.pk, preview, [[p.pk, p.version] for p in (*prepared, *daily.values())],
        outgoing, incoming,
    ]
    preview['snapshot'] = salted_hmac(
        SWAP_ACTION, json.dumps(state, sort_keys=True), algorithm='sha256',
    ).hexdigest()
    return preview, (roles, prepared, daily, outgoing, incoming)


def preview_watch_swap(board, access):
    preview, _ = _inspect(board, access, production_work_date())
    return preview


@transaction.atomic
def swap_crew_watches(board_id, *, access, snapshot):
    board = get_housing_workspace(access, str(board_id), lock=True)
    today = production_work_date()
    preview, context = _inspect(board, access, today, lock=True)
    if preview['reason']:
        raise ValidationError(preview['reason'])
    if snapshot != preview['snapshot']:
        raise _stale()
    roles, prepared, daily, outgoing, incoming = context
    targets = {}
    for role in roles:
        plan, created = get_or_create_crew_draft(role=role, work_date=today, actor=access.employee)
        if created != (role.pk not in daily) or (not created and plan.pk != daily[role.pk].pk):
            raise _stale()
        slots = list(plan.slots.select_for_update(of=('self',)).select_related('equipment').order_by('pk'))
        if _rows(slots) != outgoing[role.code]:
            raise _stale()
        daily[role.pk] = plan
        targets[role.code] = {(s.equipment_id, s.shift_type): s for s in slots}

    people = [person for rows in incoming.values() for row in rows for person in row[2:] if person]
    if not people or len(people) != len(set(people)):
        raise ValidationError('Проверьте план вахты. Есть повторные назначения или нет экипажей.')
    employees = Employee.objects.select_for_update(of=('self',)).select_related(
        'contractor_organization',
    ).order_by('pk').in_bulk(people)
    if len(employees) != len(people):
        raise _stale()
    members = housing_crew_member_ids(board)
    validate_off_equipment_assignment(today, people)

    # Empty incoming seats must explicitly replace the old ones, even on unopened tabs.
    CrewPlanSlot.objects.filter(plan_id__in=[plan.pk for plan in daily.values()]).update(
        **dict.fromkeys(OCCUPANT_FIELDS),
    )
    changes = []
    for role in roles:
        for machine, shift, primary, secondary, reported in incoming.get(role.code, []):
            if not (primary or secondary or reported):
                continue
            target = targets[role.code].get((machine, shift))
            if not target:
                raise ValidationError(f'{CATEGORY_LABELS[role.code]}. Проверьте технику и фактические назначения.')
            for pk, position in ((primary, 'primary'), (secondary, 'secondary'), (reported, 'reported')):
                if not pk:
                    continue
                person = employees[pk]
                if pk not in members:
                    raise ValidationError(f'{person.full_name} не входит в состав этой вахты. Обмен отменён.')
                try:
                    if position == 'reported':
                        if not person.is_active or person.status != Employee.Status.ACTIVE:
                            raise ValidationError('Сотрудник неактивен.')
                    else:
                        # The publisher checks live bookings after releasing the outgoing watch.
                        _validate_crew_employee(person, role, position=position, check_live_booking=False)
                    validate_employee_equipment_organization(person, target.equipment)
                except ValidationError as error:
                    raise ValidationError(f'{person.full_name}. {error.messages[0]} Обмен отменён.') from error
            target.employee_id, target.secondary_employee_id, target.reported_employee_id = primary, secondary, reported
            changes.append(target)
    CrewPlanSlot.objects.bulk_update(changes, OCCUPANT_FIELDS)
    now = timezone.now()
    for plan in daily.values():
        plan.version += 1
        plan.updated_by = access.employee
        plan.updated_at = now
    CrewPlan.objects.bulk_update(list(daily.values()), ['version', 'updated_by', 'updated_at'])
    CrewPlan.objects.filter(pk__in=[p.pk for p in prepared]).update(preparation_transferred_at=now)
    # The outgoing crew belongs to this handover, even before the clerk knows the next arrival date.
    receipt = AdminActionLog.objects.create(
        actor=access.employee, action='Обмен расстановок вахт', action_code=SWAP_ACTION,
        object_type='HousingPreparation', object_id=str(board.pk), object_repr=f'{today:%d.%m.%Y}',
        old_value=preview['outgoing'], new_value=preview['incoming'],
        undo_payload={'date': today.isoformat(), 'seat': board.outgoing_watch_seat, 'rows': outgoing},
    )
    publish_crew_handover(daily.values(), access=access, receipt=receipt)
    return preview


@transaction.atomic
def open_watch_draft(board, *, role, actor, previous):
    """Initialize a brand-new returning plan once, never re-fill a seat removed by the deputy."""
    board = HousingPreparation.objects.select_for_update().get(pk=board.pk)
    if saved_handover(board):
        raise Http404
    first_open = board.state == board.State.DRAFT and not board.crew_plans.exists()
    selected = open_housing_crew(board, role=role, actor=actor)
    if not first_open or not previous or (
        board.outgoing_watch_seat != previous.incoming_watch_seat
        or board.incoming_watch_seat != previous.outgoing_watch_seat
        or board.arrival_from <= previous.arrival_from
    ):
        return selected
    receipt = saved_handover(previous)
    if not receipt or receipt.undo_payload['seat'] != board.incoming_watch_seat:
        return selected
    _, confirmed, extensions = housing_roster_with_extensions(board)
    available = confirmed - extensions.keys() - blocked_off_equipment_ids(max(board.arrival_from, production_work_date()))
    people = Employee.objects.filter(
        Employee.work_eligibility_q(board.arrival_from), is_active=True, status=Employee.Status.ACTIVE,
    ).select_related('contractor_organization', 'base_specialization', 'personnel_position').in_bulk(available)
    changes = []
    for category in Role.objects.filter(is_active=True, code__in=CATEGORY_LABELS).order_by('pk'):
        rows = receipt.undo_payload['rows'].get(category.code, [])
        if not any(primary in people or second in people for _, _, primary, second, _ in rows):
            continue
        plan = selected if role.pk == category.pk else open_housing_crew(board, role=category, actor=actor)
        slots = {(s.equipment_id, s.shift_type): s for s in plan.slots.select_related('equipment')}
        for machine, shift, primary, second, _ in rows:
            slot = slots.get((machine, shift))
            if not slot or not slot.equipment.is_own:
                continue
            for pk, position, field in ((primary, 'primary', 'employee'), (second, 'secondary', 'secondary_employee')):
                if pk not in people:
                    continue
                try:
                    _validate_crew_employee(people[pk], category, position=position, check_live_booking=False)
                    validate_employee_equipment_organization(people[pk], slot.equipment)
                except ValidationError:
                    continue
                setattr(slot, field, people.pop(pk))
            if slot.employee_id or slot.secondary_employee_id:
                changes.append(slot)
    if changes:
        CrewPlanSlot.objects.bulk_update(changes, ['employee', 'secondary_employee'])
    return selected


def saved_crew(board, receipt, employee, role):
    if not receipt or not can_view_return(employee, board) or receipt.undo_payload['seat'] != board.outgoing_watch_seat:
        raise Http404
    rows = receipt.undo_payload['rows'].get(role.code, [])
    machines = Equipment.objects.select_related('equipment_type', 'model', 'contractor_organization').in_bulk(
        {row[0] for row in rows},
    )
    people = Employee.objects.select_related('personnel_position', 'base_specialization', 'work_schedule').in_bulk(
        {pk for row in rows for pk in row[2:] if pk},
    )
    plan = CrewPlan(role=role, work_date=date.fromisoformat(receipt.undo_payload['date']),
                    updated_at=receipt.created_at, status=CrewPlanStatus.SUPERSEDED)
    slots = [CrewPlanSlot(
        plan=plan, equipment=machines[machine], shift_type=shift,
        employee=people.get(primary), secondary_employee=people.get(second), reported_employee=people.get(reported),
        baseline_employee=people.get(primary), baseline_secondary_employee=people.get(second),
        baseline_reported_employee=people.get(reported),
    ) for machine, shift, primary, second, reported in rows if machine in machines]
    return plan, slots
