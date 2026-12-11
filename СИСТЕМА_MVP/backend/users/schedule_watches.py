"""Соответствие графиков ЗУП постоянным вахтам и обозначениям приказов."""

import re
import unicodedata

WATCH_LABELS = {'a': 'Вахта №1', 'b': 'Вахта №2'}
SCHEDULE_DESIGNATIONS = {
    'schedule_11': 'График №11',
    'schedule_11_1_2026': 'График №11/1',
    'schedule_12': 'График №12',
    'schedule_12_1_2026': 'График №12/1',
}
SEAT_BY_BRIGADE = {
    'schedule_11': {1: 'b', 2: 'a'},
    'schedule_11_1_2026': {1: 'a', 2: 'b'},
    'schedule_12': {1: 'b', 2: 'b', 3: 'a', 4: 'a'},
    'schedule_12_1_2026': {1: 'a', 2: 'a', 3: 'b', 4: 'b'},
}
WATCH_BY_BRIGADE = {
    code: {brigade: WATCH_LABELS[seat] for brigade, seat in brigades.items()}
    for code, brigades in SEAT_BY_BRIGADE.items()
}


def schedule_code_for_document(stored_code, designation):
    """Recognize the two legacy ID/document pairs on immutable calendar records."""
    if not isinstance(designation, str) or stored_code not in SCHEDULE_DESIGNATIONS:
        return None

    def normalized(text):
        compact = ' '.join(unicodedata.normalize('NFC', text).casefold().split())
        return re.sub(r'\s*([№/])\s*', r'\1', compact)

    document = normalized(designation)
    for code in (stored_code, f'{stored_code}_1_2026'):
        if code in SCHEDULE_DESIGNATIONS and normalized(SCHEDULE_DESIGNATIONS[code]) == document:
            return code
    return None


def deputy_brigade_numbers(scope, schedule_code):
    """Translate a deputy's historical scope to brigade numbers on one schedule."""
    watch = {('1', '2'): 'a', ('3', '4'): 'b'}.get(tuple(scope))
    mapping = SEAT_BY_BRIGADE.get(schedule_code)
    if watch is None or mapping is None:
        return tuple(scope)
    return tuple(str(number) for number, name in mapping.items() if name == watch)


def legacy_brigade_code(rotation):
    rotation = (rotation or '').strip().casefold()
    if not rotation:
        return ''
    compact = re.sub(r'\s+', ' ', rotation.replace('№', ' ')).strip(' .,-')
    aliases = {
        '1': '1',
        '1-я': '1',
        '1 я': '1',
        'первая': '1',
        'первая бригада': '1',
        'бригада 1': '1',
        '1 бригада': '1',
        'вахта 1': '1',
        '1 вахта': '1',
        '2': '2',
        '2-я': '2',
        '2 я': '2',
        'вторая': '2',
        'вторая бригада': '2',
        'бригада 2': '2',
        '2 бригада': '2',
        'вахта 2': '2',
        '2 вахта': '2',
        '3': '3',
        '3-я': '3',
        '3 я': '3',
        'третья': '3',
        'третья бригада': '3',
        'бригада 3': '3',
        '3 бригада': '3',
        'вахта 3': '3',
        '3 вахта': '3',
        '4': '4',
        '4-я': '4',
        '4 я': '4',
        'четвертая': '4',
        'четвёртая': '4',
        'четвертая бригада': '4',
        'четвёртая бригада': '4',
        'бригада 4': '4',
        '4 бригада': '4',
        'вахта 4': '4',
        '4 вахта': '4',
    }
    if compact in aliases:
        return aliases[compact]
    brigade_match = re.search(
        r'(?:бригада|вахта)\s*[-:]?\s*([1-4])(?:-?я)?(?=$|[\s,;.(])',
        compact,
    ) or re.search(
        r'^([1-4])(?:-?я)?\s*(?:бригада|вахта)(?=$|[\s,;.(])',
        compact,
    )
    return brigade_match.group(1) if brigade_match else ''


def _schedule_key(text):
    return re.sub(r'\s*([№/])\s*', r'\1', ' '.join(text.casefold().split()))


def _legacy_schedule_names():
    from .models import WorkSchedule

    names = {code: title for code, title in SCHEDULE_DESIGNATIONS.items()}
    names.update(WorkSchedule.objects.filter(code__in=names).values_list('code', 'name'))
    lookup = {}
    for code, name in names.items():
        for label in (name, SCHEDULE_DESIGNATIONS[code], SCHEDULE_DESIGNATIONS[code].removeprefix('График ')):
            key = _schedule_key(label)
            if key in lookup and lookup[key] != code:
                lookup[key] = None
            else:
                lookup[key] = code
    return lookup, names


_LEGACY_PROFILE = re.compile(r'(.+?)[\s,;]+(?:бригада|бр\.?|б)\s*№?\s*([1-4])\s*\.?', re.I)


# 1C exports predate the separate /1 schedule entries. Only accept the known shift
# and crew counts for each number, with ordinary duration or changeover annotations.
_LEGACY_LONG_NAME = re.compile(
    r'график(?: сменности)?№(11|12)(/1)?\s*\(([12])(?:-?х)?\s+сменный,\s*([24])(?:-?х)?\s+бригадный\)'
    r'(?:\s*\((?:перевахтовка|(?:вахта\s+)?\d+\s+дней(?:,\s*\d+\s+ночей)?)\))*',
)


def _legacy_schedule_code(title, catalogue):
    key = _schedule_key(title)
    match = _LEGACY_LONG_NAME.fullmatch(key)
    if not match:
        short = re.fullmatch(r'график№(11|12)/1\s*\(перевахтовка\)', key)
        if short:
            code = f'schedule_{short[1]}_1_2026'
            return code if catalogue.get(key, code) == code else None
        return catalogue.get(key)
    if (match[3], match[4]) != {'11': ('1', '2'), '12': ('2', '4')}[match[1]]:
        return None
    code = f'schedule_{match[1]}' + ('_1_2026' if match[2] else '')
    return code if catalogue.get(key, code) == code else None


def legacy_watch_profiles(rotations):
    """Classify 1C text for display and deputy scope, without inventing a schedule FK."""
    catalogue = None
    profiles = {}
    for pk, rotation in rotations.items():
        text = rotation.strip()
        match = _LEGACY_PROFILE.fullmatch(text)
        if match:
            if catalogue is None:
                catalogue, labels = _legacy_schedule_names()
            code = _legacy_schedule_code(match[1], catalogue)
            if code:
                if int(match[2]) in WATCH_BY_BRIGADE[code]:
                    profiles[pk] = (code, labels[code], match[2])
                continue
            if _schedule_key(match[1]) in catalogue or legacy_brigade_code(match[1]):
                continue
        if not re.search(r'график|№\s*\d{2}|\b(?:11|12)\s*/', text, re.I):
            # Existing brigade-only descriptions carry numeric deputy scope.
            profiles[pk] = ('', '', legacy_brigade_code(text))
    return profiles


def legacy_employee_watch_labels(employees):
    rotations = {person.pk: person.rotation for person in employees
                 if not person.work_schedule_id and not person.brigade_number and person.rotation}
    return {pk: WATCH_BY_BRIGADE[code][int(brigade)] for pk, (code, _, brigade)
            in legacy_watch_profiles(rotations).items() if code}


def belongs_to_deputy_watch(profile, scope):
    if not profile or profile.schedule_code not in SEAT_BY_BRIGADE:
        return False
    return profile.brigade_code in deputy_brigade_numbers(scope, profile.schedule_code)
