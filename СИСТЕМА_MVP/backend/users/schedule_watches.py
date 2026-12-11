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

    names = dict(SCHEDULE_DESIGNATIONS)
    sizes = {code: len(brigades) for code, brigades in SEAT_BY_BRIGADE.items()}
    for code, name, size in WorkSchedule.objects.values_list('code', 'name', 'brigade_count'):
        names[code], sizes[code] = name, size
    lookup = {}
    for code, name in names.items():
        labels = [name]
        if code in SCHEDULE_DESIGNATIONS:
            title = SCHEDULE_DESIGNATIONS[code]
            labels.extend((title, title.removeprefix('График ')))
        for label in labels:
            key = _schedule_key(label)
            if key in lookup and lookup[key] != code:
                lookup[key] = None
            else:
                lookup[key] = code
    return lookup, names, sizes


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
    if not rotations:
        return {}
    catalogue, labels, sizes = _legacy_schedule_names()
    profiles = {}
    for pk, rotation in rotations.items():
        text = rotation.strip()
        match = _LEGACY_PROFILE.fullmatch(text)
        title = match[1] if match else text
        code = _legacy_schedule_code(title, catalogue)
        if code:
            brigade = match[2] if match else ''
            if not brigade or int(brigade) <= sizes[code]:
                profiles[pk] = (code, labels[code], brigade)
            continue
        if match and (_schedule_key(title) in catalogue or legacy_brigade_code(title)):
            continue
        if not re.search(r'график|№\s*\d{2}|\b(?:11|12)\s*/', text, re.I):
            # Existing brigade-only descriptions carry numeric deputy scope.
            profiles[pk] = ('', '', legacy_brigade_code(text))
    return profiles


def legacy_card_profiles(employees):
    cards = {person.pk: person for person in employees if not person.work_schedule_id and person.rotation}
    parsed = legacy_watch_profiles({pk: person.rotation for pk, person in cards.items()})
    result = {}
    for pk, (code, name, brigade) in parsed.items():
        recorded = cards[pk].brigade_number
        if recorded and (not code or (brigade and brigade != str(recorded))):
            continue
        result[pk] = (code, name, str(recorded) if recorded else brigade)
    return result


def legacy_employee_watch_labels(employees, rules):
    from .watch_rules import watch_seat_for

    return {pk: WATCH_LABELS[seat] for pk, (code, _, brigade) in legacy_card_profiles(employees).items()
            if (seat := watch_seat_for(rules, code, brigade))}


def belongs_to_deputy_watch(profile, scope):
    from .deputy_seats import seat_scope

    return bool(profile and profile.watch_seat and seat_scope(profile.watch_seat) == tuple(scope))
