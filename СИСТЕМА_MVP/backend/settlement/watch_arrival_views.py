from urllib.parse import urlencode

from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from assignments.crew_permissions import PlacementWatches
from assignments.deputy_views import _deputy_brigades, deputy_access_from_request, deputy_seat_transaction
from core.production_time import production_work_date
from rotations.models import ArrivalRosterRoutingRow
from references.models import Equipment
from rotations.timekeeper_auth import timekeeper_app_access_from_request
from shifts.models import WatchPeriod
from users.models import WorkSchedule

from .models import WatchArrivalDraft
from .views import settlement_clerk_access_from_request
from .watch_arrival import archives, capture_archive, housing_suggestions, prepare_draft, validate_approved_project
from .watch_arrival_scope import deputy_watch_records
from .watch_arrival_transfer import (
    crew_transfer_preview, default_transfer_date, project_checkin_url, transfer_crew_drafts,
)


class WatchSelection(forms.Form):
    period = forms.ModelChoiceField(label='Период', queryset=WatchPeriod.objects.none())
    schedule = forms.ModelChoiceField(label='График', queryset=WorkSchedule.objects.filter(is_active=True))
    brigade = forms.IntegerField(label='Номер бригады', min_value=1)
    temporary_slots = forms.CharField(label='Номера мест временных подмен', required=False, max_length=500)

    def __init__(self, *args, current, **kwargs):
        super().__init__(*args, **kwargs)
        today = production_work_date()
        periods = WatchPeriod.objects.filter(is_active=True, watch_composition__isnull=False)
        self.fields['period'].queryset = (periods.filter(starts_on__lte=today, ends_on__gte=today)
                                          if current else periods.filter(starts_on__gt=today)).order_by('starts_on')
        if not current:
            del self.fields['temporary_slots']

    def clean_temporary_slots(self):
        raw = self.cleaned_data['temporary_slots'].replace(',', ' ').split()
        if any(not value.isascii() or not value.isdecimal() or len(value) > 18 for value in raw):
            raise ValidationError('Укажите номера мест через пробел или запятую.')
        return {int(value) for value in raw}


class DraftChange(forms.Form):
    revision = forms.IntegerField(min_value=1)
    newcomer = forms.IntegerField(min_value=1, required=False)
    predecessor = forms.IntegerField(min_value=1, required=False)
    equipment = forms.IntegerField(min_value=1, required=False)


@require_http_methods(['GET', 'POST'])
@never_cache
@deputy_seat_transaction
def watch_arrival_workspace(request, workspace):
    if workspace == 'timekeeper':
        access = timekeeper_app_access_from_request(request)
    elif workspace == 'deputy':
        access = deputy_access_from_request(request)
    else:
        access = settlement_clerk_access_from_request(request)
    if not access:
        return HttpResponseForbidden('Откройте рабочее место под своей учётной записью.')
    scope = _deputy_brigades(access.employee) if workspace == 'deputy' else None
    available_archives = archives().select_related('watch_period')
    drafts = WatchArrivalDraft.objects.select_related('source', 'target', 'work_schedule', 'roster')
    if scope is not None:
        available_archives = deputy_watch_records(available_archives, scope, archived=True)
        drafts = deputy_watch_records(drafts, scope)
    if workspace == 'clerk':
        drafts = drafts.filter(Q(approved_at__isnull=False) | Q(approvals__isnull=False)).distinct()
    draft = get_object_or_404(drafts, pk=request.GET['draft']) if request.GET.get('draft', '').isdigit() else None
    approval = (get_object_or_404(draft.approvals, revision=request.GET['version'])
                if draft and request.GET.get('version', '').isdigit() else None)
    archive = (get_object_or_404(available_archives, pk=request.GET['archive'])
               if request.GET.get('archive', '').isdigit() else None)
    action = request.POST.get('action')
    selection = WatchSelection(request.POST if action in ('capture', 'create') else None, current=workspace == 'clerk')
    error, housing, review_needed = '', [], False
    transfer_date = default_transfer_date(draft) if draft else None
    transfer_error, transfer_links = '', []
    try:
        if request.method == 'POST':
            if approval:
                return HttpResponseForbidden('Историческая версия доступна для просмотра.')
            if action == 'capture' and workspace == 'clerk' and selection.is_valid():
                data = selection.cleaned_data
                saved = capture_archive(period=data['period'], schedule_id=data['schedule'].pk,
                                        brigade=data['brigade'], access=access, temporary_slots=data['temporary_slots'])
                messages.success(request, 'Снимок бригады сохранён.')
                return redirect(f'{request.path}?archive={saved.pk}')
            if action == 'create' and workspace == 'timekeeper' and selection.is_valid():
                data = selection.cleaned_data
                draft = prepare_draft(target_id=data['period'].pk, schedule_id=data['schedule'].pk, brigade=data['brigade'])
                messages.success(request, 'Проект заезда рассчитан. Проверьте строки перед утверждением.')
                return redirect(f'{request.path}?draft={draft.pk}')
            if draft and action == 'transfer_crew' and workspace == 'deputy':
                change = DraftChange(request.POST)
                if not change.is_valid():
                    raise ValidationError('Откройте свежую версию проекта.')
                plans, count = transfer_crew_drafts(
                    project_id=draft.pk, revision=change.cleaned_data['revision'], access=access, brigades=scope,
                )
                work_date = plans[0].work_date
                messages.success(request, f'В черновик перенесено назначений: {count}.' if count else
                                 'Назначения уже в рабочем черновике. Ручные правки сохранены.')
                url = reverse('deputy_mining_manager_placement')
                if len(plans) == 1:
                    return redirect(url + '?' + urlencode({'date': work_date.isoformat(), 'role': plans[0].role.code}))
                return redirect(request.path + '?' + urlencode({'draft': draft.pk}))
            if draft and ((action in ('refresh', 'revise') and workspace in ('timekeeper', 'deputy'))
                          or (action in ('replace', 'assign', 'clear', 'approve') and workspace == 'deputy')):
                change = DraftChange(request.POST)
                if not change.is_valid():
                    raise ValidationError('Проверьте выбранное действие и версию проекта.')
                data = change.cleaned_data
                replacement = manual_equipment = None
                if action in ('replace', 'assign'):
                    if not data['newcomer']:
                        raise ValidationError('Выберите сотрудника.')
                    if action == 'replace':
                        replacement = (str(data['newcomer']), str(data['predecessor']) if data['predecessor'] else '')
                    else:
                        manual_equipment = (str(data['newcomer']), data['equipment'])
                previous = draft
                if action == 'clear' and not data['newcomer']:
                    raise ValidationError('Выберите ручное решение.')
                draft = prepare_draft(target_id=draft.target_id, schedule_id=draft.work_schedule_id,
                                      brigade=draft.brigade_number, actor=access, draft_id=draft.pk,
                                      revision=data['revision'], replacement=replacement, manual_equipment=manual_equipment,
                                      clear_decision=str(data['newcomer']) if action == 'clear' else None,
                                      approve=action == 'approve', revise=action == 'revise')
                if action == 'approve':
                    messages.success(request, 'Проект расстановки передан делопроизводителю.')
                else:
                    changed = [key for key, row in draft.rows.items() if previous.rows.get(key) != row]
                    names = [draft.rows[key]['name'] for key in changed]
                    removed = [row['name'] for key, row in previous.rows.items() if key not in draft.rows]
                    messages.success(request, 'Без изменений.' if draft.revision == previous.revision else
                                     f'Версия {draft.revision}. Изменены: {", ".join(names) or "—"}. Убраны из списка: {", ".join(removed) or "—"}.')
                return redirect(f'{request.path}?draft={draft.pk}')
            if not ((action == 'capture' and workspace == 'clerk') or (action == 'create' and workspace == 'timekeeper')):
                return HttpResponseForbidden('Для этого действия нужна другая рабочая роль.')
        if draft and draft.approved_at and workspace != 'clerk' and not approval:
            try:
                validate_approved_project(draft)
            except ValidationError as exc:
                review_needed = " ".join(exc.messages)
        if draft and draft.approved_at and workspace == 'deputy' and not approval and not review_needed:
            try:
                transfer_links = crew_transfer_preview(draft)
            except ValidationError as exc:
                transfer_error = ' '.join(exc.messages)
        if draft and workspace == 'clerk' and not approval:
            housing = housing_suggestions(draft)
            for row in housing:
                if row['map_url'] and not row['housing_issue']:
                    row['checkin_url'] = project_checkin_url(draft, row)
    except ValidationError as exc:
        if getattr(exc, 'code', '') == 'watch_read_only':
            return HttpResponseForbidden(' '.join(exc.messages))
        error = ' '.join(exc.messages)
    transfer_read_only = bool(
        workspace == 'deputy' and draft and transfer_date <= production_work_date()
        and not PlacementWatches.load().can_edit_current(access.employee)
    )
    roster_routes = dict(ArrivalRosterRoutingRow.objects.filter(
        batch__arrival_roster_version_id=draft.roster_id, employee_id__isnull=False,
    ).values_list('employee_id', 'route_state')) if draft else {}
    project_rows = {}
    newcomers = []
    for key, row in (draft.rows.items() if draft else ()):
        route = roster_routes.get(int(key))
        if route == ArrivalRosterRoutingRow.RouteState.TO_CLERK and not row['equipment']:
            row = {**row, 'issue': 'Направлен непосредственно к делопроизводителю.'}
        project_rows[key] = row
        if row['newcomer'] and route == ArrivalRosterRoutingRow.RouteState.TO_DEPUTY:
            newcomers.append((key, row))
    vacancies = [(key, row) for key, row in draft.source.snapshot['entries'].items()
                 if draft.rows.get(key, {}).get('dismissed') and len(row['work']) == 1 and not row['work'][0]['temporary']] if draft else []
    equipment = ()
    if draft and workspace == 'deputy' and not draft.approved_at and newcomers:
        archived_equipment = {place['equipment'] for row in draft.source.snapshot['entries'].values() for place in row['work']}
        equipment = Equipment.objects.filter(is_active=True).exclude(pk__in=archived_equipment).order_by('garage_number')
    show_draft = bool(draft and (workspace != 'clerk' or draft.approved_at))
    approval_versions = list(draft.approvals.select_related('roster')) if draft else []
    changes = []
    if show_draft and not draft.approved_at and approval_versions:
        old_rows = approval_versions[0].rows
        for key in dict.fromkeys((*draft.rows, *old_rows)):
            before, after = old_rows.get(key), draft.rows.get(key)
            if before != after:
                changes.append({'name': (after or before)['name'], 'states': (before, after)})
    return render(request, 'settlement/watch_arrival_workspace.html', {
        'workspace': workspace, 'access': access, 'selection': selection, 'draft': draft, 'archive': archive,
        'archives': available_archives[:40], 'drafts': drafts.order_by('-target__starts_on', 'brigade_number')[:40],
        'project_rows': project_rows, 'newcomers': newcomers, 'vacancies': vacancies, 'equipment': equipment, 'housing': housing, 'error': error,
        'approval': approval, 'approval_versions': approval_versions, 'changes': changes,
        'show_draft': show_draft, 'review_needed': review_needed,
        'transfer_read_only': transfer_read_only, 'transfer_date': transfer_date, 'transfer_error': transfer_error, 'transfer_links': transfer_links,
    }, status=400 if error or selection.errors else 200)
