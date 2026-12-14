"""КИС-5, комната № 19. Исправление этажа без изменения расселения."""

import argparse
import json
import os
from pathlib import Path
import sys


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
    from settlement.fund import correct_kis5_room19_floor

    result = correct_kis5_room19_floor(apply=args.apply)
    print(json.dumps({'mode': 'apply' if args.apply else 'dry_run', **result}, sort_keys=True))


if __name__ == '__main__':
    main()
