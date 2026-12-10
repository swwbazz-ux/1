from dataclasses import dataclass

from django.contrib import messages
from django.db import IntegrityError, connection, transaction
from django.db.models import F, Q
from django.http import Http404, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from core.models import OperationalStateVersion, lock_production_state
from downtimes.models import DowntimeReason
from references.dispatcher_forms import (
    DowntimeCatalogForm,
    DumpPointCatalogForm,
    EquipmentCatalogForm,
    RockCatalogForm,
)
from references.models import DumpPoint, Equipment, RockType
from users.active_role import role_session_state

from .dispatcher_guards import lock_dispatcher_mutation_access


@dataclass(frozen=True)
class CatalogSection:
    title: str
    add_label: str
    name_label: str
    detail_label: str
    form_class: type
    equipment_type: str = ''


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
            (item.garage_number, item.model or '—', item.contractor_organization or 'Своя техника', item.is_active)
            for item in equipment
        ]
    if section.form_class is DowntimeCatalogForm:
        reasons = DowntimeReason.objects.filter(
            show_for_truck_driver=audience in {'driver', 'common'},
            show_for_excavator_operator=audience in {'excavator', 'common'},
            name__icontains=query,
        ).order_by('-is_active', 'name')
        return [(reason.name, '', '', reason.is_active) for reason in reasons]
    if section.form_class is RockCatalogForm:
        rocks = RockType.objects.filter(name__icontains=query).order_by('-is_active', 'name')
        return [(rock.name, rock.density, rock.loosening_factor, rock.is_active) for rock in rocks]
    points = DumpPoint.objects.filter(name__icontains=query).order_by('-is_active', 'name')
    return [(point.name, '', '', point.is_active) for point in points]


@never_cache
@require_http_methods(['GET', 'HEAD', 'POST'])
def dispatcher_catalog_view(request, section_key='downtimes', audience='common'):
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
    form_kwargs = {'equipment_type_name': section.equipment_type} if section.equipment_type else {}
    if section_key == 'downtimes':
        if audience not in DOWNTIME_AUDIENCES:
            raise Http404
        section_url = reverse('dispatcher_catalog_downtimes', args=[audience])
        form_kwargs['workplace'] = audience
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
            form = section.form_class(request.POST, **form_kwargs)
            if form.is_valid():
                try:
                    with transaction.atomic():
                        item = form.save()
                except IntegrityError:
                    if not form.report_duplicate():
                        raise
                else:
                    label = item.garage_number if section.equipment_type else item.name
                    messages.success(request, f'Добавлено: «{label}».')
                    return redirect(section_url)
    else:
        form = section.form_class(**form_kwargs)

    query = request.GET.get('q', '').strip()[:160]
    volume_models = getattr(form, 'volume_models', {})
    return render(request, 'trips/dispatcher_catalog.html', {
        'access': access,
        'section': section,
        'sections': SECTIONS,
        'section_key': section_key,
        'section_url': section_url,
        'rows': catalog_rows(section, query, audience),
        'query': query,
        'form': form,
        'catalog_fields': [field for field in form if field.name not in volume_models],
        'volume_fields': [form[name] for name in volume_models],
        'downtime_audiences': DOWNTIME_AUDIENCES.items() if section_key == 'downtimes' else (),
        'audience': audience,
        'audience_hint': DOWNTIME_AUDIENCES[audience][1] if section_key == 'downtimes' else '',
    })
