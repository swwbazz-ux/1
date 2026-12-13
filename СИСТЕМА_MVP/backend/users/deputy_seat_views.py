from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from rotations.employee_watch_profile_changes import watch_profiles_on_date

from .deputy_seats import change_employee_seat, eligible_seat_holder_ids, seat_label, seat_revision, seat_rows
from .excavator_machine_access import personnel_only
from .models import Employee
from .schedule_watches import WATCH_LABELS
from .views import log_admin_action, require_admin_access


def deputy_panel(employee, actor_id):
    rows = seat_rows()
    current = next((row for row in rows if row.employee_id == employee.pk), None)
    eligible = eligible_seat_holder_ids({employee.pk} | {row.employee_id for row in rows if row.employee_id})
    available = employee.pk in eligible
    profile = watch_profiles_on_date(timezone.localdate(), [employee.pk]).get(employee.pk)
    watch_code = profile.watch_seat if profile else ''
    editable = not employee.is_protected or employee.pk == actor_id
    seats = []
    for row in rows:
        own = row.employee_id == employee.pk
        holder = row.employee
        name_parts = holder.full_name.split(maxsplit=1) if row.employee_id in eligible else []
        protected = holder and holder.is_protected and holder.pk != actor_id
        seats.append({
            'code': row.code, 'label': seat_label(row.code), 'watch': WATCH_LABELS[row.code], 'holder': holder,
            'leader': name_parts[0] if name_parts else '',
            'own': own, 'protected_holder': protected, 'enabled': editable and not protected and (available or own),
        })
    return {'employee': employee, 'seats': seats, 'revision': seat_revision(rows),
            'watch': WATCH_LABELS.get(watch_code, ''),
            'leader': next((seat['leader'] for seat in seats if seat['code'] == watch_code), ''),
            'current_label': seat_label(current.code) if current else '',
            'editable': editable, 'available': available}


@require_POST
def system_admin_deputy_seat_view(request, employee_id):
    access = require_admin_access(request)
    if not access:
        return HttpResponseForbidden('Назначать заместителей может только системный администратор.')
    employee = get_object_or_404(personnel_only(Employee.objects.all()), pk=employee_id)
    status = 200
    try:
        with transaction.atomic():
            rows = seat_rows()
            code = request.POST.get('seat')
            target = next((row for row in rows if row.code == code), None)
            action = request.POST.get('action')
            if not target or action not in ('assign', 'release'):
                raise ValidationError('Выберите должность и действие.')
            previous = next((row for row in rows if row.employee_id == employee.pk), None)
            revision = request.POST.get('revision')
            if revision != seat_revision(rows):
                raise ValidationError('Назначения уже изменились. Проверьте обновлённый список.', code='stale_seat')
            if (action == 'release') != (target.employee_id == employee.pk):
                raise ValidationError('Выбранное действие уже не соответствует назначению.')
            change_employee_seat(employee_id=employee.pk, seat='' if action == 'release' else code,
                                 expected_revision=revision, actor_id=access.employee_id)
            title = seat_label(code)
            log_admin_action(access.employee, 'Изменено назначение заместителя', employee,
                             old_value=seat_label(previous.code) if previous else '',
                             new_value=title if action == 'assign' else '',
                             comment=f'Сменил: {target.employee.full_name}' if action == 'assign' and target.employee else '')
            notice = (f'{title} — {employee.full_name}. Назначение сохранено.' if action == 'assign'
                      else f'{title} — должность освобождена.')
    except ValidationError as error:
        status = 409 if getattr(error, 'code', '') in {'stale_seat', 'stale_deputy_seat'} else 400
        notice = ' '.join(error.messages)
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        context = deputy_panel(employee, access.employee_id)
        return render(request, 'users/includes/deputy_seats.html', {
            'deputy_panel': context, 'seat_notice': notice, 'seat_error': status != 200,
        }, status=status)
    messages.add_message(request, messages.SUCCESS if status == 200 else messages.ERROR, notice)
    return redirect(reverse('system_admin_employee_detail', args=(employee.pk,)) + '#deputy-seats')
