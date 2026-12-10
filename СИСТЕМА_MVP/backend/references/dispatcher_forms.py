from decimal import Decimal

from django import forms
from django.db.models import Q

from downtimes.driver_workflow import driver_downtime_requires_empty_truck, is_workflow_downtime_reason
from downtimes.models import DowntimeReason
from users.models import ContractorOrganization

from .models import DumpPoint, Equipment, EquipmentModel, EquipmentType, RockType, TruckCapacityRule
from .rock_catalog import OBSOLETE_ROCK_NAMES


class CatalogForm(forms.ModelForm):
    duplicate_field = 'name'

    def duplicates(self, value):
        return self._meta.model.objects.filter(**{f'{self.duplicate_field}__iexact': value}).exclude(pk=self.instance.pk)

    def report_duplicate(self):
        value = self.cleaned_data.get(self.duplicate_field)
        if value and self.duplicates(value).exists():
            self.add_error(self.duplicate_field, 'Такая запись уже есть в справочнике.')
            return True
        return False

    def clean(self):
        cleaned_data = super().clean()
        self.report_duplicate()
        return cleaned_data


def is_reserved_downtime_name(name):
    return is_workflow_downtime_reason(name) or driver_downtime_requires_empty_truck(name)


class DowntimeCatalogEditForm(CatalogForm):
    class Meta:
        model = DowntimeReason
        fields = ('name', 'short_label')
        labels = {'name': 'Название причины', 'short_label': 'Короткая подпись'}
        help_texts = {'short_label': 'Если оставить пустой, в приложениях будет полное название.'}

    def clean_name(self):
        name = self.cleaned_data['name']
        if is_reserved_downtime_name(name):
            raise forms.ValidationError('Это название используется системой. Укажите другое.')
        return name

    def save(self):
        reason = super().save(commit=False)
        if self.has_changed():
            reason.save(update_fields=['name', 'short_label'])
        return reason


class DowntimeCatalogForm(DowntimeCatalogEditForm):
    class Meta(DowntimeCatalogEditForm.Meta):
        fields = ('name',)

    def __init__(self, *args, workplace, **kwargs):
        super().__init__(*args, **kwargs)
        self.workplace = workplace

    def save(self):
        reason = self.instance
        reason.show_for_truck_driver = self.workplace in {'driver', 'common'}
        reason.show_for_excavator_operator = self.workplace in {'excavator', 'common'}
        reason.save()
        return reason


class EquipmentCatalogForm(CatalogForm):
    duplicate_field = 'garage_number'

    class Meta:
        model = Equipment
        fields = ('garage_number', 'model', 'contractor_organization', 'vin')
        labels = {'contractor_organization': 'Владелец', 'vin': 'VIN или серийный номер'}
        help_texts = {'model': 'Выберите модель из действующего справочника.'}
        widgets = {
            'garage_number': forms.TextInput(attrs={'autocomplete': 'off', 'spellcheck': 'false'}),
        }

    def __init__(self, *args, equipment_type_name, **kwargs):
        super().__init__(*args, **kwargs)
        self.equipment_type = EquipmentType.objects.filter(name=equipment_type_name, is_active=True).first()
        self.instance.equipment_type = self.equipment_type
        models = EquipmentModel.objects.filter(equipment_type=self.equipment_type, is_active=True)
        if equipment_type_name == 'Самосвал':
            models = models.filter(
                Q(body_volume_m3__gt=0) | Q(truckcapacityrule__volume_m3__gt=0),
            ).distinct()
            self.fields['model'].help_text = 'Доступны модели с настроенной кубатурой.'
        if not models.exists():
            self.fields['model'].help_text = 'Нет подходящих моделей. Модель добавляет администратор.'
        self.fields['model'].queryset = models
        self.fields['model'].required = True
        self.fields['model'].empty_label = 'Выберите модель'
        self.fields['contractor_organization'].queryset = ContractorOrganization.objects.filter(is_active=True)
        self.fields['contractor_organization'].empty_label = 'Своя техника'

    def duplicates(self, value):
        return super().duplicates(value).filter(equipment_type__name=self.equipment_type.name)

    def clean(self):
        if not self.equipment_type:
            raise forms.ValidationError('Вид техники отключён в справочнике. Обратитесь к администратору.')
        cleaned_data = super().clean()
        self.instance.is_own = not cleaned_data.get('contractor_organization')
        return cleaned_data


class DumpPointCatalogForm(CatalogForm):
    class Meta:
        model = DumpPoint
        fields = ('name',)
        labels = {'name': 'Название точки'}


class RockCatalogForm(CatalogForm):
    class Meta:
        model = RockType
        fields = ('name', 'density', 'loosening_factor')
        localized_fields = ('density', 'loosening_factor')
        labels = {'name': 'Название породы', 'density': 'Плотность, т/м³'}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name in ('density', 'loosening_factor'):
            self.fields[name].required = True
        self.fields['density'].help_text = 'Для расчёта тонн. Например, 2,6.'
        self.fields['loosening_factor'].help_text = 'Например, 1,5.'
        self.volume_models = {}
        models = EquipmentModel.objects.filter(
            equipment_type__name='Самосвал', is_active=True, equipment__is_active=True,
        ).distinct()
        for model in models:
            key = f'volume_{model.pk}'
            self.volume_models[key] = model.pk
            self.fields[key] = forms.DecimalField(
                label=f'{model.name}, м³',
                required=not model.body_volume_m3 or model.body_volume_m3 <= 0,
                localize=True,
                min_value=Decimal('0.01'),
                max_digits=10,
                decimal_places=2,
                help_text=(
                    f'Если поле оставить пустым, система возьмёт {model.body_volume_m3:g} м³ из модели.'
                    if model.body_volume_m3 and model.body_volume_m3 > 0 else
                    'У модели нет базовой кубатуры. Укажите объём рейса для этой породы.'
                ),
            )
        for name in ('density', 'loosening_factor', *self.volume_models):
            self.fields[name].widget.attrs['inputmode'] = 'decimal'

    def clean(self):
        data = super().clean()
        name = data.get('name', '')
        if name.casefold() in {obsolete.casefold() for obsolete in OBSOLETE_ROCK_NAMES}:
            self.add_error('name', 'Это устаревшее название. Укажите точное название породы.')
        for field in ('density', 'loosening_factor'):
            if field in data and data[field] <= 0:
                self.add_error(field, 'Введите число больше нуля.')
        return data

    def save(self):
        rock = super().save()
        for key, model_id in self.volume_models.items():
            volume = self.cleaned_data[key]
            if volume is not None:
                TruckCapacityRule.objects.create(equipment_model_id=model_id, rock_type=rock, volume_m3=volume)
        return rock
