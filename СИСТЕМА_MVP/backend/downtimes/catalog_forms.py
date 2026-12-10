from django import forms
from django.core.exceptions import ValidationError
from django.db import connection
from django.db.models import F, Q

from core.models import OperationalStateVersion, lock_production_state
from references.models import EquipmentState

from .defaults import infer_downtime_reason_state_code, normalize_reason_name
from .driver_workflow import driver_downtime_requires_empty_truck, is_workflow_downtime_reason
from .models import DowntimeReason


DISPATCHER_STATE_LABELS = {
    'waiting': 'Ожидание',
    'maintenance': 'Техническое обслуживание',
    'repair': 'Ремонт',
    'breakdown': 'Поломка',
}


def downtime_state_label(code, fallback=''):
    if code == 'waiting' and fallback == 'Ожидает':
        return 'Ожидание'
    return fallback or DISPATCHER_STATE_LABELS.get(code, code)


def is_reserved_downtime_name(name):
    return is_workflow_downtime_reason(name) or driver_downtime_requires_empty_truck(name)


def lock_downtime_catalog():
    """Serialize catalog changes with the dispatcher's production-state lock."""
    if connection.vendor == 'sqlite':
        # Reserve the write transaction before querying for duplicate names.
        OperationalStateVersion.objects.filter(key='production').update(version=F('version'))
    lock_production_state()


def set_downtime_reason_active(reason, active):
    if reason.is_active == active:
        return False
    if not active and is_reserved_downtime_name(reason.name):
        raise ValidationError('Эта причина используется в рабочем процессе. Её нельзя убрать из выбора.')
    reason.is_active = active
    reason.save(update_fields=['is_active'])
    return True


def validate_downtime_scope(*, equipment_type, driver, excavator):
    if equipment_type and (
        (driver and equipment_type.name != 'Самосвал')
        or (excavator and equipment_type.name != 'Экскаватор')
    ):
        raise ValidationError('Вид техники должен соответствовать рабочему месту. Для общей причины оставьте его пустым.')


class DowntimeReasonCatalogForm(forms.ModelForm):
    class Meta:
        model = DowntimeReason
        fields = ('name', 'equipment_state', 'short_label')
        labels = {
            'name': 'Название причины',
            'equipment_state': 'Вид простоя',
            'short_label': 'Короткая подпись',
        }
        help_texts = {'short_label': 'Если оставить пустой, в приложениях будет полное название.'}

    def __init__(self, *args, workplace=None, advanced=False, **kwargs):
        super().__init__(*args, **kwargs)
        reason = self.instance
        self.workplace = workplace
        self.history_locked = bool(reason.pk and reason.downtimeevent_set.exists())
        self.system_reason = bool(reason.pk and is_reserved_downtime_name(reason.name))
        self.original_name = reason.name
        self.original_state_id = reason.equipment_state_id
        self.original_state_code = reason.effective_equipment_state_code
        self.original_color = reason.effective_color_group
        self.legacy_state = bool(reason.pk and not self.original_state_id)
        field = self.fields['equipment_state']
        allowed = Q(code__in=DISPATCHER_STATE_LABELS)
        if advanced:
            allowed |= Q(semantic_group=EquipmentState.SemanticGroup.TECHNICAL, requires_reason=True)
        field.queryset = EquipmentState.objects.filter(
            (allowed & Q(is_active=True)) | Q(pk=self.original_state_id)
        )
        field.required = not self.legacy_state
        if self.legacy_state:
            field.empty_label = f'{downtime_state_label(self.original_state_code)} (по названию)'
        else:
            field.empty_label = 'Выберите вид простоя'
        available_codes = {state.code for state in field.queryset if state.is_active}
        missing_labels = [label for code, label in DISPATCHER_STATE_LABELS.items() if code not in available_codes]
        if missing_labels:
            field.help_text = 'Недоступные виды: ' + ', '.join(missing_labels) + '. Настройки состояний проверяет администратор.'
        field.error_messages['required'] = 'Выберите доступный вид простоя.'
        if self.system_reason or self.history_locked:
            self.fields['name'].disabled = True
            field.disabled = True
            message = (
                'Название и вид этой причины используются системой.' if self.system_reason else
                'По этой причине уже записан простой. Можно изменить подпись кнопки.'
            )
            field.help_text = message
            if 'is_critical' in self.fields:
                self.fields['is_critical'].disabled = True
        if self.system_reason:
            for name in ('is_active', 'equipment_type', 'show_for_truck_driver',
                         'show_for_excavator_operator', 'show_for_mechanic'):
                if name in self.fields:
                    self.fields[name].disabled = True

    @property
    def state_options(self):
        options = [
            {'value': state.pk, 'code': state.code, 'label': downtime_state_label(state.code, state.name),
             'color': state.color_group,
             'blocks_manual_loading': self.instance.is_critical if state.pk == self.original_state_id else state.code == 'breakdown'}
            for state in self.fields['equipment_state'].queryset
        ]
        if self.legacy_state:
            options.insert(0, {
                'value': '', 'code': self.original_state_code, 'color': self.original_color,
                'label': self.fields['equipment_state'].empty_label,
                'blocks_manual_loading': self.instance.is_critical,
            })
        return options

    def report_duplicate(self):
        name = self.cleaned_data.get('name')
        if not name or (self.instance.pk and name == self.original_name):
            return False
        # SQLite's case-insensitive lookup does not fold Cyrillic.
        names = DowntimeReason.objects.exclude(pk=self.instance.pk).values_list('name', flat=True)
        if any(normalize_reason_name(other).casefold() == name.casefold() for other in names):
            self.add_error('name', 'Такая запись уже есть в справочнике.')
            return True
        return False

    def clean_name(self):
        name = self.cleaned_data['name']
        if self.fields['name'].disabled or (self.instance.pk and name == self.original_name):
            return name
        name = normalize_reason_name(name)
        if is_reserved_downtime_name(name):
            raise ValidationError('Это название используется системой. Укажите другое.')
        return name

    def clean(self):
        data = super().clean()
        self.report_duplicate()
        if (
            self.legacy_state and not data.get('equipment_state') and 'name' in self.changed_data
            and 'name' in data
            and infer_downtime_reason_state_code(data['name'], is_critical=self.instance.is_critical)
            != self.original_state_code
        ):
            self.add_error('equipment_state', 'При таком переименовании изменится вид простоя. Выберите его явно.')
        if self.workplace and not self.instance.pk:
            self.instance.show_for_truck_driver = self.workplace in {'driver', 'common'}
            self.instance.show_for_excavator_operator = self.workplace in {'excavator', 'common'}
            self.instance.show_for_mechanic = self.workplace == 'mechanic'
        if self.workplace or 'show_for_truck_driver' in self.fields or 'show_for_excavator_operator' in self.fields:
            validate_downtime_scope(
                equipment_type=data.get('equipment_type', self.instance.equipment_type),
                driver=data.get('show_for_truck_driver', self.instance.show_for_truck_driver),
                excavator=data.get('show_for_excavator_operator', self.instance.show_for_excavator_operator),
            )
        return data

    def save(self, commit=True):
        reason = super().save(commit=False)
        if 'is_critical' not in self.fields and (
            reason._state.adding or self.original_state_id != reason.equipment_state_id
        ):
            reason.is_critical = reason.effective_equipment_state_code == 'breakdown'
        if commit and (reason._state.adding or self.has_changed()):
            reason.save()
            self.save_m2m()
        return reason
