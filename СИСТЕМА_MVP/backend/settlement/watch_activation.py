"""Record actual stays for a confirmed watch. Never replace another resident's stay."""

from collections import Counter
from hashlib import sha256

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from core.production_time import business_localtime
from users.models import Employee

from .bed_availability import planned_blocked_bed_ids
from .models import (
    EmployeeBedOccupancy, HousingPreparation, PhysicalBed, PhysicalRoom, SettlementBedPreparation,
    SettlementPlacementEvent, SettlementResident,
)
from .preparation_extensions import preparation_extension_review, preparation_extension_storage
from .residents import get_or_create_employee_resident
from .turnover_waves import apply_waves
from .watch_turnover import confirm_turnover, managed_departures, turnover_review
from .services import (
    _create_occupancy, _locked_related_occupancies, _validate_occupancy_conflicts,
    _validate_resident_state, _validate_room_sex, effective_occupancy_at_q, validate_placement_input_contract,
)


def _identity(seat):
    if seat.get('employee'):
        return 'employee', seat['employee']
    return 'external', seat.get('external_resident')


def _stay_key(stay):
    if stay.resident.employee_id:
        return 'employee', stay.resident.employee_id
    return 'external', stay.resident_id


def _extensions(board):
    review = preparation_extension_review(board, preparation_extension_storage(board).load(), None)
    return {row['person']['id']: row['ends_on'] for row in review['rows'] if row['listed']} if review else {}


def _record(board, actor, stay, reason, action):
    SettlementPlacementEvent.objects.create(
        event_type=SettlementPlacementEvent.EventType.CONFIRMED,
        resident=stay.resident, physical_bed=stay.physical_bed, actor_access=actor, reason=reason,
        payload={'watch_board': board.pk, 'watch_action': action, 'occupancy_id': stay.pk},
    )


def _finish_previous(previous, board, actor, moment, extensions, approved_ids):
    # Only close unchanged, open-ended employee stays created by the previous activation.
    # A guest, a manually checked-in or moved resident and an extension keep their stay.
    prior = managed_departures(previous, board, extensions)
    closed = 0
    stays = EmployeeBedOccupancy.objects.select_for_update(of=('self',)).filter(
        effective_occupancy_at_q(moment), pk__in=prior.keys() & set(approved_ids), ends_at=None, terminated_at=None,
        assignment_type=EmployeeBedOccupancy.AssignmentType.PERMANENT,
        starts_at__lt=moment,
    ).select_related('resident', 'physical_bed').order_by('pk')
    for stay in stays:
        if prior[stay.pk] != (stay.physical_bed.stable_id, stay.resident.employee_id):
            continue
        stay.terminated_at = moment
        stay.save(update_fields=['terminated_at'])
        _record(board, actor, stay, 'Завершение проживания при смене вахты', 'departure')
        closed += 1
    return closed


def _check_in(board, actor, seat, bed, moment, reason, *, bed_start=None):
    start = bed_start or moment
    if seat.get('employee'):
        resident, _ = get_or_create_employee_resident(employee_id=seat['employee'])
    else:
        resident = SettlementResident.objects.select_for_update().filter(
            pk=seat.get('external_resident'), employee__isnull=True,
        ).first()
        if not resident:
            raise ValidationError('Нет карточки внешнего жильца.')
    _validate_resident_state(resident=resident)
    if SettlementBedPreparation.objects.filter(
        resident=resident, status=SettlementBedPreparation.Status.PREPARED, hold_until__gt=moment,
    ).exists():
        raise ValidationError('Для жильца уже подготовлена койка.')
    _validate_room_sex(resident=resident, room=bed.room, starts_at=start, ends_at=None, using='default')
    kind = EmployeeBedOccupancy.AssignmentType.PERMANENT
    validate_placement_input_contract(
        resident=resident, bed_stable_id=bed.stable_id, assignment_type=kind, starts_at=moment, checked_at=moment,
    )
    _validate_occupancy_conflicts(
        resident_id=resident.pk, bed=bed, starts_at=start, ends_at=None,
        persisted_occupancies=_locked_related_occupancies(resident_id=resident.pk, bed_ids=(bed.pk,), using='default'),
    )
    shift = seat.get('shift')
    evidence = {}
    if shift in ('day', 'night'):
        source = f'{board.pk}:{board.revision}:{bed.pk}:{resident.pk}:{shift}:{moment.isoformat()}'
        evidence = dict(
            work_shift=shift, shift_source_kind=EmployeeBedOccupancy.ShiftSourceKind.CLERK_SELECTED,
            shift_source_fingerprint=sha256(source.encode()).hexdigest(), shift_selected_by_access=actor,
            shift_selected_at=moment, shift_selection_basis=reason,
        )
    stay = _create_occupancy(
        resident=resident, bed=bed, assignment_type=kind, starts_at=start, ends_at=None,
        settled_by=actor.employee, settled_at=moment, using='default', placement_reason=reason, **evidence,
    )
    _record(board, actor, stay, reason, 'check_in')
    return stay


def check_in_watch(board, *, actor, moment, previous=None, reconcile=False, departures=(), only_codes=None, transfers=None):
    """Called under the board lock. Each expected placement error rolls back its own writes."""
    if not transaction.get_connection().in_atomic_block or board.state != HousingPreparation.State.ACTIVE or not board.activated_at:
        raise ValidationError('Для заселения нужна действующая вахта.')
    extensions = _extensions(board)
    people = {s['employee'] for s in board.beds.values() if s.get('employee')}
    staff = set(Employee.objects.select_for_update().filter(
        pk__in=people, is_active=True, status=Employee.Status.ACTIVE,
    ).order_by('pk').values_list('pk', flat=True))
    beds = {b.stable_id: b for b in PhysicalBed.objects.select_for_update(of=('self',)).filter(
        stable_id__in=board.beds, room__dormitory__number__in=('5', '6'), room__dormitory__kind='own',
        room__dormitory__is_active=True,
    ).select_related('room', 'room__dormitory').order_by('pk')}
    rooms = set(PhysicalRoom.objects.select_for_update().filter(
        pk__in={b.room_id for b in beds.values()}, transfer_status=PhysicalRoom.TransferStatus.TRANSFERRED,
    ).order_by('pk').values_list('pk', flat=True))
    blocked = planned_blocked_bed_ids(bed_ids=[b.pk for b in beds.values()], moment=moment, for_update=True)
    transfers = transfers or {}
    if transfers:
        for code, row in transfers.items():
            bed = beds.get(code)
            if (not bed or bed.room_id not in rooms or bed.pk in blocked or row['target'] not in staff
                    or row['target'] in extensions or row['employee'] in extensions):
                raise ValidationError('Место, состав вахты или продление изменилось. Сверьте заново.')
        apply_waves(board, transfers, actor, moment, beds, _check_in)
    departing = 0
    if previous and not reconcile and departures:
        departing = _finish_previous(previous, board, actor, moment, extensions, departures)
        if departing != len(departures):
            raise ValidationError('Список выезжающих изменился. Откройте сверку мест ещё раз.')
    guests = {s['external_resident'] for s in board.beds.values() if s.get('external_resident')}
    related = EmployeeBedOccupancy.objects.select_for_update(of=('self',)).filter(
        Q(resident__employee_id__in=people) | Q(resident_id__in=guests) | Q(physical_bed__stable_id__in=beds),
    ).select_related('resident', 'physical_bed').order_by('pk')
    taken, placed, departed = {}, {}, set()
    for stay in related.filter(effective_occupancy_at_q(board.activated_at) | effective_occupancy_at_q(moment)
                               | Q(starts_at__gte=board.activated_at, starts_at__lte=moment)):
        if stay.is_active_at(moment):
            taken[stay.physical_bed_id] = stay
            placed[_stay_key(stay)] = stay
        else:
            departed.add(_stay_key(stay))
    counts = Counter(_identity(s) for s in board.beds.values())
    managed = {s['watch_stay'] for s in previous.beds.values() if s.get('watch_managed')} if previous else set()
    stats = Counter()
    problems = []
    if transfers:
        stats['transfers'] = len(transfers)
        stats['created'] = sum(bool(t['arrival_at'] and not t['new']) for t in transfers.values())
        stats['corrected'] = sum(bool(t['new']) for t in transfers.values())
    for code, seat in board.beds.items():
        if code in transfers:
            continue
        if only_codes is not None and code not in only_codes:
            continue
        key = _identity(seat)
        employee = seat.get('employee')
        decision = board.arrival_decisions.get(str(employee), {})
        bed = beds.get(code)
        if seat.get('watch_stay'):
            stats['processed'] += 1
            continue
        if key in placed and bed and placed[key].physical_bed_id == bed.pk:
            stay = placed[key]
            seat['watch_stay'] = stay.pk
            if stay.pk in managed:
                seat['watch_managed'] = True
            stats['existing'] += 1
            continue
        if decision.get('coming', True) is not True or (employee and employee not in staff):
            stats['excluded'] += 1
            continue
        if extensions.get(employee) and extensions[employee] < business_localtime(moment).date():
            stats['excluded'] += 1
            continue
        if not bed or bed.room_id not in rooms or bed.pk in blocked:
            error = 'Место недоступно или зарезервировано'
        elif counts[key] != 1:
            error = 'Повтор в плане'
        elif key in placed:
            error = 'Жилец уже заселён на другое место'
        elif key in departed:
            error = 'Уже оформлен выезд'
        elif bed.pk in taken:
            error = 'Место занято другим жильцом'
        else:
            reason = 'Заселение при активации вахты' if not reconcile else 'Подтверждение фактического проживания по действующей вахте'
            try:
                with transaction.atomic():
                    stay = _check_in(board, actor, seat, bed, moment, reason)
            except ValidationError as exc:
                error = exc.messages[0]
            else:
                seat['watch_stay'] = stay.pk
                seat['watch_managed'] = True
                stats['created'] += 1
                continue
        stats['conflicts'] += 1
        place = f'КИС-{bed.room.dormitory.number} · {bed.room.number}{bed.get_block_display()}-{bed.position}' if bed else code
        problems.append(f'{place} — {error}')
    if departing:
        if not stats['created'] and not stats['existing']:
            raise ValidationError('Нет доступных назначений. Предыдущая вахта и её жильцы сохранены.')
        stats['departed'] = departing
    return dict(stats), problems


@transaction.atomic
def reconcile_active_watch(*, board_id, revision, access, turnover=None, control=None):
    """Reconcile the current map. Only a reviewed, explicit selection can end a stay."""
    board = HousingPreparation.objects.select_for_update().filter(
        pk=board_id, state=HousingPreparation.State.ACTIVE, revision=revision, activated_at__isnull=False,
    ).first()
    if not board:
        raise ValidationError('Действующая вахта изменилась. Обновите карту.')
    selected, departed, transfers = None, 0, {}
    if turnover is not None:
        review = turnover_review(board, timezone.now(), lock=True)
        departed, selected, transfers = confirm_turnover(board, review, turnover, control)
    board.checkin_stats, board.checkin_problems = check_in_watch(
        board, actor=access, moment=timezone.now(), reconcile=True, only_codes=selected, transfers=transfers,
    )
    required = len(selected or ()) + sum(bool(t['arrival_at'] and not t['new']) for t in transfers.values())
    if selected and board.checkin_stats.get('created', 0) != required:
        raise ValidationError(['Сверка отменена. Изменения не сохранены.', *board.checkin_problems])
    if departed:
        board.checkin_stats['departed'] = departed
    if transfers or departed or board.checkin_stats.get('created') or board.checkin_stats.get('existing'):
        board.revision += 1
        board.save(update_fields=['beds', 'revision'])
    return board
