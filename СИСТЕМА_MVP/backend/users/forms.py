import json
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from io import BytesIO
from pathlib import Path

from django import forms
from django.core import signing
from django.core.files.base import ContentFile
from django.utils.crypto import salted_hmac
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils import timezone
from PIL import Image, ImageOps

from assignments.models import AssignmentStatus, EquipmentAssignment, WorkShiftType
from assignments.services import (
    WORK_ASSIGNMENT_ROLE_EQUIPMENT_TYPES,
    clear_active_equipment_assignment,
    equipment_queryset_for_work_role,
    get_active_equipment_assignment,
    set_active_equipment_assignment,
    validate_work_assignment,
)
from references.models import DormitorySection, Equipment
from shifts.models import EmployeeShift

from .role_apps import CONTRACTOR_DISPATCHER
from .schedule_watches import WATCH_LABELS
from .watch_rules import watch_rules_on
from .models import (
    ContractorOrganization,
    DriverPrimaryRegistration,
    Employee,
    EmployeeAccess,
    PersonnelDepartment,
    PersonnelPosition,
    ProductionSpecialization,
    Role,
    WatchComposition,
    WorkSchedule,
)
from .work_profiles import legacy_work_category_for_specialization, resolve_base_specialization


DRIVER_SHIFT_READING_NAMES = (
    'start_fuel',
    'start_mileage',
    'start_engine_hours',
    'end_fuel',
    'end_mileage',
    'end_engine_hours',
)


def whole_shift_reading_value(value):
    if value in {None, ''}:
        return value
    try:
        parsed = Decimal(value)
    except (InvalidOperation, TypeError, ValueError):
        return value
    return str(int(parsed.to_integral_value(rounding=ROUND_HALF_UP)))


def normalize_whole_shift_initial(form):
    if form.is_bound:
        return
    for field_name in DRIVER_SHIFT_READING_NAMES:
        if field_name in form.fields and field_name in form.initial:
            form.initial[field_name] = whole_shift_reading_value(form.initial[field_name])


def reject_fractional_shift_readings(form, cleaned_data, field_names):
    for field_name in field_names:
        value = cleaned_data.get(field_name)
        if value is not None and value != value.to_integral_value():
            form.add_error(field_name, 'Укажите целое число без точки и запятой.')


MAX_EMPLOYEE_PHOTO_UPLOAD_SIZE = 5 * 1024 * 1024
MAX_EMPLOYEE_PHOTO_SIDE = 512
MAX_EMPLOYEE_PHOTO_PIXELS = 25_000_000
EMPLOYEE_PHOTO_QUALITY = 82
EMPLOYEE_PHOTO_ALLOWED_TYPES = {'image/jpeg', 'image/png', 'image/webp'}
EMPLOYEE_PHOTO_ALLOWED_FORMATS = {'JPEG', 'PNG', 'WEBP'}


class WorkAssignmentRoleSelect(forms.Select):
    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex, attrs)
        instance = getattr(value, 'instance', None)
        if instance:
            option['attrs']['data-work-role'] = instance.code
            option['attrs']['data-supports-equipment'] = (
                'true' if instance.code in WORK_ASSIGNMENT_ROLE_EQUIPMENT_TYPES else 'false'
            )
        return option


class WorkAssignmentEquipmentSelect(forms.Select):
    busy_assignments = None

    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex, attrs)
        instance = getattr(value, 'instance', None)
        if instance:
            option['attrs']['data-base-label'] = str(label)
            equipment_type = (instance.equipment_type.name or '').casefold()
            for role_code, type_name in WORK_ASSIGNMENT_ROLE_EQUIPMENT_TYPES.items():
                if equipment_type == type_name.casefold():
                    option['attrs']['data-work-role'] = role_code
                    break
            for shift_type, employee_name in (self.busy_assignments or {}).get(instance.id, {}).items():
                option['attrs'][f'data-busy-{shift_type}'] = employee_name
        return option


class ProductionSpecializationSelect(forms.Select):
    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex, attrs)
        instance = getattr(value, 'instance', None)
        if instance:
            option['attrs']['data-access-role-id'] = str(instance.access_role_id or '')
        return option


class WorkScheduleSelect(forms.Select):
    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex, attrs)
        instance = getattr(value, 'instance', None)
        if instance:
            option['attrs']['data-brigade-count'] = str(instance.brigade_count)
            if not hasattr(self, 'watch_rules'):
                self.watch_rules = watch_rules_on(timezone.localdate())
            for brigade, seat in self.watch_rules.get(instance.code, {}).items():
                option['attrs'][f'data-watch-{brigade}'] = WATCH_LABELS[seat]
        return option


def optimize_employee_photo(uploaded_file):
    if not uploaded_file:
        return uploaded_file

    content_type = (getattr(uploaded_file, 'content_type', '') or '').lower()
    if content_type and content_type not in EMPLOYEE_PHOTO_ALLOWED_TYPES:
        raise ValidationError('Можно загружать только изображения JPG, PNG или WEBP.')

    if uploaded_file.size > MAX_EMPLOYEE_PHOTO_UPLOAD_SIZE:
        raise ValidationError('Фото слишком большое. Максимальный размер файла - 5 МБ.')

    try:
        uploaded_file.seek(0)
        image = Image.open(uploaded_file)
        detected_format = (image.format or '').upper()
        width, height = image.size
        image.verify()
    except Exception as exc:
        raise ValidationError('Файл не является корректным изображением.') from exc

    if detected_format not in EMPLOYEE_PHOTO_ALLOWED_FORMATS:
        raise ValidationError('Можно загружать только изображения JPG, PNG или WEBP.')
    if width * height > MAX_EMPLOYEE_PHOTO_PIXELS:
        raise ValidationError('Разрешение фото слишком большое.')

    uploaded_file.seek(0)
    image = Image.open(uploaded_file)
    image = ImageOps.exif_transpose(image)
    if image.mode not in ('RGB', 'L'):
        image = image.convert('RGB')
    elif image.mode == 'L':
        image = image.convert('RGB')

    image.thumbnail((MAX_EMPLOYEE_PHOTO_SIDE, MAX_EMPLOYEE_PHOTO_SIDE), Image.Resampling.LANCZOS)

    output = BytesIO()
    image.save(output, format='JPEG', quality=EMPLOYEE_PHOTO_QUALITY, optimize=True)
    output.seek(0)

    source_name = Path(uploaded_file.name).stem or 'employee_photo'
    safe_name = f'{source_name}.jpg'
    return ContentFile(output.read(), name=safe_name)


class EmployeeCardForm(forms.ModelForm):
    """Single employee profile contract shared by admin and OUP screens."""

    class Meta:
        model = Employee
        fields = [
            'full_name',
            'employment_type',
            'contractor_organization',
            'contractor_access_from',
            'contractor_access_until',
            'birth_date',
            'sex',
            'personnel_number',
            'phone',
            'photo',
            'personnel_position',
            'base_specialization',
            'position',
            'personnel_department',
            'work_category',
            'status',
            'hired_at',
            'dismissed_at',
            'work_schedule',
            'brigade_number',
            'watch_composition',
            'residence_text',
            'comment',
            'hr_data',
        ]
        labels = {
            'full_name': 'ФИО',
            'employment_type': 'Тип сотрудника',
            'contractor_organization': 'Организация подрядчика',
            'contractor_access_from': 'Допуск действует с',
            'contractor_access_until': 'Допуск действует по',
            'birth_date': 'Дата рождения',
            'sex': 'Пол',
            'phone': 'Мобильный телефон',
            'photo': 'Фото сотрудника',
            'personnel_position': 'Кадровая должность',
            'base_specialization': 'Производственная специализация',
            'position': 'Должность (архивное поле)',
            'personnel_department': 'Подразделение',
            'work_category': 'Рабочая категория',
            'status': 'Статус сотрудника',
            'hired_at': 'Дата приема',
            'dismissed_at': 'Дата увольнения',
            'work_schedule': 'График работы',
            'brigade_number': 'Бригада',
            'watch_composition': 'Утверждённый состав вахты',
            'residence_text': 'Место проживания',
            'comment': 'Комментарий',
            'hr_data': 'Паспортные / кадровые данные',
        }
        widgets = {
            'birth_date': forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date'}),
            'contractor_access_from': forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date'}),
            'contractor_access_until': forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date'}),
            'personnel_number': forms.TextInput(attrs={
                'autocomplete': 'off',
                'maxlength': '64',
                'placeholder': 'Например, 573',
            }),
            'position': forms.HiddenInput(),
            'work_category': forms.HiddenInput(),
            'base_specialization': ProductionSpecializationSelect,
            'work_schedule': WorkScheduleSelect,
            'phone': forms.TextInput(attrs={
                'type': 'tel',
                'inputmode': 'tel',
                'autocomplete': 'tel',
                'placeholder': '+7 900 000-00-00',
                'maxlength': '18',
                'data-employee-phone': '1',
            }),
            'hired_at': forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date'}),
            'dismissed_at': forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date'}),
            'residence_text': forms.TextInput(attrs={
                'placeholder': 'Город, общежитие, комната или другое место проживания',
            }),
            'comment': forms.Textarea(attrs={'rows': 3}),
            'hr_data': forms.Textarea(attrs={'rows': 3}),
            'photo': forms.FileInput(attrs={
                # Keep capture unset: on mobile this asks the operating system
                # for a source and lets the user choose camera or gallery.
                'accept': 'image/*',
                'class': 'employee-photo-input',
                'data-employee-photo-input': '1',
                'aria-label': 'Выбрать фото сотрудника',
            }),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        is_existing_employee = bool(self.instance and self.instance.pk)
        self.fields['full_name'].required = True
        self.fields['employment_type'].required = False
        self.fields['contractor_organization'].required = False
        self.fields['contractor_access_from'].required = False
        self.fields['contractor_access_until'].required = False
        self.fields['phone'].required = not is_existing_employee
        # Older internal POST clients did not send this field. Preserve an
        # existing explicit value and use the canonical unknown value on create.
        self.fields['sex'].required = False
        self.fields['personnel_number'].required = False
        self.fields['work_category'].required = False
        self.fields['position'].required = False
        self.fields['personnel_position'].required = False
        self.fields['base_specialization'].required = False
        self.fields['base_specialization'].empty_label = 'Не указана'
        self.fields['personnel_department'].required = False
        self.fields['work_schedule'].required = False
        self.fields['brigade_number'].required = False
        self.fields['watch_composition'].required = False
        # The employee lifecycle is changed only by dedicated actions. A new
        # card always begins as active; PIN/access activation is independent.
        if not is_existing_employee:
            self.initial['status'] = Employee.Status.ACTIVE
            self.fields['status'].initial = Employee.Status.ACTIVE
        self.fields['status'].disabled = True
        self.fields['phone'].widget.attrs['maxlength'] = '18'
        self.fields['photo'].help_text = 'JPG, PNG или WEBP до 5 МБ.'

        current_position_id = getattr(self.instance, 'personnel_position_id', None)
        current_specialization_id = getattr(self.instance, 'base_specialization_id', None)
        current_department_id = getattr(self.instance, 'personnel_department_id', None)
        current_schedule_id = getattr(self.instance, 'work_schedule_id', None)
        current_watch_composition_id = getattr(
            self.instance,
            'watch_composition_id',
            None,
        )
        current_contractor_organization_id = getattr(
            self.instance,
            'contractor_organization_id',
            None,
        )
        self._initial_personnel_department_id = current_department_id
        self._initial_work_schedule_id = current_schedule_id
        self.fields['personnel_position'].queryset = (
            PersonnelPosition.objects.filter(Q(is_active=True) | Q(pk=current_position_id))
            .prefetch_related('allowed_specializations')
            .order_by('name')
        )
        self.fields['base_specialization'].queryset = (
            ProductionSpecialization.objects.filter(Q(is_active=True) | Q(pk=current_specialization_id))
            .select_related('access_role')
            .order_by('name')
        )
        self.fields['personnel_department'].queryset = (
            PersonnelDepartment.objects.filter(Q(is_active=True) | Q(pk=current_department_id))
            .order_by('name')
        )
        self.fields['work_schedule'].queryset = (
            WorkSchedule.objects.filter(Q(is_active=True) | Q(pk=current_schedule_id))
            .order_by('name')
        )
        self.fields['watch_composition'].queryset = (
            WatchComposition.objects
            .filter(Q(is_active=True) | Q(pk=current_watch_composition_id))
            .order_by('name')
        )
        self.fields['contractor_organization'].queryset = (
            ContractorOrganization.objects
            .filter(Q(is_active=True) | Q(pk=current_contractor_organization_id))
            .order_by('name')
        )
        self.fields['contractor_organization'].empty_label = 'Не указана'
        self.fields['employment_type'].widget.attrs['data-employment-type'] = '1'
        self.fields['contractor_organization'].widget.attrs['data-contractor-field'] = '1'
        self.fields['contractor_access_from'].widget.attrs['data-contractor-field'] = '1'
        self.fields['contractor_access_until'].widget.attrs['data-contractor-field'] = '1'
        self.fields['personnel_department'].empty_label = 'Не указано'
        self.fields['work_schedule'].empty_label = 'Не указано'
        self.fields['watch_composition'].empty_label = 'Не указан'
        self.fields['brigade_number'].choices = [('', 'Не указана'), *Employee.BrigadeNumber.choices]
        self.fields['work_schedule'].widget.attrs['data-work-schedule'] = '1'
        self.fields['brigade_number'].widget.attrs['data-work-brigade'] = '1'
        if self.instance and self.instance.pk:
            if not current_department_id and (self.instance.department or '').strip():
                self.fields['personnel_department'].help_text = (
                    f'Старое значение: «{self.instance.department}». Выберите официальное подразделение.'
                )
            if not current_schedule_id and (self.instance.rotation or '').strip():
                self.fields['work_schedule'].help_text = (
                    f'Старое значение: «{self.instance.rotation}». Выберите стандартный график и бригаду.'
                )
        self._position_catalog = {}
        for position in self.fields['personnel_position'].queryset:
            self._position_catalog[str(position.id)] = {
                'allowed': [spec.pk for spec in position.allowed_specializations.all() if spec.is_active],
                'required': position.requires_specialization,
                'settlement_category_label': position.settlement_category_label,
            }
        self.fields['base_specialization'].widget.attrs.update({
            'data-specialization-catalog': json.dumps(self._position_catalog),
            'data-base-specialization': '1',
        })
        self.fields['personnel_position'].widget.attrs['data-personnel-position'] = '1'

    @property
    def selected_settlement_category_label(self):
        position = self._position_catalog.get(
            str(self['personnel_position'].value()), {},
        )
        return position.get(
            'settlement_category_label',
            PersonnelPosition.SettlementCategory.UNCLASSIFIED.label,
        )

    def clean_full_name(self):
        value = ' '.join((self.cleaned_data.get('full_name') or '').split())
        if len(value.split()) < 2:
            raise ValidationError('Укажите фамилию и имя сотрудника.')
        return value

    def clean_personnel_number(self):
        from .excavator_machine_access import BOARD_ACTOR_PREFIX, MACHINE_ACTOR_PREFIX

        value = (self.cleaned_data.get('personnel_number') or '').strip()
        if not value:
            return ''
        if value.casefold().startswith((MACHINE_ACTOR_PREFIX, BOARD_ACTOR_PREFIX)):
            raise ValidationError('Этот формат зарезервирован для доступа техники.')
        queryset = Employee.objects.filter(personnel_number__iexact=value)
        if self.instance and self.instance.pk:
            queryset = queryset.exclude(pk=self.instance.pk)
        if queryset.exists():
            raise ValidationError('Сотрудник с таким архивным идентификатором уже существует.')
        return value

    def clean_phone(self):
        value = (self.cleaned_data.get('phone') or '').strip()
        if not value:
            return ''
        if not is_valid_russian_mobile_phone(value):
            raise ValidationError('Укажите российский мобильный номер в формате +7 900 000-00-00.')
        normalized = normalize_phone(value)
        previous_normalized = ''
        if self.instance and self.instance.pk:
            previous_phone = (
                Employee.objects.filter(pk=self.instance.pk)
                .values_list('phone', flat=True)
                .first()
            )
            previous_normalized = normalize_phone(previous_phone)

        if not self.instance.pk or normalized != previous_normalized:
            candidates = Employee.objects.exclude(phone='')
            if self.instance and self.instance.pk:
                candidates = candidates.exclude(pk=self.instance.pk)
            if any(normalize_phone(phone) == normalized for phone in candidates.values_list('phone', flat=True)):
                raise ValidationError('Этот мобильный номер уже указан в карточке другого сотрудника.')
        return f'+{normalized}'

    def clean_birth_date(self):
        value = self.cleaned_data.get('birth_date')
        if value and value > timezone.localdate():
            raise ValidationError('Дата рождения не может быть позже сегодняшней даты.')
        return value

    def clean_sex(self):
        value = self.cleaned_data.get('sex')
        if value:
            return value
        if self.instance and self.instance.pk:
            return self.instance.sex
        return Employee.Sex.UNKNOWN

    def clean_work_category(self):
        value = self.cleaned_data.get('work_category')
        if value:
            return value
        if self.instance and self.instance.pk:
            return self.instance.work_category
        return Employee.WorkCategory.OTHER

    def clean_employment_type(self):
        value = self.cleaned_data.get('employment_type')
        if value:
            return value
        if self.instance and self.instance.pk:
            return self.instance.employment_type
        return Employee.EmploymentType.STAFF

    def clean_hired_at(self):
        value = self.cleaned_data.get('hired_at')
        if value and value > timezone.localdate():
            raise ValidationError('Дата приема не может быть позже сегодняшней даты.')
        return value

    def clean_photo(self):
        return optimize_employee_photo(self.cleaned_data.get('photo'))

    def clean(self):
        cleaned_data = super().clean()
        hired_at = cleaned_data.get('hired_at')
        dismissed_at = cleaned_data.get('dismissed_at')
        if hired_at and dismissed_at and dismissed_at < hired_at:
            self.add_error('dismissed_at', 'Дата увольнения не может быть раньше даты приема.')

        employment_type = cleaned_data.get('employment_type') or Employee.EmploymentType.STAFF
        contractor_organization = cleaned_data.get('contractor_organization')
        contractor_access_from = cleaned_data.get('contractor_access_from')
        contractor_access_until = cleaned_data.get('contractor_access_until')
        if employment_type == Employee.EmploymentType.CONTRACTOR:
            if not contractor_organization:
                self.add_error('contractor_organization', 'Выберите организацию подрядчика.')
            if not contractor_access_from:
                self.add_error('contractor_access_from', 'Укажите дату начала допуска.')
            if not contractor_access_until:
                self.add_error('contractor_access_until', 'Укажите дату окончания допуска.')
            if (
                contractor_access_from
                and contractor_access_until
                and contractor_access_until < contractor_access_from
            ):
                self.add_error('contractor_access_until', 'Дата окончания допуска не может быть раньше даты начала.')
            if contractor_organization and contractor_access_from and contractor_organization.contract_valid_from:
                if contractor_access_from < contractor_organization.contract_valid_from:
                    self.add_error('contractor_access_from', 'Допуск не может начинаться раньше договора подрядчика.')
            if contractor_organization and contractor_access_until and contractor_organization.contract_valid_until:
                if contractor_access_until > contractor_organization.contract_valid_until:
                    self.add_error('contractor_access_until', 'Допуск не может заканчиваться позже договора подрядчика.')
        else:
            cleaned_data['contractor_organization'] = None
            cleaned_data['contractor_access_from'] = None
            cleaned_data['contractor_access_until'] = None

        work_schedule = cleaned_data.get('work_schedule')
        brigade_number = cleaned_data.get('brigade_number')
        if work_schedule and work_schedule.brigade_count > 0 and not brigade_number:
            self.add_error('brigade_number', 'Выберите бригаду для указанного графика работы.')
        elif brigade_number and not work_schedule:
            self.add_error('work_schedule', 'Сначала выберите график работы.')
        elif work_schedule and work_schedule.brigade_count == 0 and brigade_number:
            self.add_error('brigade_number', 'Для выбранного графика бригада не назначается.')
        elif work_schedule and brigade_number and brigade_number > work_schedule.brigade_count:
            self.add_error(
                'brigade_number',
                f'Для графика «{work_schedule}» доступны бригады с 1 по {work_schedule.brigade_count}.',
            )

        personnel_position = cleaned_data.get('personnel_position')
        specialization = cleaned_data.get('base_specialization')
        legacy_position = (cleaned_data.get('position') or '').strip()
        if (
            not personnel_position
            and not (self.instance and self.instance.pk)
            and self.add_prefix('personnel_position') in self.data
            and not legacy_position
            and 'personnel_position' not in self.errors
        ):
            self.add_error('personnel_position', 'Выберите кадровую должность.')
        if personnel_position:
            previous_specialization = (
                self.instance.base_specialization
                if not specialization and self.instance.personnel_position_id == personnel_position.pk else None
            )
            try:
                specialization = resolve_base_specialization(
                    personnel_position=personnel_position,
                    selected=specialization,
                    previous=previous_specialization,
                    allow_unselected=True,
                )
            except ValidationError as error:
                self.add_error('base_specialization', error)
            else:
                cleaned_data['base_specialization'] = specialization
                cleaned_data['position'] = personnel_position.name
                cleaned_data['work_category'] = legacy_work_category_for_specialization(specialization)

        if not self.instance or not self.instance.pk:
            return cleaned_data
        previous_values = (
            Employee.objects.filter(pk=self.instance.pk)
            .values_list('personnel_position_id', 'base_specialization_id', 'work_category')
            .first()
        )
        if not previous_values:
            return cleaned_data
        previous_position_id, previous_specialization_id, previous_category = previous_values
        work_category = cleaned_data.get('work_category')
        specialization_changed = previous_specialization_id != getattr(specialization, 'id', None)
        position_changed = previous_position_id != getattr(personnel_position, 'id', None)
        if not specialization_changed and not position_changed and previous_category == work_category:
            return cleaned_data

        from .oup_services import employee_work_category_blockers

        blockers = employee_work_category_blockers(self.instance)
        if blockers:
            self.add_error(
                'base_specialization',
                'Сначала освободите сотрудника от рабочих операций: ' + '; '.join(blockers) + '.',
            )
        return cleaned_data

    def save(self, commit=True):
        employee = super().save(commit=False)
        personnel_position = self.cleaned_data.get('personnel_position')
        specialization = self.cleaned_data.get('base_specialization')
        personnel_department = self.cleaned_data.get('personnel_department')
        work_schedule = self.cleaned_data.get('work_schedule')
        brigade_number = self.cleaned_data.get('brigade_number')
        if personnel_position:
            employee.position = personnel_position.name
            employee.work_category = legacy_work_category_for_specialization(specialization)
        if personnel_department:
            employee.department = personnel_department.name
        elif self._initial_personnel_department_id:
            employee.department = ''
        if work_schedule or self._initial_work_schedule_id:
            employee.rotation = Employee.schedule_rotation_label(work_schedule, brigade_number)
        if commit:
            employee.save()
            self.save_m2m()
        return employee


class AdminEmployeeCardForm(EmployeeCardForm):
    class Meta(EmployeeCardForm.Meta):
        exclude = ('residence_text', 'hr_data')

    def clean(self):
        data = super().clean()
        schedule = data.get('work_schedule')
        brigade = data.get('brigade_number')
        if schedule and (schedule.pk, brigade) != (self.instance.work_schedule_id, self.instance.brigade_number):
            rotation = Employee.schedule_rotation_label(schedule, brigade)
            if len(rotation) > Employee._meta.get_field('rotation').max_length:
                self.add_error('work_schedule', Employee.SCHEDULE_TOO_LONG)
        return data


class AdminEmployeeForm(AdminEmployeeCardForm):
    role = forms.ModelChoiceField(
        label='Доступ в приложение',
        queryset=Role.objects.filter(is_active=True).exclude(code=CONTRACTOR_DISPATCHER).order_by('name'),
        required=False,
        empty_label='Выберите доступ',
        widget=WorkAssignmentRoleSelect,
    )
    assignment_shift_type = forms.ChoiceField(
        label='Назначенная смена',
        choices=[('', 'Нет назначения'), *WorkShiftType.choices],
        required=False,
    )
    assignment_equipment = forms.ModelChoiceField(
        label='Назначенная техника',
        queryset=Equipment.objects.none(),
        required=False,
        empty_label='Нет назначения',
        widget=WorkAssignmentEquipmentSelect,
    )
    generate_access = forms.BooleanField(label='Выдать доступ после создания', required=False, initial=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['role'].widget.attrs['form'] = 'employee-card-form'
        self.fields['generate_access'].widget.attrs['form'] = 'employee-card-form'
        self.fields['assignment_shift_type'].widget.attrs['form'] = 'employee-card-form'
        self.fields['assignment_equipment'].widget.attrs['form'] = 'employee-card-form'
        equipment_ids = set()
        for role_code in WORK_ASSIGNMENT_ROLE_EQUIPMENT_TYPES:
            equipment_ids.update(equipment_queryset_for_work_role(role_code).values_list('id', flat=True))
        equipment_queryset = (
            Equipment.objects
            .filter(id__in=equipment_ids)
            .select_related('equipment_type', 'model')
            .order_by('equipment_type__name', 'garage_number')
        )
        self.fields['assignment_equipment'].queryset = equipment_queryset
        occupied_assignments = (
            EquipmentAssignment.objects.within_watch()
            .filter(
                equipment_id__in=equipment_queryset.values_list('id', flat=True),
                status=AssignmentStatus.ACCEPTED,
                ended_at__isnull=True,
                shift__isnull=True,
                role__isnull=False,
                shift_type__in=WorkShiftType.values,
            )
            .select_related('employee')
            .order_by('equipment_id', 'shift_type', '-assigned_at')
        )
        busy_assignments = {}
        for assignment in occupied_assignments:
            equipment_busy = busy_assignments.setdefault(assignment.equipment_id, {})
            equipment_busy.setdefault(assignment.shift_type, assignment.employee.full_name)
        self.fields['assignment_equipment'].widget.busy_assignments = busy_assignments

    def clean(self):
        cleaned_data = super().clean()
        role = cleaned_data.get('role')
        specialization = cleaned_data.get('base_specialization')
        expected_role = (
            specialization.access_role
            if specialization and specialization.access_role_id
            else None
        )
        if expected_role:
            if role and role.pk != expected_role.pk:
                self.add_error(
                    'role',
                    f'Для специализации «{specialization}» используется приложение «{expected_role}».',
                )
            role = expected_role
            cleaned_data['role'] = role
        elif (
            not cleaned_data.get('personnel_position')
            and role
            and role.code in WORK_ASSIGNMENT_ROLE_EQUIPMENT_TYPES
        ):
            cleaned_data['work_category'] = role.code
        shift_type = cleaned_data.get('assignment_shift_type')
        equipment = cleaned_data.get('assignment_equipment')
        if cleaned_data.get('generate_access') and not role:
            self.add_error(
                'generate_access',
                'Для выдачи PIN выберите доступ в приложение.',
            )
        if not shift_type and not equipment:
            return cleaned_data
        if not shift_type:
            self.add_error('assignment_shift_type', 'Выберите смену 1 или смену 2.')
        if not equipment:
            self.add_error('assignment_equipment', 'Выберите технику для назначения.')
            return cleaned_data
        if not role or role.code not in WORK_ASSIGNMENT_ROLE_EQUIPMENT_TYPES:
            self.add_error('assignment_equipment', 'Для выбранной роли назначение техники не поддерживается.')
            return cleaned_data
        if not equipment_queryset_for_work_role(role.code).filter(id=equipment.id).exists():
            self.add_error('assignment_equipment', 'Выбранная техника не соответствует рабочей роли или неактивна.')
            return cleaned_data
        if shift_type in WorkShiftType.values and EquipmentAssignment.objects.within_watch().filter(
            equipment=equipment,
            shift_type=shift_type,
            status=AssignmentStatus.ACCEPTED,
            ended_at__isnull=True,
            shift__isnull=True,
        ).exists():
            self.add_error('assignment_equipment', 'Эта техника уже назначена другому сотруднику в выбранной смене.')
        return cleaned_data

    def save_work_assignment(self, *, employee, assigned_by):
        equipment = self.cleaned_data.get('assignment_equipment')
        if not equipment:
            return None
        assignment, _created = set_active_equipment_assignment(
            employee=employee,
            role=self.cleaned_data['role'],
            equipment=equipment,
            shift_type=self.cleaned_data['assignment_shift_type'],
            assigned_by=assigned_by,
        )
        return assignment


class AdminEmployeeEditForm(AdminEmployeeCardForm):
    PROTECTED_EXISTING_PROFILE_FIELDS = (
        'work_schedule',
        'brigade_number',
        'watch_composition',
    )
    WATCH_PROFILE_EDIT_ERROR = (
        'Состав вахты изменяет Табельщик. Для исправления графика и бригады '
        'откройте актуальную карточку сотрудника.'
    )

    schedule_revision = forms.CharField(required=False, widget=forms.HiddenInput)
    assignment_revision = forms.CharField(required=False, widget=forms.HiddenInput)
    assignment_fields = ('assignment_role', 'assignment_shift_type', 'assignment_equipment')
    assignment_salt = 'users.admin.employee.assignment'
    assignment_conflict = 'Рабочее назначение изменилось или карточка устарела. Откройте карточку заново.'

    @staticmethod
    def current_schedule_revision(employee):
        values = (employee.pk, employee.work_schedule_id, employee.brigade_number, employee.rotation)
        return salted_hmac('admin.employee.schedule', json.dumps(values)).hexdigest()

    assignment_role = forms.ModelChoiceField(
        label='Рабочая роль',
        queryset=Role.objects.none(),
        required=False,
        widget=WorkAssignmentRoleSelect,
    )
    assignment_shift_type = forms.ChoiceField(
        label='Назначенная смена',
        choices=[('', 'Нет назначения'), *WorkShiftType.choices],
        required=False,
    )
    assignment_equipment = forms.ModelChoiceField(
        label='Назначенная техника',
        queryset=Equipment.objects.none(),
        required=False,
        empty_label='Нет назначения',
        widget=WorkAssignmentEquipmentSelect,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field_name in (
            'assignment_role',
            'assignment_shift_type',
            'assignment_equipment',
        ):
            self.fields[field_name].widget.attrs['form'] = 'employee-card-form'
        employee = self.instance if self.instance and self.instance.pk else None
        if not employee:
            return
        self.initial['schedule_revision'] = self.current_schedule_revision(employee)
        self.fields['watch_composition'].disabled = True
        # Older open cards omit both disabled schedule controls and the revision.
        self.schedule_editable = not self.is_bound or bool(self.data.get(self.add_prefix('schedule_revision')))
        for field_name in ('work_schedule', 'brigade_number'):
            self.fields[field_name].disabled = not self.schedule_editable

        assignments = self.open_assignments(employee)
        active_assignment = next((row for row in assignments if row.status == AssignmentStatus.ACCEPTED), None)
        available_accesses = (
            employee.accesses
            .filter(role__is_active=True, is_active=True)
            .exclude(status=EmployeeAccess.Status.DEACTIVATED)
            .select_related('role')
            .order_by('role__name')
        )
        selected_specialization = employee.base_specialization
        if self.is_bound:
            specialization_id = self.data.get(self.add_prefix('base_specialization'))
            if specialization_id and str(specialization_id).isdigit():
                selected_specialization = (
                    ProductionSpecialization.objects
                    .select_related('access_role')
                    .filter(pk=int(specialization_id))
                    .first()
                )
        available_role_ids = set(available_accesses.values_list('role_id', flat=True))
        if active_assignment:
            available_role_ids.add(active_assignment.role_id)
        if selected_specialization and selected_specialization.access_role_id:
            available_role_ids.add(selected_specialization.access_role_id)
        available_roles = Role.objects.filter(id__in=available_role_ids).order_by('name')
        self.fields['assignment_role'].queryset = available_roles

        selected_role_id = active_assignment.role_id if active_assignment else None
        selected_role_id = selected_role_id or available_roles.values_list('id', flat=True).first()

        equipment_ids = set()
        equipment_role_codes = available_roles.filter(
            code__in=WORK_ASSIGNMENT_ROLE_EQUIPMENT_TYPES,
        ).values_list('code', flat=True)
        for role_code in equipment_role_codes:
            equipment_ids.update(equipment_queryset_for_work_role(role_code).values_list('id', flat=True))
        equipment_queryset = (
            Equipment.objects
            .filter(id__in=equipment_ids)
            .select_related('equipment_type', 'model')
            .order_by('equipment_type__name', 'garage_number')
        )
        if active_assignment and not equipment_queryset.filter(id=active_assignment.equipment_id).exists():
            equipment_queryset = Equipment.objects.filter(
                id__in=[*equipment_queryset.values_list('id', flat=True), active_assignment.equipment_id],
            ).select_related('equipment_type', 'model').order_by('garage_number')
        self.fields['assignment_equipment'].queryset = equipment_queryset
        occupied_assignments = (
            EquipmentAssignment.objects.within_watch()
            .filter(
                equipment_id__in=equipment_queryset.values_list('id', flat=True),
                status=AssignmentStatus.ACCEPTED,
                ended_at__isnull=True,
                shift__isnull=True,
                role__isnull=False,
                shift_type__in=WorkShiftType.values,
            )
            .exclude(employee=employee)
            .select_related('employee')
            .order_by('equipment_id', 'shift_type', '-assigned_at')
        )
        busy_assignments = {}
        for assignment in occupied_assignments:
            equipment_busy = busy_assignments.setdefault(assignment.equipment_id, {})
            equipment_busy.setdefault(assignment.shift_type, assignment.employee.full_name)
        self.fields['assignment_equipment'].widget.busy_assignments = busy_assignments

        initial_controls = {
            'assignment_role': str(selected_role_id or ''),
            'assignment_shift_type': active_assignment.shift_type if active_assignment else '',
            'assignment_equipment': str(active_assignment.equipment_id) if active_assignment else '',
        }
        self.initial.update(initial_controls)
        self.assignment_changed = False
        self.assignment_stale = False
        self.assignment_state = self.assignment_fingerprint(assignments)
        self.initial['assignment_revision'] = signing.dumps(
            (employee.pk, initial_controls, self.assignment_state), salt=self.assignment_salt,
        )
        if self.is_bound:
            self.read_assignment_intent(employee, initial_controls)

    @staticmethod
    def open_assignments(employee, *, lock=False):
        rows = EquipmentAssignment.objects.within_watch().filter(
            employee=employee, status__in=(AssignmentStatus.PENDING, AssignmentStatus.ACCEPTED),
            ended_at__isnull=True, shift__isnull=True, role__isnull=False, shift_type__isnull=False,
        ).order_by('-assigned_at', '-pk')
        if lock:
            rows = rows.select_for_update()
        return list(rows)

    @staticmethod
    def assignment_fingerprint(assignments):
        values = [(row.pk, row.status, row.role_id, row.shift_type, row.equipment_id) for row in assignments]
        return salted_hmac('users.employee.assignment.state', json.dumps(values)).hexdigest()

    def read_assignment_intent(self, employee, current):
        submitted = {name: self.data[self.add_prefix(name)] for name in self.assignment_fields
                     if self.add_prefix(name) in self.data}
        token = self.data.get(self.add_prefix('assignment_revision'))
        baseline = current
        current_state = self.assignment_state
        if token:
            try:
                owner, baseline, self.assignment_state = signing.loads(token, salt=self.assignment_salt)
            except signing.BadSignature:
                self.assignment_stale = True
                return
            if owner != employee.pk:
                self.assignment_stale = True
                return
        if submitted:
            # A disabled equipment dropdown is omitted when the operator clears the shift.
            if submitted.get('assignment_shift_type') == '':
                submitted.setdefault('assignment_equipment', '')
            new_controls = {**baseline, **submitted}
            if (new_controls['assignment_equipment'] or baseline['assignment_equipment']
                    or new_controls['assignment_shift_type'] != baseline['assignment_shift_type']):
                self.assignment_changed = baseline != new_controls
        if self.assignment_changed:
            # Partial requests and pre-update cards have no reliable edit baseline.
            if not token or current_state != self.assignment_state or set(submitted) != set(self.assignment_fields):
                self.assignment_stale = True
        if not self.assignment_changed:
            # A concurrent assignment may have invalidated old dropdown options.
            # When the card is redisplayed, show the currently available values.
            self.data = self.data.copy()
            for name, value in current.items():
                self.data[self.add_prefix(name)] = value
            self.data[self.add_prefix('assignment_revision')] = self.initial['assignment_revision']

    def validate_assignment_revision(self, employee):
        if self.assignment_changed:
            current = self.assignment_fingerprint(self.open_assignments(employee, lock=True))
            if self.assignment_stale or self.assignment_state != current:
                raise ValidationError(self.assignment_conflict, code='stale_assignment')

    def validate_protected_profile(self, employee):
        expected_values = {
            'work_schedule': str(employee.work_schedule_id or ''),
            'brigade_number': str(employee.brigade_number or ''),
            'watch_composition': str(employee.watch_composition_id or ''),
        }
        if self.schedule_editable:
            if self.add_prefix('work_schedule') not in self.data:
                raise ValidationError('Повторите сохранение с выбранным графиком.', code='schedule_correction')
            if self.cleaned_data['schedule_revision'] != self.current_schedule_revision(employee):
                raise ValidationError('График уже изменён. Откройте карточку заново.', code='stale_schedule')
            expected_values.pop('work_schedule')
            expected_values.pop('brigade_number')
        for field_name, expected_value in expected_values.items():
            prefixed_name = self.add_prefix(field_name)
            if prefixed_name not in self.data:
                continue
            submitted_value = str(self.data.get(prefixed_name) or '').strip()
            if submitted_value != expected_value:
                raise ValidationError(
                    self.WATCH_PROFILE_EDIT_ERROR,
                    code='admin_watch_profile_forbidden',
                )

        rotation_name = self.add_prefix('rotation')
        if rotation_name in self.data:
            submitted_rotation = str(self.data.get(rotation_name) or '').strip()
            if submitted_rotation != str(employee.rotation or '').strip():
                raise ValidationError(
                    self.WATCH_PROFILE_EDIT_ERROR,
                    code='admin_watch_profile_forbidden',
                )

    def clean(self):
        cleaned_data = super().clean()
        if self.assignment_stale:
            raise ValidationError(self.assignment_conflict, code='stale_assignment')
        if not self.assignment_changed:
            return cleaned_data
        role = cleaned_data.get('assignment_role')
        shift_type = cleaned_data.get('assignment_shift_type')
        equipment = cleaned_data.get('assignment_equipment')
        if shift_type and not equipment:
            self.add_error('assignment_equipment', 'Выберите технику для указанной смены.')
            return cleaned_data
        specialization = cleaned_data.get('base_specialization')
        expected_role = (
            specialization.access_role
            if specialization and specialization.access_role_id
            else None
        )
        if equipment and expected_role and role and role.pk != expected_role.pk:
            self.add_error(
                'assignment_role',
                f'Для специализации «{specialization}» доступно назначение только по роли «{expected_role}».',
            )
            return cleaned_data
        if not equipment:
            return cleaned_data
        if not role:
            self.add_error('assignment_role', 'Выберите рабочую роль.')
        if not shift_type:
            self.add_error('assignment_shift_type', 'Выберите смену 1 или смену 2.')
        if role and shift_type:
            try:
                validate_work_assignment(
                    employee=self.instance,
                    role=role,
                    equipment=equipment,
                    shift_type=shift_type,
                    exclude_assignment=get_active_equipment_assignment(self.instance),
                )
            except ValidationError as error:
                self.add_error('assignment_equipment', error)
        return cleaned_data

    def save(self, commit=True):
        protected_profile = {
            'work_schedule_id': self.instance.work_schedule_id,
            'brigade_number': self.instance.brigade_number,
            'watch_composition_id': self.instance.watch_composition_id,
            'rotation': self.instance.rotation,
        }
        employee = super().save(commit=False)
        for field_name, value in protected_profile.items():
            setattr(employee, field_name, value)
        if commit:
            employee.save()
            self.save_m2m()
        return employee

    def save_work_assignment(self, *, assigned_by):
        equipment = self.cleaned_data.get('assignment_equipment')
        if not equipment:
            clear_active_equipment_assignment(employee=self.instance, assigned_by=assigned_by)
            return None
        assignment, _created = set_active_equipment_assignment(
            employee=self.instance,
            role=self.cleaned_data['assignment_role'],
            equipment=equipment,
            shift_type=self.cleaned_data['assignment_shift_type'],
            assigned_by=assigned_by,
        )
        return assignment


class PersonnelPositionReferenceForm(forms.ModelForm):
    """Maintain the official-position catalogue without allowing invalid links."""

    class Meta:
        model = PersonnelPosition
        fields = (
            'name',
            'code',
            'settlement_category',
            'requires_equipment',
            'requires_specialization',
            'allowed_specializations',
            'default_specialization',
            'is_active',
        )
        widgets = {
            'allowed_specializations': forms.CheckboxSelectMultiple,
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        current_default_id = getattr(self.instance, 'default_specialization_id', None)
        current_allowed_ids = (
            self.instance.allowed_specializations.values_list('id', flat=True)
            if self.instance and self.instance.pk
            else []
        )
        visible_specializations = ProductionSpecialization.objects.filter(
            Q(is_active=True)
            | Q(pk=current_default_id)
            | Q(pk__in=current_allowed_ids)
        ).select_related('equipment_type', 'access_role').order_by('name')
        self.fields['allowed_specializations'].queryset = visible_specializations
        self.fields['default_specialization'].queryset = visible_specializations
        self.fields['allowed_specializations'].help_text = (
            'Определяют, какие базовые специализации можно выбрать для этой кадровой должности.'
        )
        self.fields['default_specialization'].help_text = (
            'Подставляется автоматически при создании сотрудника, если не выбрано другое допустимое значение.'
        )

    def clean(self):
        cleaned_data = super().clean()
        allowed_specializations = cleaned_data.get('allowed_specializations')
        default_specialization = cleaned_data.get('default_specialization')
        requires_specialization = cleaned_data.get('requires_specialization')
        if requires_specialization and not allowed_specializations:
            self.add_error(
                'allowed_specializations',
                'Для этой кадровой должности выберите хотя бы одну производственную специализацию.',
            )
        if (
            default_specialization
            and allowed_specializations is not None
            and default_specialization not in allowed_specializations
        ):
            self.add_error(
                'default_specialization',
                'Специализация по умолчанию должна входить в разрешенный список.',
            )
        return cleaned_data


class AdminAccessRoleForm(forms.Form):
    role = forms.ModelChoiceField(
        label='Роль',
        queryset=Role.objects.filter(is_active=True).exclude(code=CONTRACTOR_DISPATCHER).order_by('name'),
        required=True,
    )


class AdminAccessBlockForm(forms.Form):
    reason = forms.CharField(label='Причина блокировки', required=False, widget=forms.Textarea(attrs={'rows': 2}))


def normalize_phone(value):
    digits = ''.join(char for char in str(value or '') if char.isdigit())
    if len(digits) == 11 and digits.startswith('8'):
        return f'7{digits[1:]}'
    return digits


def is_valid_russian_mobile_phone(value):
    digits = normalize_phone(value)
    return len(digits) == 11 and digits.startswith('79')


class AccessActivationForm(forms.Form):
    reject_weak_pin = True

    new_access_code = forms.CharField(
        label='Новый PIN',
        min_length=6,
        max_length=6,
        widget=forms.PasswordInput(attrs={
            'inputmode': 'numeric',
            'autocomplete': 'new-password',
            'placeholder': '000000',
            'maxlength': '6',
            'pattern': '[0-9]{6}',
            'data-pin-input': '1',
            'data-hint': '6 цифр, без простых последовательностей.',
            'aria-describedby': 'activation-new-pin-hint',
        }),
    )
    confirm_access_code = forms.CharField(
        label='Повторите PIN',
        min_length=6,
        max_length=6,
        widget=forms.PasswordInput(attrs={
            'inputmode': 'numeric',
            'autocomplete': 'new-password',
            'placeholder': '000000',
            'maxlength': '6',
            'pattern': '[0-9]{6}',
            'data-pin-input': '1',
            'data-hint': 'Повторите тот же PIN.',
            'aria-describedby': 'activation-confirm-pin-hint',
        }),
    )

    def __init__(self, *args, access=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.access = access

    def clean_new_access_code(self):
        code = self.cleaned_data['new_access_code'].strip()
        if not code.isdigit() or len(code) != 6:
            raise ValidationError('PIN должен состоять ровно из 6 цифр.')
        if self.access and code == self.access.access_code:
            raise ValidationError('Новый PIN не должен совпадать с временным.')
        weak_codes = {
            '012345', '123456', '234567', '345678', '456789',
            '987654', '876543', '765432', '654321', '543210',
        }
        if self.reject_weak_pin and (len(set(code)) == 1 or code in weak_codes):
            raise ValidationError('Этот PIN слишком простой. Выберите другую комбинацию.')
        if self.access and EmployeeAccess.objects.filter(
            employee=self.access.employee,
            access_code=code,
            is_active=True,
        ).exclude(id=self.access.id).exists():
            raise ValidationError('Этот пинкод нельзя использовать. Выберите другой.')
        return code

    def clean(self):
        cleaned_data = super().clean()
        new_code = cleaned_data.get('new_access_code')
        confirm_code = cleaned_data.get('confirm_access_code')
        if new_code and confirm_code and new_code != confirm_code:
            self.add_error('confirm_access_code', 'PIN-коды не совпадают.')
        return cleaned_data


class DriverPrimaryRegistrationForm(forms.ModelForm):
    class Meta:
        model = DriverPrimaryRegistration
        fields = ['dormitory_section']
        labels = {
            'dormitory_section': 'Место проживания',
        }

    def __init__(self, *args, employee=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.employee = employee
        self.fields['dormitory_section'].queryset = DormitorySection.objects.select_related('block__dormitory').order_by(
            'block__dormitory__number',
            'block__name',
            'name',
        )


class DriverOpenShiftForm(forms.ModelForm):
    shift_type = forms.ChoiceField(label='Смена', choices=EmployeeShift._meta.get_field('shift_type').choices)
    truck = forms.ModelChoiceField(label='Самосвал', queryset=Equipment.objects.none())
    client_action_id = forms.CharField(widget=forms.HiddenInput, required=False)

    class Meta:
        model = EmployeeShift
        fields = ['shift_type', 'truck', 'start_fuel', 'start_mileage', 'start_engine_hours']
        labels = {
            'start_fuel': 'Топливо на начало смены',
            'start_mileage': 'Одометр на начало смены',
            'start_engine_hours': 'Моточасы на начало смены',
        }
        widgets = {
            'start_fuel': forms.NumberInput(attrs={'step': '1', 'min': '0', 'inputmode': 'numeric', 'pattern': '[0-9]*'}),
            'start_mileage': forms.NumberInput(attrs={'step': '1', 'min': '0', 'inputmode': 'numeric', 'pattern': '[0-9]*'}),
            'start_engine_hours': forms.NumberInput(attrs={'step': '1', 'min': '0', 'inputmode': 'numeric', 'pattern': '[0-9]*'}),
        }

    def __init__(self, *args, employee=None, work_assignment=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.employee = employee
        self.work_assignment = work_assignment
        self.fields['truck'].queryset = Equipment.objects.filter(equipment_type__name='Самосвал', is_active=True).select_related('model').order_by('garage_number')
        self.fields['truck'].widget.attrs['onchange'] = "if (this.value) window.location='?truck=' + this.value;"
        self.fields['start_fuel'].required = True
        self.fields['start_mileage'].required = True
        self.fields['start_engine_hours'].required = True
        normalize_whole_shift_initial(self)
        if work_assignment:
            self.fields.pop('shift_type')
            self.fields.pop('truck')

    def clean(self):
        cleaned_data = super().clean()
        reject_fractional_shift_readings(
            self,
            cleaned_data,
            ('start_fuel', 'start_mileage', 'start_engine_hours'),
        )
        if self.work_assignment:
            shift_type = self.work_assignment.shift_type
            truck = self.work_assignment.equipment
            cleaned_data['shift_type'] = shift_type
            cleaned_data['truck'] = truck
        else:
            shift_type = cleaned_data.get('shift_type')
            truck = cleaned_data.get('truck')
        if not shift_type or not truck:
            return cleaned_data

        truck_busy_shift = (
            EmployeeShift.objects
            .select_related('employee', 'equipment', 'equipment__equipment_type')
            .filter(equipment=truck, closed_at__isnull=True)
            .order_by('id')
            .first()
        )
        if truck_busy_shift:
            from shifts.services import open_shift_conflict_message

            raise ValidationError(open_shift_conflict_message(truck_busy_shift))

        if 'start_fuel' not in self.errors:
            from shifts.services import validate_driver_fuel_reading
            try:
                validate_driver_fuel_reading(truck, cleaned_data.get('start_fuel'))
            except ValidationError as error:
                self.add_error('start_fuel', error)

        return cleaned_data


class DriverCloseShiftForm(forms.ModelForm):
    client_action_id = forms.CharField(widget=forms.HiddenInput, required=False)
    reading_confirmation_token = forms.CharField(widget=forms.HiddenInput, required=False)

    class Meta:
        model = EmployeeShift
        fields = ['end_fuel', 'end_mileage', 'end_engine_hours']
        labels = {
            'end_fuel': 'Топливо на конец смены',
            'end_mileage': 'Одометр на конец смены',
            'end_engine_hours': 'Моточасы на конец смены',
        }
        widgets = {
            'end_fuel': forms.NumberInput(attrs={'step': '1', 'min': '0', 'inputmode': 'numeric', 'pattern': '[0-9]*'}),
            'end_mileage': forms.NumberInput(attrs={'step': '1', 'min': '0', 'inputmode': 'numeric', 'pattern': '[0-9]*'}),
            'end_engine_hours': forms.NumberInput(attrs={'step': '1', 'min': '0', 'inputmode': 'numeric', 'pattern': '[0-9]*'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field_name in ('end_fuel', 'end_mileage', 'end_engine_hours'):
            self.fields[field_name].required = True
        normalize_whole_shift_initial(self)

    def clean(self):
        cleaned_data = super().clean()
        reject_fractional_shift_readings(
            self,
            cleaned_data,
            ('end_fuel', 'end_mileage', 'end_engine_hours'),
        )
        if self.instance and self.instance.pk and not self.errors:
            from shifts.services import validate_driver_close_readings
            try:
                validate_driver_close_readings(
                    self.instance,
                    end_fuel=cleaned_data.get('end_fuel'),
                    end_mileage=cleaned_data.get('end_mileage'),
                    end_engine_hours=cleaned_data.get('end_engine_hours'),
                )
            except ValidationError as error:
                if hasattr(error, 'error_dict'):
                    for field_name, field_errors in error.error_dict.items():
                        for field_error in field_errors:
                            self.add_error(field_name, field_error)
                else:
                    self.add_error('end_fuel', error)
        return cleaned_data
