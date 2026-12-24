"""Confirmed turnover pairs in the existing watch review, never a timer-driven eviction."""
from collections import Counter, defaultdict
from datetime import datetime, timedelta

from django.core.exceptions import ValidationError
from django.utils import timezone

from core.production_time import BUSINESS_TIME_ZONE
from users.models import Employee
from .intervals import occupancy_interval
from .models import EmployeeBedOccupancy as Stay, PhysicalRoom, SettlementPlacementEvent as Event
from .stay_dates import recorded_arrivals, record_arrival
from .turnover_rules import calendar, outgoing_shifts


def wave_options(board, previous, occupied, by_code, planned, people, protected, blocked, moment, *, lock):
    change = board.arrival_until
    slots = calendar(change)
    if not slots or board.arrival_from != change - timedelta(days=1):
        return []
    active = board.state == 'active'
    counts = Counter(s.get('employee') for s in board.beds.values())
    living = {s.resident.employee_id: s for s in occupied.values() if s.resident.employee_id}
    pairs = {}
    historical = {}
    for code, seat in board.beds.items():
        bed = by_code.get(code)
        target = seat.get('employee')
        person = people.get(target)
        current = occupied.get(code)
        if (not bed or not current or not person or not person.is_active or person.status != Employee.Status.ACTIVE
                or bed.room.transfer_status != PhysicalRoom.TransferStatus.TRANSFERRED or bed.pk in blocked
                or counts[target] != 1 or target in protected
                or board.arrival_decisions.get(str(target), {}).get('coming', True) is not True):
            continue
        if current.resident.employee_id == target:
            # Only correct a check-in made by activation itself, never a manual move or edited date.
            if (active and seat.get('watch_managed') and seat.get('watch_stay') == current.pk
                    and current.starts_at == current.settled_at == board.activated_at
                    and current.assignment_type == Stay.AssignmentType.PERMANENT):
                historical[bed.pk] = current
        elif previous and not seat.get('watch_stay') and target not in living:
            old = previous.beds.get(code, {})
            if (old.get('watch_stay') == current.pk and old.get('watch_managed')
                    and old.get('employee') == current.resident.employee_id
                    and current.assignment_type == Stay.AssignmentType.PERMANENT):
                pairs[code] = (current, None)

    if historical:
        # Identify a single ended interval covering the change, not merely the last surname on a bed.
        arrivals = recorded_arrivals(historical.values())
        prior = Stay.objects.filter(physical_bed_id__in=historical, starts_at__lt=board.activated_at,
                                    replaced_by_application__isnull=True, replaced_by_occupancy__isnull=True
                                    ).select_related('resident__employee', 'physical_bed').order_by('pk')
        if lock:
            prior = prior.select_for_update(of=('self',))
        before = defaultdict(list)
        for stay in prior:
            end = occupancy_interval(stay)[1]
            if end and slots['night'][1] < end <= board.activated_at:
                before[stay.physical_bed_id].append(stay)
        for bed_id, stays in before.items():
            current = historical[bed_id]
            if len(stays) == 1 and current.pk not in arrivals:
                old = stays[0]
                if old.resident.employee_id not in living:
                    pairs[current.physical_bed.stable_id] = (old, current)

    ids = {old.resident.employee_id for old, _ in pairs.values() if old.resident.employee_id}
    from .turnover_extensions import protected_employee_ids
    protected.update(protected_employee_ids(ids - set(living), change))
    shifts = outgoing_shifts(ids - set(planned) - protected, change)
    grouped = defaultdict(list)
    for code, (old, current) in pairs.items():
        shift = shifts.get(old.resident.employee_id)
        if not shift or old.source_kind != Stay.SourceKind.MANUAL or old.assignment_type == Stay.AssignmentType.PROPOSED:
            continue
        arrival, release, bus = slots[shift]
        finish = occupancy_interval(old)[1]
        if (old.starts_at >= release or (finish and finish < release)
                or (current and (finish <= arrival or current.starts_at < max(arrival, release)))):
            continue
        bed = by_code[code]
        target = board.beds[code]['employee']
        grouped[shift].append({
            'code': code, 'address': f'КИС-{bed.room.dormitory.number} · {bed.room.number}{bed.get_block_display()}-{bed.position}',
            'resident': old.resident.employee.full_name, 'planned': people[target].full_name,
            'old': old.pk, 'new': current.pk if current else None, 'employee': old.resident.employee_id,
            'target': target, 'start': old.starts_at.isoformat(),
            'finish': finish.isoformat() if finish else None,
            'departure': old.terminated_at.isoformat() if old.terminated_at else None,
        })
    waves = []
    for key, (arrival, release, bus) in slots.items():
        rows = sorted(grouped[key], key=lambda r: r['address'])
        if rows:
            waves.append({
                'key': key, 'title': 'Ночная смена' if key == 'night' else 'Дневная смена',
                'date': arrival.strftime('%d.%m'), 'bus': bus.strftime('%d.%m %H:%M'),
                'arrival': arrival.strftime('%H:%M'), 'release': release.strftime('%H:%M'),
                'ready': release <= moment, 'can_free': all(not r['new'] for r in rows), 'rows': rows,
            })
    return waves


def _clock(data, name, default):
    try:
        values = data.getlist(name)
        if len(values) != 1:
            raise ValueError
        value = datetime.strptime(values[0], '%H:%M').time()
        return datetime.combine(default.date(), value, BUSINESS_TIME_ZONE)
    except ValueError:
        raise ValidationError('Проверьте время перевахтовки по Владивостоку.') from None


def selected_waves(board, review, data):
    codes = data.getlist('wave_bed')
    picked = set(codes)
    selected = {}
    slots = calendar(board.arrival_until)
    now = timezone.now()
    for wave in review['waves']:
        rows = [r for r in wave['rows'] if r['code'] in picked]
        if not rows:
            continue
        key = wave['key']
        arrival, release, bus = slots[key]
        free = data.get('wave_only_' + key) == 'yes'
        release = _clock(data, 'wave_release_' + key, release)
        arrival = None if free else _clock(data, 'wave_arrival_' + key, arrival)
        if (not wave['ready'] or release > now or (arrival and arrival > now)
                or release > bus or (free and not wave['can_free'])):
            raise ValidationError('Подтвердите только состоявшуюся передачу. Если люди ещё в пути, отметьте только освобождение.')
        for row in rows:
            if (release <= datetime.fromisoformat(row['start'])
                    or (row['finish'] and release > datetime.fromisoformat(row['finish']))
                    or (row['new'] and max(release, arrival) > board.activated_at)):
                raise ValidationError(f"{row['address']} — время выходит за границы проживания. Уточните в карточке.")
            selected[row['code']] = dict(row, shift=key, arrival_at=arrival, release_at=release, bus_at=bus)
    if picked != set(selected) or len(codes) != len(picked):
        raise ValidationError('Состав перевахтовки изменился. Откройте сверку снова.')
    return selected


def apply_waves(board, selected, actor, moment, beds, check_in):
    """The caller holds the lease, board, bed and stay locks. Roll back the entire selection on error."""
    from .services import _locked_related_occupancies, _validate_occupancy_conflicts, _validate_resident_and_destination
    ids = {pk for row in selected.values() for pk in (row['old'], row['new']) if pk}
    stays = Stay.objects.select_for_update(of=('self',)).select_related('resident').in_bulk(ids)
    for code, row in selected.items():
        old, bed = stays[row['old']], beds[code]
        old.terminated_at = row['release_at']
        old.save(update_fields=['terminated_at'])
        arrival = row['arrival_at']
        current = stays.get(row['new'])
        if arrival:
            start = max(arrival, row['release_at'])
            if current:
                _validate_occupancy_conflicts(
                    resident_id=current.resident_id, bed=bed, starts_at=start, ends_at=current.ends_at,
                    current_occupancy_id=current.pk, persisted_occupancies=_locked_related_occupancies(
                        resident_id=current.resident_id, bed_ids=(bed.pk,), using='default'))
                if start < current.starts_at:
                    _validate_resident_and_destination(
                        resident=current.resident, room=bed.room, starts_at=start, ends_at=current.starts_at,
                        confirm_itr=True, placement_reason=current.placement_reason, exclude_occupancy_ids=(current.pk,),
                        using='default')
                    current.starts_at = start
                    current.save(update_fields=['starts_at'])
            else:
                seat = board.beds[code]
                current = check_in(board, actor, seat, bed, moment, 'Заселение при перевахтовке', bed_start=start)
                seat.update(watch_stay=current.pk, watch_managed=True)
            record_arrival(current, arrival, actor=actor, using='default')
        Event.objects.create(
            event_type=Event.EventType.CONFIRMED, resident_id=old.resident_id, physical_bed=bed,
            actor_access=actor, reason='Освобождение койки при перевахтовке',
            payload={'watch_board': board.pk, 'watch_action': 'bed_handover' if current else 'turnover_release',
                     'occupancy_id': old.pk, 'next_occupancy_id': current.pk if current else None,
                     'handed_over_at': row['release_at'].isoformat(), 'shift': row['shift'],
                     'bus_at': row['bus_at'].isoformat(), 'departure_at': row['departure'],
                     'planned_end': old.ends_at.isoformat() if old.ends_at else None,
                     'previous_bed_start': board.activated_at.isoformat() if row['new'] else None},
        )
