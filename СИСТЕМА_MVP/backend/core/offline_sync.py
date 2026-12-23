import hashlib
import json
import logging
import re
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from core.db_locks import lock_idempotency_key
from core.models import (
    OfflineFieldEvent,
    OfflineFieldEventConflict,
    OfflineFieldEventStatus,
    bump_operational_state,
    lock_production_state,
)


SYNC_FORMAT_VERSION = 1
MAX_BATCH_SIZE = 100
MAX_DEPENDENCIES = 32
MAX_FUTURE_CLOCK_SKEW = timedelta(minutes=5)
# Потолок измеренного возраста события. Смена длится двенадцать часов, неделя
# с запасом покрывает телефон, пролежавший без связи, и отсекает мусор.
MAX_MONOTONIC_AGE_MS = 7 * 24 * 60 * 60 * 1000
EVENT_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$')
DEVICE_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:-]{5,127}$')
logger = logging.getLogger(__name__)


def _log_discrepancy(*, access, code, process, description):
    """Note a discrepancy the server accepted instead of blocking, for developers only.

    Не для диспетчера — он один на 80+ единиц техники и утонет в пометках.
    Только технический лог, чтобы разработчики ловили ошибки. Действие
    работника уже применяется как есть, этим вызовом ничего не меняется.
    """
    logger.warning(
        'offline_sync: accepted despite discrepancy (%s/%s) employee=%s role=%s — %s',
        process, code, access.employee_id, access.role_id, description,
    )


SUPPORTED_EVENT_ROLES = {
    'excavator.shift.opened': 'excavator_operator',
    'excavator.work_context.changed': 'excavator_operator',
    'excavator.free_bucket.accepted': 'excavator_operator',
    'excavator.free_bucket.cancelled': 'excavator_operator',
    'excavator.free_bucket.loaded': 'excavator_operator',
    'excavator.trip.loaded': 'excavator_operator',
    'excavator.trip.loaded.cancelled': 'excavator_operator',
    'excavator.downtime.started': 'excavator_operator',
    'excavator.downtime.ended': 'excavator_operator',
    'excavator.shift.closed': 'excavator_operator',
    'driver.trip.unloaded': 'driver',
    'driver.trip.dump_point_changed': 'driver',
    'driver.trip.loaded': 'driver',
    'driver.trip.loaded.cancelled': 'driver',
    'driver.trip.manual_completed': 'driver',
    'driver.free_bucket.selected': 'driver',
    'driver.free_bucket.cancelled': 'driver',
    'driver.assignment.accepted': 'driver',
    'driver.downtime.started': 'driver',
    'driver.downtime.ended': 'driver',
    'driver.shift.closed': 'driver',
    'driver.shift.opened': 'driver',
}


def _resolve_free_bucket_acceptance(access, normalized):
    from trips.models import FreeBucketAcceptance

    reference = str(
        normalized['payload'].get('free_bucket_acceptance_id')
        or normalized['payload'].get('free_bucket_acceptance_local_id')
        or ''
    ).strip()
    if not reference:
        _invalid('free_bucket_acceptance_required', 'Не передан временный приём свободного ковша.')
    acceptance_filter = Q(client_acceptance_id=reference)
    if reference.isdigit():
        acceptance_filter |= Q(pk=int(reference))
    # Блокируем только саму строку приёма: связи loading_shift, primary_assignment,
    # requested_by, requesting_shift необязательны, и PostgreSQL отвергает
    # FOR UPDATE поверх их внешнего соединения («FOR UPDATE cannot be applied to
    # the nullable side of an outer join»). На SQLite select_for_update — пустышка,
    # поэтому локально ошибка не воспроизводилась; на бою она 5 часов держала
    # отмену свободного ковша в очереди телефона (20.09.2026).
    acceptance = (
        FreeBucketAcceptance.objects.select_for_update(of=('self',))
        .select_related(
            'truck', 'excavator', 'loading_shift', 'primary_assignment',
            'requested_by', 'requesting_shift',
        )
        .filter(acceptance_filter)
        .first()
    )
    if not acceptance:
        source = (
            OfflineFieldEvent.objects.select_for_update(of=('self',))
            .filter(
                actor=access.employee,
                access=access,
                device_id=normalized['device_id'],
                event_id=reference,
                event_type__in=[
                    'excavator.free_bucket.accepted',
                    'driver.free_bucket.selected',
                ],
                status=OfflineFieldEventStatus.ACCEPTED,
            )
            .first()
        )
        acceptance_id = (source.result_payload or {}).get('server_ids', {}).get('free_bucket_acceptance_id') if source else None
        acceptance = (
            FreeBucketAcceptance.objects.select_for_update(of=('self',))
            .select_related(
                'truck', 'excavator', 'loading_shift', 'primary_assignment',
                'requested_by', 'requesting_shift',
            )
            .filter(pk=acceptance_id)
            .first()
        ) if acceptance_id else None
    if not acceptance:
        _retry('free_bucket_acceptance_pending', 'Временный приём ещё не подтверждён сервером.')
    return acceptance


def _validate_free_bucket_participants(excavator, truck):
    if not truck.is_active or truck.equipment_type.name != 'Самосвал':
        _conflict('free_bucket_truck_unavailable', 'Самосвал больше недоступен для свободного ковша.')
    if not excavator.is_active or excavator.equipment_type.name != 'Экскаватор':
        _conflict('free_bucket_excavator_unavailable', 'Экскаватор больше недоступен для свободного ковша.')


def _free_bucket_work_context_snapshot(excavator):
    from trips.free_bucket import canonical_free_bucket_work_context_snapshot

    try:
        return canonical_free_bucket_work_context_snapshot(excavator)
    except ValidationError as error:
        _conflict('free_bucket_work_context_unavailable', '; '.join(error.messages))


def _free_bucket_primary_assignment(truck):
    from assignments.models import AssignmentStatus, HaulAssignment

    return (
        HaulAssignment.objects.select_for_update()
        .filter(truck=truck, ended_at__isnull=True, status=AssignmentStatus.ACCEPTED)
        .order_by('-assigned_at', '-id')
        .first()
    )


def _free_bucket_trip_changed_between(truck, *, occurred_at, received_at, exclude_trip_ids=()):
    from trips.models import Trip

    # created_at — время записи на сервере. Рейс, сделанный без связи до выбора
    # (погрузка по часам телефона раньше нажатия), приходит на сервер позже —
    # по created_at он выглядел «изменившимся после выбора», и выбор ковша
    # отклонялся (матрица без сети, 30.09.2026). У рейса с погрузкой в счёт
    # идёт её время, created_at — только у рейса без погрузки.
    return Trip.objects.select_for_update().filter(truck=truck).exclude(pk__in=list(exclude_trip_ids)).filter(
        Q(created_at__gt=occurred_at, created_at__lte=received_at, loaded_at__isnull=True)
        | Q(loaded_at__gt=occurred_at, loaded_at__lte=received_at)
        | Q(completed_at__gt=occurred_at, completed_at__lte=received_at)
        | Q(cancelled_at__gt=occurred_at, cancelled_at__lte=received_at)
        | Q(operationally_closed_at__gt=occurred_at, operationally_closed_at__lte=received_at)
    ).exists()


def _release_open_trips_unknown_to_worker(access, truck, *, occurred_at, process):
    """Открытый рейс самосвала, о котором работник не знал, не отменяет его действие.

    Водитель без связи выбрал свободный ковш или сам отметил погрузку, а на
    сервере у самосвала висел рейс, погруженный машинистом (стенды, 30.09.2026:
    цепочка ковша — open_trip_exists, ручные погрузки новой смены —
    open_trip_changed). Телефон — истина: раз самосвал снова грузится, прежний
    рейс уже не везётся — он снимается с контроля (UNCONTROLLED) временем
    нажатия, как при погрузке машинистом уже гружёного самосвала, а действие
    принимается.
    """
    from trips.free_bucket import close_free_bucket_acceptance_for_trip
    from trips.models import OPEN_TRIP_STATUSES, Trip, TripStatus

    released = []
    for trip in Trip.objects.select_for_update(of=('self',)).filter(
        truck=truck, status__in=OPEN_TRIP_STATUSES,
    ):
        closed_at = max(occurred_at, trip.loaded_at or trip.created_at)
        trip.status = TripStatus.UNCONTROLLED
        trip.operationally_closed_at = closed_at
        trip.closure_recorded_by = access.employee
        trip.save(update_fields=['status', 'operationally_closed_at', 'closure_recorded_by'])
        close_free_bucket_acceptance_for_trip(trip, closed_at=closed_at)
        _log_discrepancy(
            access=access, code='open_trip_exists', process=process,
            description=(
                f'У самосвала {truck} был открыт рейс #{trip.id}, о котором работник не знал. '
                f'Рейс снят с контроля на {closed_at}, действие принято.'
            ),
        )
        released.append(trip)
    return released


def _driver_free_bucket_load_context(access, acceptance, payload, *, occurred_at):
    """Контекст погрузки водителя под свободный ковш — без отказа.

    Строгая сверка со снимком принятия (resolve_free_bucket_load_context)
    отклоняла погрузку, если точка или порода не совпали со снимком: без сети
    барабан точек оставался от основного экскаватора, и рейс под ковш уходил с
    его точкой (Infinix v374, 01.10.2026). Телефон — истина: самосвал поехал на
    ту точку, что в отметке; порода — из снимка ковша (это его забой).
    Расхождение — в технический журнал.
    """
    from references.models import DumpPoint, RockType
    from trips.free_bucket import resolve_free_bucket_load_context

    try:
        return resolve_free_bucket_load_context(acceptance, payload, occurred_at=occurred_at)
    except ValidationError as error:
        problem = '; '.join(error.messages)
    snapshot = acceptance.work_context_snapshot or {}
    rows = [row for row in (snapshot.get('dump_points') or []) if isinstance(row, dict)]
    rock = (
        RockType.objects.filter(pk=_positive_int(snapshot.get('rock_type_id'), field='rock_type_id', required=False)).first()
        or RockType.objects.filter(
            pk=_positive_int(payload.get('rock_type_id') or payload.get('rock_type'), field='rock_type_id', required=False),
        ).first()
    )
    requested_dump_id = _positive_int(payload.get('dump_point_id'), field='dump_point_id', required=False)
    dump_point = DumpPoint.objects.select_for_update().filter(pk=requested_dump_id).first() if requested_dump_id else None
    if dump_point is None and rows:
        dump_point = DumpPoint.objects.select_for_update().filter(
            pk=_positive_int(rows[0].get('id'), field='dump_point_id', required=False),
        ).first()
    if not rock or not dump_point:
        _conflict('reference_data_changed', 'Справочные данные ручного рейса больше недоступны.')
    selected_row = next((row for row in rows if str(row.get('id')) == str(dump_point.id)), {})
    _log_discrepancy(
        access=access, code='free_bucket_work_context_changed', process='Погрузка под свободный ковш',
        description=(
            f'Право #{acceptance.id}: {problem} Принято по отметке водителя — точка {dump_point.id}, '
            f'порода {rock.id}.'
        ),
    )
    return {
        'rock_type': rock,
        'dump_point': dump_point,
        'loading_horizon': str(snapshot.get('loading_horizon') or payload.get('loading_horizon') or '')[:64],
        'loading_point': str(snapshot.get('loading_point') or '')[:64],
        'loading_block': str(snapshot.get('loading_block') or payload.get('loading_block') or '')[:64],
        'transport_distance_km': selected_row.get('transport_distance_km', payload.get('transport_distance_km')),
    }


def _process_driver_free_bucket_selected(access, normalized):
    from trips.models import FreeBucketAcceptance, FreeBucketAcceptanceStatus, OPEN_TRIP_STATUSES, Trip
    from trips.trip_creation import lock_trip_participant_equipment

    shift = _locked_shift(access, normalized, role_code='driver')
    if shift.closed_at:
        _conflict('driver_shift_closed', 'Смена водителя уже закрыта.')
    excavator_id = _positive_int(normalized['payload'].get('excavator_id'), field='excavator_id')
    production_state = lock_production_state()
    try:
        excavator, truck = lock_trip_participant_equipment(
            excavator_id=excavator_id,
            truck_id=shift.equipment_id,
        )
    except ValidationError as error:
        _conflict('free_bucket_equipment_changed', '; '.join(error.messages))
    _validate_free_bucket_participants(excavator, truck)
    released = _release_open_trips_unknown_to_worker(
        access, truck, occurred_at=normalized['occurred_at'], process='Выбор свободного ковша',
    )
    if _free_bucket_trip_changed_between(
        truck,
        occurred_at=normalized['occurred_at'],
        received_at=normalized['received_at'],
        exclude_trip_ids=[trip.id for trip in released],
    ):
        _conflict('free_bucket_request_stale', 'После выбора состояние рейса уже изменилось.')
    primary_assignment = _free_bucket_primary_assignment(truck)
    if primary_assignment and primary_assignment.excavator_id == excavator.id:
        _conflict(
            'free_bucket_primary_target',
            'Основной экскаватор не требует отдельного запроса свободного ковша.',
        )
    # Compare with the time of the selection, including when it arrived offline.
    from trips.free_bucket import (
        FREE_BUCKET_REQUEST_TTL,
        active_free_bucket_acceptance_filter,
        expire_stale_free_bucket_requests,
    )
    expire_stale_free_bucket_requests(truck, now=normalized['occurred_at'])
    existing = (
        FreeBucketAcceptance.objects.select_for_update(of=('self',))
        .filter(truck=truck)
        .filter(
            active_free_bucket_acceptance_filter(now=normalized['occurred_at'])
            | Q(status__in=(
                FreeBucketAcceptanceStatus.ACCEPTED,
                FreeBucketAcceptanceStatus.USED,
            ))
        )
        .order_by('-occurred_at', '-id')
        .first()
    )
    replaced_acceptance_id = None
    if (
        existing
        and existing.excavator_id != excavator.id
        and existing.status != FreeBucketAcceptanceStatus.USED
        and existing.requested_by_id in (None, access.employee_id)
    ):
        # Водитель выбрал другой экскаватор: прежнее право гаснет временем нового
        # выбора, новый выбор принимается (телефон — истина; Infinix v374,
        # 01.10.2026: второй ковш отклонялся free_bucket_target_changed).
        _log_discrepancy(
            access=access, code='free_bucket_target_changed', process='Выбор свободного ковша',
            description=(
                f'Право свободного ковша #{existing.id} (экскаватор {existing.excavator_id}) заменено '
                f'выбором экскаватора {excavator.id} на {normalized["occurred_at"]}.'
            ),
        )
        existing.status = FreeBucketAcceptanceStatus.CANCELLED
        existing.cancelled_at = max(normalized['occurred_at'], existing.occurred_at)
        existing.save(update_fields=['status', 'cancelled_at'])
        replaced_acceptance_id = existing.id
        existing = None
    if existing:
        if existing.excavator_id != excavator.id:
            _conflict('free_bucket_target_changed', 'Для самосвала уже выбран другой экскаватор.')
        if existing.status == FreeBucketAcceptanceStatus.USED:
            _conflict('free_bucket_already_loaded', 'Погрузка по свободному ковшу уже выполнена.')
        if existing.requested_by_id and (
            existing.requested_by_id != access.employee_id
            or existing.requesting_shift_id != shift.id
        ):
            _conflict('free_bucket_request_owner_changed', 'Запрос принадлежит другой смене водителя.')
        if existing.requested_by_id and normalized['occurred_at'] < existing.occurred_at:
            _conflict('free_bucket_request_stale', 'Запоздалый выбор не может изменить текущий запрос.')
        changed_fields = []
        if not existing.requested_by_id:
            existing.requested_by = access.employee
            existing.requesting_shift = shift
            changed_fields.extend(['requested_by', 'requesting_shift'])
        if changed_fields:
            existing.save(update_fields=changed_fields)
            state = bump_operational_state(
                'OfflineFieldEvent:driver_free_bucket_selected', event_type='trip_changed',
                object_type='FreeBucketAcceptance', object_id=existing.id,
                payload={'action': 'driver_free_bucket_selected', 'truck_id': truck.id,
                         'excavator_id': excavator.id, 'status': existing.status},
            )
            version = state.version
        else:
            version = production_state.version
        return {
            'server_ids': {'free_bucket_acceptance_id': existing.id, 'shift_id': shift.id},
            'free_bucket_status': existing.status,
            'mapped_existing': True,
            'version': version,
        }, {'free_bucket_acceptance': existing, 'shift': shift, 'equipment': truck}

    latest = (
        FreeBucketAcceptance.objects.select_for_update()
        .filter(truck=truck)
        .exclude(pk=replaced_acceptance_id)
        .order_by('-received_at', '-id')
        .first()
    )
    if latest:
        terminal_at = latest.closed_at or latest.cancelled_at or latest.used_at or latest.accepted_at or latest.occurred_at
        at_expiry = normalized['occurred_at'] == latest.cancelled_at == latest.occurred_at + FREE_BUCKET_REQUEST_TTL
        if normalized['occurred_at'] <= terminal_at and not at_expiry:
            _conflict('free_bucket_request_stale', 'Запоздалый выбор относится к уже завершённому состоянию.')

    snapshot = _free_bucket_work_context_snapshot(excavator)
    acceptance = FreeBucketAcceptance.objects.create(
        client_acceptance_id=normalized['event_id'],
        truck=truck,
        excavator=excavator,
        requested_by=access.employee,
        requesting_shift=shift,
        primary_assignment=primary_assignment,
        status=FreeBucketAcceptanceStatus.REQUESTED,
        occurred_at=normalized['occurred_at'],
        received_at=normalized['received_at'],
        work_context_snapshot=snapshot,
    )
    state = bump_operational_state(
        'OfflineFieldEvent:driver_free_bucket_selected', event_type='trip_changed',
        object_type='FreeBucketAcceptance', object_id=acceptance.id,
        payload={'action': 'driver_free_bucket_selected', 'truck_id': truck.id,
                 'excavator_id': excavator.id, 'status': acceptance.status},
    )
    return {
        'server_ids': {'free_bucket_acceptance_id': acceptance.id, 'shift_id': shift.id},
        'free_bucket_status': acceptance.status,
        'version': state.version,
    }, {'free_bucket_acceptance': acceptance, 'shift': shift, 'equipment': truck}


def _process_free_bucket_accepted(access, normalized):
    from assignments.models import HaulAssignment
    from trips.free_bucket import FREE_BUCKET_REQUEST_TTL, expire_stale_free_bucket_requests
    from trips.models import FreeBucketAcceptance, FreeBucketAcceptanceStatus, OPEN_TRIP_STATUSES, Trip
    from trips.trip_creation import lock_trip_participant_equipment

    shift = _locked_shift(access, normalized, role_code='excavator_operator')
    truck_id = _positive_int(normalized['payload'].get('truck_id'), field='truck_id')
    lock_production_state()
    try:
        excavator, truck = lock_trip_participant_equipment(
            excavator_id=shift.equipment_id,
            truck_id=truck_id,
        )
    except ValidationError as error:
        _conflict('free_bucket_equipment_changed', '; '.join(error.messages))
    _validate_free_bucket_participants(excavator, truck)
    if Trip.objects.select_for_update().filter(truck=truck, status__in=OPEN_TRIP_STATUSES).exists():
        _conflict('open_trip_exists', 'Самосвал уже находится в незавершённом рейсе.')
    occurred_at = normalized['occurred_at']
    expire_stale_free_bucket_requests(truck, now=occurred_at)
    history = FreeBucketAcceptance.objects.select_for_update().filter(truck=truck)
    existing = (
        history
        .filter(
            status__in=(
                FreeBucketAcceptanceStatus.REQUESTED,
                FreeBucketAcceptanceStatus.ACCEPTED,
                FreeBucketAcceptanceStatus.USED,
            ),
        )
        .first()
    )
    if not existing:
        previous = history.order_by('-occurred_at', '-id').first()
        if previous and occurred_at < (previous.closed_at or previous.cancelled_at or previous.occurred_at):
            # A driver's request may have expired while the operator's response was in the outbox.
            if (previous.status == FreeBucketAcceptanceStatus.CANCELLED and not previous.accepted_at
                    and previous.occurred_at <= occurred_at < previous.cancelled_at):
                existing = previous
            else:
                _conflict('free_bucket_request_stale', 'После этого приёма состояние самосвала уже изменилось.')
    if existing:
        if _free_bucket_trip_changed_between(
            truck,
            occurred_at=(
                existing.occurred_at
                if not existing.accepted_at
                else normalized['occurred_at']
            ),
            received_at=normalized['received_at'],
        ):
            _conflict('free_bucket_request_stale', 'После выбора состояние рейса уже изменилось.')
        if existing.excavator_id != excavator.id:
            if not existing.accepted_at:
                _conflict('free_bucket_target_changed', 'Водитель уже выбрал другой экскаватор.')
            _conflict(
                'free_bucket_already_accepted',
                'Самосвал уже принят другим экскаватором или ожидает разгрузки.',
            )
        if existing.accepted_at:
            _conflict(
                'free_bucket_already_accepted',
                'Самосвал уже принят под свободный ковш или ожидает разгрузки после такой погрузки.',
            )
        if occurred_at < existing.occurred_at:
            _conflict('free_bucket_request_stale', 'Запоздалый приём не может использовать более новый запрос.')
        existing.operator = access.employee
        existing.loading_shift = shift
        if existing.cancelled_at is None:
            existing.status = FreeBucketAcceptanceStatus.ACCEPTED
        existing.accepted_at = occurred_at
        existing.save(update_fields=['operator', 'loading_shift', 'status', 'accepted_at'])
        acceptance = existing
    else:
        if _free_bucket_trip_changed_between(
            truck,
            occurred_at=normalized['occurred_at'],
            received_at=normalized['received_at'],
        ):
            _conflict('free_bucket_request_stale', 'После выбора состояние рейса уже изменилось.')
        acceptance = FreeBucketAcceptance.objects.create(
            client_acceptance_id=normalized['event_id'],
            truck=truck,
            excavator=excavator,
            operator=access.employee,
            loading_shift=shift,
            primary_assignment=_free_bucket_primary_assignment(truck),
            status=FreeBucketAcceptanceStatus.ACCEPTED,
            occurred_at=normalized['occurred_at'],
            received_at=normalized['received_at'],
            accepted_at=normalized['occurred_at'],
            work_context_snapshot=_free_bucket_work_context_snapshot(excavator),
        )
    # A direct offline accept may arrive after its excavator has already become the primary.
    # Keep the original right for a dependent swipe recorded before that transition.
    if acceptance.cancelled_at is None:
        became_primary_at = (
            HaulAssignment.objects.filter(
                truck=truck, excavator=excavator,
                accepted_at__gt=occurred_at, accepted_at__lte=normalized['received_at'],
            )
            .order_by('accepted_at').values_list('accepted_at', flat=True).first()
        )
        if became_primary_at:
            acceptance.status = FreeBucketAcceptanceStatus.CANCELLED
            acceptance.cancelled_at = min(became_primary_at, acceptance.occurred_at + FREE_BUCKET_REQUEST_TTL)
            acceptance.save(update_fields=['status', 'cancelled_at'])
    state = bump_operational_state(
        'OfflineFieldEvent:free_bucket_accepted', event_type='trip_changed',
        object_type='FreeBucketAcceptance', object_id=acceptance.id,
        payload={'action': 'free_bucket_accepted', 'truck_id': truck.id,
                 'excavator_id': excavator.id, 'status': acceptance.status},
    )
    return {
        'server_ids': {'free_bucket_acceptance_id': acceptance.id, 'shift_id': shift.id},
        'free_bucket_status': acceptance.status,
        'version': state.version,
    }, {'free_bucket_acceptance': acceptance, 'shift': shift, 'equipment': truck}


def _process_free_bucket_cancelled(access, normalized):
    from trips.models import FreeBucketAcceptanceStatus

    shift = _locked_shift(access, normalized, role_code='excavator_operator')
    lock_production_state()
    acceptance = _resolve_free_bucket_acceptance(access, normalized)
    if (
        acceptance.excavator_id != shift.equipment_id
        or acceptance.operator_id != access.employee_id
        or acceptance.loading_shift_id != shift.id
    ):
        _conflict('free_bucket_owner_changed', 'Временный приём принадлежит другой смене машиниста.')
    if acceptance.status == FreeBucketAcceptanceStatus.CANCELLED:
        # Повторная/запоздалая отмена уже отменённого приёма — уже записано, не конфликт
        # (бой 02.10.2026, тот же класс, что у отмены водителя).
        return {
            'server_ids': {'free_bucket_acceptance_id': acceptance.id, 'shift_id': shift.id},
            'version': _current_operational_version(),
        }, {'free_bucket_acceptance': acceptance, 'shift': shift, 'equipment': acceptance.truck}
    if acceptance.status != FreeBucketAcceptanceStatus.ACCEPTED:
        _conflict('free_bucket_not_cancellable', 'Временный приём уже использован или отменён.')
    if normalized['occurred_at'] < (acceptance.accepted_at or acceptance.occurred_at):
        _conflict(
            'free_bucket_cancel_stale',
            'Запоздалая отмена не может предшествовать приёму под свободный ковш.',
        )
    acceptance.status = FreeBucketAcceptanceStatus.CANCELLED
    acceptance.cancelled_at = normalized['occurred_at']
    acceptance.save(update_fields=['status', 'cancelled_at'])
    state = bump_operational_state(
        'OfflineFieldEvent:free_bucket_cancelled', event_type='trip_changed',
        object_type='FreeBucketAcceptance', object_id=acceptance.id,
        payload={'action': 'free_bucket_cancelled', 'truck_id': acceptance.truck_id, 'excavator_id': acceptance.excavator_id},
    )
    return {
        'server_ids': {'free_bucket_acceptance_id': acceptance.id, 'shift_id': shift.id},
        'version': state.version,
    }, {'free_bucket_acceptance': acceptance, 'shift': shift, 'equipment': acceptance.truck}


def _process_driver_assignment_accepted(access, normalized):
    """«ПРИНЯТЬ» у водителя = «Перейти сейчас» — в том числе из очереди без сети (v377).

    Решение 136 и решение владельца 02.10.2026: перевод применяется временем
    нажатия на телефоне (не раньше самого назначения), а не по сроку в 5 минут.
    Очередь идёт по sequence, поэтому перевод встаёт раньше погрузок под новый
    экскаватор, сделанных после нажатия. Уже применённое по сроку, отменённое или
    заменённое назначение — не конфликт: записано, в техлог.
    """
    from assignments.services import accept_haul_assignment_now

    shift = _locked_shift(access, normalized, role_code='driver')
    assignment_id = _positive_int(normalized['payload'].get('assignment_id'), field='assignment_id')
    assignment, applied_now = accept_haul_assignment_now(
        assignment_id, truck_id=shift.equipment_id, at=normalized['occurred_at'],
    )
    if applied_now:
        status = 'applied'
    else:
        status = 'missing' if assignment is None else 'already_final'
        _log_discrepancy(
            access=access, code='assignment_accept_after_final', process='Принятие назначения',
            description=(
                f'Назначение #{assignment_id} принято водителем на {normalized["occurred_at"]}, '
                f'а на сервере оно {"не найдено" if assignment is None else assignment.status}. '
                'Ничего не меняется.'
            ),
        )
    return {
        'server_ids': {'assignment_id': assignment_id, 'shift_id': shift.id},
        'assignment_status': status,
        'version': _current_operational_version(),
    }, {'shift': shift, 'equipment': shift.equipment}


def _process_driver_free_bucket_cancelled(access, normalized):
    from trips.models import FreeBucketAcceptanceStatus

    shift = _locked_shift(access, normalized, role_code='driver')
    lock_production_state()
    acceptance = _resolve_free_bucket_acceptance(access, normalized)
    if (
        acceptance.truck_id != shift.equipment_id
        or acceptance.requested_by_id != access.employee_id
        or acceptance.requesting_shift_id != shift.id
    ):
        _conflict('free_bucket_request_owner_changed', 'Запрос принадлежит другой смене водителя.')
    if acceptance.status not in (
        FreeBucketAcceptanceStatus.REQUESTED,
        FreeBucketAcceptanceStatus.ACCEPTED,
    ):
        # Бой 02.10.2026 (ТЕСТ-1, события 5137 и 5158): отмена ковша дошла после
        # выбора следующего, а выбор сервер уже погасил старый запрос сам. Цель
        # водителя — «ковша нет» — достигнута: это не конфликт, а уже записанное.
        if acceptance.status != FreeBucketAcceptanceStatus.CANCELLED:
            _log_discrepancy(
                access=access, code='free_bucket_cancel_after_final', process='Отмена свободного ковша',
                description=(
                    f'Отмена ковша #{acceptance.id} на {normalized["occurred_at"]} пришла, когда он уже '
                    f'«{acceptance.get_status_display()}». Состояние не меняется.'
                ),
            )
        return {
            'server_ids': {'free_bucket_acceptance_id': acceptance.id, 'shift_id': shift.id},
            'free_bucket_status': acceptance.status,
            'version': _current_operational_version(),
        }, {'free_bucket_acceptance': acceptance, 'shift': shift, 'equipment': acceptance.truck}
    current_at = acceptance.accepted_at or acceptance.occurred_at
    if normalized['occurred_at'] < current_at:
        _conflict('free_bucket_cancel_stale', 'Запоздалая отмена не может изменить более новое состояние.')
    acceptance.status = FreeBucketAcceptanceStatus.CANCELLED
    acceptance.cancelled_at = normalized['occurred_at']
    acceptance.save(update_fields=['status', 'cancelled_at'])
    state = bump_operational_state(
        'OfflineFieldEvent:driver_free_bucket_cancelled', event_type='trip_changed',
        object_type='FreeBucketAcceptance', object_id=acceptance.id,
        payload={'action': 'driver_free_bucket_cancelled', 'truck_id': acceptance.truck_id,
                 'excavator_id': acceptance.excavator_id},
    )
    return {
        'server_ids': {'free_bucket_acceptance_id': acceptance.id, 'shift_id': shift.id},
        'free_bucket_status': acceptance.status,
        'version': state.version,
    }, {'free_bucket_acceptance': acceptance, 'shift': shift, 'equipment': acceptance.truck}


def _close_downtimes_for_load(access, *, truck, excavator, occurred_at, process):
    """Погрузка состоялась — простой её не отменяет (владелец, 01.10.2026).

    Приёмка v375: у водителя открыт «ОФР», без сети он сделал ручной рейс и два
    под ковш — сервер ответил «открыт блокирующий простой», рейсы, которые водитель
    видел в путёвке, на сервере не появились. Теперь открытый простой самосвала,
    начатый не позже погрузки, закрывается временем погрузки (аудит Codex 27.09,
    п. 1). «Ожидание погрузки» по-прежнему закрывает вызывающий. Критический простой
    экскаватора не трогаем — машинист закроет его сам; только запись в техлог.
    """
    from downtimes.models import DowntimeEvent
    from trips.views import truck_waiting_loading_downtime

    truck_downtimes = (
        DowntimeEvent.objects.select_for_update(of=('self',)).select_related('reason')
        .filter(equipment=truck, ended_at__isnull=True, started_at__lte=occurred_at).order_by('id')
    )
    for item in truck_downtimes:
        if truck_waiting_loading_downtime(item):
            continue
        item.ended_at = occurred_at
        item.save(update_fields=['ended_at'])
        _log_discrepancy(
            access=access, code='downtime_closed_by_load', process=process,
            description=(
                f'Простой #{item.id} «{item.reason}» самосвала {truck} был открыт в момент погрузки '
                f'{occurred_at}; закрыт временем погрузки.'
            ),
        )
    excavator_downtimes = (
        DowntimeEvent.objects.select_related('reason')
        .filter(equipment=excavator, ended_at__isnull=True, started_at__lte=occurred_at).order_by('id')
    )
    for item in excavator_downtimes:
        if item.reason.is_critical:
            _log_discrepancy(
                access=access, code='excavator_downtime_active_at_load', process=process,
                description=(
                    f'У экскаватора {excavator} открыт критический простой #{item.id} «{item.reason}» '
                    f'в момент погрузки {occurred_at}. Рейс принят.'
                ),
            )


def _process_free_bucket_loaded(access, normalized):
    """Record one load at the selected excavator."""
    from downtimes.driver_workflow import close_truck_waiting_loading_downtimes
    from downtimes.models import DowntimeEvent
    from shifts.models import EmployeeShift
    from trips.free_bucket import FREE_BUCKET_REQUEST_TTL, freeze_free_bucket_dump_points, resolve_free_bucket_load_context
    from trips.models import FreeBucketAcceptance, FreeBucketAcceptanceStatus, OPEN_TRIP_STATUSES, Trip, TripClientAction
    from trips.trip_creation import create_loaded_waiting_unload_trip, lock_trip_participant_equipment
    from trips.views import notify_driver_truck_loaded, reconcile_excavator_waiting_for_trucks

    payload = normalized['payload']
    truck_id = _positive_int(payload.get('truck_id'), field='truck_id')
    excavator_id = _positive_int(normalized.get('equipment_id'), field='equipment_id')
    lock_idempotency_key('trip_load_pair', f'{excavator_id}:{truck_id}')
    shift = _locked_shift(access, normalized, role_code='excavator_operator')
    lock_production_state()
    excavator, truck = lock_trip_participant_equipment(excavator_id=shift.equipment_id, truck_id=truck_id)
    acceptance = _resolve_free_bucket_acceptance(access, normalized)
    driver_selection = (
        acceptance.status in (FreeBucketAcceptanceStatus.REQUESTED, FreeBucketAcceptanceStatus.CANCELLED)
        and acceptance.requesting_shift_id is not None
        and acceptance.operator_id is None
        and acceptance.accepted_at is None
    )
    if (
        acceptance.truck_id != truck.id
        or acceptance.excavator_id != excavator.id
        or (not driver_selection and (
            acceptance.operator_id != access.employee_id or acceptance.loading_shift_id != shift.id
        ))
    ):
        _conflict('free_bucket_context_changed', 'Временный приём не соответствует этой погрузке.')
    merge_driver_trip = False
    if acceptance.status == FreeBucketAcceptanceStatus.USED and acceptance.used_trip_id:
        used_trip = Trip.objects.select_for_update().filter(
            pk=acceptance.used_trip_id,
            status__in=OPEN_TRIP_STATUSES,
        ).first()
        merge_driver_trip = bool(
            used_trip
            and TripClientAction.objects.select_for_update(of=('self',)).filter(
                trip=used_trip,
                action_type='driver_manual_loaded',
            ).exists()
            and not TripClientAction.objects.select_for_update(of=('self',)).filter(
                trip=used_trip,
                action_type='free_bucket_loaded',
            ).exists()
            and _manual_load_matches_trip(
                used_trip,
                {**payload, 'excavator_id': excavator.id},
                acceptance=acceptance,
            )
        )
        if not merge_driver_trip:
            _conflict('free_bucket_already_loaded', 'Погрузка по свободному ковшу уже выполнена другим событием.')
    occurred_at = normalized['occurred_at']
    if occurred_at >= acceptance.occurred_at + FREE_BUCKET_REQUEST_TTL and not merge_driver_trip:
        _conflict('free_bucket_expired', 'В момент погрузки время свободного ковша уже истекло.')
    if acceptance.status == FreeBucketAcceptanceStatus.CANCELLED and (acceptance.accepted_at or driver_selection):
        # An earlier offline swipe can consume its own reservation after expiry or transfer.
        # A later receipt must never displace a competing reservation or trip.
        competing = FreeBucketAcceptance.objects.filter(truck=truck).exclude(pk=acceptance.pk).filter(
            Q(occurred_at__gte=acceptance.occurred_at)
            | Q(status__in=(FreeBucketAcceptanceStatus.REQUESTED, FreeBucketAcceptanceStatus.ACCEPTED,
                            FreeBucketAcceptanceStatus.USED))
        )
        if (occurred_at >= acceptance.cancelled_at or competing.exists()
                or _free_bucket_trip_changed_between(truck, occurred_at=occurred_at, received_at=normalized['received_at'])):
            _conflict('free_bucket_not_available', 'Временный приём отменён или самосвал уже начал другую работу.')
    elif not driver_selection and acceptance.status != FreeBucketAcceptanceStatus.ACCEPTED and not merge_driver_trip:
        _conflict('free_bucket_not_available', 'Временный приём уже использован или отменён.')
    if not driver_selection and not acceptance.accepted_at:
        _conflict('free_bucket_not_accepted', 'В записи свободного ковша отсутствует время начала.')
    if occurred_at < (acceptance.accepted_at or acceptance.occurred_at):
        _conflict('free_bucket_load_before_accept', 'Время погрузки раньше времени приёма под свободный ковш.')
    if not merge_driver_trip:
        _release_open_trips_unknown_to_worker(
            access, truck, occurred_at=normalized['occurred_at'], process='Погрузка под свободный ковш',
        )
    _close_downtimes_for_load(
        access, truck=truck, excavator=excavator, occurred_at=normalized['occurred_at'],
        process='Погрузка под свободный ковш',
    )
    try:
        load_context = resolve_free_bucket_load_context(acceptance, payload, occurred_at=occurred_at)
    except ValidationError as error:
        _conflict('free_bucket_work_context_changed', '; '.join(error.messages))
    dump_point = load_context['dump_point']
    rock_type = load_context['rock_type']
    driver_shift = (
        EmployeeShift.objects.select_for_update(of=('self',))
        .filter(equipment_id=truck.id, opened_at__lte=normalized['occurred_at'])
        .filter(Q(closed_at__isnull=True) | Q(closed_at__gte=normalized['occurred_at']))
        .filter(Q(workplace_code='driver') | Q(workplace_code='', equipment__equipment_type__name='Самосвал'))
        .order_by('-opened_at', '-id').first()
    )
    manual_control = payload.get('manual_control') is True or not bool(driver_shift)
    participation = {
        'shift': driver_shift,
        'control_shift': None if manual_control else driver_shift,
        'passive': manual_control,
        'code': 'free_bucket_manual' if manual_control else 'free_bucket_driver_shift',
        'label': '',
    }
    try:
        if merge_driver_trip:
            trip = used_trip
            trip.excavator_operator = access.employee
            trip.loading_shift = shift
            trip.loaded_at = normalized['occurred_at']
            trip.load_received_at = timezone.now()
            trip.load_time_source = 'excavator_device'
            trip.save(update_fields=[
                'excavator_operator', 'loading_shift', 'loaded_at',
                'load_received_at', 'load_time_source',
            ])
        else:
            trip = create_loaded_waiting_unload_trip(
                assignment=None, truck=truck, excavator=excavator, free_bucket_acceptance=acceptance,
                excavator_operator=access.employee, loading_shift=shift, rock_type=rock_type, dump_point=dump_point,
                planned_volume_m3=payload.get('planned_volume_m3') or None,
                loading_horizon=load_context['loading_horizon'],
                loading_block=load_context['loading_block'],
                loading_point=load_context['loading_point'],
                transport_distance_km=load_context['transport_distance_km'],
                downtime_text=payload.get('downtime_text'),
                note=str(payload.get('note') or 'Свободный ковш')[:1000], participation=participation,
                occurred_at=normalized['occurred_at'], resolve_assignment_transition=False,
            )
    except ValidationError as error:
        _conflict('trip_validation_failed', '; '.join(error.messages))
    if not merge_driver_trip:
        if driver_selection:
            acceptance.operator = access.employee
            acceptance.loading_shift = shift
            acceptance.accepted_at = occurred_at
        acceptance.status = FreeBucketAcceptanceStatus.USED
        acceptance.cancelled_at = None
        acceptance.used_at = normalized['occurred_at']
        acceptance.used_trip = trip
        acceptance.save(update_fields=[
            'status', 'operator', 'loading_shift', 'accepted_at', 'cancelled_at', 'used_at', 'used_trip',
            *freeze_free_bucket_dump_points(acceptance, load_context),
        ])
    TripClientAction.objects.create(action_type='free_bucket_loaded', client_action_id=normalized['event_id'], trip=trip, actor=access.employee)
    close_truck_waiting_loading_downtimes(truck, ended_at=normalized['occurred_at'])
    reconcile_excavator_waiting_for_trucks(
        excavator, access.employee, start_when_empty=True, occurred_at=normalized["occurred_at"],
    )
    state = bump_operational_state(
        'OfflineFieldEvent:free_bucket_loaded', event_type='trip_changed', object_type='Trip', object_id=trip.id,
        payload={'action': 'free_bucket_loaded', 'trip_id': trip.id, 'truck_id': trip.truck_id,
                 'excavator_id': trip.excavator_id, 'free_bucket_acceptance_id': acceptance.id},
    )
    transaction.on_commit(lambda: notify_driver_truck_loaded(trip))
    return {
        'server_ids': {'trip_id': trip.id, 'free_bucket_acceptance_id': acceptance.id, 'shift_id': shift.id},
        'version': state.version,
    }, {'trip': trip, 'shift': shift, 'equipment': truck}


class OfflineEventProblem(Exception):
    def __init__(self, status, code, message, *, retryable=False, details=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.retryable = retryable
        self.details = details or {}


def _invalid(code, message):
    raise OfflineEventProblem(OfflineFieldEventStatus.INVALID, code, message)


def _conflict(code, message, *, details=None):
    raise OfflineEventProblem(
        OfflineFieldEventStatus.CONFLICT,
        code,
        message,
        details=details,
    )


def _retry(code, message):
    raise OfflineEventProblem(OfflineFieldEventStatus.RETRY, code, message, retryable=True)


def _clean_identifier(value, *, field, pattern=EVENT_ID_RE):
    value = str(value or '').strip()
    if not pattern.fullmatch(value):
        _invalid(f'invalid_{field}', f'Некорректное поле {field}.')
    return value


def _positive_int(value, *, field, allow_zero=False, required=True):
    if value in (None, ''):
        if required:
            _invalid(f'{field}_required', f'Не передано поле {field}.')
        return None
    try:
        value = int(value)
    except (TypeError, ValueError):
        _invalid(f'invalid_{field}', f'Некорректное поле {field}.')
    if value < (0 if allow_zero else 1):
        _invalid(f'invalid_{field}', f'Некорректное поле {field}.')
    return value


def _optional_decimal(value, *, field):
    if value in (None, ''):
        return None
    try:
        parsed = Decimal(str(value).strip().replace(',', '.'))
    except (InvalidOperation, TypeError, ValueError):
        _invalid(f'invalid_{field}', f'Некорректное поле {field}.')
    if not parsed.is_finite():
        _invalid(f'invalid_{field}', f'Некорректное поле {field}.')
    return parsed


def _clock_hint(raw_event, payload, key):
    """Булев признак от оболочки о достоверности её часов.

    Строки принимаются намеренно: часть клиентских полей доезжает из
    IndexedDB как текст, и тихо принять "false" за истину здесь дороже,
    чем разобрать значение строго.
    """
    for source in (raw_event, payload):
        if not isinstance(source, dict):
            continue
        value = source.get(key)
        if value is None:
            continue
        if isinstance(value, str):
            return value.strip().lower() in {'1', 'true', 'yes'}
        return bool(value)
    return False


def normalize_offline_event(raw_event, *, role_code, device_id, received_at=None):
    if not isinstance(raw_event, dict):
        _invalid('invalid_event', 'Событие должно быть JSON-объектом.')
    received_at = received_at or timezone.now()
    event_id = _clean_identifier(raw_event.get('event_id'), field='event_id')
    event_type = str(raw_event.get('event_type') or '').strip()
    if event_type not in SUPPORTED_EVENT_ROLES:
        _invalid('unsupported_event_type', 'Это действие не поддерживает offline-синхронизацию.')
    if SUPPORTED_EVENT_ROLES[event_type] != role_code:
        _invalid('event_role_mismatch', 'Тип события не соответствует роли.')
    try:
        format_version = int(raw_event.get('format_version', 0))
    except (TypeError, ValueError):
        format_version = 0
    if format_version != SYNC_FORMAT_VERSION:
        _invalid('unsupported_format_version', 'Версия offline-события не поддерживается.')
    sequence = _positive_int(raw_event.get('sequence'), field='sequence', allow_zero=True)
    depends_on = raw_event.get('depends_on') or []
    if not isinstance(depends_on, list) or len(depends_on) > MAX_DEPENDENCIES:
        _invalid('invalid_dependencies', 'Некорректный список зависимостей.')
    depends_on = [_clean_identifier(item, field='dependency') for item in depends_on]
    if event_id in depends_on or len(depends_on) != len(set(depends_on)):
        _invalid('invalid_dependencies', 'Событие не может зависеть от себя или повторять зависимость.')
    raw_occurred_at = str(raw_event.get('occurred_at') or '').strip()
    occurred_at = parse_datetime(raw_occurred_at) if raw_occurred_at else None
    if occurred_at is None or timezone.is_naive(occurred_at):
        _invalid('invalid_occurred_at', 'Время события должно содержать часовой пояс.')
    payload = raw_event.get('payload') or {}
    context_snapshot = raw_event.get('context_snapshot') or raw_event.get('context') or {}
    if not isinstance(payload, dict) or not isinstance(context_snapshot, dict):
        _invalid('invalid_event_payload', 'Параметры и контекст должны быть JSON-объектами.')
    local_downtime_id = str(
        raw_event.get('local_downtime_id') or payload.get('local_downtime_id') or ''
    ).strip()[:128]
    # Older field shells did not include a separate local downtime identifier.
    # The immutable event id is a safe, deterministic fallback and lets a later
    # offline "ended" event reference the accepted start after an app update.
    if not local_downtime_id and event_type.endswith('.downtime.started'):
        local_downtime_id = event_id
    # v234 excavator shells briefly emitted the active downtime reference only
    # inside payload.active_downtime_id. Keep those already-durable events
    # replayable after an application update without weakening normal identity
    # checks: the same legacy wire form is normalized deterministically.
    if not local_downtime_id and event_type.endswith('.downtime.ended'):
        legacy_downtime_ref = str(payload.get('active_downtime_id') or '').strip()
        if legacy_downtime_ref:
            if legacy_downtime_ref.isdecimal():
                payload = dict(payload)
                payload['downtime_id'] = int(legacy_downtime_ref)
            else:
                local_downtime_id = legacy_downtime_ref[:128]
    normalized = {
        'event_id': event_id,
        'event_type': event_type,
        'format_version': format_version,
        'role_code': role_code,
        'device_id': device_id,
        'claimed_actor_id': raw_event.get('actor_id'),
        'claimed_access_id': raw_event.get('access_id'),
        'claimed_role_code': raw_event.get('role_code'),
        'claimed_device_id': raw_event.get('device_id'),
        'sequence': sequence,
        'depends_on': depends_on,
        'occurred_at': occurred_at,
        'shift_id': raw_event.get('shift_id') or context_snapshot.get('shift_id'),
        'equipment_id': raw_event.get('equipment_id') or context_snapshot.get('equipment_id'),
        'trip_id': raw_event.get('trip_id') or payload.get('trip_id'),
        'local_trip_id': str(raw_event.get('local_trip_id') or payload.get('local_trip_id') or '').strip()[:128],
        'local_downtime_id': local_downtime_id,
        'payload': payload,
        'context_snapshot': context_snapshot,
        'received_at': received_at,
    }
    canonical = {
        **normalized,
        'occurred_at': occurred_at.isoformat(),
        'received_at': None,
    }
    normalized['fingerprint'] = hashlib.sha256(
        json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=str).encode('utf-8')
    ).hexdigest()
    # Preserve the exact device value in the immutable receipt/fingerprint for
    # audit. Field actions must nevertheless remain possible when an Android
    # clock or time zone is far ahead: in that narrow, objectively detectable
    # case the server receipt time is the operational timestamp.
    # Past timestamps are not rewritten globally because they may describe a
    # legitimate offline action and remain significant for event ordering.
    # Подсказки оболочки о достоверности её собственных часов. Читаются и с
    # верхнего уровня события, и из payload: клиентская часть общая для обеих
    # ролей, и жёсткая привязка к одному месту уже расходилась между чатами.
    # Верхний уровень в fingerprint не входит, поэтому подсказку можно уточнить
    # при повторной отправке, не сломав идентичность события.
    sent_live = _clock_hint(raw_event, payload, 'sent_live')
    clock_unreliable = _clock_hint(raw_event, payload, 'clock_unreliable')
    normalized['device_occurred_at'] = occurred_at
    normalized['sent_live'] = sent_live
    normalized['clock_unreliable'] = clock_unreliable
    if event_type == 'excavator.shift.opened':
        normalized['reconcile_excavator_opening'] = raw_event.get('reconcile_excavator_opening') is True
    if event_type == 'excavator.shift.closed':
        normalized['shift_close_confirmation'] = str(raw_event.get('shift_close_confirmation') or '')[:2048]
    normalized['clock_adjusted'] = bool(
        role_code in {'driver', 'excavator_operator'}
        and (
            occurred_at > received_at + MAX_FUTURE_CLOCK_SKEW
            # Событие ушло сразу после нажатия — расписка сервера и есть его
            # настоящее время, каким бы ни был сдвиг часов телефона.
            or sent_live
            # Оболочка увидела скачок собственных часов и не ручается за них.
            or clock_unreliable
        )
    )
    if event_type in {'excavator.shift.opened', 'excavator.work_context.changed'}:
        normalized['clock_adjusted'] = occurred_at > received_at + MAX_FUTURE_CLOCK_SKEW or clock_unreliable
    if normalized['clock_adjusted']:
        normalized['occurred_at'] = received_at
    return normalized


def _result(event_id, status, *, retryable=False, code='', message='', payload=None):
    payload = dict(payload or {})
    return {
        'event_id': event_id,
        'status': status,
        'retryable': bool(retryable),
        'code': code,
        'message': message,
        'server_ids': payload.pop('server_ids', {}),
        'server_received_at': payload.pop('server_received_at', timezone.now().isoformat()),
        'version': payload.pop('version', None),
        **payload,
    }


def _stored_result(event, *, deduplicated=False):
    status = 'deduplicated' if deduplicated and event.status == OfflineFieldEventStatus.ACCEPTED else event.status
    payload = dict(event.result_payload or {})
    if payload.get('manual_preview_expires_at'):
        # A duplicate may be received long after the original acknowledgement.
        # Preserve its original deadline, but sample server time for this response.
        payload['manual_preview_server_now'] = timezone.now().isoformat()
    payload.setdefault('server_received_at', event.received_at.isoformat())
    return _result(
        event.event_id, status, retryable=event.retryable,
        code=event.error_code, message=event.error_message, payload=payload,
    )


def _record_conflict_attempt(*, existing, access, normalized, code):
    OfflineFieldEventConflict.objects.create(
        existing_event=existing,
        attempted_event_id=normalized['event_id'],
        actor=access.employee,
        access=access,
        role_code=normalized['role_code'],
        device_id=normalized['device_id'],
        fingerprint=normalized['fingerprint'],
        code=code,
        submitted_event={
            key: (value.isoformat() if hasattr(value, 'isoformat') else value)
            for key, value in normalized.items()
            if key not in {'received_at', 'fingerprint'}
        },
    )


def _record_invalid_attempt(*, access, role_code, device_id, raw_event, code):
    submitted = raw_event if isinstance(raw_event, dict) else {'raw_event': raw_event}
    serialized = json.dumps(submitted, ensure_ascii=False, sort_keys=True, default=str)
    OfflineFieldEventConflict.objects.create(
        existing_event=None,
        attempted_event_id=str(submitted.get('event_id') or '')[:128],
        actor=access.employee,
        access=access,
        role_code=role_code,
        device_id=device_id,
        fingerprint=hashlib.sha256(serialized.encode('utf-8')).hexdigest(),
        code=code,
        submitted_event=submitted,
    )


def _validate_claimed_context(access, normalized):
    actor_claims = (
        normalized.get('claimed_actor_id'),
        normalized['context_snapshot'].get('actor_id'),
    )
    access_claims = (
        normalized.get('claimed_access_id'),
        normalized['context_snapshot'].get('access_id'),
    )
    role_claims = (
        normalized.get('claimed_role_code'),
        normalized['context_snapshot'].get('role_code'),
    )
    device_claim = normalized.get('claimed_device_id')
    if any(item not in (None, '', access.employee_id, str(access.employee_id)) for item in actor_claims):
        _conflict('actor_context_changed', 'Событие сохранено для другого сотрудника.')
    if any(item not in (None, '', access.id, str(access.id)) for item in access_claims):
        _conflict('access_context_changed', 'Доступ события не совпадает с текущим.')
    if any(item not in (None, '', access.role.code) for item in role_claims):
        _conflict('role_context_changed', 'Роль события не совпадает с текущей.')
    if device_claim not in (None, '', normalized['device_id']):
        _conflict('device_context_changed', 'Устройство события не совпадает с пакетом.')


def _locked_shift(access, normalized, *, role_code):
    from shifts.models import EmployeeShift

    if role_code == 'excavator_operator' and not normalized['shift_id']:
        shift_id = _excavator_server_shift_id(access, normalized)
    else:
        shift_id = _positive_int(normalized['shift_id'], field='shift_id')
    shift = (
        EmployeeShift.objects.select_for_update(of=('self',))
        .select_related('equipment', 'equipment__equipment_type')
        .filter(pk=shift_id, employee=access.employee)
        .first()
    )
    if not shift:
        _conflict('shift_context_changed', 'Смена из события не найдена или не принадлежит сотруднику.')
    allowed_workplaces = {
        'driver': {'driver', ''},
        'excavator_operator': {'excavator_operator', ''},
    }
    expected_equipment_type = 'Самосвал' if role_code == 'driver' else 'Экскаватор'
    if shift.workplace_code not in allowed_workplaces[role_code] or (
        shift.workplace_code == '' and shift.equipment.equipment_type.name != expected_equipment_type
    ):
        _conflict('shift_role_mismatch', 'Смена не соответствует роли события.')
    if not shift.equipment_id:
        _conflict('shift_equipment_missing', 'В смене не зафиксирована техника.')
    equipment_id = _positive_int(normalized['equipment_id'], field='equipment_id')
    if equipment_id != shift.equipment_id:
        _conflict('equipment_context_changed', 'Техника в событии не совпадает со сменой.')
    occurred_at = normalized['occurred_at']
    if occurred_at < shift.opened_at:
        receipt_was_inside_shift = bool(
            normalized['received_at'] >= shift.opened_at
            and (shift.closed_at is None or normalized['received_at'] <= shift.closed_at)
        )
        if role_code in {'driver', 'excavator_operator'} and receipt_was_inside_shift:
            # A field action explicitly bound to this shift cannot have
            # happened before the shift opened. This is the symmetric clock-
            # behind/time-zone case: keep the raw receipt value for audit but
            # use the server instant while the referenced shift is truly open.
            # Обе полевые роли делят одну очередь и одинаково страдают от
            # неверного часового пояса; правило "вперёд" выше уже общее, и
            # ограничение этой ветки одной ролью оставляло машиниста
            # заблокированным ровно так же, как раньше device_clock_ahead.
            normalized['occurred_at'] = normalized['received_at']
            normalized['clock_adjusted'] = True
            occurred_at = normalized['occurred_at']
        else:
            _conflict('event_before_shift', 'Время события раньше начала смены.')
    if shift.closed_at and occurred_at > shift.closed_at:
        # Телефон — источник истины: запоздалое событие (плохая связь, сон
        # устройства) действительно случилось после закрытия смены на
        # сервере. Раньше это было отказом (event_after_shift) — водитель или
        # машинист получал ошибку синхронизации за действие, которое сам
        # честно совершил. Событие ложится в историю СВОЕЙ смены её же
        # честным временем; сервер не решает за телефон, диспетчеру ничего
        # не показываем — только предупреждение в журнал для последующего
        # разбора при необходимости.
        logger.warning(
            'offline_sync: event %s occurred_at=%s after shift %s closed_at=%s; accepted into shift history anyway',
            normalized.get('event_id'), occurred_at, shift.id, shift.closed_at,
        )
    return shift


def _excavator_local_shift_id(normalized):
    # The identifier already belongs to the immutable payload. Keep legacy
    # fingerprints byte-for-byte identical, including events with a server ID.
    return str(normalized['payload'].get('local_shift_id') or '').strip()[:128]


def _excavator_server_shift_id(access, normalized):
    local_shift_id = _excavator_local_shift_id(normalized)
    if not local_shift_id:
        _invalid('shift_id_required', 'Не передана ссылка на смену.')
    source = OfflineFieldEvent.objects.select_for_update(of=('self',)).filter(
        event_id=local_shift_id,
        event_type='excavator.shift.opened',
        actor=access.employee,
        access=access,
        device_id=normalized['device_id'],
    ).first()
    if not source or source.status != OfflineFieldEventStatus.ACCEPTED or not source.shift_id:
        _retry('shift_reference_pending', 'Локальная смена ещё не сопоставлена с сервером.')
    if source.sequence >= normalized['sequence']:
        _invalid('shift_reference_order_invalid', 'Событие должно следовать за открытием смены.')
    return source.shift_id


def _process_excavator_shift_opened(access, normalized, *, request=None):
    from assignments.models import AssignmentStatus, EquipmentAssignment
    from assignments.services import get_active_equipment_assignment, work_assignment_state
    from shifts.models import EmployeeShift
    from shifts.services import (
        ExcavatorShiftError,
        excavator_fuel_liters_from_percent,
        open_excavator_shift,
    )
    from users.excavator_machine_access import is_machine_actor, machine_workplace

    local_shift_id = _excavator_local_shift_id(normalized)
    if not local_shift_id or local_shift_id != normalized['event_id']:
        _invalid('local_shift_id_invalid', 'Локальный ID смены должен совпадать с ID открытия.')
    equipment_id = _positive_int(normalized['equipment_id'], field='equipment_id')
    payload = normalized['payload']
    assignment_id = _positive_int(payload.get('assignment_id'), field='assignment_id', required=False)
    occurred_at = normalized['occurred_at']
    if is_machine_actor(access.employee):
        assignment = machine_workplace(request, access, occurred_at=occurred_at) if request is not None else None
        if assignment is None:
            _conflict('assignment_not_available', 'Сессия не подтверждает доступ к экскаватору.')
    elif assignment_id:
        assignment = (
            EquipmentAssignment.objects.within_watch(occurred_at)
            .filter(
                pk=assignment_id,
                employee=access.employee,
                equipment_id=equipment_id,
                role__code='excavator_operator',
                status=AssignmentStatus.ACCEPTED,
                shift__isnull=True,
                assigned_at__lte=occurred_at,
            )
            .filter(Q(ended_at__isnull=True) | Q(ended_at__gt=occurred_at))
            .filter(Q(accepted_at__isnull=True) | Q(accepted_at__lte=occurred_at))
            .select_related('equipment', 'equipment__model')
            .first()
        )
        if not assignment:
            _conflict('assignment_not_available', 'Назначение машиниста на момент открытия смены не подтверждено.')
    else:
        assignment = get_active_equipment_assignment(access.employee, 'excavator_operator')
        assignment_state = work_assignment_state(access.employee, assignment)
        if assignment_state not in {'assigned', 'assignment_conflict'} or not assignment:
            _conflict('assignment_not_available', 'Действующая расстановка машиниста не найдена.')
    if assignment.equipment.pk != equipment_id:
        _conflict('equipment_context_changed', 'Техника локальной смены не совпадает с действующей расстановкой.')
    fuel_value = payload.get('fuel')
    fuel_limit_override = None
    if payload.get('fuel_percent') not in (None, ''):
        fuel_value, _, fuel_limit_override = excavator_fuel_liters_from_percent(
            assignment.equipment,
            payload.get('fuel_percent'),
        )
    try:
        result = open_excavator_shift(
            from_device=True,
            employee=access.employee,
            equipment=assignment.equipment,
            shift_type=assignment.shift_type,
            fuel_value=fuel_value,
            engine_hours_value=payload.get('engine_hours'),
            client_action_id=normalized['event_id'],
            fuel_limit_override=fuel_limit_override,
            close_other_role_shift=payload.get('close_other_role_shift') is True,
            confirm_face_on_start=True,
            opened_at=occurred_at,
            reconcile_opening=normalized.get('opening_reconciled', False),
        )
    except ExcavatorShiftError as error:
        _conflict(
            getattr(error, 'code', 'shift_open_failed'),
            str(error),
            details={
                'field_errors': getattr(error, 'field_errors', {}),
                **getattr(error, 'extra', {}),
            },
        )
    shift = EmployeeShift.objects.select_related('equipment').get(pk=result['shift_id'])
    if normalized.get('opening_reconciled') and (
        shift.equipment_id != equipment_id or shift.shift_type != assignment.shift_type
        or shift.opened_at != occurred_at
    ):
        _conflict('opening_reconciliation_shift_mismatch', 'Квитанция относится к другой смене.')
    return {
        'server_ids': {'shift_id': shift.id, 'equipment_id': shift.equipment_id},
        'version': result.get('version'),
        'local_shift_id': local_shift_id,
        'opened_at': shift.opened_at.isoformat(),
        'device_occurred_at': normalized['device_occurred_at'].isoformat(),
        'effective_occurred_at': normalized['occurred_at'].isoformat(),
        'time_source': 'server_receipt' if normalized.get('clock_adjusted') else 'device',
    }, {'shift': shift, 'equipment': shift.equipment}


def _process_excavator_work_context_changed(access, normalized):
    from trips.views import (
        ExcavatorWorkContextApplyError,
        apply_excavator_work_context_change,
    )

    shift = _locked_shift(access, normalized, role_code='excavator_operator')
    try:
        result = apply_excavator_work_context_change(
            access=access,
            shift=shift,
            payload=normalized['payload'],
            occurred_at=normalized['occurred_at'],
            source_event_id=normalized['event_id'],
        )
    except ExcavatorWorkContextApplyError as error:
        if error.temporary:
            _retry(error.code, str(error))
        _conflict(error.code, str(error))
    return {
        'server_ids': {
            'shift_id': shift.id,
            'equipment_id': shift.equipment_id,
            'rock_type_id': result['rock_type_id'],
            'downtime_event_id': result['active_downtime'].id if result['active_downtime'] else None,
        },
        'version': result['version'],
        'dump_point_ids': result['dump_point_ids'],
        'loading_horizon': result['loading_horizon'],
        'loading_block': result['loading_block'],
        'loading_point': result['loading_point'],
        'work_context_changed': result['work_context_changed'],
        'face_position_changed': result['face_position_changed'],
    }, {'shift': shift, 'equipment': shift.equipment, 'downtime_event': result['active_downtime']}


def _resolve_trip_reference(access, normalized):
    from trips.models import Trip

    trip_id = normalized['trip_id']
    local_trip_id = normalized['local_trip_id']
    if trip_id:
        trip = Trip.objects.select_for_update().filter(pk=_positive_int(trip_id, field='trip_id')).first()
    elif local_trip_id:
        source = (
            OfflineFieldEvent.objects.select_for_update(of=('self',))
            .filter(
                actor=access.employee,
                device_id=normalized['device_id'],
                local_trip_id=local_trip_id,
                event_type__in=[
                    'excavator.trip.loaded',
                    'excavator.free_bucket.loaded',
                    'driver.trip.loaded',
                ],
                status=OfflineFieldEventStatus.ACCEPTED,
                trip__isnull=False,
            )
            .exclude(event_id=normalized['event_id'])
            .order_by('sequence', 'id')
            .first()
        )
        trip = Trip.objects.select_for_update().filter(pk=source.trip_id).first() if source else None
    else:
        _invalid('trip_reference_required', 'Не передан рейс или его локальный ID.')
    if not trip:
        _retry('trip_reference_pending', 'Связанный рейс ещё не подтверждён сервером.')
    return trip


def _historical_excavator_assignment(*, access, shift, truck_id, requested_assignment_id, occurred_at):
    from assignments.models import AssignmentStatus, HaulAssignment, HaulAssignmentAction

    requested = (
        HaulAssignment.objects.select_for_update(of=('self',))
        .select_related('truck', 'excavator')
        .filter(pk=requested_assignment_id, truck_id=truck_id, excavator_id=shift.equipment_id)
        .first()
    )
    if (
        requested
        and requested.action == HaulAssignmentAction.ASSIGN
        and requested.assigned_at <= occurred_at
        and not (requested.ended_at and occurred_at > requested.ended_at)
    ):
        return requested

    # Запрошенное назначение не найдено или не действовало в момент нажатия —
    # погрузку машиниста это не отменяет (правило: сервер не отклоняет
    # действия работника из-за спора о служебных ссылках). Ищем назначение,
    # ДЕЙСТВОВАВШЕЕ на этой паре техники в момент нажатия, по времени, а не
    # по конкретному ID.
    fitting = (
        HaulAssignment.objects.select_for_update(of=('self',))
        .select_related('truck', 'excavator')
        .filter(
            truck_id=truck_id, excavator_id=shift.equipment_id,
            action=HaulAssignmentAction.ASSIGN, assigned_at__lte=occurred_at,
        )
        .filter(Q(ended_at__isnull=True) | Q(ended_at__gte=occurred_at))
        .order_by('-assigned_at', '-id')
        .first()
    )
    resolved = fitting or (
        HaulAssignment.objects.select_for_update(of=('self',))
        .select_related('truck', 'excavator')
        .filter(truck_id=truck_id, excavator_id=shift.equipment_id, action=HaulAssignmentAction.ASSIGN)
        .order_by('-assigned_at', '-id')
        .first()
    )
    if not resolved:
        # Ни запрошенное, ни вообще какое-либо назначение для этой пары
        # техники не найдено — восстановить нечего. Вызывающая сторона уже
        # проверила, что самосвал не числится открыто за ДРУГИМ экскаватором
        # (тот случай уходит через свободный ковш, см.
        # _process_excavator_loaded_via_free_bucket) — здесь безопасно
        # завести недостающее назначение по факту этой погрузки.
        resolved = HaulAssignment.objects.create(
            truck_id=truck_id, excavator_id=shift.equipment_id,
            action=HaulAssignmentAction.ASSIGN, status=AssignmentStatus.ACCEPTED,
            assigned_by=access.employee, assigned_at=occurred_at, accepted_at=occurred_at,
        )
        _log_discrepancy(
            access=access, code='assignment_context_changed', process='Погрузка экскаватором',
            description=(
                f'Для пары самосвал {truck_id}/экскаватор {shift.equipment_id} на момент погрузки '
                f'({occurred_at}) не нашлось вообще никакого назначения. Погрузка машиниста принята, '
                f'заведено назначение #{resolved.id} по факту этой погрузки.'
            ),
        )
        return resolved
    code = 'assignment_context_changed' if not requested else 'assignment_time_mismatch'
    _log_discrepancy(
        access=access, code=code, process='Погрузка экскаватором',
        description=(
            f'Запрошенное назначение #{requested_assignment_id} не подошло на момент нажатия '
            f'({occurred_at}) для пары самосвал {truck_id}/экскаватор {shift.equipment_id}. '
            f'Принято назначение #{resolved.id}, действовавшее в это время на этой паре техники '
            f'(или ближайшее известное, если точного совпадения по времени нет).'
        ),
    )
    return resolved


def _manual_load_matches_trip(trip, payload, *, acceptance=None):
    """Return whether two role events describe the same physical load."""
    requested_dump_id = payload.get('dump_point_id')
    requested_rock_id = payload.get('rock_type_id') or payload.get('rock_type')
    try:
        requested_dump_id = int(requested_dump_id)
        requested_rock_id = int(requested_rock_id)
    except (TypeError, ValueError):
        return False
    if (
        trip.excavator_id != int(payload.get('excavator_id') or trip.excavator_id)
        or trip.truck_id != int(payload.get('truck_id') or trip.truck_id)
        or trip.dump_point_id != requested_dump_id
        or trip.rock_type_id != requested_rock_id
        or str(trip.loading_horizon or '') != str(payload.get('loading_horizon') or '')[:64]
        or str(trip.loading_point or '') != str(payload.get('loading_point') or '')[:64]
        or str(trip.loading_block or '') != str(payload.get('loading_block') or '')[:64]
    ):
        return False
    try:
        trip_acceptance_id = trip.free_bucket_acceptance.id
    except (AttributeError, ObjectDoesNotExist):
        trip_acceptance_id = None
    if acceptance is not None:
        return trip_acceptance_id == acceptance.id
    return trip_acceptance_id is None


def _trip_terminal_changed_between(truck_id, *, after, through, exclude_trip_ids=()):
    """Return whether another trip cycle ended inside the supplied interval."""
    from trips.models import Trip

    if not after or not through or through <= after:
        return False
    return Trip.objects.select_for_update(of=('self',)).filter(truck_id=truck_id).exclude(
        pk__in=list(exclude_trip_ids),
    ).filter(
        Q(completed_at__gt=after, completed_at__lte=through)
        | Q(cancelled_at__gt=after, cancelled_at__lte=through)
        | Q(operationally_closed_at__gt=after, operationally_closed_at__lte=through)
    ).exists()


def _truck_loaded_again_by(trip, occurred_at):
    from trips.models import Trip

    loaded_at = trip.loaded_at or trip.created_at
    return Trip.objects.filter(truck_id=trip.truck_id).filter(
        Q(loaded_at__gt=loaded_at, loaded_at__lte=occurred_at)
        | Q(loaded_at__isnull=True, created_at__gt=loaded_at, created_at__lte=occurred_at)
    ).exists()


def _automatic_load_receipt(trip, *, acceptance=None):
    expected_type = (
        'excavator.free_bucket.loaded'
        if acceptance is not None
        else 'excavator.trip.loaded'
    )
    return (
        OfflineFieldEvent.objects.select_for_update(of=('self',))
        .filter(
            trip=trip,
            event_type=expected_type,
            status=OfflineFieldEventStatus.ACCEPTED,
        )
        .order_by('sequence', 'id')
        .first()
    )


def _guard_excavator_load_intent(access, normalized, *, truck, shift, open_trip, expected_id):
    """Resolve a guarded ordinary load before it can replace an unconfirmed trip."""
    from trips.models import OPEN_TRIP_STATUSES, Trip, TripStatus

    payload = normalized['payload']
    intent = payload.get('load_intent')
    if intent is None:
        return None  # Keep the existing contract for receipts saved by older shells.
    if intent not in ('standard', 'new_cycle'):
        _invalid('invalid_load_intent', 'Неизвестный вид погрузки.')
    expected_id = _positive_int(expected_id, field='expected_open_trip_id', required=False)

    occurred_at = normalized['occurred_at']
    if open_trip and open_trip.loaded_at and open_trip.loaded_at <= occurred_at:
        previous = open_trip
    else:
        previous = (
            Trip.objects.select_for_update(of=('self',))
            .filter(truck=truck, loaded_at__lte=occurred_at)
            .exclude(status=TripStatus.CANCELLED)
            # An undated terminal row is not evidence of an open load. Keep
            # actual open statuses and dated closures: a delayed event may
            # predate either the unload or the operational closure.
            .filter(
                Q(status__in=OPEN_TRIP_STATUSES)
                | Q(completed_at__isnull=False)
                | Q(operationally_closed_at__isnull=False)
            )
            .filter(Q(completed_at__isnull=True) | Q(completed_at__gt=occurred_at))
            .filter(Q(operationally_closed_at__isnull=True) | Q(operationally_closed_at__gt=occurred_at))
            .order_by('-loaded_at', '-pk').first()
        )

    if intent == 'new_cycle':
        expected = previous or (
            Trip.objects.filter(truck=truck, loaded_at__lte=occurred_at)
            .exclude(status=TripStatus.CANCELLED)
            .order_by('-loaded_at', '-pk').first()
        )
        if (
            expected is None
            or expected.pk != expected_id
            or (open_trip and open_trip.pk != expected.pk)
            or (open_trip and open_trip.loaded_at and open_trip.loaded_at > occurred_at)
        ):
            _conflict('new_load_confirmation_outdated',
                      'Предыдущий рейс изменился. Сверьте отметку перед новой погрузкой.')
        return None

    if previous is None:
        return None
    if (
        previous.pk == expected_id
        and previous.loading_shift_id == shift.id
        and previous.excavator_operator_id == access.employee_id
        and _manual_load_matches_trip(previous, {**payload, 'truck_id': truck.id, 'excavator_id': shift.equipment_id})
    ):
        return previous
    _conflict('new_load_confirmation_required',
              'Погрузка сохранена для сверки: на момент отметки у самосвала уже был рейс.')


def _automatic_load_authority_matches(receipt, *, assignment=None, acceptance=None):
    if acceptance is not None:
        return bool(receipt)
    if not receipt or assignment is None:
        return False
    return str((receipt.payload or {}).get('assignment_id') or '') == str(assignment.id)


def _claim_trip_for_driver_manual_event(trip, *, access, shift, event_id):
    from trips.models import TripClientAction

    if trip.driver_id not in (None, access.employee_id):
        _conflict(
            'driver_manual_owner_changed',
            'Рейс уже относится к другому водителю.',
        )
    if trip.driver_control_shift_id not in (None, shift.id):
        _conflict(
            'driver_manual_shift_changed',
            'Рейс уже относится к другой смене водителя.',
        )
    driver_fields = []
    if trip.driver_id is None:
        trip.driver = access.employee
        driver_fields.append('driver')
    if trip.driver_control_shift_id is None:
        trip.driver_control_shift = shift
        driver_fields.append('driver_control_shift')
    if not trip.driver_participation_recorded:
        trip.driver_participation_recorded = True
        driver_fields.append('driver_participation_recorded')
    if driver_fields:
        trip.save(update_fields=driver_fields)
    TripClientAction.objects.create(
        action_type='driver_manual_loaded',
        client_action_id=event_id,
        trip=trip,
        actor=access.employee,
    )


def _driver_manual_primary_context(*, excavator, payload, context_snapshot, effective_occurred_at, access=None):
    """Контекст ручного рейса водителя: забой, порода, точка.

    Бой 02.10.2026 (ТЕСТ-1, событие 5157): погрузка без сети пришла после смены
    забоя на сервере — «Настройки забоя изменились», рейс отклонён, а за ним
    цепочкой ещё два. Погрузка состоялась — телефон истина (как ковш в v375):
    расхождение уходит в техлог, рейс записывается с серверным контекстом.
    """
    from assignments.models import ExcavatorPlacement
    from references.models import DumpPoint, RockType
    from trips.free_bucket import canonical_free_bucket_work_context_snapshot

    def discrepancy(description):
        if access is not None:
            _log_discrepancy(
                access=access, code='manual_work_context_changed', process='Ручной рейс водителя',
                description=f'{description} Рейс принят с контекстом сервера.',
            )

    try:
        authoritative = canonical_free_bucket_work_context_snapshot(excavator)
    except ValidationError as error:
        _conflict('manual_work_context_unavailable', '; '.join(error.messages))
    if str(authoritative.get('placement_id') or '') != str(payload.get('placement_id') or ''):
        discrepancy(
            f'Забой экскаватора {excavator} сменился: на телефоне {payload.get("placement_id")}, '
            f'на сервере {authoritative.get("placement_id")}.'
        )
        return authoritative, _driver_manual_selected_point(authoritative, payload, discrepancy)
    # placement_updated_at сознательно не сравнивается напрямую: эта метка
    # сдвигается ЛЮБЫМ пересохранением формы забоя, даже без единого
    # изменившегося значения (save_excavator_work_context ставит её всегда).
    # Боевой случай: водитель 43 отметил погрузку у ЭКС-4, пользователь
    # штатно пересохранил настройки этого же экскаватора уже ПОСЛЕ отметки —
    # порода, горизонт и блок совпадали один в один, но строгое сравнение
    # меток времени всё равно объявило конфликт, и рейс потерялся.
    context_fields = ('rock_type_id', 'loading_horizon', 'loading_block', 'loading_point')
    context_changed = any(
        str(authoritative.get(field) or '') != str(payload.get(field) or '')
        for field in context_fields
    )
    if context_changed:
        # Настройки забоя ДЕЙСТВИТЕЛЬНО другие. Решение пользователя: смотрим,
        # когда сама отметка сделана относительно момента изменения. Отметка
        # раньше изменения — на месте погрузки ещё действовали старые
        # настройки, и рейс принимается с ними (они и есть настоящая история
        # погрузки, а не текущий экран). Отметка в момент изменения или позже
        # — это уже не старые настройки, а устаревшие: телефон прислал то, что
        # на момент погрузки было неверным, и это настоящий конфликт.
        placement = ExcavatorPlacement.objects.select_for_update(of=('self',)).filter(
            pk=authoritative.get('placement_id'),
        ).first()
        changed_at = placement.work_context_updated_at if placement else None
        rock_type = None
        if changed_at is not None and effective_occurred_at < changed_at:
            rock_type_id = _positive_int(payload.get('rock_type_id'), field='rock_type_id')
            rock_type = RockType.objects.filter(pk=rock_type_id, is_active=True).first()
        if rock_type:
            authoritative = {
                **authoritative,
                'rock_type_id': rock_type.id,
                'loading_horizon': str(payload.get('loading_horizon') or '')[:64],
                'loading_block': str(payload.get('loading_block') or '')[:64],
                'loading_point': str(payload.get('loading_point') or '')[:64],
            }
        else:
            discrepancy(
                f'Порода/горизонт/блок забоя {excavator} на телефоне отличаются от сервера '
                f'(изменены {changed_at}, отметка {effective_occurred_at}).'
            )
    client_points = context_snapshot.get('dump_points')
    if not isinstance(client_points, list):
        _invalid('manual_dump_points_required', 'Не сохранён список точек ручного рейса.')
    authoritative_by_id = {str(item['id']): item for item in authoritative['dump_points']}
    client_by_id = {
        str(item.get('id')): item for item in client_points if isinstance(item, dict) and item.get('id')
    }
    dump_id = str(_positive_int(payload.get('dump_point_id'), field='dump_point_id'))
    selected_one_off = context_snapshot.get('selected_one_off') is True
    allowed_client_ids = set(client_by_id)
    if selected_one_off:
        allowed_client_ids.discard(dump_id)
    if set(authoritative_by_id) != allowed_client_ids:
        discrepancy(
            f'Список точек {excavator} на телефоне {sorted(allowed_client_ids)}, '
            f'на сервере {sorted(authoritative_by_id)}.'
        )
    selected = authoritative_by_id.get(dump_id)
    if not selected:
        selected = _driver_manual_selected_point(
            authoritative, payload, discrepancy,
            client_point=client_by_id.get(dump_id), quiet=selected_one_off,
        )
    return authoritative, selected


def _driver_manual_selected_point(authoritative, payload, discrepancy, *, client_point=None, quiet=False):
    """Точка ручного рейса — та, куда водитель ехал (телефон — истина).

    Точка вне настроек забоя или уже выключенная в справочнике (водитель ехал
    по устаревшему списку) — рейс записывается на неё, расхождение в техлог
    (координатор, 02.10.2026). Только если такой точки в справочнике нет вовсе,
    рейс ложится на первую точку забоя; отказ — лишь когда записать не на что.
    """
    from references.models import DumpPoint

    dump_id = _positive_int(payload.get('dump_point_id'), field='dump_point_id')
    for item in authoritative['dump_points']:
        if str(item['id']) == str(dump_id):
            return item
    point = DumpPoint.objects.select_for_update().filter(pk=dump_id).first()
    if point:
        if not point.is_active:
            discrepancy(f'Точка {point} выключена в справочнике.')
        elif not quiet:
            discrepancy(f'Точка {point} не входит в настройки забоя.')
        return {
            'id': point.id,
            'name': str(point),
            'transport_distance_km': (client_point or {}).get('transport_distance_km'),
        }
    if authoritative['dump_points']:
        discrepancy(f'Точки #{dump_id} нет в справочнике, рейс записан на первую точку забоя.')
        return authoritative['dump_points'][0]
    _conflict('manual_dump_point_not_allowed', 'Точка не входит в настройки выбранного экскаватора.')


def _revive_cancelled_free_bucket_by_driver_load(acceptance, *, access, truck, occurred_at):
    """Return a server-cancelled free-bucket right to life by the driver's load mark.

    Бой 28.09.2026 (телефон владельца): водитель включил ковш, погрузился в ручном
    режиме, отметка застряла в очереди, а сервер через 10 минут сам погасил
    неподтверждённый запрос (expire_stale_free_bucket_requests). Когда отметка
    дошла, ответ был «Свободный ковш уже отменён или закрыт» — погрузку отклонили,
    за ней каскадом ещё пять отметок, три рейса не записаны. Нажатие водителя —
    истина (правило владельца): погрузка была, значит право было. Снимаем отмену
    и дальше идём обычным путём (приём отметкой водителя → USED). Не трогаем, только
    если у самосвала уже живёт другое право — два открытых сразу база не допускает.
    """
    from trips.models import FreeBucketAcceptance, FreeBucketAcceptanceStatus

    other_open = (
        FreeBucketAcceptance.objects.select_for_update(of=('self',))
        .filter(
            truck=truck,
            status__in=(
                FreeBucketAcceptanceStatus.REQUESTED,
                FreeBucketAcceptanceStatus.ACCEPTED,
                FreeBucketAcceptanceStatus.USED,
            ),
        )
        .exclude(pk=acceptance.pk)
        .first()
    )
    if other_open:
        _log_discrepancy(
            access=access,
            code='free_bucket_cancelled_not_revived',
            process='driver.trip.loaded',
            description=(
                f'отменённый ковш #{acceptance.id} не восстановлен: у самосвала открыт ковш #{other_open.id}'
            ),
        )
        return acceptance
    cancelled_at = acceptance.cancelled_at
    acceptance.status = (
        FreeBucketAcceptanceStatus.ACCEPTED
        if acceptance.accepted_at
        else FreeBucketAcceptanceStatus.REQUESTED
    )
    acceptance.cancelled_at = None
    acceptance.save(update_fields=['status', 'cancelled_at'])
    _log_discrepancy(
        access=access,
        code='free_bucket_cancelled_revived_by_driver_load',
        process='driver.trip.loaded',
        description=(
            f'ковш #{acceptance.id} был отменён сервером '
            f'{cancelled_at.isoformat() if cancelled_at else "?"}; '
            f'погрузка водителя {occurred_at.isoformat()} записана по факту'
        ),
    )
    return acceptance


def _operator_shift_at_load(excavator, loaded_at):
    """Use the loading instant, not the arrival of an offline driver's receipt."""
    from shifts.models import EmployeeShift
    from trips.views import shift_auto_close_at

    shifts = (
        EmployeeShift.objects.select_related('employee')
        .filter(equipment=excavator, opened_at__lte=loaded_at, workplace_code__in=('excavator_operator', ''))
        .filter(Q(closed_at__isnull=True) | Q(closed_at__gt=loaded_at))
        .order_by('-opened_at', '-pk')
    )
    return next((s for s in shifts if s.closed_at or loaded_at < shift_auto_close_at(s)), None)


def _accept_free_bucket_by_driver_action(acceptance, *, access, excavator, accepted_at):
    """Accept a still-REQUESTED free-bucket right by the driver's own manual load mark.

    Машинист, если он был на смене у экскаватора в момент погрузки, записывается
    принявшим. Без открытой смены право принимается без машиниста: признак
    accepted_by_driver_action допускает это по ограничениям модели. accepted_at —
    ровно время погрузки, чтобы проверка «погрузка раньше приёма» не срабатывала.
    """
    from trips.models import FreeBucketAcceptanceStatus

    operator_shift = _operator_shift_at_load(excavator, accepted_at)
    acceptance.operator = operator_shift.employee if operator_shift else None
    acceptance.loading_shift = operator_shift
    acceptance.accepted_by_driver_action = True
    acceptance.status = FreeBucketAcceptanceStatus.ACCEPTED
    acceptance.accepted_at = accepted_at
    acceptance.save(update_fields=[
        'operator', 'loading_shift', 'accepted_by_driver_action', 'status', 'accepted_at',
    ])
    _log_discrepancy(
        access=access,
        code='free_bucket_accepted_by_driver_action',
        process='driver.trip.loaded',
        description=(
            f'запрос свободного ковша #{acceptance.id} принят отметкой водителя '
            f'{accepted_at.isoformat()}; машинист на смене: '
            f'{"есть" if operator_shift else "нет"}'
        ),
    )
    return acceptance


def _process_driver_loaded(access, normalized):
    """Create or attach one Driver manual-load event to the common Trip row."""
    from assignments.models import HaulAssignment, HaulAssignmentAction
    from downtimes.driver_workflow import close_truck_waiting_loading_downtimes
    from downtimes.models import DowntimeEvent
    from references.models import DumpPoint, RockType
    from trips.free_bucket import freeze_free_bucket_dump_points
    from trips.models import FreeBucketAcceptanceStatus, OPEN_TRIP_STATUSES, Trip, TripClientAction
    from trips.trip_creation import create_loaded_waiting_unload_trip, lock_trip_participant_equipment
    from trips.views import finalize_trip_unloaded, truck_waiting_loading_downtime

    payload = normalized['payload']
    truck_id = _positive_int(payload.get('truck_id'), field='truck_id')
    excavator_id = _positive_int(payload.get('excavator_id'), field='excavator_id')
    lock_idempotency_key('trip_load_pair', f'{excavator_id}:{truck_id}')
    shift = _locked_shift(access, normalized, role_code='driver')
    if truck_id != shift.equipment_id:
        _conflict('driver_manual_truck_changed', 'Самосвал не принадлежит текущей смене водителя.')
    if payload.get('manual_control') is not True:
        _invalid('driver_manual_flag_required', 'Событие не помечено как ручная отправка водителя.')
    if normalized['local_trip_id'] != normalized['event_id']:
        _invalid('driver_manual_local_trip_invalid', 'Локальный ID ручного рейса должен совпадать с ID события.')

    lock_production_state()
    excavator, truck = lock_trip_participant_equipment(
        excavator_id=excavator_id,
        truck_id=truck_id,
    )
    _validate_free_bucket_participants(excavator, truck)
    shift.equipment = truck

    assignment_id = payload.get('assignment_id')
    acceptance_reference = (
        payload.get('free_bucket_acceptance_id')
        or payload.get('free_bucket_acceptance_local_id')
    )
    if bool(assignment_id) == bool(acceptance_reference):
        _invalid(
            'driver_manual_authority_ambiguous',
            'Нужно передать ровно одно основание: назначение или свободный ковш.',
        )

    assignment = None
    acceptance = None
    context_snapshot = normalized.get('context_snapshot') or {}
    if assignment_id:
        assignment = (
            HaulAssignment.objects.select_for_update(of=('self',))
            .select_related('truck', 'excavator')
            .filter(pk=_positive_int(assignment_id, field='assignment_id'), truck_id=truck.id, excavator_id=excavator.id)
            .first()
        )
        if not assignment or assignment.action != HaulAssignmentAction.ASSIGN:
            _conflict('assignment_context_changed', 'Назначение ручного рейса не найдено.')
        if normalized['occurred_at'] < assignment.assigned_at or (
            assignment.ended_at and normalized['occurred_at'] > assignment.ended_at
        ):
            _conflict('assignment_time_mismatch', 'В момент отметки это назначение не действовало.')
        assignment.truck = truck
        assignment.excavator = excavator
        authoritative, selected = _driver_manual_primary_context(
            excavator=excavator,
            payload=payload,
            context_snapshot=context_snapshot,
            effective_occurred_at=normalized['occurred_at'],
            access=access,
        )
        rock_type = RockType.objects.filter(pk=authoritative['rock_type_id']).first()
        dump_point = DumpPoint.objects.select_for_update().filter(pk=selected['id']).first()
        load_context = {
            'loading_horizon': authoritative['loading_horizon'],
            'loading_block': authoritative['loading_block'],
            'loading_point': authoritative['loading_point'],
            'transport_distance_km': selected.get('transport_distance_km'),
        }
    else:
        acceptance = _resolve_free_bucket_acceptance(access, normalized)
        if acceptance.truck_id != truck.id or acceptance.excavator_id != excavator.id:
            _conflict('free_bucket_context_changed', 'Свободный ковш относится к другой технике.')
        owner_fields_mixed = bool(acceptance.requested_by_id) != bool(acceptance.requesting_shift_id)
        if owner_fields_mixed:
            _conflict(
                'free_bucket_request_owner_changed',
                'В запросе свободного ковша нарушена связь со сменой водителя.',
            )
        if acceptance.requested_by_id and (
            acceptance.requested_by_id != access.employee_id
            or acceptance.requesting_shift_id != shift.id
        ):
            _conflict(
                'free_bucket_request_owner_changed',
                'Запрос свободного ковша принадлежит другой смене водителя.',
            )
        if acceptance.status == FreeBucketAcceptanceStatus.CANCELLED:
            acceptance = _revive_cancelled_free_bucket_by_driver_load(
                acceptance, access=access, truck=truck, occurred_at=normalized['occurred_at'],
            )
        if acceptance.status == FreeBucketAcceptanceStatus.REQUESTED:
            # Ручной режим: машинист без приложения, подтверждать запрос некому —
            # раньше здесь был retry «машинист ещё не подтвердил», и телефон водителя
            # крутил его бесконечно (бой 28.09.2026: 260 попыток за ~38 минут, три
            # рейса не записаны, вся очередь за первым событием). По правилу владельца
            # в ручном режиме погрузку определяет водитель: его отметка сама принимает
            # запрос временем погрузки. Машинист, если он на смене у этого экскаватора,
            # записывается как принявший; без смены право живёт без машиниста
            # (accepted_by_driver_action, см. ограничения FreeBucketAcceptance).
            _accept_free_bucket_by_driver_action(
                acceptance, access=access, excavator=excavator, accepted_at=normalized['occurred_at'],
            )
        if acceptance.status not in (
            FreeBucketAcceptanceStatus.ACCEPTED,
            FreeBucketAcceptanceStatus.USED,
        ):
            _conflict('free_bucket_not_available', 'Свободный ковш уже отменён или закрыт.')
        if normalized['occurred_at'] < acceptance.accepted_at:
            _conflict(
                'free_bucket_load_before_accept',
                'Время ручной отправки раньше согласования свободного ковша.',
            )
        if not acceptance.requested_by_id:
            acceptance.requested_by = access.employee
            acceptance.requesting_shift = shift
            acceptance.save(update_fields=['requested_by', 'requesting_shift'])
        load_context = _driver_free_bucket_load_context(
            access, acceptance, payload, occurred_at=normalized['occurred_at'],
        )
        rock_type = load_context['rock_type']
        dump_point = load_context['dump_point']

    if not rock_type or not dump_point:
        _conflict('reference_data_changed', 'Справочные данные ручного рейса больше недоступны.')

    # Сначала ищем рейс, который существовал в момент отметки водителя.
    # Опоздавшая отметка о нём не меняет текущий рейс и его простои.
    terminal_candidates = list(
        Trip.objects.select_for_update(of=('self',))
        .filter(truck=truck, excavator=excavator, created_at__lte=normalized['received_at'])
        .exclude(status__in=OPEN_TRIP_STATUSES)
        .filter(
            Q(completed_at__gte=normalized['occurred_at'], completed_at__lte=normalized['received_at'])
            | Q(cancelled_at__gte=normalized['occurred_at'], cancelled_at__lte=normalized['received_at'])
            | Q(
                operationally_closed_at__gte=normalized['occurred_at'],
                operationally_closed_at__lte=normalized['received_at'],
            )
        )
        .select_related('free_bucket_acceptance')
        .order_by('id')
    )
    terminal_matches = []
    for candidate in terminal_candidates:
        loaded_at = candidate.loaded_at or candidate.created_at
        ended_at = candidate.completed_at or candidate.cancelled_at or candidate.operationally_closed_at
        if ended_at is None or not loaded_at <= normalized['occurred_at'] <= ended_at <= normalized['received_at']:
            continue
        automatic_receipt = _automatic_load_receipt(candidate, acceptance=acceptance)
        if (
            _automatic_load_authority_matches(
                automatic_receipt,
                assignment=assignment,
                acceptance=acceptance,
            )
            and _manual_load_matches_trip(candidate, payload, acceptance=acceptance)
        ):
            terminal_matches.append(candidate)
    if len(terminal_matches) == 1 and not _truck_loaded_again_by(terminal_matches[0], normalized['occurred_at']):
        terminal_trip = terminal_matches[0]
        _claim_trip_for_driver_manual_event(
            terminal_trip,
            access=access,
            shift=shift,
            event_id=normalized['event_id'],
        )
        state = bump_operational_state(
            'OfflineFieldEvent:driver_manual_linked_terminal',
            event_type='trip_changed',
            object_type='Trip',
            object_id=terminal_trip.id,
            payload={
                'action': 'driver_manual_linked_terminal',
                'trip_id': terminal_trip.id,
                'truck_id': terminal_trip.truck_id,
                'excavator_id': terminal_trip.excavator_id,
                'status': terminal_trip.status,
            },
        )
        return {
            'server_ids': {'trip_id': terminal_trip.id, 'shift_id': shift.id},
            'trip_origin': 'excavator',
            'version': state.version,
        }, {'trip': terminal_trip, 'shift': shift, 'equipment': truck}

    # «Ожидание погрузки» — не препятствие, а ровно то, что погрузка завершает: ручная
    # отправка его закрывает (ниже), как и погрузка экскаваторщиком. Любой другой
    # простой погрузку тоже не отменяет — закрывается её временем.
    _close_downtimes_for_load(
        access, truck=truck, excavator=excavator, occurred_at=normalized['occurred_at'],
        process='Ручная отправка водителя',
    )

    released_trip_ids = []
    open_trip = (
        Trip.objects.select_for_update(of=('self',))
        .filter(truck=truck, status__in=OPEN_TRIP_STATUSES)
        .select_related('free_bucket_acceptance')
        .first()
    )
    if open_trip:
        existing_manual = TripClientAction.objects.select_for_update(of=('self',)).filter(
            trip=open_trip,
            action_type='driver_manual_loaded',
        ).first()
        automatic = TripClientAction.objects.select_for_update(of=('self',)).filter(
            trip=open_trip,
            action_type__in=['truck_loaded', 'free_bucket_loaded'],
        ).exists()
        automatic_receipt = _automatic_load_receipt(open_trip, acceptance=acceptance)
        same_cycle = bool(
            automatic_receipt
            and not _trip_terminal_changed_between(
                truck.id,
                after=min(normalized['occurred_at'], automatic_receipt.occurred_at),
                through=max(normalized['occurred_at'], automatic_receipt.occurred_at),
            )
        )
        authority_matches = _automatic_load_authority_matches(
            automatic_receipt,
            assignment=assignment,
            acceptance=acceptance,
        )
        if existing_manual and not automatic:
            previous_loaded_at = open_trip.loaded_at or open_trip.created_at
            if normalized['occurred_at'] <= previous_loaded_at:
                _conflict(
                    'stale_driver_manual_load',
                    'После этой отметки уже сохранён более новый ручной рейс.',
                )
            if not finalize_trip_unloaded(
                open_trip,
                driver=access.employee,
                unloading_shift=shift,
                occurred_at=normalized['occurred_at'],
            ):
                _conflict('driver_manual_cycle_changed', 'Предыдущий ручной рейс уже изменился.')
            TripClientAction.objects.create(
                action_type='driver_manual_cycle_advanced',
                client_action_id=normalized['event_id'],
                trip=open_trip,
                actor=access.employee,
            )
            open_trip = None
        elif (
            not automatic
            or not same_cycle
            or not authority_matches
            or not _manual_load_matches_trip(open_trip, payload, acceptance=acceptance)
        ):
            released_trip_ids = [trip.id for trip in _release_open_trips_unknown_to_worker(
                access, truck, occurred_at=normalized['occurred_at'], process='Ручная погрузка водителя',
            )]
            open_trip = None
        if open_trip:
            _claim_trip_for_driver_manual_event(
                open_trip,
                access=access,
                shift=shift,
                event_id=normalized['event_id'],
            )
            state = bump_operational_state(
                'OfflineFieldEvent:driver_manual_linked', event_type='trip_changed',
                object_type='Trip', object_id=open_trip.id,
                payload={'action': 'driver_manual_linked', 'trip_id': open_trip.id,
                         'truck_id': open_trip.truck_id, 'excavator_id': open_trip.excavator_id},
            )
            return {
                'server_ids': {'trip_id': open_trip.id, 'shift_id': shift.id},
                'trip_origin': 'excavator',
                'version': state.version,
            }, {'trip': open_trip, 'shift': shift, 'equipment': truck}

    if terminal_candidates or _trip_terminal_changed_between(
        truck.id,
        after=normalized['occurred_at'],
        through=normalized['received_at'],
        exclude_trip_ids=released_trip_ids,
    ):
        _conflict(
            'stale_driver_manual_load',
            'После этой отметки состояние рейса уже изменилось; новый рейс не создан.',
        )

    if acceptance and acceptance.status != FreeBucketAcceptanceStatus.ACCEPTED:
        _conflict('free_bucket_already_loaded', 'Погрузка по свободному ковшу уже выполнена.')
    participation = {
        'shift': shift,
        'control_shift': shift,
        'passive': False,
        'code': 'driver_manual',
        'label': '',
    }
    # Credit the machine's shift on the single shared trip. The driver remains
    # the author of the load; no operator action or second trip is synthesized.
    loading_shift = (
        acceptance.loading_shift if acceptance
        else _operator_shift_at_load(excavator, normalized['occurred_at'])
    )
    try:
        trip = create_loaded_waiting_unload_trip(
            assignment=assignment,
            truck=truck if acceptance else None,
            excavator=excavator if acceptance else None,
            free_bucket_acceptance=acceptance,
            excavator_operator=loading_shift.employee if loading_shift else None,
            loading_shift=loading_shift,
            rock_type=rock_type,
            dump_point=dump_point,
            loading_horizon=load_context['loading_horizon'],
            loading_block=load_context['loading_block'],
            loading_point=load_context['loading_point'],
            transport_distance_km=load_context['transport_distance_km'],
            note=str(payload.get('note') or 'Ручная отправка водителем')[:1000],
            participation=participation,
            occurred_at=normalized['occurred_at'],
            resolve_assignment_transition=False,
            driver=access.employee,
            driver_participation_recorded=True,
            load_time_source='driver_device',
        )
    except ValidationError as error:
        _conflict('trip_validation_failed', '; '.join(error.messages))
    TripClientAction.objects.create(
        action_type='driver_manual_loaded',
        client_action_id=normalized['event_id'],
        trip=trip,
        actor=access.employee,
    )
    close_truck_waiting_loading_downtimes(truck, ended_at=normalized['occurred_at'])
    if acceptance:
        acceptance.status = FreeBucketAcceptanceStatus.USED
        acceptance.used_at = normalized['occurred_at']
        acceptance.used_trip = trip
        acceptance.save(update_fields=[
            'status', 'used_at', 'used_trip', *freeze_free_bucket_dump_points(acceptance, load_context),
        ])
    state = bump_operational_state(
        'OfflineFieldEvent:driver_trip_loaded', event_type='trip_changed',
        object_type='Trip', object_id=trip.id,
        # Название точки — для голоса «едем на …» на телефоне водителя, как у погрузки
        # экскаваторщиком (driver-shift-voice-v1.js).
        payload={'action': 'driver_manual_loaded', 'trip_id': trip.id,
                 'truck_id': trip.truck_id, 'excavator_id': trip.excavator_id,
                 'dump_point_id': trip.dump_point_id,
                 'assigned_dump_point_id': trip.assigned_dump_point_id or trip.dump_point_id,
                 'dump_point_name': str(trip.assigned_dump_point or trip.dump_point),
                 'status': trip.status},
    )
    return {
        'server_ids': {'trip_id': trip.id, 'shift_id': shift.id},
        'trip_origin': 'driver_manual',
        'version': state.version,
    }, {'trip': trip, 'shift': shift, 'equipment': truck,
        'free_bucket_acceptance': acceptance}


def _late_excavator_load_slot(*, truck_id, occurred_at, open_trip):
    """Classify a late excavator-loaded event against the truck's known trip history.

    occurred_at здесь всегда раньше open_trip.loaded_at (иначе это не
    «опоздавшее» событие, а обычная более новая погрузка — та идёт обычным
    путём). Возвращает ('same_load', trip) — окно уже существующего рейса
    накрывает occurred_at (та же физическая погрузка, отмеченная повторно),
    либо ('gap', next_trip) — occurred_at в промежутке между рейсами;
    next_trip — тот, что начался сразу после него, по нему рассчитывается
    время закрытия исторической записи.
    """
    from trips.models import Trip, TripStatus

    trips = list(
        Trip.objects.select_for_update()
        .filter(truck_id=truck_id)
        .exclude(status=TripStatus.CANCELLED)
        .order_by('loaded_at')
    )
    for trip in trips:
        if trip.status == TripStatus.LOADED_WAITING_UNLOAD:
            window_end = None
        elif trip.status == TripStatus.UNCONTROLLED:
            window_end = trip.operationally_closed_at
        else:
            window_end = trip.completed_at
        window_start = trip.loaded_at - MAX_FUTURE_CLOCK_SKEW
        if window_start <= occurred_at and (window_end is None or occurred_at <= window_end + MAX_FUTURE_CLOCK_SKEW):
            return 'same_load', trip
    next_trip = next((trip for trip in trips if trip.loaded_at > occurred_at), open_trip)
    return 'gap', next_trip


def _process_late_excavator_load(
    access, normalized, *, shift, excavator, truck, assignment, participation, open_trip, payload,
):
    """Опоздавшее событие погрузки про цикл РАНЬШЕ текущего открытого рейса.

    Правило: опоздавшее событие никогда не гасит и не меняет рейс, погруженный
    позже него — действующий open_trip не трогаем. Дальше — по времени
    нажатия: либо это уже известная серверу погрузка (окно существующего
    рейса накрывает это время — просто лог), либо реальная погрузка,
    провалившаяся в промежуток между рейсами (создаём исторический рейс,
    сразу закрытый как непроконтролированный).
    """
    from references.models import DumpPoint, RockType
    from trips.models import TripClientAction
    from trips.trip_creation import create_loaded_waiting_unload_trip

    slot, ref_trip = _late_excavator_load_slot(
        truck_id=truck.id, occurred_at=normalized['occurred_at'], open_trip=open_trip,
    )
    if slot == 'same_load':
        _log_discrepancy(
            access=access, code='open_trip_changed', process='Погрузка экскаватором',
            description=(
                f'Опоздавшее событие погрузки самосвала {truck} на {normalized["occurred_at"]} '
                f'попадает в окно уже известного рейса #{ref_trip.id} — та же погрузка, повторно '
                f'отмеченная. Новый рейс не создан, действующий рейс #{open_trip.id} не тронут.'
            ),
        )
        state = bump_operational_state(
            'OfflineFieldEvent:excavator_trip_loaded_late_duplicate', event_type='trip_changed',
            object_type='Trip', object_id=ref_trip.id,
            payload={'action': 'truck_loaded_late_duplicate', 'trip_id': ref_trip.id, 'truck_id': truck.id},
        )
        return {
            'server_ids': {'trip_id': ref_trip.id, 'shift_id': shift.id},
            'version': state.version,
        }, {'trip': ref_trip, 'shift': shift, 'equipment': truck}

    dump_point_id = _positive_int(payload.get('dump_point_id'), field='dump_point_id')
    rock_type_id = _positive_int(payload.get('rock_type_id') or payload.get('rock_type'), field='rock_type_id')
    dump_point = DumpPoint.objects.select_for_update().filter(pk=dump_point_id).first()
    rock_type = RockType.objects.filter(pk=rock_type_id).first()
    if not dump_point or not rock_type:
        _conflict('reference_data_changed', 'Справочные данные погрузки больше недоступны.')
    try:
        trip = create_loaded_waiting_unload_trip(
            assignment=assignment,
            excavator_operator=access.employee,
            loading_shift=shift,
            rock_type=rock_type,
            dump_point=dump_point,
            planned_volume_m3=payload.get('planned_volume_m3') or None,
            loading_horizon=str(payload.get('loading_horizon') or '')[:64],
            loading_block=str(payload.get('loading_block') or '')[:64],
            loading_point=payload.get('loading_point'),
            transport_distance_km=payload.get('transport_distance_km') or None,
            downtime_text=payload.get('downtime_text'),
            note=payload.get('note'),
            participation=participation,
            historical_closed_at=ref_trip.loaded_at,
            occurred_at=normalized['occurred_at'],
            resolve_assignment_transition=False,
        )
    except ValidationError as error:
        _conflict('trip_validation_failed', '; '.join(error.messages))
    TripClientAction.objects.create(
        action_type='truck_loaded', client_action_id=normalized['event_id'],
        trip=trip, actor=access.employee,
    )
    _log_discrepancy(
        access=access, code='open_trip_changed', process='Погрузка экскаватором',
        description=(
            f'Опоздавшее событие погрузки самосвала {truck} на {normalized["occurred_at"]} попало в '
            f'промежуток перед рейсом #{ref_trip.id} — создан исторический рейс #{trip.id}, сразу '
            f'закрытый как непроконтролированный на момент начала #{ref_trip.id}. Действующий рейс '
            f'#{open_trip.id} не тронут.'
        ),
    )
    state = bump_operational_state(
        'OfflineFieldEvent:excavator_trip_loaded_historical', event_type='trip_changed',
        object_type='Trip', object_id=trip.id,
        payload={
            'action': 'truck_loaded_historical', 'trip_id': trip.id, 'truck_id': trip.truck_id,
            'excavator_id': trip.excavator_id, 'status': trip.status,
        },
    )
    return {
        'server_ids': {'trip_id': trip.id, 'shift_id': shift.id},
        'version': state.version,
    }, {'trip': trip, 'shift': shift, 'equipment': truck}


def _process_excavator_loaded_via_free_bucket(access, normalized, *, shift, excavator, truck):
    """Самосвал открыто числится за ДРУГИМ экскаватором — грузим через «Свободный ковш».

    Решение пользователя 2026-09-26: это не отказ и не переезд самосвала на
    пульте диспетчера — основной HaulAssignment не трогаем (та же гарантия,
    что и у обычного свободного ковша, trips/free_bucket.py). Приём заводится
    и сразу расходуется одним действием — как если бы машинист успел и
    запросить, и погрузить одним касанием.
    """
    from downtimes.driver_workflow import close_truck_waiting_loading_downtimes
    from downtimes.models import DowntimeEvent
    from shifts.models import EmployeeShift
    from trips.free_bucket import resolve_free_bucket_load_context
    from trips.models import (
        FreeBucketAcceptance, FreeBucketAcceptanceStatus, OPEN_TRIP_STATUSES, Trip, TripClientAction,
    )
    from trips.trip_creation import create_loaded_waiting_unload_trip
    from trips.views import notify_driver_truck_loaded, reconcile_excavator_waiting_for_trucks

    payload = normalized['payload']
    if Trip.objects.select_for_update().filter(truck=truck, status__in=OPEN_TRIP_STATUSES).exists():
        _conflict('open_trip_exists', 'Самосвал уже находится в незавершённом рейсе.')
    _close_downtimes_for_load(
        access, truck=truck, excavator=excavator, occurred_at=normalized['occurred_at'],
        process='Погрузка машинистом через свободный ковш',
    )
    acceptance = FreeBucketAcceptance.objects.create(
        client_acceptance_id=normalized['event_id'],
        truck=truck,
        excavator=excavator,
        operator=access.employee,
        loading_shift=shift,
        primary_assignment=_free_bucket_primary_assignment(truck),
        status=FreeBucketAcceptanceStatus.ACCEPTED,
        occurred_at=normalized['occurred_at'],
        received_at=normalized['received_at'],
        accepted_at=normalized['occurred_at'],
        work_context_snapshot=_free_bucket_work_context_snapshot(excavator),
    )
    try:
        load_context = resolve_free_bucket_load_context(acceptance, payload)
    except ValidationError as error:
        _conflict('trip_validation_failed', '; '.join(error.messages))
    dump_point = load_context['dump_point']
    rock_type = load_context['rock_type']
    driver_shift = (
        EmployeeShift.objects.select_for_update(of=('self',))
        .filter(equipment_id=truck.id, opened_at__lte=normalized['occurred_at'])
        .filter(Q(closed_at__isnull=True) | Q(closed_at__gte=normalized['occurred_at']))
        .filter(Q(workplace_code='driver') | Q(workplace_code='', equipment__equipment_type__name='Самосвал'))
        .order_by('-opened_at', '-id').first()
    )
    manual_control = payload.get('manual_control') is True or not bool(driver_shift)
    participation = {
        'shift': driver_shift,
        'control_shift': None if manual_control else driver_shift,
        'passive': manual_control,
        'code': 'free_bucket_manual' if manual_control else 'free_bucket_driver_shift',
        'label': '',
    }
    try:
        trip = create_loaded_waiting_unload_trip(
            assignment=None, truck=truck, excavator=excavator, free_bucket_acceptance=acceptance,
            excavator_operator=access.employee, loading_shift=shift, rock_type=rock_type, dump_point=dump_point,
            planned_volume_m3=payload.get('planned_volume_m3') or None,
            loading_horizon=load_context['loading_horizon'],
            loading_block=load_context['loading_block'],
            loading_point=load_context['loading_point'],
            transport_distance_km=load_context['transport_distance_km'],
            downtime_text=payload.get('downtime_text'),
            note=str(payload.get('note') or 'Свободный ковш (назначение занято другим экскаватором)')[:1000],
            participation=participation,
            occurred_at=normalized['occurred_at'], resolve_assignment_transition=False,
        )
    except ValidationError as error:
        _conflict('trip_validation_failed', '; '.join(error.messages))
    acceptance.status = FreeBucketAcceptanceStatus.USED
    acceptance.used_at = normalized['occurred_at']
    acceptance.used_trip = trip
    acceptance.save(update_fields=['status', 'used_at', 'used_trip'])
    TripClientAction.objects.create(
        action_type='free_bucket_loaded', client_action_id=normalized['event_id'], trip=trip, actor=access.employee,
    )
    close_truck_waiting_loading_downtimes(truck, ended_at=normalized['occurred_at'])
    reconcile_excavator_waiting_for_trucks(
        excavator, access.employee, start_when_empty=True, occurred_at=normalized["occurred_at"],
    )
    _log_discrepancy(
        access=access, code='assignment_context_changed', process='Погрузка экскаватором',
        description=(
            f'Самосвал {truck} на момент погрузки ({normalized["occurred_at"]}) открыто числился за '
            f'другим экскаватором. Погрузка машиниста принята через свободный ковш (приём #{acceptance.id}, '
            f'сразу использован), основное назначение самосвала на пульте не тронуто.'
        ),
    )
    state = bump_operational_state(
        'OfflineFieldEvent:excavator_trip_loaded_free_bucket_fallback', event_type='trip_changed',
        object_type='Trip', object_id=trip.id,
        payload={'action': 'free_bucket_loaded', 'trip_id': trip.id, 'truck_id': trip.truck_id,
                 'excavator_id': trip.excavator_id, 'free_bucket_acceptance_id': acceptance.id},
    )
    transaction.on_commit(lambda: notify_driver_truck_loaded(trip))
    return {
        'server_ids': {'trip_id': trip.id, 'free_bucket_acceptance_id': acceptance.id, 'shift_id': shift.id},
        'version': state.version,
    }, {'trip': trip, 'shift': shift, 'equipment': truck}


def _finished_driver_load(*, assignment, shift, occurred_at, payload):
    """A queued operator swipe can arrive after the driver's entire trip."""
    from trips.models import Trip, TripStatus

    # Never infer a duplicate just from matching machine numbers or proximity.
    # Require the same assignment, loading context and actual trip interval.
    candidates = Trip.objects.select_for_update(of=('self',)).filter(
        truck_id=assignment.truck_id, excavator_id=assignment.excavator_id,
        loading_shift=shift, excavator_operator_id=shift.employee_id,
        load_time_source='driver_device', status=TripStatus.COMPLETED,
        loaded_at__lte=occurred_at, completed_at__gt=occurred_at,
    )
    for candidate in candidates:
        if not _manual_load_matches_trip(candidate, payload):
            continue
        receipt = OfflineFieldEvent.objects.filter(
            trip=candidate, event_type='driver.trip.loaded', status=OfflineFieldEventStatus.ACCEPTED,
        ).first()
        if receipt and str((receipt.payload or {}).get('assignment_id')) == str(assignment.pk):
            return candidate
    return None


def _process_excavator_loaded(access, normalized):
    from assignments.models import AssignmentStatus, HaulAssignment, HaulAssignmentAction
    from downtimes.driver_workflow import close_truck_waiting_loading_downtimes
    from downtimes.models import DowntimeEvent
    from references.models import DumpPoint, RockType
    from trips.manual_loading import attach_pending_excavator_trip_to_driver_shift, may_replace_open_trip
    from trips.models import OPEN_TRIP_STATUSES, Trip, TripClientAction
    from trips.trip_creation import create_loaded_waiting_unload_trip, lock_trip_participant_equipment
    from trips.views import (
        excavator_truck_load_block,
        notify_driver_truck_loaded,
        reconcile_excavator_waiting_for_trucks,
    )

    payload = normalized['payload']
    truck_id = _positive_int(payload.get('truck_id'), field='truck_id')
    assignment_id = _positive_int(payload.get('assignment_id'), field='assignment_id')
    excavator_id = _positive_int(normalized.get('equipment_id'), field='equipment_id')
    lock_idempotency_key('trip_load_pair', f'{excavator_id}:{truck_id}')
    shift = _locked_shift(access, normalized, role_code='excavator_operator')
    lock_production_state()
    excavator, truck = lock_trip_participant_equipment(excavator_id=shift.equipment_id, truck_id=truck_id)
    shift.equipment = excavator
    from trips.free_bucket import active_free_bucket_acceptance_for_truck
    pending_acceptance = active_free_bucket_acceptance_for_truck(truck, for_update=True, reservation_only=True)
    if pending_acceptance:
        _conflict(
            'free_bucket_acceptance_required',
            'Самосвал принят под свободный ковш; погрузка возможна только через этот временный приём.',
        )
    open_assignments = (
        HaulAssignment.objects.select_for_update(of=('self',))
        .filter(truck_id=truck_id, ended_at__isnull=True, assigned_at__lte=normalized['occurred_at'])
        .exclude(status=AssignmentStatus.CANCELLED)
    )
    # During a transfer the previous accepted assignment remains open. A load
    # against the incoming assignment completes that transfer through the regular path.
    if open_assignments.exclude(excavator_id=shift.equipment_id).exists() and not open_assignments.filter(
        pk=assignment_id,
        excavator_id=shift.equipment_id,
        action=HaulAssignmentAction.ASSIGN,
        status=AssignmentStatus.PENDING,
    ).exists():
        # Самосвал открыто числится за ДРУГИМ экскаватором прямо сейчас —
        # машинист истина по погрузке, отказа быть не должно, но и основное
        # назначение на пульте диспетчера трогать нельзя (правило: свободный
        # ковш не меняет HaulAssignment). Решение пользователя 2026-09-26:
        # это ровно случай «Свободный ковш» — проводим через существующую
        # механику trips/free_bucket.py, а не через обычное назначение.
        return _process_excavator_loaded_via_free_bucket(
            access, normalized, shift=shift, excavator=excavator, truck=truck,
        )
    assignment = _historical_excavator_assignment(
        access=access, shift=shift, truck_id=truck_id, requested_assignment_id=assignment_id,
        occurred_at=normalized['occurred_at'],
    )
    assignment.truck = truck
    assignment.excavator = excavator
    from shifts.models import EmployeeShift

    historical_driver_shift = (
        EmployeeShift.objects.select_for_update(of=('self',))
        .filter(
            equipment_id=truck_id,
            opened_at__lte=normalized['occurred_at'],
        )
        .filter(Q(closed_at__isnull=True) | Q(closed_at__gte=normalized['occurred_at']))
        .filter(
            Q(workplace_code='driver')
            | Q(workplace_code='', equipment__equipment_type__name='Самосвал')
        )
        .order_by('-opened_at', '-id')
        .first()
    )
    without_driver_shift = historical_driver_shift is None
    manual_control = payload.get('manual_control') is True or without_driver_shift
    participation = {
        'shift': historical_driver_shift,
        'control_shift': None if manual_control else historical_driver_shift,
        'passive': manual_control,
        'code': 'offline_manual' if manual_control else 'historical_driver_shift',
        'label': '',
    }
    open_trip = (
        Trip.objects.select_for_update().filter(truck_id=truck_id, status__in=OPEN_TRIP_STATUSES).first()
    )
    merge_driver_trip = False
    expected_local = str(payload.get('expected_open_trip_local_id') or '').strip()
    expected_id = payload.get('expected_open_trip_id')
    linked_previous = None
    if expected_local:
        previous_event = (
            OfflineFieldEvent.objects.select_for_update(of=('self',))
            .filter(
                actor=access.employee, device_id=normalized['device_id'],
                local_trip_id=expected_local, event_type='excavator.trip.loaded',
                status=OfflineFieldEventStatus.ACCEPTED, trip__isnull=False,
            )
            .order_by('sequence', 'id').first()
        )
        if not previous_event:
            _retry('previous_trip_pending', 'Предыдущая offline-погрузка ещё не принята.')
        linked_previous = previous_event.trip
        expected_id = linked_previous.id
    if (
        not expected_id and payload.get('load_intent') in (None, 'standard')
        and (not open_trip or (open_trip.loaded_at and normalized['occurred_at'] < open_trip.loaded_at))
    ):
        finished = _finished_driver_load(
            assignment=assignment, shift=shift, occurred_at=normalized['occurred_at'], payload=payload,
        )
        if finished:
            return {
                'server_ids': {'trip_id': finished.id, 'shift_id': shift.id},
                'load_already_recorded': True,
                'version': _current_operational_version(),
            }, {'trip': finished, 'shift': shift, 'equipment': truck}
    if open_trip:
        manual_receipt = (
            OfflineFieldEvent.objects.select_for_update(of=('self',))
            .filter(
                trip=open_trip,
                event_type='driver.trip.loaded',
                status=OfflineFieldEventStatus.ACCEPTED,
            )
            .order_by('sequence', 'id')
            .first()
        )
        merge_driver_trip = bool(
            not expected_id
            and manual_receipt
            and str((manual_receipt.payload or {}).get('assignment_id') or '') == str(assignment.id)
            and not _trip_terminal_changed_between(
                truck.id,
                after=min(normalized['occurred_at'], manual_receipt.occurred_at),
                through=max(normalized['occurred_at'], manual_receipt.occurred_at),
            )
            and _manual_load_matches_trip(
                open_trip,
                {**payload, 'excavator_id': excavator.id},
            )
            and not TripClientAction.objects.select_for_update(of=('self',)).filter(
                trip=open_trip,
                action_type='truck_loaded',
            ).exists()
        )
    if not merge_driver_trip:
        repeated_trip = _guard_excavator_load_intent(
            access, normalized, truck=truck, shift=shift, open_trip=open_trip, expected_id=expected_id,
        )
        if repeated_trip:
            return {
                'server_ids': {'trip_id': repeated_trip.id, 'shift_id': shift.id},
                'load_already_recorded': True,
                'version': _current_operational_version(),
            }, {'trip': repeated_trip, 'shift': shift, 'equipment': truck}
        if open_trip:
            trip_mismatch = str(expected_id or '') != str(open_trip.id)
            prior_is_own_offline_event = bool(linked_previous and linked_previous.id == open_trip.id)
            replace_blocked = not prior_is_own_offline_event and not may_replace_open_trip(open_trip, participation)
            if (trip_mismatch or replace_blocked) and normalized['occurred_at'] < open_trip.loaded_at:
                # Это событие про цикл РАНЬШЕ действующего рейса — опоздавший пакет,
                # не более новая погрузка. Действующий рейс #{open_trip.id} не гасим
                # (правило: опоздавшее событие не закрывает и не меняет рейс,
                # погруженный позже него) — разбираем отдельно, по времени.
                return _process_late_excavator_load(
                    access, normalized, shift=shift, excavator=excavator, truck=truck,
                    assignment=assignment, participation=participation,
                    open_trip=open_trip, payload=payload,
                )
            if trip_mismatch:
                _log_discrepancy(
                    access=access, code='open_trip_changed', process='Погрузка экскаватором',
                    description=(
                        f'Машинист грузит самосвал {truck}, но открытый рейс #{open_trip.id} на сервере '
                        f'не совпал с ожидаемым (#{expected_id or "—"}). Погрузка принята, старый рейс '
                        f'закрыт как непроконтролированный (uncontrolled), засчитан тому, кто грузил.'
                    ),
                )
            if replace_blocked:
                _log_discrepancy(
                    access=access, code='open_trip_cannot_be_replaced', process='Погрузка экскаватором',
                    description=(
                        f'Машинист грузит самосвал {truck} поверх действующего рейса #{open_trip.id}, '
                        f'хотя по правилам замены рейс нельзя заменять. Погрузка машиниста принята как '
                        f'истина, старый рейс закрыт как непроконтролированный, засчитан тому, кто грузил.'
                    ),
                )
    truck_downtime = (
        DowntimeEvent.objects.select_for_update(of=('self',))
        .select_related('reason')
        .filter(equipment=truck, ended_at__isnull=True)
        .order_by('-started_at', '-id')
        .first()
    )
    excavator_downtimes = list(
        DowntimeEvent.objects.select_for_update(of=('self',))
        .select_related('reason')
        .filter(equipment=excavator, ended_at__isnull=True)
        .order_by('id')
    )
    if (
        (truck_downtime and truck_downtime.started_at > normalized['occurred_at'])
        or any(item.started_at > normalized['occurred_at'] for item in excavator_downtimes)
    ):
        _log_discrepancy(
            access=access, code='newer_downtime_exists', process='Погрузка экскаватором',
            description=(
                f'Погрузка самосвала {truck} на {normalized["occurred_at"]} принята, хотя после неё '
                f'по времени уже зафиксирован простой техники. Порядок событий — по времени нажатия.'
            ),
        )
    load_block = excavator_truck_load_block(
        assignment,
        current_excavator=excavator,
        active_trip=False if merge_driver_trip else (open_trip or False),
        active_downtime=truck_downtime or False,
        manual_control=manual_control,
        participation=participation,
        has_open_truck_shift=bool(historical_driver_shift),
        allow_missing_driver_shift=without_driver_shift,
    )
    if load_block:
        _conflict(load_block['code'], load_block['label'])
    if manual_control and (
        not excavator.is_active
        or any(item.reason.is_critical for item in excavator_downtimes)
    ):
        _conflict('excavator_unavailable', 'Экскаватор недоступен для работы.')
    dump_point_id = _positive_int(payload.get('dump_point_id'), field='dump_point_id')
    rock_type_id = _positive_int(payload.get('rock_type_id') or payload.get('rock_type'), field='rock_type_id')
    dump_point = DumpPoint.objects.select_for_update().filter(pk=dump_point_id).first()
    rock_type = RockType.objects.filter(pk=rock_type_id).first()
    if not dump_point or not rock_type:
        _conflict('reference_data_changed', 'Справочные данные погрузки больше недоступны.')
    try:
        if merge_driver_trip:
            trip = open_trip
            trip.excavator_operator = access.employee
            trip.loading_shift = shift
            trip.loaded_at = normalized['occurred_at']
            trip.load_received_at = timezone.now()
            trip.load_time_source = 'excavator_device'
            trip.save(update_fields=[
                'excavator_operator', 'loading_shift', 'loaded_at',
                'load_received_at', 'load_time_source',
            ])
        else:
            # Между чтением open_trip выше и этим вызовом рейс мог уже смениться
            # (другое событие того же батча его закрыло/заменило) — перечитываем
            # под блокировкой то, что открыто прямо сейчас, и закрываем именно
            # его; отказа тут быть не должно (правило: сервер не отклоняет
            # погрузку машиниста).
            current_open_trip = (
                Trip.objects.select_for_update()
                .filter(truck_id=truck_id, status__in=OPEN_TRIP_STATUSES)
                .first()
            )
            trip = create_loaded_waiting_unload_trip(
            assignment=assignment,
            excavator_operator=access.employee,
            loading_shift=shift,
            rock_type=rock_type,
            dump_point=dump_point,
            planned_volume_m3=payload.get('planned_volume_m3') or None,
            loading_horizon=str(payload.get('loading_horizon') or '')[:64],
            loading_block=str(payload.get('loading_block') or '')[:64],
            loading_point=payload.get('loading_point'),
            transport_distance_km=payload.get('transport_distance_km') or None,
            downtime_text=payload.get('downtime_text'),
            note=payload.get('note'),
            participation=participation,
            driver_participation_recorded=True if without_driver_shift else None,
            supersede_trip=current_open_trip,
            occurred_at=normalized['occurred_at'],
            resolve_assignment_transition=(
                assignment.ended_at is None
                and assignment.status in {AssignmentStatus.ACCEPTED, AssignmentStatus.PENDING}
            ),
        )
    except ValidationError as error:
        _conflict('trip_validation_failed', '; '.join(error.messages))
    if normalized.get('clock_adjusted'):
        trip.load_received_at = normalized['received_at']
        trip.load_time_source = 'server_receipt'
        trip.save(update_fields=['load_received_at', 'load_time_source'])
    if without_driver_shift and trip.loaded_at:
        current_driver_shift = (
            EmployeeShift.objects.filter(
                equipment_id=truck_id, workplace_code='driver', closed_at__isnull=True,
                opened_at__gte=trip.loaded_at,
            )
            .order_by('-opened_at', '-id')
            .first()
        )
        if current_driver_shift:
            attached_trip = attach_pending_excavator_trip_to_driver_shift(current_driver_shift)
            if attached_trip and attached_trip.pk == trip.pk:
                trip.driver_control_shift = current_driver_shift
    TripClientAction.objects.create(
        action_type='truck_loaded', client_action_id=normalized['event_id'],
        trip=trip, actor=access.employee,
    )
    if open_trip and not merge_driver_trip:
        TripClientAction.objects.create(
            action_type='truck_load_supersede', client_action_id=normalized['event_id'],
            trip=open_trip, actor=access.employee,
        )
    close_truck_waiting_loading_downtimes(truck, ended_at=normalized['occurred_at'])
    for downtime in excavator_downtimes:
        downtime.ended_at = normalized['occurred_at']
        downtime.save(update_fields=['ended_at'])
    reconcile_excavator_waiting_for_trucks(
        excavator, access.employee, start_when_empty=True, occurred_at=normalized["occurred_at"],
    )
    state = bump_operational_state(
        'OfflineFieldEvent:excavator_trip_loaded', event_type='trip_changed',
        object_type='Trip', object_id=trip.id,
        payload={
            'action': 'truck_loaded',
            'trip_id': trip.id,
            'truck_id': trip.truck_id,
            'excavator_id': trip.excavator_id,
            'excavator_ids': [trip.excavator_id],
            'driver_participation_recorded': trip.driver_participation_recorded,
            'driver_control_shift_id': trip.driver_control_shift_id,
            'dump_point_id': trip.dump_point_id,
            'assigned_dump_point_id': trip.assigned_dump_point_id,
            'actual_dump_point_id': trip.actual_dump_point_id,
            'dump_point_name': str(trip.assigned_dump_point or trip.dump_point),
            'status': trip.status,
        },
    )
    transaction.on_commit(lambda: notify_driver_truck_loaded(trip))
    return {
        'server_ids': {'trip_id': trip.id, 'shift_id': shift.id},
        'version': state.version,
    }, {'trip': trip, 'shift': shift, 'equipment': truck}


def _flag_discrepancy(*, access, conflict_type, process, description):
    """Record a discrepancy WITHOUT blocking the worker's action.

    Пользователь: «Водитель и экскаваторщик — истина и источник данных.
    Телефон решает всё сам и сразу, без ожидания ответа сервера. Сервер —
    статист: записывает то, что прислал телефон, и подсказывает, когда
    спросят. Сервер не имеет права отклонять, отменять, автозакрывать,
    переписывать или блокировать действия работника».

    Это НЕ то же самое, что _conflict(): та функция прерывает транзакцию
    целиком, и действие работника не сохраняется вовсе. Эта — пишет
    расхождение в уже существующий, охраняемый разбор (AdminConflict,
    экран «Административные конфликты» у диспетчера), а действие работника
    применяется как есть, тем же вызовом, что и раньше. Вызывать ДО того,
    как процессор вернёт результат, а не в обработчике исключения.
    """
    from users.models import AdminConflict

    AdminConflict.objects.get_or_create(
        employee=access.employee,
        role=access.role,
        conflict_type=conflict_type,
        process=process,
        description=description,
    )


def _create_free_bucket_load_review(*, access, normalized, receipt, problem):
    """Place an irreconcilable actual free-bucket load in existing review UI.

    The immutable offline receipt remains the evidence; the linked
    administrative conflict gives a responsible employee the existing,
    audited status-resolution workflow.
    """
    if (
        problem.status != OfflineFieldEventStatus.CONFLICT
        or normalized.get('event_type') != 'excavator.free_bucket.loaded'
    ):
        return
    from users.models import AdminConflict

    payload = normalized.get('payload') or {}
    truck = payload.get('truck_number') or payload.get('truck_id') or 'не указан'
    dump_point = payload.get('dump_point_name') or payload.get('dump_point_id') or 'не указана'
    description = (
        f'Offline-событие {receipt.event_id}: погрузка самосвала {truck} '
        f'под свободным ковшом на точку {dump_point}. Причина: {problem.message}'
    )
    AdminConflict.objects.get_or_create(
        employee=access.employee,
        role=access.role,
        conflict_type='Спорная погрузка под свободным ковшом',
        process='Свободный ковш',
        description=description,
    )


def _process_excavator_loaded_cancelled(access, normalized):
    from trips.models import Trip, TripClientAction, TripStatus
    from trips.views import reconcile_excavator_waiting_for_trucks

    shift = _locked_shift(access, normalized, role_code='excavator_operator')
    lock_production_state()
    trip = _resolve_trip_reference(access, normalized)
    if trip.loading_shift_id != shift.id or trip.excavator_operator_id != access.employee_id:
        _conflict('trip_owner_changed', 'Рейс не принадлежит этой смене машиниста.')
    if normalized['occurred_at'] < (trip.loaded_at or trip.created_at):
        _log_discrepancy(
            access=access, code='cancel_before_load', process='Отмена погрузки',
            description=(
                f'Отмена рейса #{trip.id} на {normalized["occurred_at"]} раньше времени погрузки '
                f'({trip.loaded_at or trip.created_at}). Принято по времени нажатия.'
            ),
        )
    if trip.status == TripStatus.CANCELLED:
        state = bump_operational_state(
            'OfflineFieldEvent:excavator_trip_loaded_cancelled', event_type='trip_changed',
            object_type='Trip', object_id=trip.id,
            payload={'action': 'truck_loaded_cancel', 'trip_id': trip.id, 'truck_id': trip.truck_id,
                     'excavator_id': trip.excavator_id, 'status': trip.status},
        )
        return {'server_ids': {'trip_id': trip.id, 'shift_id': shift.id}, 'version': state.version}, {
            'trip': trip, 'shift': shift, 'equipment': trip.truck,
        }
    if trip.status != TripStatus.LOADED_WAITING_UNLOAD:
        _conflict('trip_not_cancellable', 'Рейс уже завершён или заменён.')
    trip.status = TripStatus.CANCELLED
    trip.cancelled_at = normalized['occurred_at']
    trip.save(update_fields=['status', 'cancelled_at'])
    from trips.free_bucket import close_free_bucket_acceptance_for_trip
    close_free_bucket_acceptance_for_trip(trip, closed_at=trip.cancelled_at)
    previous = Trip.objects.select_for_update().filter(
        superseded_by=trip, status=TripStatus.UNCONTROLLED,
    ).first()
    if previous:
        previous.status = TripStatus.LOADED_WAITING_UNLOAD
        previous.operationally_closed_at = None
        previous.closure_recorded_by = None
        previous.superseded_by = None
        previous.save(update_fields=['status', 'operationally_closed_at', 'closure_recorded_by', 'superseded_by'])
    TripClientAction.objects.create(
        action_type='truck_loaded_cancel', client_action_id=normalized['event_id'],
        trip=trip, actor=access.employee,
    )
    reconcile_excavator_waiting_for_trucks(trip.excavator, occurred_at=normalized["occurred_at"])
    state = bump_operational_state(
        'OfflineFieldEvent:excavator_trip_loaded_cancelled', event_type='trip_changed',
        object_type='Trip', object_id=trip.id,
        payload={'action': 'truck_loaded_cancel', 'trip_id': trip.id, 'truck_id': trip.truck_id,
                 'excavator_id': trip.excavator_id, 'status': trip.status},
    )
    return {'server_ids': {'trip_id': trip.id, 'shift_id': shift.id}, 'version': state.version}, {
        'trip': trip, 'shift': shift, 'equipment': trip.truck,
    }


def _process_driver_loaded_cancelled(access, normalized):
    """Cancel only the Driver's latest open manual-load mark."""
    from trips.free_bucket import close_free_bucket_acceptance_for_trip
    from trips.models import OPEN_TRIP_STATUSES, Trip, TripClientAction, TripStatus
    from trips.trip_creation import lock_trip_participant_equipment
    from trips.views import reconcile_excavator_waiting_for_trucks

    payload = normalized['payload']
    truck_id = _positive_int(payload.get('truck_id'), field='truck_id')
    excavator_id = _positive_int(payload.get('excavator_id'), field='excavator_id')
    dump_point_id = _positive_int(payload.get('dump_point_id'), field='dump_point_id')
    if payload.get('manual_control') is not True:
        _invalid(
            'driver_manual_flag_required',
            'Событие не помечено как отмена ручной отправки водителя.',
        )

    lock_idempotency_key('trip_load_pair', f'{excavator_id}:{truck_id}')
    shift = _locked_shift(access, normalized, role_code='driver')
    if truck_id != shift.equipment_id:
        _conflict(
            'driver_manual_truck_changed',
            'Самосвал не принадлежит текущей смене водителя.',
        )
    lock_production_state()
    excavator, truck = lock_trip_participant_equipment(
        excavator_id=excavator_id,
        truck_id=truck_id,
    )
    trip = _resolve_trip_reference(access, normalized)
    if trip.truck_id != truck.id or trip.excavator_id != excavator.id:
        _conflict(
            'driver_manual_trip_changed',
            'Последний ручной рейс относится к другой технике.',
        )
    if (
        trip.driver_id != access.employee_id
        or trip.driver_control_shift_id != shift.id
        or not trip.driver_participation_recorded
    ):
        _conflict(
            'trip_owner_changed',
            'Ручной рейс не принадлежит текущей смене водителя.',
        )
    if normalized['occurred_at'] < (trip.loaded_at or trip.created_at):
        _conflict(
            'cancel_before_load',
            'Время отмены раньше времени ручной погрузки.',
        )
    if trip.status != TripStatus.LOADED_WAITING_UNLOAD:
        _conflict(
            'trip_not_cancellable',
            'Последний ручной рейс уже завершён, отменён или заменён следующим.',
        )
    current_open_trip = Trip.objects.select_for_update(of=('self',)).filter(
        truck=truck,
        status__in=OPEN_TRIP_STATUSES,
    ).first()
    if not current_open_trip or current_open_trip.id != trip.id:
        _conflict(
            'driver_manual_trip_changed',
            'После этого ручного рейса состояние самосвала уже изменилось.',
        )
    actual_dump_point_id = trip.actual_dump_point_id or trip.dump_point_id
    if actual_dump_point_id != dump_point_id:
        _conflict(
            'driver_manual_dump_point_changed',
            'Точка последнего ручного рейса уже изменилась.',
        )
    if not TripClientAction.objects.select_for_update(of=('self',)).filter(
        trip=trip,
        action_type='driver_manual_loaded',
        actor=access.employee,
    ).exists():
        _conflict(
            'driver_manual_trip_required',
            'Отменять свайпом можно только ручной рейс этого водителя.',
        )
    if TripClientAction.objects.select_for_update(of=('self',)).filter(
        trip=trip,
        action_type__in=['truck_loaded', 'free_bucket_loaded'],
    ).exists():
        _conflict(
            'automatic_load_cannot_be_cancelled_by_driver',
            'Фактическую погрузку машиниста нельзя отменить из ручного режима водителя.',
        )

    trip.status = TripStatus.CANCELLED
    trip.cancelled_at = normalized['occurred_at']
    trip.save(update_fields=['status', 'cancelled_at'])
    close_free_bucket_acceptance_for_trip(trip, closed_at=trip.cancelled_at)
    # Рейс отменён — самосвал пустой: ожидание разгрузки больше не к чему.
    from downtimes.driver_workflow import close_truck_unloading_wait_downtimes
    close_truck_unloading_wait_downtimes(trip.truck, ended_at=trip.cancelled_at)
    TripClientAction.objects.create(
        action_type='driver_manual_loaded_cancel',
        client_action_id=normalized['event_id'],
        trip=trip,
        actor=access.employee,
    )
    reconcile_excavator_waiting_for_trucks(excavator, occurred_at=normalized["occurred_at"])
    state = bump_operational_state(
        'OfflineFieldEvent:driver_manual_loaded_cancelled',
        event_type='trip_changed',
        object_type='Trip',
        object_id=trip.id,
        payload={
            'action': 'driver_manual_loaded_cancel',
            'trip_id': trip.id,
            'truck_id': trip.truck_id,
            'excavator_id': trip.excavator_id,
            'status': trip.status,
        },
    )
    return {
        'server_ids': {'trip_id': trip.id, 'shift_id': shift.id},
        'trip_origin': 'driver_manual',
        'version': state.version,
    }, {'trip': trip, 'shift': shift, 'equipment': truck}


def _allows_late_driver_manual_completion(trip, *, access, shift, normalized):
    """Accept only a saved offline close of a cycle already linked to this device's load."""
    from trips.manual_loading import manual_dump_card_deadline
    from trips.models import DispatcherActionLog, DispatcherActionType, TripStatus

    occurred_at = normalized['occurred_at']
    if (
        not trip.operationally_closed_at
        or not normalized['local_trip_id']
        or normalized.get('clock_adjusted')
        or (shift.closed_at and occurred_at > shift.closed_at)
    ):
        return False
    if occurred_at > trip.operationally_closed_at and (
        trip.closure_recorded_by_id is not None
        or trip.superseded_by_id is not None
        or trip.operationally_closed_at != manual_dump_card_deadline(trip)
    ):
        return False

    load = OfflineFieldEvent.objects.filter(
        event_id__in=normalized['depends_on'],
        local_trip_id=normalized['local_trip_id'],
        device_id=normalized['device_id'],
        actor_id=access.employee_id,
        access=access,
        shift=shift,
        trip=trip,
        event_type='driver.trip.loaded',
        status=OfflineFieldEventStatus.ACCEPTED,
        occurred_at__lte=occurred_at,
        received_at__gt=occurred_at,
        result_payload__trip_origin='excavator',
    ).first()
    if not load or not load.payload.get('assignment_id') or _truck_loaded_again_by(trip, occurred_at):
        return False

    # A separate manual credit may already cover this trip. Its exact load is unknown.
    return not DispatcherActionLog.objects.filter(
        action_type=DispatcherActionType.MANUAL_TRIP,
        trip__truck_id=trip.truck_id,
        trip__unloading_shift=shift,
        trip__status=TripStatus.COMPLETED,
        trip__completed_at__gte=trip.loaded_at or trip.created_at,
    ).exists()


def _process_driver_manual_completed(access, normalized):
    """Complete the current Driver-only manual cycle by its downward swipe."""
    from trips.models import OPEN_TRIP_STATUSES, Trip, TripClientAction, TripStatus
    from trips.trip_creation import lock_trip_participant_equipment
    from trips.views import finalize_trip_unloaded

    payload = normalized['payload']
    truck_id = _positive_int(payload.get('truck_id'), field='truck_id')
    excavator_id = _positive_int(payload.get('excavator_id'), field='excavator_id')
    if payload.get('manual_control') is not True:
        _invalid(
            'driver_manual_flag_required',
            'Событие не помечено как завершение ручного рейса.',
        )

    lock_idempotency_key('trip_load_pair', f'{excavator_id}:{truck_id}')
    shift = _locked_shift(access, normalized, role_code='driver')
    if truck_id != shift.equipment_id:
        _conflict(
            'driver_manual_truck_changed',
            'Самосвал не принадлежит текущей смене водителя.',
        )
    lock_production_state()
    excavator, truck = lock_trip_participant_equipment(
        excavator_id=excavator_id,
        truck_id=truck_id,
    )
    trip = _resolve_trip_reference(access, normalized)
    if trip.truck_id != truck.id:
        _conflict(
            'driver_manual_trip_changed',
            'Текущий ручной рейс уже относится к другой технике.',
        )
    if trip.excavator_id != excavator.id:
        # Рейс назван однозначно (trip_id / local_trip_id) и принадлежит самосвалу
        # этой смены — экскаватор в payload лишь подпись. Телефон подписывает
        # завершение рейса под свободным ковшом основным экскаватором
        # (driver-manual-excavator-workspace-v1.js берёт базовый контекст), и
        # раньше это отвергалось как «другая техника»: рейс оставался открытым,
        # а очередь телефона — в тупике (стенд 28.09.2026). Работник — истина:
        # завершаем рейс по его собственному экскаватору, расхождение — в журнал.
        _log_discrepancy(
            access=access,
            code='manual_complete_excavator_mismatch',
            process='driver.trip.manual_completed',
            description=(
                f'рейс #{trip.id} экскаватора #{trip.excavator_id}, '
                f'в отметке завершения экскаватор #{excavator.id}'
            ),
        )
        excavator = trip.excavator
    if (
        trip.driver_id != access.employee_id
        or trip.driver_control_shift_id != shift.id
        or not trip.driver_participation_recorded
    ):
        _conflict(
            'trip_owner_changed',
            'Ручной рейс не принадлежит текущей смене водителя.',
        )
    if normalized['occurred_at'] < (trip.loaded_at or trip.created_at):
        _conflict(
            'manual_complete_before_load',
            'Время завершения ручного рейса раньше времени погрузки.',
        )
    late_confirmation = trip.status == TripStatus.UNCONTROLLED and _allows_late_driver_manual_completion(
        trip, access=access, shift=shift, normalized=normalized,
    )
    if not late_confirmation:
        if trip.status != TripStatus.LOADED_WAITING_UNLOAD:
            _conflict(
                'manual_trip_not_open',
                'Ручной рейс уже завершён, отменён или заменён.',
            )
        current_open_trip = Trip.objects.select_for_update(of=('self',)).filter(
            truck=truck,
            status__in=OPEN_TRIP_STATUSES,
        ).first()
        if not current_open_trip or current_open_trip.id != trip.id:
            _conflict(
                'driver_manual_trip_changed',
                'Состояние самосвала уже изменилось.',
            )
    if not TripClientAction.objects.select_for_update(of=('self',)).filter(
        trip=trip,
        action_type='driver_manual_loaded',
        actor=access.employee,
    ).exists():
        _conflict(
            'driver_manual_trip_required',
            'Свайпом вниз можно завершить только ручной рейс этого водителя.',
        )
    if not late_confirmation and TripClientAction.objects.select_for_update(of=('self',)).filter(
        trip=trip,
        action_type__in=['truck_loaded', 'free_bucket_loaded'],
    ).exists():
        _conflict(
            'automatic_load_cannot_end_manual_mode',
            'Фактическая погрузка машиниста завершается только обычным контуром.',
        )

    if not finalize_trip_unloaded(
        trip,
        driver=access.employee,
        unloading_shift=shift,
        occurred_at=normalized['occurred_at'],
        late_confirmation=late_confirmation,
    ):
        _conflict('manual_trip_not_open', 'Ручной рейс уже изменился.')
    TripClientAction.objects.create(
        action_type='driver_manual_completed',
        client_action_id=normalized['event_id'],
        trip=trip,
        actor=access.employee,
    )
    state = bump_operational_state(
        'OfflineFieldEvent:driver_manual_completed',
        event_type='trip_changed',
        object_type='Trip',
        object_id=trip.id,
        payload={
            'action': 'driver_manual_completed',
            'trip_id': trip.id,
            'truck_id': trip.truck_id,
            'excavator_id': trip.excavator_id,
            'status': trip.status,
        },
    )
    return {
        'server_ids': {'trip_id': trip.id, 'shift_id': shift.id},
        'trip_origin': 'driver_manual_completed',
        'version': state.version,
    }, {'trip': trip, 'shift': shift, 'equipment': truck}


def _process_driver_unloaded(access, normalized):
    from trips.models import OPEN_TRIP_STATUSES, TripClientAction, TripStatus
    from trips.views import finalize_trip_unloaded

    shift = _locked_shift(access, normalized, role_code='driver')
    lock_production_state()
    trip = _resolve_trip_reference(access, normalized)
    if trip.truck_id != shift.equipment_id:
        _conflict('trip_truck_changed', 'Рейс не принадлежит самосвалу этой смены.')
    if trip.driver_participation_recorded and trip.driver_control_shift_id != shift.id:
        _conflict('trip_driver_shift_changed', 'Рейс закреплён за другой сменой водителя.')
    manual_load = TripClientAction.objects.select_for_update(of=('self',)).filter(
        trip=trip,
        action_type='driver_manual_loaded',
    ).exists()
    automatic_load = TripClientAction.objects.select_for_update(of=('self',)).filter(
        trip=trip,
        action_type__in=['truck_loaded', 'free_bucket_loaded'],
    ).exists()
    if manual_load and not automatic_load:
        _conflict(
            'driver_manual_unload_not_required',
            'Ручной рейс завершается свайпом вниз по активной точке и не требует отдельной разгрузки.',
        )
    if trip.status not in (*OPEN_TRIP_STATUSES, TripStatus.UNCONTROLLED):
        _conflict('trip_already_terminal', 'Рейс уже завершён или отменён другим действием.')
    loaded_at = trip.loaded_at or trip.created_at
    if normalized['occurred_at'] < loaded_at:
        _conflict('unload_before_load', 'Время разгрузки раньше погрузки.')
    late_confirmation = trip.status == TripStatus.UNCONTROLLED
    if late_confirmation and trip.operationally_closed_at and normalized['occurred_at'] > trip.operationally_closed_at:
        _conflict('late_unload_after_supersede', 'Разгрузка относится к более позднему рейсу.')
    finalize_trip_unloaded(
        trip, driver=access.employee, unloading_shift=shift,
        occurred_at=normalized['occurred_at'], late_confirmation=late_confirmation,
    )
    if normalized.get('clock_adjusted'):
        trip.unload_received_at = normalized['received_at']
        trip.unload_time_source = 'server_receipt'
        trip.save(update_fields=['unload_received_at', 'unload_time_source'])
    TripClientAction.objects.create(
        action_type='trip_unloaded', client_action_id=normalized['event_id'],
        trip=trip, actor=access.employee,
    )
    state = bump_operational_state(
        'OfflineFieldEvent:driver_trip_unloaded', event_type='trip_changed',
        object_type='Trip', object_id=trip.id,
        payload={'action': 'trip_unloaded', 'trip_id': trip.id, 'truck_id': trip.truck_id,
                 'excavator_id': trip.excavator_id, 'status': trip.status},
    )
    return {'server_ids': {'trip_id': trip.id, 'shift_id': shift.id}, 'version': state.version}, {
        'trip': trip, 'shift': shift, 'equipment': trip.truck,
    }


def _process_driver_dump_point_changed(access, normalized):
    from references.models import DumpPoint
    from trips.free_bucket import free_bucket_snapshot_dump_points_for_trip
    from trips.models import OPEN_TRIP_STATUSES, TripClientAction

    shift = _locked_shift(access, normalized, role_code='driver')
    production_state = lock_production_state()
    trip = _resolve_trip_reference(access, normalized)
    if trip.truck_id != shift.equipment_id or trip.status not in OPEN_TRIP_STATUSES:
        _conflict('trip_not_editable', 'Рейс изменился или уже завершён.')
    if trip.driver_participation_recorded and trip.driver_control_shift_id != shift.id:
        _conflict('trip_driver_shift_changed', 'Рейс закреплён за другой сменой водителя.')
    if normalized['occurred_at'] < (trip.loaded_at or trip.created_at):
        _conflict('dump_point_change_before_load', 'Время изменения точки раньше погрузки.')
    latest_offline_change = OfflineFieldEvent.objects.select_for_update(of=('self',)).filter(
        trip=trip,
        event_type='driver.trip.dump_point_changed',
        status=OfflineFieldEventStatus.ACCEPTED,
        occurred_at__gte=normalized['occurred_at'],
    ).exclude(event_id=normalized['event_id']).order_by(
        '-occurred_at', '-updated_at', '-id',
    ).first()
    if latest_offline_change and (
        latest_offline_change.occurred_at > normalized['occurred_at']
        or latest_offline_change.event_id not in normalized['depends_on']
    ):
        _conflict('stale_dump_point_change', 'После этого действия точка разгрузки уже менялась.')
    offline_change_ids = OfflineFieldEvent.objects.filter(
        trip=trip,
        event_type='driver.trip.dump_point_changed',
    ).values_list('event_id', flat=True)
    newer_legacy_change = (
        TripClientAction.objects.select_for_update(of=('self',))
        .filter(
            trip=trip,
            action_type='change_actual_unload_point',
            created_at__gt=normalized['occurred_at'],
        )
        .exclude(client_action_id=normalized['event_id'])
        .exclude(client_action_id__in=offline_change_ids)
        .exists()
    )
    if newer_legacy_change:
        _conflict('stale_dump_point_change', 'После этого действия точка разгрузки уже менялась.')
    expected_dump_point_id = (
        normalized['payload'].get('expected_actual_dump_point_id')
        or normalized['payload'].get('expected_dump_point_id')
    )
    current_dump_point_id = trip.actual_dump_point_id or trip.dump_point_id
    if expected_dump_point_id not in (None, '') and (
        _positive_int(expected_dump_point_id, field='expected_dump_point_id') != current_dump_point_id
    ):
        _conflict('dump_point_state_changed', 'Текущая точка разгрузки уже отличается от сохранённого состояния.')
    dump_point_id = _positive_int(normalized['payload'].get('dump_point_id'), field='dump_point_id')
    free_bucket_dump_points = free_bucket_snapshot_dump_points_for_trip(trip)
    is_driver_manual_trip = TripClientAction.objects.select_for_update(of=('self',)).filter(
        trip=trip,
        action_type='driver_manual_loaded',
    ).exists()
    if is_driver_manual_trip or free_bucket_dump_points is None:
        dump_point = DumpPoint.objects.select_for_update().filter(
            pk=dump_point_id,
            is_active=True,
        ).first()
    else:
        allowed_ids = {item['id'] for item in free_bucket_dump_points}
        if dump_point_id not in allowed_ids:
            _conflict(
                'free_bucket_dump_point_changed',
                'Точка разгрузки не входила в сохранённые настройки свободного ковша.',
            )
        # The immutable snapshot remains authoritative even if a directory row
        # is later deactivated. The historical load must keep its saved route.
        dump_point = DumpPoint.objects.select_for_update().filter(pk=dump_point_id).first()
    if not dump_point:
        _conflict('dump_point_changed', 'Точка разгрузки больше недоступна.')
    if current_dump_point_id == dump_point.id:
        return {
            'server_ids': {'trip_id': trip.id, 'shift_id': shift.id, 'dump_point_id': dump_point.id},
            'version': production_state.version,
            'no_change': True,
        }, {'trip': trip, 'shift': shift, 'equipment': trip.truck}
    if trip.assigned_dump_point_id is None:
        trip.assigned_dump_point = trip.dump_point
    trip.actual_dump_point = dump_point
    trip.dump_point = dump_point
    trip.save(update_fields=['assigned_dump_point', 'actual_dump_point', 'dump_point'])
    TripClientAction.objects.create(
        action_type='change_actual_unload_point', client_action_id=normalized['event_id'],
        trip=trip, actor=access.employee,
    )
    state = bump_operational_state(
        'OfflineFieldEvent:driver_dump_point_changed', event_type='trip_changed',
        object_type='Trip', object_id=trip.id,
        payload={'action': 'change_actual_unload_point', 'trip_id': trip.id,
                 'truck_id': trip.truck_id, 'excavator_id': trip.excavator_id,
                 'previous_dump_point_id': current_dump_point_id,
                 'actual_dump_point_id': dump_point.id, 'actor_id': access.employee_id,
                 'occurred_at': normalized['occurred_at'].isoformat(), 'status': trip.status},
    )
    return {
        'server_ids': {'trip_id': trip.id, 'shift_id': shift.id, 'dump_point_id': dump_point.id},
        'version': state.version,
    }, {'trip': trip, 'shift': shift, 'equipment': trip.truck}


def _process_downtime(access, normalized, *, role_code, close):
    from downtimes.driver_workflow import driver_downtime_start_conflict
    from downtimes.models import DowntimeEvent, DowntimeReason

    shift = _locked_shift(access, normalized, role_code=role_code)
    lock_production_state()
    equipment = shift.equipment.__class__.objects.select_for_update().get(pk=shift.equipment_id)
    if close:
        downtime_id = (
            normalized['payload'].get('downtime_event_id')
            or normalized['payload'].get('downtime_id')
        )
        event = None
        if downtime_id:
            event = DowntimeEvent.objects.select_for_update(of=('self',)).filter(pk=downtime_id).first()
        elif normalized['local_downtime_id']:
            start_types = ['driver.downtime.started'] if role_code == 'driver' else [
                'excavator.downtime.started', 'excavator.work_context.changed',
            ]
            source = (
                OfflineFieldEvent.objects.select_for_update(of=('self',))
                .filter(
                    actor=access.employee, device_id=normalized['device_id'],
                    local_downtime_id=normalized['local_downtime_id'],
                    event_type__in=start_types,
                    status=OfflineFieldEventStatus.ACCEPTED,
                    downtime_event__isnull=False,
                ).order_by('sequence', 'id').first()
            )
            event = source.downtime_event if source else None
        if not event:
            _retry('downtime_reference_pending', 'Связанный простой ещё не подтверждён.')
        if event.equipment_id != equipment.id:
            _conflict('downtime_equipment_changed', 'Простой относится к другой технике.')
        if normalized['occurred_at'] < event.started_at:
            _conflict('downtime_end_before_start', 'Время окончания простоя раньше его начала.')
        if event.employee_id not in (None, access.employee_id):
            _log_discrepancy(
                access=access, code='downtime_owner_changed', process='Закрытие простоя',
                description=(
                    f'Простой #{event.id} числится за сотрудником {event.employee_id}, закрывает '
                    f'сотрудник {access.employee_id}. Записаны оба, закрытие принято.'
                ),
            )
        if event.ended_at and event.ended_at != normalized['occurred_at']:
            _log_discrepancy(
                access=access, code='downtime_already_closed', process='Закрытие простоя',
                description=(
                    f'Простой #{event.id} ({equipment}) уже был закрыт на {event.ended_at}, '
                    f'работник закрывает на {normalized["occurred_at"]}. Принято время работника.'
                ),
            )
        event.ended_at = normalized['occurred_at']
        event.save(update_fields=['ended_at'])
        action = 'downtime_closed'
    else:
        reason_id = _positive_int(normalized['payload'].get('reason_id'), field='reason_id')
        workplace = 'truck_driver' if role_code == 'driver' else 'excavator_operator'
        reason = DowntimeReason.for_workplace(workplace, equipment.equipment_type).filter(pk=reason_id).first()
        if not reason:
            reason = DowntimeReason.objects.filter(pk=reason_id).first()
            if not reason:
                _conflict('downtime_reason_changed', 'Причина простоя больше недоступна.')
            _log_discrepancy(
                access=access, code='downtime_reason_changed', process='Начало простоя',
                description=(
                    f'Причина простоя #{reason_id} ({reason.name}) больше не входит в текущий '
                    f'список для этой техники/роли, но принята — как была на экране в момент нажатия.'
                ),
            )
        if role_code == 'driver':
            # The phone already offers only the downtimes allowed for its own
            # loaded/empty state; the server's view of the truck may lag behind
            # (offline trips, late delivery), so a mismatch is logged, not refused.
            start_conflict = driver_downtime_start_conflict(reason, equipment)
            if start_conflict:
                code, message = start_conflict
                _log_discrepancy(
                    access=access, code=code, process='Начало простоя водителя',
                    description=f'{message} Простой принят по решению водителя.',
                )
        open_event = DowntimeEvent.objects.select_for_update(of=('self',)).filter(
            equipment=equipment, ended_at__isnull=True,
        ).order_by('-started_at', '-id').first()
        if open_event and open_event.employee_id != access.employee_id:
            _log_discrepancy(
                access=access, code='downtime_owner_changed', process='Переключение причины простоя',
                description=(
                    f'Активный простой #{open_event.id} начат сотрудником {open_event.employee_id}, '
                    f'причину переключает сотрудник {access.employee_id}. Записаны оба: старый простой '
                    f'закрыт, новый открыт на переключившего.'
                ),
            )
        effective_occurred_at = normalized['occurred_at']
        if role_code == 'excavator_operator' and open_event and effective_occurred_at < open_event.started_at:
            from trips.views import EXCAVATOR_AUTO_DOWNTIME_COMMENT
            if open_event.comment == EXCAVATOR_AUTO_DOWNTIME_COMMENT and open_event.employee_id == access.employee_id:
                # The automatic interval is a server projection. It must not move
                # an earlier durable manual start after its own recorded end.
                open_event.ended_at = open_event.started_at
                open_event.save(update_fields=['ended_at'])
                open_event = None
        if open_event and normalized['occurred_at'] < open_event.started_at:
            effective_occurred_at = open_event.started_at
            _log_discrepancy(
                access=access, code='downtime_switch_before_start', process='Переключение причины простоя',
                description=(
                    f'Работник переключает причину простоя на {normalized["occurred_at"]}, раньше начала '
                    f'текущего простоя #{open_event.id} ({open_event.started_at}). Принято по фактическому '
                    f'времени начала текущего простоя.'
                ),
            )
        if open_event and open_event.reason_id == reason.id:
            # Repeated delivery or a repeated tap on the active reason is a no-op:
            # it must not reset the interval's start time.
            event = open_event
            action = 'downtime_unchanged'
        else:
            if open_event:
                # One timestamp closes the previous category and opens the next one,
                # so the total downtime has neither a gap nor an overlap.
                open_event.ended_at = effective_occurred_at
                open_event.save(update_fields=['ended_at'])
            event = DowntimeEvent.objects.create(
                equipment=equipment,
                employee=access.employee,
                subject_employee=access.employee,
                recorded_by=access.employee,
                reason=reason,
                started_at=effective_occurred_at,
                comment=str(normalized['payload'].get('comment') or '')[:255],
                recorded_at=normalized['received_at'],
                ended_at=(
                    shift.closed_at
                    if shift.closed_at and shift.closed_at >= normalized['occurred_at']
                    else None
                ),
            )
            action = 'downtime_switched' if open_event else 'downtime_started'
    state = bump_operational_state(
        f'OfflineFieldEvent:{action}', event_type='downtime_changed',
        object_type='DowntimeEvent', object_id=event.id,
        payload={'action': action, 'event_id': event.id, 'equipment_id': equipment.id,
                 'employee_id': access.employee_id},
    )
    return {
        'server_ids': {'downtime_event_id': event.id, 'shift_id': shift.id},
        'version': state.version,
    }, {'downtime_event': event, 'shift': shift, 'equipment': equipment}


def _process_shift_closed(access, normalized, *, role_code):
    from shifts.services import (
        DriverShiftCloseConfirmationRequired,
        ExcavatorShiftError,
        ExcavatorShiftCloseConfirmationRequired,
        close_driver_shift,
        close_excavator_shift,
    )

    shift = _locked_shift(access, normalized, role_code=role_code)
    if shift.closed_at:
        if role_code == 'excavator_operator':
            _log_discrepancy(
                access=access,
                code='excavator_shift_close_already_closed',
                process='excavator.shift.closed',
                description=f'Смена #{shift.pk} закрыта ранее в {shift.closed_at.isoformat()}. Показания телефона сохранены в квитанции.',
            )
            return {
                'server_ids': {'shift_id': shift.id},
                'closed_at': shift.closed_at.isoformat(),
                'already_closed': True,
                'version': _current_operational_version(),
            }, {'shift': shift, 'equipment': shift.equipment}
        _conflict('shift_already_closed', 'Смена уже закрыта другим действием.')
    payload = normalized['payload']
    try:
        if role_code == 'driver':
            shift, _ = close_driver_shift(
                shift=shift, employee=access.employee,
                readings={
                    'end_fuel': _optional_decimal(payload.get('end_fuel'), field='end_fuel'),
                    'end_mileage': _optional_decimal(payload.get('end_mileage'), field='end_mileage'),
                    'end_engine_hours': _optional_decimal(
                        payload.get('end_engine_hours'), field='end_engine_hours',
                    ),
                },
                client_action_id=normalized['event_id'],
                confirmation_token=str(payload.get('confirmation_token') or ''),
                occurred_at=normalized['occurred_at'],
                actor_access_id=access.pk,
            )
            result = {'ok': True, 'shift_id': shift.id}
        else:
            result = close_excavator_shift(
                employee=access.employee,
                fuel_value=payload.get('fuel') if payload.get('fuel') is not None else payload.get('end_fuel'),
                engine_hours_value=(payload.get('engine_hours') if payload.get('engine_hours') is not None
                                    else payload.get('end_engine_hours')),
                client_action_id=normalized['event_id'],
                submitted_fuel_percent=payload.get('fuel_percent'),
                confirmation_token=normalized.get('shift_close_confirmation') or str(payload.get('confirmation_token') or ''),
                expected_shift_id=shift.id,
                occurred_at=normalized['occurred_at'],
            )
    except (DriverShiftCloseConfirmationRequired, ExcavatorShiftCloseConfirmationRequired) as error:
        _conflict(
            'confirmation_required',
            str(error),
            details={
                'confirmation_token': error.confirmation_token,
                'warnings': error.warnings,
            },
        )
    except ExcavatorShiftError as error:
        if normalized.get('shift_close_confirmation') and error.code in {
            'confirmation_expired', 'confirmation_invalid', 'confirmation_context_changed',
        }:
            return _process_shift_closed(access, {
                **normalized,
                'shift_close_confirmation': '',
                'payload': {**payload, 'confirmation_token': ''},
            }, role_code=role_code)
        _conflict(
            getattr(error, 'code', 'shift_close_failed'),
            str(error),
            details={
                'field_errors': getattr(error, 'field_errors', {}),
                **getattr(error, 'extra', {}),
            },
        )
    except ValidationError as error:
        _conflict('shift_close_failed', '; '.join(error.messages))
    shift.refresh_from_db()
    return {
        'server_ids': {'shift_id': shift.id},
        'version': result.get('version') if isinstance(result, dict) else None,
        'closed_at': shift.closed_at.isoformat() if shift.closed_at else '',
    }, {'shift': shift, 'equipment': shift.equipment}


def _device_shift_reading(value):
    """Показание с телефона — как введено; нечитаемое не отклоняет смену."""
    if value in (None, ''):
        return None
    try:
        parsed = Decimal(str(value).strip().replace(',', '.'))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _process_driver_shift_opened(access, normalized):
    """Смена водителя, открытая на телефоне (в том числе без связи).

    Телефон — источник истины (владелец, 30.09.2026): смена уже идёт на
    телефоне, сервер её только записывает временем телефона. Отказов по
    бизнес-причинам нет: чужая открытая смена сотрудника или самосвала
    закрывается моментом открытия новой (решение Б «завершить и начать»),
    расхождения — в технический журнал. local_shift_id = ID события открытия,
    последующие события ссылаются на него (см. _bind_driver_local_shift).

    Местный ID берётся только из payload самого события: общая нормализация
    его не читает, иначе отпечаток уже принятых событий обеих ролей изменился
    бы и их неизменённые повторы получили бы event_id_reused. Общий слой для
    местной смены делает Codex (OFF-C1-R1); до него водитель от общего слоя
    ничего не требует.
    """
    from assignments.models import AssignmentStatus, EquipmentAssignment
    from assignments.services import get_active_equipment_assignment
    from references.models import Equipment
    from shifts.models import ShiftType
    from shifts.services import open_driver_shift_from_device

    local_shift_id = _driver_event_local_shift_id(normalized)
    if not local_shift_id or local_shift_id != normalized['event_id']:
        _invalid('local_shift_id_invalid', 'Локальный ID смены должен совпадать с ID открытия.')
    equipment_id = _positive_int(normalized['equipment_id'], field='equipment_id')
    truck = Equipment.objects.select_related('equipment_type').filter(pk=equipment_id).first()
    from assignments.crew_categories import is_tractor
    tractor = truck and is_tractor(truck)
    if not truck or (truck.equipment_type.name != 'Самосвал' and not tractor):
        _invalid('shift_equipment_invalid', 'Для смены водителя нужен самосвал или тягач.')
    # Время начала берём с телефона даже при быстрой отправке. При ненадёжных
    # часах остаётся проверенное время из нормализованного события.
    opened_at = normalized['occurred_at']
    device_opened_at = normalized['device_occurred_at']
    if (
        not normalized.get('clock_unreliable')
        and device_opened_at <= normalized['received_at'] + MAX_FUTURE_CLOCK_SKEW
    ):
        opened_at = device_opened_at
    payload = normalized['payload']
    if tractor:
        from assignments.services import get_field_assignment
        assignment = get_field_assignment(access.employee, 'driver')
        if not assignment or assignment.equipment_id != truck.pk:
            _invalid('shift_equipment_invalid', 'Нет действующего назначения на этот тягач.')
    else:
        assignment = get_active_equipment_assignment(access.employee, 'driver')
    # За время без связи могла смениться вахта, в том числе день на ночь
    # на том же самосвале. Используем закрытое назначение только при точном
    # совпадении водителя, машины и интервала [принято, завершено).
    if not tractor and (not assignment or (assignment.accepted_at or assignment.assigned_at) > opened_at):
        previous = (
            EquipmentAssignment.objects.within_watch(opened_at)
            .filter(
                employee=access.employee, role__code='driver', equipment=truck,
                status=AssignmentStatus.ACCEPTED, shift__isnull=True, shift_type__in=ShiftType.values,
                accepted_at__lte=opened_at, ended_at__gt=opened_at,
            )
            .order_by('-accepted_at', '-pk')
            .first()
        )
        if previous:
            assignment = previous
    if assignment and assignment.equipment_id == truck.id:
        shift_type = assignment.shift_type
    else:
        requested = str(payload.get('shift_type') or '')
        shift_type = (
            requested if requested in ShiftType.values
            else assignment.shift_type if assignment
            else ShiftType.DAY
        )
        _log_discrepancy(
            access=access,
            code='driver_shift_opened_without_matching_assignment',
            process='driver.shift.opened',
            description=(
                f'самосвал #{truck.id}, действующая расстановка '
                f'{"#" + str(assignment.pk) + " на технику #" + str(assignment.equipment_id) if assignment else "не найдена"}'
            ),
        )
    try:
        shift, created, notes = open_driver_shift_from_device(
            employee=access.employee,
            equipment=truck,
            shift_type=shift_type,
            readings={
                field: _device_shift_reading(payload.get(field))
                for field in ('start_fuel', 'start_mileage', 'start_engine_hours')
            },
            client_action_id=normalized['event_id'],
            opened_at=opened_at,
        )
    except ValidationError as error:
        _conflict('driver_open_rejected', ' '.join(error.messages))
    for note in notes:
        _log_discrepancy(
            access=access,
            code='driver_shift_opened_by_device',
            process='driver.shift.opened',
            description=f'смена #{shift.pk}: {note}',
        )
    return {
        'server_ids': {'shift_id': shift.id, 'equipment_id': shift.equipment_id},
        'local_shift_id': local_shift_id,
        'opened_at': shift.opened_at.isoformat(),
        'device_occurred_at': device_opened_at.isoformat(),
        'effective_occurred_at': shift.opened_at.isoformat(),
        'time_source': 'device' if shift.opened_at == device_opened_at else 'server_receipt',
        'created': created,
        'version': _current_operational_version(),
    }, {'shift': shift, 'equipment': shift.equipment}


def _current_operational_version():
    """Версия состояния, в которой смена уже видна серверному экрану: телефон
    по ней понимает, что свежая отрисовка сервера учла его открытие/закрытие."""
    from core.models import OperationalStateVersion

    return (
        OperationalStateVersion.objects.filter(key='production')
        .values_list('version', flat=True).first()
    ) or 0


def _driver_event_local_shift_id(normalized):
    """Местный ID смены водителя — из payload события (там его пишет телефон)."""
    return str((normalized.get('payload') or {}).get('local_shift_id') or '').strip()[:128]


def _bind_driver_local_shift(access, normalized):
    """Событие водителя, сохранённое в смене, открытой на телефоне без связи.

    Пока открытие не дошло до сервера, у события нет серверного ID смены —
    только local_shift_id (= ID события driver.shift.opened). Смена берётся из
    квитанции открытия тем же способом, что у машиниста в _locked_shift;
    открытие ещё не принято — событие ждёт (retry), а не отклоняется.
    """
    if normalized['role_code'] != 'driver' or normalized['event_type'] == 'driver.shift.opened':
        return
    if _positive_int(normalized['shift_id'], field='shift_id', required=False):
        return
    local_shift_id = _driver_event_local_shift_id(normalized)
    if not local_shift_id:
        return
    source = (
        OfflineFieldEvent.objects.select_for_update(of=('self',))
        .filter(
            event_id=local_shift_id,
            event_type='driver.shift.opened',
            actor=access.employee,
            access=access,
            role_code='driver',
            device_id=normalized['device_id'],
        )
        .first()
    )
    if not source or source.status != OfflineFieldEventStatus.ACCEPTED:
        _retry('shift_reference_pending', 'Локальная смена ещё не сопоставлена с сервером.')
    shift_id = source.shift_id or (source.result_payload or {}).get('server_ids', {}).get('shift_id')
    if not shift_id:
        _retry('shift_reference_pending', 'Квитанция открытия ещё не содержит ID смены.')
    normalized['shift_id'] = shift_id


def _process_driver_shift_closed_by_device(access, normalized):
    """Закрытие смены водителя из очереди телефона — без отказов по делу.

    Смена уже закрыта на телефоне. Подозрительные показания раньше
    возвращались «на сверку» (confirmation_required), и смена оставалась
    открытой на сервере, а следующая — висела за ней. Показания пишутся как
    введены с подтверждением, выданным самим сервером; уже закрытая смена
    (служебно, диспетчером или открытием новой) — принятое без изменений.
    """
    shift = _locked_shift(access, normalized, role_code='driver')
    if shift.closed_at:
        _log_discrepancy(
            access=access,
            code='driver_shift_close_already_closed',
            process='driver.shift.closed',
            description=f'смена #{shift.pk} уже закрыта {shift.closed_at.isoformat()}',
        )
        return {
            'server_ids': {'shift_id': shift.id},
            'already_closed': True,
            'version': _current_operational_version(),
        }, {'shift': shift, 'equipment': shift.equipment}
    try:
        result, links = _process_shift_closed(access, normalized, role_code='driver')
        result['version'] = result.get('version') or _current_operational_version()
        return result, links
    except OfflineEventProblem as problem:
        token = problem.details.get('confirmation_token') if problem.code == 'confirmation_required' else ''
        if token:
            _log_discrepancy(
                access=access,
                code='driver_shift_close_readings_confirmed_by_device',
                process='driver.shift.closed',
                description=f'смена #{shift.pk}: {problem.message}',
            )
            normalized['payload'] = {**normalized['payload'], 'confirmation_token': token}
            result, links = _process_shift_closed(access, normalized, role_code='driver')
            result['version'] = result.get('version') or _current_operational_version()
            return result, links
        if problem.code != 'shift_close_failed':
            raise
        failure = problem.message
    # Показания не прошли проверку сервера (например, у модели не настроен бак
    # или значение вне справочника). Смена на телефоне уже закрыта — сервер
    # закрывает её тем же моментом, показания пишет как введены, причину — в
    # журнал; сверку показаний делает человек, а не блокировка смены.
    from shifts.services import handover_other_role_shift

    shift = _locked_shift(access, normalized, role_code='driver')
    closed_at = max(normalized['occurred_at'], shift.opened_at)
    handover_other_role_shift(shift, closed_by=access.employee, closed_at=closed_at)
    payload = normalized['payload']
    readings = {
        field: _device_shift_reading(payload.get(field))
        for field in ('end_fuel', 'end_mileage', 'end_engine_hours')
    }
    for field, value in readings.items():
        setattr(shift, field, value)
    shift.save(update_fields=list(readings))
    _log_discrepancy(
        access=access,
        code='driver_shift_close_readings_unvalidated',
        process='driver.shift.closed',
        description=f'смена #{shift.pk} закрыта с показаниями как введены: {failure}',
    )
    return {
        'server_ids': {'shift_id': shift.id},
        'readings_unvalidated': True,
        'version': _current_operational_version(),
    }, {'shift': shift, 'equipment': shift.equipment}


PROCESSORS = {
    'excavator.free_bucket.accepted': _process_free_bucket_accepted,
    'excavator.free_bucket.cancelled': _process_free_bucket_cancelled,
    'excavator.free_bucket.loaded': _process_free_bucket_loaded,
    'excavator.shift.opened': _process_excavator_shift_opened,
    'excavator.work_context.changed': _process_excavator_work_context_changed,
    'excavator.trip.loaded': _process_excavator_loaded,
    'excavator.trip.loaded.cancelled': _process_excavator_loaded_cancelled,
    'driver.trip.unloaded': _process_driver_unloaded,
    'driver.trip.dump_point_changed': _process_driver_dump_point_changed,
    'driver.trip.loaded': _process_driver_loaded,
    'driver.trip.loaded.cancelled': _process_driver_loaded_cancelled,
    'driver.trip.manual_completed': _process_driver_manual_completed,
    'driver.free_bucket.selected': _process_driver_free_bucket_selected,
    'driver.free_bucket.cancelled': _process_driver_free_bucket_cancelled,
    'driver.assignment.accepted': _process_driver_assignment_accepted,
    'excavator.downtime.started': lambda access, event: _process_downtime(access, event, role_code='excavator_operator', close=False),
    'excavator.downtime.ended': lambda access, event: _process_downtime(access, event, role_code='excavator_operator', close=True),
    'driver.downtime.started': lambda access, event: _process_downtime(access, event, role_code='driver', close=False),
    'driver.downtime.ended': lambda access, event: _process_downtime(access, event, role_code='driver', close=True),
    'excavator.shift.closed': lambda access, event: _process_shift_closed(access, event, role_code='excavator_operator'),
    'driver.shift.closed': lambda access, event: _process_driver_shift_closed_by_device(access, event),
    'driver.shift.opened': lambda access, event: _process_driver_shift_opened(access, event),
}


def _legacy_action_result(access, normalized):
    """Import an already acknowledged legacy unload into the receipt table."""
    if normalized['event_type'] != 'driver.trip.unloaded':
        return None
    from trips.models import TripClientAction

    action = (
        TripClientAction.objects.select_for_update(of=('self',))
        .select_related('trip')
        .filter(action_type='trip_unloaded', client_action_id=normalized['event_id'])
        .first()
    )
    if not action:
        return None
    trip = action.trip
    requested_trip_id = _positive_int(normalized['trip_id'], field='trip_id')
    requested_shift_id = _positive_int(normalized['shift_id'], field='shift_id')
    if action.actor_id != access.employee_id or trip.id != requested_trip_id:
        _conflict(
            'legacy_action_mismatch',
            'Ранее принятое действие с этим ID относится к другому сотруднику или рейсу.',
        )
    if trip.unloading_shift_id and trip.unloading_shift_id != requested_shift_id:
        _conflict(
            'legacy_action_mismatch',
            'Ранее принятое действие с этим ID относится к другой смене.',
        )
    if trip.completed_at and abs((trip.completed_at - normalized['occurred_at']).total_seconds()) > 1:
        _conflict(
            'legacy_action_time_mismatch',
            'Время ранее принятой разгрузки не совпадает с сохранённым событием.',
        )
    return {
        'server_ids': {'trip_id': trip.id, 'shift_id': trip.unloading_shift_id},
        'legacy_action_imported': True,
    }, {'trip': trip, 'shift': trip.unloading_shift, 'equipment': trip.truck}


def _exact_driver_terminal_can_recover_missing_dependency(normalized):
    return (
        normalized.get('role_code') == 'driver'
        and normalized.get('event_type') in {
            'driver.trip.unloaded',
            'driver.trip.manual_completed',
        }
        and bool(normalized.get('trip_id'))
        and not normalized.get('local_trip_id')
    )


def _dependency_state(access, normalized):
    if not normalized['depends_on']:
        return
    dependencies = {
        item.event_id: item
        for item in OfflineFieldEvent.objects.select_for_update(of=('self',)).filter(
            event_id__in=normalized['depends_on']
        )
    }
    for dependency_id in normalized['depends_on']:
        dependency = dependencies.get(dependency_id)
        if not dependency:
            if _exact_driver_terminal_can_recover_missing_dependency(normalized):
                normalized.setdefault('ignored_missing_dependencies', []).append(dependency_id)
                continue
            _retry('dependency_pending', 'Предыдущее событие ещё не получено сервером.')
        if (
            dependency.actor_id != access.employee_id
            or dependency.access_id != access.id
            or dependency.role_code != normalized['role_code']
            or dependency.device_id != normalized['device_id']
        ):
            _conflict('dependency_owner_mismatch', 'Зависимость принадлежит другому сотруднику или устройству.')
        if dependency.sequence >= normalized['sequence']:
            _conflict('dependency_order_invalid', 'Зависимость должна иметь меньший номер порядка.')
        if dependency.status != OfflineFieldEventStatus.ACCEPTED:
            if dependency.status == OfflineFieldEventStatus.RETRY:
                _retry('dependency_pending', 'Предыдущее событие ещё не принято.')
            if _rejected_dependency_is_other_trip(normalized, dependency):
                normalized.setdefault('ignored_rejected_dependencies', []).append(dependency_id)
                _log_discrepancy(
                    access=access, code='dependency_of_other_trip_rejected', process='Цепочка событий водителя',
                    description=(
                        f'Погрузка {normalized["event_id"]} шла после события {dependency_id} '
                        f'({dependency.event_type}, {dependency.error_code}) другого рейса; '
                        'его отказ новый рейс не отменяет.'
                    ),
                )
                continue
            _conflict('dependency_rejected', 'Предыдущее событие требует сверки или отклонено.')


DRIVER_REPROCESSABLE_CONFLICT_CODES = frozenset({
    'equipment_downtime_active',
    'manual_work_context_changed',
    'free_bucket_work_context_changed',
    'free_bucket_target_changed',
    'free_bucket_not_cancellable',
})


# Зависимость новой погрузки от событий прошлого рейса — только порядок очереди:
# сам рейс от их судьбы не зависит.
_OTHER_TRIP_DEPENDENCY_TYPES = frozenset({
    'driver.trip.loaded',
    'driver.trip.manual_completed',
    'driver.trip.unloaded',
    'driver.trip.loaded.cancelled',
    'driver.trip.dump_point_changed',
})


def _rejected_dependency_is_other_trip(normalized, dependency):
    """Отказ события прошлого рейса не хоронит следующий (бой 02.10.2026).

    ТЕСТ-1, события 5157→5159→5161: отклонённая ручная погрузка тянула за собой
    своё завершение, а оно — следующую погрузку, хотя второй рейс по смыслу от
    первого не зависит: водитель его сделал. Своё завершение рейса (тот же
    local_trip_id) по-прежнему ждёт свою погрузку.
    """
    return bool(
        normalized['role_code'] == 'driver'
        and normalized['event_type'] == 'driver.trip.loaded'
        and dependency.event_type in _OTHER_TRIP_DEPENDENCY_TYPES
        and str(dependency.local_trip_id or '') != str(normalized.get('local_trip_id') or '')
    )


def _clock_skewed_dependency_exists(existing):
    """Признак цепочки именно «часового» конфликта, а не настоящего доменного.

    Телефон может пересинхронизировать часы между двумя действиями очереди
    (перезапуск, автоматическое время сети).  Тогда родительское событие
    остаётся с временем в будущем и получает ``device_clock_ahead``, а
    зависимое сохраняет честное время и падает только по ``dependency_rejected``.
    Собственный сдвиг у такого события отсутствует, поэтому восстанавливать
    цепочку нужно по сдвигу её родителя.
    """
    if not existing.depends_on:
        return False
    dependencies = OfflineFieldEvent.objects.filter(
        event_id__in=existing.depends_on[:MAX_DEPENDENCIES],
        actor_id=existing.actor_id,
        access_id=existing.access_id,
        role_code=existing.role_code,
        device_id=existing.device_id,
    ).only('occurred_at', 'received_at')
    return any(
        dependency.occurred_at > dependency.received_at + MAX_FUTURE_CLOCK_SKEW
        for dependency in dependencies
    )


def _removed_refusal_result_roots(event):
    payload = event.result_payload or {}
    for key, reason in (
        ('conflict_recovery', 'removed_refusal'),
        ('dependency_recovery', 'removed_refusal_chain'),
    ):
        marker = payload.get(key)
        if not isinstance(marker, dict) or marker.get('reason') != reason:
            continue
        roots = marker.get('root_event_ids')
        if isinstance(roots, list):
            return {
                root_id for root_id in roots
                if isinstance(root_id, str) and root_id
            }
    return set()


def _removed_refusal_retry_provenance(event):
    """Return server-proven removed-refusal provenance saved on a RETRY.

    Client fields never open this path.  The marker is written only after the
    server has proved either the exact removed cooldown root or its complete
    dependency lineage.  Its shape is checked again before every replay.
    """
    if event.status != OfflineFieldEventStatus.RETRY:
        return '', set()
    marker = (event.result_payload or {}).get('retry_recovery')
    if not isinstance(marker, dict):
        return '', set()
    reason = marker.get('reason')
    if (
        reason not in {'removed_refusal', 'removed_refusal_chain'}
        or marker.get('original_code') != 'post_unload_cooldown'
    ):
        return '', set()
    raw_roots = marker.get('root_event_ids')
    if not isinstance(raw_roots, list) or not raw_roots:
        return '', set()
    roots = {
        root_id for root_id in raw_roots
        if isinstance(root_id, str) and root_id
    }
    if len(roots) != len(raw_roots):
        return '', set()
    if reason == 'removed_refusal':
        if (
            event.role_code != 'excavator_operator'
            or event.event_type != 'excavator.trip.loaded'
            or roots != {event.event_id}
        ):
            return '', set()
    elif event.role_code != 'excavator_operator' or not event.depends_on:
        return '', set()
    return reason, roots


def _removed_refusal_retry_payload(receipt, payload, *, direct, dependency_roots):
    result = dict(payload or {})
    if direct:
        reason = 'removed_refusal'
        roots = [receipt.event_id]
    elif dependency_roots:
        reason = 'removed_refusal_chain'
        roots = sorted(dependency_roots)
    else:
        return result
    result['retry_recovery'] = {
        'reason': reason,
        'original_code': 'post_unload_cooldown',
        'root_event_ids': roots,
    }
    return result


def _removed_refusal_lineage(
    event,
    access,
    *,
    role_code,
    device_id,
    child_sequence,
    seen,
):
    """Return ``(valid, roots)`` for one immutable dependency branch.

    The special replay is deliberately narrower than ordinary dependency
    recovery.  Every receipt in the branch must belong to the same worker,
    access and device, preserve sequence order, and be either accepted or the
    exact legacy cooldown refusal (possibly behind saved
    ``dependency_rejected`` receipts).  A missing/retry/unrelated conflict
    invalidates the whole branch.
    """
    if event.event_id in seen:
        return False, set()
    if (
        event.actor_id != access.employee_id
        or event.access_id != access.id
        or event.role_code != role_code
        or event.device_id != device_id
        or event.sequence >= child_sequence
    ):
        return False, set()

    seen = set(seen)
    seen.add(event.event_id)
    if event.status == OfflineFieldEventStatus.ACCEPTED:
        return True, _removed_refusal_result_roots(event)
    if event.status != OfflineFieldEventStatus.CONFLICT:
        return False, set()
    if (
        event.event_type == 'excavator.trip.loaded'
        and event.error_code == 'post_unload_cooldown'
    ):
        return True, {event.event_id}
    if event.error_code != 'dependency_rejected' or not event.depends_on:
        return False, set()

    if len(event.depends_on) > MAX_DEPENDENCIES:
        return False, set()
    dependency_ids = list(dict.fromkeys(event.depends_on))
    if len(dependency_ids) != len(event.depends_on):
        return False, set()
    dependencies = {
        dependency.event_id: dependency
        for dependency in OfflineFieldEvent.objects.select_for_update(of=('self',)).filter(
            event_id__in=dependency_ids,
        )
    }
    if len(dependencies) != len(dependency_ids):
        return False, set()
    roots = set()
    for dependency_id in dependency_ids:
        valid, branch_roots = _removed_refusal_lineage(
            dependencies[dependency_id],
            access,
            role_code=role_code,
            device_id=device_id,
            child_sequence=event.sequence,
            seen=seen,
        )
        if not valid:
            return False, set()
        roots.update(branch_roots)
    return True, roots


def _removed_refusal_dependency_roots(existing, access, normalized):
    retry_reason, retry_roots = _removed_refusal_retry_provenance(existing)
    saved_dependency_conflict = bool(
        existing.status == OfflineFieldEventStatus.CONFLICT
        and existing.error_code == 'dependency_rejected'
    )
    if (
        not existing.depends_on
        or normalized['role_code'] != 'excavator_operator'
        or not (saved_dependency_conflict or retry_reason == 'removed_refusal_chain')
    ):
        return set()
    if len(existing.depends_on) > MAX_DEPENDENCIES:
        return set()
    dependency_ids = list(dict.fromkeys(existing.depends_on))
    if len(dependency_ids) != len(existing.depends_on):
        return set()
    dependencies = {
        dependency.event_id: dependency
        for dependency in OfflineFieldEvent.objects.select_for_update(of=('self',)).filter(
            event_id__in=dependency_ids,
        )
    }
    if len(dependencies) != len(dependency_ids):
        return set()
    roots = set()
    for dependency_id in dependency_ids:
        valid, branch_roots = _removed_refusal_lineage(
            dependencies[dependency_id],
            access,
            role_code=normalized['role_code'],
            device_id=normalized['device_id'],
            child_sequence=existing.sequence,
            seen={existing.event_id},
        )
        if not valid:
            return set()
        roots.update(branch_roots)
    if retry_reason == 'removed_refusal_chain' and roots != retry_roots:
        return set()
    return roots


def _can_reconcile_excavator_opening(access, receipt, normalized, request):
    from core.production_time import production_shift_context
    from trips.views import lock_excavator_mutation_access
    from users.excavator_machine_access import is_machine_actor, machine_workplace

    if (
        request is None
        or not is_machine_actor(access.employee)
        or not receipt.equipment_id
        or receipt.depends_on
        or receipt.shift_id
        or receipt.payload.get('close_other_role_shift') is True
        or _excavator_local_shift_id(normalized) != receipt.event_id
        or receipt.occurred_at > receipt.received_at + MAX_FUTURE_CLOCK_SKEW
        or receipt.occurred_at > normalized['received_at']
    ):
        return False

    current = production_shift_context(normalized['received_at'])
    original = production_shift_context(receipt.occurred_at)
    if (original.production_date, original.shift_type) != (current.production_date, current.shift_type):
        return False
    locked_access = lock_excavator_mutation_access(request, access)
    if not locked_access:
        return False
    workplace = machine_workplace(request, locked_access)
    return bool(
        workplace
        and workplace.equipment.pk == receipt.equipment_id
        and workplace.shift_type == current.shift_type
    )


def process_one_offline_event(access, normalized, *, request=None):
    try:
        with transaction.atomic():
            lock_idempotency_key('offline_field_event', normalized['event_id'])
            existing = OfflineFieldEvent.objects.select_for_update().filter(
                event_id=normalized['event_id']
            ).first()
            recoverable_removed_refusal = False
            removed_refusal_dependency_roots = set()
            reconciling_opening = False
            reconcile_requested = normalized.get('reconcile_excavator_opening')
            if reconcile_requested and existing is None:
                return _result(
                    normalized['event_id'], 'conflict', code='opening_receipt_missing',
                    message='Исходная квитанция открытия смены не найдена.',
                )
            if existing:
                same_identity = (
                    existing.actor_id == access.employee_id
                    and existing.access_id == access.id
                    and existing.role_code == normalized['role_code']
                    and existing.device_id == normalized['device_id']
                    and existing.fingerprint == normalized['fingerprint']
                )
                if not same_identity:
                    _record_conflict_attempt(
                        existing=existing, access=access, normalized=normalized,
                        code='event_id_reused',
                    )
                    return _result(
                        normalized['event_id'], 'conflict', code='event_id_reused',
                        message='Идентификатор уже использован для другого события.',
                    )
                if reconcile_requested and existing.status != OfflineFieldEventStatus.ACCEPTED:
                    reconciling_opening = (
                        existing.event_type == 'excavator.shift.opened'
                        and existing.status == OfflineFieldEventStatus.CONFLICT
                        and existing.error_code == 'assignment_not_available'
                        and _can_reconcile_excavator_opening(access, existing, normalized, request)
                    )
                    if not reconciling_opening:
                        return _result(
                            existing.event_id, 'conflict', code='opening_reconciliation_unavailable',
                            message='Для сверки необходим исходный действующий допуск на эту машину и смену.',
                        )

                device_clock_was_invalid = bool(
                    existing.occurred_at > existing.received_at + MAX_FUTURE_CLOCK_SKEW
                )
                dependency_chain_is_ready = False
                if (
                    existing.status == OfflineFieldEventStatus.CONFLICT
                    and existing.error_code == 'dependency_rejected'
                    and existing.depends_on
                ):
                    dependency_receipts = list(
                        OfflineFieldEvent.objects.select_for_update(of=('self',)).filter(
                            event_id__in=existing.depends_on,
                        )
                    )
                    dependency_chain_is_ready = bool(
                        len(dependency_receipts) == len(set(existing.depends_on))
                        and all(
                            dependency.actor_id == access.employee_id
                            and dependency.access_id == access.id
                            and dependency.role_code == normalized['role_code']
                            and dependency.device_id == normalized['device_id']
                            and dependency.sequence < existing.sequence
                            and (
                                dependency.status == OfflineFieldEventStatus.ACCEPTED
                                or (
                                    normalized['role_code'] == 'driver'
                                    and dependency.status != OfflineFieldEventStatus.RETRY
                                    and _rejected_dependency_is_other_trip(normalized, dependency)
                                )
                            )
                            for dependency in dependency_receipts
                        )
                    )
                # A driver recovers a chain whose dependencies all succeeded in
                # the meantime; an excavator also recovers a dependent event that
                # carries no skew of its own because the phone resynchronized its
                # clock between two queued actions and only the parent is ahead.
                recoverable_clock_conflict = bool(
                    existing.status == OfflineFieldEventStatus.CONFLICT
                    and (
                        (
                            normalized['role_code'] == 'driver'
                            and (
                                (existing.error_code == 'device_clock_ahead' and device_clock_was_invalid)
                                or dependency_chain_is_ready
                                # Ручная погрузка под ковшом, который сервер сам погасил
                                # до прихода отметки: теперь она записывается по факту
                                # (_revive_cancelled_free_bucket_by_driver_load), а уже
                                # отклонённая на телефоне — принимается при повторе.
                                or (
                                    existing.event_type == 'driver.trip.loaded'
                                    and existing.error_code == 'free_bucket_not_available'
                                )
                                # Отказы, которые сервер больше не выносит (v375–v376):
                                # погрузка при простое, сменившийся забой/контекст ковша,
                                # повторный выбор ковша, отмена уже отменённого ковша.
                                # Тот же event_id обрабатывается заново и записывается.
                                or existing.error_code in DRIVER_REPROCESSABLE_CONFLICT_CODES
                            )
                        )
                        or (
                            normalized['role_code'] == 'excavator_operator'
                            and existing.error_code in {'device_clock_ahead', 'dependency_rejected'}
                            and (
                                device_clock_was_invalid
                                or (
                                    existing.error_code == 'dependency_rejected'
                                    and _clock_skewed_dependency_exists(existing)
                                )
                            )
                        )
                    )
                )
                retry_recovery_reason, _ = (
                    _removed_refusal_retry_provenance(existing)
                )
                recoverable_removed_refusal = bool(
                    (
                        existing.status == OfflineFieldEventStatus.CONFLICT
                        and normalized['role_code'] == 'excavator_operator'
                        and existing.event_type == 'excavator.trip.loaded'
                        and existing.error_code == 'post_unload_cooldown'
                    )
                    or retry_recovery_reason == 'removed_refusal'
                )
                removed_refusal_dependency_roots = _removed_refusal_dependency_roots(
                    existing, access, normalized,
                )
                confirming_close = bool(
                    existing.event_type == 'excavator.shift.closed'
                    and existing.error_code == 'confirmation_required'
                    and normalized.get('shift_close_confirmation')
                )
                recoverable_existing_conflict = bool(
                    recoverable_clock_conflict
                    or recoverable_removed_refusal
                    or removed_refusal_dependency_roots
                    or confirming_close
                    or dependency_chain_is_ready
                    or reconciling_opening
                )
                if existing.status != OfflineFieldEventStatus.RETRY and not recoverable_existing_conflict:
                    return _stored_result(existing, deduplicated=True)
                if recoverable_existing_conflict:
                    # Reprocess the same immutable event at its original server
                    # receipt time. The id, sequence, dependencies and raw
                    # device timestamp stay unchanged, so no duplicate action
                    # can be created and the dependent queue keeps its order.
                    if reconciling_opening:
                        normalized['opening_reconciled'] = True
                        clock_adjusted = False
                    elif confirming_close or (
                        dependency_chain_is_ready and normalized['role_code'] == 'excavator_operator'
                        and not recoverable_clock_conflict
                    ):
                        # The decision refers to the first receipt; the signed
                        # token is transport metadata, outside the fingerprint.
                        clock_adjusted = existing.result_payload.get('time_source') == 'server_receipt'
                    else:
                        clock_adjusted = False if (
                            recoverable_removed_refusal or removed_refusal_dependency_roots
                        ) else (
                            device_clock_was_invalid
                            if normalized['role_code'] == 'driver'
                            else True
                        )
                    normalized['device_occurred_at'] = existing.occurred_at
                    normalized['received_at'] = existing.received_at
                    normalized['clock_adjusted'] = clock_adjusted
                    normalized['occurred_at'] = (
                        existing.received_at if clock_adjusted else existing.occurred_at
                    )
                receipt = existing
                if not reconciling_opening:
                    receipt.status = OfflineFieldEventStatus.PROCESSING
                    receipt.retryable = False
                    receipt.error_code = ''
                    receipt.error_message = ''
                    receipt.save(update_fields=['status', 'retryable', 'error_code', 'error_message', 'updated_at'])
            else:
                sequence_collision = OfflineFieldEvent.objects.select_for_update().filter(
                    actor=access.employee,
                    role_code=normalized['role_code'],
                    device_id=normalized['device_id'],
                    sequence=normalized['sequence'],
                ).first()
                if sequence_collision:
                    _record_conflict_attempt(
                        existing=sequence_collision, access=access, normalized=normalized,
                        code='sequence_reused',
                    )
                    return _result(
                        normalized['event_id'], 'conflict', code='sequence_reused',
                        message='Номер порядка уже занят другим событием.',
                    )
                receipt = OfflineFieldEvent.objects.create(
                    event_id=normalized['event_id'],
                    event_type=normalized['event_type'],
                    format_version=normalized['format_version'],
                    actor=access.employee,
                    access=access,
                    role_code=normalized['role_code'],
                    device_id=normalized['device_id'],
                    sequence=normalized['sequence'],
                    depends_on=normalized['depends_on'],
                    occurred_at=normalized['device_occurred_at'],
                    received_at=normalized['received_at'],
                    shift_id=_positive_int(normalized['shift_id'], field='shift_id', required=False),
                    equipment_id=_positive_int(normalized['equipment_id'], field='equipment_id', required=False),
                    local_trip_id=normalized['local_trip_id'],
                    local_downtime_id=normalized['local_downtime_id'],
                    context_snapshot=normalized['context_snapshot'],
                    payload=normalized['payload'],
                    fingerprint=normalized['fingerprint'],
                )
            try:
                with transaction.atomic():
                    _validate_claimed_context(access, normalized)
                    if normalized['occurred_at'] > normalized['received_at'] + MAX_FUTURE_CLOCK_SKEW:
                        _conflict('device_clock_ahead', 'Часы устройства заметно опережают сервер. Требуется сверка.')
                    _dependency_state(access, normalized)
                    _bind_driver_local_shift(access, normalized)
                    legacy_result = _legacy_action_result(access, normalized)
                    if legacy_result is not None:
                        result_payload, links = legacy_result
                    elif normalized['event_type'] == 'excavator.shift.opened':
                        result_payload, links = _process_excavator_shift_opened(access, normalized, request=request)
                    else:
                        result_payload, links = PROCESSORS[normalized['event_type']](access, normalized)
            except OfflineEventProblem as problem:
                if reconciling_opening and problem.retryable:
                    return _result(
                        receipt.event_id, problem.status, retryable=True, code=problem.code,
                        message=problem.message,
                    )
                receipt.status = problem.status
                receipt.retryable = problem.retryable
                receipt.error_code = problem.code
                receipt.error_message = problem.message
                problem_payload = {
                    'server_received_at': receipt.received_at.isoformat(),
                    **problem.details,
                }
                if normalized['event_type'] == 'excavator.shift.closed' and normalized.get('clock_adjusted'):
                    problem_payload['time_source'] = 'server_receipt'
                if problem.status == OfflineFieldEventStatus.RETRY:
                    problem_payload = _removed_refusal_retry_payload(
                        receipt,
                        problem_payload,
                        direct=recoverable_removed_refusal,
                        dependency_roots=removed_refusal_dependency_roots,
                    )
                receipt.result_payload = problem_payload
                receipt.save(update_fields=[
                    'status', 'retryable', 'error_code', 'error_message',
                    'result_payload', 'updated_at',
                ])
                _create_free_bucket_load_review(
                    access=access, normalized=normalized, receipt=receipt, problem=problem,
                )
                return _stored_result(receipt)
            except (IntegrityError, TimeoutError):
                if reconciling_opening:
                    return _result(
                        receipt.event_id, 'retry', retryable=True, code='concurrent_state_retry',
                        message='Состояние изменилось одновременно. Сверка будет повторена.',
                    )
                receipt.status = OfflineFieldEventStatus.RETRY
                receipt.retryable = True
                receipt.error_code = 'concurrent_state_retry'
                receipt.error_message = 'Состояние изменилось одновременно. Событие будет повторено.'
                receipt.result_payload = _removed_refusal_retry_payload(
                    receipt,
                    {'server_received_at': receipt.received_at.isoformat()},
                    direct=recoverable_removed_refusal,
                    dependency_roots=removed_refusal_dependency_roots,
                )
                receipt.save(update_fields=[
                    'status', 'retryable', 'error_code', 'error_message',
                    'result_payload', 'updated_at',
                ])
                return _stored_result(receipt)
            except Exception as error:
                logger.exception(
                    'Unexpected offline event processing failure: %s',
                    normalized['event_id'],
                )
                if reconciling_opening:
                    return _result(
                        receipt.event_id, 'retry', retryable=True, code='temporary_server_error',
                        message='Временная ошибка сервера. Сверка будет повторена.',
                    )
                receipt.status = OfflineFieldEventStatus.RETRY
                receipt.retryable = True
                receipt.error_code = 'temporary_server_error'
                # Класс и первые символы ошибки уходят в ответ: с недебажного телефона
                # это единственный способ узнать, обо что споткнулся сервер
                # (боевой случай 20.09.2026 — 60 повторов одной отмены свободного
                # ковша без единого следа причины на стороне телефона).
                receipt.error_message = 'Временная ошибка сервера ({}: {}). Событие сохранено и будет повторено.'.format(
                    type(error).__name__, str(error)[:120].replace(chr(10), ' '),
                )
                receipt.result_payload = _removed_refusal_retry_payload(
                    receipt,
                    {'server_received_at': receipt.received_at.isoformat()},
                    direct=recoverable_removed_refusal,
                    dependency_roots=removed_refusal_dependency_roots,
                )
                receipt.save(update_fields=[
                    'status', 'retryable', 'error_code', 'error_message',
                    'result_payload', 'updated_at',
                ])
                return _stored_result(receipt)
            receipt.status = OfflineFieldEventStatus.ACCEPTED
            receipt.retryable = False
            receipt.error_code = ''
            receipt.error_message = ''
            result_payload = dict(result_payload or {})
            if reconciling_opening:
                result_payload['conflict_recovery'] = {
                    'reason': 'excavator_opening_reconciled',
                    'original_code': 'assignment_not_available',
                }
            elif recoverable_removed_refusal:
                result_payload['conflict_recovery'] = {
                    'reason': 'removed_refusal',
                    'original_code': 'post_unload_cooldown',
                    'root_event_ids': [receipt.event_id],
                }
            elif removed_refusal_dependency_roots:
                result_payload['dependency_recovery'] = {
                    'reason': 'removed_refusal_chain',
                    'root_event_ids': sorted(removed_refusal_dependency_roots),
                }
            if normalized.get('ignored_missing_dependencies'):
                result_payload['dependency_recovery'] = {
                    'reason': 'exact_terminal_reference',
                    'ignored': list(normalized['ignored_missing_dependencies']),
                }
            if normalized.get('ignored_rejected_dependencies'):
                result_payload['dependency_recovery'] = {
                    'reason': 'other_trip_rejected',
                    'ignored': list(normalized['ignored_rejected_dependencies']),
                }
            if normalized['event_type'] == 'excavator.trip.loaded' and links.get('trip'):
                from trips.manual_loading import manual_dump_card_expires_at

                deadline = manual_dump_card_expires_at(links['trip'])
                if deadline is not None:
                    result_payload['manual_preview_expires_at'] = deadline.isoformat()
            result_payload.setdefault('server_received_at', receipt.received_at.isoformat())
            if normalized.get('clock_adjusted'):
                result_payload.update({
                    'device_clock_adjusted': True,
                    'device_occurred_at': normalized['device_occurred_at'].isoformat(),
                    'effective_occurred_at': normalized['occurred_at'].isoformat(),
                    'time_source': 'server_receipt',
                })
            result_payload.setdefault('server_ids', {})['event_receipt_id'] = receipt.id
            receipt.result_payload = result_payload
            for field in ('trip', 'shift', 'equipment', 'downtime_event'):
                if links.get(field) is not None:
                    setattr(receipt, field, links[field])
            receipt.save(update_fields=[
                'status', 'retryable', 'error_code', 'error_message', 'result_payload',
                'trip', 'shift', 'equipment', 'downtime_event', 'updated_at',
            ])
            return _stored_result(receipt)
    except IntegrityError:
        existing = OfflineFieldEvent.objects.filter(event_id=normalized['event_id']).first()
        if existing:
            return _stored_result(existing, deduplicated=(existing.status == OfflineFieldEventStatus.ACCEPTED))
        return _result(
            normalized['event_id'], 'retry', retryable=True,
            code='concurrent_receipt_retry',
            message='Параллельная синхронизация. Повторите позже.',
        )


def process_offline_batch(access, *, role_code, device_id, events, request=None):
    if role_code != access.role.code or role_code not in {'driver', 'excavator_operator'}:
        return [_result('', 'auth_required', code='role_session_changed', message='Активная роль изменилась.')]
    device_id = _clean_identifier(device_id, field='device_id', pattern=DEVICE_ID_RE)
    if not isinstance(events, list) or not events or len(events) > MAX_BATCH_SIZE:
        _invalid('invalid_batch_size', f'В пакете должно быть от 1 до {MAX_BATCH_SIZE} событий.')
    received_at = timezone.now()
    normalized_events = []
    immediate_results = []
    for index, raw_event in enumerate(events):
        try:
            normalized_events.append((index, normalize_offline_event(
                raw_event, role_code=role_code, device_id=device_id, received_at=received_at,
            )))
        except OfflineEventProblem as problem:
            event_id = str(raw_event.get('event_id') or '') if isinstance(raw_event, dict) else ''
            _record_invalid_attempt(
                access=access,
                role_code=role_code,
                device_id=device_id,
                raw_event=raw_event,
                code=problem.code,
            )
            immediate_results.append((index, _result(
                event_id, 'invalid', code=problem.code, message=problem.message,
            )))
    processed_by_index = {}
    for index, normalized in sorted(
        normalized_events,
        key=lambda item: (item[1]['sequence'], item[1]['event_id'], item[0]),
    ):
        processed_by_index[index] = process_one_offline_event(access, normalized, request=request)
    results = []
    immediate_by_index = dict(immediate_results)
    for index, raw_event in enumerate(events):
        if index in immediate_by_index:
            results.append(immediate_by_index[index])
        else:
            results.append(processed_by_index[index])
    return results
