import re

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from users.models import WorkSchedule
from users.schedule_watches import SCHEDULE_DESIGNATIONS, WATCH_BY_BRIGADE


SLASH_NAMES = {
    'schedule_11_1_2026': 'График №11/1 (ПЕРЕВАХТОВКА)',
    'schedule_12_1_2026': 'График сменности №12/1 (2-х сменный, 4-х бригадный)(ПЕРЕВАХТОВКА)',
}
NUMBER = re.compile(
    r'(?:№\s*|\bграфик(?:\s+(?:работы|сменности))?\s+|^\s*|(?<!\d)(?=(?:11|12)\s*/))'
    r'(11|12)(?:\s*/\s*(\d+))?(?![\d/.])', re.IGNORECASE,
)


class Command(BaseCommand):
    help = 'Проверяет четыре графика ЗУП. С --add-missing добавляет отсутствующие графики /1.'

    def add_arguments(self, parser):
        parser.add_argument('--add-missing', action='store_true')

    @transaction.atomic
    def handle(self, *args, **options):
        schedules = list(WorkSchedule.objects.order_by('pk'))
        missing = []
        for code, designation in SCHEDULE_DESIGNATIONS.items():
            wanted = NUMBER.search(designation).groups()
            matches = []
            for item in schedules:
                number = NUMBER.search(item.name)
                if item.code == code or (number and number.groups() == wanted):
                    matches.append(item)
            if not matches and code in SLASH_NAMES:
                missing.append(code)
                continue
            if len(matches) != 1:
                raise CommandError(f'{designation}: требуется сверка справочника (найдено {len(matches)}).')
            item = matches[0]
            number = NUMBER.search(item.name)
            if (item.code != code or not number or number.groups() != wanted or not item.is_active
                    or item.brigade_count != len(WATCH_BY_BRIGADE[code])):
                raise CommandError(f'{designation}: проверьте код, название, число бригад и активность записи.')
        if missing and not options['add_missing']:
            raise CommandError('В справочнике отсутствуют: ' + ', '.join(SCHEDULE_DESIGNATIONS[c] for c in missing))
        for code in missing:
            record, _ = WorkSchedule.objects.get_or_create(
                code=code, defaults={'name': SLASH_NAMES[code], 'brigade_count': len(WATCH_BY_BRIGADE[code])},
            )
            if (record.name, record.brigade_count, record.is_active) != (SLASH_NAMES[code], len(WATCH_BY_BRIGADE[code]), True):
                raise CommandError('Справочник изменился во время проверки. Повторите сверку.')
        self.stdout.write(self.style.SUCCESS('Сверены графики №11, №11/1, №12, №12/1.'))
