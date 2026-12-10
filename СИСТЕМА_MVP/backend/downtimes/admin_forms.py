from django import forms

from .catalog_forms import DowntimeReasonCatalogForm, validate_downtime_scope


class AdminDowntimeReasonForm(DowntimeReasonCatalogForm):
    audience = forms.ChoiceField(label='Кому доступна причина', choices=(
        ('common', 'Водителям и машинистам'), ('driver', 'Водителям'),
        ('excavator', 'Машинистам экскаваторов'), ('mechanic', 'Только механикам'),
    ))
    critical_policy = forms.ChoiceField(
        label='Ручная погрузка при простое экскаватора', required=False,
        help_text='По виду простоя ручная погрузка блокируется при поломке.',
        choices=(('', 'По виду простоя'), ('yes', 'Блокировать'), ('no', 'Разрешать')),
    )
    advanced_fields = ('show_for_mechanic', 'equipment_type', 'critical_policy', 'sort_order')

    class Meta(DowntimeReasonCatalogForm.Meta):
        fields = ('name', 'equipment_state', 'audience', 'short_label', 'show_for_mechanic',
                  'equipment_type', 'critical_policy', 'sort_order')
        labels = {
            **DowntimeReasonCatalogForm.Meta.labels,
            'show_for_mechanic': 'Также показывать механику',
            'equipment_type': 'Ограничение по виду техники',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, advanced=True, **kwargs)
        reason = self.instance
        if reason.pk:
            if reason.show_for_truck_driver and reason.show_for_excavator_operator:
                audience = 'common'
            elif reason.show_for_truck_driver:
                audience = 'driver'
            elif reason.show_for_excavator_operator:
                audience = 'excavator'
            elif reason.show_for_mechanic:
                audience = 'mechanic'
            else:
                audience = 'none'
                self.fields['audience'].choices = [
                    *self.fields['audience'].choices, ('none', 'Ранее не назначена ни одной роли'),
                ]
            self.initial['audience'] = audience
            default_block = reason.effective_equipment_state_code == 'breakdown'
            if reason.is_critical != default_block:
                self.initial['critical_policy'] = 'yes' if reason.is_critical else 'no'
        else:
            self.initial.setdefault('audience', 'common')
        if self.history_locked or self.system_reason:
            self.fields['critical_policy'].disabled = True
        if self.system_reason:
            for name in ('audience', 'equipment_type', 'show_for_mechanic'):
                self.fields[name].disabled = True

    def clean(self):
        data = super().clean()
        audience = data.get('audience')
        if audience and (self.instance._state.adding or {'audience', 'equipment_type'} & set(self.changed_data)):
            try:
                validate_downtime_scope(
                    equipment_type=data.get('equipment_type'),
                    driver=audience in ('driver', 'common'), excavator=audience in ('excavator', 'common'),
                )
            except forms.ValidationError as exc:
                self.add_error('equipment_type', exc)
        return data

    def save(self, commit=True):
        reason = super().save(commit=False)
        audience = self.cleaned_data['audience']
        reason.show_for_truck_driver = audience in ('common', 'driver')
        reason.show_for_excavator_operator = audience in ('common', 'excavator')
        reason.show_for_mechanic = audience == 'mechanic' or self.cleaned_data['show_for_mechanic']
        if not (self.system_reason or self.history_locked) and (
            reason._state.adding or 'critical_policy' in self.data or self.original_state_id != reason.equipment_state_id
        ):
            policy = self.cleaned_data['critical_policy']
            reason.is_critical = (policy == 'yes') if policy else reason.effective_equipment_state_code == 'breakdown'
        if commit:
            reason.save()
            self.save_m2m()
        return reason
