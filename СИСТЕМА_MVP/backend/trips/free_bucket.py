"""Domain helpers for a one-load free-bucket acceptance.

The helpers deliberately never touch ``HaulAssignment``: it is dispatcher
history and remains the primary assignment while a different excavator records
the actual temporary load.
"""

from datetime import datetime, timedelta

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import transaction
from django.db.models import F, Q
from django.db.models.functions import Greatest, Least
from django.utils import timezone


FREE_BUCKET_DUMP_CARD_VISIBILITY = timedelta(
    seconds=getattr(settings, 'EXCAVATOR_FREE_BUCKET_DUMP_CARD_SECONDS', 300)
)
# Срок жизни включённого свободного ковша: с момента включения водителем и до
# первой погрузки или отмены, но не дольше этого окна. Приём машинистом окно
# не продлевает — отсчёт идёт от включения (решение пользователя 20.09.2026).
FREE_BUCKET_REQUEST_TTL = timedelta(
    seconds=getattr(settings, 'FREE_BUCKET_REQUEST_TTL_SECONDS', 600)
)


def free_bucket_acceptance_expires_at(acceptance):
    """Return the server deadline only for the already-used visual card."""
    trip = getattr(acceptance, 'used_trip', None)
    anchor = (
        getattr(trip, 'loaded_at', None)
        or acceptance.used_at
        or getattr(trip, 'created_at', None)
    )
    return anchor + FREE_BUCKET_DUMP_CARD_VISIBILITY if anchor else None


def free_bucket_reservation_filter(*, now=None):
    """Only an unspent, current right can reserve a truck for a temporary load."""
    from .models import FreeBucketAcceptanceStatus

    now = now or timezone.now()
    # Включённый, но не использованный ковш живёт не дольше FREE_BUCKET_REQUEST_TTL
    # с момента включения (occurred_at — момент выбора на устройстве водителя).
    request_is_fresh = Q(occurred_at__gt=now - FREE_BUCKET_REQUEST_TTL)
    # Заявку может завести и водитель (requesting_shift), и машинист
    # экскаватора (loading_shift). Право живо, пока жива хотя бы одна из своих
    # смен; без единой привязки к смене не трогаем — такие записи заводят
    # другие пути, и гадать за них здесь нельзя.
    shift_is_alive = (
        Q(requesting_shift__isnull=False, requesting_shift__closed_at__isnull=True)
        | Q(loading_shift__isnull=False, loading_shift__closed_at__isnull=True)
        | Q(requesting_shift__isnull=True, loading_shift__isnull=True)
    )
    return Q(status__in=(
        FreeBucketAcceptanceStatus.REQUESTED,
        FreeBucketAcceptanceStatus.ACCEPTED,
    )) & shift_is_alive & request_is_fresh


def active_free_bucket_acceptance_filter(*, now=None):
    """Include the spent right during its visual window as well as live reservations."""
    from .models import FreeBucketAcceptanceStatus

    now = now or timezone.now()
    cutoff = now - FREE_BUCKET_DUMP_CARD_VISIBILITY
    used_time_is_recent = Q(used_trip__loaded_at__gt=cutoff) | Q(
        used_trip__loaded_at__isnull=True,
        used_at__gt=cutoff,
    ) | Q(
        used_trip__loaded_at__isnull=True,
        used_at__isnull=True,
        used_trip__created_at__gt=cutoff,
    )
    return free_bucket_reservation_filter(now=now) | (
        Q(status=FreeBucketAcceptanceStatus.USED)
        & used_time_is_recent
    )


def active_free_bucket_acceptance_for_truck(truck, *, for_update=False, now=None, reservation_only=False):
    """Find a reservation, optionally including the spent right's visual window."""
    from .models import FreeBucketAcceptance

    lookup = free_bucket_reservation_filter if reservation_only else active_free_bucket_acceptance_filter
    queryset = FreeBucketAcceptance.objects.select_related(
        'excavator', 'operator', 'loading_shift', 'requested_by', 'requesting_shift',
    ).filter(
        truck=truck,
    ).filter(
        lookup(now=now),
    ).order_by('-occurred_at', '-id')
    if for_update:
        queryset = queryset.select_for_update(of=('self',))
    return queryset.first()


@transaction.atomic
def reconcile_expired_free_bucket_acceptances(*, now=None):
    """Release expired reservations and remove spent cards at their separate deadline."""
    from core.models import bump_operational_state, lock_production_state
    from .models import FreeBucketAcceptance, FreeBucketAcceptanceStatus

    now = now or timezone.now()
    lock_production_state()
    unspent_count = len(expire_stale_free_bucket_requests(now=now))
    expired = []
    for acceptance in (
        FreeBucketAcceptance.objects
        .select_for_update(of=('self',))
        .select_related('used_trip')
        .filter(status=FreeBucketAcceptanceStatus.USED)
        .order_by('id')
    ):
        expires_at = free_bucket_acceptance_expires_at(acceptance)
        if expires_at is None or expires_at > now:
            continue
        acceptance.status = FreeBucketAcceptanceStatus.CLOSED
        acceptance.closed_at = expires_at
        expired.append(acceptance)
    if not expired:
        return unspent_count
    FreeBucketAcceptance.objects.bulk_update(expired, ['status', 'closed_at'])
    bump_operational_state(
        'FreeBucketAcceptance:expired',
        event_type='trip_changed',
        object_type='FreeBucketAcceptance',
        payload={
            'action': 'free_bucket_expired',
            'acceptance_ids': [item.id for item in expired],
            'truck_ids': sorted({item.truck_id for item in expired}),
            'excavator_ids': sorted({item.excavator_id for item in expired}),
        },
    )
    return unspent_count + len(expired)


def expire_stale_free_bucket_requests(truck=None, *, now=None):
    """Cancel unspent rights at their original deadline under the caller's state lock."""
    from core.models import bump_operational_state
    from .models import FreeBucketAcceptance, FreeBucketAcceptanceStatus

    now = now or timezone.now()
    reservations = (
        FreeBucketAcceptance.objects
        .select_for_update(of=('self',))
        .filter(
            status__in=(FreeBucketAcceptanceStatus.REQUESTED, FreeBucketAcceptanceStatus.ACCEPTED),
            occurred_at__lte=now - FREE_BUCKET_REQUEST_TTL,
        )
    )
    if truck is not None:
        reservations = reservations.filter(truck=truck)
    expired = list(reservations.order_by('id'))
    if not expired:
        return []
    for acceptance in expired:
        acceptance.status = FreeBucketAcceptanceStatus.CANCELLED
        acceptance.cancelled_at = acceptance.occurred_at + FREE_BUCKET_REQUEST_TTL
    FreeBucketAcceptance.objects.bulk_update(expired, ['status', 'cancelled_at'])
    bump_operational_state(
        'FreeBucketAcceptance:expired',
        event_type='trip_changed',
        object_type='FreeBucketAcceptance',
        payload={
            'action': 'free_bucket_expired',
            'acceptance_ids': [item.id for item in expired],
            'truck_ids': sorted({item.truck_id for item in expired}),
            'excavator_ids': sorted({item.excavator_id for item in expired}),
        },
    )
    return expired


def cancel_free_bucket_for_applied_assignment(*, truck_id, excavator_id, at):
    """An effective transfer to the bucket owner, or a release to the garage, ends the reservation."""
    from .models import FreeBucketAcceptance, FreeBucketAcceptanceStatus

    unspent = FreeBucketAcceptance.objects.filter(
        truck_id=truck_id,
        status__in=(FreeBucketAcceptanceStatus.REQUESTED, FreeBucketAcceptanceStatus.ACCEPTED),
    )
    if excavator_id is not None:
        unspent = unspent.filter(excavator_id=excavator_id)
    # Keep the earlier deadline when the assignment timer is processed late.
    return unspent.update(
        status=FreeBucketAcceptanceStatus.CANCELLED,
        cancelled_at=Greatest('occurred_at', Least(F('occurred_at') + FREE_BUCKET_REQUEST_TTL, at)),
    )


def canonical_free_bucket_work_context_snapshot(excavator, *, lock=True):
    """Freeze the target excavator's persisted work context for one load.

    Session/form fallbacks are deliberately excluded. A driver request may be
    delivered later, so only persisted active reference data is authoritative.
    """
    from assignments.models import ExcavatorDumpPointSetting, ExcavatorPlacement

    placements = ExcavatorPlacement.objects.all()
    destination_settings = ExcavatorDumpPointSetting.objects.all()
    if lock:
        placements = placements.select_for_update(of=('self',))
        destination_settings = destination_settings.select_for_update(of=('self',))
    placement = (
        placements
        .select_related('work_rock_type', 'work_dump_point', 'loading_point_ref')
        .filter(excavator=excavator, zone=ExcavatorPlacement.Zone.ACTIVE)
        .first()
    )
    if not placement:
        raise ValidationError('У выбранного экскаватора нет активного размещения.')
    rock = placement.work_rock_type
    if not rock or not rock.is_active:
        raise ValidationError('У выбранного экскаватора не задана действующая порода.')

    destinations = list(
        destination_settings.select_related('dump_point')
        .filter(placement=placement, dump_point__is_active=True)
        .order_by('position', 'id')
    )
    dump_points = [
        {
            'id': item.dump_point_id,
            'name': str(item.dump_point),
            'transport_distance_km': (
                format(item.transport_distance_km, 'f')
                if item.transport_distance_km is not None else None
            ),
        }
        for item in destinations
    ]
    if not dump_points and placement.work_dump_point_id and placement.work_dump_point.is_active:
        dump_points.append({
            'id': placement.work_dump_point_id,
            'name': str(placement.work_dump_point),
            'transport_distance_km': (
                format(placement.transport_distance_km, 'f')
                if placement.transport_distance_km is not None else None
            ),
        })
    if not dump_points:
        raise ValidationError('У выбранного экскаватора нет действующей точки разгрузки.')

    return {
        'format_version': 1,
        'captured_at': timezone.now().isoformat(),
        'excavator_id': excavator.id,
        'placement_id': placement.id,
        'placement_updated_at': (
            placement.work_context_updated_at.isoformat()
            if placement.work_context_updated_at else None
        ),
        'rock_type_id': rock.id,
        'rock_type_name': str(rock),
        'loading_horizon': str(placement.effective_loading_horizon or '')[:64],
        'loading_block': str(placement.effective_loading_block or '')[:64],
        'loading_point': str(placement.loading_point or '')[:64],
        'dump_points': dump_points,
    }


def _free_bucket_dump_points_at_load(acceptance, snapshot, requested_dump_id, occurred_at):
    if acceptance.used_trip_id:
        return snapshot.get('used_dump_points', snapshot.get('dump_points'))
    original = snapshot.get('dump_points')
    if occurred_at is None:
        return original
    try:
        # Both loading handlers already hold the operational-state lock.
        # Avoid locking placement rows against a settings transaction that
        # has written them and is waiting to publish its state version.
        current = canonical_free_bucket_work_context_snapshot(acceptance.excavator, lock=False)
    except ValidationError:
        return original
    updated = current.get('placement_updated_at')
    if updated and acceptance.occurred_at < datetime.fromisoformat(updated) <= occurred_at:
        points = current['dump_points']
        if any(point['id'] == requested_dump_id for point in points):
            return points
    return original


def freeze_free_bucket_dump_points(acceptance, load_context):
    """Save routes used at loading while retaining the original selection."""
    points = load_context.get('dump_points')
    snapshot = acceptance.work_context_snapshot or {}
    if points is None or points == snapshot.get('dump_points'):
        return ()
    acceptance.work_context_snapshot = {**snapshot, 'used_dump_points': points}
    return ('work_context_snapshot',)


def resolve_free_bucket_load_context(acceptance, payload, *, occurred_at=None):
    """Resolve a load from its selected face and the routes available at loading."""
    from references.models import DumpPoint, RockType

    snapshot = acceptance.work_context_snapshot or {}
    try:
        snapshot_rock_id = int(snapshot.get('rock_type_id'))
        requested_rock_id = int(payload.get('rock_type_id') or payload.get('rock_type'))
        requested_dump_id = int(payload.get('dump_point_id'))
    except (TypeError, ValueError):
        raise ValidationError('Контекст погрузки свободного ковша заполнен не полностью.')
    if requested_rock_id != snapshot_rock_id:
        raise ValidationError('Порода погрузки отличается от сохранённого контекста свободного ковша.')

    dump_rows = _free_bucket_dump_points_at_load(acceptance, snapshot, requested_dump_id, occurred_at)
    if not isinstance(dump_rows, list):
        raise ValidationError('Сохранённый контекст свободного ковша повреждён.')
    selected_dump = next(
        (
            item for item in dump_rows
            if isinstance(item, dict) and str(item.get('id')) == str(requested_dump_id)
        ),
        None,
    )
    if not selected_dump:
        raise ValidationError('Точка разгрузки не входила в сохранённый контекст свободного ковша.')

    rock = RockType.objects.filter(pk=snapshot_rock_id).first()
    dump_point = DumpPoint.objects.select_for_update().filter(pk=requested_dump_id).first()
    if not rock or not dump_point:
        raise ValidationError('Справочные данные сохранённого контекста больше недоступны.')
    return {
        'rock_type': rock,
        'dump_point': dump_point,
        'loading_horizon': str(snapshot.get('loading_horizon') or '')[:64],
        'loading_block': str(snapshot.get('loading_block') or '')[:64],
        'loading_point': str(snapshot.get('loading_point') or '')[:64],
        'transport_distance_km': selected_dump.get('transport_distance_km'),
        'dump_points': dump_rows,
    }


def free_bucket_snapshot_dump_points_for_trip(trip):
    """Return the immutable unload-point list for a free-bucket trip.

    ``None`` means that the trip is ordinary. An empty list means that the
    free-bucket snapshot is missing or damaged; callers must not fall back to
    the global directory in that case because it would silently broaden the
    choices saved for this particular load.
    """
    try:
        acceptance = trip.free_bucket_acceptance
    except (AttributeError, ObjectDoesNotExist):
        return None

    snapshot = acceptance.work_context_snapshot or {}
    rows = snapshot.get('used_dump_points', snapshot.get('dump_points'))
    if not isinstance(rows, list):
        return []

    result = []
    seen_ids = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            point_id = int(row.get('id'))
        except (TypeError, ValueError):
            continue
        if point_id <= 0 or point_id in seen_ids:
            continue
        seen_ids.add(point_id)
        result.append({
            'id': point_id,
            'name': str(row.get('name') or 'Точка разгрузки'),
            'transport_distance_km': row.get('transport_distance_km'),
        })
    return result


def close_free_bucket_acceptance_for_trip(trip, *, closed_at=None):
    """Close the consumed acceptance without restoring a one-shot right."""
    from .models import FreeBucketAcceptance, FreeBucketAcceptanceStatus

    return FreeBucketAcceptance.objects.filter(
        used_trip=trip,
        status=FreeBucketAcceptanceStatus.USED,
    ).update(
        status=FreeBucketAcceptanceStatus.CLOSED,
        closed_at=closed_at or timezone.now(),
    )


def cancel_free_bucket_acceptances_for_shift(shift, *, cancelled_at=None):
    """Cancel unspent temporary rights when either participating shift closes.

    ``USED`` rows belong to an already-created Trip and are deliberately left
    alone.  This helper deliberately never changes ``HaulAssignment``.
    """
    from .models import FreeBucketAcceptance, FreeBucketAcceptanceStatus

    with transaction.atomic():
        acceptance_ids = list(
            FreeBucketAcceptance.objects.select_for_update(of=('self',))
            .filter(
                Q(requesting_shift=shift) | Q(loading_shift=shift),
                status__in=(
                    FreeBucketAcceptanceStatus.REQUESTED,
                    FreeBucketAcceptanceStatus.ACCEPTED,
                ),
            )
            .order_by('id')
            .values_list('id', flat=True)
        )
        if not acceptance_ids:
            return 0
        return FreeBucketAcceptance.objects.filter(id__in=acceptance_ids).update(
            status=FreeBucketAcceptanceStatus.CANCELLED,
            cancelled_at=cancelled_at or timezone.now(),
        )


def free_bucket_dump_card_expires_at(trip):
    """Return the visual queue deadline without changing the Trip lifecycle."""
    try:
        acceptance = trip.free_bucket_acceptance
    except (AttributeError, ObjectDoesNotExist):
        acceptance = None
    if acceptance is None:
        return None
    return free_bucket_acceptance_expires_at(acceptance)


def free_bucket_dump_card_is_visible(trip, *, now=None):
    expires_at = free_bucket_dump_card_expires_at(trip)
    if expires_at is None:
        return True
    return expires_at > (now or timezone.now())


def free_bucket_dump_card_visibility_filter(*, now):
    """SQL projection for the independent five-minute free-bucket badge."""
    cutoff = now - FREE_BUCKET_DUMP_CARD_VISIBILITY
    return Q(
        free_bucket_acceptance__isnull=False,
        loaded_at__gt=cutoff,
    ) | Q(
        free_bucket_acceptance__isnull=False,
        loaded_at__isnull=True,
        created_at__gt=cutoff,
    )
