from uuid import uuid4

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Q
from django.core.paginator import Paginator
from django.forms.models import construct_instance
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST

from assignments.services import WORK_ASSIGNMENT_ROLE_EQUIPMENT_TYPES, get_active_equipment_assignment
from shifts.services import find_other_role_open_shift, other_role_shift_flag, other_role_shift_prompt

from .active_role import role_session_state
from .employee_access_locks import (
    EmployeeAccessLockPlanError,
    build_employee_access_lock_plan,
    lock_employee_access_plan,
)
from .excavator_machine_access import personnel_accesses_only, personnel_only
from .app_catalog import employee_login_url
from .live_monitor import presence_by_employee_id
from .models import (
    AdminActionLog,
    Employee,
    EmployeeAccess,
    PersonnelDepartment,
    TemporaryWorkTransfer,
    WorkSchedule,
)
from .live_monitor import attach_application_presence, application_presence_by_employee_ids
from .redaction import looks_like_access_code, redact_log_values
from .role_apps import get_role_app
from .oup_excel import NUMBER_PATTERN, build_dismissal_preview, build_preview, read_export, save_preview
from .oup_forms import (
    OupAccessRoleForm,
    OupDismissEmployeeForm,
    OupEmployeeForm,
    TemporaryWorkTransferReviewForm,
)
from .oup_services import (
    OUP_ROLE_CODE,
    PROTECTED_OUP_ROLE_CODE,
    close_oup_shift,
    dismiss_employee,
    deactivate_employee_access,
    employee_audit_snapshot,
    employee_dismissal_blockers,
    employee_work_category_blockers,
    emit_employee_changed,
    format_employee_changes,
    get_active_oup_period,
    get_open_oup_shift,
    issue_employee_access,
    log_oup_action,
    lock_current_crew_drafts,
    lock_open_oup_shift,
    lock_oup_write_context,
    lock_oup_write_role,
    open_oup_shift,
)
from .oup_undo import (
    OUP_ACTION_EMPLOYEE_CREATED,
    OUP_ACTION_EMPLOYEE_PHOTO_REMOVED,
    OUP_ACTION_EMPLOYEE_UPDATED,
    employee_card_undo_state,
    employee_created_undo_payload,
    state_change_payload,
)
from .views import get_current_access, login_view
from .work_profiles import (
    effective_specialization,
    resolve_temporary_work_transfer,
    production_access_is_out_of_sync,
    sync_employee_production_access,
)


OUP_PERIOD_ACTIONS = {
    'ОУП: начата дневная смена': ('period_started', 'включено редактирование'),
    'ОУП: начат рабочий период': ('period_started', 'включено редактирование'),
    'ОУП: завершена дневная смена': ('period_finished', 'завершено редактирование'),
    'ОУП: завершён рабочий период': ('period_finished', 'завершено редактирование'),
}


def _oup_action_meta(action):
    return OUP_PERIOD_ACTIONS.get(action, (action, action.removeprefix('ОУП: ')))


def _oup_action_values(filter_value):
    values = [
        action
        for action, (value, _label) in OUP_PERIOD_ACTIONS.items()
        if value == filter_value
    ]
    return values or [filter_value]


def require_oup_access(request):
    access = get_current_access(request)
    if not access or access.role.code not in {OUP_ROLE_CODE, PROTECTED_OUP_ROLE_CODE}:
        return None
    if access.role.code == PROTECTED_OUP_ROLE_CODE and not role_session_state(request, access)['is_active']:
        return None
    return access


def _administrator_access_id(access):
    return access.pk if access.role.code == PROTECTED_OUP_ROLE_CODE else None


def _lock_oup_request_write(access):
    return lock_oup_write_context(
        employee=access.employee, administrator_access_id=_administrator_access_id(access),
    )


def oup_admin_login_view(request):
    return login_view(
        request,
        allowed_role_codes=(PROTECTED_OUP_ROLE_CODE,),
        target_role_app=get_role_app(OUP_ROLE_CODE),
        forced_next_url=reverse('oup_employees'),
    )


def _oup_base_context(access, *, active_nav):
    active_period = get_active_oup_period()
    administrator = _administrator_access_id(access) is not None
    owns_period = bool(
        not administrator and active_period and active_period.employee_id == access.employee_id
    )
    other_role_shift = (
        find_other_role_open_shift(access.employee, workplace_code=OUP_ROLE_CODE, for_update=False)
        if active_period is None and not administrator
        else None
    )
    return {
        'access': access,
        'active_nav': active_nav,
        'active_oup_period': active_period,
        'open_oup_shift': active_period if owns_period else None,
        'owns_oup_period': owns_period,
        'oup_parallel_administrator': administrator,
        'oup_offer_admin_login': not administrator and access.employee.accesses.filter(
            role__code=PROTECTED_OUP_ROLE_CODE, role__is_active=True,
            is_active=True, status=EmployeeAccess.Status.ACTIVATED,
        ).exists(),
        'oup_period_is_occupied': bool(active_period and not owns_period and not administrator),
        'can_start_oup_period': active_period is None and not administrator,
        'can_change_employees': owns_period or administrator,
        'other_role_shift_prompt': (
            other_role_shift_prompt(other_role_shift, target_workplace_code=OUP_ROLE_CODE)
            if other_role_shift
            else None
        ),
    }


def _require_open_shift(request, access):
    if _administrator_access_id(access) is not None or get_open_oup_shift(access.employee):
        return True
    messages.error(request, 'Сначала включите редактирование кадровых данных.')
    return False


def _employee_is_read_only(employee):
    return employee.status in {
        Employee.Status.DISMISSED,
        Employee.Status.ARCHIVED,
        Employee.Status.DELETED,
    }


def _safe_return_target(request):
    target = request.POST.get('next', '')
    if target and url_has_allowed_host_and_scheme(
        target,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return target
    return 'oup_employees'


def _employee_history(employee):
    return (
        AdminActionLog.objects
        .select_related('actor')
        .filter(object_type='Employee', object_id=str(employee.id))
        .order_by('-created_at')
    )


def _employees_queryset(scope):
    queryset = personnel_only(Employee.objects.all()).select_related(
        'personnel_department',
        'work_schedule',
        'watch_composition',
        'personnel_position',
        'base_specialization',
    ).order_by('full_name')
    if scope == 'dismissed':
        return queryset.filter(status__in=[Employee.Status.DISMISSED, Employee.Status.ARCHIVED])
    return queryset.exclude(
        status__in=[Employee.Status.DISMISSED, Employee.Status.ARCHIVED, Employee.Status.DELETED]
    )


def oup_home_view(request):
    access = require_oup_access(request)
    if not access:
        return redirect('role_home')
    return redirect('oup_employees')


def _search_directory(employees, query):
    """Keep direct links and the live filter in oup-search.js consistent."""
    def normalize(value):
        return ' '.join((value or '').lower().replace('ё', 'е').split())

    def digits(value):
        return ''.join(char for char in (value or '') if char.isdigit())

    text = normalize(query)
    numeric = digits(text) if all(char.isdigit() or char in ' ()+-' for char in text) else ''
    for employee in employees:
        number = normalize(employee.personnel_number)
        if numeric:
            if numeric in number or numeric in digits(employee.phone):
                yield employee
            continue
        name = normalize(employee.full_name)
        if (name.startswith(text) or f' {text} ' in f' {name} ' or text in number
                or any(text in normalize(field) for field in (
                    employee.position, employee.department_label, employee.work_schedule_label,
                ))):
            yield employee


def oup_employees_view(request, scope='active'):
    access = require_oup_access(request)
    if not access:
        return redirect('role_home')

    query = request.GET.get('q', '').strip()
    category = request.GET.get('category', '').strip()
    department = request.GET.get('department', '').strip()
    rotation = request.GET.get('rotation', '').strip()
    employees = _employees_queryset(scope)
    if category:
        employees = employees.filter(work_category=category)
    if department:
        employees = (
            employees.filter(personnel_department_id=int(department))
            if department.isdigit()
            else employees.filter(department=department)
        )
    if rotation:
        employees = (
            employees.filter(work_schedule_id=int(rotation))
            if rotation.isdigit()
            else employees.filter(rotation=rotation)
        )
    if query:
        employees = _search_directory(employees, query)
    employees = attach_application_presence(employees)

    active_queryset = _employees_queryset('active')
    for employee in employees:
        employee.oup_has_photo = employee.has_photo_file
    missing_total = 0
    if scope != 'dismissed':
        missing_total = sum(not emp.phone or not emp.oup_has_photo for emp in employees)
        if query or category or department or rotation:
            others = active_queryset.exclude(pk__in=[emp.pk for emp in employees])
            missing_total += sum(
                not emp.phone or not emp.has_photo_file
                for emp in others.select_related(None).prefetch_related(None).only('phone', 'photo')
            )
    today = timezone.localdate()
    month_start = today.replace(day=1)
    context = _oup_base_context(
        access,
        active_nav='dismissed' if scope == 'dismissed' else 'employees',
    )
    context.update({
        'screen_title': 'Уволенные' if scope == 'dismissed' else 'Сотрудники',
        'screen_subtitle': (
            'Архив сотрудников с сохраненной историей.'
            if scope == 'dismissed'
            else 'Действующие сотрудники компании и кадровая основа для других подразделений.'
        ),
        'scope': scope,
        'employees': employees,
        'query': query,
        'selected_category': category,
        'selected_department': department,
        'selected_rotation': rotation,
        'work_categories': Employee.WorkCategory.choices,
        'departments': (
            PersonnelDepartment.objects.filter(employees__isnull=False)
            .distinct().order_by('name')
        ),
        'rotations': (
            WorkSchedule.objects.filter(employees__isnull=False)
            .distinct().order_by('name')
        ),
        'active_total': active_queryset.count(),
        'today': today, 'month_start': month_start,
        'new_this_month_total': active_queryset.filter(hired_at__range=(month_start, today)).count(),
        'missing_data_total': missing_total,
        'dismissed_total': _employees_queryset('dismissed').count(),
    })
    return render(request, 'users/oup_employees.html', context)


OUP_EXCEL_DRAFT = 'oup_excel_draft'
OUP_EXCEL_LIFETIME = 2 * 60 * 60
OUP_EXCEL_DISMISSAL_ACTIONS = {'keep_employee', 'review_employee', 'dismiss_one', 'dismiss'}


def _oup_excel_draft(request, access):
    draft = request.session.get(OUP_EXCEL_DRAFT)
    if draft and draft['access'] == access.pk and draft['expires'] > timezone.now().timestamp():
        return draft
    request.session.pop(OUP_EXCEL_DRAFT, None)
    return None


def _edit_excel_review(request, draft, items, action):
    line = request.POST.get('line', '')
    item = next((row for row in items if str(row['line']) == line), None)
    if item is None:
        raise ValidationError('Строка не найдена. Откройте свежий предпросмотр.')
    if action == 'approve' and item['status'] == 'review':
        draft['confirmed'][line] = item['approval']
    elif action == 'number' and item['status'] in {'blocked', 'review'}:
        number = request.POST.get('personnel_number', '').strip()
        if not NUMBER_PATTERN.fullmatch(number):
            raise ValidationError('Введите табельный номер цифрами.')
        draft['numbers'][line] = number
        draft['confirmed'].pop(line, None)
    elif action == 'skip' and item['status'] != 'skipped':
        draft['skipped'].append(line)
        draft['confirmed'].pop(line, None)
    elif action == 'restore' and item['status'] == 'skipped':
        draft['skipped'].remove(line)
    else:
        raise ValidationError('Решение больше недоступно. Проверьте обновлённый список.')


@transaction.atomic
def _apply_excel_dismissal(request, access, action):
    actor, _shift = _lock_oup_request_write(access)
    # Read decisions again under the write lock so a second tab cannot
    # confirm an older list after the operator has chosen to keep someone.
    draft = request.session.load().get(OUP_EXCEL_DRAFT)
    if (
        not draft or draft['id'] != request.POST.get('draft') or draft['access'] != access.pk
        or draft['expires'] <= timezone.now().timestamp()
    ):
        raise ValidationError('Предпросмотр уже закрыт или заменён другим файлом. Откройте актуальный список.')
    writing = action in {'dismiss_one', 'dismiss'}
    if writing:
        lock_current_crew_drafts()
    dismissal = build_dismissal_preview(draft, actor.pk, lock=writing)
    if dismissal['error']:
        raise ValidationError(dismissal['error'])
    if request.POST.get('dismissal_stamp') != dismissal['stamp']:
        raise ValidationError('Список отсутствующих изменился. Проверьте его заново.')

    if action == 'dismiss':
        if request.POST.get('confirm_full_roster') != 'yes':
            raise ValidationError('Подтвердите, что загрузили актуальный полный список штатных сотрудников.')
        rows = dismissal['ready']
        if not rows:
            raise ValidationError('В списке нет сотрудников, готовых к переводу в уволенные.')
    else:
        employee_id = request.POST.get('employee')
        row = next((row for row in dismissal['rows'] if str(row['employee'].pk) == employee_id), None)
        expected_status = 'kept' if action == 'review_employee' else 'ready'
        if row is None or row['status'] != expected_status:
            raise ValidationError('Это решение по сотруднику больше недоступно. Проверьте список.')
        employee = row['employee']
        if not writing:
            kept = draft.setdefault('kept_employees', [])
            if action == 'keep_employee':
                kept.append(employee.pk)
                message = f'Оставлен в штате: {employee.full_name}.'
            else:
                kept.remove(employee.pk)
                message = f'Возвращён на сверку: {employee.full_name}.'
            request.session[OUP_EXCEL_DRAFT] = draft
            request.session.save()
            request.session.modified = False
            return message
        rows = [row]

    for row in rows:
        dismiss_employee(
            employee=row['employee'], actor=actor, dismissed_at=None,
            reason=f'ОУП подтвердил перевод. {row["basis"]}',
            administrator_access_id=_administrator_access_id(access),
        )
    if action == 'dismiss_one':
        return f'Переведён в уволенные: {employee.full_name}.'
    return f'Переведено в уволенные — {len(rows)}.'


@never_cache
@require_http_methods(['GET', 'POST'])
def oup_employee_excel_view(request):
    access = require_oup_access(request)
    if not access:
        return redirect('role_home')
    draft = _oup_excel_draft(request, access)
    if request.method == 'POST':
        action = request.POST.get('action')
        target_group = 'review'
        try:
            if action == 'upload':
                upload = request.FILES.get('workbook')
                if upload is None:
                    raise ValidationError('Выберите выгрузку из 1С в формате .xlsx.')
                rows, report_error = read_export(upload)
                draft = {
                    'id': uuid4().hex, 'access': access.pk, 'filename': upload.name,
                    'expires': timezone.now().timestamp() + OUP_EXCEL_LIFETIME,
                    'rows': rows, 'report_error': report_error, 'numbers': {}, 'confirmed': {}, 'skipped': [],
                }
                target_group = ''
            elif not draft or request.POST.get('draft') != draft['id']:
                raise ValidationError('Предпросмотр уже закрыт или заменён другим файлом. Откройте актуальный список.')
            elif action == 'discard':
                request.session.pop(OUP_EXCEL_DRAFT, None)
                return redirect('oup_employee_excel')
            elif action == 'apply':
                target_group = 'ready'
                with transaction.atomic():
                    actor, _shift = _lock_oup_request_write(access)
                    items, stamp = build_preview(draft, lock=True)
                    if request.POST.get('stamp') != stamp:
                        raise ValidationError('Карточки изменились после проверки. Проверьте обновлённый список.')
                    created_count = save_preview(items, actor)
                    if not created_count:
                        raise ValidationError('В списке нет новых карточек, готовых к добавлению.')
                messages.success(request, f'Добавлено сотрудников — {created_count}.')
                target_group = ''
            elif action in OUP_EXCEL_DISMISSAL_ACTIONS:
                target_group = 'missing'
                messages.success(request, _apply_excel_dismissal(request, access, action))
            else:
                items, stamp = build_preview(draft)
                if request.POST.get('stamp') != stamp:
                    raise ValidationError('Список изменился. Проверьте строку ещё раз.')
                _edit_excel_review(request, draft, items, action)
                if action == 'skip':
                    messages.success(request, 'Строка пропущена.')
                elif action == 'approve':
                    messages.success(request, 'Новая карточка готова к добавлению.')
            if action not in OUP_EXCEL_DISMISSAL_ACTIONS:
                request.session[OUP_EXCEL_DRAFT] = draft
        except ValidationError as error:
            messages.error(request, error.messages[0])
        response = redirect('oup_employee_excel')
        if target_group:
            response['Location'] += f'?group={target_group}#oup-excel-rows'
        return response

    context = _oup_base_context(access, active_nav='employees')
    context.update({'draft': draft, 'screen_title': 'Сотрудники'})
    if draft:
        items, stamp = build_preview(draft)
        dismissal = build_dismissal_preview(draft, access.employee_id)
        groups = {
            'ready': [item for item in items if item['status'] == 'created'],
            'missing': dismissal['rows'],
            'review': [item for item in items if item['status'] in {'blocked', 'review'}],
            'existing': [item for item in items if item['status'] == 'existing'],
            'skipped': [item for item in items if item['status'] == 'skipped'],
        }
        default_group = next((group for group in ('ready', 'review', 'missing', 'existing', 'skipped') if groups[group]), 'ready')
        group = request.GET.get('group', default_group)
        if group not in groups:
            group = default_group
        context.update({
            'stamp': stamp, 'dismissal_stamp': dismissal['stamp'], 'dismissal_error': dismissal['error'],
            'dismissal_ready': len(dismissal['ready']),
            'dismissal_blocked': dismissal['blocked'], 'dismissal_kept': dismissal['kept'],
            'ready': len(groups['ready']), 'review': len(groups['review']),
            'existing': len(groups['existing']), 'missing': len(groups['missing']),
            'skipped': len(groups['skipped']), 'group': group,
            'page': Paginator(groups[group], 20).get_page(request.GET.get('page')),
        })
    return render(request, 'users/oup_employee_excel.html', context)


def oup_employee_create_view(request):
    access = require_oup_access(request)
    if not access:
        return redirect('role_home')
    if not _require_open_shift(request, access):
        return redirect('oup_employees')

    if request.method == 'POST':
        form = OupEmployeeForm(request.POST, request.FILES)
        if form.is_valid():
            try:
                with transaction.atomic():
                    actor, _shift = _lock_oup_request_write(access)
                    personnel_number = form.cleaned_data.get('personnel_number', '')
                    if personnel_number and Employee.objects.filter(personnel_number__iexact=personnel_number).exists():
                        raise ValidationError(
                            'Сотрудник с таким табельным номером уже существует.',
                            code='duplicate_personnel_number',
                        )
                    employee = form.save(commit=False)
                    employee.status = Employee.Status.ACTIVE
                    employee.is_active = True
                    employee.dismissed_at = None
                    employee.save()
                    primary_code = ''
                    issued_role = None
                    if form.cleaned_data.get('issue_access'):
                        issued_role = form.cleaned_data['access_role']
                        _employee_access, primary_code, _created = issue_employee_access(
                            employee=employee,
                            role=issued_role,
                            actor=actor,
                        )
                    snapshot = employee_audit_snapshot(employee)
                    log_oup_action(
                        actor,
                        'создан сотрудник',
                        employee,
                        action_code=OUP_ACTION_EMPLOYEE_CREATED,
                        new_value='; '.join(f'{label}: {value}' for label, value in snapshot.values()),
                        undo_payload=employee_created_undo_payload(employee),
                    )
                    emit_employee_changed(employee, 'created')
            except ValidationError as error:
                form.add_error(
                    'personnel_number' if getattr(error, 'code', '') == 'duplicate_personnel_number' else None,
                    error,
                )
            else:
                if primary_code:
                    messages.success(
                        request,
                        f'Сотрудник добавлен. Роль: {issued_role.name}. Первичный PIN: {primary_code}',
                        extra_tags='employee-card-silent',
                    )
                else:
                    messages.success(
                        request,
                        f'Сотрудник {employee.full_name} добавлен в рабочую базу.',
                        extra_tags='employee-card-silent',
                    )
                return redirect('oup_employee_detail', employee_id=employee.id)
    else:
        form = OupEmployeeForm(initial={
            'hired_at': timezone.localdate(),
            'status': Employee.Status.ACTIVE,
        })

    context = _oup_base_context(access, active_nav='employees')
    context.update({
        'form': form,
        'page_mode': 'create',
        'title': 'Создать сотрудника',
        'employee_card_context': 'oup',
        'can_submit_employee_card': True,
    })
    return render(request, 'users/employee_card.html', context)


def _validate_employee_card_revision(expected, employee):
    if expected != employee.updated_at.isoformat():
        raise ValidationError(
            'Карточка уже изменилась. Откройте свежие данные и повторите правку.',
            code='stale_oup_employee_card',
        )


def oup_employee_detail_view(request, employee_id):
    access = require_oup_access(request)
    if not access:
        return redirect('role_home')
    employee = get_object_or_404(personnel_only(Employee.objects.all()), id=employee_id)
    is_dismissed = _employee_is_read_only(employee)
    employee_revision = request.POST.get('employee_revision')
    stale_employee_card = False

    if request.method == 'POST':
        if is_dismissed:
            messages.error(request, 'Карточка уволенного сотрудника доступна только для просмотра.')
            return redirect('oup_employee_detail', employee_id=employee.id)
        if not _require_open_shift(request, access):
            return redirect('oup_employee_detail', employee_id=employee.id)
        if request.POST.get('remove_photo') == '1':
            old_photo_name = ''
            try:
                with transaction.atomic():
                    actor, _shift = _lock_oup_request_write(access)
                    locked_employee = Employee.objects.select_for_update().get(pk=employee.pk)
                    if _employee_is_read_only(locked_employee):
                        raise ValidationError(
                            'Карточка уволенного сотрудника доступна только для просмотра.',
                            code='employee_read_only',
                        )
                    _validate_employee_card_revision(employee_revision, locked_employee)
                    old_photo_name = locked_employee.photo.name if locked_employee.photo else ''
                    if old_photo_name:
                        before_state = employee_card_undo_state(locked_employee)
                        locked_employee.photo = ''
                        locked_employee.save(update_fields=['photo', 'updated_at'])
                        after_state = employee_card_undo_state(locked_employee)
                        log_oup_action(
                            actor,
                            'удалено фото сотрудника',
                            locked_employee,
                            action_code=OUP_ACTION_EMPLOYEE_PHOTO_REMOVED,
                            old_value='Фото: Добавлено',
                            new_value='Фото: Нет',
                            undo_payload=state_change_payload(before_state, after_state),
                        )
                        emit_employee_changed(locked_employee, 'updated')
            except ValidationError as error:
                messages.error(request, '; '.join(error.messages))
            else:
                if old_photo_name:
                    messages.success(request, 'Фото сотрудника удалено.')
            return redirect('oup_employee_detail', employee_id=employee.id)

        form = OupEmployeeForm(request.POST, request.FILES, instance=employee)
        if form.is_valid():
            new_specialization = form.cleaned_data.get('base_specialization')
            try:
                with transaction.atomic():
                    actor, _shift = _lock_oup_request_write(access)
                    lock_current_crew_drafts()
                    locked_employee = Employee.objects.select_for_update().get(pk=employee.pk)
                    if _employee_is_read_only(locked_employee):
                        raise ValidationError(
                            'Карточка уволенного сотрудника доступна только для просмотра.',
                            code='employee_read_only',
                        )
                    _validate_employee_card_revision(employee_revision, locked_employee)
                    form.validate_protected_profile(locked_employee)
                    specialization_changed = (
                        locked_employee.base_specialization_id
                        != getattr(new_specialization, 'id', None)
                    )
                    if specialization_changed:
                        blockers = employee_work_category_blockers(locked_employee)
                        if blockers:
                            raise ValidationError(
                                'Сначала освободите сотрудника от рабочих операций: '
                                + '; '.join(blockers) + '.',
                                code='work_specialization_blocked',
                            )
                    personnel_number = form.cleaned_data.get('personnel_number', '')
                    if personnel_number and Employee.objects.filter(
                        personnel_number__iexact=personnel_number,
                    ).exclude(pk=locked_employee.pk).exists():
                        raise ValidationError(
                            'Сотрудник с таким табельным номером уже существует.',
                            code='duplicate_personnel_number',
                        )
                    before = employee_audit_snapshot(locked_employee)
                    before_state = employee_card_undo_state(locked_employee)
                    excluded_fields = set(form._meta.exclude or ())
                    excluded_fields.update(OupEmployeeForm.PROTECTED_EXISTING_PROFILE_FIELDS)
                    form.instance = construct_instance(
                        form,
                        locked_employee,
                        form._meta.fields,
                        tuple(excluded_fields),
                    )
                    saved_employee = form.save()
                    if specialization_changed or production_access_is_out_of_sync(saved_employee):
                        sync_employee_production_access(employee=saved_employee)
                    after = employee_audit_snapshot(saved_employee)
                    after_state = employee_card_undo_state(saved_employee)
                    changes = format_employee_changes(before, after)
                    log_oup_action(
                        actor,
                        'изменена карточка сотрудника',
                        saved_employee,
                        action_code=OUP_ACTION_EMPLOYEE_UPDATED,
                        old_value=changes,
                        new_value='Изменения сохранены',
                        undo_payload=state_change_payload(before_state, after_state),
                    )
                    emit_employee_changed(saved_employee, 'updated')
            except ValidationError as error:
                error_code = getattr(error, 'code', '')
                stale_employee_card = error_code == 'stale_oup_employee_card'
                field_name = {
                    'work_specialization_blocked': 'base_specialization',
                    'duplicate_personnel_number': 'personnel_number',
                }.get(error_code)
                form.add_error(field_name, error)
            else:
                messages.success(
                    request,
                    'Карточка сотрудника сохранена.',
                    extra_tags='employee-card-silent',
                )
                return redirect('oup_employee_detail', employee_id=employee.id)
    else:
        form = OupEmployeeForm(instance=employee)

    context = _oup_base_context(access, active_nav='dismissed' if is_dismissed else 'employees')
    can_edit_card = context['can_change_employees'] and not (is_dismissed or stale_employee_card)
    if not can_edit_card:
        for field in form.fields.values():
            field.disabled = True

    active_equipment_assignment = get_active_equipment_assignment(employee)
    effective_employee_specialization = effective_specialization(employee)
    employee_accesses = (
        employee.accesses
        .select_related('role')
        .exclude(role__code='admin')
        .order_by('role__name')
    )
    employee_card_access = (
        employee_accesses
        .filter(is_active=True)
        .exclude(status=EmployeeAccess.Status.DEACTIVATED)
        .order_by('status', 'role__name')
        .first()
        or employee_accesses.first()
    )
    employee_presence = presence_by_employee_id([employee.id]).get(employee.id)
    for employee_access in employee_accesses:
        employee_access.presence = employee_presence
        employee_access.login_url = employee_login_url(request, employee_access.role.code)
    work_assignment_role = (
        active_equipment_assignment.role
        if active_equipment_assignment
        else getattr(employee_accesses.first(), 'role', None)
    )
    context.update({
        'form': form,
        'employee': employee,
        'employee_presence': application_presence_by_employee_ids([employee.pk]).get(employee.pk),
        'is_dismissed': is_dismissed,
        'page_mode': 'detail',
        'title': employee.full_name,
        'employee_logs': _employee_history(employee)[:20],
        'access_form': OupAccessRoleForm(),
        'employee_accesses': employee_accesses,
        'employee_card_access': employee_card_access,
        'has_protected_admin_access': employee.accesses.filter(role__code='admin').exists(),
        'employee_card_context': 'oup',
        'can_submit_employee_card': can_edit_card,
        'employee_revision': employee_revision if employee_revision is not None else employee.updated_at.isoformat(),
        'stale_employee_card': stale_employee_card,
        'active_equipment_assignment': active_equipment_assignment,
        'work_assignment_role': work_assignment_role,
        'work_assignment_supports_equipment': bool(
            work_assignment_role
            and work_assignment_role.code in WORK_ASSIGNMENT_ROLE_EQUIPMENT_TYPES
        ),
        'effective_specialization': effective_employee_specialization,
        'temporary_work_transfers': (
            employee.temporary_work_transfers
            .select_related(
                'source_specialization',
                'target_specialization',
                'watch_period',
                'requested_by',
                'reviewed_by',
            )
            .order_by('-requested_at')[:8]
        ),
        'transfer_review_form': TemporaryWorkTransferReviewForm(),
        'can_review_temporary_transfers': can_edit_card,
    })
    return render(request, 'users/employee_card.html', context)


@require_POST
def oup_temporary_work_transfer_review_view(request, transfer_id, action):
    access = require_oup_access(request)
    if not access:
        return redirect('role_home')
    transfer = get_object_or_404(
        TemporaryWorkTransfer.objects.select_related('employee'),
        id=transfer_id,
    )
    employee_id = transfer.employee_id
    if action not in {'approve', 'reject'}:
        messages.error(request, 'Неизвестное действие по временному переводу.')
        return redirect('oup_employee_detail', employee_id=employee_id)
    if not _require_open_shift(request, access):
        return redirect('oup_employee_detail', employee_id=employee_id)

    form = TemporaryWorkTransferReviewForm(request.POST)
    if not form.is_valid():
        messages.error(request, 'Проверьте комментарий по временному переводу.')
        return redirect('oup_employee_detail', employee_id=employee_id)

    try:
        with transaction.atomic():
            actor, _shift = _lock_oup_request_write(access)
            lock_current_crew_drafts()
            transfer, target_access = resolve_temporary_work_transfer(
                transfer=transfer,
                reviewed_by=actor,
                approved=action == 'approve',
                review_comment=form.cleaned_data['review_comment'],
            )
            primary_code = ''
            if target_access and not target_access.access_code:
                _access, primary_code, _created = issue_employee_access(
                    employee=transfer.employee,
                    role=target_access.role,
                    actor=actor,
                )
            log_oup_action(
                actor,
                'подтвержден временный производственный перевод'
                if action == 'approve'
                else 'отклонен временный производственный перевод',
                transfer,
                action_code=(
                    'oup_temporary_transfer_approved'
                    if action == 'approve'
                    else 'oup_temporary_transfer_rejected'
                ),
                old_value=(
                    f'Специализация: {transfer.source_specialization or "не выбрана"}; '
                    f'статус: Запрошен'
                ),
                new_value=(
                    f'Специализация: {transfer.target_specialization}; '
                    f'статус: {transfer.get_status_display()}; '
                    f'вахта: {transfer.watch_period}'
                ),
                comment=transfer.review_comment,
                object_repr=f'{transfer.employee.full_name} — {transfer.target_specialization}',
            )
            emit_employee_changed(transfer.employee, 'temporary_transfer_reviewed')
    except ValidationError as error:
        messages.error(request, '; '.join(error.messages))
    else:
        if action == 'approve':
            suffix = f' Первичный PIN: {primary_code}' if primary_code else ''
            messages.success(
                request,
                f'Временный перевод одобрен до {transfer.effective_to:%d.%m.%Y}.{suffix}',
            )
        else:
            messages.success(request, 'Заявка на временный перевод отклонена.')
    return redirect('oup_employee_detail', employee_id=employee_id)


@require_POST
def oup_employee_access_issue_view(request, employee_id):
    access = require_oup_access(request)
    if not access:
        return redirect('role_home')
    employee = get_object_or_404(personnel_only(Employee.objects.all()), id=employee_id)
    if not _require_open_shift(request, access):
        return redirect('oup_employee_detail', employee_id=employee.id)
    form = OupAccessRoleForm(request.POST)
    if form.is_valid():
        try:
            with transaction.atomic():
                actor, _shift = _lock_oup_request_write(access)
                employee = Employee.objects.select_for_update().get(pk=employee.pk)
                employee_access, code, created = issue_employee_access(
                    employee=employee,
                    role=form.cleaned_data['role'],
                    actor=actor,
                )
        except ValidationError as error:
            messages.error(request, '; '.join(error.messages))
        else:
            action = 'выдан' if created else 'перевыпущен'
            messages.success(
                request,
                f'Первичный PIN {action}. {employee_access.role.name}: {code}',
            )
    else:
        messages.error(request, 'Выберите рабочую роль.')
    return redirect('oup_employee_detail', employee_id=employee.id)


def _stale_access_deactivation_error():
    return ValidationError('Доступ сотрудника уже изменен. Повторите действие.')


def _lock_access_deactivation_context(*, actor_access_id, target_access_id, expected_actor_role_id):
    access_ids = tuple(sorted({actor_access_id, target_access_id}))
    expected_rows = tuple(
        EmployeeAccess.objects
        .filter(pk__in=access_ids)
        .order_by('pk')
        .values_list('pk', 'employee_id', 'role_id')
    )
    if tuple(row[0] for row in expected_rows) != access_ids:
        raise _stale_access_deactivation_error()

    expected_role_ids = {
        access_id: role_id
        for access_id, _employee_id, role_id in expected_rows
    }
    try:
        plan = build_employee_access_lock_plan(
            access_ids=access_ids,
            employee_ids=tuple(row[1] for row in expected_rows),
        )
        locked_rows = lock_employee_access_plan(plan)
        actor_access = locked_rows.access_by_id(actor_access_id)
        target_access = locked_rows.access_by_id(target_access_id)
        actor = locked_rows.employee_by_id(actor_access.employee_id)
        target_employee = locked_rows.employee_by_id(target_access.employee_id)
    except EmployeeAccessLockPlanError as error:
        raise _stale_access_deactivation_error() from error

    if any(
        locked_access.role_id != expected_role_ids[locked_access.pk]
        for locked_access in (actor_access, target_access)
    ):
        raise _stale_access_deactivation_error()

    if (
        actor_access.role_id != expected_actor_role_id
        or not actor_access.role.is_active
        or actor_access.role.code not in {OUP_ROLE_CODE, PROTECTED_OUP_ROLE_CODE}
    ):
        raise ValidationError('Активированный доступ к кадровым изменениям не найден.', code='oup_role_unavailable')
    if not actor.is_active or actor.status != Employee.Status.ACTIVE:
        raise ValidationError('Сотрудник ОУП неактивен или уволен.')
    if (
        not actor_access.is_active
        or actor_access.status != EmployeeAccess.Status.ACTIVATED
    ):
        raise ValidationError('Активированный доступ ОУП не найден.')

    if not target_access.is_active:
        raise ValidationError('Доступ сотрудника уже отключён.')
    if not target_employee.is_active or target_employee.status != Employee.Status.ACTIVE:
        raise ValidationError('Сотрудник неактивен или уволен.')
    if not target_access.role.is_active:
        raise ValidationError('Роль доступа сотрудника неактивна.')
    if target_access.role.code == PROTECTED_OUP_ROLE_CODE:
        raise ValidationError(
            'Специалист ОУП не может изменять роль администратора.',
            code='admin_role_forbidden',
        )

    target_access.employee = target_employee
    return actor, target_access


@require_POST
def oup_employee_access_deactivate_view(request, access_id):
    access = require_oup_access(request)
    if not access:
        return redirect('role_home')
    employee_access = get_object_or_404(
        personnel_accesses_only(EmployeeAccess.objects.select_related('employee', 'role')),
        id=access_id,
    )
    employee_id = employee_access.employee_id
    if not _require_open_shift(request, access):
        return redirect('oup_employee_detail', employee_id=employee_id)
    try:
        with transaction.atomic():
            lock_oup_write_role()
            actor, employee_access = _lock_access_deactivation_context(
                actor_access_id=access.pk,
                target_access_id=employee_access.pk,
                expected_actor_role_id=access.role_id,
            )
            if _administrator_access_id(access) is None:
                lock_open_oup_shift(employee=actor)
            deactivate_employee_access(employee_access=employee_access, actor=actor)
    except ValidationError as error:
        messages.error(request, '; '.join(error.messages))
    else:
        messages.success(request, 'Доступ сотрудника отключён.')
    return redirect('oup_employee_detail', employee_id=employee_id)


def can_admin_dismiss_employee(request, access, employee):
    return (
        _administrator_access_id(access) is not None
        and not getattr(request, 'observer_mode', False)
        and role_session_state(request, access)['is_active']
        and employee.pk != access.employee_id
        and not employee.is_protected
        and not _employee_is_read_only(employee)
    )


@never_cache
@require_http_methods(['GET', 'POST'])
def oup_employee_dismiss_view(request, employee_id, *, from_admin=False):
    access = require_oup_access(request)
    if not access or (from_admin and (
        _administrator_access_id(access) is None or getattr(request, 'observer_mode', False)
    )):
        return redirect('role_home')
    employee = get_object_or_404(personnel_only(Employee.objects.all()), id=employee_id)
    detail_url = reverse('system_admin_employee_detail' if from_admin else 'oup_employee_detail', args=[employee.id])
    if employee.pk == access.employee_id:
        messages.error(request, 'Нельзя оформить собственное увольнение.')
        return redirect(detail_url)
    if employee.is_protected:
        messages.error(request, 'Нельзя оформить увольнение защищённого сотрудника.')
        return redirect(detail_url)
    if _employee_is_read_only(employee):
        messages.info(request, 'Сотрудник уже исключен из текущих рабочих списков.')
        return redirect(detail_url)
    if not _require_open_shift(request, access):
        return redirect(detail_url)

    blockers = employee_dismissal_blockers(employee)
    if request.method == 'POST':
        form = OupDismissEmployeeForm(request.POST, employee=employee)
        if form.is_valid() and not blockers:
            try:
                dismiss_employee(
                    employee=employee,
                    actor=access.employee,
                    dismissed_at=form.cleaned_data['dismissed_at'],
                    reason=form.cleaned_data['reason'],
                    administrator_access_id=_administrator_access_id(access),
                )
            except ValidationError as error:
                form.add_error(None, error)
            else:
                messages.success(
                    request,
                    f'{employee.full_name} уволен и исключен из текущих рабочих списков. История сохранена.',
                )
                return redirect(detail_url if from_admin else 'oup_dismissed_employees')
    else:
        initial = {'dismissed_at': employee.dismissed_at} if from_admin and employee.dismissed_at else {}
        form = OupDismissEmployeeForm(employee=employee, initial=initial)

    context = {'access': access} if from_admin else _oup_base_context(access, active_nav='employees')
    context.update({
        'from_admin': from_admin,
        'detail_url': detail_url,
        'employee': employee,
        'employee_presence': application_presence_by_employee_ids([employee.pk]).get(employee.pk),
        'form': form,
        'blockers': blockers,
    })
    return render(request, 'users/oup_employee_dismiss.html', context)


def oup_logs_view(request):
    access = require_oup_access(request)
    if not access:
        return redirect('role_home')
    params = request.POST if request.method == 'POST' else request.GET
    query = params.get('q', '').strip()
    requested_action = params.get('action', '').strip()
    action = _oup_action_meta(requested_action)[0] if requested_action else ''
    logs = AdminActionLog.objects.filter(actor=access.employee, action__startswith='ОУП:').order_by('-created_at')
    if query:
        filters = (
            Q(action__icontains=query)
            | Q(object_repr__icontains=query)
            | Q(comment__icontains=query)
            | Q(old_value__icontains=query)
        )
        if not looks_like_access_code(query):
            # Значение PIN не должно быть оракулом поиска (T-021), но обычный
            # текст «Результата» по-прежнему ищется.
            filters |= Q(new_value__icontains=query)
        logs = logs.filter(filters)
    if action:
        logs = logs.filter(action__in=_oup_action_values(action))
    paginator = Paginator(logs, 50)
    page_obj = paginator.get_page(params.get('page'))
    action_totals = (
        AdminActionLog.objects
        .filter(actor=access.employee, action__startswith='ОУП:')
        .values('action').annotate(total=Count('id')).order_by('action')
    )
    grouped_actions = {}
    for item in action_totals:
        value, label = _oup_action_meta(item['action'])
        grouped = grouped_actions.setdefault(value, {'value': value, 'label': label, 'total': 0})
        grouped['total'] += item['total']
    actions = sorted(grouped_actions.values(), key=lambda item: item['label'])

    rendered_logs = list(page_obj.object_list)
    for log in rendered_logs:
        redact_log_values(log)
        action_value, action_label = _oup_action_meta(log.action)
        log.display_action = action_label
        log.display_object_repr = (
            'Доступ к кадровым изменениям'
            if action_value in {'period_started', 'period_finished'}
            else log.object_repr
        )
    context = _oup_base_context(access, active_nav='logs')
    context.update({
        'logs': rendered_logs,
        'page_obj': page_obj,
        'query': query,
        'selected_action': action,
        'actions': actions,
    })
    return render(request, 'users/oup_logs.html', context)


@require_POST
def oup_shift_start_view(request):
    access = require_oup_access(request)
    if not access:
        return redirect('role_home')
    if _administrator_access_id(access) is not None:
        return redirect(_safe_return_target(request))
    try:
        _shift, created = open_oup_shift(
            actor_access_id=access.pk,
            close_other_role_shift=other_role_shift_flag(request.POST),
        )
    except ValidationError as error:
        messages.error(request, '; '.join(error.messages))
    else:
        messages.success(
            request,
            'Редактирование кадровых данных включено.' if created else 'Редактирование уже доступно вам.',
        )
    return redirect(_safe_return_target(request))


@require_POST
def oup_shift_close_view(request):
    access = require_oup_access(request)
    if not access:
        return redirect('role_home')
    if _administrator_access_id(access) is not None:
        return redirect(_safe_return_target(request))
    try:
        close_oup_shift(actor_access_id=access.pk)
    except ValidationError as error:
        messages.error(request, '; '.join(error.messages))
    else:
        messages.success(request, 'Редактирование кадровых данных завершено.')
    return redirect(_safe_return_target(request))
