"""Dates of arrival at the site, independent of physical bed occupancy.

The placement journal is append-only. Scope a fact to the exact stay, never
to a personnel number or a bed alone. A later watch must not inherit it.
"""
from datetime import datetime

from django.core import signing
from django.core.exceptions import ValidationError

from core.production_time import BUSINESS_TIME_ZONE, business_localtime
from .intervals import occupancy_interval
from .turnover_rules import calendar, handover_choices, handover_offer, stamp
from .models import EmployeeBedOccupancy, SettlementPlacementEvent


def recorded_arrivals(stays, *, using='default'):
    subjects = {stay.pk: stay.resident_id for stay in stays if stay}
    if not subjects:
        return {}
    events = SettlementPlacementEvent.objects.using(using).filter(
        event_type=SettlementPlacementEvent.EventType.CONFIRMED,
        resident_id__in=set(subjects.values()), payload__watch_action='site_arrival',
        payload__occupancy_id__in=list(subjects),
    ).order_by('-pk').values_list('resident_id', 'payload')
    arrivals = {}
    for resident_id, payload in events:
        key = payload['occupancy_id']
        if key not in arrivals and subjects.get(key) == resident_id:
            arrivals[key] = datetime.fromisoformat(payload['arrived_at'])
    return arrivals


def record_arrival(stay, when, *, actor, using, previous=None):
    payload = {'watch_action': 'site_arrival', 'occupancy_id': stay.pk, 'arrived_at': when.isoformat()}
    if previous:
        payload['previous_occupancy_id'] = previous.pk
    SettlementPlacementEvent.objects.using(using).create(
        event_type=SettlementPlacementEvent.EventType.CONFIRMED,
        resident_id=stay.resident_id, physical_bed_id=stay.physical_bed_id, actor_access=actor,
        reason='Заезд на вахту' if not previous else 'Сохранён заезд на вахту при переселении',
        payload=payload,
    )


def carry_arrival(previous, replacement, *, actor, using):
    # Only a separately confirmed site arrival is portable. A bed start alone
    # must not turn into a second arrival event on a normal Excel relocation.
    when = recorded_arrivals([previous], using=using).get(previous.pk)
    if when and previous.resident_id == replacement.resident_id:
        record_arrival(replacement, when, actor=actor, using=using, previous=previous)


_HANDOVER = 'settlement.resident.bed-handover'


def _local(instant):
    return business_localtime(instant).strftime('%d.%m.%Y %H:%M')


def _overlap_label(row):
    bed = row.physical_bed
    address = f'КИС-{bed.room.dormitory.number} · {bed.room.number}{bed.get_block_display()}-{bed.position}'
    start, end = occupancy_interval(row)
    span = f'с {_local(start)}' + (f' до {_local(end)}' if end else ', выезд не указан')
    return f'{row.resident.display_name} · {address} · {span}'


def _token_state(previous, current, actor, version, arrival, end):
    return {
        'actor': actor.pk, 'bed': current.physical_bed_id,
        'current': current.pk, 'resident': current.resident_id, 'version': version,
        'arrival': arrival.isoformat(), 'end': end.isoformat() if end else None,
        'previous': previous.pk, 'previous_resident': previous.resident_id,
        'previous_start': previous.starts_at.isoformat(),
        'planned_end': previous.ends_at.isoformat() if previous.ends_at else None,
        'departure_at': previous.terminated_at.isoformat() if previous.terminated_at else None,
    }


def handover_event(current, *, using='default'):
    return SettlementPlacementEvent.objects.using(using).filter(
        event_type=SettlementPlacementEvent.EventType.CONFIRMED, physical_bed_id=current.physical_bed_id,
        payload__watch_action='bed_handover', payload__next_occupancy_id=current.pk,
    ).order_by('-pk').values_list('payload', flat=True).first()


def handover_summary(current):
    """Keep the former occupant's recorded departure visible after the handover."""
    event = handover_event(current)
    if not event:
        return None
    return {
        'at': _local(datetime.fromisoformat(event['handed_over_at'])),
        'departure': _local(datetime.fromisoformat(event['departure_at'])) if event.get('departure_at') else '',
        'bus': _local(datetime.fromisoformat(event['bus_at'])) if event.get('bus_at') else '',
    }


def _can_hand_over(previous, current, arrival):
    # A handover can only shorten an already finished bed use. A live stay,
    # another booking, a move of the same person or an AUTO record is not a departure.
    finish = occupancy_interval(previous)[1]
    return (
        previous.physical_bed_id == current.physical_bed_id
        and previous.resident_id != current.resident_id
        and previous.resident.employee_id and current.resident.employee_id
        and previous.source_kind == EmployeeBedOccupancy.SourceKind.MANUAL
        and previous.assignment_type != EmployeeBedOccupancy.AssignmentType.PROPOSED
        and finish is not None and previous.starts_at < arrival < finish <= current.starts_at
    )


def resolve_stay_overlap(error, *, related, current, actor, version, arrival, end, handover, transfer, using):
    """Called under the settlement lease and locks on the bed and its stays."""
    ids = {item.params['conflicting_occupancy_id'] for item in error.error_list}
    rows = [row for row in related if row.pk in ids]
    details = {'rows': [_overlap_label(row) for row in rows]}
    if len(rows) == 1 and _can_hand_over(rows[0], current, arrival):
        previous = rows[0]
        finish = occupancy_interval(previous)[1]
        state = _token_state(previous, current, actor, version, arrival, end)
        offer = handover_offer(previous, arrival, finish, using=using)
        if offer.get('protected'):
            reason = 'Есть продление или решение на проверке. Сначала сверьте продлёнщиков.'
            problem = ValidationError(reason, code='settlement.bed.interval_overlap')
            problem.stay_conflict = details
            raise problem from error
        state['offer'] = offer
        release = datetime.fromisoformat(offer['release']).replace(tzinfo=BUSINESS_TIME_ZONE) if offer else arrival
        bus = datetime.fromisoformat(offer['bus']).replace(tzinfo=BUSINESS_TIME_ZONE) if offer else None
        earliest = min(arrival, release)
        # An absent roster is not evidence of a particular shift. Leave the input
        # empty, but let the clerk confirm the morning handover before a late bus.
        day = business_localtime(arrival).date()
        if not offer and day.day == 14 and business_localtime(finish).date() == day:
            morning = calendar(day)['day'][1]
            if previous.starts_at < morning < arrival:
                earliest = morning
        state['earliest'] = stamp(earliest)
        if handover:
            try:
                token = signing.loads(handover['token'], salt=_HANDOVER, max_age=1800)
            except signing.BadSignature:
                token = None
            if token != state:
                raise ValidationError('Данные передачи изменились. Откройте карточку заново.',
                                      code='settlement.manual.occupancy_stale')
            if transfer < earliest or transfer <= previous.starts_at or transfer > finish:
                raise ValidationError('Проверьте время освобождения койки в указанном интервале.')
            # Only the physical bed interval changes. Keep the original departure
            # separately and never end the previous employee's work shift early.
            if transfer < finish:
                previous.terminated_at = transfer
                previous.save(using=using, update_fields=['terminated_at'])
            SettlementPlacementEvent.objects.using(using).create(
                event_type=SettlementPlacementEvent.EventType.CONFIRMED,
                resident_id=previous.resident_id, physical_bed_id=previous.physical_bed_id,
                actor_access=actor, reason='Передача койки до выезда с вахты',
                payload={'watch_action': 'bed_handover', 'occupancy_id': previous.pk,
                         'next_occupancy_id': current.pk, 'handed_over_at': transfer.isoformat(),
                         'departure_at': state['departure_at'], 'planned_end': state['planned_end'],
                         'bus_at': bus.isoformat() if bus else None, 'shift': offer.get('shift'),
                         'released_before_arrival': transfer < arrival},
            )
            # A day worker can leave the bed at 06:00, hours before the next arrival.
            return max(transfer, arrival)
        details.update({
            'token': signing.dumps(state, salt=_HANDOVER),
            'min': stamp(earliest), 'max': stamp(finish),
            'range': f'С {_local(earliest)} до {_local(finish)} по Владивостоку',
            'offer': offer, 'choices': handover_choices(previous, earliest, finish, offer),
            'planned_only': previous.terminated_at is None,
        })
        message = ('Перевахтовка. Подтвердите время освобождения койки.' if offer
                   else 'Для этого заезда укажите точное время передачи койки.')
    elif any(row.starts_at > current.starts_at for row in rows):
        message = 'На этот срок уже есть размещение. Проверьте плановый выезд и даты следующего заселения.'
    elif any(row.resident_id == current.resident_id for row in rows):
        message = 'У жильца уже есть размещение в это время. Проверьте дату заезда и историю переселений.'
    else:
        message = 'Проверьте время заезда и предыдущие размещения на этой койке. Автоматически менять их нельзя.'
    problem = ValidationError(message, code=error.error_list[0].code)
    problem.stay_conflict = details
    raise problem from error
