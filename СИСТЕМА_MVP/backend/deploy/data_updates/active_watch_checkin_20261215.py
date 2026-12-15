"""One-off recovery of missing check-ins on the already activated December watch.

Only active Excel rows confirmed by the operator are in scope. No transfers,
departures or assignment edits. Never log names, IDs, room numbers or addresses.
"""
import argparse
from collections import Counter
from copy import copy, deepcopy
from datetime import date, datetime, time
import json
import os
from pathlib import Path
import sys

TODAY = date(2026, 12, 15)
ARRIVAL = (date(2026, 12, 13), date(2026, 12, 14))
EXPECTED = {'КИС-5': (136, 23, 9, 48), 'КИС-6': (87, 15, 6, 30)}
PENDING = 'Запланировано'
OCCUPIED = ('Занято', 'На продлении')


def ensure(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def get_report(board, moment):
    from openpyxl import load_workbook
    from settlement.views import _housing_rooms_with_occupancies, _attach_occupancy_view, _employee_photo_url
    from settlement.housing_preparation import preparation_context
    from settlement.current_housing_export import (
        attach_current_plan, build_current_housing_export, build_housing_list_text,
    )

    rooms = list(_housing_rooms_with_occupancies(moment))
    _attach_occupancy_view(rooms, moment)
    current = preparation_context(rooms, employee_photo_url=_employee_photo_url, export_mode='watch')['export']
    ensure(current and (current.pk, current.revision) == (board.pk, board.revision), 'watch changed')
    attach_current_plan(rooms, current)
    beds = {}
    stays = {}
    for room in rooms:
        for bed in room.beds.all():
            key = ('КИС-' + room.dormitory.number, str(room.number), f'{bed.get_block_display()}-{bed.position}')
            ensure(key not in beds and len(bed.active_occupancies) <= 1, 'ambiguous physical bed')
            beds[key] = bed.stable_id
            if bed.active_occupancies:
                stay = bed.active_occupancies[0]
                stays[bed.stable_id] = (stay.pk, stay.resident_id, stay.resident.employee_id, stay.starts_at)
    workbook = load_workbook(build_current_housing_export(rooms, moment), read_only=True, data_only=True)
    layout = {}
    summary = {}
    try:
        for sheet in workbook:
            counts = Counter()
            for row in sheet.iter_rows(min_row=3, values_only=True):
                key = (sheet.title, str(row[1]), str(row[2]))
                code = beds[key]
                state = row[3]
                ensure(code not in layout, 'duplicate export address')
                ensure((state in OCCUPIED) == (code in stays) == bool(row[7]), 'inconsistent stay')
                layout[code] = (state, row[4])
                counts[state] += 1
            summary[sheet.title] = (counts[PENDING], sum(counts[s] for s in OCCUPIED),
                                    counts['Свободно'], counts['Недоступно'])
    finally:
        workbook.close()
    ensure(len(layout) == len(beds), 'missing beds')
    text = build_housing_list_text(rooms)
    max_rows = sum(line.startswith(('А-', 'Б-', 'ИТР-')) for line in text.splitlines())
    ensure(max_rows == len(stays), 'actual export count')
    return layout, stays, summary, max_rows


def info(summary, max_rows):
    return {'buildings': {k[-1]: dict(zip(('planned', 'occupied', 'free', 'unavailable'), counts))
                          for k, counts in summary.items() if k in EXPECTED},
            'max_rows': max_rows}


def reason_group(message):
    reason = message.partition(' — ')[2].casefold()
    for part, group in (('пол', 'room_policy'), ('мужчин', 'room_policy'), ('женщин', 'room_policy'),
                        ('выезд', 'departed'), ('зарезервировано', 'unavailable'), ('подготовлена', 'on_hold'),
                        ('занято', 'occupied'), ('другое место', 'placed')):
        if part in reason:
            return group
    return 'validation'


def run(apply):
    from django.db import connection, transaction
    from django.utils import timezone
    from core.production_time import business_localtime
    from settlement.models import HousingPreparation, SettlementPlacementEvent
    from settlement.watch_activation import check_in_watch, _identity

    with transaction.atomic():
        if connection.vendor == 'postgresql' and not apply:
            with connection.cursor() as cursor:
                cursor.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
        active = HousingPreparation.objects.filter(state=HousingPreparation.State.ACTIVE)
        if apply:
            active = active.select_for_update()
        board = active.get()
        moment = timezone.now()
        ensure(business_localtime(moment).date() == TODAY, 'outside authorization date')
        ensure(board.activated_at and board.activated_by_id and board.incoming_watch_seat == 'b'
               and (board.arrival_from, board.arrival_until) == ARRIVAL, 'wrong active watch')
        layout, stays, summary, max_rows = get_report(board, moment)
        result = {'before': info(summary, max_rows)}
        pending = {code for code, (state, _) in layout.items() if state == PENDING}
        if summary != EXPECTED:
            return dict(result, outcome='snapshot_changed' if pending else 'nothing_pending', created=0)
        # Reconstruct the actual stays at the operator's export time from history.
        from settlement.models import EmployeeBedOccupancy
        from settlement.services import effective_occupancy_at_q
        anchor = datetime.combine(TODAY, time(11, 5, 48), tzinfo=business_localtime(moment).tzinfo)
        baseline = set(EmployeeBedOccupancy.objects.filter(effective_occupancy_at_q(anchor)).values_list(
            'physical_bed__stable_id', 'pk', 'resident_id', 'resident__employee_id', 'starts_at'))
        if not board.activated_at <= anchor <= moment or baseline != {(key, *row) for key, row in stays.items()}:
            return dict(result, outcome='stays_changed', created=0)
        ensure(len(pending) == sum(row[0] for row in EXPECTED.values()), 'count mismatch')
        ensure(pending <= board.beds.keys() and pending.isdisjoint(stays), 'unmatched address')
        repetitions = Counter(_identity(seat) for seat in board.beds.values())
        scope = {}
        for code, seat in board.beds.items():
            if code not in pending:
                continue
            identity = _identity(seat)
            if identity[1] and repetitions[identity] == 1 and not seat.get('watch_stay'):
                scope[code] = deepcopy(seat)
        result['ambiguous'] = len(pending) - len(scope)
        if not apply:
            return dict(result, outcome='verified', candidates=len(scope))

        # Use the access that approved this activation and the original placement
        # service. Restrict its input to the visible, still-unoccupied rows.
        selected = copy(board)
        selected.beds = scope
        stats, problems = check_in_watch(selected, actor=board.activated_by, moment=moment, reconcile=True)
        changed = {code: seat for code, seat in scope.items() if seat.get('watch_managed') and seat.get('watch_stay')}
        ensure(not stats.get('existing') and not stats.get('departed') and
               len(changed) == stats.get('created', 0), 'unexpected operation')
        before_beds = deepcopy(board.beds)
        if changed:
            board.beds.update(changed)
            board.revision += 1
            board.save(update_fields=['beds', 'revision'])
        board.refresh_from_db()
        for code, seat in changed.items():
            previous = before_beds[code]
            ensure(seat == dict(previous, watch_stay=seat['watch_stay'], watch_managed=True), 'assignment changed')
            before_beds[code] = seat
        ensure(board.beds == before_beds, 'unrelated changes')
        after, current, counts, exported = get_report(board, timezone.now())
        ensure(stays.items() <= current.items(), 'existing stays changed')
        ensure(set(current) - stays.keys() == set(changed), 'checkin set differs')
        ensure({key for key in layout if after.get(key) != layout[key]} == set(changed), 'export changes differ')
        for code, seat in changed.items():
            pk, resident, employee, start = current[code]
            ensure(pk == seat['watch_stay'] and start == moment and
                   _identity(seat) == (('employee', employee) if employee else ('external', resident)),
                   'wrong resident or checkin time')
        events = SettlementPlacementEvent.objects.filter(
            event_type=SettlementPlacementEvent.EventType.CONFIRMED, created_at__gte=moment,
            payload__watch_action='check_in', payload__watch_board=board.pk,
        ).values_list('payload', flat=True)
        ensure({event['occupancy_id'] for event in events} == {seat['watch_stay'] for seat in changed.values()},
               'audit events mismatch')
        result.update(outcome='complete' if len(changed) == len(pending) else 'partial',
                      created=len(changed), preserved=len(stays), excluded=stats.get('excluded', 0),
                      conflicts=dict(Counter(reason_group(message) for message in problems)),
                      after=info(counts, exported), checkin=business_localtime(moment).isoformat(timespec='seconds'))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--dry-run', action='store_true')
    mode.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
    import django
    django.setup()
    result = run(args.apply)
    print('WATCH_CHECKIN ' + json.dumps(dict(result, apply=args.apply), sort_keys=True))


if __name__ == '__main__':
    main()
