"""Команды расстановки техники на Диспетчерском пульте."""

from functools import partial

from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from .tablet_control import command_time

from assignments.command_guards import (
    ClientActionPayloadConflict,
    ClientActionRequired,
    begin_client_action,
    complete_client_action,
)
from assignments.complex_transfer import (
    RESTORE_ACTION, TRANSFER_ACTION, TRANSFER_STATE_KEY, deactivate_complex_transfer,
    open_complex_transfers, remaining_transfer_assignments,
)
from assignments.models import AssignmentStatus, ExcavatorPlacement, HaulAssignment, HaulAssignmentAction
from .dispatcher_dashboard_projection import dispatcher_complex_label
from assignments.services import (
    FreeBucketStateConflict,
    HaulAssignmentStateConflict,
    projected_haul_assignments,
    projected_haul_assignments_for_excavator,
    schedule_haul_assignment,
    schedule_haul_release,
    validate_projected_excavator_state,
)
from core.models import lock_production_state
from references.models import Equipment

from .dispatcher_guards import (
    dispatcher_access_from_request,
    dispatcher_client_action_error,
    dispatcher_json_payload,
    dispatcher_shift_required_response,
)
from .dispatcher_duty import workplace_actor_access
from .tablet_control import get_control_shift
from .loading_source import loading_fields_label, missing_excavator_loading_fields
from .models import DispatcherActionType


class ExcavatorLoadingSettingsRequired(ValidationError):
    pass


def assignment_loading_placement(excavator):
    return (
        ExcavatorPlacement.objects.select_for_update(of=('self',))
        .select_related('work_rock_type', 'work_dump_point', 'loading_point_ref')
        .prefetch_related('dump_point_settings__dump_point')
        .filter(excavator=excavator)
        .first()
    )


def require_assignment_loading_settings(excavator, placement):
    missing = missing_excavator_loading_fields(placement)
    if missing:
        label = loading_fields_label(missing)
        raise ExcavatorLoadingSettingsRequired(
            f'{dispatcher_complex_label(excavator)} недоступен для новых назначений. '
            f'Заполните настройки погрузки. Не указаны: {label}.'
        )


def required_assignment_state_id(payload):
    if 'expected_assignment_state_id' not in payload:
        raise ClientActionRequired(
            'Экран открыт в старой версии. Обновите пульт перед изменением расстановки.'
        )
    try:
        value = int(payload.get('expected_assignment_state_id'))
    except (TypeError, ValueError):
        raise ClientActionRequired('Некорректная версия назначения. Обновите пульт.')
    if value < 0:
        raise ClientActionRequired('Некорректная версия назначения. Обновите пульт.')
    return value


def required_projected_assignment_states(payload):
    if 'expected_assignment_states' not in payload:
        raise ClientActionRequired(
            'Экран открыт в старой версии. Обновите пульт перед массовым действием.'
        )
    return payload.get('expected_assignment_states')


def assignment_duty_detail(truck, previous_id, destination, created, *, promoted=False):
    # The optimistic guard verified this exact previous assignment inside the transaction.
    previous = HaulAssignment.objects.select_related('excavator').filter(pk=previous_id, truck=truck).first() if previous_id else None
    source = dispatcher_complex_label(previous.excavator) if previous and previous.action == HaulAssignmentAction.ASSIGN else 'Гараж'
    target = dispatcher_complex_label(destination) if destination else 'Гараж'
    result = 'Ожидает подтверждения' if created else 'Без изменений'
    if promoted:
        result = 'Свободный ковш заменён постоянным назначением'
    return f'Самосвал № {truck.garage_number} · {source} → {target} · {result}'


def execute_dispatcher_move_excavator(
    request,
    *,
    lock_mutation_access,
    action_logger,
    equipment_label,
):
    access = dispatcher_access_from_request(request)
    if not access:
        return JsonResponse({'ok': False, 'error': 'Нет доступа к диспетчерскому пульту.'}, status=403)
    access = lock_mutation_access(request, access)
    if not access:
        return JsonResponse(
            {
                'ok': False,
                'error': 'Роль неактивна — доступен только просмотр',
                'code': 'inactive_role',
            },
            status=409,
        )
    shift_error = dispatcher_shift_required_response(access, request)
    if shift_error:
        return shift_error
    return apply_dispatcher_move_excavator(
        access,
        dispatcher_json_payload(request),
        shift=get_control_shift(access, request),
        now=command_time(request),
        recorded_at=getattr(request, 'field_verified_occurred_at', None),
        action_logger=partial(action_logger, request=request),
        equipment_label=equipment_label,
        assigned_by=workplace_actor_access(request, access).employee,
    )


def apply_dispatcher_move_excavator(access, payload, *, shift, now, recorded_at, action_logger, equipment_label,
                                    assigned_by=None):
    try:
        client_action_id, signature, repeated_response = begin_client_action(
            employee=access.employee,
            action_type='dispatcher_move_excavator',
            payload=payload,
        )
    except (ClientActionRequired, ClientActionPayloadConflict) as error:
        return dispatcher_client_action_error(payload, error)
    if repeated_response is not None:
        return JsonResponse(repeated_response)
    lock_production_state()
    excavator = get_object_or_404(
        Equipment.objects.select_for_update().select_related('equipment_type'),
        id=payload.get('excavator_id'),
        equipment_type__name__icontains='Экскаватор',
        is_active=True,
    )
    zone = payload.get('zone')
    if zone not in {ExcavatorPlacement.Zone.ACTIVE, ExcavatorPlacement.Zone.INACTIVE}:
        return JsonResponse({'ok': False, 'error': 'Некорректная зона экскаватора.'}, status=400)

    placement = (
        ExcavatorPlacement.objects.select_for_update()
        .filter(excavator=excavator)
        .first()
    )
    actual_zone = placement.zone if placement else ExcavatorPlacement.Zone.INACTIVE
    expected_zone = str(payload.get('expected_zone') or '').strip()
    if not expected_zone:
        return dispatcher_client_action_error(
            payload,
            ClientActionRequired('Экран открыт в старой версии. Обновите пульт.'),
        )
    if expected_zone != actual_zone:
        return dispatcher_client_action_error(
            payload,
            HaulAssignmentStateConflict(
                expected_state_id=expected_zone,
                actual_state_id=actual_zone,
            ),
            code='state_conflict',
        )
    if not placement:
        placement = ExcavatorPlacement.objects.create(excavator=excavator)

    scheduled_assignments = []
    if zone == ExcavatorPlacement.Zone.INACTIVE:
        try:
            expected_states = required_projected_assignment_states(payload)
            current_assignments = projected_haul_assignments_for_excavator(
                excavator,
                for_update=True,
            )
            validate_projected_excavator_state(current_assignments, expected_states)
            for current_assignment in current_assignments:
                assignment, _ = schedule_haul_release(
                    truck=current_assignment.truck,
                    assigned_by=assigned_by or access.employee,
                    now=now,
                    recorded_at=recorded_at,
                    expected_state_id=current_assignment.id,
                )
                if assignment:
                    scheduled_assignments.append(assignment)
        except (ClientActionRequired, HaulAssignmentStateConflict) as error:
            return dispatcher_client_action_error(payload, error, code='state_conflict')

    placement.zone = zone
    placement.changed_by = access.employee
    placement.save(update_fields=['zone', 'changed_by', 'changed_at'])
    if recorded_at is not None:
        ExcavatorPlacement.objects.filter(pk=placement.pk).update(changed_at=recorded_at)

    if zone == ExcavatorPlacement.Zone.INACTIVE:
        scheduled = len(scheduled_assignments)
        summary = f'{equipment_label(excavator)} возвращен в гараж, снятие назначений ожидает ({scheduled} самосв.)'
    else:
        scheduled = 0
        summary = f'{equipment_label(excavator)} переведен в активную смену'

    action_logger(
        actor=access.employee, access=access,
        action_type=DispatcherActionType.CANCEL_ASSIGNMENT,
        target_summary=summary,
        duty_detail='Самосвалы: ' + ', '.join(equipment_label(a.truck) for a in scheduled_assignments) if scheduled_assignments else '',
    )
    response_payload = {
        'ok': True,
        'scheduled': scheduled,
        'assignment_state_ids': {
            str(item.truck_id): item.id for item in scheduled_assignments
        },
        'client_action_id': client_action_id,
    }
    complete_client_action(
        employee=access.employee,
        shift=shift,
        action_type='dispatcher_move_excavator',
        client_action_id=client_action_id,
        signature=signature,
        response_payload=response_payload,
    )
    return JsonResponse(response_payload)


@transaction.atomic
def change_complex_truck_assignments(payload, *, access, assigned_by, now, action_logger, equipment_label):
    active_excavators = Equipment.objects.select_for_update(of=('self',)).filter(
        equipment_type__name__icontains='Экскаватор', is_active=True,
        excavator_placement__zone=ExcavatorPlacement.Zone.ACTIVE,
    )
    source = get_object_or_404(active_excavators, pk=payload['excavator_id'])
    projected = projected_haul_assignments(for_update=True)
    source_assignments = [
        item for item in projected.values()
        if item.excavator_id == source.id and item.action == HaulAssignmentAction.ASSIGN
    ]
    snapshots = open_complex_transfers([source.pk])
    returning = payload['action'] == 'restore_complex'
    if returning:
        snapshot = snapshots.first()
        if source_assignments or not snapshot or str(snapshot.pk) != str(payload['transfer_id']):
            raise ClientActionRequired('Расстановка изменилась. Массовый возврат больше недоступен.')
        assignments = remaining_transfer_assignments(snapshot, projected)
        if not assignments:
            raise ClientActionRequired('Самосвалы уже переназначены. Возвращать нечего.')
        origin = Equipment.objects.get(pk=snapshot.response_payload[TRANSFER_STATE_KEY]['target_id'])
        destination = source
    else:
        origin = source
        destination = get_object_or_404(active_excavators.exclude(pk=source.pk), pk=payload['target_excavator_id'])
        validate_projected_excavator_state(source_assignments, required_projected_assignment_states(payload))
        if not source_assignments:
            raise ClientActionRequired('В комплексе нет назначенных самосвалов.')
        assignments = source_assignments

    require_assignment_loading_settings(destination, assignment_loading_placement(destination))
    if returning:
        deactivate_complex_transfer(snapshot)

    new_assignments = []
    for assignment in assignments:
        result, _ = schedule_haul_assignment(
            truck=assignment.truck, excavator=destination, assigned_by=assigned_by,
            now=now, expected_state_id=assignment.id,
        )
        new_assignments.append(result)
    state = None
    if not returning:
        for previous in snapshots:
            deactivate_complex_transfer(previous)
        state = {
            'source_id': source.id, 'target_id': destination.id,
            'assignment_ids': [item.pk for item in new_assignments], 'available': True,
        }
    verb = 'возвращены' if returning else 'переведены'
    action_logger(
        actor=access.employee, access=access,
        action_type=DispatcherActionType.CANCEL_ASSIGNMENT,
        target_summary=f'{equipment_label(origin)} → {equipment_label(destination)}: {verb} самосвалы ({len(new_assignments)})',
    )
    return len(new_assignments), state


def execute_dispatcher_assign_truck(
    request,
    *,
    lock_mutation_access,
    action_logger,
    equipment_label,
):
    access = dispatcher_access_from_request(request)
    if not access:
        return JsonResponse({'ok': False, 'error': 'Нет доступа к диспетчерскому пульту.'}, status=403)
    access = lock_mutation_access(request, access)
    if not access:
        return JsonResponse(
            {
                'ok': False,
                'error': 'Роль неактивна — доступен только просмотр',
                'code': 'inactive_role',
            },
            status=409,
        )
    shift_error = dispatcher_shift_required_response(access, request)
    if shift_error:
        return shift_error
    return apply_dispatcher_assign_truck(
        access,
        dispatcher_json_payload(request),
        shift=get_control_shift(access, request),
        now=command_time(request),
        recorded_at=getattr(request, 'field_verified_occurred_at', None),
        action_logger=partial(action_logger, request=request),
        equipment_label=equipment_label,
        assigned_by=workplace_actor_access(request, access).employee,
    )


def apply_dispatcher_assign_truck(access, payload, *, shift, now, recorded_at, action_logger, equipment_label,
                                 assigned_by=None):
    assigned_by = assigned_by or access.employee
    action = payload.get('action')
    action_type = 'dispatcher_assign_truck'
    if action == 'transfer_complex':
        action_type = TRANSFER_ACTION
    elif action == 'restore_complex':
        action_type = RESTORE_ACTION
    try:
        client_action_id, signature, repeated_response = begin_client_action(
            employee=access.employee,
            action_type=action_type,
            payload=payload,
        )
    except (ClientActionRequired, ClientActionPayloadConflict) as error:
        return dispatcher_client_action_error(payload, error)
    if repeated_response is not None:
        repeated_response.pop(TRANSFER_STATE_KEY, None)
        return JsonResponse(repeated_response)
    lock_production_state()

    if action_type in {TRANSFER_ACTION, RESTORE_ACTION}:
        if access.role.code not in {'dispatcher', 'admin', 'manager'}:
            return JsonResponse({'ok': False, 'error': 'Действие доступно на пульте диспетчера.'}, status=403)
        if any(not str(payload.get(key, '')).isdecimal() for key in (
            'excavator_id', 'transfer_id' if action == 'restore_complex' else 'target_excavator_id',
        )):
            return JsonResponse({'ok': False, 'error': 'Выберите действующий комплекс.'}, status=400)
        try:
            count, state = change_complex_truck_assignments(
                payload, access=access, assigned_by=assigned_by, now=now,
                action_logger=action_logger, equipment_label=equipment_label,
            )
        except ExcavatorLoadingSettingsRequired as error:
            return dispatcher_client_action_error(payload, error, code='loading_settings_required')
        except (ClientActionRequired, HaulAssignmentStateConflict) as error:
            return dispatcher_client_action_error(payload, error, code='state_conflict')
        response_payload = {'ok': True, 'moved': count, 'client_action_id': client_action_id}
        stored_response = {**response_payload, TRANSFER_STATE_KEY: state} if state else response_payload
        complete_client_action(
            employee=access.employee, shift=shift,
            action_type=action_type, client_action_id=client_action_id,
            signature=signature, response_payload=stored_response,
        )
        return JsonResponse(response_payload)

    if action == 'release_complex':
        excavator = get_object_or_404(
            Equipment.objects.select_for_update().select_related('equipment_type'),
            id=payload.get('excavator_id'),
            equipment_type__name__icontains='Экскаватор',
            is_active=True,
        )
        try:
            expected_states = required_projected_assignment_states(payload)
            current_assignments = projected_haul_assignments_for_excavator(
                excavator,
                for_update=True,
            )
            validate_projected_excavator_state(current_assignments, expected_states)
            scheduled_assignments = []
            for current_assignment in current_assignments:
                assignment, _ = schedule_haul_release(
                    truck=current_assignment.truck,
                    assigned_by=assigned_by,
                    now=now,
                    recorded_at=recorded_at,
                    expected_state_id=current_assignment.id,
                )
                if assignment:
                    scheduled_assignments.append(assignment)
        except (ClientActionRequired, HaulAssignmentStateConflict) as error:
            return dispatcher_client_action_error(payload, error, code='state_conflict')
        scheduled = len(scheduled_assignments)
        action_logger(
            actor=access.employee, access=access,
            action_type=DispatcherActionType.CANCEL_ASSIGNMENT,
            target_summary=f'{equipment_label(excavator)}: снятие назначений ожидает ({scheduled})',
            duty_detail=' · '.join(f'№ {equipment_label(a.truck)}: {dispatcher_complex_label(excavator)} → Гараж' for a in scheduled_assignments),
        )
        response_payload = {
            'ok': True,
            'scheduled': scheduled,
            'assignment_state_ids': {
                str(item.truck_id): item.id for item in scheduled_assignments
            },
            'client_action_id': client_action_id,
        }
        complete_client_action(
            employee=access.employee,
            shift=shift,
            action_type='dispatcher_assign_truck',
            client_action_id=client_action_id,
            signature=signature,
            response_payload=response_payload,
        )
        return JsonResponse(response_payload)

    truck = get_object_or_404(
        Equipment.objects.select_for_update().select_related('equipment_type'),
        id=payload.get('truck_id'),
        equipment_type__name__icontains='Самосвал',
        is_active=True,
    )
    try:
        expected_state_id = required_assignment_state_id(payload)
    except ClientActionRequired as error:
        return dispatcher_client_action_error(payload, error)
    if action == 'release':
        try:
            assignment, created = schedule_haul_release(
                truck=truck,
                assigned_by=assigned_by,
                now=now,
                recorded_at=recorded_at,
                expected_state_id=expected_state_id,
            )
        except HaulAssignmentStateConflict as error:
            return dispatcher_client_action_error(payload, error, code='state_conflict')
        action_logger(
            actor=access.employee, access=access,
            action_type=DispatcherActionType.CANCEL_ASSIGNMENT,
            target_summary=f'{equipment_label(truck)} снят с комплекса и возвращен в гараж',
            duty_detail=assignment_duty_detail(truck, expected_state_id, None, created),
            haul_assignment=assignment,
        )
        response_payload = {
            'ok': True,
            'assignment_id': assignment.id if assignment else None,
            'assignment_state_id': assignment.id if assignment else 0,
            'created': created,
            'client_action_id': client_action_id,
        }
        complete_client_action(
            employee=access.employee,
            shift=shift,
            action_type='dispatcher_assign_truck',
            client_action_id=client_action_id,
            signature=signature,
            response_payload=response_payload,
        )
        return JsonResponse(response_payload)

    if action not in {'assign', 'assign_from_bucket'}:
        return JsonResponse({'ok': False, 'error': 'Некорректное действие с самосвалом.'}, status=400)

    excavator = get_object_or_404(
        Equipment.objects.select_for_update().select_related('equipment_type'),
        id=payload.get('excavator_id'),
        equipment_type__name__icontains='Экскаватор',
        is_active=True,
    )
    placement = assignment_loading_placement(excavator)
    bucket_id = None
    if action == 'assign_from_bucket':
        if access.role.code != 'dispatcher' or recorded_at is not None:
            return JsonResponse({'ok': False, 'error': 'Действие доступно на пульте диспетчера.'}, status=403)
        bucket_id = payload.get('expected_free_bucket_id')
        if not bucket_id or not placement or placement.zone != ExcavatorPlacement.Zone.ACTIVE:
            return dispatcher_client_action_error(
                payload, 'Расстановка или свободный ковш изменились. Проверьте новое положение самосвала.',
                code='state_conflict',
            )
    if access.role.code in {'dispatcher', 'admin', 'manager'}:
        already_assigned = HaulAssignment.objects.filter(
            truck=truck, excavator=excavator, ended_at__isnull=True,
            action=HaulAssignmentAction.ASSIGN,
            status__in=(AssignmentStatus.ACCEPTED, AssignmentStatus.PENDING),
        ).exists()
        if not already_assigned:
            try:
                require_assignment_loading_settings(excavator, placement)
            except ExcavatorLoadingSettingsRequired as error:
                return dispatcher_client_action_error(payload, error, code='loading_settings_required')
    if placement is None:
        placement = ExcavatorPlacement.objects.create(excavator=excavator)
    if placement.zone != ExcavatorPlacement.Zone.ACTIVE:
        placement.zone = ExcavatorPlacement.Zone.ACTIVE
        placement.changed_by = assigned_by
        placement.save(update_fields=['zone', 'changed_by', 'changed_at'])
        if recorded_at is not None:
            ExcavatorPlacement.objects.filter(pk=placement.pk).update(changed_at=recorded_at)

    try:
        assignment, created = schedule_haul_assignment(
            truck=truck,
            excavator=excavator,
            assigned_by=assigned_by,
            now=now,
            recorded_at=recorded_at,
            expected_state_id=expected_state_id,
            expected_free_bucket_id=bucket_id,
        )
    except (HaulAssignmentStateConflict, FreeBucketStateConflict) as error:
        return dispatcher_client_action_error(payload, error, code='state_conflict')
    promoted = bucket_id is not None and created and assignment.status == AssignmentStatus.ACCEPTED
    action_logger(
        actor=access.employee, access=access,
        action_type=DispatcherActionType.CANCEL_ASSIGNMENT,
        target_summary=f'{equipment_label(truck)} назначен под {equipment_label(excavator)}',
        duty_detail=assignment_duty_detail(truck, expected_state_id, excavator, created, promoted=promoted),
        haul_assignment=assignment,
    )
    response_payload = {
        'ok': True,
        'assignment_id': assignment.id,
        'assignment_state_id': assignment.id,
        'created': created,
        'client_action_id': client_action_id,
    }
    complete_client_action(
        employee=access.employee,
        shift=shift,
        action_type='dispatcher_assign_truck',
        client_action_id=client_action_id,
        signature=signature,
        response_payload=response_payload,
    )
    return JsonResponse(response_payload)
