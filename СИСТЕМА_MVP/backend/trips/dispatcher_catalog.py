from dataclasses import dataclass
from urllib.parse import urlencode

from django.contrib import messages
from django.db import IntegrityError, connection, transaction
from django.db.models import F, Q
from django.http import Http404, HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from core.models import OperationalStateVersion, lock_production_state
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
from references.models import DumpPoint, Equipment, RockType
from users.active_role import role_session_state
from users.views import log_admin_action

from .dispatcher_guards import lock_dispatcher_mutation_access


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


def downtime_reasons_for_audience(audience):
    return DowntimeReason.objects.filter(
        show_for_truck_driver=audience in {'driver', 'common'},
        show_for_excavator_operator=audience in {'excavator', 'common'},
    )


def can_manage_downtime_reason(reason):
    return not reason.show_for_mechanic and not is_reserved_downtime_name(reason.name)


def downtime_audit_value(reason):
    return ' · '.join(filter(None, (reason.name, reason.short_label, reason.effective_equipment_state_code)))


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
    points = DumpPoint.objects.filter(name__icontains=query).order_by('-is_active', 'name')
    return [CatalogRow(point.name, active=point.is_active) for point in points]


@never_cache
@require_http_methods(['GET', 'HEAD', 'POST'])
def dispatcher_catalog_view(request, section_key='downtimes', audience='common', reason_id=None):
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
    if section_key == 'downtimes':
        if audience not in DOWNTIME_AUDIENCES:
            raise Http404
        section_url = reverse('dispatcher_catalog_downtimes', args=[audience])
        form_kwargs['workplace'] = audience
    form_url = section_url
    if reason_id is not None:
        form_class = DowntimeCatalogEditForm
        form_kwargs = {}
        form_url = reverse('dispatcher_catalog_downtime_edit', args=[audience, reason_id])
        reasons = downtime_reasons_for_audience(audience)
    query = request.GET.get('q', '').strip()[:160]
    return_url = f'{section_url}?{urlencode({"q": query})}' if query else section_url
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
            previous_value = ''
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
            if form.is_valid():
                try:
                    with transaction.atomic():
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
                    label = item.garage_number if section.equipment_type else item.name
                    verb = 'Изменения сохранены' if reason_id is not None else 'Добавлено'
                    messages.success(request, f'{verb}: «{label}».')
                    return redirect(return_url)
    else:
        if reason_id is not None:
            reason = get_object_or_404(reasons, pk=reason_id)
            if not can_manage_downtime_reason(reason):
                return HttpResponseForbidden('Эта причина управляется в админке.')
            form_kwargs['instance'] = reason
        form = form_class(**form_kwargs)

    volume_models = getattr(form, 'volume_models', {})
    rows = catalog_rows(section, query, audience)
    archived_rows = []
    if section_key == 'downtimes':
        archived_rows = [row for row in rows if not row.active]
        rows = [row for row in rows if row.active]
    return render(request, 'trips/dispatcher_catalog.html', {
        'access': access,
        'section': section,
        'sections': SECTIONS,
        'section_key': section_key,
        'section_url': section_url,
        'form_url': form_url,
        'editing_reason': reason_id is not None,
        'rows': rows,
        'archived_rows': archived_rows,
        'query': query,
        'form': form,
        'catalog_fields': [field for field in form if field.name not in volume_models],
        'volume_fields': [form[name] for name in volume_models],
        'downtime_audiences': DOWNTIME_AUDIENCES.items() if section_key == 'downtimes' else (),
        'audience': audience,
        'audience_hint': DOWNTIME_AUDIENCES[audience][1] if section_key == 'downtimes' else '',
    })
