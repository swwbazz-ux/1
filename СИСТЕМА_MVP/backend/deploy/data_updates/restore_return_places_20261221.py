"""Restore only the two verified places in the existing January return plan."""

import argparse
import json
import os
from datetime import date
from pathlib import Path
import sys


EXPECTED = 'c60ce25d815db9cd10e7701111477bcb9b3c736881ae156566e5b34d892455f9'
RESTORED = '3b7d3b9b93d571aef3eb034586b2a42ac5452258329c5e1b383836ad48df6c78'
PLACES = {'KIS5-F1-R17-A3': 553, 'KIS5-F2-R36-ITR2': 514}


def restore(*, apply):
    from django.db import transaction
    from settlement.housing_preparation import _return_beds
    from settlement.models import HousingPreparation
    from settlement.preparation_import import preparation_import_storage
    from settlement.preparation_people import preparation_employee_profiles

    with transaction.atomic():
        boards = HousingPreparation.objects
        if apply:
            boards = boards.select_for_update()
        active = boards.get(pk=1, state='active', incoming_watch_seat='b', outgoing_watch_seat='a',
                            arrival_from=date(2026, 12, 13), arrival_until=date(2026, 12, 14))
        draft = boards.get(pk=2, state='draft', incoming_watch_seat='a', outgoing_watch_seat='b',
                           arrival_from=date(2027, 1, 14), arrival_until=date(2027, 2, 14))
        if draft.revision == 3 and draft.beds_fingerprint == RESTORED:
            return {'already_restored': True, 'changed': 0}
        if (draft.revision != 2 or draft.beds_fingerprint != EXPECTED or draft.arrival_decisions
                or preparation_import_storage(draft).load()):
            raise ValueError('The return plan changed after review.')
        if set(PLACES).intersection(draft.beds) or set(PLACES.values()).intersection(
            seat.get('employee') for seat in draft.beds.values()
        ):
            raise ValueError('A bed or employee is already assigned.')
        profiles = preparation_employee_profiles(draft, list(PLACES.values()))
        history = _return_beds(active)
        for code, employee in PLACES.items():
            if profiles.get(employee, {}).get('watch_matches') is not True:
                raise ValueError('The employee no longer belongs to the returning watch.')
            seat = {'employee': employee, 'shift': '', 'carried': True}
            if history.get(code) != seat:
                raise ValueError('The previous place could not be confirmed.')
            draft.beds[code] = seat
        if draft.beds_fingerprint != RESTORED:
            raise ValueError('Unexpected return plan result.')
        if apply:
            draft.revision += 1
            draft.save(update_fields=['beds', 'revision'])
            draft.refresh_from_db()
            if draft.revision != 3 or draft.beds_fingerprint != RESTORED:
                raise ValueError('Saved plan verification failed.')
        return {'changed': len(PLACES) if apply else 0, 'planned': len(PLACES), 'result_count': len(draft.beds)}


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
    print(json.dumps({'mode': 'apply' if args.apply else 'dry_run', **restore(apply=args.apply)}, sort_keys=True))


if __name__ == '__main__':
    main()
