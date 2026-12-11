from datetime import date
from urllib.parse import urlencode

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.http import HttpResponseForbidden
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from .deputy_seats import seat_holder, seat_label
from .schedule_watches import SCHEDULE_DESIGNATIONS, WATCH_LABELS
from .views import require_admin_access
from .watch_rules import save_watch_rules, watch_rule_editor


def _watch_choice_label(watch, person):
    name_parts = person.full_name.split(maxsplit=1) if person else []
    if not name_parts:
        return f'{watch} · вакансия'
    surname = name_parts[0]
    # Use the genitive for common surname endings and preserve other names as entered.
    if surname.isalpha():
        for ending, replacement in (
            ('ова', 'овой'), ('ева', 'евой'), ('ина', 'иной'), ('ына', 'ыной'),
            ('ов', 'ова'), ('ев', 'ева'), ('ин', 'ина'), ('ын', 'ына'),
            ('ский', 'ского'), ('цкий', 'цкого'), ('ская', 'ской'), ('цкая', 'цкой'),
        ):
            if surname.casefold().endswith(ending):
                number = watch.removeprefix('Вахта ')
                return f'Вахта {surname[:-len(ending)]}{replacement} · {number}'
    return f'{watch} · {surname}'


def _watch_choices():
    choices = {}
    for code, watch in WATCH_LABELS.items():
        person = seat_holder(code)
        choices[code] = {
            'watch': watch,
            'position': seat_label(code),
            'person': person,
            'choice_label': _watch_choice_label(watch, person),
        }
    return choices


def _schedule_rows(editor, labels):
    rows = []
    for schedule in editor['schedules']:
        code = schedule['code']
        values = editor['rules'].get(code, {})
        whole = values.get(0, '')
        brigades = []
        for number in range(1, schedule['brigade_count'] + 1):
            seat = values.get(number, '')
            brigades.append({'number': number, 'value': seat or whole,
                             'label': labels.get(seat, 'Без привязки')})
        rows.append({**schedule, 'title': SCHEDULE_DESIGNATIONS.get(code, schedule['name']),
                     'mode': whole or ('split' if any(values.values()) else 'unset'),
                     'whole_label': labels.get(whole), 'brigades': brigades})
    order = {code: index for index, code in enumerate(SCHEDULE_DESIGNATIONS)}
    return sorted(rows, key=lambda row: (order.get(row['code'], len(order)), row['name'].casefold()))


def _changed_cells(data, schedule, values):
    mode = data.get('mode')
    if mode in WATCH_LABELS:
        return {0: mode}
    if mode == 'unset':
        return None
    if mode != 'split' or not schedule['brigade_count']:
        raise ValidationError('Выберите способ назначения графика.')
    changes = {0: ''}
    for number in range(1, schedule['brigade_count'] + 1):
        field = f'brigade_{number}'
        if field not in data:
            raise ValidationError(f'Проверьте назначение бригады №{number}.')
        seat = data[field]
        if seat and seat not in WATCH_LABELS:
            raise ValidationError(f'Выберите вахту для бригады №{number}.')
        if seat != values.get(number, ''):
            changes[number] = seat
    return changes


@require_http_methods(['GET', 'POST'])
def system_admin_watch_rules_view(request):
    access = require_admin_access(request)
    if not access:
        return HttpResponseForbidden('Настройка графиков доступна системному администратору.')
    today = timezone.localdate()
    posted = request.method == 'POST'
    raw_day = (request.POST if posted else request.GET).get('date', '' if posted else today.isoformat())
    error = ''
    status = 200
    try:
        day = date.fromisoformat(raw_day)
    except ValueError:
        day = today
        error = 'Выберите дату в календаре.'
        status = 400
    editor = watch_rule_editor(day)
    code = request.POST.get('schedule', '')
    if posted and not error:
        try:
            if day < today:
                raise ValidationError('Правила за прошедшую дату доступны для просмотра.')
            schedule = next((item for item in editor['schedules'] if item['code'] == code), None)
            if schedule is None:
                raise ValidationError('График больше не доступен для настройки.')
            if request.POST.get('revision') != editor['revision']:
                raise ValidationError('Правила уже изменились. Проверьте обновлённое назначение.', code='stale_watch_rules')
            changes = _changed_cells(request.POST, schedule, editor['rules'].get(code, {}))
            saved = save_watch_rules(effective_from=day, changes={code: changes},
                                     expected_revision=editor['revision'], actor_access_id=access.pk)
        except ValidationError as failure:
            error = ' '.join(failure.messages)
            status = 409 if getattr(failure, 'code', '') == 'stale_watch_rules' else 400
            editor = watch_rule_editor(day)
        else:
            title = SCHEDULE_DESIGNATIONS.get(code, schedule['name'])
            notice = (f'{title} — назначение сохранено с {day:%d.%m.%Y}.' if saved else
                      f'{title} — действующее назначение уже совпадает с выбранным.')
            messages.success(request, notice)
            return redirect(reverse('system_admin_watch_rules') + '?' + urlencode({'date': day.isoformat()}) + '#rule-' + code)
    choices = _watch_choices()
    labels = {code: seat['choice_label'] for code, seat in choices.items()}
    return render(request, 'users/system_admin_watch_rules.html', {
        'access': access, 'day': day, 'editor': editor, 'schedule_rows': _schedule_rows(editor, labels), 'seats': choices.values(),
        'watch_choices': labels.items(), 'can_edit': day >= today and raw_day == day.isoformat(),
        'form_error': error, 'open_code': code,
    }, status=status)
