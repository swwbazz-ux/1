"""Cross-check a single watch against live stays. A missing assignment never proves departure."""
from hashlib import sha256
import json

from django.core.exceptions import ValidationError
from django.db.models import Q

from core.production_time import business_localtime, production_work_date
from rotations.services import approved_watch_extensions_on
from users.models import Employee

from .turnover_waves import wave_options, selected_waves
from .turnover_extensions import protected_employee_ids
from .bed_availability import planned_blocked_bed_ids
from .models import EmployeeBedOccupancy, HousingPreparation, PhysicalBed, PhysicalRoom, SettlementPlacementEvent
from .preparation_extensions import preparation_extension_review, preparation_extension_storage
from .services import effective_occupancy_at_q, release_resident_from_bed


def protected_extensions(board, moment, employees):
    """Protect both extension sources, including unresolved decisions with a known identity."""
    today = production_work_date(moment)
    relevant = {today}
    if board.arrival_until > today:
        relevant.add(board.arrival_until)
    protected = set()
    for day in relevant:
        protected.update(approved_watch_extensions_on(day, employee_ids=employees))
    review = preparation_extension_review(board, preparation_extension_storage(board).load(), None)
    if review:
        for row in review['rows']:
            if row['status'] in ('removed', 'ignored', 'off_watch', 'declined'):
                continue
            if row['person'] and (not row['ends_on'] or row['ends_on'] >= today):
                protected.add(row['person']['id'])
    return protected


def _place(bed):
    return f'КИС-{bed.room.dormitory.number} · {bed.room.number}{bed.get_block_display()}-{bed.position}'


def _name(employee):
    if not employee:
        return ''
    return employee.full_name + (f' · № {employee.personnel_number}' if employee.personnel_number else '')


def managed_departures(previous, board, extensions):
    """Same identity and place checks for the preview and the confirmed group departure."""
    if not previous:
        return {}
    protected = {s.get('employee') for s in board.beds.values()} | set(extensions)
    return {s['watch_stay']: (code, s['employee']) for code, s in previous.beds.items()
            if s.get('watch_stay') and s.get('watch_managed') and s.get('employee')
            and s['employee'] not in protected}


def turnover_review(board, moment, *, lock=False):
    """Compare by employee and occupancy IDs, across both dormitories and all floors."""
    active = board.state == HousingPreparation.State.ACTIVE
    boundary = board.activated_at if active else moment
    if active and not boundary:
        raise ValidationError('Нет даты активации. Уточните действующую вахту.')
    if active:
        previous = HousingPreparation.objects.filter(
            state=HousingPreparation.State.ARCHIVED, activated_at__lt=boundary,
        ).order_by('-activated_at', '-pk').first()
    else:
        previous = HousingPreparation.objects.filter(state=HousingPreparation.State.ACTIVE).first()
    beds = PhysicalBed.objects.select_related('room__dormitory').filter(
        room__dormitory__number__in=('5', '6'), room__dormitory__kind='own',
        room__dormitory__is_active=True,
    ).order_by('pk')
    if lock:
        beds = beds.select_for_update(of=('self',))
    by_code = {bed.stable_id: bed for bed in beds}
    blocked = planned_blocked_bed_ids(bed_ids=[b.pk for b in by_code.values()], moment=moment)
    planned = {s['employee']: code for code, s in board.beds.items() if s.get('employee')}
    people = Employee.objects.in_bulk(planned.keys())
    stays = EmployeeBedOccupancy.objects.filter(
        effective_occupancy_at_q(moment),
        Q(physical_bed_id__in=[bed.pk for bed in by_code.values()]) | Q(resident__employee_id__in=planned),
    ).select_related('resident__employee', 'physical_bed__room__dormitory').order_by('pk')
    if lock:
        stays = stays.select_for_update(of=('self',))
    occupied = {stay.physical_bed.stable_id: stay for stay in stays}
    living = {s.resident.employee_id: s for s in occupied.values() if s.resident.employee_id}
    protected = protected_extensions(board, moment, set(living))
    if board.arrival_until.day == 14:
        protected.update(protected_employee_ids(set(living) | set(planned), board.arrival_until))
    waves = wave_options(board, previous, occupied, by_code, planned, people, protected, blocked, moment, lock=lock)
    paired = {row['code'] for wave in waves for row in wave['rows']}
    managed = managed_departures(previous, board, protected)
    rows, group = [], []
    for code, bed in by_code.items():
        if code in paired:
            continue
        stay = occupied.get(code)
        seat = board.beds.get(code, {})
        target = seat.get('employee')
        guest = seat.get('external_resident')
        current = stay.resident.employee_id if stay else None
        if stay and ((target and target == current) or (guest and guest == stay.resident_id)):
            continue
        if seat.get('watch_stay') or board.arrival_decisions.get(str(target), {}).get('coming', True) is not True:
            target = guest = None
        expected = people.get(target)
        other = living.get(target)
        alternate = by_code.get(planned.get(current))
        existing = bool(
            current and boundary and stay.starts_at < boundary and not stay.ends_at and not stay.terminated_at
        )
        previous_match = (existing and managed.get(stay.pk) == (code, current)
                          and stay.assignment_type == EmployeeBedOccupancy.AssignmentType.PERMANENT)
        if previous_match and not active:
            group.append({'id': stay.pk, 'address': _place(bed), 'name': _name(stay.resident.employee)})
            continue
        temporary = existing and stay.assignment_type == EmployeeBedOccupancy.AssignmentType.TEMPORARY_UNAPPROVED
        leave = (previous_match or temporary) and current not in planned and current not in protected
        # A vacancy on a draft is a normal planned arrival. On an active watch it needs a check-in.
        if not leave and not ((target or guest) and (stay or (active and target))):
            continue
        reason = ''
        if alternate:
            reason = f'По плану жилец переезжает на {_place(alternate)}. Проверьте переселение.'
        elif current in protected:
            reason = 'Есть продление или решение на проверке. Сверьте список продлёнщиков.'
        elif leave:
            reason = 'В плане и продлениях не найден. Отметьте только после фактического выезда.'
        elif stay:
            reason = 'Внешний жилец. Проверьте срок проживания.' if not current else 'Действующее проживание. Проверьте на карте.'
        if other:
            reason += f' Сотрудник по плану уже числится на {_place(other.physical_bed)}. Для переезда откройте его койку.'
        elif not stay:
            reason = 'Место свободно. Подтвердите только фактический заезд.'
        if not stay and bed.pk in blocked:
            reason = 'Койка зарезервирована или подготовлена. Проверьте её на карте.'
        if bed.room.transfer_status != PhysicalRoom.TransferStatus.TRANSFERRED:
            reason = 'Комната не передана. Проверьте жилфонд.'
            leave = False
        allow_arrival = bool(active and not stay and not other and expected and bed.pk not in blocked
                             and expected.is_active and expected.status == Employee.Status.ACTIVE
                             and bed.room.transfer_status == PhysicalRoom.TransferStatus.TRANSFERRED)
        rows.append({
            'code': code, 'address': _place(bed), 'stay': stay.pk if stay else None,
            'resident': _name(stay.resident.employee) if current else stay.resident.full_name if stay else '',
            'target': target, 'planned': _name(expected) or ('Внешний жилец' if guest else ''),
            'since': business_localtime(stay.starts_at).strftime('%d.%m.%Y') if stay else '',
            'reason': reason.strip(), 'can_leave': leave, 'can_arrive': allow_arrival,
            'managed': previous_match, 'other_code': other.physical_bed.stable_id if other else '',
            'other_address': _place(other.physical_bed) if other else '',
        })
    rows.sort(key=lambda r: (not r['can_leave'], not r['stay'], r['address']))
    signature = json.dumps([board.pk, board.state, board.revision, rows, group, waves, sorted(protected)], sort_keys=True)
    return {
        'waves': waves, 'count': len(rows) + len(paired),
        'rows': rows, 'signature': sha256(signature.encode()).hexdigest(),
        'departures': sum(r['can_leave'] for r in rows),
        'arrivals': sum(r['can_arrive'] for r in rows),
        'protected': protected, 'group': group,
        'previous': f'{previous.pk}:{previous.revision}' if group else '',
    }


def confirm_turnover(board, review, data, control):
    """Run inside the board transaction. Revalidate every choice before releasing any bed."""
    leaving = set(data.getlist('left_stay'))
    arriving = set(data.getlist('arrived_bed'))
    eligible = {str(r['stay']): r for r in review['rows'] if r['can_leave']}
    vacant = {r['code'] for r in review['rows'] if r['can_arrive']}
    if (data.get('turnover_signature') != review['signature'] or not leaving <= eligible.keys()
            or not arriving <= vacant):
        raise ValidationError('Состав жильцов, план или продления изменились. Сверьте места заново.')
    transfers = selected_waves(board, review, data)
    if (leaving or arriving or review['rows'] or review['group'] or review['waves']) and data.get('reviewed') != 'yes':
        raise ValidationError('Сверьте места и подтвердите выбранные действия.')
    if board.state == HousingPreparation.State.ACTIVE and not (leaving or arriving or transfers):
        raise ValidationError('Отметьте, кто фактически выехал или заехал.')
    for key in sorted(leaving, key=int):
        row = eligible[key]
        stay = release_resident_from_bed(
            occupancy_id=int(key), bed_stable_id=row['code'], control_context=control,
            reason=f'Подтверждён выезд при сверке расселения вахты {board.pk}',
        )
        if row['managed']:
            SettlementPlacementEvent.objects.create(
                event_type=SettlementPlacementEvent.EventType.CONFIRMED,
                resident=stay.resident, physical_bed=stay.physical_bed, actor_access_id=control.owner_access_id,
                reason='Подтверждён выезд предыдущей вахты при сверке мест',
                payload={'watch_board': board.pk, 'watch_action': 'departure', 'occupancy_id': stay.pk},
            )
    return len(leaving), arriving, transfers
