from dataclasses import dataclass
from urllib.parse import urlencode

from django.contrib import messages
from django.db import IntegrityError, connection, transaction
from django.db.models import F, Max, Q
from django.http import Http404, HttpResponseBadRequest, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from assignments.models import ExcavatorPlacement
from core.models import OperationalStateVersion, bump_operational_state, lock_production_state
from downtimes.catalog_forms import downtime_state_label, set_downtime_reason_active
from downtimes.models import DowntimeReason
from references.dispatcher_forms import (
    DowntimeCatalogEditForm,
    DowntimeCatalogForm,
    DumpPointCatalogForm,
    EquipmentCatalogForm,
    RockCatalogForm,
    is_reserved_downtime_name,
)
from references.dump_point_order import dump_point_positions, order_dump_points, record_dump_point_order
from references.models import DumpPoint, Equipment, EquipmentType, RockType
from shifts.models import EmployeeShift
from users.active_role import role_session_state
from users.views import log_admin_action

from .dispatcher_guards import lock_dispatcher_mutation_access
from .models import OPEN_TRIP_STATUSES, Trip


@dataclass(frozen=True)
class CatalogSection:
    title: str
    add_label: str
    name_label: str
    detail_label: str
    form_class: type
    equipment_type: str = ''


@dataclass(frozen=True)
class CatalogRow:
    name: str
    detail: object = ''
    secondary: object = ''
    active: bool = True
    edit_url: str = ''
    state_label: str = ''
    state_color: str = ''
    point_id: int | None = None


SECTIONS = {
    'downtimes': CatalogSection(
        'Причины простоев', 'Добавить причину', 'Причина', '', DowntimeCatalogForm,
    ),
    'excavators': CatalogSection(
        'Экскаваторы', 'Добавить экскаватор', 'Гаражный номер', 'Модель и владелец',
        EquipmentCatalogForm, 'Экскаватор',
    ),
    'trucks': CatalogSection(
        'Самосвалы', 'Добавить самосвал', 'Гаражный номер', 'Модель и владелец',
        EquipmentCatalogForm, 'Самосвал',
    ),
    'dump-points': CatalogSection(
        'Точки разгрузки', 'Добавить точку', 'Название', '', DumpPointCatalogForm,
    ),
    'rocks': CatalogSection(
        'Породы', 'Добавить породу', 'Название', 'Плотность / разрыхление', RockCatalogForm,
    ),
}

DOWNTIME_AUDIENCES = {
    'common': ('Общие', 'В приложениях водителей и машинистов'),
    'driver': ('Для водителей', 'В приложении водителя'),
    'excavator': ('Для машинистов', 'В приложении машиниста'),
}
PREVIEW_WORKPLACES = {
    'driver': ('Водитель', 'truck_driver', 'Самосвал'),
    'excavator': ('Машинист', 'excavator_operator', 'Экскаватор'),
}


def downtime_reasons_for_audience(audience):
    return DowntimeReason.objects.filter(
        show_for_truck_driver=audience in {'driver', 'common'},
        show_for_excavator_operator=audience in {'excavator', 'common'},
    )


def can_manage_downtime_reason(reason):
    return not reason.show_for_mechanic and not is_reserved_downtime_name(reason.name)


def downtime_audit_value(reason):
    return ' · '.join(filter(None, (reason.name, reason.short_label, reason.effective_equipment_state_code)))


def preview_downtime_reasons(preview):
    _, workplace, equipment_name = PREVIEW_WORKPLACES[preview]
    equipment_type = EquipmentType.objects.filter(name=equipment_name).first()
    return DowntimeReason.for_workplace(workplace, equipment_type).order_by('sort_order', 'name', 'pk')


def downtime_preview_rows(preview, query, edit_id):
    rows = []
    reasons = preview_downtime_reasons(preview).filter(Q(name__icontains=query) | Q(short_label__icontains=query))
    for reason in reasons:
        audience = 'common' if reason.show_for_truck_driver and reason.show_for_excavator_operator else preview
        params = {'preview': preview} if audience == 'common' else {}
        if query:
            params['q'] = query
        edit_url = ''
        if can_manage_downtime_reason(reason):
            edit_url = reverse('dispatcher_catalog_downtime_edit', args=[audience, reason.pk])
            if params:
                edit_url += '?' + urlencode(params)
            edit_url += '#reason-editor'
        rows.append({
            'reason': reason, 'color': reason.effective_color_group,
            'edit_url': edit_url, 'selected': reason.pk == edit_id,
        })
    return rows


def reorder_catalog_buttons(request, preview, employee):
    if preview:
        visible_ids = list(preview_downtime_reasons(preview).values_list('pk', flat=True))
    else:
        points = order_dump_points(DumpPoint.objects.select_for_update().order_by('name', 'pk'), dump_point_positions())
        visible_ids = [point.pk for point in points if point.is_active]
    previous = request.POST.getlist('previous')
    ordered = request.POST.getlist('ordered')
    moved = request.POST.get('moved')
    if previous != [str(pk) for pk in visible_ids]:
        return JsonResponse({'error': 'Справочник изменился. Откройте раздел заново перед перестановкой.'}, status=409)
    if (
        moved not in previous or len(ordered) != len(previous) or set(ordered) != set(previous)
        or [pk for pk in ordered if pk != moved] != [pk for pk in previous if pk != moved]
    ):
        return JsonResponse({'error': 'Не удалось сохранить порядок кнопок.'}, status=400)
    if ordered == previous:
        return JsonResponse({'ok': True})

    if not preview:
        record_dump_point_order(employee, points, ordered)
        bump_operational_state(
            'DumpPoint:reorder', event_type='reference_changed',
            object_type='DumpPoint', payload={'action': 'reorder'},
        )
        return JsonResponse({'ok': True})

    # Move only the dragged item so another role's sequence stays intact when
    # the item belongs to a single role.
    ranked = list(DowntimeReason.objects.order_by('sort_order', 'name', 'pk'))
    target_index = ordered.index(moved)
    moves_forward = target_index > previous.index(moved)
    target_id = int(previous[target_index])
    moved_id = int(moved)
    source = next(reason for reason in ranked if reason.pk == moved_id)
    ranked.remove(source)
    target = next(index for index, reason in enumerate(ranked) if reason.pk == target_id)
    ranked.insert(target + int(moves_forward), source)
    changes = []
    for number, reason in enumerate(ranked, start=1):
        if reason.sort_order != number:
            reason.sort_order = number
            changes.append(reason)
    DowntimeReason.objects.bulk_update(changes, ['sort_order'])
    bump_operational_state(
        'DowntimeReason:reorder', event_type='reference_changed',
        object_type='DowntimeReason', payload={'action': 'reorder'},
    )
    log_admin_action(employee, 'Изменён порядок кнопок простоя', comment=PREVIEW_WORKPLACES[preview][0])
    return JsonResponse({'ok': True})


def dump_point_blocker(point, *, removing):
    trucks = Trip.objects.filter(
        Q(dump_point=point) | Q(assigned_dump_point=point) | Q(actual_dump_point=point),
        status__in=OPEN_TRIP_STATUSES,
    ).order_by('truck__garage_number').values_list('truck__garage_number', flat=True).distinct()
    if trucks:
        return f'В пути самосвалы № {", ".join(trucks)}. Дождитесь завершения рейсов.'
    if removing:
        open_shifts = EmployeeShift.objects.filter(closed_at__isnull=True).values('equipment_id')
        machines = ExcavatorPlacement.objects.filter(
            Q(work_dump_point=point) | Q(dump_point_settings__dump_point=point),
            Q(zone=ExcavatorPlacement.Zone.ACTIVE) | Q(excavator_id__in=open_shifts),
        ).order_by('excavator__garage_number').values_list('excavator__garage_number', flat=True).distinct()
        if machines:
            return f'Сначала смените точку в настройках забоя. Экскаваторы № {", ".join(machines)}.'
    return ''


def catalog_rows(section, query, audience):
    if section.equipment_type:
        equipment = (
            Equipment.objects.filter(equipment_type__name=section.equipment_type)
            .filter(
                Q(garage_number__icontains=query)
                | Q(model__name__icontains=query)
                | Q(contractor_organization__name__icontains=query)
            )
            .select_related('model', 'contractor_organization')
            .order_by('-is_active', 'garage_number')
        )
        return [
            CatalogRow(item.garage_number, item.model or '—', item.contractor_organization or 'Своя техника', item.is_active)
            for item in equipment
        ]
    if section.form_class is DowntimeCatalogForm:
        reasons = (
            downtime_reasons_for_audience(audience)
            .filter(Q(name__icontains=query) | Q(short_label__icontains=query))
            .select_related('equipment_state')
            .order_by('name')
        )
        return [
            CatalogRow(
                name=reason.name,
                detail=reason.short_label,
                active=reason.is_active,
                state_label=downtime_state_label(
                    reason.effective_equipment_state_code, reason.equipment_state.name if reason.equipment_state_id else '',
                ),
                state_color=reason.effective_color_group,
                edit_url=(
                    reverse('dispatcher_catalog_downtime_edit', args=[audience, reason.pk])
                    if can_manage_downtime_reason(reason) else ''
                ),
            )
            for reason in reasons
        ]
    if section.form_class is RockCatalogForm:
        rocks = RockType.objects.filter(name__icontains=query).order_by('-is_active', 'name')
        return [CatalogRow(rock.name, rock.density, rock.loosening_factor, rock.is_active) for rock in rocks]
    points = order_dump_points(DumpPoint.objects.order_by('name', 'pk'), dump_point_positions())
    return [
        CatalogRow(
            point.name, active=point.is_active, point_id=point.pk,
            edit_url=reverse('dispatcher_catalog_dump_point_edit', args=[point.pk]),
        )
        for point in points if query.casefold() in point.name.casefold()
    ]


@never_cache
@require_http_methods(['GET', 'HEAD', 'POST'])
def dispatcher_catalog_view(request, section_key='downtimes', audience='common', reason_id=None, point_id=None):
    state = role_session_state(request)
    if not state['authenticated']:
        return redirect('login')
    access = state['access']
    if access.role.code != 'dispatcher' or not state['is_active'] or getattr(request, 'observer_mode', False):
        return HttpResponseForbidden('Справочники доступны в активном приложении горного диспетчера.')

    section = SECTIONS.get(section_key)
    if section is None:
        raise Http404
    section_url = reverse('dispatcher_catalog_section', args=[section_key])
    form_class = section.form_class
    form_kwargs = {'equipment_type_name': section.equipment_type} if section.equipment_type else {}
    preview = ''
    if section_key == 'downtimes':
        if audience not in DOWNTIME_AUDIENCES:
            raise Http404
        section_url = reverse('dispatcher_catalog_downtimes', args=[audience])
        form_kwargs['workplace'] = audience
        preview = audience
        if audience == 'common':
            preview = request.GET.get('preview', 'driver')
            if preview not in PREVIEW_WORKPLACES:
                preview = 'driver'
    form_url = section_url
    point_name = ''
    if point_id is not None:
        form_url = reverse('dispatcher_catalog_dump_point_edit', args=[point_id])
    if reason_id is not None:
        form_class = DowntimeCatalogEditForm
        form_kwargs = {}
        form_url = reverse('dispatcher_catalog_downtime_edit', args=[audience, reason_id])
        reasons = downtime_reasons_for_audience(audience)
    query = request.GET.get('q', '').strip()[:160]
    params = {'preview': preview} if audience == 'common' and preview == 'excavator' else {}
    clear_query_url = section_url + ('?' + urlencode(params) if params else '')
    if query:
        params['q'] = query
    query_suffix = '?' + urlencode(params) if params else ''
    return_url = section_url + query_suffix
    if request.method == 'POST':
        with transaction.atomic():
            if connection.vendor == 'sqlite':
                # SELECT FOR UPDATE is a no-op on SQLite. Reserve the write lock
                # before reading so a simultaneous heartbeat cannot block the insert.
                OperationalStateVersion.objects.filter(key='production').update(version=F('version'))
            access = lock_dispatcher_mutation_access(request, access, role_session_state_getter=role_session_state)
            if not access or access.role.code != 'dispatcher':
                return HttpResponseForbidden('Сеанс диспетчера завершён. Войдите снова.')
            lock_production_state()
            action = request.POST.get('action', 'save')
            if action == 'reorder' and not query and reason_id is None and point_id is None:
                if preview or section_key == 'dump-points':
                    return reorder_catalog_buttons(request, preview, access.employee)
            previous_value = ''
            if point_id is not None:
                point = get_object_or_404(DumpPoint.objects.select_for_update(), pk=point_id)
                point_name = point.name
                if action not in {'save', 'remove', 'restore'}:
                    return HttpResponseBadRequest('Неизвестное действие.')
                if request.POST.get('initial_name') != point.name or point.is_active != (action != 'restore'):
                    messages.error(request, 'Точка уже изменена. Проверьте текущее название и состояние.')
                    return redirect(form_url + query_suffix)
                if action in {'remove', 'restore'}:
                    if action == 'remove':
                        blocker = dump_point_blocker(point, removing=True)
                        if blocker:
                            messages.error(request, blocker)
                            return redirect(form_url + query_suffix)
                    point.is_active = action == 'restore'
                    point.save(update_fields=['is_active'])
                    label = 'Точка разгрузки возвращена' if point.is_active else 'Точка разгрузки убрана из выбора'
                    log_admin_action(access.employee, label, point)
                    messages.success(request, f'{label} «{point.name}».')
                    return redirect(return_url)
                form_kwargs['instance'] = point
            if reason_id is not None:
                reason = get_object_or_404(reasons.select_for_update(), pk=reason_id)
                if not can_manage_downtime_reason(reason):
                    return HttpResponseForbidden('Эта причина управляется в админке.')
                if action in {'remove', 'restore'}:
                    active = action == 'restore'
                    label = 'Причина возвращена' if active else 'Причина убрана из рабочего списка'
                    if set_downtime_reason_active(reason, active):
                        log_admin_action(access.employee, label, reason, comment=DOWNTIME_AUDIENCES[audience][1])
                    messages.success(request, f'{label} «{reason.name}».')
                    return redirect(return_url)
                previous_value = downtime_audit_value(reason)
                form_kwargs['instance'] = reason
            if action != 'save':
                return HttpResponseBadRequest('Неизвестное действие.')
            form = form_class(request.POST, **form_kwargs)
            if point_id is not None and form.is_valid() and form.cleaned_data['name'] != point_name:
                blocker = dump_point_blocker(point, removing=False)
                if blocker:
                    form.add_error('name', blocker)
            if form.is_valid():
                try:
                    with transaction.atomic():
                        if preview and reason_id is None:
                            last_rank = DowntimeReason.objects.aggregate(rank=Max('sort_order'))['rank'] or 0
                            form.instance.sort_order = last_rank + 1
                        item = form.save()
                except IntegrityError:
                    if not form.report_duplicate():
                        raise
                else:
                    if section_key == 'downtimes' and (not reason_id or form.has_changed()):
                        log_admin_action(
                            access.employee,
                            'Изменена причина простоя' if reason_id else 'Добавлена причина простоя',
                            item, previous_value, downtime_audit_value(item), DOWNTIME_AUDIENCES[audience][1],
                        )
                    if section_key == 'dump-points' and point_name != item.name:
                        log_admin_action(
                            access.employee, 'Переименована точка разгрузки' if point_id else 'Добавлена точка разгрузки',
                            item, point_name, item.name,
                        )
                    label = item.garage_number if section.equipment_type else item.name
                    verb = 'Изменения сохранены' if reason_id or point_id else 'Добавлено'
                    messages.success(request, f'{verb}: «{label}».')
                    if preview and reason_id is None and not query:
                        return redirect(f'{return_url}#downtime-preview-{item.pk}')
                    return redirect(section_url if section_key == 'dump-points' else return_url)
    else:
        if point_id is not None:
            point = get_object_or_404(DumpPoint, pk=point_id)
            point_name = point.name
            form_kwargs['instance'] = point
        if reason_id is not None:
            reason = get_object_or_404(reasons, pk=reason_id)
            if not can_manage_downtime_reason(reason):
                return HttpResponseForbidden('Эта причина управляется в админке.')
            form_kwargs['instance'] = reason
        form = form_class(**form_kwargs)

    if preview:
        form.fields['equipment_state'].label = 'Вид и цвет простоя'

    volume_models = getattr(form, 'volume_models', {})
    rows = catalog_rows(section, query, audience)
    archived_rows = []
    if section_key in {'downtimes', 'dump-points'}:
        archived_rows = [row for row in rows if not row.active]
        rows = [row for row in rows if row.active]
    return render(request, 'trips/dispatcher_catalog.html', {
        'access': access,
        'section': section,
        'sections': SECTIONS,
        'section_key': section_key,
        'section_url': section_url,
        'form_url': form_url,
        'form_query': query_suffix,
        'return_url': return_url,
        'clear_query_url': clear_query_url,
        'editing_reason': reason_id is not None,
        'point_id': point_id,
        'point_name': point_name,
        'rows': rows,
        'archived_rows': archived_rows,
        'query': query,
        'form': form,
        'catalog_fields': [field for field in form if field.name not in volume_models],
        'volume_fields': [form[name] for name in volume_models],
        'downtime_audiences': DOWNTIME_AUDIENCES.items() if section_key == 'downtimes' else (),
        'audience': audience,
        'preview': preview,
        'preview_name': PREVIEW_WORKPLACES[preview][0] if preview else '',
        'preview_rows': downtime_preview_rows(preview, query, reason_id) if preview else [],
        'audience_hint': DOWNTIME_AUDIENCES[audience][1] if section_key == 'downtimes' else '',
    })
