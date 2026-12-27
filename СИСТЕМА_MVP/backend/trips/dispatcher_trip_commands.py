"""Команды управления рейсами с Диспетчерского пульта."""

from datetime import datetime, timedelta

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db.models import Exists, OuterRef, Q
from django.db.models.functions import Coalesce
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import salted_hmac
from .tablet_control import command_time

from assignments.models import (
    AssignmentStatus,
    ExcavatorDumpPointSetting,
    ExcavatorPlacement,
    HaulAssignment,
)
from core.models import bump_operational_state, lock_production_state
from core.production_time import (
    BUSINESS_TIME_ZONE, production_shift_bounds, production_shift_context, production_work_date_for_shift,
)
from references.models import DumpPoint, Equipment, RockType
from shifts.models import EmployeeShift
from shifts.services import equipment_is_truck
from users.models import Employee, EmployeeAccess

from .dispatcher_guards import (
    dispatcher_shift_required_redirect,
    get_dispatcher_control_url,
)
from .dispatcher_header import get_active_dispatcher_shift
from .free_bucket import close_free_bucket_acceptance_for_trip, free_bucket_snapshot_dump_points_for_trip
from .manual_loading import dispatcher_dump_card_deadline
from .models import DispatcherActionType, OPEN_TRIP_STATUSES, Trip, TripStatus
from .trip_creation import resolve_required_trip_measurements
from .tablet_control import control_access_allowed, is_tablet_control_request


DISPATCHER_MANUAL_TRIP_MAX_COUNT = 10
EDITABLE_TRIP_STATUSES = (*OPEN_TRIP_STATUSES, TripStatus.UNCONTROLLED, TripStatus.COMPLETED)


def parse_dispatcher_manual_trip_time(raw_value, *, now):
    """datetime-local из формы (часы предприятия) -> aware datetime; пусто -> сейчас."""
    raw = str(raw_value or '').strip()
    if not raw:
        return now
    parsed = None
    for pattern in ('%Y-%m-%dT%H:%M', '%Y-%m-%dT%H:%M:%S', '%d.%m.%Y %H:%M'):
        try:
            parsed = datetime.strptime(raw, pattern)
            break
        except ValueError:
            continue
    if parsed is None:
        raise ValueError(
            'Время рейса: укажите дату и время в формате ДД.ММ.ГГГГ ЧЧ:ММ.'
        )
    return parsed.replace(tzinfo=BUSINESS_TIME_ZONE)


def dispatcher_truck_shift_trips(truck_id, *, now, board_loads=None):
    shift = (
        EmployeeShift.objects.filter(equipment_id=truck_id, closed_at__isnull=True)
        .order_by('opened_at', 'pk').first()
    )
    trips = Trip.objects.filter(truck_id=truck_id).alias(
        shift_trip_time=Coalesce('completed_at', 'loaded_at', 'created_at'),
    )
    if shift:
        scope = (
            Q(unloading_shift_id=shift.pk)
            | Q(unloading_shift__isnull=True, shift_trip_time__gte=shift.opened_at)
        )
    else:
        period = production_shift_context(now)
        start, end = production_shift_bounds(period.production_date, period.shift_type)
        scope = Q(shift_trip_time__gte=start, shift_trip_time__lt=end)
    if board_loads is None:
        return trips.filter(scope)
    # Исключение из учёта сохраняет прежние границы. Для правки также доступны
    # погрузки без водителя и переходящий рейс под контролем текущего водителя.
    extra = board_loads
    if shift:
        extra &= Q(status__in=(*OPEN_TRIP_STATUSES, TripStatus.UNCONTROLLED))
        extra |= Q(status__in=OPEN_TRIP_STATUSES, driver_control_shift_id=shift.pk)
    return trips.filter(scope | extra).annotate(in_truck_shift=scope)


def dispatcher_load_scope(start, end):
    return (
        Q(loaded_at__gte=start, loaded_at__lt=end)
        | Q(loaded_at__isnull=True, created_at__gte=start, created_at__lt=end)
    )


def _board_load_scope(access, now):
    shift = get_active_dispatcher_shift(access)
    if shift:
        day = production_work_date_for_shift(shift.opened_at, shift.shift_type)
        bounds = production_shift_bounds(day, shift.shift_type)
    else:
        period = production_shift_context(now)
        bounds = production_shift_bounds(period.production_date, period.shift_type)
    return dispatcher_load_scope(*bounds)


def dispatcher_trip_history_payload(equipment_id, *, now, access, for_excavator=False):
    loads = _board_load_scope(access, now)
    if for_excavator:
        trips = Trip.objects.filter(loads, excavator_id=equipment_id).exclude(status=TripStatus.CANCELLED)
        clock = Coalesce('loaded_at', 'created_at')
    else:
        trips = dispatcher_truck_shift_trips(equipment_id, now=now, board_loads=loads)
        clock = Coalesce('completed_at', 'loaded_at', 'created_at')
    trips = trips.annotate(
        has_driver_shift=Exists(EmployeeShift.objects.filter(equipment_id=OuterRef('truck_id'), closed_at__isnull=True)),
    ).select_related(
        'excavator', 'truck', 'rock_type', 'dump_point', 'actual_dump_point', 'assigned_dump_point',
        'driver_control_shift', 'free_bucket_acceptance',
    ).order_by(clock.desc(), '-pk')
    rows = []
    for trip in trips:
        timestamp = (None if for_excavator else trip.completed_at) or trip.loaded_at or trip.created_at
        destination = trip.actual_dump_point or trip.assigned_dump_point or trip.dump_point
        source = f'Самосвал № {trip.truck.garage_number}' if for_excavator else trip.excavator.garage_number
        status = {
            TripStatus.UNCONTROLLED: 'Без подтверждения',
            TripStatus.CANCELLED: 'Исключён из учёта',
        }.get(trip.status, trip.get_status_display())
        if trip.status in OPEN_TRIP_STATUSES:
            deadline = dispatcher_dump_card_deadline(trip, has_driver_shift=trip.has_driver_shift)
            status = 'В пути' if deadline is None or deadline > now else 'Без подтверждения'
        row = {
            'id': trip.pk,
            'time': timezone.localtime(timestamp, BUSINESS_TIME_ZONE).strftime('%d.%m %H:%M'),
            'route': f'{source} → {destination}',
            'rock': str(trip.rock_type),
            'status': status,
        }
        if trip.status == TripStatus.COMPLETED and not for_excavator and trip.in_truck_shift:
            row.update(
                cancel_url=reverse('dispatcher_cancel_trip', args=[trip.pk]),
                completed_marker=timestamp.isoformat(),
            )
        if trip.status in EDITABLE_TRIP_STATUSES:
            if trip.status != TripStatus.COMPLETED:
                points = free_bucket_snapshot_dump_points_for_trip(trip)
                if points is not None:
                    row['bucket_point_ids'] = [point['id'] for point in points]
            row.update(
                edit_url=reverse('dispatcher_edit_trip', args=[trip.pk]),
                edit_marker=dispatcher_trip_edit_marker(trip),
                excavator={'id': trip.excavator_id, 'label': trip.excavator.garage_number},
                rock_type={'id': trip.rock_type_id, 'label': str(trip.rock_type)},
                dump_point={'id': destination.pk, 'label': str(destination)},
            )
        rows.append(row)
    return rows


def dispatcher_trip_edit_marker(trip):
    fields = (
        trip.pk, trip.status, trip.completed_at.timestamp() if trip.completed_at else None,
        trip.truck_id, trip.excavator_id, trip.loading_shift_id, trip.unloading_shift_id, trip.driver_control_shift_id,
        trip.rock_type_id, trip.volume_m3, trip.tonnage, trip.dump_point_id,
        trip.assigned_dump_point_id, trip.actual_dump_point_id,
    )
    return salted_hmac('dispatcher-trip-edit', '|'.join(map(str, fields))).hexdigest()


def dispatcher_trip_edit_references():
    return {
        'excavator': Equipment.objects.filter(equipment_type__name='Экскаватор', is_active=True),
        'rock_type': RockType.objects.filter(is_active=True),
        'dump_point': DumpPoint.objects.filter(is_active=True),
    }


def dispatcher_trip_edit_options():
    return {
        key: [{'id': item.pk, 'label': item.garage_number if key == 'excavator' else str(item)} for item in queryset]
        for key, queryset in dispatcher_trip_edit_references().items()
    }


def execute_dispatcher_edit_trip(request, trip_id, *, lock_mutation_access, shift_deadline, action_logger):
    access = (
        EmployeeAccess.objects.select_related('employee', 'role')
        .filter(pk=request.session.get('employee_access_id'), is_active=True).first()
    )
    if is_tablet_control_request(request) or not control_access_allowed(
        request, access, role_codes={'dispatcher', 'admin'},
    ):
        return JsonResponse({'error': 'Редактирование рейса доступно в активном пульте диспетчера.'}, status=403)
    if dispatcher_shift_required_redirect(request, access, get_dispatcher_control_url(request)):
        return JsonResponse({'error': 'Откройте смену диспетчера для редактирования рейса.'}, status=403)
    reason = request.POST.get('reason', '').strip()
    if not reason or len(reason) > 200:
        return JsonResponse({'error': 'Укажите причину исправления (до 200 символов).'}, status=400)
    access = lock_mutation_access(request, access)
    if not access or access.role.code not in {'dispatcher', 'admin'}:
        return JsonResponse({'error': 'Доступен только просмотр. Войдите в пульт снова.'}, status=403)

    lock_production_state()
    trip = (
        Trip.objects.select_for_update(of=('self',))
        .select_related('truck__model', 'excavator', 'rock_type', 'dump_point', 'assigned_dump_point',
                        'actual_dump_point', 'unloading_shift')
        .filter(pk=trip_id, status__in=EDITABLE_TRIP_STATUSES).first()
    )
    now = command_time(request)
    loads = _board_load_scope(access, now)
    if not trip or not (
        Trip.objects.filter(loads, pk=trip_id).exists()
        or dispatcher_truck_shift_trips(trip.truck_id, now=now, board_loads=loads).filter(pk=trip_id).exists()
    ):
        return JsonResponse({'error': 'Выберите рейс из списка рейсов текущей смены.'}, status=409)
    if request.POST.get('edit_marker') != dispatcher_trip_edit_marker(trip):
        return JsonResponse({'error': 'Рейс уже изменён. Откройте список заново.'}, status=409)

    previous_dump = trip.actual_dump_point or trip.assigned_dump_point or trip.dump_point
    previous = {'excavator': trip.excavator, 'rock_type': trip.rock_type, 'dump_point': previous_dump}
    selected = {}
    for field, queryset in dispatcher_trip_edit_references().items():
        selected_id = request.POST.get(f'{field}_id')
        item = previous[field]
        try:
            selected[field] = item if selected_id == str(item.pk) else queryset.get(pk=selected_id)
        except (ValueError, OverflowError, queryset.model.DoesNotExist):
            return JsonResponse({'error': 'Выберите действующий экскаватор, породу и точку разгрузки.'}, status=400)

    changed = {field for field in selected if selected[field].pk != previous[field].pk}
    if not changed:
        return JsonResponse({'error': 'Измените экскаватор, породу или точку разгрузки.'}, status=400)
    if trip.status != TripStatus.COMPLETED:
        points = free_bucket_snapshot_dump_points_for_trip(trip)
        if points is not None:
            if 'excavator' in changed:
                return JsonResponse({'error': 'Экскаватор закреплён за свободным ковшом.'}, status=400)
            if 'dump_point' in changed and selected['dump_point'].pk not in {point['id'] for point in points}:
                return JsonResponse({'error': 'Выберите точку из настроек свободного ковша.'}, status=400)
    fields = set()
    labels = {'excavator': 'Экскаватор', 'rock_type': 'Порода', 'dump_point': 'Разгрузка'}
    changes = [f'{labels[field]}: {previous[field]} → {selected[field]}' for field in selected if field in changed]
    if 'rock_type' in changed:
        try:
            volume, mass = resolve_required_trip_measurements(trip.truck, selected['rock_type'])
        except ValidationError as error:
            return JsonResponse({'error': '; '.join(error.messages)}, status=400)
        changes.append(f'Объём: {trip.volume_m3} → {volume} м³ · Масса: {trip.tonnage} → {mass} т')
        trip.rock_type, trip.volume_m3, trip.tonnage = selected['rock_type'], volume, mass
        fields.update(('rock_type', 'volume_m3', 'tonnage'))
    if 'dump_point' in changed:
        if trip.status == TripStatus.COMPLETED:
            # После разгрузки корректируем факт, сохраняя исходное задание.
            if not trip.assigned_dump_point_id:
                trip.assigned_dump_point = trip.dump_point
                fields.add('assigned_dump_point')
        else:
            # До подтверждения исправляем задание машиниста. Не создаём факт разгрузки.
            if trip.assigned_dump_point_id and trip.assigned_dump_point_id != previous_dump.pk:
                changes.append(f'Прежнее задание: {trip.assigned_dump_point}')
            trip.assigned_dump_point = selected['dump_point']
            fields.add('assigned_dump_point')
        if trip.status == TripStatus.COMPLETED or trip.actual_dump_point_id:
            trip.actual_dump_point = selected['dump_point']
            fields.add('actual_dump_point')
        trip.dump_point = selected['dump_point']
        fields.add('dump_point')
    if 'excavator' in changed:
        trip.excavator = selected['excavator']
        load_time = trip.loaded_at or trip.completed_at or trip.created_at
        shifts = EmployeeShift.objects.filter(
            equipment=trip.excavator, opened_at__lte=load_time, workplace_code__in=('excavator_operator', ''),
        ).filter(
            Q(closed_at__isnull=True) | Q(closed_at__gt=load_time),
        ).select_related('employee').order_by('-opened_at', '-pk')
        shift = next((item for item in shifts if item.closed_at or load_time < shift_deadline(item)), None)
        trip.loading_shift = shift
        trip.excavator_operator = shift.employee if shift else None
        if trip.status == TripStatus.COMPLETED:
            trip.is_carryover = bool(shift and trip.unloading_shift and shift.shift_type != trip.unloading_shift.shift_type)
        if trip.loading_location:
            changes.append(f'Прежний забой: {trip.loading_location}')
        # Current settings of the new excavator may not describe the original load.
        trip.loading_horizon = trip.loading_block = trip.loading_point = ''
        fields.update(('excavator', 'loading_shift', 'excavator_operator', 'is_carryover',
                       'loading_horizon', 'loading_block', 'loading_point'))
    if changed & {'excavator', 'dump_point'}:
        if trip.transport_distance_km is not None:
            changes.append(f'Прежнее плечо: {trip.transport_distance_km} км')
        trip.transport_distance_km = None
        fields.add('transport_distance_km')

    try:
        trip.clean_fields(exclude={field.name for field in trip._meta.fields} - fields)
    except ValidationError as error:
        return JsonResponse({'error': '; '.join(error.messages)}, status=400)
    trip.save(update_fields=sorted(fields))
    action_logger(
        actor=access.employee, access=access, request=request,
        action_type=DispatcherActionType.REPORT_SOURCE_CORRECTION, trip=trip,
        shift=trip.loading_shift or trip.unloading_shift,
        target_summary=f'Рейс №{trip.pk}: {" · ".join(changes)}'[:255],
        duty_detail=' · '.join(changes), reason=reason,
    )
    bump_operational_state(
        'Trip:dispatcher_edit_trip', event_type='trip_changed', object_type='Trip', object_id=trip.pk,
        payload={
            'action': 'dispatcher_edit_trip', 'trip_id': trip.pk, 'truck_id': trip.truck_id,
            'excavator_id': trip.excavator_id, 'previous_excavator_id': previous['excavator'].pk,
            'excavator_ids': sorted({previous['excavator'].pk, trip.excavator_id}),
            'status': trip.status, 'assigned_dump_point_id': trip.assigned_dump_point_id,
            'actual_dump_point_id': trip.actual_dump_point_id, 'dump_point_id': trip.dump_point_id,
        },
    )
    return JsonResponse({'ok': True})


def execute_dispatcher_cancel_trip(
    request,
    trip_id,
    *,
    lock_mutation_access,
    reconcile_excavator,
    action_logger,
):
    access_id = request.session.get('employee_access_id')
    if not access_id:
        return redirect('login')
    access = (
        EmployeeAccess.objects
        .select_related('employee', 'role')
        .filter(id=access_id, is_active=True)
        .first()
    )
    if not control_access_allowed(request, access, role_codes={'dispatcher', 'admin'}):
        return redirect('role_home')
    redirect_url = get_dispatcher_control_url(request)

    if request.method != 'POST':
        return redirect(redirect_url)
    shift_error = dispatcher_shift_required_redirect(request, access, redirect_url)
    if shift_error:
        return shift_error
    wants_json = request.headers.get('Accept') == 'application/json'
    completed_marker = request.POST.get('completed_marker', '')
    edit_marker = request.POST.get('edit_marker')
    reason = request.POST.get('reason', '').strip()
    if not reason or len(reason) > 200:
        if wants_json:
            return JsonResponse({'error': 'Укажите причину отмены (до 200 символов).'}, status=400)
        messages.error(request, 'Укажите причину отмены рейса.')
        return redirect(redirect_url)

    access = lock_mutation_access(request, access)
    if not access:
        messages.error(request, 'Роль неактивна — доступен только просмотр.')
        return redirect(redirect_url)
    # Driver unload locks the production state before the trip. Keep the same
    # order here so concurrent terminal actions cannot deadlock each other.
    lock_production_state()
    tablet_service = is_tablet_control_request(request)
    eligible_statuses = OPEN_TRIP_STATUSES if tablet_service else (TripStatus.COMPLETED,)
    trip = (
        Trip.objects
        .select_for_update(of=('self',))
        .select_related('truck', 'excavator')
        .filter(id=trip_id, status__in=eligible_statuses)
        .first()
    )
    now = command_time(request)
    if tablet_service:
        valid_trip = trip is not None
        error = 'Активный рейс для отмены не найден.'
    else:
        valid_trip = (
            trip
            and completed_marker == (trip.completed_at or trip.loaded_at or trip.created_at).isoformat()
            and (not edit_marker or edit_marker == dispatcher_trip_edit_marker(trip))
            and dispatcher_truck_shift_trips(trip.truck_id, now=now).filter(pk=trip_id).exists()
        )
        error = 'Выберите завершённый рейс из списка рейсов текущей смены.'
    if not valid_trip:
        if wants_json:
            return JsonResponse({'error': error}, status=409)
        messages.error(request, error)
        return redirect(redirect_url)

    trip.status = TripStatus.CANCELLED
    trip.cancelled_at = now
    trip.save(update_fields=['status', 'cancelled_at'])
    if tablet_service:
        close_free_bucket_acceptance_for_trip(trip, closed_at=now)
        reconcile_excavator(trip.excavator)
    action_logger(
        actor=access.employee, access=access, request=request,
        action_type=DispatcherActionType.CANCEL_TRIP,
        trip=trip,
        duty_detail=f'Рейс № {trip.pk} отменён',
        target_summary=f'{trip.truck} -> {trip.dump_point}',
        reason=reason,
    )
    bump_operational_state(
        'Trip:dispatcher_cancel_trip',
        event_type='trip_changed',
        object_type='Trip',
        object_id=trip.id,
        payload={
            'action': 'dispatcher_cancel_trip',
            'trip_id': trip.id,
            'truck_id': trip.truck_id,
            'excavator_id': trip.excavator_id,
            'status': TripStatus.CANCELLED,
        },
    )
    if wants_json:
        return JsonResponse({'ok': True})
    messages.success(request, f'Рейс {trip.truck} -> {trip.dump_point} отменен.')
    return redirect(redirect_url)


def execute_dispatcher_complete_trip(
    request,
    trip_id,
    *,
    lock_mutation_access,
    finalize_trip,
    action_logger,
):
    access_id = request.session.get('employee_access_id')
    if not access_id:
        return redirect('login')
    access = (
        EmployeeAccess.objects
        .select_related('employee', 'role')
        .filter(id=access_id, is_active=True)
        .first()
    )
    if not control_access_allowed(request, access, role_codes={'dispatcher', 'admin'}):
        return redirect('role_home')
    redirect_url = get_dispatcher_control_url(request)

    if request.method != 'POST':
        return redirect(redirect_url)
    shift_error = dispatcher_shift_required_redirect(request, access, redirect_url)
    if shift_error:
        return shift_error
    reason = request.POST.get('reason', '').strip()
    if not reason:
        messages.error(
            request,
            'Укажите причину служебного завершения рейса.',
        )
        return redirect(redirect_url)

    trip_reference = (
        Trip.objects
        .select_related('truck', 'excavator', 'loading_shift')
        .filter(id=trip_id, status__in=OPEN_TRIP_STATUSES)
        .first()
    )
    if not trip_reference:
        messages.error(request, 'Активный рейс для служебного завершения не найден.')
        return redirect(redirect_url)

    unloading_employee_id = (
        EmployeeShift.objects
        .filter(equipment=trip_reference.truck, closed_at__isnull=True)
        .order_by('-opened_at')
        .values_list('employee_id', flat=True)
        .first()
    )
    if not unloading_employee_id:
        messages.error(
            request,
            'Нельзя служебно завершить рейс: не найдена открытая смена по этому самосвалу.',
        )
        return redirect(redirect_url)
    locked_employee_ids = list(
        Employee.objects
        .select_for_update()
        .filter(pk__in={access.employee_id, unloading_employee_id})
        .order_by('pk')
        .values_list('pk', flat=True)
    )
    access = lock_mutation_access(request, access)
    if not access:
        messages.error(request, 'Роль неактивна — доступен только просмотр.')
        return redirect(redirect_url)

    unloading_shift = (
        EmployeeShift.objects
        .select_for_update()
        .filter(equipment=trip_reference.truck, closed_at__isnull=True)
        .order_by('-opened_at')
        .first()
    )
    if not unloading_shift:
        messages.error(
            request,
            'Нельзя служебно завершить рейс: не найдена открытая смена по этому самосвалу.',
        )
        return redirect(redirect_url)
    if unloading_shift.employee_id not in locked_employee_ids:
        messages.error(
            request,
            'Смена по самосвалу изменилась. Повторите служебное завершение.',
        )
        return redirect(redirect_url)

    # Driver unload uses production state -> equipment/shift -> trip. Acquire
    # the shared state before the trip here as well to preserve lock order.
    lock_production_state()
    trip = (
        Trip.objects
        .select_for_update(of=('self',))
        .select_related('truck', 'excavator', 'loading_shift')
        .filter(
            id=trip_id,
            truck_id=unloading_shift.equipment_id,
            status__in=OPEN_TRIP_STATUSES,
        )
        .first()
    )
    if not trip:
        messages.error(request, 'Активный рейс уже завершен другим действием.')
        return redirect(redirect_url)

    finalize_trip(
        trip,
        driver=unloading_shift.employee,
        unloading_shift=unloading_shift,
        **({'occurred_at': request.field_verified_occurred_at} if getattr(request, 'field_verified_occurred_at', None) else {}),
    )
    action_logger(
        actor=access.employee, access=access, request=request,
        action_type=DispatcherActionType.COMPLETE_TRIP,
        trip=trip,
        duty_detail=f'Рейс № {trip.pk} завершён',
        target_summary=f'{trip.truck} -> {trip.dump_point}',
        reason=reason,
    )
    bump_operational_state(
        'Trip:dispatcher_complete_trip',
        event_type='trip_changed',
        object_type='Trip',
        object_id=trip.id,
        payload={
            'action': 'dispatcher_complete_trip',
            'trip_id': trip.id,
            'truck_id': trip.truck_id,
            'excavator_id': trip.excavator_id,
            'assigned_dump_point_id': (
                trip.assigned_dump_point_id or trip.dump_point_id
            ),
            'actual_dump_point_id': trip.actual_dump_point_id or trip.dump_point_id,
            'status': TripStatus.COMPLETED,
        },
    )
    messages.success(request, f'Рейс {trip.truck} завершен служебно.')
    return redirect(redirect_url)


def execute_dispatcher_manual_trip(
    request,
    equipment_id,
    *,
    lock_mutation_access,
    format_datetime,
    shift_deadline,
    action_logger,
):
    """Создать сразу выполненные рейсы водителю открытой смены самосвала."""
    access_id = request.session.get('employee_access_id')
    if not access_id:
        return redirect('login')
    access = (
        EmployeeAccess.objects
        .select_related('employee', 'role')
        .filter(id=access_id, is_active=True)
        .first()
    )
    if not control_access_allowed(request, access, role_codes={'dispatcher', 'admin'}):
        return redirect('role_home')
    redirect_url = get_dispatcher_control_url(request)
    if request.method != 'POST':
        return redirect(redirect_url)
    shift_error = dispatcher_shift_required_redirect(request, access, redirect_url)
    if shift_error:
        return shift_error

    reason = request.POST.get('reason', '').strip()
    if not reason:
        messages.error(request, 'Укажите причину ручного рейса.')
        return redirect(redirect_url)
    try:
        trips_count = int(request.POST.get('trips_count', '1') or 1)
    except (TypeError, ValueError):
        trips_count = 0
    if not 1 <= trips_count <= DISPATCHER_MANUAL_TRIP_MAX_COUNT:
        messages.error(
            request,
            f'Количество рейсов: от 1 до {DISPATCHER_MANUAL_TRIP_MAX_COUNT}.',
        )
        return redirect(redirect_url)
    now = command_time(request)
    tablet_request = is_tablet_control_request(request)
    raw_completed_at = request.POST.get('completed_at', '').strip()
    dispatcher_current_time = not tablet_request and not raw_completed_at
    try:
        completed_at = parse_dispatcher_manual_trip_time(raw_completed_at, now=now)
    except ValueError as error:
        messages.error(request, str(error))
        return redirect(redirect_url)
    if completed_at > now + timedelta(minutes=5):
        messages.error(request, 'Время рейса не может быть в будущем.')
        return redirect(redirect_url)
    try:
        excavator_id = int(request.POST.get('excavator_id', '') or 0)
    except (TypeError, ValueError):
        excavator_id = 0

    access = lock_mutation_access(request, access)
    if not access:
        messages.error(request, 'Роль неактивна — доступен только просмотр.')
        return redirect(redirect_url)

    lock_production_state()
    truck = (
        Equipment.objects
        .select_for_update(of=('self',))
        .select_related('equipment_type', 'model')
        .filter(pk=equipment_id, is_active=True)
        .first()
    )
    if not truck or not equipment_is_truck(truck):
        messages.error(request, 'Самосвал для ручного рейса не найден.')
        return redirect(redirect_url)
    truck_shift = (
        EmployeeShift.objects
        .select_for_update(of=('self',))
        .select_related('employee')
        .filter(equipment=truck, closed_at__isnull=True)
        .order_by('-opened_at')
        .first()
    )
    if not truck_shift:
        messages.error(
            request,
            f'{truck}: нет открытой смены водителя — рейс некому записать.',
        )
        return redirect(redirect_url)
    if dispatcher_current_time and completed_at >= shift_deadline(truck_shift):
        messages.error(request, f'{truck}: смена водителя уже закончилась. Для ручного рейса нужна текущая смена.')
        return redirect(redirect_url)
    if truck_shift.opened_at and completed_at < truck_shift.opened_at:
        messages.error(
            request,
            f'Время рейса раньше начала смены водителя '
            f'({format_datetime(truck_shift.opened_at)}).',
        )
        return redirect(redirect_url)
    if tablet_request:
        assignment = (
            HaulAssignment.objects
            .select_related('excavator')
            .filter(
                truck=truck,
                excavator_id=excavator_id,
                status__in=[AssignmentStatus.ACCEPTED, AssignmentStatus.PENDING],
                ended_at__isnull=True,
            )
            .order_by('-assigned_at')
            .first()
        )
        if not assignment:
            messages.error(
                request,
                f'{truck} больше не назначен на выбранный экскаватор — обновите пульт.',
            )
            return redirect(redirect_url)
        excavator = assignment.excavator
    else:
        excavator = Equipment.objects.filter(
            pk=excavator_id, equipment_type__name='Экскаватор', is_active=True,
        ).first()
        if not excavator:
            messages.error(request, 'Выберите действующий экскаватор для ручного рейса.')
            return redirect(redirect_url)
    rock_type = RockType.objects.filter(
        id=request.POST.get('rock_type_id'),
        is_active=True,
    ).first()
    dump_point = DumpPoint.objects.filter(
        id=request.POST.get('dump_point_id'),
        is_active=True,
    ).first()
    if not rock_type or not dump_point:
        messages.error(
            request,
            'Выберите породу и точку разгрузки для ручного рейса.',
        )
        return redirect(redirect_url)
    try:
        volume_m3, tonnage = resolve_required_trip_measurements(truck, rock_type)
    except ValidationError as error:
        messages.error(
            request,
            '; '.join(getattr(error, 'messages', None) or [str(error)]),
        )
        return redirect(redirect_url)

    placement = (
        ExcavatorPlacement.objects
        .select_related('work_dump_point')
        .filter(excavator=excavator)
        .first()
    )
    transport_distance_km = None
    if placement:
        setting = (
            ExcavatorDumpPointSetting.objects
            .filter(placement=placement, dump_point=dump_point)
            .first()
        )
        if setting and setting.transport_distance_km is not None:
            transport_distance_km = setting.transport_distance_km
        elif placement.work_dump_point_id == dump_point.id:
            transport_distance_km = placement.transport_distance_km
    loading_shift = (
        EmployeeShift.objects
        .select_related('employee')
        .filter(equipment=excavator, closed_at__isnull=True)
        .order_by('-opened_at')
        .first()
    )
    if dispatcher_current_time and loading_shift:
        if not loading_shift.opened_at <= completed_at < shift_deadline(loading_shift):
            # A stale link makes shift reports assign this new trip to an old period.
            loading_shift = None
    actor_label = 'горным мастером' if tablet_request else 'диспетчером'
    note = f'Добавлен {actor_label} вручную: {reason}'[:1000]
    created = []
    for index in range(trips_count):
        trip_time = completed_at
        if not dispatcher_current_time:
            trip_time = completed_at - timedelta(seconds=trips_count - 1 - index)
        trip = Trip.objects.create(
            excavator=excavator,
            truck=truck,
            excavator_operator=getattr(loading_shift, 'employee', None),
            driver=truck_shift.employee,
            loading_shift=loading_shift,
            unloading_shift=truck_shift,
            rock_type=rock_type,
            dump_point=dump_point,
            assigned_dump_point=dump_point,
            actual_dump_point=dump_point,
            volume_m3=volume_m3,
            tonnage=tonnage,
            loading_horizon=(
                str(getattr(placement, 'effective_loading_horizon', '') or '')[:64]
            ),
            loading_point=str(getattr(placement, 'loading_point', '') or '')[:64],
            loading_block=str(getattr(placement, 'effective_loading_block', '') or '')[:64],
            transport_distance_km=transport_distance_km,
            note=note,
            status=TripStatus.COMPLETED,
            completed_at=trip_time,
            is_carryover=bool(
                loading_shift and loading_shift.shift_type != truck_shift.shift_type
            ),
        )
        action_logger(
            actor=access.employee, access=access, request=request,
            action_type=DispatcherActionType.MANUAL_TRIP,
            trip=trip,
            duty_detail=f'Рейс № {trip.pk} · {excavator} · {rock_type} · {volume_m3} м³',
            target_summary=f'{truck} -> {dump_point}',
            reason=reason,
        )
        created.append(trip)
    bump_operational_state(
        'Trip:dispatcher_manual_trip',
        event_type='trip_changed',
        object_type='Trip',
        object_id=created[-1].id,
        payload={
            'action': 'dispatcher_manual_trip',
            'trip_ids': [trip.id for trip in created],
            'truck_id': truck.id,
            'excavator_id': excavator.id,
            'assigned_dump_point_id': dump_point.id,
            'actual_dump_point_id': dump_point.id,
            'status': TripStatus.COMPLETED,
        },
    )
    count_label = (
        'рейс' if trips_count == 1 else 'рейса' if trips_count < 5 else 'рейсов'
    )
    messages.success(
        request,
        f'{truck}: добавлено {trips_count} {count_label} вручную — '
        f'{excavator} → {dump_point}, {rock_type}, водитель {truck_shift.employee}.',
    )
    return redirect(redirect_url)
