"""Соответствие графиков ЗУП именным вахтам и обозначениям приказов."""

import re
import unicodedata

ARBUZOV = 'Вахта Арбузова'
KOSAREV = 'Вахта Косарева'
SCHEDULE_DESIGNATIONS = {
    'schedule_11': 'График №11',
    'schedule_11_1_2026': 'График №11/1',
    'schedule_12': 'График №12',
    'schedule_12_1_2026': 'График №12/1',
}
WATCH_BY_BRIGADE = {
    'schedule_11': {1: KOSAREV, 2: ARBUZOV},
    'schedule_11_1_2026': {1: ARBUZOV, 2: KOSAREV},
    'schedule_12': {1: KOSAREV, 2: KOSAREV, 3: ARBUZOV, 4: ARBUZOV},
    'schedule_12_1_2026': {1: ARBUZOV, 2: ARBUZOV, 3: KOSAREV, 4: KOSAREV},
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
    watch = {('1', '2'): ARBUZOV, ('3', '4'): KOSAREV}.get(tuple(scope))
    mapping = WATCH_BY_BRIGADE.get(schedule_code)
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


def belongs_to_deputy_watch(profile, scope):
    if not profile or (profile.schedule_code and profile.schedule_code not in WATCH_BY_BRIGADE):
        return False
    return profile.brigade_code in deputy_brigade_numbers(scope, profile.schedule_code)
