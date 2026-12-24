import re

from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.http import HttpResponseForbidden, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST
from django.views.decorators.vary import vary_on_headers

from rotations.employee_watch_profile_changes import watch_profiles_on_date
from settlement.models import EmployeeBedOccupancy, HousingPreparation
from settlement.services import effective_occupancy_at_q, unsettled_current_roster_employees
from shifts.watch_shift_changes import watch_shifts_on
from users.models import Employee

from .crew_off_equipment_transfer import transfer_off_equipment
from .crew_search import _placement_roles, free_candidate_roles
from users.deputy_seats import seat_scope

from .crew_permissions import PlacementWatches, READ_ONLY_MESSAGE, require_current_crew
from .deputy_views import (
    deputy_seat_transaction,
    _crew_category_navigation, _deputy_brigades, _deputy_extensions, _in_deputy_roster, _json_payload, _validation_response,
    build_crew_plan_payload, deputy_access_from_request,
)
from .housing_crew import get_housing_workspace, housing_roster_with_extensions, housing_crew_shifts, housing_crew_url
from .models import OffEquipmentStatus, WorkShiftType
from .off_equipment import booked_on_equipment_ids, off_equipment_on, off_equipment_workers, publish_off_equipment
from .reserve import change_reserve, export_board, reserve_board, visible_reserve_ids
from .services import production_work_date


class OffEquipmentForm(forms.Form):
    employee_id = forms.IntegerField(min_value=1)
    work_date = forms.DateField()
    status = forms.ChoiceField(choices=OffEquipmentStatus.choices)
    shift_type = forms.ChoiceField(required=False, choices=WorkShiftType.choices)
    location = forms.CharField(required=False, max_length=180)
    expected_version = forms.CharField(required=False, max_length=40)

    def clean(self):
        data = super().clean()
        status = data.get('status')
        if status in (OffEquipmentStatus.CLEARED, OffEquipmentStatus.RESERVE):
            data.update(shift_type='', location='')
        if status == OffEquipmentStatus.OTHER_WORK and not data.get('location'):
            self.add_error('location', 'Укажите, где и чем занят сотрудник.')
        return data


class OffEquipmentTransferForm(OffEquipmentForm):
    plan_id = forms.IntegerField(min_value=1)
    expected_plan_version = forms.IntegerField(min_value=1)
    status = forms.ChoiceField(choices=[
        (key, label) for key, label in OffEquipmentStatus.choices if key != OffEquipmentStatus.CLEARED
    ])


def _validate_worker(employee, workers, brigades, extensions, work_date):
    if (
        employee.is_protected or not workers.filter(pk=employee.pk).exists()
        or not _in_deputy_roster(employee, brigades, extensions, watch_profiles_on_date(work_date, [employee.pk]))
    ):
        raise ValidationError('Сотрудник недоступен для изменения в вашей вахте.')


def _russian_search_pattern(term, *, fold_yo=False):
    # PostgreSQL with the C locale folds only ASCII in a case-insensitive regex.
    parts = []
    for char in term:
        lower = char.lower()
        if fold_yo and lower in {'е', 'ё'}:
            parts.append('[еЕёЁ]')
        elif 'а' <= lower <= 'я' or lower == 'ё':
            parts.append(f'[{lower}{lower.upper()}]')
        else:
            parts.append(re.escape(char))
    return ''.join(parts)


def _overview_workers(workers, moment, entries, extensions, query, *, housing=None):
    if housing:
        daily_scope = ~Q(pk__in=[int(pk) for pk, item in housing.arrival_decisions.items() if item['coming'] is False])
    else:
        housed = EmployeeBedOccupancy.objects.filter(effective_occupancy_at_q(moment)).values('resident__employee_id')
        expected = unsettled_current_roster_employees(moment).values('pk')
        # Manual confirmation joins the daily list only after this watch becomes active.
        decisions = HousingPreparation.objects.filter(
            state=HousingPreparation.State.ACTIVE, arrival_from__lte=production_work_date(moment),
        ).values_list('arrival_decisions', flat=True).first() or {}
        confirmed = [int(pk) for pk, decision in decisions.items() if decision['coming']]
        daily_scope = (Q(pk__in=entries) | Q(pk__in=extensions) | Q(pk__in=housed)
                       | Q(pk__in=expected) | Q(pk__in=confirmed))
    if not query:
        return workers.filter(daily_scope)

    # Keep the daily counts visible while allowing a direct lookup outside the daily list.
    search_match = Q()
    for term in query.split():
        # Match common е/ё spellings and case in Russian names on both supported databases.
        search_match &= (Q(full_name__iregex=_russian_search_pattern(term, fold_yo=True))
                         | Q(personnel_number__iregex=_russian_search_pattern(term)))
    return workers.annotate(in_daily_scope=daily_scope, matches_search=search_match).filter(
        Q(in_daily_scope=True) | Q(matches_search=True),
    )


@never_cache
@require_POST
@deputy_seat_transaction
def deputy_off_equipment_transfer_view(request):
    access = deputy_access_from_request(request)
    if not access:
        return JsonResponse({'ok': False, 'error': 'Недостаточно прав.'}, status=403)
    try:
        require_current_crew(access.employee)
        payload = _json_payload(request)
        if not isinstance(payload, dict):
            raise ValidationError('Переданы некорректные данные.')
        form = OffEquipmentTransferForm(payload)
        if not form.is_valid():
            raise ValidationError(next(iter(form.errors.values()))[0])
        data = form.cleaned_data
        data.pop('expected_version')
        date = data['work_date']
        employee_id = data['employee_id']
        brigades = _deputy_brigades(access.employee)
        extensions = _deputy_extensions(access.employee, date, employee_ids=[employee_id], include_clerk=True)
        entries = off_equipment_on(date, employee_ids=[employee_id]).values('employee_id')
        def validate_worker(employee, belongs_to_crew):
            # Older cards can still be present in the actual crew through a
            # legacy assignment even before their кадровая должность is filled.
            workers = off_equipment_workers(date, entries, assigned_employee_id=employee.pk if belongs_to_crew else None)
            _validate_worker(employee, workers, brigades, extensions, date)

        plan = transfer_off_equipment(**data, actor_access=access, validate_employee=validate_worker)
    except ValidationError as error:
        return _validation_response(error)
    return JsonResponse({'ok': True, 'payload': build_crew_plan_payload(plan, deputy=access.employee)})


@never_cache
@vary_on_headers('X-Duty-Overview')
@require_http_methods(['GET', 'POST'])
@deputy_seat_transaction
def deputy_off_equipment_view(request):
    access = deputy_access_from_request(request)
    if not access:
        return redirect('role_home')
    moment = timezone.now()
    work_date = production_work_date(moment)
    housing = get_housing_workspace(access, request.GET['housing']) if 'housing' in request.GET else None
    watches = None if housing else PlacementWatches.load(lock=request.method == 'POST')
    watch_read_only = bool(watches and not watches.can_edit_current(access.employee))
    if watch_read_only and request.method == 'POST':
        return HttpResponseForbidden(READ_ONLY_MESSAGE)
    if housing and request.method == 'POST':
        return HttpResponseForbidden('Подготовительная расстановка: просмотр состояний сотрудников.')
    show_reserve = not housing and not watch_read_only and request.GET.get('status') == OffEquipmentStatus.RESERVE
    quick_action = request.method == 'POST' and request.headers.get('X-Reserve-Action') == '1'
    seats = None
    if quick_action:
        if not show_reserve:
            return JsonResponse({'ok': False, 'error': READ_ONLY_MESSAGE}, status=403)
        try:
            seats = change_reserve(watch=watches, day=work_date, access=access, data=request.POST)
        except ValidationError as exc:
            return JsonResponse({'ok': False, 'error': exc.messages[0]}, status=409)
    if request.method == 'GET' and 'format' in request.GET:
        if not show_reserve:
            return HttpResponseForbidden(READ_ONLY_MESSAGE)
        return export_board(reserve_board(watches, work_date, access, for_export=True), work_date,
                            request.GET['format'], request.GET.get('version'))
    if housing:
        work_date = housing.arrival_from
        status_date = max(production_work_date(moment), work_date)
        member_ids, confirmed, extensions = housing_roster_with_extensions(housing, include_declined=True)
        entries = {entry.employee_id: entry for entry in off_equipment_on(
            status_date, employee_ids=member_ids, include_reserve=False,
        )}
        workers = Employee.objects.filter(
            Employee.work_eligibility_q(work_date), pk__in=member_ids, is_active=True, status=Employee.Status.ACTIVE,
        )
        brigades = seat_scope(housing.incoming_watch_seat)
    else:
        brigades = _deputy_brigades(access.employee)
        extensions = _deputy_extensions(access.employee, work_date, include_clerk=True)
        entries = {entry.employee_id: entry for entry in off_equipment_on(work_date)}
        reserve_ids = {pk for pk, entry in entries.items() if entry.status == OffEquipmentStatus.RESERVE}
        for pk in reserve_ids - visible_reserve_ids(watches, work_date, reserve_ids):
            del entries[pk]
        workers = off_equipment_workers(work_date, entries.keys())
    options = [(key, label) for key, label in OffEquipmentStatus.choices if key != OffEquipmentStatus.CLEARED]
    filters = [('all', 'Все'), ('review', 'Требует уточнения'), *options]
    active_filter = request.GET.get('status', 'all')
    if active_filter not in dict(filters):
        active_filter = 'all'
    query = ' '.join(request.GET.get('q', '').split())[:100]
    active_profession = request.GET.get('profession', '').strip()[:255]
    error = ''
    form = OffEquipmentForm(request.POST or None)
    if request.method == 'POST' and not quick_action:
        if form.is_valid() and form.cleaned_data['work_date'] == work_date:
            def validate_worker(employee):
                _validate_worker(employee, workers, brigades, extensions, work_date)

            try:
                publish_off_equipment(
                    **form.cleaned_data, actor=access.employee, validate_employee=validate_worker,
                )
            except (Employee.DoesNotExist, ValidationError) as exc:
                error = exc.messages[0] if isinstance(exc, ValidationError) else 'Сотрудник не найден.'
            else:
                messages.success(request, 'Статус опубликован.')
                return redirect(reverse('deputy_off_equipment') + ('?' + request.GET.urlencode() if request.GET else ''))
        else:
            error = (next(iter(form.errors.values()))[0] if form.errors
                     else 'Производственные сутки сменились. Проверьте список и повторите действие.')

    workers = _overview_workers(workers, moment, entries, extensions, query, housing=housing)
    housing_assignments = housing_crew_shifts([housing.pk]) if housing else {}
    assigned_ids = (
        {person for _, person in housing_assignments} if housing
        else booked_on_equipment_ids(work_date, include_drafts=True)
    )
    housing_shifts = {seat['employee']: seat['shift'] for seat in housing.beds.values() if seat.get('employee')} if housing else {}
    status_counts = {key: 0 for key, _ in filters if key != 'all'}
    professions = set()
    outside_count = 0
    rows = []
    workers = list(workers.select_related('personnel_position', 'base_specialization').order_by('full_name', 'pk'))
    watch_shifts = {} if housing else watch_shifts_on(
        work_date, employee_ids=[worker.pk for worker in workers if worker.pk not in assigned_ids],
    )
    profiles = watch_profiles_on_date(work_date, [worker.pk for worker in workers])
    for employee in workers:
        if not _in_deputy_roster(employee, brigades, extensions, profiles):
            continue
        entry = entries.get(employee.pk)
        if not entry and employee.pk in assigned_ids:
            continue
        status = entry.status if entry else 'review'
        outside_roster = bool(query and not employee.in_daily_scope)
        if not outside_roster:
            status_counts[status] += 1
        profession = (employee.personnel_position.name if employee.personnel_position else employee.position).strip()
        profession = profession or 'Должность не указана'
        professions.add(profession)
        if (query and not employee.matches_search) or (active_profession and profession != active_profession):
            continue
        if active_filter != 'all' and status != active_filter:
            continue
        change = watch_shifts.get(employee.pk)
        if status == OffEquipmentStatus.RESERVE:
            shift = ''
        elif change:
            shift = change.shift_type
        elif entry and entry.work_date == work_date:
            shift = entry.shift_type
        else:
            shift = housing_shifts.get(employee.pk, '')
        version = entry.updated_at.isoformat() if entry else ''
        restore_input = (
            error and form.data.get('employee_id') == str(employee.pk)
            and form.data.get('expected_version', '') == version
        )
        readonly_reason = 'Только просмотр' if watch_read_only else ''
        if housing:
            readonly_reason = 'Подготовительная расстановка'
        elif employee.pk in assigned_ids:
            readonly_reason = 'Есть назначение на технику'
        elif employee.is_protected:
            readonly_reason = 'Карточка только для просмотра'
        outside_count += int(outside_roster)
        rows.append({
            'employee': employee, 'entry': entry, 'status': status,
            'profession': profession, 'outside_roster': outside_roster,
            'unconfirmed': bool(housing and employee.pk not in confirmed),
            'declined': bool(housing and housing.arrival_decisions.get(str(employee.pk), {}).get('coming') is False),
            'label': entry.get_status_display() if entry else 'Требует уточнения',
            'shift': shift, 'shift_label': ('' if status == OffEquipmentStatus.RESERVE
                                           else dict(WorkShiftType.choices).get(shift, 'Смена требует уточнения')),
            'version': version,
            'form_status': form.data.get('status') if restore_input else (entry.status if entry else ''),
            'form_shift': form.data.get('shift_type') if restore_input else shift,
            'form_location': form.data.get('location', '') if restore_input else (entry.location if entry else ''),
            'choices': [item for item in options if status != OffEquipmentStatus.SUSPENDED or item[0] == status],
            'editable': not readonly_reason, 'readonly_reason': readonly_reason,
        })
    free = [row['employee'] for row in rows if not row['entry'] and not row['declined']
            and not row['employee'].is_protected]
    if free and not watch_read_only:
        eligible, choices = free_candidate_roles(free, _placement_roles(), allow_choices=not housing)
        for row in rows:
            person = row['employee']
            if row['entry'] or row['declined'] or person.is_protected:
                continue
            roles = sorted(eligible.get(person.pk) or choices.get(person.pk, ()))
            if roles:
                row['pick_url'] = housing_crew_url(roles[0], board=housing) + f'#pick-{person.pk}'
    summary_total = sum(status_counts.values())
    status_cards = [
        {'key': key, 'label': label, 'count': summary_total if key == 'all' else status_counts[key]}
        for key, label in filters
    ]
    fragment = request.method == 'GET' and request.headers.get('X-Duty-Overview') == '1'
    board = None
    if show_reserve:
        board = reserve_board(watches, work_date, access, entries=entries, seats=seats)
        board['status_cards'] = status_cards
        if quick_action:
            return JsonResponse({'ok': True, 'board': board})
    template = 'assignments/includes/deputy_duty_overview.html' if fragment else 'assignments/deputy_off_equipment.html'
    return render(request, template, {
        'access': access, 'work_date': work_date, 'housing': housing, 'watch_read_only': watch_read_only,
        'reserve_board': board,
        'categories': [] if fragment else _crew_category_navigation(work_date, housing=housing),
        'rows': rows, 'filters': filters, 'active_filter': active_filter, 'query': query,
        'summary_total': summary_total, 'status_counts': status_counts, 'status_cards': status_cards,
        'filtered_count': len(rows), 'outside_count': outside_count, 'active_profession': active_profession,
        'profession_options': sorted(professions | ({active_profession} if active_profession else set()), key=str.casefold),
        'shift_choices': WorkShiftType.choices, 'error': error,
        'editing_employee_id': form.data.get('employee_id') if error else '',
    }, status=400 if error else 200)
