"""Move a primary dump-truck driver to a tractor without publishing other truck edits."""

from django.core.exceptions import ValidationError
from django.utils.crypto import salted_hmac

from users.models import AdminActionLog

from .models import AssignmentStatus, CrewPlan, CrewPlanStatus, EquipmentAssignment, WorkShiftType


MOVE = 'deputy_truck_to_tractor'


def _stamp(*values):
    return salted_hmac(MOVE, repr(values), algorithm='sha256').hexdigest()


def _stale():
    raise ValidationError('Прежнее место водителя изменилось. Обновите расстановку.', code='stale_version')


def _truck_bindings(employee_ids):
    return EquipmentAssignment.objects.within_watch().filter(
        employee_id__in=employee_ids, role__code='driver', status=AssignmentStatus.ACCEPTED,
        ended_at__isnull=True, shift__isnull=True, shift_type__in=WorkShiftType.values,
        equipment__equipment_type__name__iexact='Самосвал', equipment__is_active=True,
    )


def _place(kind, number, shift):
    return f'{kind} №{number}, ' + ('ночь' if shift == WorkShiftType.SHIFT_2 else 'день')


def _sources(plan, employee_ids, *, lock=False):
    from .services import production_work_date
    from settlement.watch_arrival_transfer import transferred_project

    if (not employee_ids or plan.role.code != 'crew_tractor' or plan.status != CrewPlanStatus.DRAFT
            or plan.housing_preparation_id or plan.work_date != production_work_date() or transferred_project(plan)):
        return
    drafts = CrewPlan.objects.filter(role__code='driver', work_date=plan.work_date,
                                    housing_preparation__isnull=True, status=CrewPlanStatus.DRAFT)
    bindings = _truck_bindings(employee_ids).select_related('equipment')
    if lock:
        drafts = drafts.select_for_update(of=('self',))
        bindings = bindings.select_for_update(of=('self',))
    draft = drafts.first()
    if draft and transferred_project(draft):
        return
    seats = {}
    if draft:
        slots = draft.slots.filter(employee_id__in=employee_ids).select_related('equipment')
        if lock:
            slots = slots.select_for_update(of=('self',))
        seats = {s.employee_id: s for s in slots}
    live = {a.employee_id: a for a in bindings}
    for pk in live.keys() | seats.keys():
        binding, seat = live.get(pk), seats.get(pk)
        if draft and (not seat or seat.baseline_employee_id != (pk if binding else None)):
            continue
        if binding and seat and (binding.equipment_id, binding.shift_type) != (seat.equipment_id, seat.shift_type):
            continue
        source = binding or seat
        token = _stamp(plan.pk, plan.version, pk, source.equipment_id, source.shift_type,
                       binding and binding.pk, draft and draft.pk, draft and draft.version)
        yield pk, source, binding, token


def move_options(plan, employee_ids):
    return {
        pk: {'truck_move': token, 'assigned_label': _place('Самосвал', source.equipment.garage_number,
                                                           source.shift_type)}
        for pk, source, _, token in _sources(plan, employee_ids)
    }


def stage_move(plan, target, employee, token, actor):
    from .services import get_or_create_crew_draft, update_crew_draft_slot

    if target.employee_id or target.reported_employee_id:
        raise ValidationError('Выберите свободное место водителя на тягаче.')
    option = next(_sources(plan, [employee.pk], lock=True), None)
    if not option or token != option[3]:
        _stale()
    _, source, binding, _ = option
    trucks, _ = get_or_create_crew_draft(role='driver', actor=actor, work_date=plan.work_date)
    seat = trucks.slots.select_for_update().filter(
        equipment_id=source.equipment_id, shift_type=source.shift_type, employee=employee,
        baseline_employee_id=employee.pk if binding else None,
    ).first()
    if not seat:
        _stale()
    update_crew_draft_slot(plan=trucks, equipment=source.equipment, shift_type=source.shift_type,
                           employee=None, expected_version=trucks.version, actor=actor)
    AdminActionLog.objects.create(
        actor=actor, action='Пересадка на тягач в черновике', action_code=MOVE,
        object_type='CrewPlan', object_id=str(plan.pk), object_repr=employee.full_name,
        old_value=_place('Самосвал', source.equipment.garage_number, source.shift_type),
        new_value=_place('Тягач', target.equipment.garage_number, target.shift_type),
        undo_payload={'employee': employee.pk, 'source': seat.pk, 'plan': trucks.pk,
                      'binding': binding and binding.pk},
    )
    return binding


def _records(plan):
    return AdminActionLog.objects.filter(action_code=MOVE, object_type='CrewPlan', object_id=str(plan.pk),
                                         reversal__isnull=True).order_by('pk')


def pending_moves(plan):
    if plan.role.code != 'crew_tractor' or plan.status != CrewPlanStatus.DRAFT:
        return {}
    records = {r.undo_payload['employee']: r for r in _records(plan)}
    if not records:
        return {}
    return {s.employee_id: (s, records[s.employee_id]) for s in
            plan.slots.filter(employee_id__in=records).select_related('employee', 'equipment').order_by('pk')}


def move_summary(plan, moves):
    if not moves:
        return None
    return {
        'token': _stamp(plan.pk, plan.version, [(s.pk, r.pk) for s, r in moves.values()]),
        'labels': [f'{s.employee.full_name} · {r.old_value} → ' +
                   _place('тягач', s.equipment.garage_number, s.shift_type) for s, r in moves.values()],
    }


def restore_removed_driver(record, actor):
    """Undo the paired removal inside the tractor draft edit transaction."""
    from .services import _crew_plan_instance

    data = record.undo_payload
    trucks = _crew_plan_instance(data['plan'], for_update=True)
    if trucks.status == CrewPlanStatus.DRAFT:
        seat = trucks.slots.select_for_update().filter(pk=data['source']).first()
        if not seat or seat.employee_id or seat.reported_employee_id:
            raise ValidationError('Прежнее место уже занято. Проверьте черновик самосвалов перед отменой.')
        seat.employee_id = data['employee']
        seat.save(update_fields=['employee'])
        trucks.version += 1
        trucks.updated_by = actor
        trucks.save(update_fields=['version', 'updated_by', 'updated_at'])
    AdminActionLog.objects.create(actor=actor, action='Отмена пересадки на тягач', action_code=MOVE + '_cancel',
                                  object_type='CrewPlan', object_id=record.object_id, reversal_of=record)


def check_truck_publication(trucks):
    tractor = CrewPlan.objects.filter(work_date=trucks.work_date, role__code='crew_tractor',
                                      status=CrewPlanStatus.DRAFT).first()
    if tractor and any(r.undo_payload['plan'] == trucks.pk for _, r in pending_moves(tractor).values()):
        raise ValidationError('Сначала подтвердите или отмените пересадку во вкладке «Тягачи».')


def publish_releases(plan, token, actor, access, effective_at):
    """Called under the tractor publication transaction, after locking its version."""
    from .crew_off_equipment_transfer import _occupants, _set_occupants
    from .deputy_scope import validate_current_roster
    from .services import _crew_plan_instance, _publish_crew_plan_once, get_or_create_crew_draft, validate_plan_crew_bookings

    moves = pending_moves(plan)
    if not moves and not token:
        return {}
    if not moves or not access or token != move_summary(plan, moves)['token']:
        raise ValidationError('Подтвердите пересадку заново во вкладке «Тягачи».', code='stale_version')
    trucks = _crew_plan_instance(next(iter(moves.values()))[1].undo_payload['plan'], for_update=True)
    if trucks.status != CrewPlanStatus.DRAFT or trucks.work_date != plan.work_date or trucks.role.code != 'driver':
        _stale()
    slots = list(trucks.slots.select_for_update().order_by('equipment_id', 'shift_type'))
    by_id = {s.pk: s for s in slots}
    live = {a.employee_id: a for a in _truck_bindings(moves).select_for_update(of=('self',))}
    isolated = {(s.equipment_id, s.shift_type): _occupants(s, baseline=True) for s in slots}
    for pk, (target, record) in moves.items():
        data = record.undo_payload
        seat = by_id.get(data['source'])
        if not seat or data['plan'] != trucks.pk or seat.employee_id == pk:
            _stale()
        validate_current_roster(actor, target.employee, plan.work_date)
        binding = live.get(pk)
        if data['binding'] != (binding and binding.pk) or seat.baseline_employee_id != (pk if binding else None):
            _stale()
        if binding:
            if (binding.equipment_id, binding.shift_type) != (seat.equipment_id, seat.shift_type):
                _stale()
            isolated[seat.equipment_id, seat.shift_type] = (None, seat.baseline_secondary_employee_id,
                                                           seat.baseline_reported_employee_id)
    if live:
        edits = {(s.equipment_id, s.shift_type): _occupants(s) for s in slots}
        _set_occupants(slots, isolated)
        released = _publish_crew_plan_once(
            plan=trucks, expected_version=trucks.version, actor=actor, actor_access=access,
            isolated_release={a.pk for a in live.values()}, effective_at=effective_at,
        )
        validate_plan_crew_bookings(released)
        draft, _ = get_or_create_crew_draft(role=trucks.role, work_date=trucks.work_date, actor=actor)
        if _set_occupants(list(draft.slots.select_for_update()), edits):
            draft.version += 1
            draft.save(update_fields=['version', 'updated_at'])
    return live
