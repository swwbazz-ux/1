import json
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from functools import wraps
from hashlib import sha256
from urllib.parse import urlencode

from django import forms
from django.contrib import messages
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef, Prefetch, Q
from django.http import FileResponse, HttpResponse, HttpResponseNotAllowed, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from assignments.models import AssignmentStatus, CrewPlan, CrewPlanSlot, CrewPlanStatus, EquipmentAssignment
from assignments.off_equipment import off_equipment_on
from core.production_time import (
    BUSINESS_TIME_ZONE, DAY_SHIFT_START, business_localtime, production_day_bounds, production_work_date,
)
from references.models import Dormitory
from shifts.watch_shift_changes import WORK_SHIFT_LABELS, watch_shift_editor, watch_shifts_on
from shifts.models import EmployeeShift
from users.active_role import active_access_for_employee_role, role_session_state
from users.work_profiles import (
    PRODUCTION_APP_ROLE_CODES, effective_specializations_by_employee_id,
    legacy_work_category_for_specialization,
)
from users.newcomers import newcomer_labels
from users.models import (
    ContractorOrganization,
    Employee,
    EmployeeAccess,
    PersonnelPosition,
)
from users.role_apps import (
    get_role_app,
    role_app_manifest_response,
    role_app_service_worker_response,
)
from rotations.arrival_roster_routing import settlement_clerk_arrival_roster_routing_queue
from rotations.services import approved_watch_extensions_on

from .watch_arrival_transfer import (
    project_checkin_context, project_checkin_reference, validate_project_checkin,
)
from .housing_watch import CHECKIN_PREFIX, change_housing_watch, housing_checkin_context, watch_map_context
from .housing_preparation import (
    PreparationBedForm, PreparationSetupForm, activate_preparation, assign_preparation_bed,
    fill_preparation_from_excel, make_preparation, preparation_context, preparation_employee_profiles,
    outgoing_watch_lists, preparation_excluded_people, preparation_watch_people, return_dates, watch_label,
)

from .control import (
    SettlementControlWriteContext,
    acquire_control_lease,
    clear_control_session_credentials,
    control_session_credentials_from_session,
    ensure_control_lease,
    heartbeat_control_lease,
    lock_settlement_write_lease,
    release_control_lease,
    store_control_session_credentials,
    takeover_control_lease,
)
from .apply import apply_confirmed_settlement_preview
from .bed_availability import planned_blocked_bed_ids
from .card_residence import occupancy_residence_label, resident_current_occupancy
from .cohorts import (
    ArrivalRosterCohortCreationError,
    create_approved_arrival_roster_cohort,
    revalidate_routing_cohort_members,
)
from .clerk_shifts import (
    clerk_shift_payload,
    clerk_shift_state,
    close_clerk_shift,
    handover_clerk_shift,
    open_clerk_shift,
)
from rotations.models import ArrivalRosterRoutingBatch, ArrivalRosterVersion
from .resolver import resolve_ready_arrivals
from .cohort_readiness import build_arrival_roster_cohort_overview, build_arrival_roster_cohort_readiness
from .current_housing_draft import CurrentHousingDraft, CurrentHousingDraftStorage
from .preparation_extensions import (
    add_extension_row, change_extension_status, edit_extension_row, extension_candidate_error, extension_list, extension_window,
    preparation_extension_review,
    preparation_extension_storage, read_preparation_extensions,
    update_extension_dates,
)
from .preparation_people import PREPARATION_EXCLUDED_MESSAGE, WATCH_GROUPS, excluded_arrival_ids, verified_arrival_ids
from .preparation_import import build_preparation_import, preparation_import_storage, preparation_queue, preparation_snapshot_date
from .watch_activation import reconcile_active_watch
from .watch_turnover import turnover_review
from .current_housing_export import (
    attach_current_plan, build_current_housing_export, build_housing_list_text, build_housing_word_export,
    housing_export_filename,
)
from .watch_templates import active_template_periods, save_preparation_template, save_watch_template, store_watch_snapshot
from .next_housing import next_housing_snapshot
from .current_housing_import import (
    MANUAL_BED_BLOCKERS,
    MAX_FILE_SIZE,
    apply_current_housing,
    build_current_housing_preview,
    external_housing_card_exists,
    housing_review_cases,
    housing_review_map,
    interwatch_occupancy_id,
    parse_current_housing_workbook,
    preview_placements,
    preview_releases,
    search_housing_subjects,
)
from .fund import (
    close_dormitory as close_fund_dormitory,
    create_bed as create_fund_bed,
    create_dormitory as create_fund_dormitory,
    create_room as create_fund_room,
    fund_dormitory_list,
    reopen_dormitory as reopen_fund_dormitory,
    room_map_positions,
    set_room_transfer_status,
)
from .intervals import occupancy_interval
from .stay_dates import handover_summary, recorded_arrivals
from .models import (
    EmployeeBedOccupancy,
    HousingPreparation,
    PhysicalBed,
    PhysicalRoom,
    SettlementCohort,
    SettlementCohortMember,
    SettlementPreviewCorrection,
    SettlementPreviewRun,
    SettlementResident,
    SettlementWatchTemplate,
)
from .personnel_categories import (
    MISSING_CATEGORY,
    MISSING_CATEGORY_MESSAGE,
    resident_profile_labels,
    ROOM_CATEGORY_CONFLICT,
    ROOM_CATEGORY_CONFLICT_MESSAGE,
)
from .preview_corrections import (
    exclude_settlement_preview_resident,
    get_effective_settlement_preview_plan,
    move_settlement_preview_resident,
    restore_settlement_preview_resident,
)
from .resolver import _slot_candidates as _resolver_slot_candidates
from .residents import create_external_resident, get_or_create_employee_resident, update_resident_card
from .saved_previews import (
    confirm_settlement_preview_run,
    create_settlement_preview_run,
    settlement_preview_is_stale,
)
from .services import (
    active_manual_placement_warning,
    current_housing_excel_occupancy_ids,
    current_roster_resolution,
    build_auto_settlement_preview,
    can_edit_stay,
    effective_occupancy_at_q,
    occupancy_category_exceptions,
    relocate_resident_to_bed,
    release_resident_from_bed,
    resident_stay_version,
    settle_resident_on_bed,
    swap_resident_beds,
    unsettled_current_roster_employees,
    update_resident_stay,
)
from .special_fund import is_manual_only_room, room_anchor_types_by_room
from .temporary_placement import (
    cancel_bed_preparation,
    clear_bed_reserve,
    confirm_bed_preparation,
    preview_bed_checkin,
    extend_bed_preparation,
    prepare_bed,
    relocate_temporary_occupancy,
    release_temporary_occupancy,
    set_bed_reserve,
    suggest_beds_for_preparation,
    temporary_placement_state,
)


UNKNOWN_LABEL = 'Не указано'
DAY_NIGHT_LABELS = {
    'day': 'День',
    'night': 'Ночь',
}
SHIFT_FILTER_VALUES = {
    'День': 'day',
    'Ночь': 'night',
    'Ранняя': 'early',
}

# T-029, Q-06/Д3: в ручной форме заселения только «Постоянное» и «Временное».
# «Предложенное» — историческое значение; «Временное до утверждения» создаётся
# только сервисом срочного размещения (prepare → confirm), иначе клерк получает
# тупик 409 на карте. Значения остаются в модели и читаются на старых строках.
NEW_SETTLEMENT_ASSIGNMENT_TYPES = frozenset({
    EmployeeBedOccupancy.AssignmentType.PERMANENT,
    EmployeeBedOccupancy.AssignmentType.TEMPORARY,
})

AUTO_SETTLEMENT_REASON_LABELS = {
    MISSING_CATEGORY: MISSING_CATEGORY_MESSAGE,
    ROOM_CATEGORY_CONFLICT: ROOM_CATEGORY_CONFLICT_MESSAGE,
    'cohort_not_approved': 'Состав заезда ещё не утверждён.',
    'resolver_not_configured': 'Для этого случая ещё не настроено правило размещения.',
    'resident_inactive': 'Карточка жильца неактивна.',
    'incomplete_authoritative_context': 'Не хватает подтверждённых исходных данных.',
    'stale_calendar_relation': 'Календарное основание устарело.',
    'invalid_existing_binding': 'Существующее закрепление противоречит текущим данным.',
    'no_compatible_place': 'Подходящее свободное место не найдено.',
    'equal_priority_conflict': 'Найдено несколько равноприоритетных вариантов.',
    'hard_rule_conflict': 'Размещение нарушает обязательное правило.',
    'bed_prepared_hold': 'Койка придержана подготовкой за другим жильцом.',
    'bed_reserve_hold': 'Койка находится в резерве для срочного размещения.',
    'room_occupant_sex_unknown': (
        'В комнате живёт жилец с неуказанным полом.'
    ),
    'resident_sex_unknown': 'Пол жильца не указан.',
    'room_sex_mismatch': 'Пол жильца не совпадает с полом комнаты.',
    'room_sex_mixed': 'В комнате живут и мужчины, и женщины.',
    'room_sex_taken': 'Комната уже назначена другому полу в этом плане.',
}


class AutoSettlementPreviewForm(forms.Form):
    effective_date = forms.DateField(
        label='Расчётная дата',
        input_formats=['%Y-%m-%d', '%d.%m.%Y'],
        widget=forms.DateInput(
            format='%Y-%m-%d',
            attrs={'type': 'date'},
        ),
        error_messages={
            'required': 'Укажите дату расчёта.',
            'invalid': 'Укажите дату расчёта в корректном формате.',
        },
    )


_AUTO_SETTLEMENT_CONFLICT_LABELS = {
    MISSING_CATEGORY: MISSING_CATEGORY_MESSAGE,
    ROOM_CATEGORY_CONFLICT: ROOM_CATEGORY_CONFLICT_MESSAGE,
    'employee_multiple_effective_assignments': 'У сотрудника несколько несовместимых действующих назначений.',
    'assignment_equipment_missing': 'В действующем назначении не указана техника.',
    'assignment_shift_missing_or_invalid': 'В действующем назначении не указана дневная или ночная смена.',
    'equipment_anchor_missing': 'За техникой не закреплена жилая позиция.',
    'equipment_anchor_ambiguous_for_shift': 'Для техники и смены найдено несколько жилых позиций.',
    'anchor_bed_assignment_missing': 'Для жилой позиции не закреплена действующая койка.',
    'anchor_bed_assignment_ambiguous': 'Для жилой позиции нельзя однозначно определить койку.',
    'anchor_bed_unavailable': 'Закреплённая койка недоступна для расселения.',
    'bed_shift_capacity_conflict': 'Одна койка предварительно выбрана для нескольких сотрудников одной смены.',
    'bed_occupied_by_other_employee': 'Койка занята действующим размещением другого сотрудника.',
}


def _preview_employee_label(employee):
    return getattr(employee, 'full_name', '') or str(employee or '—')


def _preview_bed_label(bed):
    return getattr(bed, 'stable_id', '') or str(bed or '—')


def _auto_settlement_preview_context(preview):
    rows = []
    for row in preview['rows']:
        room = row['room']
        dormitory = getattr(room, 'dormitory', None)
        employee_label = _preview_employee_label(row['employee'])
        rows.append(
            {
                'employee': employee_label,
                'employee_id': row['employee'].pk,
                'employee_sort': employee_label.casefold(),
                'equipment': str(row['equipment']),
                'shift': DAY_NIGHT_LABELS.get(row['shift_type'], 'Не указана'),
                'shift_type': row['shift_type'],
                'dormitory': getattr(dormitory, 'number', '—'),
                'room': getattr(room, 'number', '—'),
                'bed': _preview_bed_label(row['bed']),
                'bed_id': row['bed'].pk,
            }
        )

    conflicts = []
    for conflict in preview['conflicts']:
        assignments = tuple(conflict.get('equipment_assignments') or ())
        assignment = assignments[0] if assignments else None
        employee = conflict.get('employee') or getattr(assignment, 'employee', None)
        equipment = conflict.get('equipment') or getattr(assignment, 'equipment', None)
        shift_type = conflict.get('shift_type') or getattr(assignment, 'shift_type', None)
        room = conflict.get('room') or getattr(conflict.get('bed'), 'room', None)
        conflicts.append(
            {
                'message': _AUTO_SETTLEMENT_CONFLICT_LABELS.get(
                    conflict['code'],
                    'Предварительный расчёт обнаружил конфликт.',
                ),
                'employee': _preview_employee_label(employee) if employee else '—',
                'equipment': str(equipment) if equipment else '—',
                'shift': DAY_NIGHT_LABELS.get(shift_type, '—'),
                'anchor': str(conflict['accommodation_anchor']) if conflict.get('accommodation_anchor') else '—',
                'room': getattr(room, 'number', '—'),
                'bed': _preview_bed_label(conflict.get('bed')) if conflict.get('bed') else '—',
            }
        )
    return {'summary': preview['summary'], 'rows': rows, 'conflicts': conflicts}


def _attach_auto_settlement_preview(rooms, preview):
    """Attach only successful, already-resolved preview rows to map bed objects."""
    beds_by_id = {
        bed.pk: bed
        for room in rooms
        for bed in room.beds.all()
    }
    for bed in beds_by_id.values():
        bed.preview_rows = []

    shift_order = {'day': 0, 'night': 1}
    for row in preview['rows']:
        bed = beds_by_id.get(row['bed_id'])
        if bed is None:
            raise ValueError('Предварительная строка не связана с физической койкой карты.')
        active_occupancy = bed.active_occupancy
        bed.preview_rows.append(
            {
                **row,
                'unchanged': bool(
                    active_occupancy
                    and active_occupancy.resident.employee_id == row['employee_id']
                ),
            }
        )

    for bed in beds_by_id.values():
        bed.preview_rows.sort(
            key=lambda row: (
                shift_order.get(row['shift_type'], 2),
                row['employee_sort'],
                row['employee_id'],
            )
        )


def _employee_photo_url(employee):
    if not employee.photo:
        return ''
    try:
        return employee.photo.url
    except ValueError:
        return ''


def _resident_photo_url(resident):
    if resident.employee_id:
        return _employee_photo_url(resident.employee)
    if not resident.photo:
        return ''
    try:
        return resident.photo.url
    except ValueError:
        return ''


def _person_initials(full_name):
    parts = [part for part in str(full_name or '').split() if part]
    return ''.join(part[0].upper() for part in parts[:2])


def settlement_clerk_access_from_request(request, *, allow_admin=True):
    access_id = request.session.get('employee_access_id')
    if not access_id:
        return None
    role_codes = ('settlement_clerk', 'admin') if allow_admin else ('settlement_clerk',)
    access = (
        EmployeeAccess.objects
        .select_related('employee', 'role')
        .filter(
            id=access_id,
            is_active=True,
            status=EmployeeAccess.Status.ACTIVATED,
            employee__is_active=True,
            employee__status=Employee.Status.ACTIVE,
            role__is_active=True,
            role__code__in=role_codes,
        )
        .first()
    )
    if not access:
        return None
    session_state = role_session_state(request, access)
    if not session_state['authenticated'] or not session_state['is_active']:
        return None
    return access


class CurrentHousingWorkbookForm(forms.Form):
    workbook = forms.FileField(
        label='Файл Excel (.xlsx)',
        required=False,
        widget=forms.FileInput(attrs={'accept': '.xlsx'}),
    )
    as_of = forms.DateField(
        label='Дата расселения',
        widget=forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date'}),
    )

    def clean_workbook(self):
        workbook = self.cleaned_data['workbook']
        if workbook and (not workbook.name.casefold().endswith('.xlsx') or workbook.size > MAX_FILE_SIZE):
            raise ValidationError('Выберите файл .xlsx размером до 10 МБ.')
        return workbook


CURRENT_HOUSING_PREVIEW_SALT = 'settlement.current_housing.preview'
CURRENT_HOUSING_PREVIEW_MAX_AGE = 30 * 60
CURRENT_HOUSING_GROUPS = (
    ('applied', 'Перенесено на карту'),
    ('ready', 'Готово к переносу'),
    ('needs_resident', 'Нужна карточка жильца'),
    ('conflict', 'Требуется сверка'),
    ('interwatch', 'Межвахта'),
    ('outside', 'Вне выбранного периода'),
    ('duplicate', 'Дубли строк'),
    ('omitted', 'Исключено при сверке'),
    ('existing', 'Уже учтено на карте'),
)


def _housing_identity_choice(request, row, decision, command):
    # Exactly one source of identity per row, while retaining its place and dates.
    identity = {key: value for key, value in decision.items() if key not in ('employee_id', 'resident_id', 'external')}
    if command == 'external':
        values = _validated_external_resident_fields({
            key: request.POST.get(f'external_{key}:{row.source}', '')
            for key in ('resident_type', 'full_name', 'position_title', 'organization', 'phone', 'sex')
        })
        if values['resident_type'] not in (SettlementResident.ResidentType.CONTRACTOR,
                                          SettlementResident.ResidentType.BUSINESS_TRIP):
            raise ValidationError('Выберите «Командированный» или «Сотрудник подрядчика».')
        for field in ('full_name', 'position_title', 'organization', 'phone'):
            if len(values[field]) > SettlementResident._meta.get_field(field).max_length:
                raise ValidationError('Проверьте длину полей карточки жильца.')
        if not any(char.isdigit() for char in values['phone']):
            raise ValidationError('Укажите контактный телефон жильца.')
        if external_housing_card_exists(values):
            raise ValidationError('Такая карточка уже есть. Найдите её по ФИО или восстановите из архива.')
        return {**identity, 'external': values}

    kind, _, pk = request.POST.get('review_subject', '').partition(':')
    subject_id = forms.IntegerField(min_value=1, max_value=2**63 - 1).clean(pk)
    if kind == 'employee' and Employee.objects.filter(
        pk=subject_id, is_active=True, status=Employee.Status.ACTIVE,
    ).exists():
        return {**identity, 'employee_id': subject_id}
    if kind == 'resident' and SettlementResident.objects.filter(
        pk=subject_id, employee_id__isnull=True, status=SettlementResident.Status.ACTIVE,
    ).exists():
        return {**identity, 'resident_id': subject_id}
    raise ValidationError('Карточка больше недоступна. Выполните поиск заново.')


def _housing_review_row(groups, command, source):
    group_codes = ('conflict', 'existing') if command == 'interwatch' else ('conflict',)
    return next((row for code in group_codes for row in groups[code] if row.source == source), None)


def _housing_review_choice(request, groups, review, as_of):
    command, _, source = request.POST['review_action'].partition(':')
    if command == 'undo' and source in review:
        remaining = {key: value for key, value in review.items() if key != source}
        if 'interwatch_rows' in review[source]:
            previous = {
                key: value for key, value in review[source].items()
                if key not in ('interwatch_rows', 'interwatch_occupancy_id')
            }
            if previous:
                remaining[source] = previous
        return remaining
    row = _housing_review_row(groups, command, source)
    if row is None:
        raise ValidationError('Строка изменилась. Выберите её в обновлённом списке.')
    decision = dict(review.get(source, {}))
    if command == 'omit':
        decision = {'omit': True}
    elif command == 'interwatch':
        # Exclude the other current alternatives only when the subject is known.
        subject = row.placement_subject
        decision['interwatch_rows'] = sorted({source} | {
            entry.source
            for group in ('conflict', 'ready', 'needs_resident', 'existing')
            for entry in groups[group]
            if subject is not None and entry.placement_subject == subject
        })
        decision['interwatch_occupancy_id'] = interwatch_occupancy_id(row)
    elif command == 'keep' and (row.review_peers or (row.review_notes and not row.review_dates)):
        if row.review_peers:
            decision['peers'] = sorted(set(decision.get('peers', ())) | row.review_peers)
        if row.review_notes and not row.review_dates:
            decision['confirm'] = True
            for field in ('starts', 'ends'):
                if value := getattr(row, field):
                    decision[field] = value.isoformat()
    elif command == 'move':
        decision['bed_id'] = forms.IntegerField(
            min_value=1, max_value=2**63 - 1,
            error_messages={'required': 'Выберите комнату и койку.', 'invalid': 'Выберите койку из жилфонда.'},
        ).clean(request.POST.get('review_bed_id'))
        peers = set(decision.get('peers', ())) | row.review_peers
        decision['peers'] = sorted(
            entry.source for entries in groups.values() for entry in entries
            if entry.source in peers and row.match_identity and entry.match_identity == row.match_identity
        )
        decision['confirm'] = True
        if not row.review_dates:
            for field in ('starts', 'ends'):
                if value := getattr(row, field):
                    decision[field] = value.isoformat()
    elif command in ('identify', 'external') and row.review_identity:
        decision = _housing_identity_choice(request, row, decision, command)
    elif command == 'edit' and (row.review_identity or row.review_dates):
        number = request.POST.get(f'personnel_number:{source}', '').strip()
        if row.review_identity and number:
            matches = list(Employee.objects.filter(
                is_active=True, status=Employee.Status.ACTIVE, personnel_number__iexact=number,
            ).values_list('pk', flat=True)[:2])
            if len(matches) != 1:
                raise ValidationError('По этому табельному номеру нужна одна активная карточка сотрудника.')
            decision.pop('external', None)
            decision.pop('resident_id', None)
            decision['employee_id'] = matches[0]
        if row.review_dates:
            try:
                starts = date.fromisoformat(request.POST.get(f'starts:{source}', ''))
                ends = date.fromisoformat(request.POST.get(f'ends:{source}', ''))
            except ValueError as error:
                raise ValidationError('Укажите даты заезда и выезда.') from error
            if not starts <= as_of < ends:
                raise ValidationError('Дата расселения должна входить в период проживания.')
            decision.update(starts=starts.isoformat(), ends=ends.isoformat())
        if decision == review.get(source, {}):
            raise ValidationError('Укажите табельный номер сотрудника.')
    else:
        raise ValidationError('Это решение недоступно для выбранной строки.')
    return {**review, source: decision}


def _housing_draft_scope(request, access, draft):
    session_key = request.session.session_key or ''
    return {'access': access.pk, 'session': sha256(session_key.encode()).hexdigest(), 'revision': draft.revision}


def _housing_draft_from_open_preview(request, access, draft):
    token = request.POST.get('review_state')
    if not token or not request.session.session_key:
        return draft
    try:
        state = signing.loads(token, salt='settlement.current_housing.review', max_age=12 * 60 * 60)
    except signing.BadSignature:
        return draft
    scope = {
        'access': access.pk, 'session': sha256(request.session.session_key.encode()).hexdigest(),
        'workbook': draft.digest, 'filename': draft.filename, 'date': draft.as_of.isoformat(),
    }
    return draft.with_review(state['review']) if state.get('scope') == scope else draft


def _housing_draft_groups(draft, rows=None):
    if rows is None:
        rows = parse_current_housing_workbook(draft.workbook)
    return build_current_housing_preview(rows, draft.as_of, filename=draft.filename, review=draft.review)


def _housing_draft_report(request, access, context, draft, groups):
    applying = 'application' in context
    if not applying:
        placements = preview_placements(groups)
        releases = preview_releases(groups)
        if placements or releases:
            context['receipt'] = signing.dumps(
                {'scope': _housing_draft_scope(request, access, draft), 'placements': placements, 'releases': releases},
                salt=CURRENT_HOUSING_PREVIEW_SALT, compress=True,
            )
            context['applicable_count'] = len(placements)
            context['release_count'] = len(releases)
    context.update(draft=draft, as_of=draft.as_of, review_cases=housing_review_cases(groups['conflict']), report_groups=[
        {'code': code, 'label': label, 'rows': groups[code]}
        for code, label in CURRENT_HOUSING_GROUPS
        if code in groups and (code not in ('duplicate', 'omitted') or groups[code])
        and (not applying or code not in ('ready', 'needs_resident'))
    ])


def _apply_housing_draft(request, access, context, draft, rows):
    try:
        receipt = signing.loads(
            request.POST.get('receipt', ''), salt=CURRENT_HOUSING_PREVIEW_SALT,
            max_age=CURRENT_HOUSING_PREVIEW_MAX_AGE,
        )
    except signing.BadSignature:
        receipt = {}
    session_key = request.session.session_key or ''
    if (not session_key or receipt.get('scope') != _housing_draft_scope(request, access, draft)
            or not (receipt.get('placements') or receipt.get('releases'))):
        raise ValidationError('Предпросмотр изменился. Проверьте обновлённый список перед применением.')
    groups, created_residents, grant = apply_current_housing(
        rows, draft.as_of, confirmed=receipt['placements'], workbook_digest=draft.digest,
        access_id=access.pk, session_key=session_key, filename=draft.filename, review=draft.review,
        confirmed_releases=receipt.get('releases', {}),
    )
    store_control_session_credentials(request.session, owner_access_id=access.pk, grant=grant)
    context['application'] = {'placed': len(groups['applied']), 'residents': created_residents}
    context['released_count'] = len(groups['released'])
    review = dict(draft.review)
    for row in groups['applied']:
        if row.external_draft:
            decision = dict(review[row.source])
            decision.pop('external')
            decision['resident_id'] = row.applied_resident_id
            review[row.source] = decision
    return groups, draft.with_review(review) if review != draft.review else draft


def _current_housing_post(request, access, form, context, storage, saved):
    applying = request.POST.get('action') == 'apply'
    review_action = request.POST.get('review_action', '')
    submitted_revision = request.POST.get('draft_revision', '')
    as_of = form.cleaned_data['as_of']
    workbook = form.cleaned_data['workbook']
    draft = saved
    if workbook:
        candidate = CurrentHousingDraft.from_workbook(workbook.name, workbook.read(MAX_FILE_SIZE + 1), as_of)
        if not saved or (candidate.filename, candidate.digest, candidate.as_of) != (saved.filename, saved.digest, saved.as_of):
            draft = candidate if saved else _housing_draft_from_open_preview(request, access, candidate)
    elif saved and saved.as_of != as_of and not (applying or review_action):
        draft = CurrentHousingDraft.from_workbook(saved.filename, saved.workbook, as_of)
    if draft is None:
        form.add_error('workbook', 'Выберите Excel для начала сверки.')
        return
    revision_matches = submitted_revision == (saved.revision if saved else '')
    # An old page may still hold the same file after a release. It can check the
    # saved draft, but a different file needs the latest revision to replace it.
    old_preview = workbook and draft is saved and not submitted_revision and not (applying or review_action)
    if not revision_matches and not old_preview:
        raise ValidationError('Черновик обновился в другой вкладке. Показана последняя сохранённая версия.')
    if (applying or review_action) and draft is not saved:
        raise ValidationError('Файл или дата изменились. Сначала проверьте Excel.')
    try:
        rows = parse_current_housing_workbook(draft.workbook)
    except ValidationError as error:
        form.add_error('workbook', error)
        return
    if applying:
        groups, draft = _apply_housing_draft(request, access, context, draft, rows)
    else:
        groups = _housing_draft_groups(draft, rows)
        if review_action:
            command, _, source = review_action.partition(':')
            try:
                review = _housing_review_choice(request, groups, draft.review, draft.as_of)
                revised = draft.with_review(review)
                revised_groups = _housing_draft_groups(revised)
                if command == 'move':
                    moved = next((row for row in revised_groups['conflict'] if row.source == source), None)
                    if moved:
                        blockers = [issue for issue in moved.issues if issue in MANUAL_BED_BLOCKERS]
                        if blockers:
                            raise ValidationError(' '.join(blockers))
            except ValidationError as error:
                context['review_error'] = ' '.join(error.messages)
                context['review_source'] = source
            else:
                context['review_undone'] = command == 'undo'
                context['review_marked_interwatch'] = command == 'interwatch'
                if command != 'undo' and source in review:
                    context['last_review_source'] = source
                    context['last_review_name'] = _housing_review_row(groups, command, source).name
                draft, groups = revised, revised_groups
                context['review_saved'] = True
    if draft is not saved:
        storage.save(draft)
    _housing_draft_report(request, access, context, draft, groups)


def _housing_review_map_response(request, storage, source):
    try:
        with storage.locked():
            draft = storage.load()
        if not draft or request.GET.get('revision') != draft.revision:
            return JsonResponse({'message': 'Черновик изменился. Обновите страницу сверки.'}, status=409)
        groups = _housing_draft_groups(draft)
        row = next((entry for entry in groups['conflict'] if entry.source == source), None)
        if row is None:
            return JsonResponse({'message': 'Этот вопрос уже изменился. Обновите страницу сверки.'}, status=409)
        rooms, catalog, map_time = housing_review_map(groups, row, draft.as_of)
        _attach_occupancy_view(rooms, map_time)
        shift_labels = {
            bed.active_occupancy.pk: bed.tooltip_shift_label
            for room in rooms for bed in room.beds.all() if bed.active_occupancy
        }
        for room in catalog:
            for bed in room['beds']:
                for resident in bed['residents']:
                    resident['shift'] = shift_labels.get(resident['id'], resident['shift'])
        plan = render_to_string('settlement/_housing_review_map.html', {'dormitories': _dormitory_views(rooms)})
        return JsonResponse({
            'resident': row.name, 'origin': row.place, 'date': draft.as_of.strftime('%d.%m.%Y'),
            'personnel_number': row.personnel_number,
            'room_id': row.physical_room_id, 'rooms': catalog, 'plan': plan,
        })
    except (OSError, ValidationError):
        return JsonResponse({'message': 'Не удалось открыть карту. Попробуйте ещё раз.'}, status=503)


@never_cache
@require_http_methods(['GET', 'POST'])
def settlement_current_housing_import_view(request):
    access = settlement_clerk_access_from_request(request)
    if not access:
        next_url = urlencode({'next': reverse('settlement_current_housing_import')})
        return redirect(f'{reverse("clerk_login")}?{next_url}')

    storage = CurrentHousingDraftStorage(access.pk)
    if request.method == 'GET' and 'place_map' in request.GET:
        return _housing_review_map_response(request, storage, request.GET['place_map'])
    if request.method == 'GET' and 'identity_search' in request.GET:
        try:
            draft = storage.load()
        except OSError:
            return JsonResponse({'message': 'Не удалось открыть черновик.'}, status=503)
        if not draft or request.GET.get('revision') != draft.revision:
            return JsonResponse({'message': 'Черновик изменился. Обновите страницу сверки.'}, status=409)
        return JsonResponse({'results': search_housing_subjects(request.GET['identity_search'])})
    saved = None
    context = {'access': access, 'clerk_active_section': 'external-data'}
    status = 200
    posted = request.method == 'POST'
    form = CurrentHousingWorkbookForm(request.POST if posted else None, request.FILES if posted else None)
    context['form'] = form
    try:
        if posted or storage.path.exists():
            with storage.locked():
                saved = storage.load()
                context['draft'] = saved
                if posted and form.is_valid():
                    try:
                        _current_housing_post(request, access, form, context, storage, saved)
                    except ValidationError as error:
                        form.add_error(None, error)
                if saved and 'report_groups' not in context:
                    _housing_draft_report(request, access, context, saved, _housing_draft_groups(saved))
    except (OSError, ValidationError):
        context['draft_error'] = 'Не удалось открыть или сохранить черновик. Попробуйте ещё раз.'
        status = 503
    if not posted:
        form.initial['as_of'] = saved.as_of if saved else production_work_date()
    elif form.errors and status == 200:
        status = 400
    return render(request, 'settlement/clerk_housing_import.html', context, status=status)


@never_cache
@require_GET
def settlement_provisional_plan_view(request, period_id=None):
    access = settlement_clerk_access_from_request(request)
    if not access:
        return redirect(f'{reverse("clerk_login")}?{urlencode({"next": request.path})}')
    batches = ArrivalRosterRoutingBatch.objects.select_related(
        'watch_period__watch_composition', 'arrival_roster_version',
    ).filter(
        arrival_roster_version__status=ArrivalRosterVersion.Status.CONFIRMED,
        arrival_roster_version__superseded_at__isnull=True,
    )
    if period_id is None:
        period_ids = list(batches.order_by('watch_period_id').values_list('watch_period_id', flat=True).distinct()[:2])
        if len(period_ids) == 1:
            return redirect('settlement_provisional_plan', period_id=period_ids[0])
        return redirect('settlement_arrival_roster_routing')
    context = {'access': access, 'clerk_active_section': 'routing'}
    try:
        batch = batches.get(watch_period_id=period_id)
        readiness = build_arrival_roster_cohort_readiness(batch_id=batch.pk)
        rows = batch.rows.select_related(
            'employee', 'resident__employee__personnel_position', 'resident__employee__work_schedule',
        ).in_bulk()
        waiting = [
            (rows[item.routing_row_id].resident if item.routing_row_id else None, item.message)
            for item in readiness.blockers
        ]
        proposed = []
        exceptions = []
        if readiness.ready_members:
            result = resolve_ready_arrivals(batch=batch, readiness=readiness, rows=rows)
            residents = {row.resident_id: row.resident for row in rows.values()}
            beds = PhysicalBed.objects.select_related('room__dormitory').in_bulk(
                item.physical_bed_id for item in result.placements
            )
            proposed = [(residents[item.resident_id], str(beds[item.physical_bed_id])) for item in result.placements]
            exceptions = [(residents[item.resident_id], ' '.join(_auto_settlement_reason_label(code)
                          for code in item.reason_codes)) for item in result.unresolved]
        context.update(period=batch.watch_period, waiting=waiting, proposed=proposed, exceptions=exceptions)
    except (ArrivalRosterRoutingBatch.DoesNotExist, ArrivalRosterRoutingBatch.MultipleObjectsReturned):
        context['error'] = 'Для этой вахты требуется один актуальный утверждённый список заезда.'
    except ValidationError:
        context['error'] = 'Данные заезда требуют проверки. Откройте раздел «Готово к расселению» и повторите расчёт.'
    return render(request, 'settlement/provisional_plan.html', context)


@require_GET
def settlement_arrival_roster_routing_view(request):
    """Read-only ready-for-settlement queue for the clerk workplace."""
    access = settlement_clerk_access_from_request(request)
    if not access:
        next_url = urlencode({'next': reverse('settlement_arrival_roster_routing')})
        return redirect(f'{reverse("clerk_login")}?{next_url}')
    cohort_overview = build_arrival_roster_cohort_overview()
    cohort_ids_by_batch = dict(
        SettlementCohort._base_manager.filter(
            routing_batch_id__in=[item.batch_id for item in cohort_overview.batches],
            status=SettlementCohort.Status.APPROVED,
        ).values_list('routing_batch_id', 'pk')
    )
    preview_rows = []
    for item in cohort_overview.batches:
        cohort_id = cohort_ids_by_batch.get(item.batch_id) if item.is_created else None
        if cohort_id is not None:
            try:
                cohort = (
                    SettlementCohort._base_manager
                    .select_related(
                        'watch_period',
                        'watch_composition',
                        'routing_batch__arrival_roster_version',
                    )
                    .get(pk=cohort_id)
                )
                revalidate_routing_cohort_members(cohort=cohort)
            except (SettlementCohort.DoesNotExist, ValidationError):
                cohort_id = None
        preview_rows.append((item, cohort_id))
    return render(
        request,
        'settlement/arrival_roster_routing_queue.html',
        {
            'access': access,
            'routing_queue': settlement_clerk_arrival_roster_routing_queue(),
            'cohort_overview': cohort_overview,
            'cohort_preview_rows': tuple(preview_rows),
            'can_manage_routing': access.role.code == 'settlement_clerk',
            'clerk_active_section': 'routing',
        },
    )


def _routing_write_access(request):
    access = settlement_clerk_access_from_request(request)
    if not access:
        next_url = urlencode({'next': reverse('settlement_arrival_roster_routing')})
        return None, redirect(f'{reverse("clerk_login")}?{next_url}')
    if access.role.code != 'settlement_clerk':
        messages.info(request, 'Формирование состава и подготовка плана из очереди доступны в роли делопроизводителя.')
        return None, redirect('settlement_arrival_roster_routing')
    return access, None


@require_POST
def settlement_arrival_roster_create_cohort_view(request, batch_id):
    """Create one approved cohort from an exact routing batch."""
    access, response = _routing_write_access(request)
    if response is not None:
        return response

    try:
        create_approved_arrival_roster_cohort(
            batch_id=batch_id,
            actor_access_id=access.pk,
        )
    except ArrivalRosterCohortCreationError:
        messages.error(
            request,
            'Состав заезда не создан. Проверьте готовность данных и повторите попытку.',
        )
    else:
        messages.success(request, 'Утверждённый состав заезда создан.')
    return redirect('settlement_arrival_roster_routing')


@require_POST
def settlement_arrival_roster_create_preview_view(request, cohort_id):
    """Create a saved preview for the exact routing cohort from server context."""
    access, response = _routing_write_access(request)
    if response is not None:
        return response

    try:
        control_context = _auto_settlement_control_context(request, access)
        create_settlement_preview_run(
            cohort_id=cohort_id,
            control_context=control_context,
        )
    except ValidationError as error:
        _message, code = _validation_error_details(error)
        if code.startswith('settlement.control.'):
            clear_control_session_credentials(request.session)
        messages.error(
            request,
            'Предварительное расселение не подготовлено. '
            'Проверьте исходные данные и повторите попытку.',
        )
        return redirect('settlement_arrival_roster_routing')

    messages.success(request, 'Предварительное расселение подготовлено.')
    return redirect('settlement_map')


def _active_watch_crew(employee_ids, work_date):
    """Keep the incoming crew visible after check-in, until handover is published per role."""
    published_after_transfer = CrewPlan.objects.filter(
        role_id=OuterRef('role_id'), status=CrewPlanStatus.PUBLISHED,
        work_date__lte=work_date, published_at__gte=OuterRef('preparation_transferred_at'),
    )
    plans = CrewPlan.objects.filter(
        status=CrewPlanStatus.PREPARATION, housing_preparation__state=HousingPreparation.State.ACTIVE,
    ).filter(~Exists(published_after_transfer))
    slots = CrewPlanSlot.objects.filter(plan__in=plans).filter(
        Q(employee_id__in=employee_ids) | Q(secondary_employee_id__in=employee_ids)
    ).select_related('equipment__model', 'equipment__equipment_type')
    by_employee = defaultdict(list)
    for slot in slots:
        for pk in {slot.employee_id, slot.secondary_employee_id} - {None}:
            by_employee[pk].append(slot)
    return by_employee


def _employee_profiles(employees, *, moment, settlement_date=None):
    employees = list(employees)
    employee_ids = [employee.pk for employee in employees]
    equipment_by_employee = {}
    equipment_labels_by_shift = defaultdict(dict)
    published_assignments = defaultdict(list)
    shift_by_employee = {}

    if employee_ids:
        equipment_assignments = (
            EquipmentAssignment.objects.within_watch(moment)
            .filter(
                employee_id__in=employee_ids,
                status=AssignmentStatus.ACCEPTED,
                ended_at__isnull=True,
                shift__isnull=True,
                role__isnull=False,
                shift_type__isnull=False,
            )
            .select_related(
                'equipment',
                'equipment__equipment_type',
                'equipment__model',
                'source_crew_plan_slot__plan__role',
            )
            .order_by('employee_id', '-assigned_at', '-id')
        )
        for assignment in equipment_assignments:
            equipment_by_employee.setdefault(assignment.employee_id, assignment)
            equipment_labels_by_shift[assignment.employee_id].setdefault(
                assignment.shift_type, str(assignment.equipment),
            )
            if settlement_date and assignment.source_kind == EquipmentAssignment.SourceKind.DEPUTY_PUBLISHED_PLAN:
                plan = assignment.source_crew_plan_slot.plan
                if plan.status == CrewPlanStatus.PUBLISHED and plan.work_date < settlement_date:
                    published_assignments[assignment.employee_id].append(assignment)

        open_shifts = (
            EmployeeShift.objects
            .filter(employee_id__in=employee_ids, closed_at__isnull=True)
            .select_related(
                'equipment',
                'equipment__equipment_type',
                'equipment__model',
            )
            .order_by('employee_id', '-opened_at', '-id')
        )
        for shift in open_shifts:
            shift_by_employee.setdefault(shift.employee_id, shift)
            if shift.equipment_id:
                equipment_labels_by_shift[shift.employee_id].setdefault(
                    shift.shift_type, str(shift.equipment),
                )

    specializations = effective_specializations_by_employee_id(employees, as_of=settlement_date) if settlement_date else {}
    published_roles = set()
    published_slots = defaultdict(list)
    watch_crew = {}
    off_equipment = {}
    if settlement_date and employee_ids:
        off_equipment = {
            entry.employee_id: entry for entry in off_equipment_on(settlement_date, employee_ids=employee_ids)
        }
        watch_crew = _active_watch_crew(employee_ids, settlement_date)
        plans = dict(CrewPlan.objects.filter(
            work_date=settlement_date, status=CrewPlanStatus.PUBLISHED,
        ).values_list('pk', 'role__code'))
        published_roles.update(plans.values())
        slots = CrewPlanSlot.objects.filter(plan_id__in=plans).filter(
            Q(employee_id__in=employee_ids) | Q(secondary_employee_id__in=employee_ids)
        ).select_related('equipment__model', 'equipment__equipment_type')
        for slot in slots:
            for employee_id in {slot.employee_id, slot.secondary_employee_id} - {None}:
                published_slots[employee_id].append(slot)
    profiles = {}
    for employee in employees:
        specialization = specializations.get(employee.pk)
        work_category = legacy_work_category_for_specialization(specialization) if specialization else employee.work_category
        position = employee.personnel_position
        if position:
            needs_equipment = position.requires_equipment and position.settlement_category != PersonnelPosition.SettlementCategory.ITR
        else:
            needs_equipment = work_category in PRODUCTION_APP_ROLE_CODES and (not specialization or specialization.is_active)
        assignment = equipment_by_employee.get(employee.pk)
        slots = published_slots.get(employee.pk, [])
        if not slots:
            slots = [
                prior for prior in published_assignments[employee.pk]
                if prior.source_crew_plan_slot.plan.role.code not in published_roles
            ]
        shift = shift_by_employee.get(employee.pk)
        # A confirmed assignment or an open shift takes precedence over preparation.
        watch_slots = watch_crew.get(employee.pk) if not (slots or assignment or shift) else None
        has_plan = bool(slots or watch_slots) or (needs_equipment and work_category in published_roles)
        shift_type = (
            assignment.shift_type
            if assignment is not None
            else (shift.shift_type if shift is not None else '')
        )
        equipment = (
            assignment.equipment
            if assignment is not None
            else (shift.equipment if shift is not None else None)
        )
        position_label = (
            employee.personnel_position.name
            if employee.personnel_position_id
            else employee.position.strip()
        )
        equipment_label = str(equipment) if equipment is not None else ''
        profiles[employee.pk] = {
            'photo_url': _employee_photo_url(employee),
            'shift_label': DAY_NIGHT_LABELS.get(shift_type, UNKNOWN_LABEL),
            'position_label': position_label or UNKNOWN_LABEL,
            'work_label': (equipment_label if needs_equipment else position_label) or UNKNOWN_LABEL,
            'equipment_label': equipment_label,
            'equipment_by_shift': equipment_labels_by_shift.get(employee.pk, {}),
            'crew_slots': slots or watch_slots or [],
            'from_watch_crew': bool(watch_slots),
            'has_crew_data': has_plan,
            'requires_equipment': needs_equipment,
            'off_equipment': off_equipment.get(employee.pk),
            'work_date': settlement_date,
        }
    return profiles


def _next_watch_ids(board, queue, extension_ids, lists):
    """Never infer first-watch membership from a conflicting schedule during handover."""
    ids = verified_arrival_ids(queue or {}) | set(extension_ids or ())
    ids.update(seat['employee'] for seat in board.beds.values() if seat.get('employee'))
    ids.update(int(pk) for pk, decision in board.arrival_decisions.items() if decision['coming'] is not False)
    ids.update(person['id'] for person in lists['preparation_watch_people'])
    ids.update(person['id'] for group in lists['watch_lists'] for person in group['people'])
    return ids


def _live_watch_members(board, moment, queue, roster):
    """Return one housing list per employee, including unresolved placements."""
    outside = {person['id'] for person in preparation_watch_people(board, queue)}
    verified = verified_arrival_ids(queue)
    stays = EmployeeBedOccupancy.objects.filter(effective_occupancy_at_q(moment)).values_list(
        'physical_bed__stable_id', 'resident__employee_id',
    )
    occupied = dict(stays)
    placed = set(occupied.values())
    # A plan shown on the map is already allocated. A displaced employee still needs a bed.
    planned = {seat['employee'] for code, seat in board.beds.items()
               if seat.get('employee') and not seat.get('watch_stay') and code not in occupied}
    roster_ids = set(roster)
    if roster_ids:
        profiles = preparation_employee_profiles(board, roster_ids)
        composition = board.incoming_deputy.watch_composition_id if board.incoming_deputy else None
        roster_ids = {
            pk for pk, profile in profiles.items()
            if profile['watch_matches'] is True
            or (profile['watch_matches'] is None and composition and roster[pk] == composition)
        }
    if not board.pk:
        # The first outgoing watch has no arrival file. Only filter suggestions,
        # never its own explicit decisions or actual stays.
        outside -= board.next_ids
        roster_ids -= board.next_ids
    excluded = preparation_excluded_people(queue)
    waiting = (roster_ids | verified) - placed - planned - excluded
    groups = dict.fromkeys(outside - placed, 'outside')
    groups.update(dict.fromkeys(waiting, 'unsettled'))
    for key, decision in board.arrival_decisions.items():
        pk = int(key)
        if decision['coming'] is False:
            groups.pop(pk, None)
        elif decision['coming'] is None:
            # Keep explicit holds even if the schedule has changed since activation.
            reason = decision.get('housing_reason')
            groups[pk] = reason if reason in WATCH_GROUPS else 'defer'
    return groups


def _unsettled_employee_cards(moment, board=None):
    employees = list(unsettled_current_roster_employees(moment))
    groups, unresolved = {}, []
    if board:
        queue = (preparation_queue(board) or {}) if board.pk else {}
        groups = _live_watch_members(board, moment, queue, {e.pk: e.watch_composition_id for e in employees})
        for row in queue.get('rows', ()):
            if not row['employee'] or row['verify_identity']:
                # Keep the original arrival visible, but do not change a guessed employee's status.
                name, number = row['name'], row.get('excel_number') or ''
                unresolved.append({
                    'id': '', 'full_name': name, 'initials': _person_initials(name), 'personnel_number': number,
                    'position_label': 'Сверьте ФИО и табельный номер в списке заезда',
                    'live_group': 'unsettled', 'search_text': f'{name} {number}'.casefold(), 'can_hold': False,
                })
        employees = list(Employee.objects.filter(
            pk__in=groups, is_active=True, status=Employee.Status.ACTIVE,
        ).select_related('personnel_position', 'watch_composition').order_by('full_name', 'pk'))
    profiles = _employee_profiles(employees, moment=moment)
    return [
        {
            'id': employee.pk,
            'full_name': employee.full_name,
            'initials': _person_initials(employee.full_name),
            'personnel_number': employee.personnel_number,
            'position_label': profiles[employee.pk]['position_label'],
            'shift_label': profiles[employee.pk]['shift_label'],
            'has_shift': profiles[employee.pk]['shift_label'] != UNKNOWN_LABEL,
            'shift_filter': SHIFT_FILTER_VALUES.get(
                profiles[employee.pk]['shift_label'],
                '',
            ),
            'photo_url': profiles[employee.pk]['photo_url'],
            'watch_composition_label': employee.watch_composition.name if employee.watch_composition_id else '',
            'live_group': groups.get(employee.pk, 'unsettled'),
            'category_label': resident_profile_labels(employee)['category_label'],
            'can_hold': bool(board and not board.arrival_decisions.get(str(employee.pk), {}).get('coming')),
            'search_text': ' '.join(
                filter(
                    None,
                    (employee.full_name, employee.personnel_number),
                )
            ).casefold(),
        }
        for employee in employees
    ] + unresolved


def _resident_work_display(resident, occupancy, profile, *, from_excel):
    off = profile.get('off_equipment') if profile else None
    if off:
        shift = DAY_NIGHT_LABELS.get(off.shift_type) if off.work_date == profile['work_date'] else None
        work = ' · '.join(filter(None, (off.get_status_display(), off.location)))
        return {
            'shift_label': shift or UNKNOWN_LABEL,
            'tooltip_shift_label': ' · '.join((shift, 'по расстановке')) if shift else 'Смена требует уточнения',
            'work_label': work, 'work_caption': 'Статус', 'tooltip_work_label': work,
            'assignment_warning': '' if shift else 'Смена требует уточнения',
        }
    work_shift = occupancy.work_shift if occupancy else None
    recorded = DAY_NIGHT_LABELS.get(work_shift)
    shift = recorded or (profile['shift_label'] if profile else UNKNOWN_LABEL)
    tooltip_shift = shift
    has_crew = profile and profile['has_crew_data']
    slots = profile['crew_slots'] if has_crew else []
    if has_crew:
        shifts = {slot.shift_type for slot in slots}
        shift = DAY_NIGHT_LABELS.get(next(iter(shifts)), UNKNOWN_LABEL) if len(shifts) == 1 else UNKNOWN_LABEL
        tooltip_shift = shift
        if shift != UNKNOWN_LABEL:
            tooltip_shift += ' · по расстановке вахты' if profile['from_watch_crew'] else ' · по расстановке'
            if from_excel and recorded and recorded != shift:
                tooltip_shift += f', в Excel — {recorded.lower()}'
    elif from_excel:
        shift = recorded or UNKNOWN_LABEL
        tooltip_shift = f'{shift} · по Excel' if recorded else shift

    work = profile['work_label'] if profile else resident.organization or UNKNOWN_LABEL
    tooltip_work = resident.organization
    missing_equipment = False
    caption = 'Организация'
    if profile:
        show_equipment = profile['requires_equipment'] or profile['from_watch_crew']
        caption = 'Техника' if show_equipment else 'Должность'
        if show_equipment:
            equipment = str(slots[0].equipment) if len(slots) == 1 else ''
            if not equipment and not from_excel and not has_crew:
                equipment = (profile['equipment_by_shift'].get(work_shift)
                             if work_shift else profile['equipment_label'])
            missing_equipment = not equipment
            work = equipment or UNKNOWN_LABEL
            tooltip_work = f"Техника: {equipment or ('проверьте расстановку' if from_excel else 'не назначена')}"
        else:
            work = profile['position_label']
            tooltip_work = f'Должность: {work}'
    missing_shift = bool(profile) and shift == UNKNOWN_LABEL
    warning = ''
    if len(slots) > 1 and (missing_equipment or missing_shift):
        warning = 'Найдено несколько назначений'
    elif missing_equipment and missing_shift:
        warning = 'Не назначены техника и смена'
    elif missing_equipment:
        warning = 'Не назначена техника'
    elif missing_shift:
        warning = 'Не указана смена'

    return {
        'shift_label': shift, 'tooltip_shift_label': tooltip_shift,
        'work_label': work, 'work_caption': caption, 'tooltip_work_label': tooltip_work,
        'assignment_warning': warning,
    }


def _housing_work_by_resident(residents, occupancies, moment):
    """Use the current assignment for both views, retaining the recorded stay shift as a fallback."""
    profiles = _employee_profiles(
        (resident.employee for resident in residents if resident.employee_id),
        moment=moment,
        settlement_date=production_work_date(moment),
    )
    by_resident = {occupancy.resident_id: occupancy for occupancy in occupancies}
    imported_ids = current_housing_excel_occupancy_ids(occupancies)
    changes = watch_shifts_on(production_work_date(moment), employee_ids=profiles.keys(), moment=moment)
    result = {}
    for resident in residents:
        occupancy = by_resident.get(resident.pk)
        work = _resident_work_display(
            resident, occupancy, profiles.get(resident.employee_id),
            from_excel=bool(occupancy and occupancy.pk in imported_ids),
        )
        change = changes.get(resident.employee_id)
        if change:
            shift = WORK_SHIFT_LABELS[change.shift_type]
            profile = profiles.get(resident.employee_id) or {}
            equipment_shifts = {slot.shift_type for slot in profile.get('crew_slots', ())}
            if not equipment_shifts and profile.get('equipment_label'):
                equipment_shifts.add(SHIFT_FILTER_VALUES.get(profile['shift_label']))
            if not profile.get('off_equipment') and equipment_shifts.intersection(DAY_NIGHT_LABELS.keys() - {change.shift_type}):
                work['assignment_warning'] = 'Сверьте назначение техники с новой сменой'
            elif work['assignment_warning'] == 'Не назначены техника и смена':
                work['assignment_warning'] = 'Не назначена техника'
            elif work['assignment_warning'] in {'Смена требует уточнения', 'Не указана смена'}:
                work['assignment_warning'] = ''
            shift_source = 'до фактического выселения'
            if change.checkout_at:
                shift_source = f'до выезда {business_localtime(change.checkout_at):%d.%m.%Y %H:%M}'
            elif change.watch_period_id:
                shift_source = 'назначение на вахту'
            work.update(shift_label=shift, tooltip_shift_label=f'{shift} · {shift_source}',
                        shift_effective_on=change.effective_on.isoformat())
        if resident.employee_id:
            work.update(resident_profile_labels(resident.employee))
        else:
            work.update(category_label='Внешний жилец', position_label='')
        result[resident.pk] = work
    return result


def _clerk_map_occupancies(rooms):
    return [
        bed.active_occupancies[0]
        for room in rooms
        for bed in room.beds.all()
        if bed.active_occupancies
    ]


def _bed_stay_period(occupancy):
    start, end = occupancy_interval(occupancy)
    return {
        'start': business_localtime(start).strftime('%d.%m.%Y %H:%M'),
        'end': business_localtime(end).strftime('%d.%m.%Y %H:%M') if end else '',
    }


def _attach_occupancy_view(rooms, moment):
    occupancies = _clerk_map_occupancies(rooms)
    residents = [occupancy.resident for occupancy in occupancies]
    work_by_resident = _housing_work_by_resident(residents, occupancies, moment)
    extensions = approved_watch_extensions_on(
        production_work_date(moment), employee_ids={resident.employee_id for resident in residents if resident.employee_id},
    )

    exceptions = occupancy_category_exceptions(occupancy.pk for occupancy in occupancies)

    for room in rooms:
        room.occupied_bed_count = 0
        for bed in room.beds.all():
            occupancy = bed.active_occupancies[0] if bed.active_occupancies else None
            bed.active_occupancy = occupancy
            bed.preview_rows = []
            if occupancy is None:
                bed.occupant_name = UNKNOWN_LABEL
                bed.occupant_photo_url = ''
                bed.shift_label = UNKNOWN_LABEL
                bed.tooltip_shift_label = UNKNOWN_LABEL
                bed.work_label = UNKNOWN_LABEL
                bed.tooltip_work_label = ''
                bed.assignment_type_label = UNKNOWN_LABEL
                continue

            resident = occupancy.resident
            room.occupied_bed_count += 1
            bed.on_extension = resident.employee_id in extensions
            bed.stay_period = _bed_stay_period(occupancy)
            bed.occupant_name = resident.display_name
            bed.personnel_number = resident.personnel_number
            bed.category_exception = active_manual_placement_warning(
                occupancy=occupancy, room=room, recorded_reason=exceptions.get(str(occupancy.pk)),
                work=work_by_resident[resident.pk], moment=moment,
            )
            bed.occupant_initials = _person_initials(bed.occupant_name)
            bed.occupant_photo_url = _resident_photo_url(resident)
            for field, value in work_by_resident[resident.pk].items():
                setattr(bed, field, value)
            bed.assignment_type_label = occupancy.get_assignment_type_display()
        room.free_bed_count = len(room.beds.all()) - room.occupied_bed_count
    return extensions


def _room_view(room):
    blocks = defaultdict(list)
    for bed in room.beds.all():
        blocks[bed.block].append(bed)
    block_order = (
        (PhysicalBed.Block.ITR,)
        if room.room_type == PhysicalRoom.RoomType.ITR
        else (PhysicalBed.Block.A, PhysicalBed.Block.B)
    )
    room.view_blocks = [
        {
            'code': block,
            'label': dict(PhysicalBed.Block.choices)[block],
            'beds': blocks[block],
        }
        for block in block_order
    ]
    room.search_text = ' '.join(
        [
            f'КИС-{room.dormitory.number}',
            f'этаж {room.floor}',
            f'комната {room.number}',
            *(bed.stable_id for bed in room.beds.all()),
        ]
    ).lower()
    return room


def _floor_view(floor_number, rooms):
    left, right = {}, {}
    positions = room_map_positions(rooms)
    for room in rooms:
        side, position = positions[room.pk]
        row = left if side == PhysicalRoom.CorridorSide.LEFT else right
        row[position] = _room_view(room)
    row_count = max([*left.keys(), *right.keys()], default=0)
    return {
        'number': floor_number,
        'rooms': rooms,
        'rows': [
            {
                'left': left.get(position),
                'right': right.get(position),
            }
            for position in range(1, row_count + 1)
        ],
        'transferred_count': sum(room.is_transferred for room in rooms),
        'room_count': len(rooms),
        'occupied_beds': sum(room.occupied_bed_count for room in rooms),
    }


def _dormitory_views(rooms):
    by_dormitory = defaultdict(lambda: defaultdict(list))
    for room in rooms:
        by_dormitory[room.dormitory][room.floor].append(room)

    result = []
    for dormitory in sorted(
        by_dormitory,
        key=lambda item: (len(item.number), item.number),
    ):
        floors = by_dormitory[dormitory]
        dormitory_rooms = [
            room
            for floor_rooms in floors.values()
            for room in floor_rooms
        ]
        result.append({
            'model': dormitory,
            'label': f'КИС-{dormitory.number}',
            'floors': [
                _floor_view(floor_number, floors[floor_number])
                for floor_number in sorted(floors)
            ],
            'room_count': len(dormitory_rooms),
            'bed_count': sum(room.capacity for room in dormitory_rooms),
            'transferred_rooms': sum(
                room.is_transferred
                for room in dormitory_rooms
            ),
            'transferred_beds': sum(
                room.capacity
                for room in dormitory_rooms
                if room.is_transferred
            ),
            'occupied_beds': sum(
                room.occupied_bed_count
                for room in dormitory_rooms
                if room.is_transferred
            ),
            'free_beds': sum(
                room.free_bed_count
                for room in dormitory_rooms
                if room.is_transferred
            ),
        })
    return result


def settlement_login_view(request):
    from users.views import login_view

    admin_login = request.GET.get('role') == 'admin'
    previous_access = None
    previous_control = None
    if admin_login and request.method == 'POST':
        previous_access = settlement_clerk_access_from_request(request, allow_admin=False)
        if previous_access:
            try:
                previous_control = _settlement_write_control_context(request)
            except ValidationError:
                pass

    response = login_view(
        request,
        allowed_role_codes=('admin',) if admin_login else ('settlement_clerk', 'admin'),
        target_role_app=get_role_app('settlement_clerk'),
        forced_next_url=reverse('clerk_home'),
        allow_same_employee_multiple_active_roles=True,
    )
    if previous_control and response.status_code == 302:
        access = settlement_clerk_access_from_request(request)
        if access and access.role.code == 'admin' and access.employee_id == previous_access.employee_id:
            try:
                release_control_lease(
                    owner_access_id=previous_control.owner_access_id,
                    raw_session_key=previous_control.raw_session_key,
                    lease_token=previous_control.lease_token,
                    fencing_revision=previous_control.fencing_revision,
                    source='admin_sign_in',
                )
            except ValidationError:
                # Работа могла завершиться в другой вкладке до подтверждения PIN.
                pass
            clear_control_session_credentials(request.session)
    return response


def settlement_manifest_view(request):
    return role_app_manifest_response(request, 'settlement_clerk')


def settlement_service_worker_view(request):
    return role_app_service_worker_response(request, 'settlement_clerk')


@require_GET
def legacy_settlement_entry_view(request):
    return redirect('clerk_home')


@require_http_methods(['GET', 'POST'])
def legacy_settlement_login_view(request):
    if request.method == 'POST':
        return settlement_login_view(request)
    next_url = urlencode({'next': reverse('clerk_home')})
    return redirect(f'{reverse("clerk_login")}?{next_url}')


@require_GET
def legacy_settlement_service_worker_view(request):
    script = r'''
const LEGACY_CACHE_PREFIX = "settlement-clerk-shell-";
const CLERK_START_URL = "/clerk/";

self.addEventListener("install", event => {
  event.waitUntil(self.skipWaiting());
});

self.addEventListener("activate", event => {
  event.waitUntil(
    caches.keys()
      .then(keys => Promise.all(
        keys.filter(key => key.startsWith(LEGACY_CACHE_PREFIX))
          .map(key => caches.delete(key))
      ))
      .then(() => self.clients.matchAll({ type: "window", includeUncontrolled: true }))
      .then(clients => Promise.all(
        clients.map(client => {
          const clientUrl = new URL(client.url);
          return clientUrl.pathname.startsWith("/settlement/")
            ? client.navigate(CLERK_START_URL)
            : undefined;
        })
      ))
      .then(() => self.registration.unregister())
  );
});

self.addEventListener("fetch", event => {
  if (event.request.mode !== "navigate") return;
  const url = new URL(event.request.url);
  if (url.origin !== self.location.origin || !url.pathname.startsWith("/settlement/")) return;
  event.respondWith(Response.redirect(new URL(CLERK_START_URL, self.location.origin), 302));
});
'''.strip()
    response = HttpResponse(
        script,
        content_type='application/javascript; charset=utf-8',
    )
    response['Cache-Control'] = 'no-cache'
    response['Service-Worker-Allowed'] = '/settlement/'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


def _housing_rooms_with_occupancies(moment):
    return (
        PhysicalRoom.objects
        .select_related('dormitory')
        .prefetch_related(
            Prefetch(
                'beds',
                queryset=(
                    PhysicalBed.objects
                    .prefetch_related(
                        Prefetch(
                            'occupancies',
                            queryset=(
                                EmployeeBedOccupancy.objects
                                .filter(effective_occupancy_at_q(moment))
                                .select_related(
                                    'resident',
                                    'resident__employee',
                                    'resident__employee__personnel_position',
                                    'resident__employee__base_specialization__access_role',
                                )
                            ),
                            to_attr='active_occupancies',
                        )
                    )
                    .order_by('block', 'position')
                ),
            )
        )
        .order_by(
            'dormitory__number',
            'floor',
            'corridor_side',
            'side_position',
            'number',
        )
    )


def _clerk_map_rooms(moment):
    # T-029 m3 (review-8): на карте только собственный фонд, даже если
    # у арендованного общежития указан номер 5 или 6.
    return _housing_rooms_with_occupancies(moment).filter(
        dormitory__number__in=['5', '6'],
        dormitory__kind=Dormitory.Kind.OWN,
    )


def _clerk_map_extension_state(rooms, moment, *, cases=None):
    work_date = production_work_date(moment)
    occupancies = _clerk_map_occupancies(rooms)
    if cases is None:
        cases = approved_watch_extensions_on(
            work_date, employee_ids={row.resident.employee_id for row in occupancies if row.resident.employee_id},
        )
    entries = []
    for occupancy in occupancies:
        case = cases.get(occupancy.resident.employee_id)
        if case is None:
            continue
        bed = occupancy.physical_bed
        entries.append({
            'occupancy_id': occupancy.pk,
            'name': occupancy.resident.display_name,
            'personnel_number': occupancy.resident.personnel_number,
            'location': f'{bed.room} · {bed.get_block_display()}-{bed.position}',
            'ends_on': case.extension_end.strftime('%d.%m.%Y'),
            'expires_at': production_day_bounds(case.extension_end)[1].isoformat(),
        })
    return {
        'server_time': moment.isoformat(),
        'refresh_at': production_day_bounds(work_date)[1].isoformat(),
        'entries': entries,
    }


@never_cache
@require_GET
def settlement_clerk_extensions_view(request):
    if not settlement_clerk_access_from_request(request):
        return JsonResponse({'error': 'Нет доступа к расселению.'}, status=403)
    moment = timezone.now()
    return JsonResponse(_clerk_map_extension_state(list(_clerk_map_rooms(moment)), moment))


def _transferred_map_beds():
    return PhysicalBed.objects.filter(
        room__dormitory__number__in=['5', '6'],
        room__dormitory__kind=Dormitory.Kind.OWN,
        room__transfer_status=PhysicalRoom.TransferStatus.TRANSFERRED,
    )


@require_GET
@never_cache
def settlement_vacancies(request):
    if not settlement_clerk_access_from_request(request):
        return HttpResponse(status=403)
    moment = timezone.now()
    occupied = EmployeeBedOccupancy.objects.filter(effective_occupancy_at_q(moment))
    available = (
        _transferred_map_beds()
        .exclude(pk__in=occupied.values('physical_bed_id'))
        .exclude(pk__in=planned_blocked_bed_ids(moment=moment))
        .select_related('room__dormitory')
        .order_by('room__dormitory__number', 'room__floor', 'room__number', 'block', 'position')
    )
    rooms = {}
    for bed in available:
        row = rooms.setdefault(bed.room_id, {'room': bed.room, 'beds': []})
        row['beds'].append(bed)
    anchors = room_anchor_types_by_room(room_ids=rooms)
    floors = {}
    for room_id, row in rooms.items():
        kinds = anchors.get(room_id, frozenset())
        if kinds & {'reserve', 'service'}:
            continue
        room = row['room']
        if 'protected' in kinds:
            row['restriction'] = 'Защищённая'
        elif is_manual_only_room(room):
            row['restriction'] = 'ИТР'
        key = (room.dormitory.number, room.floor)
        floor = floors.setdefault(key, {'dormitory': key[0], 'number': key[1], 'rooms': [], 'count': 0})
        floor['rooms'].append(row)
        floor['count'] += len(row['beds'])
    return render(request, 'settlement/_vacancies.html', {'floors': floors.values()})


@require_GET
def settlement_map_assignments(request):
    if not settlement_clerk_access_from_request(request):
        return JsonResponse({'ok': False}, status=403)
    if request.GET.get('preparation'):
        from .crew_conflicts import preparation_work
        board = HousingPreparation.objects.filter(state=HousingPreparation.State.DRAFT).first()
        if not board or str(board.pk) != request.GET['preparation']:
            return JsonResponse({'error': 'Заезд изменился.'}, status=409)
        data = {'work': preparation_work(board), 'revision': board.revision}
        if request.GET.get('revision') != str(board.revision):
            data['beds_fingerprint'] = board.beds_fingerprint
            queue = preparation_queue(board)
            data['watch_people_rows'] = _preparation_watch_fragment(board, queue)
            if queue:
                data['remaining'] = queue['remaining']
                data['queue_rows'] = render_to_string(
                    'settlement/_preparation_queue_rows.html', {'preparation_queue': queue},
                )
        snapshot = JsonResponse(data)
        snapshot['Cache-Control'] = 'private, no-store'
        return snapshot
    moment = timezone.now()
    rooms = list(_clerk_map_rooms(moment))
    _attach_occupancy_view(rooms, moment)
    occupied_beds = [bed for room in rooms for bed in room.beds.all() if bed.active_occupancy]
    response = JsonResponse({
        'beds': {
            str(bed.active_occupancy.pk): {
                'shiftLabel': bed.shift_label, 'tooltipShiftLabel': bed.tooltip_shift_label,
                'shiftEffectiveOn': getattr(bed, 'shift_effective_on', ''),
                'categoryLabel': bed.category_label, 'jobLabel': bed.position_label,
                'workCaption': bed.work_caption, 'workLabel': bed.work_label, 'tooltipWorkLabel': bed.tooltip_work_label,
                'assignmentWarning': bed.assignment_warning, 'categoryException': bed.category_exception,
                'occupied': 'true', 'occupancyId': str(bed.active_occupancy.pk),
                'residentId': str(bed.active_occupancy.resident_id),
                'occupantId': str(bed.active_occupancy.resident.employee_id or ''),
                'occupantName': bed.occupant_name, 'personnelNumber': bed.personnel_number or '',
                'occupantPhotoUrl': bed.occupant_photo_url,
                'stayStart': bed.stay_period['start'], 'stayEnd': bed.stay_period['end'],
                'assignmentType': bed.active_occupancy.assignment_type,
                'assignmentTypeLabel': bed.assignment_type_label,
                'onExtension': 'true' if bed.on_extension else 'false',
            }
            for bed in occupied_beds
        },
        'bedOccupancies': {bed.stable_id: str(bed.active_occupancy.pk) for bed in occupied_beds},
    })
    response['Cache-Control'] = 'private, no-store'
    return response


@require_GET
@never_cache
def settlement_current_housing_export_view(request, *, export_format='xlsx'):
    if not settlement_clerk_access_from_request(request):
        return JsonResponse({'ok': False, 'error': 'Нет доступа к расселению.'}, status=403)
    moment = timezone.now()
    mode = request.GET.get('mode')
    # Даже из сохранённого плана действующей вахты в МАКС идут только реальные проживания.
    planned = mode in ('next', 'return') or (mode == 'watch' and export_format != 'text')
    rooms = list(_housing_rooms_with_occupancies(moment))
    draft = None
    if planned or export_format != 'text':
        context = preparation_context(
            rooms, employee_photo_url=_employee_photo_url, export_mode=mode if planned else 'watch',
            paired_export=export_format == 'xlsx',
        )
    if planned:
        draft = context['export']
        if not draft:
            return JsonResponse({'error': 'Подготовительная карта не создана.'}, status=404)
    if export_format == 'text':
        return JsonResponse({'text': build_housing_list_text(rooms, draft=draft)})
    filename = housing_export_filename(context, mode, moment)
    if not planned and context['export']:
        attach_current_plan(rooms, context['export'])
    if export_format == 'docx':
        return FileResponse(
            build_housing_word_export(rooms, draft=draft),
            content_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document',
            as_attachment=True,
            filename=f'{filename}.docx',
        )
    today = production_work_date(moment)
    if mode == 'watch':
        cases = approved_watch_extensions_on(
            today, employee_ids={seat['employee'] for seat in draft.beds.values() if seat.get('employee')},
        )
    else:
        cases = _attach_occupancy_view(rooms, moment)
    if mode in ('next', 'return') and context['saved']:
        attach_current_plan(rooms, context['saved'], place_attribute='other_watch_place')
    active_listed, _ = _watch_extension_people(context['active'], today)
    draft_listed, _ = _watch_extension_people(context['draft'], today)
    return FileResponse(
        build_current_housing_export(
            rooms, moment, context=context, mode=mode, active_listed=active_listed, draft_listed=draft_listed, cases=cases,
        ),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        filename=f'{filename}.xlsx',
    )


class PreviousHousingWorkbookForm(CurrentHousingWorkbookForm):
    arrivals = forms.FileField(
        label='Список заезда (.xlsx)', required=False,
        widget=forms.FileInput(attrs={'accept': '.xlsx'}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['as_of'].label = 'Дата прошлого расселения'
        self.fields['as_of'].required = False
        self.fields['workbook'].label = 'Прежние койки (.xlsx)'

    def clean_arrivals(self):
        arrivals = self.cleaned_data['arrivals']
        if arrivals and (not arrivals.name.casefold().endswith('.xlsx') or arrivals.size > MAX_FILE_SIZE):
            raise ValidationError('Выберите файл .xlsx размером до 10 МБ.')
        return arrivals

    def clean(self):
        data = super().clean()
        if not self.errors and not (data.get('arrivals') or data.get('workbook')):
            raise ValidationError('Выберите список заезда или файл с прежними койками.')
        return data


class PreparationExtensionWorkbookForm(CurrentHousingWorkbookForm):
    as_of = None
    workbook = forms.FileField(
        label='Список продлёнщиков (.xlsx)',
        widget=forms.FileInput(attrs={'accept': '.xlsx'}),
    )
    preparation_id = forms.IntegerField(min_value=1, widget=forms.HiddenInput)


def _lock_active_extensions(request, access):
    try:
        lock_settlement_write_lease(control_context=_auto_settlement_control_context(request, access), using='default')
    except ValidationError as exc:
        raise ValidationError(
            ' '.join(exc.messages) + ' Откройте «Расселение», нажмите «Начать работу» и вернитесь к продлёнщикам.'
        ) from exc


@never_cache
@require_GET
def settlement_extension_people_view(request, state, board_id):
    """Resolve the exact roster opened by the clerk, independently of the check-in and previous-map searches."""
    if not settlement_clerk_access_from_request(request):
        return JsonResponse({'error': 'Нет доступа к расселению. Войдите в систему заново.'}, status=403)
    if (state not in (HousingPreparation.State.DRAFT, HousingPreparation.State.ACTIVE)
            or not board_id.isascii() or not board_id.isdigit() or len(board_id) > 19 or not 0 < int(board_id) < 2**63):
        return JsonResponse({'error': 'Откройте список продлёнщиков с карты.'}, status=400)
    board = HousingPreparation.objects.filter(pk=int(board_id), state=state).first()
    if not board or request.GET.get('board_revision') != str(board.revision):
        return JsonResponse({'error': 'Вахта или план изменились. Откройте список заново с карты.'}, status=409)
    try:
        draft = preparation_extension_storage(board).load()
        if request.GET.get('revision') != (draft.revision if draft else ''):
            return JsonResponse({'error': 'Список продлёнщиков изменился. Обновите страницу.'}, status=409)
        arrivals = preparation_import_storage(board).load()
    except OSError:
        return JsonResponse({'error': 'Не удалось прочитать списки этой вахты. Повторите поиск.'}, status=503)
    people = search_housing_subjects(request.GET.get('q', ''), employees_only=True)
    if people:
        review = preparation_extension_review(board, draft, arrivals)
        excluded = excluded_arrival_ids(arrivals)
        for person in people:
            reason = extension_candidate_error(
                board, review, excluded, pk=int(person['id'].split(':')[1]), name=person['name'],
                number=person['personnel_number'], linking=request.GET.get('link') == '1',
            )
            person.update(can_pick=not reason, pick_reason=reason)
    return JsonResponse({'results': people})


@never_cache
@require_http_methods(['GET', 'POST'])
def next_housing_import_view(request):
    access = settlement_clerk_access_from_request(request)
    if not access:
        return redirect(f'{reverse("clerk_login")}?{urlencode({"next": request.get_full_path()})}')
    source = request.GET.get('source', '')
    board = HousingPreparation.objects.select_related('incoming_deputy').filter(state=HousingPreparation.State.DRAFT).first()
    if source == 'choose' and request.method == 'GET':
        return render(request, 'settlement/external_data.html', {
            'access': access, 'clerk_active_section': 'external-data', 'preparation': board,
            'next_watch_label': watch_label(board) if board else '',
        })
    action = request.POST.get('action') if request.method == 'POST' else None
    uploading = action == 'preview'
    form = PreviousHousingWorkbookForm(request.POST if uploading else None, request.FILES if uploading else None)
    uploading_extensions = action == 'preview_extensions'
    saving_dates = action == 'save_extension_dates'
    editing_extension = action in (
        'edit_extension', 'link_extension', 'ignore_extension', 'unignore_extension',
        'remove_extension', 'recover_extension', 'full_watch_extension',
    )
    changing_extension = editing_extension or action in ('cancel_extension', 'restore_extension', 'add_extension')
    if uploading_extensions or saving_dates or changing_extension:
        source = 'extensions'
    extension_url = reverse('next_housing_import') + '?source=extensions'
    active_extensions = 'active' in request.GET
    if active_extensions:
        if source != 'extensions' or (request.method == 'POST' and not (
            uploading_extensions or saving_dates or changing_extension
        )):
            return HttpResponse('Откройте список продлёнщиков с карты.', status=400)
        board = HousingPreparation.objects.select_related('incoming_deputy').filter(
            state=HousingPreparation.State.ACTIVE,
        ).first()
        if not board or request.GET['active'] != str(board.pk):
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return JsonResponse({'error': 'Вахта изменилась. Откройте список заново с карты.'}, status=409)
            return HttpResponse('Вахта изменилась. Откройте список с карты.', status=409)
        extension_url += f'&active={board.pk}'
    extension_form = PreparationExtensionWorkbookForm(
        request.POST if uploading_extensions else None,
        request.FILES if uploading_extensions else None,
        initial={'preparation_id': board.pk} if board else None, prefix='extension',
    )
    extension_draft = None
    extension_error = ''
    extension_status = 200
    try:
        if uploading_extensions and extension_form.is_valid():
            if not board or extension_form.cleaned_data['preparation_id'] != board.pk:
                if active_extensions:
                    raise ValidationError('Действующая вахта изменилась. Откройте список заново с карты.')
                raise ValidationError('Карта следующего заезда изменилась. Откройте свежий экран загрузки.')
            file = extension_form.cleaned_data['workbook']
            payload = file.read(MAX_FILE_SIZE + 1)
            rows = read_preparation_extensions(payload, board.arrival_from)
            extension_storage = preparation_extension_storage(board)
            with extension_storage.locked(), transaction.atomic():
                if active_extensions:
                    _lock_active_extensions(request, access)
                if not HousingPreparation.objects.select_for_update().filter(pk=board.pk, state=board.state).exists():
                    raise ValidationError('Вахта изменилась. Откройте список с карты.')
                previous = extension_storage.load()
                if request.POST.get('extension_revision', '') != (previous.revision if previous else ''):
                    raise ValidationError('Список продлёнщиков изменился. Проверьте его перед заменой Excel.')
                extension_storage.save(
                    CurrentHousingDraft.from_workbook(file.name, payload, board.arrival_from)
                    .with_review({'extensions': rows})
                )
            return redirect(extension_url)
    except ValidationError as exc:
        extension_error = ' '.join(exc.messages)
        extension_status = 400
    except OSError:
        extension_error = 'Не удалось сохранить список продлёнщиков. Повторите попытку.'
        extension_status = 503
    if board:
        try:
            extension_draft = preparation_extension_storage(board).load()
        except OSError:
            extension_error = extension_error or 'Не удалось открыть список продлёнщиков.'
            extension_status = 503
    legacy = CurrentHousingDraftStorage(access.pk, next_arrival=True)
    previous_storage = CurrentHousingDraftStorage(board.pk, previous=True) if board else legacy
    arrival_storage = preparation_import_storage(board) if board else legacy
    storage = previous_storage if source == 'previous' else arrival_storage
    saved_previous = None
    error = ''
    status = 200
    draft = None
    name = request.POST.get('name', '').strip()
    try:
        with storage.locked():
            draft = storage.load()
            if draft is None and board and source not in ('previous', 'extensions'):
                draft = legacy.load()
            if source == 'arrivals' and board:
                saved_previous = previous_storage.load()
            if saving_dates or changing_extension:
                if not board or request.POST.get('preparation_id') != str(board.pk):
                    raise ValidationError('Карта заезда изменилась. Откройте список заново с карты.')
                extension_storage = preparation_extension_storage(board)
                with extension_storage.locked(), transaction.atomic():
                    if active_extensions:
                        _lock_active_extensions(request, access)
                    current = HousingPreparation.objects.select_for_update().filter(
                        pk=board.pk, state=board.state,
                    ).first()
                    if not current:
                        raise ValidationError('Вахта изменилась. Откройте список заново с карты.')
                    latest = extension_storage.load()
                    if action == 'add_extension':
                        latest = add_extension_row(current, latest, draft, request.POST, access)
                        entry = latest.review['extensions'][-1]
                        extension_storage.save(latest)
                        message = f"В списке продлёнщиков · {entry['name']}"
                    elif editing_extension:
                        latest = edit_extension_row(current, latest, draft, request.POST, access)
                        extension_storage.save(latest)
                        message = {
                            'remove_extension': 'Строка перенесена в «Удалённые».',
                            'recover_extension': 'Строка возвращена в список.',
                            'full_watch_extension': 'Продление на всю вахту сохранено.',
                        }.get(action, 'Изменения сохранены в списке продлёнщиков.')
                    elif saving_dates:
                        latest, ready, placed = update_extension_dates(current, latest, draft, request.POST)
                        extension_storage.save(latest)
                        message = f'Даты сохранены. Сотрудников — {ready + placed}.'
                    else:
                        message = change_extension_status(current, latest, draft, request.POST, access)
                    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                        return JsonResponse({'message': message, 'html': render_to_string(
                            'settlement/_preparation_extensions.html', {
                                'preparation': current, 'extension_review': extension_list(current, latest, draft),
                                'extension_window': extension_window(current),
                            }, request=request,
                        )})
                messages.success(request, message)
                return redirect(extension_url)
            if uploading and form.is_valid():
                file = form.cleaned_data['workbook']
                arrivals = form.cleaned_data['arrivals']
                if source == 'previous' and not file:
                    raise ValidationError('Выберите Excel с прежним расселением.')
                if source == 'arrivals' and not arrivals:
                    raise ValidationError('Выберите Excel со списком заезда.')
                if arrivals and source == 'previous':
                    raise ValidationError('Откройте «Список заезда» для загрузки заезжающих.')
                if arrivals and not board:
                    raise ValidationError('Сначала создайте подготовительную карту в разделе «Следующий заезд».')
                as_of = form.cleaned_data['as_of']
                workbook, filename = b'', ''
                if file:
                    workbook, filename = file.read(MAX_FILE_SIZE + 1), file.name
                elif arrivals and saved_previous:
                    workbook, filename = saved_previous.workbook, saved_previous.filename
                    as_of = as_of or saved_previous.as_of
                if as_of is None:
                    as_of = preparation_snapshot_date(board) if board else production_work_date(timezone.now())
                candidate = CurrentHousingDraft.from_workbook(
                    arrivals.name if arrivals else file.name, workbook, as_of,
                )
                if arrivals:
                    review = build_preparation_import(
                        arrivals=arrivals.read(MAX_FILE_SIZE + 1), housing=workbook,
                        filename=filename, as_of=as_of,
                    )
                else:
                    review = next_housing_snapshot(candidate)
                # A verification opens a new review. Existing beds are never rewritten.
                storage.save(candidate.with_review(review))
                query = f'?source={source}' if source in ('arrivals', 'previous') else ('' if arrivals else '?previous=1')
                return redirect(reverse('next_housing_import') + query)
            if action in ('apply_to_preparation', 'save'):
                if not draft or request.POST.get('revision') != draft.revision:
                    raise ValidationError('Файл для сверки изменился. Проверьте открытый предпросмотр.')
                if action == 'apply_to_preparation':
                    if source == 'previous':
                        raise ValidationError('Сначала сверьте прежние койки со списком заезда.')
                    entries = (preparation_queue(board, draft)['ready']
                               if draft.review.get('guided') and board else draft.review['entries'])
                    added, skipped = fill_preparation_from_excel(
                        board_token=request.POST.get('preparation_revision'), entries=entries,
                    )
                    messages.success(request, f'Добавлено в план из Excel: {added}. Пропущено: {skipped}.')
                    next_url = reverse('settlement_map') + '?mode=next'
                    if board and draft.review.get('guided'):
                        board.refresh_from_db(fields=['beds'])
                        if preparation_queue(board, draft)['remaining']:
                            next_url += '#preparation-queue'
                    return redirect(next_url)
                if not draft.review['entries']:
                    raise ValidationError('На выбранную дату нет строк проживания.')
                name = forms.CharField(max_length=128).clean(name)
                template, created = store_watch_snapshot(draft.review, name, draft.as_of, timezone.now(), None, access)
                messages.success(request, 'Шаблон сохранён' if created else 'Этот шаблон уже сохранён')
                return redirect('settlement_watch_template_detail', template.pk)
    except ValidationError as exc:
        error = ' '.join(exc.messages)
        status = 400
    except OSError:
        error = 'Не удалось открыть или записать черновик. Повторите попытку.'
        status = 503
    if (changing_extension or saving_dates) and error and request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return JsonResponse({'error': error}, status=status)
    if draft and not draft.review.get('guided'):
        form.initial['as_of'] = draft.as_of
    if source == 'extensions' and error:
        extension_error = error if status == 400 else 'Не удалось прочитать или сохранить список. Повторите попытку.'
    recent = SettlementWatchTemplate.objects.filter(snapshot__source_kind='next_excel').defer('snapshot')[:20]
    # Keep the arrival queue in the page context when available. Do not retry
    # an absent or unreadable arrival file outside the lock on this page.
    queue = None if source == 'extensions' and draft is None else preparation_queue(board, draft)
    return render(request, 'settlement/next_housing_import.html', {
        'access': access, 'clerk_active_section': 'external-data', 'form': form, 'draft': draft,
        'import_source': source, 'saved_previous': saved_previous,
        'template_name': name or (draft.filename.rsplit('.', 1)[0][:128] if draft else ''),
        'recent': recent, 'error': error, 'preparation': board,
        'preparation_queue': queue,
        'already_prepared': queue['total'] - queue['remaining'] - len(queue['excluded']) - len(queue['held']) if queue else 0,
        'show_previous': source == 'previous' or request.GET.get('previous') == '1' or action in ('apply_to_preparation', 'save'),
        'show_upload': request.GET.get('upload') == '1' or uploading,
        'extension_form': extension_form, 'extension_error': extension_error,
        'show_extension_upload': request.GET.get('upload') == '1' or uploading_extensions,
        'extension_review': extension_list(board, extension_draft, draft) if board and source == 'extensions' else None,
        'extension_window': extension_window(board) if board and source == 'extensions' else None,
    }, status=400 if form.errors or extension_form.errors else max(status, extension_status))


def _watch_template_link(template):
    return {
        'name': template.name,
        'saved_at': business_localtime(template.saved_at).strftime('%d.%m.%Y %H:%M'),
        'url': reverse('settlement_watch_template_detail', args=[template.pk]),
    }


@require_http_methods(['GET', 'POST'])
@never_cache
def settlement_watch_templates_view(request):
    access = settlement_clerk_access_from_request(request)
    if not access:
        return JsonResponse({'error': 'Нет доступа к расселению.'}, status=403)
    planned = request.GET.get('mode') == 'next'
    if request.method == 'GET':
        if planned:
            draft = HousingPreparation.objects.filter(state=HousingPreparation.State.DRAFT).select_related('incoming_deputy').first()
            if draft is None:
                return JsonResponse({'error': 'Подготовительная карта не создана.'}, status=404)
            return JsonResponse({
                'work_date': draft.arrival_from.isoformat(), 'default_name': watch_label(draft),
                'preparation_revision': f'{draft.pk}:{draft.revision}',
                'periods': [], 'recent': [_watch_template_link(template) for template in
                    SettlementWatchTemplate.objects.filter(snapshot__source_kind='next_preparation').defer('snapshot')[:8]],
            })
        work_date = production_work_date(timezone.now())
        periods = list(active_template_periods(work_date))
        return JsonResponse({
            'work_date': work_date.isoformat(),
            'default_name': periods[0].name if len(periods) == 1 else f'Вахта {work_date:%d.%m.%Y}',
            'periods': [{'id': period.pk, 'name': period.name} for period in periods],
            'recent': [_watch_template_link(template) for template in
                       SettlementWatchTemplate.objects.exclude(snapshot__has_key='source_kind').defer('snapshot')[:8]],
        })

    try:
        payload = json.loads(request.body)
        if not isinstance(payload, dict) or not isinstance(payload.get('name'), str):
            raise ValueError
        name = forms.CharField(max_length=128).clean(payload['name'])
        period_id = payload.get('period_id')
        if period_id is not None and (type(period_id) is not int or period_id <= 0):
            raise ValueError
    except (ValueError, ValidationError):
        return JsonResponse({'error': 'Укажите название шаблона длиной до 128 символов.'}, status=400)

    if planned:
        with transaction.atomic():
            moment = timezone.now()
            rooms = list(_clerk_map_rooms(moment))
            draft = HousingPreparation.objects.select_for_update().filter(state=HousingPreparation.State.DRAFT).first()
            if draft is None or payload.get('preparation_revision') != f'{draft.pk}:{draft.revision}':
                return JsonResponse({'error': 'Подготовительная карта изменилась. Откройте свежую версию.'}, status=409)
            preparation_context(rooms, employee_photo_url=_employee_photo_url)
            template, created = save_preparation_template(rooms=rooms, draft=draft, moment=moment, name=name, access=access)
        return JsonResponse({
            'template': _watch_template_link(template), 'occupied_beds': template.snapshot['occupied_beds'],
            'marked_beds': template.snapshot['marked_beds'], 'created': created,
        }, status=201 if created else 200)

    with transaction.atomic():
        # Use the same shared lock as assignments to physical beds. Saving a
        # copy is available to clerks and admins even outside an open work session.
        ensure_control_lease()
        moment = timezone.now()
        work_date = production_work_date(moment)
        period = active_template_periods(work_date).filter(pk=period_id).first() if period_id else None
        if payload.get('work_date') != work_date.isoformat() or (period_id and period is None):
            return JsonResponse({'error': 'Вахта или рабочая дата изменилась. Откройте окно заново.'}, status=409)
        rooms = list(_clerk_map_rooms(moment))
        _attach_occupancy_view(rooms, moment)
        template, created = save_watch_template(
            rooms=rooms, moment=moment, name=name, watch_period=period, access=access,
        )
    return JsonResponse({
        'template': _watch_template_link(template),
        'occupied_beds': template.snapshot['occupied_beds'],
        'marked_beds': template.snapshot['marked_beds'],
        'created': created,
    }, status=201 if created else 200)


@require_GET
@never_cache
def settlement_watch_template_detail_view(request, template_id):
    access = settlement_clerk_access_from_request(request)
    if not access:
        return redirect(f'{reverse("clerk_login")}?{urlencode({"next": request.path})}')
    template = get_object_or_404(SettlementWatchTemplate.objects.select_related('watch_period'), pk=template_id)
    if template.snapshot.get('source_kind') == 'brigade_watch_archive':
        return redirect(f'{reverse("clerk_watch_arrivals")}?archive={template.pk}')
    return render(request, 'settlement/watch_template.html', {
        'access': access,
        'watch_template': template,
        'captured_at': business_localtime(template.saved_at),
    })


def _watch_extension_people(board, today):
    if not board:
        return (), []
    try:
        draft = preparation_extension_storage(board).load()
        arrivals = preparation_import_storage(board).load() if draft else None
        review = preparation_extension_review(board, draft, arrivals)
    except OSError:
        return (), None
    rows = review['rows'] if review else ()
    listed = [row for row in rows if row['listed'] and (not row['ends_on'] or row['ends_on'] >= today)]
    return listed, [row['person']['id'] for row in listed]


@require_GET
def settlement_map_view(request):
    access = settlement_clerk_access_from_request(request)
    if not access:
        next_url = urlencode({'next': reverse('clerk_home')})
        return redirect(f'{reverse("clerk_login")}?{next_url}')

    moment = timezone.now()
    project_checkin, project_error = None, ''
    if token := request.GET.get('arrival_project'):
        try:
            project_checkin = (
                housing_checkin_context(token) if token.startswith(CHECKIN_PREFIX) else project_checkin_context(token)
            )
        except ValidationError as error:
            project_error = ' '.join(error.messages)
    preview_requested = request.GET.get('preview') == '1'
    preview_form = AutoSettlementPreviewForm(
        request.GET if preview_requested else None,
        initial={'effective_date': production_work_date(moment)},
    )
    auto_settlement_preview = None
    if preview_requested and preview_form.is_valid():
        effective_date = preview_form.cleaned_data['effective_date']
        effective_moment, _ = production_day_bounds(effective_date)
        try:
            auto_settlement_preview = _auto_settlement_preview_context(
                build_auto_settlement_preview(effective_date=effective_moment)
            )
        except ValueError:
            preview_form.add_error(
                'effective_date',
                'Не удалось выполнить расчёт для указанной даты.',
            )
    rooms = list(_clerk_map_rooms(moment))
    extension_cases = _attach_occupancy_view(rooms, moment)
    # T-036 backend-23/24: бейджи комнат 36–38 на карте (резерв/защищённая);
    # типы якорей берутся одним пакетным запросом на все комнаты.
    anchor_types_by_room = room_anchor_types_by_room(
        room_ids=[room.pk for room in rooms]
    )
    for room in rooms:
        room.anchor_types = anchor_types_by_room.get(room.pk, frozenset())
    if auto_settlement_preview is not None:
        _attach_auto_settlement_preview(rooms, auto_settlement_preview)
    preview_key = request.GET.get('preview_next_plan')
    preparation = preparation_context(rooms, employee_photo_url=_employee_photo_url, preview_next=preview_key is not None)
    board = preparation['draft']
    next_map = board or preparation['returning']
    if preview_key is not None:
        # Never substitute a different watch after a concurrent activation.
        owner = board or preparation['active']
        if not next_map or not owner or preview_key != f'{owner.state}-{owner.pk}':
            return HttpResponse('Вахты изменились. Обновите карту.', status=409)
        return render(request, 'settlement/_preparation_map.html', {
            'board': next_map, 'dormitories': _dormitory_views(rooms), 'legend_prefix': 'incoming-',
        })
    queue = preparation_queue(board)
    today = production_work_date(moment)
    active_board = preparation['active']
    extension_rows, listed_extension_ids = _watch_extension_people(board, today)
    live_rows, live_extension_ids = _watch_extension_people(active_board, today)
    watch_extensions = _clerk_map_extension_state(rooms, moment, cases=extension_cases)
    active_extension_count = len(live_extension_ids) if live_extension_ids is not None else '—'
    if not active_board:
        active_extension_count = len(watch_extensions['entries'])
    next_lists = _preparation_watch_context(next_map, queue if board else {})
    live_board = active_board
    status_error = ''
    if not active_board and board:
        try:
            stored = CurrentHousingDraftStorage(board.pk, outgoing_watch=True).load()
            live_board = outgoing_watch_lists(
                board, stored, moment, saved=preparation['saved'],
                next_ids=_next_watch_ids(board, queue, listed_extension_ids, next_lists),
            )
        except OSError:
            status_error = 'Не удалось прочитать статусы действующей вахты. Обновите карту.'
    requested_extension = request.GET.get('extension_person')
    extension_pick = next((
        row['person'] for row in extension_rows
        if board and row['status'] == 'ready' and row['ends_on'] >= today
        and str(row['person']['id']) == requested_extension
    ), None) if requested_extension else None
    if extension_pick:
        employee = Employee.objects.select_related('personnel_position').filter(pk=extension_pick['id']).first()
        extension_pick = {**extension_pick, **resident_profile_labels(employee)} if employee else None
    if requested_extension and not extension_pick:
        messages.info(request, 'Проверьте список продлёнщиков. Для сотрудника уже выбрана койка или требуется уточнение.')
    dormitories = _dormitory_views(rooms)
    total_beds = sum(room.capacity for room in rooms)
    transferred_rooms = sum(room.is_transferred for room in rooms)
    transferred_beds = sum(
        room.capacity
        for room in rooms
        if room.is_transferred
    )
    occupied_beds = sum(
        room.occupied_bed_count
        for room in rooms
        if room.is_transferred
    )
    roster_resolution = current_roster_resolution(moment)
    unsettled_employees = [] if status_error else _unsettled_employee_cards(moment, live_board)
    live_counts = Counter(card['live_group'] for card in unsettled_employees)
    live_lists = [
        {'code': code, 'label': label, 'count': live_counts[code]}
        for code, label in {'outside': 'Вне списка заезда', **WATCH_GROUPS}.items()
    ] if live_board else []

    return render(
        request,
        'settlement/clerk_map.html',
        {
            'access': access,
            'dormitories': dormitories,
            'project_checkin': project_checkin,
            'project_checkin_error': project_error,
            'housing_watches': watch_map_context(moment, excel_template_id=request.GET.get('excel_template')),
            'housing_preparation': preparation,
            'next_map': next_map,
            'preparation_queue': queue,
            'listed_extension_ids': listed_extension_ids or [],
            'next_extensions': extension_rows,
            'active_extensions': live_rows,
            'active_extensions_available': live_extension_ids is not None,
            'next_extensions_available': listed_extension_ids is not None,
            'live_extension_ids': live_extension_ids or [],
            'live_board_id': (active_board or board).pk if live_board else None,
            'live_revision': live_board.revision if live_board else None,
            'live_status_error': status_error,
            'extension_pick': extension_pick,
            **next_lists,
            'clerk_admin_login_available': (
                access.role.code == 'settlement_clerk'
                and active_access_for_employee_role(access.employee, 'admin') is not None
            ),
            'watch_extensions': watch_extensions,
            'current_date': timezone.localdate(moment),
            'summary': {
                'rooms': len(rooms),
                'beds': total_beds,
                'transferred_rooms': transferred_rooms,
                'transferred_beds': transferred_beds,
                'occupied_beds': occupied_beds,
                'free_beds': transferred_beds - occupied_beds,
                'not_transferred_rooms': len(rooms) - transferred_rooms,
                'not_transferred_beds': total_beds - transferred_beds,
            },
            'assignment_type_choices': tuple(
                (value, label)
                for value, label in EmployeeBedOccupancy.AssignmentType.choices
                if value in NEW_SETTLEMENT_ASSIGNMENT_TYPES
            ),
            'unsettled_employees': unsettled_employees,
            'unsettled_employee_count': live_counts['unsettled'],
            'live_lists': live_lists,
            'active_extension_count': active_extension_count,
            'unsettled_roster_available': roster_resolution['has_unambiguous'],
            'unsettled_roster_ambiguous': roster_resolution['has_ambiguous'],
            'auto_settlement_preview_form': preview_form,
            'auto_settlement_preview': auto_settlement_preview,
            'auto_settlement_preview_requested': preview_requested,
            'clerk_active_section': 'settlement',
        },
    )


@require_POST
def settlement_preparation_create_view(request):
    access = settlement_clerk_access_from_request(request)
    if not access:
        return HttpResponse('Нет доступа к расселению.', status=403)
    form = PreparationSetupForm(request.POST)
    if form.is_valid():
        try:
            board = make_preparation(
                data=form.cleaned_data, access=access, previous_id=request.POST.get('previous_id'),
            )
        except ValidationError as error:
            messages.error(request, ' '.join(error.messages))
        else:
            if request.POST.get('next_step') == 'extensions':
                return redirect(reverse('next_housing_import') + '?source=extensions')
            if request.POST.get('next_step') == 'excel':
                return redirect(reverse('next_housing_import') + '?upload=1')
            if board.beds:
                messages.success(request, f'{watch_label(board)} · перенесено прежних мест — {len(board.beds)}.')
            else:
                messages.success(request, f'{watch_label(board)} · пустая карта готова.')
            if request.POST.get('previous_id'):
                params = {'mode': 'next'}
                target = request.POST.get('resume', '')
                if target in ('guests', 'outside', 'defer', 'sick', 'study', 'later', 'template'):
                    params['resume'] = target
                elif target.startswith('bed:') and len(target) <= 68:
                    params['resume'] = target
                return redirect(reverse('settlement_map') + '?' + urlencode(params))
    else:
        messages.error(request, ' '.join(message for field in form.errors.values() for message in field))
    return redirect(reverse('settlement_map') + '?mode=next')


def _preparation_watch_context(board, queue):
    available = []
    groups = {code: [] for code in WATCH_GROUPS}
    people = preparation_watch_people(board, queue)
    held = {row['employee']['id']: row['employee'] for row in (queue or {}).get('held', ())}
    if held:
        profiles = preparation_employee_profiles(board, held)
        people.extend({**person, **profiles.get(pk, {})} for pk, person in held.items())
    for person in people:
        decision = board.arrival_decisions.get(str(person['id']))
        if decision and decision['coming'] is None:
            reason = decision.get('housing_reason')
            groups[reason if reason in groups else 'defer'].append(person)
        else:
            available.append(person)
    return {
        'preparation_watch_people': available, 'pending_watch_people': groups['defer'],
        'watch_groups': WATCH_GROUPS,
        'watch_lists': [
            {'code': code, 'label': label, 'people': sorted(groups[code], key=lambda p: (p['name'], p['id']))}
            for code, label in WATCH_GROUPS.items()
        ],
    }


def _preparation_watch_fragment(board, queue):
    return render_to_string('settlement/_preparation_watch_lists.html', _preparation_watch_context(board, queue))


def _change_live_watch_status(request, access, board_id, employee, action):
    if len(employee) > 19 or str(int(employee)) != employee or int(employee) >= 2**63:
        return JsonResponse({'error': 'Проверьте сотрудника.'}, status=400)
    pk = int(employee)
    outgoing = request.POST.get('scope') == 'outgoing'
    expected_state = HousingPreparation.State.DRAFT if outgoing else HousingPreparation.State.ACTIVE
    board = get_object_or_404(HousingPreparation, pk=board_id, state=expected_state)
    storage = CurrentHousingDraftStorage(board.pk, outgoing_watch=True) if outgoing else preparation_import_storage(board)
    try:
        with storage.locked(), transaction.atomic():
            control = _auto_settlement_control_context(request, access)
            lock_settlement_write_lease(control_context=control, using='default')
            board = HousingPreparation.objects.select_for_update().get(pk=board.pk)
            if board.state != expected_state or (outgoing and HousingPreparation.objects.filter(
                state=HousingPreparation.State.ACTIVE,
            ).exists()):
                raise ValidationError('Действующая вахта изменилась. Обновите карту.')
            moment = timezone.now()
            if outgoing:
                next_queue = preparation_queue(board)
                _, extension_ids = _watch_extension_people(board, production_work_date(moment))
                board = outgoing_watch_lists(
                    board, storage.load(), moment,
                    next_ids=_next_watch_ids(board, next_queue, extension_ids, _preparation_watch_context(board, next_queue)),
                )
            if request.POST.get('revision') != str(board.revision):
                raise ValidationError('Действующая вахта изменилась. Обновите карту.')
            decision = board.arrival_decisions.get(employee)
            if decision and decision['coming'] is not None:
                raise ValidationError('Заезд уже отмечен в расстановке.')
            roster = dict(unsettled_current_roster_employees(moment).values_list('pk', 'watch_composition_id'))
            arrivals = None if outgoing else storage.load()
            queue = preparation_queue(board, arrivals) if arrivals else {}
            members = _live_watch_members(board, moment, queue or {}, roster)
            if (pk not in members or members[pk] != request.POST.get('group') or
                    not Employee.objects.filter(pk=pk, is_active=True, status=Employee.Status.ACTIVE).exists()):
                raise ValidationError('Список изменился. Обновите карту.')
            if action == 'return':
                if not decision:
                    raise ValidationError('Сотрудник уже возвращён.')
                del board.arrival_decisions[employee]
                queue = preparation_queue(board, arrivals) if arrivals else {}
                group = _live_watch_members(board, moment, queue or {}, roster).get(pk, '')
            else:
                board.arrival_decisions[employee] = {
                    'coming': None, 'housing_reason': action, 'actor': access.pk, 'at': moment.isoformat(),
                }
                group = action
            if outgoing:
                state = CurrentHousingDraft.from_workbook('', b'', board.arrival_from).with_review({
                    'decisions': board.arrival_decisions,
                })
                storage.save(state)
                board.revision = state.revision
            else:
                board.revision += 1
                board.save(update_fields=['arrival_decisions', 'revision'])
    except ValidationError as error:
        return JsonResponse({'error': ' '.join(error.messages)}, status=409)
    except OSError:
        return JsonResponse({'error': 'Список заезда недоступен. Повторите попытку.'}, status=503)
    return JsonResponse({'revision': board.revision, 'group': group})


@require_POST
def settlement_preparation_watch_status_view(request, board_id):
    access = settlement_clerk_access_from_request(request)
    if not access:
        return JsonResponse({'error': 'Нет доступа к расселению.'}, status=403)
    employee = request.POST.get('employee', '')
    action = request.POST.get('action')
    if action not in (*WATCH_GROUPS, 'return') or not (employee.isascii() and employee.isdecimal()):
        return JsonResponse({'error': 'Проверьте сотрудника и действие.'}, status=400)
    if request.POST.get('scope') in ('active', 'outgoing'):
        return _change_live_watch_status(request, access, board_id, employee, action)
    board = get_object_or_404(HousingPreparation, pk=board_id, state=HousingPreparation.State.DRAFT)
    storage = preparation_import_storage(board)
    try:
        # Keep the same import -> board lock order as the arrival queue.
        with storage.locked(), transaction.atomic():
            board = HousingPreparation.objects.select_for_update().get(pk=board.pk)
            if board.state != HousingPreparation.State.DRAFT or request.POST.get('revision') != str(board.revision):
                raise ValidationError('План изменился. Откройте свежий список на карте.')
            draft = storage.load()
            queue = preparation_queue(board, draft) if draft else {}
            decision = board.arrival_decisions.get(employee)
            if decision and decision['coming'] is not None:
                raise ValidationError('Заезд уже отмечен в расстановке.')
            if action == 'return' and not decision:
                raise ValidationError('Сотрудник уже возвращён. Проверьте список заезда.')
            if request.POST.get('arrival_key'):
                valid = queue and request.POST.get('arrival_revision') == queue['revision'] and any(
                    row['key'] == request.POST['arrival_key'] and row.get('watch_groups')
                    and str(row['employee']['id']) == employee for row in queue['rows']
                )
            else:
                context = _preparation_watch_context(board, queue or {})
                candidates = context['preparation_watch_people'] if not decision else (
                    p for group in context['watch_lists'] for p in group['people']
                )
                valid = any(str(p['id']) == employee for p in candidates)
            if not valid:
                raise ValidationError('Статус сотрудника изменился. Проверьте список заезда.')
            if action == 'return':
                del board.arrival_decisions[employee]
            else:
                board.arrival_decisions[employee] = {
                    'coming': None, 'housing_reason': action, 'actor': access.pk, 'at': timezone.now().isoformat(),
                }
            board.revision += 1
            board.save(update_fields=['arrival_decisions', 'revision'])
            queue = preparation_queue(board, draft) if draft else None
            fragment = _preparation_watch_fragment(board, queue or {})
            payload = {'watch_people_rows': fragment, 'revision': board.revision}
            if queue:
                payload.update(remaining=queue['remaining'], queue_rows=render_to_string(
                    'settlement/_preparation_queue_rows.html', {'preparation_queue': queue},
                ))
    except ValidationError as error:
        return JsonResponse({'error': ' '.join(error.messages)}, status=409)
    except OSError:
        return JsonResponse({'error': 'Не удалось прочитать список заезда. Повторите попытку.'}, status=503)
    return JsonResponse(payload)


@require_POST
def settlement_preparation_arrival_decision_view(request, board_id):
    if not settlement_clerk_access_from_request(request):
        return JsonResponse({'error': 'Нет доступа к расселению.'}, status=403)
    key, action = request.POST.get('key'), request.POST.get('action')
    if action not in ('exclude', 'restore') or not key or len(key) != 32:
        return JsonResponse({'error': 'Проверьте выбранную строку списка заезда.'}, status=400)
    board = get_object_or_404(HousingPreparation, pk=board_id, state=HousingPreparation.State.DRAFT)
    storage = preparation_import_storage(board)
    try:
        with storage.locked(), transaction.atomic():
            board = HousingPreparation.objects.select_for_update().get(pk=board.pk)
            draft = storage.load()
            if board.state != HousingPreparation.State.DRAFT or not draft or request.POST.get('revision') != draft.revision:
                raise ValidationError('Список заезда изменился. Обновите страницу.')
            queue = preparation_queue(board, draft)
            group = 'rows' if action == 'exclude' else 'excluded'
            if not queue or not any(row['key'] == key and not row.get('deputy_declined') for row in queue[group]):
                raise ValidationError('Строка изменилась. Откройте свежий список на карте.')
            excluded = set(draft.review.get('excluded_keys', ()))
            if action == 'exclude':
                excluded.add(key)
            else:
                excluded.remove(key)
            updated = draft.with_review({**draft.review, 'excluded_keys': sorted(excluded)})
            queue = preparation_queue(board, updated)
            queue_rows = render_to_string('settlement/_preparation_queue_rows.html', {'preparation_queue': queue})
            storage.save(updated)
    except ValidationError as error:
        return JsonResponse({'error': ' '.join(error.messages)}, status=409)
    except OSError:
        return JsonResponse({'error': 'Не удалось сохранить решение. Повторите попытку.'}, status=503)
    return JsonResponse({
        'remaining': queue['remaining'], 'queue_rows': queue_rows,
        'watch_people_rows': _preparation_watch_fragment(board, queue),
    })


def _change_active_seat(request, access, board_id, data):
    # A plan can be corrected without creating, moving or ending a stay.
    action = request.POST.get('action')
    code, source = data['bed'], data['source_bed']
    if (action not in ('move', 'release', 'shift') or bool(source) != (action == 'move')
            or source == code or data['employee'] or data['external_resident'] or data['arrival_key']):
        raise ValidationError('Проверьте действие и выбранные места.')
    with transaction.atomic():
        lock_settlement_write_lease(control_context=_auto_settlement_control_context(request, access), using='default')
        board = HousingPreparation.objects.select_for_update().filter(
            pk=board_id, state=HousingPreparation.State.ACTIVE,
        ).first()
        if not board or board.revision != data['revision'] or (source or code) not in board.beds:
            raise ValidationError('План изменился. Обновите карту.')
        codes = {source, code} if source else {code}
        ids = list(_transferred_map_beds().select_for_update(of=('self',)).filter(
            stable_id__in=codes, room__dormitory__is_active=True,
        ).order_by('pk').values_list('pk', flat=True))
        moment = timezone.now()
        if len(ids) != len(codes) or planned_blocked_bed_ids(bed_ids=ids, moment=moment, for_update=True):
            raise ValidationError('Место недоступно или зарезервировано.')
        seats = [board.beds[key] for key in codes if key in board.beds]
        employees = {seat['employee'] for seat in seats if seat.get('employee')}
        guests = {seat['external_resident'] for seat in seats if seat.get('external_resident')}
        if EmployeeBedOccupancy.objects.filter(effective_occupancy_at_q(moment)).filter(
            Q(physical_bed_id__in=ids) | Q(resident__employee_id__in=employees) | Q(resident_id__in=guests),
        ).exists():
            raise ValidationError('Жилец уже заселён или койка занята. Проверьте карту.')
        if Employee.objects.filter(pk__in=employees, is_active=True, status=Employee.Status.ACTIVE).count() != len(employees):
            raise ValidationError('Состав вахты изменился. Обновите карту.')
        if action == 'move':
            other = board.beds.get(code)
            board.beds[code] = board.beds.pop(source)
            if other:
                board.beds[source] = other
        elif action == 'shift':
            board.beds[code]['shift'] = data['shift']
        else:
            del board.beds[code]
        board.revision += 1
        board.save(update_fields=['beds', 'revision'])
    return JsonResponse({'revision': board.revision})


@require_POST
def settlement_preparation_bed_view(request, board_id):
    access = settlement_clerk_access_from_request(request)
    if not access:
        return JsonResponse({'error': 'Нет доступа к расселению.'}, status=403)
    form = PreparationBedForm(request.POST)
    if not form.is_valid():
        return JsonResponse({'error': 'Проверьте выбранного сотрудника, койку и смену.'}, status=400)
    data = form.cleaned_data
    try:
        if request.POST.get('scope') == 'active':
            return _change_active_seat(request, access, board_id, data)
        if data['arrival_key'] or data['employee']:
            board = get_object_or_404(HousingPreparation, pk=board_id, state=HousingPreparation.State.DRAFT)
            storage = preparation_import_storage(board)
            with storage.locked():
                board.refresh_from_db(fields=('revision', 'beds', 'state'))
                if board.state != HousingPreparation.State.DRAFT or board.revision != data['revision']:
                    raise ValidationError('Карта изменилась в другой вкладке. Обновите её и повторите.')
                draft = storage.load()
                queue = preparation_queue(board, draft) if draft else None
                if data['employee'] in preparation_excluded_people(queue):
                    raise ValidationError(PREPARATION_EXCLUDED_MESSAGE)
                if data['arrival_key']:
                    if not queue or queue['revision'] != data['arrival_revision']:
                        raise ValidationError('Список заезда изменился. Откройте свежий список на карте.')
                    item = next((row for row in queue['rows'] if row['key'] == data['arrival_key']), None)
                    if not item or (item['choices'] and not any(person['id'] == data['employee'] for person in item['choices'])):
                        raise ValidationError('Проверьте выбранного сотрудника в списке заезда.')
                board, person, source_person = assign_preparation_bed(board_id=board_id, data=data)
        else:
            board, person, source_person = assign_preparation_bed(board_id=board_id, data=data)
    except ValidationError as error:
        return JsonResponse({'error': ' '.join(error.messages)}, status=409)
    except OSError:
        return JsonResponse({'error': 'Не удалось открыть список заезда. Повторите попытку.'}, status=503)
    labels = newcomer_labels(employee_ids=[s['id'] for s in (person, source_person) if s and s['id']])
    for seat in (person, source_person):
        if seat and seat['id']:
            if labels.get(seat['id']):
                seat['newcomer'] = labels[seat['id']]
            seat['photo_url'] = _employee_photo_url(Employee.objects.get(pk=seat['id']))
    queue = preparation_queue(board)
    return JsonResponse({
        'seat': person, 'source_seat': source_person, 'revision': board.revision, 'assigned': len(board.beds),
        'beds_fingerprint': board.beds_fingerprint,
        'remaining': queue['remaining'] if queue else None,
        'watch_people_rows': _preparation_watch_fragment(board, queue),
        'queue_rows': render_to_string('settlement/_preparation_queue_rows.html', {'preparation_queue': queue}) if queue else '',
    })


class PreparationActivationForm(forms.Form):
    revision = forms.IntegerField(min_value=1)
    confirm = forms.BooleanField()


@never_cache
@require_GET
def settlement_turnover_view(request, board_id):
    if not settlement_clerk_access_from_request(request):
        return HttpResponse('Нет доступа к расселению.', status=403)
    state = request.GET.get('state')
    if state not in (HousingPreparation.State.ACTIVE, HousingPreparation.State.DRAFT) or board_id >= 2**63:
        return HttpResponse('Уточните вахту.', status=400)
    board = HousingPreparation.objects.filter(pk=board_id, state=state).first()
    if not board:
        return HttpResponse('Вахта изменилась. Обновите карту.', status=409)
    if state == HousingPreparation.State.DRAFT:
        from .housing_preparation import filter_plan_residents
        filter_plan_residents(board)
    try:
        review = turnover_review(board, timezone.now())
    except ValidationError as error:
        return HttpResponse(' '.join(error.messages), status=409, content_type='text/plain')
    except OSError:
        return HttpResponse('Не удалось проверить продления. Повторите сверку.', status=503)
    return render(request, 'settlement/_watch_turnover.html', {
        'review': review, 'board': board,
    })


@require_POST
def settlement_preparation_activate_view(request, board_id):
    access = settlement_clerk_access_from_request(request)
    if not access:
        return HttpResponse('Нет доступа к расселению.', status=403)
    action = request.POST.get('action', '')
    existing = action in ('check_in_active', 'turnover')
    if board_id >= 2**63 or action not in ('', 'check_in_active', 'turnover'):
        return HttpResponse('Недопустимое действие.', status=400)
    turnover = request.POST if action == 'turnover' or 'turnover_signature' in request.POST else None
    if turnover is None and any(key in request.POST for key in ('left_stay', 'arrived_bed', 'departure_board', 'wave_bed')):
        messages.error(request, 'Обновите карту и сверьте выезд перед активацией.')
        return redirect(reverse('settlement_map') + '?mode=next')
    if action == 'check_in_active' and turnover is not None:
        return HttpResponse('Откройте сверку мест.', status=400)
    try:
        form = PreparationActivationForm(request.POST)
        if not form.is_valid():
            raise ValidationError('Подтвердите активацию карты.')
        # Match the extension editor's lock order. No roster replacement during confirmation.
        with CurrentHousingDraftStorage(board_id, extensions=True).locked(), transaction.atomic():
            control = _auto_settlement_control_context(request, access)
            lock_settlement_write_lease(control_context=control, using='default')
            revision = form.cleaned_data['revision']
            if existing:
                board = reconcile_active_watch(board_id=board_id, revision=revision, access=access,
                                               turnover=turnover, control=control)
            else:
                board = activate_preparation(
                    board_id=board_id, revision=revision, access=access,
                    departure_board=request.POST.get('departure_board', ''), turnover=turnover, control=control,
                )
    except (ValidationError, OSError) as error:
        messages.error(request, ' '.join(error.messages) if isinstance(error, ValidationError)
                       else 'Не удалось проверить продления. Изменения не сохранены.')
        if action == 'turnover':
            return redirect('settlement_map')
        return redirect(reverse('settlement_map') + ('?mode=saved' if existing else '?mode=next'))
    stats = getattr(board, 'checkin_stats', None)
    if stats is not None:
        summary = f"{watch_label(board)} действует. Заселено {stats.get('created', 0)}, уже проживали {stats.get('existing', 0)}."
        if stats.get('transfers'):
            summary += f" Перевахтовка · подтверждено мест — {stats['transfers']}."
        if stats.get('departed'):
            summary += f" Оформлен выезд — {stats['departed']}."
        if stats.get('excluded'):
            summary += f" Пропущено по статусу — {stats['excluded']}."
        messages.success(request, summary)
        if board.checkin_problems:
            messages.warning(request, f"Откройте «Сверка мест» · пропущено {len(board.checkin_problems)}. "
                                      + ' · '.join(board.checkin_problems[:3]))
    return redirect('settlement_map')


class WatchHousingChangeForm(forms.Form):
    action = forms.ChoiceField(choices=[(value, value) for value in ('prepare', 'move', 'activate')])
    period = forms.IntegerField(min_value=1)
    revision = forms.IntegerField(min_value=0)
    template = forms.IntegerField(min_value=1, required=False)
    employee = forms.IntegerField(min_value=1, required=False)
    bed = forms.CharField(max_length=64, required=False)
    confirm = forms.BooleanField(required=False)


@require_POST
def settlement_housing_watch_change_view(request):
    access = settlement_clerk_access_from_request(request)
    if not access:
        return HttpResponse('Нет доступа к расселению.', status=403)
    mode = 'current' if request.POST.get('mode') == 'current' else 'next'
    form = WatchHousingChangeForm(request.POST)
    try:
        if not form.is_valid():
            raise ValidationError('Проверьте выбранное действие и обновите карту.')
        data = form.cleaned_data
        if data['action'] == 'activate' and not data['confirm']:
            raise ValidationError('Подтвердите активацию вахты.')
        mode, message = change_housing_watch(
            action=data['action'], period_id=data['period'], revision=data['revision'],
            template_id=data['template'], employee_id=data['employee'], bed_code=data['bed'],
            access=access, control=_auto_settlement_control_context(request, access),
        )
        messages.success(request, message)
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))
    return redirect(reverse('settlement_map') + '?' + urlencode({'mode': mode, 'housing_plan': 1}) + '#housing-watch-work')


@require_GET
def settlement_employee_search_view(request):
    if not settlement_clerk_access_from_request(request):
        return JsonResponse(
            {'ok': False, 'error': 'Нет доступа к расселению.'},
            status=403,
        )

    query = request.GET.get('q', '').strip()
    if len(query) < 2:
        return JsonResponse({'ok': True, 'results': []})

    moment = timezone.now()
    employees = list(
        unsettled_current_roster_employees(moment)
        .filter(
            Q(
                Q(full_name__icontains=query)
                | Q(personnel_number__icontains=query)
                | Q(position__icontains=query)
                | Q(personnel_position__name__icontains=query)
            ),
            settlement_resident__resident_type='EMPLOYEE',
            settlement_resident__status='ACTIVE',
        )
        .select_related('personnel_position', 'settlement_resident')
        .order_by('full_name', 'pk')[:12]
    )
    profiles = _employee_profiles(employees, moment=moment)
    return JsonResponse({
        'ok': True,
        'results': [
            {
                'id': employee.settlement_resident.pk,
                'resident_id': employee.settlement_resident.pk,
                'employee_id': employee.pk,
                'full_name': employee.full_name,
                'personnel_number': employee.personnel_number or UNKNOWN_LABEL,
                'shift_label': profiles[employee.pk]['shift_label'],
                'work_label': profiles[employee.pk]['work_label'],
                **resident_profile_labels(employee),
            }
            for employee in employees
        ],
    })


@require_GET
@never_cache
def settlement_employee_detail_view(request, employee_id):
    """Read-only operational card opened from an occupied bed on the map."""
    if not settlement_clerk_access_from_request(request):
        return JsonResponse(
            {'ok': False, 'error': 'Нет доступа к расселению.'},
            status=403,
        )

    employee = (
        Employee.objects
        .select_related(
            'personnel_position',
            'personnel_department',
            'work_schedule',
        )
        .filter(pk=employee_id)
        .first()
    )
    if employee is None:
        return JsonResponse(
            {'ok': False, 'error': 'Сотрудник не найден.'},
            status=404,
        )

    return JsonResponse({
        'ok': True,
        'employee': {
            **_employee_card_fields(employee),
            **_resident_stay_fields(resident_current_occupancy(timezone.now(), resident__employee=employee)),
        },
    })


def _resident_stay_fields(occupancy, *, editable=False):
    fields = {
        'residence': occupancy_residence_label(occupancy),
        'stay_period': _bed_stay_period(occupancy) if occupancy else None,
    }
    if not occupancy:
        return fields
    recorded = recorded_arrivals([occupancy]).get(occupancy.pk)
    arrival = business_localtime(recorded or occupancy.starts_at)
    fields['site_arrival'] = arrival.strftime('%d.%m.%Y %H:%M')
    if recorded and editable:
        fields['bed_handover'] = handover_summary(occupancy)
    if editable and can_edit_stay(occupancy):
        fields['stay_edit'] = {
            'occupancy_id': occupancy.pk,
            'version': resident_stay_version(occupancy, recorded),
            'start': arrival.isoformat(timespec='minutes')[:16],
            'bed_start': business_localtime(occupancy.starts_at).isoformat(timespec='minutes')[:16],
            'end': business_localtime(occupancy.ends_at).isoformat(timespec='minutes')[:16] if occupancy.ends_at else '',
            'end_editable': occupancy.assignment_type != EmployeeBedOccupancy.AssignmentType.TEMPORARY_UNAPPROVED,
            'end_required': occupancy.assignment_type == EmployeeBedOccupancy.AssignmentType.TEMPORARY,
            'checkout_reason_required': occupancy.assignment_type == EmployeeBedOccupancy.AssignmentType.TEMPORARY_UNAPPROVED,
        }
    return fields


def _employee_card_fields(employee):
    return {
        'id': employee.pk,
        'full_name': employee.full_name,
        'personnel_number': employee.personnel_number or UNKNOWN_LABEL,
        'position': (
            employee.personnel_position.name
            if employee.personnel_position_id
            else employee.position or UNKNOWN_LABEL
        ),
        'settlement_category_label': (
            employee.personnel_position.settlement_category_label
            if employee.personnel_position_id
            else PersonnelPosition.SettlementCategory.UNCLASSIFIED.label
        ),
        'department': employee.department_label or UNKNOWN_LABEL,
        'work_schedule': employee.work_schedule_label or UNKNOWN_LABEL,
        'brigade': employee.get_brigade_number_display() or UNKNOWN_LABEL,
        'sex': employee.get_sex_display(),
        'phone': employee.phone or UNKNOWN_LABEL,
    }


def _resident_card_payload(resident):
    fields = _external_resident_payload(resident) if resident.is_external else _employee_card_fields(resident.employee)
    editable = resident.status == SettlementResident.Status.ACTIVE
    moment = timezone.now()
    occupancy = resident_current_occupancy(moment, resident=resident)
    work = _housing_work_by_resident([resident], [occupancy] if occupancy else [], moment)[resident.pk]
    return {
        **fields,
        **_resident_stay_fields(occupancy, editable=editable),
        'work_assignment': work,
        'watch_shift_edit': (
            watch_shift_editor(resident.employee, production_work_date(moment), occupancy=occupancy, moment=moment)
            if editable and resident.employee_id else None
        ),
        'id': resident.pk,
        'personnel_number': resident.personnel_number,
        'is_external': resident.is_external,
        'editable': editable,
        'revision': resident.revision,
        'housing_note': resident.housing_note,
    }


def _record_completed_stay(board, occupancy):
    # A manually settled resident may still have an unlinked plan seat. Retain
    # the plan as history without offering that person for check-in again.
    if not board:
        return None
    seat = board.beds.get(occupancy.physical_bed.stable_id)
    if seat and not seat.get('watch_stay') and (
        (occupancy.resident.employee_id and seat.get('employee') == occupancy.resident.employee_id)
        or seat.get('external_resident') == occupancy.resident_id
    ):
        seat['watch_stay'] = occupancy.pk
        board.revision += 1
        board.save(update_fields=['beds', 'revision'])
    return board.revision


@require_http_methods(['GET', 'POST'])
@never_cache
def settlement_resident_detail_view(request, resident_id):
    if not settlement_clerk_access_from_request(request):
        return JsonResponse({'ok': False, 'error': 'Нет доступа к расселению.'}, status=403)
    resident = SettlementResident.objects.select_related(
        'employee__personnel_position', 'employee__personnel_department', 'employee__work_schedule',
    ).filter(pk=resident_id).first()
    if resident is None:
        return JsonResponse({'ok': False, 'error': 'Карточка жильца не найдена.'}, status=404)
    checked_out = None
    if request.method == 'POST':
        try:
            payload = _external_resident_request_payload(request)
            revision = payload.pop('revision', None)
            stay = payload.pop('stay', None)
            checkout = payload.pop('checkout', None)
            if checkout is not None and (
                not isinstance(stay, dict) or not isinstance(checkout, dict)
                or set(checkout) != {'at', 'reason', 'confirmed'} or checkout['confirmed'] is not True
                or not isinstance(checkout['at'], str) or not isinstance(checkout['reason'], str)
            ):
                raise ValidationError('Укажите время выезда и подтвердите освобождение койки.')
            watch_shift = payload.pop('watch_shift', None)
            if watch_shift is not None:
                if (
                    not isinstance(watch_shift, dict)
                    or set(watch_shift) != {'watch_id', 'expected_revision', 'effective_on', 'shift_type'}
                    or (watch_shift['watch_id'] is not None and type(watch_shift['watch_id']) is not int)
                    or type(watch_shift['expected_revision']) is not int
                    or not isinstance(watch_shift['effective_on'], str)
                    or not isinstance(watch_shift['shift_type'], str)
                ):
                    raise ValidationError('Некорректные данные рабочей смены.')
                watch_shift['effective_on'] = forms.DateField(label='Дата начала смены').clean(watch_shift['effective_on'])
            fields = {'housing_note': forms.CharField(label='Заметка', max_length=3000, required=False)}
            if resident.is_external:
                fields.update({
                    'full_name': forms.CharField(label='ФИО', max_length=255),
                    'organization': forms.CharField(label='Организация', max_length=255),
                    'position_title': forms.CharField(label='Должность', max_length=255, required=False),
                    'phone': forms.CharField(label='Телефон', max_length=64, required=False),
                    'external_personnel_number': forms.CharField(label='Табельный номер', max_length=64, required=False),
                    'sex': forms.ChoiceField(label='Пол', choices=[('male', 'Мужской'), ('female', 'Женский')]),
                })
            if any(key not in fields or not isinstance(value, str) for key, value in payload.items()):
                raise ValidationError('Переданы недопустимые поля карточки.')
            updates = {}
            for key, value in payload.items():
                try:
                    updates[key] = fields[key].clean(value)
                except ValidationError as error:
                    raise ValidationError(f'{fields[key].label}. {error.messages[0]}') from error
            control = _settlement_write_control_context(request)
            with transaction.atomic():
                if checkout is not None:
                    lock_settlement_write_lease(control_context=control, using='default')
                    board = HousingPreparation.objects.select_for_update().filter(
                        state=HousingPreparation.State.ACTIVE,
                    ).first()
                if stay is not None:
                    if (
                        not isinstance(stay, dict) or set(stay) - {'handover'} != {'occupancy_id', 'version', 'start', 'end'}
                        or ('handover' in stay and not isinstance(stay['handover'], dict))
                        or type(stay['occupancy_id']) is not int or stay['occupancy_id'] <= 0
                        or any(not isinstance(stay[key], str) for key in ('version', 'start', 'end'))
                    ):
                        raise ValidationError('Некорректные данные срока проживания.')
                    update_resident_stay(
                        resident_id=resident.pk, occupancy_id=stay['occupancy_id'],
                        version=stay['version'], starts_at=stay['start'], ends_at=stay['end'],
                        control_context=control, handover=stay.get('handover'),
                    )
                resident = update_resident_card(
                    resident_id=resident.pk, expected_revision=revision, control_context=control, watch_shift=watch_shift, **updates,
                )
                if checkout is not None:
                    occupancy = release_resident_from_bed(
                        occupancy_id=stay['occupancy_id'], control_context=control,
                        actual_end=checkout['at'], reason=checkout['reason'],
                    )
                    checked_out = {
                        'at': business_localtime(occupancy.terminated_at).strftime('%d.%m.%Y %H:%M'),
                        'board_revision': _record_completed_stay(board, occupancy),
                    }
        except ValidationError as error:
            _, code = _validation_error_details(error)
            code = code or ''
            if code.startswith('settlement.control.'):
                return _control_error_response(request, error)
            status = 409 if code in (
                'settlement.resident.stale_revision', 'settlement.resident.archived', 'watch_shift_stale',
                'settlement.manual.occupancy_stale', 'settlement.manual.occupancy_not_found',
                'settlement.bed.interval_overlap', 'settlement.employee.interval_overlap',
            ) else 400
            body = {'ok': False, 'error': ' '.join(error.messages)}
            if hasattr(error, 'stay_conflict'):
                body['stay_conflict'] = error.stay_conflict
            return JsonResponse(body, status=status)
    card = _resident_card_payload(resident)
    if checked_out:
        card['checked_out'] = checked_out
    return JsonResponse({'ok': True, 'resident': card})


def _validation_error_details(error):
    if hasattr(error, 'error_list') and error.error_list:
        item = error.error_list[0]
        return item.message, item.code
    return str(error), 'settlement_validation_error'


def _control_access_denied_response(request):
    clear_control_session_credentials(request.session)
    return JsonResponse(
        {
            'ok': False,
            'status': 'free',
            'error': 'Нет доступа к управлению расселением.',
            'code': 'settlement.control.invalid_access',
        },
        status=403,
    )


def _control_error_response(request, error):
    message, code = _validation_error_details(error)
    short_code = code.rsplit('.', 1)[-1]
    clear_control_session_credentials(request.session)
    return JsonResponse(
        {
            'ok': False,
            'status': 'free' if short_code in {'not_held', 'expired'} else 'busy',
            'error': message,
            'code': code,
        },
        status=(
            403
            if short_code in {'invalid_access', 'inactive_access', 'invalid_role'}
            else 409
        ),
    )


def _control_credentials_for_access(request, access):
    credentials = control_session_credentials_from_session(request.session)
    if credentials.owner_access_id != access.pk:
        raise ValidationError(
            'Серверная сессия не владеет управлением расселением.',
            code='settlement.control.session_mismatch',
        )
    return credentials


def _settlement_write_control_context(request):
    credentials = control_session_credentials_from_session(request.session)
    owner_access_id = request.session.get('employee_access_id')
    raw_session_key = request.session.session_key
    if not raw_session_key:
        raise ValidationError(
            'Управление расселением свободно.',
            code='settlement.control.not_held',
        )
    if credentials.owner_access_id != owner_access_id:
        raise ValidationError(
            'Серверная сессия не владеет управлением расселением.',
            code='settlement.control.session_mismatch',
        )
    return SettlementControlWriteContext(
        owner_access_id=owner_access_id,
        raw_session_key=raw_session_key,
        lease_token=credentials.lease_token,
        fencing_revision=credentials.fencing_revision,
    )


def _auto_settlement_json_payload(request):
    try:
        payload = json.loads(request.body or b'{}')
    except (TypeError, ValueError) as error:
        raise ValidationError(
            'Некорректные данные запроса.',
            code='settlement.auto.invalid_payload',
        ) from error
    if not isinstance(payload, dict):
        raise ValidationError(
            'Некорректные данные запроса.',
            code='settlement.auto.invalid_payload',
        )
    return payload


def _auto_settlement_positive_id(payload, key):
    value = payload.get(key)
    if isinstance(value, bool):
        value = None
    try:
        value = int(value)
    except (TypeError, ValueError) as error:
        raise ValidationError(
            'Не указан объект авторасселения.',
            code='settlement.auto.invalid_identifier',
        ) from error
    if value < 1:
        raise ValidationError(
            'Не указан объект авторасселения.',
            code='settlement.auto.invalid_identifier',
        )
    return value


def _auto_settlement_error_payload(error):
    message, code = _validation_error_details(error)
    params = {}
    if hasattr(error, 'error_list') and error.error_list:
        params = error.error_list[0].params or {}
    return {
        'ok': False,
        'error': message,
        'code': code,
        'details': {
            key: value
            for key, value in params.items()
            if key in {'manual_occupancy_count', 'skipped_rows'}
        },
    }


def _auto_settlement_control_context(request, access):
    context = _settlement_write_control_context(request)
    if context.owner_access_id != access.pk:
        raise ValidationError(
            'Серверная сессия не владеет управлением расселением.',
            code='settlement.control.session_mismatch',
        )
    return context


def _auto_settlement_cohort_payload(cohort):
    period = cohort.watch_period
    return {
        'id': cohort.pk,
        'version': cohort.version,
        'member_count': cohort.members.count(),
        'watch_period': {
            'id': period.pk,
            'name': period.name,
            'starts_on': period.starts_on.isoformat(),
            'ends_on': period.ends_on.isoformat(),
        },
    }


def _auto_settlement_resident_payload(resident):
    return {
        'id': resident.pk,
        'name': resident.display_name,
        'personnel_number': resident.personnel_number,
        'kind': 'internal' if resident.employee_id else 'external',
        'kind_label': 'Внутренний' if resident.employee_id else 'Внешний',
        'organization': '' if resident.employee_id else (resident.organization or ''),
    }


def _auto_settlement_application_payload(application, unresolved_count):
    action_counts = Counter(
        application.occupancy_items.values_list('action', flat=True)
    )
    snapshot = application.result_snapshot or {}
    skipped_rows = snapshot.get('skipped_rows', [])
    skipped_numbers = {
        row.pk: row.personnel_number
        for row in SettlementResident.objects.filter(
            pk__in={row.get('resident_id') for row in skipped_rows if row.get('resident_id')},
        ).select_related('employee')
    }
    return {
        'applied_at': application.applied_at.isoformat(),
        'actor': application.applied_by_access.employee.full_name,
        'created': action_counts.get('created', 0),
        'reused': action_counts.get('reused', 0),
        'replaced_auto': action_counts.get('replaced_auto', 0),
        'replaced_manual': action_counts.get('replaced_manual', 0),
        'unresolved': unresolved_count,
        'skipped_count': snapshot.get('skipped_count', len(skipped_rows)),
        'skipped': [
            {**row, 'personnel_number': skipped_numbers.get(row.get('resident_id'), '')}
            for row in skipped_rows
        ],
    }


def _auto_settlement_work_shift_label(work_shift):
    return (
        'Дневная смена'
        if work_shift == SettlementCohortMember.WorkShift.DAY
        else 'Ночная смена'
    )


def _auto_settlement_reason_label(reason_code):
    short_code = str(reason_code or '').rsplit('.', 1)[-1]
    return AUTO_SETTLEMENT_REASON_LABELS.get(
        short_code,
        'Требуется уточнение данных.',
    )


def _auto_settlement_bed_place(bed):
    if bed is None:
        return 'Без назначенного места'
    room = bed.room
    return (
        f'КИС-{room.dormitory.number}, комната {room.number}, '
        f'койка {bed.get_block_display()}-{bed.position}'
    )


def _auto_settlement_plan_map(cohort):
    candidates, _snapshot = _resolver_slot_candidates(cohort)
    candidates_by_bed = defaultdict(list)
    for candidate in candidates.values():
        candidates_by_bed[candidate.bed_id].append(candidate)
    rooms = list(
        PhysicalRoom.objects
        .select_related('dormitory')
        .prefetch_related('beds')
        .order_by(
            'dormitory__number', 'floor', 'corridor_side',
            'side_position', 'number', 'pk',
        )
    )
    positions = room_map_positions(rooms)
    payload = []
    for room in sorted(rooms, key=lambda room: (room.dormitory.number, room.floor, *positions[room.pk])):
        side, position = positions[room.pk]
        beds = []
        for bed in room.beds.all().order_by('block', 'position', 'pk'):
            exact_candidates = candidates_by_bed.get(bed.pk, [])
            target = exact_candidates[0] if len(exact_candidates) == 1 else None
            beds.append({
                'stable_id': bed.stable_id,
                'display': f'{bed.get_block_display()}-{bed.position}',
                'target_calendar_slot_id': target.slot_id if target else None,
                'target_physical_bed_id': bed.pk if target else None,
            })
        payload.append({
            'stable_id': (
                f'KIS-{room.dormitory.number}-F{room.floor}-R{room.number}'
            ),
            'display': f'КИС-{room.dormitory.number}, комната {room.number}',
            'dormitory': str(room.dormitory.number),
            'floor': room.floor,
            'corridor_side': side,
            'side_position': position,
            'transferred': room.is_transferred,
            'beds': beds,
        })
    return payload


def _auto_settlement_effective_plan_payload(run, *, stale, shift_apply):
    if run.status != SettlementPreviewRun.Status.CONFIRMED:
        return None
    placements = list(run.placements.all())
    unresolved_rows = list(run.unresolved_rows.all())
    corrections = list(run.corrections.all())
    effective = get_effective_settlement_preview_plan(run_id=run.pk)
    base_by_key = {
        (row.resident_id, row.work_shift): row
        for row in (*placements, *unresolved_rows)
    }
    residents = {
        row.resident_id: row.resident
        for row in (*placements, *unresolved_rows)
    }
    corrections_by_id = {row.pk: row for row in corrections}
    bed_ids = {
        *(row.physical_bed_id for row in placements),
        *(row.target_physical_bed_id for row in corrections if row.target_physical_bed_id),
        *(row.physical_bed_id for row in effective.decisions if row.physical_bed_id),
    }
    beds_by_id = {
        row.pk: row
        for row in PhysicalBed.objects.filter(pk__in=bed_ids)
        .select_related('room__dormitory')
    }
    placed = []
    unresolved = []
    excluded = []
    for decision in effective.decisions:
        key = (decision.resident_id, decision.work_shift)
        source = base_by_key[key]
        resident = residents[decision.resident_id]
        correction = corrections_by_id.get(decision.effective_correction_id)
        applied = shift_apply[decision.work_shift]['status'] == 'applied'
        correction_action = correction.action if correction else ''
        common = {
            'resident': _auto_settlement_resident_payload(resident),
            'work_shift': decision.work_shift,
            'work_shift_label': _auto_settlement_work_shift_label(decision.work_shift),
            'manually_changed': correction_action in {
                SettlementPreviewCorrection.Action.MOVE,
                SettlementPreviewCorrection.Action.EXCLUDE,
            },
            'action_description': {
                SettlementPreviewCorrection.Action.MOVE: 'Перемещён в плане',
                SettlementPreviewCorrection.Action.EXCLUDE: 'Исключён из плана',
                SettlementPreviewCorrection.Action.RESTORE: 'Исходное решение восстановлено',
            }.get(correction_action, ''),
            'shift_applied': applied,
            'editable': not stale and not applied,
            'can_restore': (
                not applied
                and correction_action in {
                    SettlementPreviewCorrection.Action.MOVE,
                    SettlementPreviewCorrection.Action.EXCLUDE,
                }
            ),
        }
        if decision.state == 'placement':
            bed = beds_by_id.get(decision.physical_bed_id)
            base_bed = beds_by_id.get(getattr(source, 'physical_bed_id', None))
            placed.append({
                **common,
                'room_stable_id': (
                    f'KIS-{bed.room.dormitory.number}-F{bed.room.floor}-R{bed.room.number}'
                    if bed else ''
                ),
                'room': (
                    f'КИС-{bed.room.dormitory.number}, комната {bed.room.number}'
                    if bed else ''
                ),
                'bed_stable_id': bed.stable_id if bed else '',
                'bed': f'{bed.get_block_display()}-{bed.position}' if bed else '',
                'target_calendar_slot_id': decision.calendar_slot_id,
                'target_physical_bed_id': decision.physical_bed_id,
                'original_place': (
                    _auto_settlement_bed_place(base_bed)
                    if correction_action == SettlementPreviewCorrection.Action.MOVE
                    else ''
                ),
            })
        else:
            row = {
                **common,
                'excluded': decision.state == 'excluded',
                'reason': (
                    correction.reason
                    if decision.state == 'excluded' and correction
                    else _auto_settlement_reason_label(getattr(source, 'reason_code', ''))
                ),
            }
            (excluded if row['excluded'] else unresolved).append(row)

    history = []
    current_places = {
        key: _auto_settlement_bed_place(
            beds_by_id.get(getattr(source, 'physical_bed_id', None)),
        )
        for key, source in base_by_key.items()
    }
    for correction in sorted(
        corrections,
        key=lambda row: (row.resident_id, row.work_shift, row.created_at, row.pk),
    ):
        key = (correction.resident_id, correction.work_shift)
        source = base_by_key[key]
        previous_place = current_places[key]
        if correction.action == SettlementPreviewCorrection.Action.MOVE:
            new_place = _auto_settlement_bed_place(
                beds_by_id.get(correction.target_physical_bed_id),
            )
        elif correction.action == SettlementPreviewCorrection.Action.EXCLUDE:
            new_place = 'Исключён из плана'
        else:
            new_place = _auto_settlement_bed_place(
                beds_by_id.get(getattr(source, 'physical_bed_id', None)),
            )
        current_places[key] = new_place
        history.append({
            'action': {
                SettlementPreviewCorrection.Action.MOVE: 'Перемещение в плане',
                SettlementPreviewCorrection.Action.EXCLUDE: 'Исключение из плана',
                SettlementPreviewCorrection.Action.RESTORE: 'Возврат исходного решения',
            }[correction.action],
            'resident': residents[correction.resident_id].display_name,
            'personnel_number': residents[correction.resident_id].personnel_number,
            'work_shift': _auto_settlement_work_shift_label(correction.work_shift),
            'previous_place': previous_place,
            'new_place': new_place,
            'actor': correction.actor_access.employee.full_name,
            'created_at': correction.created_at.isoformat(),
            'reason': correction.reason,
        })
    return {
        'placements': placed,
        'unresolved': unresolved,
        'excluded': excluded,
        'history': history,
        'rooms': _auto_settlement_plan_map(run.cohort),
    }


def _auto_settlement_shift_apply_payload(run, work_shift, *, stale):
    allowed_date = (
        run.watch_period.starts_on
        if work_shift == SettlementCohortMember.WorkShift.DAY
        else run.watch_period.starts_on - timedelta(days=1)
    )
    applications = list(run.applications.all())
    application = next(
        (
            row for row in applications
            if row.legacy_whole_run or row.work_shift == work_shift
        ),
        None,
    )
    if application is not None:
        action_counts = Counter(
            application.occupancy_items.values_list('action', flat=True)
        )
        skipped_rows = (application.result_snapshot or {}).get(
            'skipped_rows', [],
        )
        return {
            'status': 'applied',
            'allowed_date': allowed_date.isoformat(),
            'applied_at': application.applied_at.isoformat(),
            'counts': {
                'created': action_counts.get('created', 0),
                'reused': action_counts.get('reused', 0),
                'replaced_auto': action_counts.get('replaced_auto', 0),
                'replaced_manual': action_counts.get('replaced_manual', 0),
                'unresolved': run.unresolved_rows.filter(work_shift=work_shift).count(),
            },
            'skipped_count': len(skipped_rows),
            'skipped': skipped_rows,
        }
    if run.status != SettlementPreviewRun.Status.CONFIRMED or stale:
        status = 'not_ready'
    elif timezone.localdate() < allowed_date:
        status = 'too_early'
    else:
        status = 'ready'
    return {
        'status': status,
        'allowed_date': allowed_date.isoformat(),
        'applied_at': None,
        'counts': None,
        'skipped_count': 0,
        'skipped': [],
    }


def _auto_settlement_run_payload(run):
    source_labels = {
        'confirmed_binding': 'binding',
        'official_equipment_assignment': 'equipment',
        'official_position_anchor': 'position',
        'external_residual_pool': 'residual',
    }
    member_ids = {
        row.cohort_member_id_snapshot for row in run.placements.all()
    }
    member_ids.update(
        row.cohort_member_id_snapshot for row in run.unresolved_rows.all()
    )
    members = {
        row.pk: row
        for row in SettlementCohortMember.objects.filter(pk__in=member_ids)
    }
    placements = []
    for row in run.placements.all():
        member = members.get(row.cohort_member_id_snapshot)
        bed = row.physical_bed
        room = bed.room
        placements.append({
            'resident': _auto_settlement_resident_payload(row.resident),
            'room': f'КИС-{room.dormitory.number}, комната {room.number}',
            'bed': bed.stable_id,
            'arrival_at': member.arrival_at.isoformat() if member else '',
            'departure_at': member.departure_at.isoformat() if member else '',
            'source': source_labels.get(row.source_kind, row.source_kind),
        })
    unresolved = []
    for row in run.unresolved_rows.all():
        unresolved.append({
            'resident': _auto_settlement_resident_payload(row.resident),
            'reason': _auto_settlement_reason_label(row.reason_code),
            'rule_ids': list(
                (row.structured_details or {}).get('rule_ids') or ()
            ),
        })
    applications = list(run.applications.all())
    application = next(iter(applications), None)
    applied_shifts = {
        row.work_shift for row in applications if not row.legacy_whole_run
    }
    has_legacy_application = any(row.legacy_whole_run for row in applications)
    stale = (
        settlement_preview_is_stale(run_id=run.pk)
        if (
            run.status == SettlementPreviewRun.Status.CONFIRMED
            and not has_legacy_application
            and applied_shifts != {
                SettlementCohortMember.WorkShift.DAY,
                SettlementCohortMember.WorkShift.NIGHT,
            }
        )
        else False
    )
    shift_apply = {
        'night': _auto_settlement_shift_apply_payload(
            run,
            SettlementCohortMember.WorkShift.NIGHT,
            stale=stale,
        ),
        'day': _auto_settlement_shift_apply_payload(
            run,
            SettlementCohortMember.WorkShift.DAY,
            stale=stale,
        ),
    }
    return {
        'id': run.pk,
        'version': run.version,
        'status': run.status,
        'created_at': run.created_at.isoformat(),
        'created_by': run.created_by_access.employee.full_name,
        'member_count': run.cohort.members.count(),
        'placement_count': len(placements),
        'unresolved_count': len(unresolved),
        'stale': stale,
        'placements': placements,
        'unresolved': unresolved,
        'application': (
            _auto_settlement_application_payload(application, len(unresolved))
            if application else None
        ),
        'shift_apply': shift_apply,
        'effective_plan': _auto_settlement_effective_plan_payload(
            run,
            stale=stale,
            shift_apply=shift_apply,
        ),
    }


def _auto_settlement_run_queryset():
    return (
        SettlementPreviewRun.objects
        .select_related(
            'cohort', 'watch_period',
            'created_by_access__employee',
        )
        .prefetch_related(
            'applications__applied_by_access__employee',
            'applications__occupancy_items',
            'placements__resident__employee',
            'placements__physical_bed__room__dormitory',
            'unresolved_rows__resident__employee',
            'corrections__resident__employee',
            'corrections__actor_access__employee',
            'corrections__source_placement__physical_bed__room__dormitory',
            'corrections__source_unresolved',
            'corrections__target_physical_bed__room__dormitory',
        )
    )


@require_GET
def settlement_auto_state_view(request):
    if not settlement_clerk_access_from_request(request):
        return JsonResponse({'ok': False, 'error': 'Нет доступа к расселению.'}, status=403)
    cohorts = list(
        SettlementCohort.objects
        .filter(status=SettlementCohort.Status.APPROVED)
        .select_related('watch_period', 'watch_composition')
        .prefetch_related('members')
        .order_by('-watch_period__starts_on', '-version', '-pk')
    )
    if not cohorts:
        return JsonResponse({'ok': True, 'state': 'no_cohort', 'cohorts': [], 'preview': None})
    try:
        cohort_id = int(request.GET.get('cohort_id') or cohorts[0].pk)
    except (TypeError, ValueError):
        cohort_id = cohorts[0].pk
    selected = next((row for row in cohorts if row.pk == cohort_id), cohorts[0])
    run = (
        _auto_settlement_run_queryset()
        .filter(cohort=selected)
        .exclude(status=SettlementPreviewRun.Status.SUPERSEDED)
        .order_by('-version', '-pk')
        .first()
    )
    return JsonResponse({
        'ok': True,
        'state': 'ready',
        'cohorts': [_auto_settlement_cohort_payload(row) for row in cohorts],
        'selected_cohort_id': selected.pk,
        'preview': _auto_settlement_run_payload(run) if run else None,
    })


def _auto_settlement_mutation(request, callback):
    access = settlement_clerk_access_from_request(request)
    if not access:
        return _control_access_denied_response(request)
    try:
        payload = _auto_settlement_json_payload(request)
        control_context = _auto_settlement_control_context(request, access)
        result = callback(payload, control_context)
    except ValidationError as error:
        _message, code = _validation_error_details(error)
        if code.startswith('settlement.control.'):
            return _control_error_response(request, error)
        return JsonResponse(_auto_settlement_error_payload(error), status=409)
    return JsonResponse({'ok': True, 'preview': _auto_settlement_run_payload(result)})


@require_POST
def settlement_auto_preview_create_view(request):
    return _auto_settlement_mutation(
        request,
        lambda payload, context: create_settlement_preview_run(
            cohort_id=_auto_settlement_positive_id(payload, 'cohort_id'),
            control_context=context,
        ),
    )


@require_POST
def settlement_auto_preview_confirm_view(request):
    return _auto_settlement_mutation(
        request,
        lambda payload, context: confirm_settlement_preview_run(
            run_id=_auto_settlement_positive_id(payload, 'run_id'),
            control_context=context,
        ),
    )


def _auto_settlement_correction_result(callback):
    correction = callback()
    return _auto_settlement_run_queryset().get(pk=correction.preview_run_id)


def _auto_settlement_reason(payload):
    reason = payload.get('reason')
    if not isinstance(reason, str) or not reason.strip():
        raise ValidationError(
            'Укажите причину изменения.',
            code='settlement.preview_correction.target_invalid',
        )
    return reason.strip()


@require_POST
def settlement_auto_preview_move_view(request):
    return _auto_settlement_mutation(
        request,
        lambda payload, context: _auto_settlement_correction_result(
            lambda: move_settlement_preview_resident(
                run_id=_auto_settlement_positive_id(payload, 'run_id'),
                resident_id=_auto_settlement_positive_id(payload, 'resident_id'),
                target_calendar_slot_id=_auto_settlement_positive_id(
                    payload,
                    'target_calendar_slot_id',
                ),
                target_physical_bed_id=_auto_settlement_positive_id(
                    payload,
                    'target_physical_bed_id',
                ),
                reason=_auto_settlement_reason(payload),
                control_context=context,
            ),
        ),
    )


@require_POST
def settlement_auto_preview_exclude_view(request):
    return _auto_settlement_mutation(
        request,
        lambda payload, context: _auto_settlement_correction_result(
            lambda: exclude_settlement_preview_resident(
                run_id=_auto_settlement_positive_id(payload, 'run_id'),
                resident_id=_auto_settlement_positive_id(payload, 'resident_id'),
                reason=_auto_settlement_reason(payload),
                control_context=context,
            ),
        ),
    )


@require_POST
def settlement_auto_preview_restore_view(request):
    return _auto_settlement_mutation(
        request,
        lambda payload, context: _auto_settlement_correction_result(
            lambda: restore_settlement_preview_resident(
                run_id=_auto_settlement_positive_id(payload, 'run_id'),
                resident_id=_auto_settlement_positive_id(payload, 'resident_id'),
                reason=_auto_settlement_reason(payload),
                control_context=context,
            ),
        ),
    )


@require_POST
def settlement_auto_preview_apply_view(request):
    def apply(payload, context):
        raise ValidationError(
            'План необходимо применить отдельно для ночной и дневной смены.',
            code='settlement.apply.shift_split_required',
        )

    return _auto_settlement_mutation(request, apply)


def _auto_settlement_shift_apply_view(request, work_shift):
    def apply(payload, context):
        application = apply_confirmed_settlement_preview(
            run_id=_auto_settlement_positive_id(payload, 'run_id'),
            work_shift=work_shift,
            control_context=context,
            confirm_replace_manual=payload.get('confirm_replace_manual') is True,
        )
        return _auto_settlement_run_queryset().get(pk=application.preview_run_id)

    return _auto_settlement_mutation(request, apply)


@require_POST
def settlement_auto_preview_apply_night_view(request):
    return _auto_settlement_shift_apply_view(
        request,
        SettlementCohortMember.WorkShift.NIGHT,
    )


@require_POST
def settlement_auto_preview_apply_day_view(request):
    return _auto_settlement_shift_apply_view(
        request,
        SettlementCohortMember.WorkShift.DAY,
    )


@require_POST
def settlement_control_acquire_view(request):
    access = settlement_clerk_access_from_request(request)
    if not access:
        return _control_access_denied_response(request)

    try:
        grant = acquire_control_lease(
            owner_access_id=access.pk,
            raw_session_key=request.session.session_key,
            source='http_acquire',
            session_metadata={'session_kind': 'django'},
        )
    except ValidationError as error:
        return _control_error_response(request, error)

    store_control_session_credentials(
        request.session,
        owner_access_id=access.pk,
        grant=grant,
    )
    return JsonResponse({
        'ok': True,
        'status': 'held',
        'expires_at': grant.expires_at.isoformat(),
    })


@require_POST
def settlement_control_heartbeat_view(request):
    access = settlement_clerk_access_from_request(request)
    if not access:
        return _control_access_denied_response(request)

    try:
        credentials = _control_credentials_for_access(request, access)
        grant = heartbeat_control_lease(
            owner_access_id=credentials.owner_access_id,
            raw_session_key=request.session.session_key,
            lease_token=credentials.lease_token,
            fencing_revision=credentials.fencing_revision,
        )
    except ValidationError as error:
        return _control_error_response(request, error)

    store_control_session_credentials(
        request.session,
        owner_access_id=access.pk,
        grant=grant,
    )
    return JsonResponse({
        'ok': True,
        'status': 'held',
        'expires_at': grant.expires_at.isoformat(),
    })


@require_POST
def settlement_control_release_view(request):
    access = settlement_clerk_access_from_request(request)
    if not access:
        return _control_access_denied_response(request)

    try:
        credentials = _control_credentials_for_access(request, access)
        transition = release_control_lease(
            owner_access_id=credentials.owner_access_id,
            raw_session_key=request.session.session_key,
            lease_token=credentials.lease_token,
            fencing_revision=credentials.fencing_revision,
            source='http_release',
            session_metadata={'session_kind': 'django'},
        )
    except ValidationError as error:
        return _control_error_response(request, error)

    clear_control_session_credentials(request.session)
    return JsonResponse({
        'ok': True,
        'status': 'free',
        'occurred_at': transition.occurred_at.isoformat(),
    })


def _occupancy_response(occupancy):
    resident = occupancy.resident
    moment = timezone.now()
    work = _housing_work_by_resident([resident], [occupancy], moment)[resident.pk]
    bed = occupancy.physical_bed
    room = bed.room
    on_extension = (
        bool(approved_watch_extensions_on(production_work_date(moment), employee_ids=[resident.employee_id]))
        if resident.employee_id and occupancy.is_active_at(moment) else False
    )
    active_in_room = EmployeeBedOccupancy.objects.filter(
        effective_occupancy_at_q(moment),
        physical_bed__room=room,
    ).count()
    transferred_beds = _transferred_map_beds()
    occupied_beds = EmployeeBedOccupancy.objects.filter(
        effective_occupancy_at_q(moment),
        physical_bed__in=transferred_beds,
    ).count()

    return {
        'ok': True,
        'occupancy': {
            'id': occupancy.pk,
            'resident_id': resident.pk,
            'employee_id': resident.employee_id,
            'newcomer': (newcomer_labels(employee_ids=[resident.employee_id], now=moment).get(resident.employee_id, '')
                         if resident.employee_id else ''),
            'bed_stable_id': bed.stable_id,
            'occupant_name': resident.display_name,
            'personnel_number': resident.personnel_number,
            'photo_url': _resident_photo_url(resident),
            **work,
            'on_extension': on_extension,
            'stay_period': _bed_stay_period(occupancy),
            'assignment_type': occupancy.assignment_type,
            'assignment_type_label': occupancy.get_assignment_type_display(),
            'placement_reason': occupancy.placement_reason,
            'category_exception': active_manual_placement_warning(
                occupancy=occupancy, room=room,
                recorded_reason=occupancy_category_exceptions([occupancy.pk]).get(str(occupancy.pk)),
                work=work, moment=moment,
            ),
        },
        'room': {
            'id': room.pk,
            'occupied_beds': active_in_room,
            'free_beds': room.beds.count() - active_in_room,
        },
        'summary': {
            'occupied_beds': occupied_beds,
            'free_beds': transferred_beds.count() - occupied_beds,
        },
    }


def _payload_ends_at(payload):
    value = payload.get('ends_at')
    if value in (None, ''):
        return None
    if not isinstance(value, str):
        raise ValidationError(
            'Плановое окончание размещения указано некорректно.',
            code='settlement_ends_at_invalid',
        )
    parsed = parse_datetime(value)
    if parsed is None or timezone.is_naive(parsed):
        raise ValidationError(
            'Плановое окончание размещения указано некорректно.',
            code='settlement_ends_at_invalid',
        )
    return parsed


@require_POST
def settlement_occupancy_create_view(request):
    access = settlement_clerk_access_from_request(request)
    if not access:
        return JsonResponse(
            {'ok': False, 'error': 'Нет доступа к расселению.'},
            status=403,
        )

    try:
        payload = json.loads(request.body or b'{}')
    except (TypeError, ValueError):
        return JsonResponse(
            {'ok': False, 'error': 'Некорректные данные запроса.'},
            status=400,
        )
    if not isinstance(payload, dict):
        return JsonResponse(
            {'ok': False, 'error': 'Некорректные данные запроса.'},
            status=400,
        )

    try:
        control_context = _settlement_write_control_context(request)
    except ValidationError as error:
        return _control_error_response(request, error)

    action = payload.get('action', 'settle')
    try:
        if action == 'settle':
            occupancy = settle_resident_on_bed(
                bed_stable_id=payload.get('bed_stable_id', ''),
                resident_id=payload.get('resident_id'),
                assignment_type=payload.get('assignment_type', ''),
                ends_at=_payload_ends_at(payload),
                control_context=control_context,
                confirm_itr=payload.get('confirm_itr') is True,
                placement_reason=payload.get('placement_reason', '') or '',
                category_exception=payload.get('category_exception', ''),
            )
        elif action == 'relocate':
            occupancy = relocate_resident_to_bed(
                bed_stable_id=payload.get('bed_stable_id', ''),
                occupancy_id=payload.get('occupancy_id'),
                control_context=control_context,
                confirm_itr=payload.get('confirm_itr') is True,
                placement_reason=payload.get('placement_reason', '') or '',
                category_exception=payload.get('category_exception', ''),
            )
        elif action == 'swap':
            replacements = swap_resident_beds(
                first_occupancy_id=payload.get('first_occupancy_id'),
                first_bed_id=payload.get('first_bed_id'),
                second_occupancy_id=payload.get('second_occupancy_id'),
                second_bed_id=payload.get('second_bed_id'),
                control_context=control_context,
                category_exception=payload.get('category_exception', ''),
            )
        elif action == 'release':
            occupancy = release_resident_from_bed(
                occupancy_id=payload.get('occupancy_id'),
                bed_stable_id=payload.get('bed_stable_id'),
                reason=payload.get('reason', ''),
                control_context=control_context,
            )
        else:
            raise ValidationError(
                'Неизвестное действие расселения.',
                code='settlement_action_invalid',
            )
    except ValidationError as error:
        message, code = _validation_error_details(error)
        if code.startswith('settlement.control.'):
            return _control_error_response(request, error)
        status = 409 if code in {
            'settlement.bed.interval_overlap',
            'settlement.employee.interval_overlap',
            'settlement_bed_occupied',
            'settlement_employee_already_housed',
            'settlement_room_not_transferred',
            'settlement_employee_not_housed',
            'settlement_employee_multiple_active_occupancies',
            'settlement_bed_multiple_active_occupancies',
            'settlement_bed_already_free',
            'settlement_relocation_same_bed',
            'settlement.swap.stale',
            'settlement.swap.same_place',
            ROOM_CATEGORY_CONFLICT,
            'settlement_relocation_same_moment',
            'settlement_release_same_moment',
            'settlement.manual.shift_not_applied',
            'settlement.manual.period_ambiguous',
            'settlement.manual.period_stale',
            'settlement.manual.legacy_relocation_forbidden',
            'settlement.manual.occupancy_stale',
            'settlement.manual.external_unavailable',
            'settlement.cohort.shift_review_required',
            'settlement_employee_sex_unknown',
            'settlement_room_sex_mismatch',
            'settlement_room_sex_mixed',
            'settlement_room_occupant_sex_unknown',
            'itr_room_requires_itr',
            'itr_room_manual_only',
            'protected_dispatch_only',
            'protected_room_forbidden',
            'settlement.proposed.relocation_disabled',
            'settlement.temporary_unapproved.use_service',
            'settlement.bed.preparation_hold',
        } else 400
        if code in {
            'settlement_bed_not_found',
            'settlement_employee_not_found',
            'settlement_resident_not_found',
            'settlement.manual.occupancy_not_found',
        }:
            status = 404
        result = {'ok': False, 'error': message, 'code': code}
        if action in ('settle', 'relocate', 'swap') and getattr(error, 'confirmable_category_conflict', None):
            result['category_exception'] = error.confirmable_category_conflict
        return JsonResponse(result, status=status)

    if action == 'swap':
        return JsonResponse({'ok': True, 'placements': [_occupancy_response(row) for row in replacements]})
    if action == 'release':
        return JsonResponse({
            'ok': True,
            'action': 'release',
            'occupancy_id': occupancy.pk,
        })
    return JsonResponse(_occupancy_response(occupancy), status=201)


EXTERNAL_RESIDENT_TYPES = (
    SettlementResident.ResidentType.CONTRACTOR,
    SettlementResident.ResidentType.BUSINESS_TRIP,
    SettlementResident.ResidentType.EXTERNAL_OTHER,
)

EXTERNAL_RESIDENT_INVALID_PAYLOAD = 'settlement.external_resident.invalid_payload'


def _external_resident_json_response(payload, *, status=200):
    response = JsonResponse(payload, status=status)
    response['Cache-Control'] = 'private, no-store'
    return response


def _external_resident_post_only(view):
    """POST-only with the same no-store contract on the 405 answer."""

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if request.method != 'POST':
            response = HttpResponseNotAllowed(['POST'])
            response['Cache-Control'] = 'private, no-store'
            return response
        return view(request, *args, **kwargs)

    return wrapper


EXTERNAL_RESIDENT_REQUIRED_FIELDS = (
    ('full_name', 'ФИО'),
    ('organization', 'Организация'),
    ('phone', 'Телефон'),
)


def _normalized_external_required(value):
    return ' '.join(str(value or '').split())


def _validated_external_resident_fields(payload, *, require_phone=True):
    """Repeat the domain's fail-closed checks before any duplicate warning."""
    resident_type = payload.get('resident_type')
    if not isinstance(resident_type, str) or resident_type not in EXTERNAL_RESIDENT_TYPES:
        raise ValidationError(
            'Для внешней карточки требуется внешний тип жильца.',
            code='settlement.resident.invalid_type',
        )
    values = {
        'resident_type': resident_type,
        'position_title': _normalized_external_required(payload.get('position_title')),
    }
    for field_name, field_label in EXTERNAL_RESIDENT_REQUIRED_FIELDS:
        normalized = _normalized_external_required(payload.get(field_name))
        if not normalized and (field_name != 'phone' or require_phone):
            raise ValidationError(
                f'{field_label} обязательно.',
                code='settlement.resident.required_field',
            )
        values[field_name] = normalized
    sex = payload.get('sex')
    if not isinstance(sex, str) or sex.strip().lower() not in {
        Employee.Sex.MALE,
        Employee.Sex.FEMALE,
    }:
        raise ValidationError(
            'Для внешнего resident требуется пол male/female.',
            code='settlement.resident.invalid_sex',
        )
    values['sex'] = sex.strip().lower()
    return values


def _external_resident_payload(resident):
    """Only the fields confirmed for the clerk card search (no photo, no audit)."""
    return {
        'id': resident.pk,
        'full_name': resident.full_name,
        'resident_type': resident.resident_type,
        'resident_type_label': resident.get_resident_type_display(),
        'position_title': resident.position_title,
        'organization': resident.organization,
        'phone': resident.phone,
        'personnel_number': resident.personnel_number,
        'external_sex': resident.external_sex or '',
    }


def _external_resident_request_payload(request):
    try:
        payload = json.loads(request.body or b'{}')
    except (TypeError, ValueError) as error:
        raise ValidationError(
            'Некорректные данные запроса.',
            code=EXTERNAL_RESIDENT_INVALID_PAYLOAD,
        ) from error
    if not isinstance(payload, dict):
        raise ValidationError(
            'Некорректные данные запроса.',
            code=EXTERNAL_RESIDENT_INVALID_PAYLOAD,
        )
    return payload


def _normalized_external_text(value):
    if not isinstance(value, str):
        return ''
    return ' '.join(value.split())


def _external_resident_duplicate_conditions(*, full_name, phone, organization):
    conditions = Q()
    for field_name, value in (
        ('full_name', full_name),
        ('phone', phone),
        ('organization', organization),
    ):
        normalized = _normalized_external_text(value)
        if normalized:
            conditions |= Q(**{f'{field_name}__iexact': normalized})
    return conditions


def _external_resident_duplicate_candidates(*, full_name, phone, organization):
    conditions = _external_resident_duplicate_conditions(
        full_name=full_name,
        phone=phone,
        organization=organization,
    )
    if not conditions:
        return []
    return list(
        SettlementResident.objects
        .filter(
            conditions,
            status=SettlementResident.Status.ACTIVE,
            resident_type__in=EXTERNAL_RESIDENT_TYPES,
        )
        .order_by('full_name', 'pk')[:12]
    )


@_external_resident_post_only
def settlement_external_resident_search_view(request):
    """Read-only search over active external resident cards (T-025a)."""
    if not settlement_clerk_access_from_request(request):
        return _external_resident_json_response(
            {'ok': False, 'error': 'Нет доступа к расселению.'},
            status=403,
        )

    try:
        payload = _external_resident_request_payload(request)
    except ValidationError as error:
        message, code = _validation_error_details(error)
        return _external_resident_json_response(
            {'ok': False, 'error': message, 'code': code},
            status=400,
        )

    query = payload.get('q', '')
    if query is None:
        query = ''
    if not isinstance(query, str):
        return _external_resident_json_response(
            {
                'ok': False,
                'error': 'Некорректные данные запроса.',
                'code': EXTERNAL_RESIDENT_INVALID_PAYLOAD,
            },
            status=400,
        )
    query = _normalized_external_text(query)
    if len(query) < 2:
        return _external_resident_json_response({'ok': True, 'results': []})

    residents = (
        SettlementResident.objects
        .filter(
            Q(full_name__icontains=query)
            | Q(organization__icontains=query)
            | Q(phone__icontains=query)
            | Q(position_title__icontains=query),
            status=SettlementResident.Status.ACTIVE,
            resident_type__in=EXTERNAL_RESIDENT_TYPES,
        )
        .order_by('full_name', 'pk')[:12]
    )
    return _external_resident_json_response({
        'ok': True,
        'results': [_external_resident_payload(resident) for resident in residents],
    })


@_external_resident_post_only
def settlement_external_resident_create_view(request):
    """Create one external resident card under the clerk lease (T-025a)."""
    access = settlement_clerk_access_from_request(request)
    if not access:
        return _external_resident_json_response(
            {'ok': False, 'error': 'Нет доступа к расселению.'},
            status=403,
        )

    try:
        payload = _external_resident_request_payload(request)
    except ValidationError as error:
        message, code = _validation_error_details(error)
        return _external_resident_json_response(
            {'ok': False, 'error': message, 'code': code},
            status=400,
        )

    try:
        control_context = _settlement_write_control_context(request)
    except ValidationError as error:
        response = _control_error_response(request, error)
        response['Cache-Control'] = 'private, no-store'
        return response

    try:
        values = _validated_external_resident_fields(payload)
    except ValidationError as error:
        message, code = _validation_error_details(error)
        return _external_resident_json_response(
            {'ok': False, 'error': message, 'code': code},
            status=400,
        )

    duplicate_candidates = _external_resident_duplicate_candidates(
        full_name=values['full_name'],
        phone=values['phone'],
        organization=values['organization'],
    )
    if duplicate_candidates and payload.get('confirm_duplicate') is not True:
        return _external_resident_json_response({
            'ok': False,
            'requires_confirmation': True,
            'duplicate_candidates': [
                _external_resident_payload(resident)
                for resident in duplicate_candidates
            ],
        })

    try:
        resident = create_external_resident(
            resident_type=values['resident_type'],
            full_name=values['full_name'],
            position_title=values['position_title'],
            organization=values['organization'],
            phone=values['phone'],
            sex=values['sex'],
            control_context=control_context,
        )
    except ValidationError as error:
        message, code = _validation_error_details(error)
        if code.startswith('settlement.control.'):
            response = _control_error_response(request, error)
            response['Cache-Control'] = 'private, no-store'
            return response
        return _external_resident_json_response(
            {'ok': False, 'error': message, 'code': code},
            status=400,
        )

    return _external_resident_json_response(
        {'ok': True, 'resident': _external_resident_payload(resident)},
        status=201,
    )


TEMPORARY_PLACEMENT_INVALID_PAYLOAD = 'settlement.placement.invalid_payload'

TEMPORARY_PLACEMENT_NOT_FOUND_CODES = frozenset({
    'settlement_resident_not_found',
    'settlement_bed_not_found',
    'settlement_room_not_found',
    'settlement.preparation.not_found',
    'settlement.manual.occupancy_not_found',
})

TEMPORARY_PLACEMENT_CONFLICT_CODES = frozenset({
    'settlement.bed.interval_overlap',
    'settlement.employee.interval_overlap',
    'settlement_bed_occupied',
    'settlement_employee_already_housed',
    'settlement_employee_inactive',
    'settlement_employee_sex_unknown',
    'settlement_occupancy_changed',
    'settlement.preparation.bed_already_prepared',
    'settlement.preparation.expired',
    'settlement.preparation.hold_until_not_extended',
    'settlement.preparation.not_prepared',
    'settlement.preparation.resident_already_prepared',
    'settlement.bed.preparation_hold',
    'settlement.reserve.already_set',
    'settlement.reserve.not_set',
    'settlement.temporary.not_temporary',
    'settlement.manual.occupancy_stale',
    'settlement_relocation_same_bed',
    'settlement_relocation_same_moment',
    'settlement_resident_inactive',
    'settlement_room_not_transferred',
    'settlement_room_sex_mismatch',
    'settlement_room_sex_mixed',
    'settlement_room_occupant_sex_unknown',
    'itr_room_requires_itr',
    'itr_room_manual_only',
    'protected_dispatch_only',
    'protected_room_forbidden',
})


def _temporary_placement_json_response(payload, *, status=200):
    response = JsonResponse(payload, status=status)
    response['Cache-Control'] = 'private, no-store'
    return response


def _temporary_placement_error_response(error, *, offer_category_exception=False):
    message, code = _validation_error_details(error)
    if code in TEMPORARY_PLACEMENT_NOT_FOUND_CODES:
        status = 404
    elif code in TEMPORARY_PLACEMENT_CONFLICT_CODES:
        status = 409
    else:
        status = 400
    result = {'ok': False, 'error': message, 'code': code}
    if offer_category_exception and getattr(error, 'confirmable_category_conflict', None):
        result['category_exception'] = error.confirmable_category_conflict
    return _temporary_placement_json_response(result, status=status)


def _temporary_placement_control_error(request, error):
    response = _control_error_response(request, error)
    response['Cache-Control'] = 'private, no-store'
    return response


def _temporary_placement_payload(request):
    try:
        payload = json.loads(request.body or b'{}')
    except (TypeError, ValueError) as error:
        raise ValidationError(
            'Некорректные данные запроса.',
            code=TEMPORARY_PLACEMENT_INVALID_PAYLOAD,
        ) from error
    if not isinstance(payload, dict):
        raise ValidationError(
            'Некорректные данные запроса.',
            code=TEMPORARY_PLACEMENT_INVALID_PAYLOAD,
        )
    return payload


def _temporary_placement_write_context(request):
    return _settlement_write_control_context(request)


def _bed_preparation_payload(preparation):
    return {
        'id': preparation.pk,
        'resident_id': preparation.resident_id,
        'bed_stable_id': preparation.physical_bed.stable_id,
        'arrival_date': preparation.arrival_date.isoformat(),
        'hold_until': preparation.hold_until.isoformat(),
        'status': preparation.status,
        'status_label': preparation.get_status_display(),
        'basis': preparation.basis,
        'created_by_access_id': preparation.created_by_access_id,
        'created_at': preparation.created_at.isoformat(),
        'confirmed_at': (
            preparation.confirmed_at.isoformat()
            if preparation.confirmed_at else None
        ),
        'confirmed_occupancy_id': preparation.confirmed_occupancy_id,
        'cancelled_at': (
            preparation.cancelled_at.isoformat()
            if preparation.cancelled_at else None
        ),
        'cancel_reason': preparation.cancel_reason,
    }


def _temporary_occupancy_payload(occupancy):
    return {
        'id': occupancy.pk,
        'resident_id': occupancy.resident_id,
        'bed_stable_id': occupancy.physical_bed.stable_id,
        'assignment_type': occupancy.assignment_type,
        'assignment_type_label': occupancy.get_assignment_type_display(),
        'placement_reason': occupancy.placement_reason,
        'starts_at': occupancy.starts_at.isoformat(),
        'ends_at': occupancy.ends_at.isoformat() if occupancy.ends_at else None,
        'settled_by_id': occupancy.settled_by_id,
    }


def _bed_reserve_payload(reserve):
    return {
        'id': reserve.pk,
        'bed_stable_id': reserve.physical_bed.stable_id,
        'is_active': reserve.is_active,
        'reason': reserve.reason,
        'created_by_access_id': reserve.created_by_access_id,
        'created_at': reserve.created_at.isoformat(),
        'deactivated_at': (
            reserve.deactivated_at.isoformat()
            if reserve.deactivated_at else None
        ),
    }


def _mark_housing_people(people):
    employees = {int(row['id'].split(':')[1]): row for row in people if row['id'].startswith('employee:')}
    for pk, label in newcomer_labels(employee_ids=employees.keys()).items():
        if label:
            employees[pk]['newcomer'] = label
    return people


@require_GET
@never_cache
def settlement_bed_checkin_people_view(request):
    if not settlement_clerk_access_from_request(request):
        return JsonResponse({'ok': False, 'error': 'Нет доступа к расселению.'}, status=403)
    query = request.GET.get('q', '')
    if 'preparation' not in request.GET:
        return JsonResponse({'results': _mark_housing_people(search_housing_subjects(query))})
    board_id = request.GET['preparation']
    if not board_id.isascii() or not board_id.isdigit() or len(board_id) > 19 or int(board_id) >= 2**63:
        return JsonResponse({'error': 'Некорректный номер карты заезда.'}, status=400)
    preview = request.GET.get('previous') == '1'
    board = HousingPreparation.objects.select_related('incoming_deputy').filter(
        pk=int(board_id), state=HousingPreparation.State.ACTIVE if preview else HousingPreparation.State.DRAFT,
    ).first()
    if not board or (preview and HousingPreparation.objects.filter(state=HousingPreparation.State.DRAFT).exists()):
        return JsonResponse({'error': 'Карта заезда уже закрыта. Обновите страницу.'}, status=404)
    if preview:
        board = HousingPreparation(incoming_watch_seat=board.outgoing_watch_seat, arrival_from=return_dates(board)[0])
    people = search_housing_subjects(query, employees_only=True)
    excluded = preparation_excluded_people(preparation_queue(board)) if people and not preview else set()
    _mark_housing_people(people)
    by_id = {int(person['id'].split(':')[1]): person for person in people}
    profiles = preparation_employee_profiles(board, by_id)
    for employee_id, person in by_id.items():
        person.update(profiles.get(employee_id) or {
            'schedule': '', 'brigade': None, 'watch_label': '', 'watch_matches': None,
        })
        decision = board.arrival_decisions.get(str(employee_id), {})
        person['can_pick'] = employee_id not in excluded and decision.get('coming') is not False
        person['pick_reason'] = '' if person['can_pick'] else PREPARATION_EXCLUDED_MESSAGE
        if decision.get('housing_reason') == 'extension_cancelled':
            person['pick_reason'] = 'На межвахте. Вернуть можно в разделе «Продлёнщики».'
    return JsonResponse({'results': people})


def _bed_checkin_subject_id(subject):
    if isinstance(subject, str):
        kind, _, key = subject.partition(':')
        if key.isascii() and key.isdigit() and len(key) <= 19 and 0 < int(key) <= 2**63 - 1:
            return kind, int(key)
    return '', None


def _bed_checkin_resident(payload, control):
    subject = payload.get('subject')
    if subject == 'new':
        values = _validated_external_resident_fields(payload, require_phone=False)
        if external_housing_card_exists(values):
            raise ValidationError('Такая карточка уже есть. Выберите жильца по ФИО. Если карточка в архиве, восстановите её.')
        return create_external_resident(**values, control_context=control, require_phone=False).pk
    kind, pk = _bed_checkin_subject_id(subject)
    if kind == 'employee' and Employee.objects.filter(
        pk=pk, is_active=True, status=Employee.Status.ACTIVE,
    ).exists():
        resident, _ = get_or_create_employee_resident(employee_id=pk)
        return resident.pk
    if kind == 'resident' and SettlementResident.objects.filter(pk=pk, employee__isnull=True).exists():
        return pk
    raise ValidationError('Выберите человека из списка или создайте нового жильца.')


class BedCheckinForm(forms.Form):
    arrival_time = forms.TimeField(input_formats=['%H:%M'], required=False)
    departure_time = forms.TimeField(input_formats=['%H:%M'], required=False)
    arrival = forms.DateField(input_formats=['%Y-%m-%d'], required=False)
    departure = forms.DateField(input_formats=['%Y-%m-%d'], required=False)
    work_shift = forms.ChoiceField(choices=DAY_NIGHT_LABELS.items(), required=False)

    def stay(self, *, now):
        if not self.is_valid():
            if 'work_shift' in self.errors:
                raise ValidationError('Выберите дневную или ночную смену.')
            raise ValidationError('Проверьте даты заселения и выезда.')
        today = business_localtime(now).date()
        arrival = self.cleaned_data['arrival'] or today
        if arrival > today:
            raise ValidationError('Для будущего заезда выберите «Подготовить место».')
        arrival_time = self.cleaned_data['arrival_time']
        departure_time = self.cleaned_data['departure_time']
        if self.data.get('arrival_project') and (arrival_time or departure_time):
            raise ValidationError('Для заезда по проекту используются сроки из плана.')
        start = now if arrival == today and not arrival_time else datetime.combine(
            arrival, arrival_time or DAY_SHIFT_START, BUSINESS_TIME_ZONE,
        )
        if start > now:
            raise ValidationError('Время заезда ещё не наступило. Проверьте время по Владивостоку.')
        departure = self.cleaned_data['departure']
        if departure_time and not departure:
            raise ValidationError('Для времени выезда укажите дату.')
        end = datetime.combine(departure, departure_time or DAY_SHIFT_START, BUSINESS_TIME_ZONE) if departure else None
        if end is not None and end <= now:
            raise ValidationError('Выезд должен быть позже текущего времени.')
        return arrival, start, end


@require_POST
def settlement_bed_checkin_preview_view(request):
    if not settlement_clerk_access_from_request(request):
        return _temporary_placement_json_response({'ok': False, 'error': 'Нет доступа к расселению.'}, status=403)
    try:
        payload = _temporary_placement_payload(request)
        if token := payload.get('arrival_project'):
            context = (
                housing_checkin_context(token) if isinstance(token, str) and token.startswith(CHECKIN_PREFIX)
                else project_checkin_context(token)
            )
            validate_project_checkin(context, payload)
        _, start, end = BedCheckinForm(payload).stay(now=timezone.now())
        kind, pk = _bed_checkin_subject_id(payload.get('subject'))
        employee = (
            Employee.objects.select_related('settlement_resident', 'personnel_position')
            .filter(pk=pk, is_active=True, status=Employee.Status.ACTIVE).first()
            if kind == 'employee' else None
        )
        if employee is None:
            raise ValidationError('Выберите активного сотрудника из списка.')
        resident = getattr(employee, 'settlement_resident', None)
        if resident is None:
            resident = SettlementResident(employee=employee, resident_type=SettlementResident.ResidentType.EMPLOYEE)
        preview_bed_checkin(
            resident=resident, bed_stable_id=payload.get('bed_stable_id'), starts_at=start, ends_at=end,
            confirm_itr=payload.get('confirm_itr') is True, basis=payload.get('basis', ''),
        )
    except ValidationError as error:
        return _temporary_placement_error_response(error, offer_category_exception=True)
    return _temporary_placement_json_response({'ok': True})


@require_POST
def settlement_bed_checkin_view(request):
    if not settlement_clerk_access_from_request(request):
        return _temporary_placement_json_response({'ok': False, 'error': 'Нет доступа к расселению.'}, status=403)
    try:
        payload = _temporary_placement_payload(request)
        control = _temporary_placement_write_context(request)
        form = BedCheckinForm(payload)
        with transaction.atomic():
            token = payload.get('arrival_project')
            is_housing_plan = isinstance(token, str) and token.startswith(CHECKIN_PREFIX)
            reference = project_checkin_reference(token, lock=True) if token and not is_housing_plan else None
            lock_settlement_write_lease(control_context=control, using='default')
            if is_housing_plan:
                validate_project_checkin(housing_checkin_context(token, lock=True), payload)
            elif reference:
                validate_project_checkin(project_checkin_context(token, reference=reference), payload)
            now = timezone.now()
            arrival, start, end = form.stay(now=now)
            resident_id = _bed_checkin_resident(payload, control)
            confirm_itr = payload.get('confirm_itr') is True
            category_exception = payload.get('category_exception', '')
            prepared = prepare_bed(
                resident_id=resident_id, bed_stable_id=payload.get('bed_stable_id'),
                arrival_date=arrival, hold_until=end or now + timedelta(minutes=1),
                basis=payload.get('basis', ''), control_context=control, confirm_itr=confirm_itr,
                current_stay=(start, end), category_exception=category_exception,
            )
            occupancy = confirm_bed_preparation(
                preparation_id=prepared.pk, control_context=control,
                starts_at=start, ends_at=end, confirm_itr=confirm_itr, placement_reason=payload.get('basis', ''),
                work_shift=form.cleaned_data['work_shift'] or None,
                category_exception=category_exception,
            )
            result = _occupancy_response(occupancy)
    except ValidationError as error:
        if (_validation_error_details(error)[1] or '').startswith('settlement.control.'):
            return _temporary_placement_control_error(request, error)
        return _temporary_placement_error_response(error, offer_category_exception=True)
    return _temporary_placement_json_response(result, status=201)


@require_POST
def settlement_bed_preparation_prepare_view(request):
    access = settlement_clerk_access_from_request(request)
    if not access:
        return _temporary_placement_json_response(
            {'ok': False, 'error': 'Нет доступа к расселению.'},
            status=403,
        )
    try:
        payload = _temporary_placement_payload(request)
    except ValidationError as error:
        return _temporary_placement_error_response(error)
    try:
        control_context = _temporary_placement_write_context(request)
    except ValidationError as error:
        return _temporary_placement_control_error(request, error)
    try:
        preparation = prepare_bed(
            resident_id=payload.get('resident_id'),
            bed_stable_id=payload.get('bed_stable_id', ''),
            arrival_date=payload.get('arrival_date'),
            basis=payload.get('basis', ''),
            hold_until=payload.get('hold_until'),
            control_context=control_context,
        )
    except ValidationError as error:
        if _validation_error_details(error)[1].startswith('settlement.control.'):
            return _temporary_placement_control_error(request, error)
        return _temporary_placement_error_response(error)
    return _temporary_placement_json_response(
        {'ok': True, 'preparation': _bed_preparation_payload(preparation)},
        status=201,
    )


@require_POST
def settlement_bed_preparation_confirm_view(request, preparation_id):
    access = settlement_clerk_access_from_request(request)
    if not access:
        return _temporary_placement_json_response(
            {'ok': False, 'error': 'Нет доступа к расселению.'},
            status=403,
        )
    try:
        control_context = _temporary_placement_write_context(request)
    except ValidationError as error:
        return _temporary_placement_control_error(request, error)
    try:
        occupancy = confirm_bed_preparation(
            preparation_id=preparation_id,
            control_context=control_context,
        )
    except ValidationError as error:
        if _validation_error_details(error)[1].startswith('settlement.control.'):
            return _temporary_placement_control_error(request, error)
        return _temporary_placement_error_response(error)
    return _temporary_placement_json_response({
        'ok': True,
        'occupancy': _temporary_occupancy_payload(occupancy),
    })


@require_POST
def settlement_bed_preparation_cancel_view(request, preparation_id):
    access = settlement_clerk_access_from_request(request)
    if not access:
        return _temporary_placement_json_response(
            {'ok': False, 'error': 'Нет доступа к расселению.'},
            status=403,
        )
    try:
        payload = _temporary_placement_payload(request)
    except ValidationError as error:
        return _temporary_placement_error_response(error)
    try:
        control_context = _temporary_placement_write_context(request)
    except ValidationError as error:
        return _temporary_placement_control_error(request, error)
    try:
        preparation = cancel_bed_preparation(
            preparation_id=preparation_id,
            reason=payload.get('reason'),
            control_context=control_context,
        )
    except ValidationError as error:
        if _validation_error_details(error)[1].startswith('settlement.control.'):
            return _temporary_placement_control_error(request, error)
        return _temporary_placement_error_response(error)
    return _temporary_placement_json_response({
        'ok': True,
        'preparation': _bed_preparation_payload(preparation),
    })


@require_POST
def settlement_bed_preparation_extend_view(request, preparation_id):
    access = settlement_clerk_access_from_request(request)
    if not access:
        return _temporary_placement_json_response(
            {'ok': False, 'error': 'Нет доступа к расселению.'},
            status=403,
        )
    try:
        payload = _temporary_placement_payload(request)
    except ValidationError as error:
        return _temporary_placement_error_response(error)
    try:
        control_context = _temporary_placement_write_context(request)
    except ValidationError as error:
        return _temporary_placement_control_error(request, error)
    try:
        preparation = extend_bed_preparation(
            preparation_id=preparation_id,
            hold_until=payload.get('hold_until'),
            reason=payload.get('reason'),
            control_context=control_context,
        )
    except ValidationError as error:
        if _validation_error_details(error)[1].startswith('settlement.control.'):
            return _temporary_placement_control_error(request, error)
        return _temporary_placement_error_response(error)
    return _temporary_placement_json_response({
        'ok': True,
        'preparation': _bed_preparation_payload(preparation),
    })


@require_POST
def settlement_temporary_relocate_view(request):
    access = settlement_clerk_access_from_request(request)
    if not access:
        return _temporary_placement_json_response(
            {'ok': False, 'error': 'Нет доступа к расселению.'},
            status=403,
        )
    try:
        payload = _temporary_placement_payload(request)
    except ValidationError as error:
        return _temporary_placement_error_response(error)
    try:
        control_context = _temporary_placement_write_context(request)
    except ValidationError as error:
        return _temporary_placement_control_error(request, error)
    try:
        occupancy = relocate_temporary_occupancy(
            occupancy_id=payload.get('occupancy_id'),
            bed_stable_id=payload.get('bed_stable_id', ''),
            reason=payload.get('reason', ''),
            category_exception=payload.get('category_exception', ''),
            control_context=control_context,
        )
    except ValidationError as error:
        if _validation_error_details(error)[1].startswith('settlement.control.'):
            return _temporary_placement_control_error(request, error)
        return _temporary_placement_error_response(error, offer_category_exception=True)
    return _temporary_placement_json_response({
        'ok': True,
        'occupancy': {
            **_temporary_occupancy_payload(occupancy),
            **_occupancy_response(occupancy)['occupancy'],
        },
    })


@require_POST
def settlement_temporary_release_view(request):
    access = settlement_clerk_access_from_request(request)
    if not access:
        return _temporary_placement_json_response(
            {'ok': False, 'error': 'Нет доступа к расселению.'},
            status=403,
        )
    try:
        payload = _temporary_placement_payload(request)
    except ValidationError as error:
        return _temporary_placement_error_response(error)
    try:
        control_context = _temporary_placement_write_context(request)
    except ValidationError as error:
        return _temporary_placement_control_error(request, error)
    try:
        occupancy = release_temporary_occupancy(
            occupancy_id=payload.get('occupancy_id'),
            bed_stable_id=payload.get('bed_stable_id'),
            reason=payload.get('reason', ''),
            control_context=control_context,
        )
    except ValidationError as error:
        if _validation_error_details(error)[1].startswith('settlement.control.'):
            return _temporary_placement_control_error(request, error)
        return _temporary_placement_error_response(error)
    return _temporary_placement_json_response({
        'ok': True,
        'action': 'release',
        'occupancy_id': occupancy.pk,
    })


@require_POST
def settlement_bed_reserve_view(request):
    access = settlement_clerk_access_from_request(request)
    if not access:
        return _temporary_placement_json_response(
            {'ok': False, 'error': 'Нет доступа к расселению.'},
            status=403,
        )
    try:
        payload = _temporary_placement_payload(request)
    except ValidationError as error:
        return _temporary_placement_error_response(error)
    action = payload.get('action')
    if action not in {'set', 'clear'}:
        return _temporary_placement_json_response(
            {
                'ok': False,
                'error': 'Неизвестное действие с резервом.',
                'code': 'settlement.reserve.action_invalid',
            },
            status=400,
        )
    try:
        control_context = _temporary_placement_write_context(request)
    except ValidationError as error:
        return _temporary_placement_control_error(request, error)
    try:
        if action == 'set':
            reserve = set_bed_reserve(
                bed_stable_id=payload.get('bed_stable_id', ''),
                reason=payload.get('reason'),
                control_context=control_context,
            )
        else:
            reserve = clear_bed_reserve(
                bed_stable_id=payload.get('bed_stable_id', ''),
                reason=payload.get('reason'),
                control_context=control_context,
            )
    except ValidationError as error:
        if _validation_error_details(error)[1].startswith('settlement.control.'):
            return _temporary_placement_control_error(request, error)
        return _temporary_placement_error_response(error)
    return _temporary_placement_json_response({
        'ok': True,
        'action': action,
        'reserve': _bed_reserve_payload(reserve),
    })


@require_GET
def settlement_temporary_state_view(request):
    access = settlement_clerk_access_from_request(request)
    if not access:
        return _temporary_placement_json_response(
            {'ok': False, 'error': 'Нет доступа к расселению.'},
            status=403,
        )
    return _temporary_placement_json_response({
        'ok': True,
        **temporary_placement_state(),
    })


CLERK_SHIFT_FORBIDDEN_CODES = frozenset({
    'settlement.shift.invalid_access',
    'settlement.shift.inactive_access',
    'settlement.shift.invalid_role',
})

CLERK_SHIFT_BAD_REQUEST_CODES = frozenset({
    'settlement.shift.reason_required',
    'settlement.shift.reason_invalid',
    'settlement.shift.close_kind_invalid',
    'settlement.shift.invalid_payload',
})


def _clerk_shift_json_response(payload, *, status=200):
    response = JsonResponse(payload, status=status)
    response['Cache-Control'] = 'private, no-store'
    return response


def _clerk_shift_error_response(error):
    message, code = _validation_error_details(error)
    if code in CLERK_SHIFT_FORBIDDEN_CODES:
        status = 403
    elif code in CLERK_SHIFT_BAD_REQUEST_CODES:
        status = 400
    else:
        status = 409
    return _clerk_shift_json_response(
        {'ok': False, 'error': message, 'code': code},
        status=status,
    )


def _clerk_shift_request_payload(request):
    try:
        payload = json.loads(request.body or b'{}')
    except (TypeError, ValueError) as error:
        raise ValidationError(
            'Некорректные данные запроса.',
            code='settlement.shift.invalid_payload',
        ) from error
    if not isinstance(payload, dict):
        raise ValidationError(
            'Некорректные данные запроса.',
            code='settlement.shift.invalid_payload',
        )
    return payload


@require_GET
def settlement_clerk_shift_state_view(request):
    access = settlement_clerk_access_from_request(request)
    if not access:
        return _clerk_shift_json_response(
            {'ok': False, 'error': 'Нет доступа к расселению.'},
            status=403,
        )
    try:
        payload = clerk_shift_state(access_id=access.pk)
    except ValidationError as error:
        return _clerk_shift_error_response(error)
    return _clerk_shift_json_response({'ok': True, **payload})


@require_POST
def settlement_clerk_shift_open_view(request):
    access = settlement_clerk_access_from_request(request)
    if not access:
        return _clerk_shift_json_response(
            {'ok': False, 'error': 'Нет доступа к расселению.'},
            status=403,
        )
    try:
        shift = open_clerk_shift(access_id=access.pk)
    except ValidationError as error:
        return _clerk_shift_error_response(error)
    return _clerk_shift_json_response({
        'ok': True,
        'shift': clerk_shift_payload(shift, access_id=access.pk),
    })


@require_POST
def settlement_clerk_shift_close_view(request):
    access = settlement_clerk_access_from_request(request)
    if not access:
        return _clerk_shift_json_response(
            {'ok': False, 'error': 'Нет доступа к расселению.'},
            status=403,
        )
    try:
        payload = _clerk_shift_request_payload(request)
    except ValidationError as error:
        return _clerk_shift_error_response(error)
    try:
        shift = close_clerk_shift(
            access_id=access.pk,
            reason=payload.get('reason', ''),
            shift_id=payload.get('shift_id'),
        )
    except ValidationError as error:
        return _clerk_shift_error_response(error)
    return _clerk_shift_json_response({
        'ok': True,
        'shift': clerk_shift_payload(shift, access_id=access.pk),
    })


@require_POST
def settlement_clerk_shift_handover_view(request):
    access = settlement_clerk_access_from_request(request)
    if not access:
        return _clerk_shift_json_response(
            {'ok': False, 'error': 'Нет доступа к расселению.'},
            status=403,
        )
    try:
        payload = _clerk_shift_request_payload(request)
    except ValidationError as error:
        return _clerk_shift_error_response(error)
    try:
        shift, grant = handover_clerk_shift(
            access_id=access.pk,
            reason=payload.get('reason', ''),
            raw_session_key=request.session.session_key,
        )
    except ValidationError as error:
        return _clerk_shift_error_response(error)
    if grant is not None:
        store_control_session_credentials(
            request.session,
            owner_access_id=access.pk,
            grant=grant,
        )
    return _clerk_shift_json_response({
        'ok': True,
        'shift': clerk_shift_payload(shift, access_id=access.pk),
        'lease': {
            'acquired': grant is not None,
            'expires_at': grant.expires_at.isoformat() if grant else None,
        },
    })


RESIDENT_SEARCH_LIMIT = 12
RESIDENT_SEARCH_MIN_QUERY = 2


def _resident_search_employee_row(resident):
    """Карточка внутреннего сотрудника без фото, телефона и аудита."""
    employee = resident.employee
    position = (
        employee.personnel_position.name
        if employee.personnel_position_id
        else employee.position
    )
    return {
        'resident_id': resident.pk,
        'employee_id': employee.pk,
        'resident_type': resident.resident_type,
        'resident_type_label': resident.get_resident_type_display(),
        'full_name': employee.full_name,
        'meta': {
            'position': position or '',
            'organization': employee.department_label or '',
            'personnel_number': employee.personnel_number or '',
        },
    }


def _resident_search_external_row(resident):
    """Карточка внешнего жильца без фото и аудита."""
    return {
        'resident_id': resident.pk,
        'employee_id': None,
        'resident_type': resident.resident_type,
        'resident_type_label': resident.get_resident_type_display(),
        'full_name': resident.full_name,
        'meta': {
            'position': resident.position_title,
            'organization': resident.organization,
            'personnel_number': resident.personnel_number or '',
        },
    }


@require_POST
def settlement_resident_search_view(request):
    """T-029: поиск жильца для подготовки места вне состава заезда.

    Существующий ``settlement_employee_search_view`` ищет только незаселённых
    сотрудников текущего утверждённого состава; подготовка по пропуску бывает
    до утверждения списка, поэтому здесь ищутся все активные сотрудники и все
    активные внешние карточки.
    """
    if not settlement_clerk_access_from_request(request):
        return _temporary_placement_json_response(
            {'ok': False, 'error': 'Нет доступа к расселению.'},
            status=403,
        )
    try:
        payload = _temporary_placement_payload(request)
    except ValidationError as error:
        return _temporary_placement_error_response(error)
    query = payload.get('q', '')
    if query is None:
        query = ''
    if not isinstance(query, str):
        return _temporary_placement_json_response(
            {
                'ok': False,
                'error': 'Некорректные данные запроса.',
                'code': TEMPORARY_PLACEMENT_INVALID_PAYLOAD,
            },
            status=400,
        )
    # T-036 backend-19: необязательный `resident_type` фильтрует выдачу ДО
    # лимита, поэтому командированный не вытесняется двенадцатью сотрудниками.
    # Без параметра поведение прежнее (сотрудники + внешние, общий лимит 12).
    raw_resident_type = payload.get('resident_type')
    resident_type = None
    if raw_resident_type not in (None, ''):
        if not isinstance(raw_resident_type, str):
            return _temporary_placement_json_response(
                {
                    'ok': False,
                    'error': 'Некорректный тип жильца.',
                    'code': TEMPORARY_PLACEMENT_INVALID_PAYLOAD,
                },
                status=400,
            )
        candidate_type = raw_resident_type.strip().upper()
        valid_types = {
            value for value, _label
            in SettlementResident.ResidentType.choices
        }
        if candidate_type != 'GUEST' and candidate_type not in valid_types:
            return _temporary_placement_json_response(
                {
                    'ok': False,
                    'error': 'Некорректный тип жильца.',
                    'code': TEMPORARY_PLACEMENT_INVALID_PAYLOAD,
                },
                status=400,
            )
        resident_type = candidate_type

    # T-036 backend-21: длина запроса проверяется ПОСЛЕ валидации типа, иначе
    # невалидный `resident_type` при коротком `q` давал бы 200 [].
    query = ' '.join(query.split())
    if len(query) < RESIDENT_SEARCH_MIN_QUERY:
        return _temporary_placement_json_response({'ok': True, 'results': []})

    employees = []
    if resident_type in (
        None, SettlementResident.ResidentType.EMPLOYEE,
    ):
        employees = (
            SettlementResident.objects
            .filter(
                Q(employee__full_name__icontains=query)
                | Q(employee__personnel_number__icontains=query)
                | Q(employee__position__icontains=query)
                | Q(employee__personnel_position__name__icontains=query)
                | Q(employee__personnel_department__name__icontains=query)
                | Q(employee__department__icontains=query)
                | Q(employee__phone__icontains=query),
                resident_type=SettlementResident.ResidentType.EMPLOYEE,
                status=SettlementResident.Status.ACTIVE,
                employee__is_active=True,
                employee__status=Employee.Status.ACTIVE,
            )
            .select_related(
                'employee',
                'employee__personnel_position',
                'employee__personnel_department',
            )
            .order_by('employee__full_name', 'pk')[:RESIDENT_SEARCH_LIMIT]
        )
    guest_types = (
        SettlementResident.ResidentType.BUSINESS_TRIP,
        SettlementResident.ResidentType.EXTERNAL_OTHER,
    )
    externals = []
    if (
        resident_type is None
        or resident_type in EXTERNAL_RESIDENT_TYPES
        or resident_type == 'GUEST'
    ):
        external_filter = Q(
            status=SettlementResident.Status.ACTIVE,
            resident_type__in=EXTERNAL_RESIDENT_TYPES,
        )
        if resident_type == 'GUEST':
            external_filter &= Q(resident_type__in=guest_types)
        elif resident_type is not None:
            external_filter &= Q(resident_type=resident_type)
        externals = (
            SettlementResident.objects
            .filter(
                Q(full_name__icontains=query)
                | Q(organization__icontains=query)
                | Q(external_personnel_number__icontains=query)
                | Q(position_title__icontains=query)
                | Q(phone__icontains=query),
            )
            .filter(external_filter)
            .order_by('full_name', 'pk')[:RESIDENT_SEARCH_LIMIT]
        )
    results = [
        _resident_search_employee_row(resident)
        for resident in employees
    ] + [
        _resident_search_external_row(resident)
        for resident in externals
    ]
    if resident_type is None:
        # Совместимость: без параметра — прежний общий лимит.
        results = results[:RESIDENT_SEARCH_LIMIT]
    return _temporary_placement_json_response({
        'ok': True,
        'results': results,
    })


@require_POST
def settlement_bed_preparation_suggest_view(request):
    """T-029: read-only подбор койки для подготовки — резерв → свободные."""
    if not settlement_clerk_access_from_request(request):
        return _temporary_placement_json_response(
            {'ok': False, 'error': 'Нет доступа к расселению.'},
            status=403,
        )
    try:
        payload = _temporary_placement_payload(request)
    except ValidationError as error:
        return _temporary_placement_error_response(error)
    try:
        suggestion = suggest_beds_for_preparation(
            resident_id=payload.get('resident_id'),
            arrival_date=payload.get('arrival_date'),
        )
    except ValidationError as error:
        return _temporary_placement_error_response(error)
    return _temporary_placement_json_response({'ok': True, **suggestion})


@require_POST
def settlement_control_takeover_view(request):
    """T-029: административный перехват управления расселением с причиной."""
    access = settlement_clerk_access_from_request(request)
    if not access:
        return _control_access_denied_response(request)
    if access.role.code != 'admin':
        # Аренду клерка не трогаем: он остаётся её владельцем до передачи.
        return _temporary_placement_json_response(
            {
                'ok': False,
                'status': 'held',
                'error': 'Перехват управления доступен только администратору.',
                'code': 'settlement.control.admin_required',
            },
            status=403,
        )
    try:
        payload = _temporary_placement_payload(request)
    except ValidationError as error:
        return _temporary_placement_error_response(error)
    try:
        grant = takeover_control_lease(
            admin_access_id=access.pk,
            raw_session_key=request.session.session_key,
            reason=payload.get('reason', ''),
            source='http_takeover',
            session_metadata={'session_kind': 'django'},
        )
    except ValidationError as error:
        return _temporary_placement_control_error(request, error)

    store_control_session_credentials(
        request.session,
        owner_access_id=access.pk,
        grant=grant,
    )
    return _temporary_placement_json_response({
        'ok': True,
        'status': 'held',
        'expires_at': grant.expires_at.isoformat(),
        'fencing_revision': grant.fencing_revision,
    })


# ---------------------------------------------------------------------------
# T-029 этап C: панель жилфонда, включая арендованный у подрядчика.
#
# Экран /clerk/settlement/fund/ читает весь фонд и меняет только арендованный:
# собственные КИС-5/6 панель только читает, карта КИС-5/6 не перерисовывается.
# Шаблон templates/settlement/clerk_fund.html делает frontend; сервер отдаёт
# уже собранный контекст и сообщение последнего действия.
# ---------------------------------------------------------------------------

FUND_MESSAGE_SESSION_KEY = 'settlement_fund_message'
# n1 (review-8): управлять панелью может только делопроизводитель или админ —
# те же роли, что пропускает settlement_clerk_access_from_request(allow_admin=True).
FUND_MANAGE_ROLE_CODES = frozenset({'settlement_clerk', 'admin'})


@never_cache
@require_POST
def settlement_room_transfer_view(request):
    access = settlement_clerk_access_from_request(request)
    if not access:
        return JsonResponse({'error': 'Нет доступа к управлению жилфондом.'}, status=403)
    try:
        room = _fund_form_object(
            PhysicalRoom, request.POST.get('room'), not_found_message='Комната не найдена.',
        )
        room = set_room_transfer_status(room=room, status=request.POST.get('status'), actor_access=access)
    except ValidationError as error:
        message, code = _validation_error_details(error)
        status = 409 if code == 'settlement.fund.room_has_active_links' else 400
        return JsonResponse({'error': message}, status=status)
    except IntegrityError:
        return JsonResponse({'error': 'Данные жилфонда изменились. Обновите карту и повторите действие.'}, status=409)

    moment = timezone.now()
    room = _clerk_map_rooms(moment).get(pk=room.pk)
    _attach_occupancy_view([room], moment)
    room.anchor_types = room_anchor_types_by_room(room_ids=[room.pk]).get(room.pk, frozenset())
    side, _ = room_map_positions([room])[room.pk]
    card = render_to_string('settlement/_room_card.html', {'room': _room_view(room), 'side': side})
    return JsonResponse({'room_card': card})


def _fund_redirect(request, *, level, text, errors=()):
    request.session[FUND_MESSAGE_SESSION_KEY] = {
        'level': level,
        'text': text,
        'errors': list(errors),
    }
    return redirect('settlement_fund')


def _fund_form_object(model, raw_id, *, not_found_message):
    try:
        object_id = int(raw_id)
    except (TypeError, ValueError):
        raise ValidationError(
            not_found_message,
            code='settlement.fund.value_not_integer',
        )
    instance = model.objects.filter(pk=object_id).first()
    if instance is None:
        raise ValidationError(
            not_found_message,
            code='settlement.fund.object_not_found',
        )
    return instance


def _settlement_fund_post(request, access):
    action = (request.POST.get('action') or '').strip()
    reason = request.POST.get('reason', '')
    try:
        if action == 'create_dormitory':
            create_fund_dormitory(
                number=request.POST.get('number', ''),
                kind=request.POST.get('kind') or Dormitory.Kind.RENTED,
                contractor_organization=(
                    request.POST.get('contractor_organization') or None
                ),
                note=request.POST.get('note', ''),
                actor_access=access,
                reason=reason,
            )
            success_text = 'Арендованное общежитие добавлено в жилфонд.'
        elif action == 'create_room':
            dormitory = _fund_form_object(
                Dormitory,
                request.POST.get('dormitory'),
                not_found_message='Общежитие не найдено.',
            )
            room = create_fund_room(
                dormitory=dormitory,
                floor=request.POST.get('floor'),
                number=request.POST.get('number'),
                capacity=request.POST.get('capacity'),
                corridor_side=request.POST.get('corridor_side', ''),
                side_position=request.POST.get('side_position'),
                room_type=(
                    request.POST.get('room_type')
                    or PhysicalRoom.RoomType.STANDARD
                ),
                actor_access=access,
                reason=reason,
            )
            if dormitory.kind == Dormitory.Kind.OWN:
                success_text = f'Добавлена комната № {room.number} в КИС-{dormitory.number}. Койко-мест создано {room.capacity}.'
            else:
                success_text = 'Комната добавлена и отмечена как переданная.'
        elif action == 'create_bed':
            room = _fund_form_object(
                PhysicalRoom,
                request.POST.get('room'),
                not_found_message='Комната не найдена.',
            )
            create_fund_bed(
                room=room,
                block=(request.POST.get('block') or '').strip(),
                position=request.POST.get('position'),
                actor_access=access,
                reason=reason,
            )
            success_text = 'Койко-место добавлено.'
        elif action == 'close_dormitory':
            dormitory = _fund_form_object(
                Dormitory,
                request.POST.get('dormitory'),
                not_found_message='Общежитие не найдено.',
            )
            close_fund_dormitory(
                dormitory=dormitory,
                actor_access=access,
                reason=reason,
            )
            success_text = 'Общежитие закрыто, записи фонда сохранены.'
        elif action == 'reopen_dormitory':
            dormitory = _fund_form_object(
                Dormitory,
                request.POST.get('dormitory'),
                not_found_message='Общежитие не найдено.',
            )
            reopen_fund_dormitory(
                dormitory=dormitory,
                actor_access=access,
                reason=reason,
            )
            success_text = 'Общежитие открыто заново.'
        else:
            raise ValidationError(
                'Неизвестное действие панели жилфонда.',
                code='settlement.fund.action_invalid',
            )
    except ValidationError as error:
        message = _validation_error_details(error)[0]
        return _fund_redirect(
            request,
            level='error',
            text=message,
            errors=[message],
        )
    except IntegrityError:
        # m4 (review-8): проигранная гонка (дубль номера/комнаты/койки) ловится
        # уникальным ограничением БД. Вместо HTTP 500 — понятное сообщение,
        # данные не меняются: транзакция сервиса откатилась.
        message = (
            'Данные жилфонда уже изменились: запись не сохранена. '
            'Обновите страницу и повторите действие.'
        )
        return _fund_redirect(
            request,
            level='error',
            text=message,
            errors=[message],
        )
    return _fund_redirect(request, level='success', text=success_text)


@require_http_methods(['GET', 'POST'])
def settlement_fund_view(request):
    access = settlement_clerk_access_from_request(request, allow_admin=True)
    if not access:
        next_url = urlencode({'next': reverse('settlement_fund')})
        return redirect(f'{reverse("clerk_login")}?{next_url}')
    if request.method == 'POST':
        return _settlement_fund_post(request, access)

    stored_message = request.session.pop(FUND_MESSAGE_SESSION_KEY, None) or {}
    fund_can_manage = access.role.code in FUND_MANAGE_ROLE_CODES
    contractor_organizations = []
    if fund_can_manage:
        contractor_organizations = list(
            ContractorOrganization.objects
            .filter(is_active=True)
            .order_by('name')
            .values('id', 'name')
        )
    return render(
        request,
        'settlement/clerk_fund.html',
        {
            'access': access,
            'fund_dormitories': fund_dormitory_list(),
            'fund_can_manage': fund_can_manage,
            'contractor_organizations': contractor_organizations,
            'fund_form_errors': stored_message.get('errors') or [],
            'fund_message': stored_message.get('text'),
            'fund_message_level': stored_message.get('level'),
            'clerk_active_section': 'fund',
        },
    )
