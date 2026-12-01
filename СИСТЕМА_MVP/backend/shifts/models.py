from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone


class ShiftType(models.TextChoices):
    DAY = 'day', 'Первая смена'
    NIGHT = 'night', 'Вторая смена'


class PlanCalculationMode(models.TextChoices):
    TRIPS = 'trips', 'По рейсам'
    VOLUME = 'volume_m3', 'По объему, м3'
    TONNAGE = 'tonnage', 'По тоннажу'
    MIXED = 'mixed', 'Смешанный'


class PlanAssignmentStatus(models.TextChoices):
    ASSIGNED = 'assigned', 'План назначен'
    NO_PLAN_GROUP = 'no_plan_group', 'Нет группы плана'
    NO_ACTIVE_PLAN = 'no_active_plan', 'Нет активного плана'


class EquipmentPlanGroup(models.Model):
    code = models.SlugField('Код группы', max_length=64, unique=True)
    name = models.CharField('Группа техники', max_length=128, unique=True)
    calculation_mode = models.CharField(
        'Тип расчета',
        max_length=16,
        choices=PlanCalculationMode.choices,
        default=PlanCalculationMode.TRIPS,
    )
    plan_value = models.DecimalField('Значение плана', max_digits=12, decimal_places=2, null=True, blank=True)
    equipment = models.ManyToManyField(
        'references.Equipment',
        verbose_name='Техника в группе',
        related_name='plan_groups',
        blank=True,
    )
    is_active = models.BooleanField('Активен', default=True)
    active_from = models.DateField('Дата начала действия', default=timezone.localdate)
    comment = models.TextField('Комментарий', blank=True)
    updated_by = models.ForeignKey(
        'users.Employee',
        verbose_name='Кто изменил',
        on_delete=models.SET_NULL,
        related_name='updated_equipment_plan_groups',
        null=True,
        blank=True,
    )
    created_at = models.DateTimeField('Создан', auto_now_add=True)
    updated_at = models.DateTimeField('Изменен', auto_now=True)

    def __init__(self, *args, **kwargs):
        use_production_default = not args and 'active_from' not in kwargs
        super().__init__(*args, **kwargs)
        if use_production_default:
            from core.production_time import production_work_date

            self.active_from = production_work_date()

    class Meta:
        verbose_name = 'Ежесменный план техники'
        verbose_name_plural = 'Ежесменные планы техники'
        ordering = ['name']

    @property
    def equipment_list(self):
        items = list(self.equipment.select_related('equipment_type', 'model').order_by('equipment_type__name', 'garage_number'))
        return ', '.join(str(item) for item in items) if items else 'Техника не выбрана'

    @property
    def plan_unit(self):
        if self.calculation_mode == PlanCalculationMode.TRIPS:
            return 'рейсов'
        if self.calculation_mode == PlanCalculationMode.VOLUME:
            return 'м³'
        if self.calculation_mode == PlanCalculationMode.TONNAGE:
            return 'т'
        return ''

    def __str__(self):
        return self.name


class WatchPeriod(models.Model):
    IMMUTABLE_FIELDS = (
        'name',
        'watch_composition_id',
        'starts_on',
        'ends_on',
    )

    name = models.CharField('Название вахты', max_length=128)
    watch_composition = models.ForeignKey(
        'users.WatchComposition',
        verbose_name='Утверждённый состав вахты',
        on_delete=models.PROTECT,
        related_name='watch_periods',
        null=True,
    )
    starts_on = models.DateField('Дата начала')
    ends_on = models.DateField('Дата окончания')
    is_active = models.BooleanField('Активна', default=True)

    class Meta:
        verbose_name = 'Вахта'
        verbose_name_plural = 'Вахты'
        ordering = ['-starts_on']

    def _changed_structural_fields(self):
        if not self.pk:
            return ()
        original = (
            type(self).objects
            .filter(pk=self.pk)
            .values(*self.IMMUTABLE_FIELDS)
            .first()
        )
        if original is None:
            return ()
        return tuple(
            field
            for field in self.IMMUTABLE_FIELDS
            if getattr(self, field) != original[field]
        )

    def validate_structural_immutability(self):
        changed_fields = self._changed_structural_fields()
        if changed_fields:
            raise ValidationError(
                'Структурные поля существующей вахты менять нельзя. '
                'Деактивируйте её и создайте новый календарный период.'
            )

    def clean(self):
        super().clean()
        self.validate_structural_immutability()

    def save(self, *args, **kwargs):
        self.validate_structural_immutability()
        return super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class EmployeeWatchShiftChange(models.Model):
    """Dated planned shift bounded by a watch or the planned checkout."""

    employee = models.ForeignKey('users.Employee', on_delete=models.PROTECT, related_name='watch_shift_changes')
    watch_period = models.ForeignKey(
        WatchPeriod, on_delete=models.PROTECT, related_name='employee_shift_changes', null=True, blank=True,
    )
    checkout_at = models.DateTimeField('Плановый выезд', null=True, blank=True)
    effective_on = models.DateField()
    shift_type = models.CharField(max_length=8, choices=ShiftType.choices)
    changed_by_access = models.ForeignKey('users.EmployeeAccess', on_delete=models.PROTECT)
    changed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=['employee', 'watch_period', 'effective_on'])]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(shift_type__in=ShiftType.values), name='employee_watch_shift_type_valid',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(watch_period__isnull=False, checkout_at__isnull=True)
                    | models.Q(watch_period__isnull=True, checkout_at__isnull=False)
                ),
                name='employee_watch_shift_one_end',
            ),
        ]


class BrigadePhaseImmutableQuerySet(models.QuerySet):
    WRITE_FORBIDDEN_MESSAGE = (
        'Календарь фаз бригад изменяется только закрытыми доменными командами.'
    )

    def _raise_write_forbidden(self):
        raise ValidationError(
            self.WRITE_FORBIDDEN_MESSAGE,
            code='shifts.brigade_phase.public_write_forbidden',
        )

    def create(self, **kwargs):
        self._raise_write_forbidden()

    def get_or_create(self, defaults=None, **kwargs):
        self._raise_write_forbidden()

    def update_or_create(self, defaults=None, create_defaults=None, **kwargs):
        self._raise_write_forbidden()

    def update(self, **kwargs):
        self._raise_write_forbidden()

    def bulk_create(self, objs, *args, **kwargs):
        self._raise_write_forbidden()

    def bulk_update(self, objs, fields, batch_size=None):
        self._raise_write_forbidden()

    def delete(self):
        self._raise_write_forbidden()


class BrigadePhaseImmutableModel(models.Model):
    objects = BrigadePhaseImmutableQuerySet.as_manager()

    class Meta:
        abstract = True

    @classmethod
    def _write_forbidden_error(cls):
        return ValidationError(
            BrigadePhaseImmutableQuerySet.WRITE_FORBIDDEN_MESSAGE,
            code='shifts.brigade_phase.public_write_forbidden',
        )

    def save(self, *args, **kwargs):
        raise self._write_forbidden_error()

    def delete(self, *args, **kwargs):
        raise self._write_forbidden_error()


class WatchPeriodBrigadePhaseVersion(BrigadePhaseImmutableModel):
    class Status(models.TextChoices):
        DRAFT = 'draft', 'Черновик'
        CONFIRMED = 'confirmed', 'Утверждена'
        SUPERSEDED = 'superseded', 'Заменена'

    watch_period = models.ForeignKey(
        WatchPeriod,
        verbose_name='Период вахты',
        on_delete=models.PROTECT,
        related_name='brigade_phase_versions',
    )
    work_schedule = models.ForeignKey(
        'users.WorkSchedule',
        verbose_name='График работы',
        on_delete=models.PROTECT,
        related_name='watch_period_phase_versions',
    )
    version_number = models.PositiveIntegerField('Номер версии')
    status = models.CharField(
        'Статус',
        max_length=16,
        choices=Status.choices,
        default=Status.DRAFT,
        db_index=True,
    )
    based_on_version = models.ForeignKey(
        'self',
        verbose_name='Основана на версии',
        on_delete=models.PROTECT,
        related_name='replacement_versions',
        null=True,
        blank=True,
    )
    created_by_access = models.ForeignKey(
        'users.EmployeeAccess',
        verbose_name='Доступ создателя',
        on_delete=models.PROTECT,
        related_name='created_brigade_phase_versions',
    )
    confirmed_by_access = models.ForeignKey(
        'users.EmployeeAccess',
        verbose_name='Доступ подтвердившего',
        on_delete=models.PROTECT,
        related_name='confirmed_brigade_phase_versions',
        null=True,
        blank=True,
    )
    superseded_by_access = models.ForeignKey(
        'users.EmployeeAccess',
        verbose_name='Доступ заменившего',
        on_delete=models.PROTECT,
        related_name='superseded_brigade_phase_versions',
        null=True,
        blank=True,
    )
    confirmed_at = models.DateTimeField('Утверждена', null=True, blank=True)
    superseded_at = models.DateTimeField('Заменена', null=True, blank=True)
    created_at = models.DateTimeField('Создана', auto_now_add=True)
    source_snapshot = models.JSONField('Снимок официального источника')
    source_fingerprint = models.CharField(
        'SHA-256 снимка официального источника',
        max_length=64,
    )

    class Meta:
        verbose_name = 'Версия календаря фаз бригад'
        verbose_name_plural = 'Версии календаря фаз бригад'
        ordering = ['watch_period_id', 'work_schedule_id', '-version_number', '-pk']
        indexes = [
            models.Index(
                fields=['watch_period', 'work_schedule', 'status'],
                name='watch_phase_period_status_idx',
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['watch_period', 'work_schedule', 'version_number'],
                name='uniq_watch_phase_revision',
            ),
            models.UniqueConstraint(
                fields=['watch_period', 'work_schedule'],
                condition=models.Q(status='confirmed'),
                name='uniq_watch_phase_confirmed',
            ),
            models.CheckConstraint(
                condition=models.Q(version_number__gte=1),
                name='watch_phase_version_gte_1',
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=['draft', 'confirmed', 'superseded']),
                name='watch_phase_status_valid',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        status='draft',
                        confirmed_by_access__isnull=True,
                        superseded_by_access__isnull=True,
                        confirmed_at__isnull=True,
                        superseded_at__isnull=True,
                    )
                    | models.Q(
                        status='confirmed',
                        confirmed_by_access__isnull=False,
                        superseded_by_access__isnull=True,
                        confirmed_at__isnull=False,
                        superseded_at__isnull=True,
                    )
                    | models.Q(
                        status='superseded',
                        confirmed_by_access__isnull=False,
                        superseded_by_access__isnull=False,
                        confirmed_at__isnull=False,
                        superseded_at__isnull=False,
                    )
                ),
                name='watch_phase_status_audit',
            ),
            models.CheckConstraint(
                condition=(
                    ~models.Q(status='superseded')
                    | models.Q(superseded_at__gte=models.F('confirmed_at'))
                ),
                name='watch_phase_supersede_order',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(based_on_version__isnull=True)
                    | ~models.Q(pk=models.F('based_on_version_id'))
                ),
                name='watch_phase_not_self_based',
            ),
        ]

    def __str__(self):
        return (
            f'{self.watch_period} / {self.work_schedule} / '
            f'версия {self.version_number}'
        )


class WatchPeriodBrigadePhaseRow(BrigadePhaseImmutableModel):
    class Phase(models.TextChoices):
        DAY = 'day', 'Первая смена'
        NIGHT = 'night', 'Вторая смена'
        OFF = 'off', 'Межвахта'

    version = models.ForeignKey(
        WatchPeriodBrigadePhaseVersion,
        verbose_name='Версия календаря фаз',
        on_delete=models.CASCADE,
        related_name='rows',
    )
    brigade_number = models.PositiveSmallIntegerField('Номер бригады')
    phase = models.CharField('Фаза бригады', max_length=16, choices=Phase.choices)

    class Meta:
        verbose_name = 'Строка календаря фаз бригад'
        verbose_name_plural = 'Строки календаря фаз бригад'
        ordering = ['version_id', 'brigade_number', 'pk']
        constraints = [
            models.UniqueConstraint(
                fields=['version', 'brigade_number'],
                name='uniq_watch_phase_brigade',
            ),
            models.CheckConstraint(
                condition=models.Q(brigade_number__gte=1),
                name='watch_phase_brigade_gte_1',
            ),
            models.CheckConstraint(
                condition=models.Q(phase__in=['day', 'night', 'off']),
                name='watch_phase_value_valid',
            ),
        ]

    def __str__(self):
        return f'{self.version} / бригада {self.brigade_number}: {self.phase}'


class EmployeeShift(models.Model):
    employee = models.ForeignKey('users.Employee', verbose_name='Сотрудник', on_delete=models.PROTECT)
    shift_type = models.CharField('Смена', max_length=16, choices=ShiftType.choices)
    workplace_code = models.CharField('Рабочий контур', max_length=32, blank=True, db_index=True)
    parallel_role_slot = models.BooleanField(default=False, db_default=False, editable=False)
    watch_period = models.ForeignKey(WatchPeriod, verbose_name='Вахта', on_delete=models.PROTECT, null=True, blank=True)
    equipment = models.ForeignKey('references.Equipment', verbose_name='Техника', on_delete=models.PROTECT, null=True, blank=True)
    start_fuel = models.DecimalField('Топливо на начало', max_digits=10, decimal_places=2, null=True, blank=True)
    start_mileage = models.DecimalField('Пробег на начало', max_digits=10, decimal_places=2, null=True, blank=True)
    start_engine_hours = models.DecimalField('Моточасы на начало', max_digits=10, decimal_places=2, null=True, blank=True)
    end_fuel = models.DecimalField('Топливо на конец', max_digits=10, decimal_places=2, null=True, blank=True)
    end_mileage = models.DecimalField('Пробег на конец', max_digits=10, decimal_places=2, null=True, blank=True)
    end_engine_hours = models.DecimalField('Моточасы на конец', max_digits=10, decimal_places=2, null=True, blank=True)
    opened_at = models.DateTimeField('Открыта')
    closed_at = models.DateTimeField('Закрыта', null=True, blank=True)
    opened_by = models.ForeignKey('users.Employee', verbose_name='Кто открыл', on_delete=models.PROTECT, related_name='opened_shifts', null=True, blank=True)
    closed_by = models.ForeignKey('users.Employee', verbose_name='Кто закрыл', on_delete=models.PROTECT, related_name='closed_shifts', null=True, blank=True)
    is_service_closed = models.BooleanField('Служебное закрытие', default=False)
    service_close_kind = models.CharField(
        'Вид служебного закрытия',
        max_length=16,
        blank=True,
        choices=[
            ('neglected', 'Сотрудник не закрыл сам'),
            ('coordinated', 'По согласованию с диспетчером'),
            ('auto_expired', 'Автоматически через 13 часов'),
        ],
        db_index=True,
    )
    service_close_note = models.CharField('Заметка о закрытии', max_length=255, blank=True)
    plan_group = models.ForeignKey(
        EquipmentPlanGroup,
        verbose_name='Группа плана',
        on_delete=models.SET_NULL,
        related_name='shift_snapshots',
        null=True,
        blank=True,
    )
    plan_group_name = models.CharField('Группа плана snapshot', max_length=128, blank=True)
    plan_calculation_mode = models.CharField(
        'Тип расчета snapshot',
        max_length=16,
        choices=PlanCalculationMode.choices,
        blank=True,
    )
    plan_value = models.DecimalField('Значение плана snapshot', max_digits=12, decimal_places=2, null=True, blank=True)
    plan_assigned_at = models.DateTimeField('План назначен', null=True, blank=True)
    plan_status = models.CharField(
        'Статус плана',
        max_length=32,
        choices=PlanAssignmentStatus.choices,
        blank=True,
    )

    class Meta:
        verbose_name = 'Смена сотрудника'
        verbose_name_plural = 'Смены сотрудников'
        ordering = ['-opened_at']
        constraints = [
            models.UniqueConstraint(
                fields=['employee'],
                condition=models.Q(closed_at__isnull=True, parallel_role_slot=False),
                name='unique_open_shift_per_employee',
            ),
            models.UniqueConstraint(
                fields=['employee', 'workplace_code'],
                condition=models.Q(closed_at__isnull=True),
                name='unique_open_shift_per_employee_role',
            ),
            models.UniqueConstraint(
                fields=['equipment'],
                condition=models.Q(closed_at__isnull=True, equipment__isnull=False),
                name='unique_open_shift_per_equipment',
            ),
            models.UniqueConstraint(
                fields=['workplace_code'],
                condition=models.Q(
                    workplace_code='oup',
                    closed_at__isnull=True,
                ),
                name='unique_open_oup_period',
            ),
        ]

    def _watch_period_snapshot_changed(self):
        if self._state.adding or not self.pk:
            return False
        original = (
            type(self).objects
            .filter(pk=self.pk)
            .values('watch_period_id')
            .first()
        )
        return bool(
            original is not None
            and original['watch_period_id'] != self.watch_period_id
        )

    def validate_watch_period_snapshot(self):
        if self._watch_period_snapshot_changed():
            raise ValidationError({
                'watch_period': (
                    'Вахта сохраняется при открытии смены как неизменяемый '
                    'snapshot и не может быть перепривязана позднее.'
                ),
            })

    def clean(self):
        super().clean()
        self.validate_watch_period_snapshot()

    def save(self, *args, **kwargs):
        self.validate_watch_period_snapshot()
        return super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.employee} / {self.get_shift_type_display()} / {self.opened_at:%d.%m.%Y}'


class ShiftClientAction(models.Model):
    action_type = models.CharField('Действие', max_length=64)
    client_action_id = models.CharField('ID действия клиента', max_length=128)
    employee = models.ForeignKey(
        'users.Employee',
        verbose_name='Машинист',
        on_delete=models.PROTECT,
        related_name='shift_client_actions',
    )
    shift = models.ForeignKey(
        EmployeeShift,
        verbose_name='Смена',
        on_delete=models.PROTECT,
        related_name='client_actions',
        null=True,
        blank=True,
    )
    response_payload = models.JSONField('Ответ сервера', default=dict, blank=True)
    request_signature = models.CharField(
        'Подпись запроса',
        max_length=64,
        blank=True,
        default='',
    )
    created_at = models.DateTimeField('Создано', auto_now_add=True)

    class Meta:
        verbose_name = 'Клиентское действие со сменой'
        verbose_name_plural = 'Клиентские действия со сменами'
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['action_type', 'client_action_id'],
                name='unique_shift_client_action',
            ),
        ]


class ShiftReadingCorrection(models.Model):
    class Metric(models.TextChoices):
        FUEL = 'fuel', 'Топливо'
        MILEAGE = 'mileage', 'Одометр'
        ENGINE_HOURS = 'engine_hours', 'Моточасы'

    equipment = models.ForeignKey(
        'references.Equipment',
        verbose_name='Техника',
        on_delete=models.PROTECT,
        related_name='shift_reading_corrections',
    )
    new_shift = models.ForeignKey(
        EmployeeShift,
        verbose_name='Новая смена',
        on_delete=models.PROTECT,
        related_name='reading_corrections',
    )
    previous_shift = models.ForeignKey(
        EmployeeShift,
        verbose_name='Предыдущая смена',
        on_delete=models.PROTECT,
        related_name='handover_corrections',
    )
    metric = models.CharField('Показатель', max_length=32, choices=Metric.choices)
    transferred_value = models.DecimalField('Переданное значение', max_digits=10, decimal_places=2)
    actual_value = models.DecimalField('Фактическое значение', max_digits=10, decimal_places=2)
    employee = models.ForeignKey(
        'users.Employee',
        verbose_name='Сотрудник',
        on_delete=models.PROTECT,
        related_name='shift_reading_corrections',
    )
    corrected_at = models.DateTimeField('Скорректировано', auto_now_add=True)

    class Meta:
        verbose_name = 'Корректировка показаний при передаче смены'
        verbose_name_plural = 'Корректировки показаний при передаче смены'
        ordering = ['-corrected_at']
        constraints = [
            models.UniqueConstraint(
                fields=['new_shift', 'previous_shift', 'metric'],
                name='unique_shift_handover_metric_correction',
            ),
        ]


class DriverShiftReadingConfirmation(models.Model):
    shift = models.OneToOneField(
        EmployeeShift,
        verbose_name='Смена',
        on_delete=models.PROTECT,
        related_name='driver_reading_confirmation',
    )
    employee = models.ForeignKey(
        'users.Employee',
        verbose_name='Водитель',
        on_delete=models.PROTECT,
        related_name='driver_shift_reading_confirmations',
    )
    client_action_id = models.CharField('ID действия клиента', max_length=128, unique=True)
    start_fuel = models.DecimalField('Топливо на начало', max_digits=10, decimal_places=2, null=True, blank=True)
    start_mileage = models.DecimalField('Одометр на начало', max_digits=10, decimal_places=2, null=True, blank=True)
    start_engine_hours = models.DecimalField('Моточасы на начало', max_digits=10, decimal_places=2, null=True, blank=True)
    end_fuel = models.DecimalField('Топливо на конец', max_digits=10, decimal_places=2)
    end_mileage = models.DecimalField('Одометр на конец', max_digits=10, decimal_places=2)
    end_engine_hours = models.DecimalField('Моточасы на конец', max_digits=10, decimal_places=2)
    warnings = models.JSONField('Подтверждённые предупреждения', default=list)
    confirmed_at = models.DateTimeField('Подтверждено водителем', auto_now_add=True)

    class Meta:
        verbose_name = 'Подтверждение аномальных показаний водителем'
        verbose_name_plural = 'Подтверждения аномальных показаний водителем'
        ordering = ['-confirmed_at']

    def __str__(self):
        return f'Аномальные показания подтверждены водителем: смена {self.shift_id}'


class ExcavatorShiftReadingConfirmation(models.Model):
    shift = models.OneToOneField(
        EmployeeShift,
        verbose_name='Смена',
        on_delete=models.PROTECT,
        related_name='excavator_reading_confirmation',
    )
    employee = models.ForeignKey(
        'users.Employee',
        verbose_name='Машинист экскаватора',
        on_delete=models.PROTECT,
        related_name='excavator_shift_reading_confirmations',
    )
    equipment = models.ForeignKey(
        'references.Equipment',
        verbose_name='Экскаватор',
        on_delete=models.PROTECT,
        related_name='excavator_shift_reading_confirmations',
    )
    client_action_id = models.CharField('ID действия клиента', max_length=128, unique=True)
    submitted_fuel_percent = models.DecimalField(
        'Введённое топливо, %',
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
    )
    fuel_capacity_l = models.DecimalField('Вместимость бака, л', max_digits=10, decimal_places=2)
    start_fuel = models.DecimalField('Топливо на начало, л', max_digits=10, decimal_places=2, null=True, blank=True)
    start_engine_hours = models.DecimalField('Моточасы на начало', max_digits=10, decimal_places=2, null=True, blank=True)
    end_fuel = models.DecimalField('Топливо на конец, л', max_digits=10, decimal_places=2)
    end_engine_hours = models.DecimalField('Моточасы на конец', max_digits=10, decimal_places=2)
    warnings = models.JSONField('Подтверждённые предупреждения', default=list)
    confirmed_at = models.DateTimeField('Подтверждено машинистом', auto_now_add=True)

    class Meta:
        verbose_name = 'Подтверждение аномальных показаний машинистом экскаватора'
        verbose_name_plural = 'Подтверждения аномальных показаний машинистами экскаваторов'
        ordering = ['-confirmed_at']

    def __str__(self):
        return f'Аномальные показания подтверждены машинистом: смена {self.shift_id}'


class AchievementPrize(models.Model):
    title = models.CharField('Название', max_length=128, default='План выполнен')
    image = models.ImageField('Призовая картинка', upload_to='achievement_prizes/')
    is_active = models.BooleanField('Активна', default=True)
    updated_at = models.DateTimeField('Обновлена', auto_now=True)

    class Meta:
        verbose_name = 'Приз за выполнение плана'
        verbose_name_plural = 'Призы за выполнение плана'
        ordering = ['-is_active', '-updated_at']

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if self.is_active:
            AchievementPrize.objects.filter(is_active=True).exclude(pk=self.pk).update(is_active=False)

    def __str__(self):
        return self.title


class AchievementUnlock(models.Model):
    user = models.ForeignKey(
        'users.Employee',
        verbose_name='Пользователь',
        on_delete=models.PROTECT,
        related_name='achievement_unlocks',
    )
    equipment = models.ForeignKey(
        'references.Equipment',
        verbose_name='Техника',
        on_delete=models.PROTECT,
        related_name='achievement_unlocks',
    )
    employee_shift = models.ForeignKey(
        EmployeeShift,
        verbose_name='Смена сотрудника',
        on_delete=models.PROTECT,
        related_name='achievement_unlocks',
    )
    prize = models.ForeignKey(
        AchievementPrize,
        verbose_name='Приз',
        on_delete=models.PROTECT,
        related_name='unlocks',
    )
    percent_at_unlock = models.DecimalField('Процент при разблокировке', max_digits=7, decimal_places=1)
    unlocked_at = models.DateTimeField('Разблокирована', auto_now_add=True)
    shown_at = models.DateTimeField('Показана', null=True, blank=True)

    class Meta:
        verbose_name = 'Разблокировка приза'
        verbose_name_plural = 'Разблокировки призов'
        ordering = ['-unlocked_at']
        constraints = [
            models.UniqueConstraint(
                fields=['user', 'equipment', 'employee_shift', 'prize'],
                name='unique_achievement_unlock_per_shift_prize',
            ),
        ]

    def __str__(self):
        return f'{self.user} / {self.equipment} / {self.prize}'


class ShiftPlanScope(models.TextChoices):
    MONTH = 'month', 'Месячный план'
    DAY = 'day_total', 'Суточный план'
    DAY_SHIFT = 'day_shift', 'Первая смена'
    NIGHT_SHIFT = 'night_shift', 'Вторая смена'


class ShiftPlan(models.Model):
    plan_scope = models.CharField(
        'Тип плана',
        max_length=16,
        choices=ShiftPlanScope.choices,
        default=ShiftPlanScope.DAY_SHIFT,
    )
    date = models.DateField('Дата начала действия', default=timezone.localdate)
    shift_type = models.CharField('Расчетная смена', max_length=16, choices=ShiftType.choices, default=ShiftType.DAY)
    name = models.CharField('Название плана', max_length=128, default='Сменный план')
    plan_trips = models.PositiveIntegerField('План рейсов', null=True, blank=True)
    plan_volume_m3 = models.DecimalField('План объема, м3', max_digits=12, decimal_places=2, null=True, blank=True)
    plan_tonnage = models.DecimalField('План тоннажа', max_digits=12, decimal_places=2, null=True, blank=True)
    is_active = models.BooleanField('Активен', default=True)
    created_by = models.ForeignKey(
        'users.Employee',
        verbose_name='Кто создал',
        on_delete=models.SET_NULL,
        related_name='created_shift_plans',
        null=True,
        blank=True,
    )
    comment = models.TextField('Комментарий', blank=True)
    created_at = models.DateTimeField('Создан', auto_now_add=True)
    updated_at = models.DateTimeField('Изменен', auto_now=True)

    def __init__(self, *args, **kwargs):
        use_production_default = not args and 'date' not in kwargs
        super().__init__(*args, **kwargs)
        if use_production_default:
            from core.production_time import production_work_date

            self.date = production_work_date()

    class Meta:
        verbose_name = 'Сменный план'
        verbose_name_plural = 'Сменные планы'
        ordering = ['-date', 'shift_type', 'name']
        unique_together = [('date', 'shift_type', 'name')]

    def __str__(self):
        return f'{self.name} / {self.get_plan_scope_display()}'

    def save(self, *args, **kwargs):
        if self.plan_scope == ShiftPlanScope.NIGHT_SHIFT:
            self.shift_type = ShiftType.NIGHT
        else:
            self.shift_type = ShiftType.DAY
        super().save(*args, **kwargs)


class EquipmentShiftPlan(models.Model):
    shift_plan = models.ForeignKey(
        ShiftPlan,
        verbose_name='Сменный план',
        on_delete=models.CASCADE,
        related_name='equipment_plans',
    )
    equipment = models.ForeignKey(
        'references.Equipment',
        verbose_name='Техника',
        on_delete=models.PROTECT,
        related_name='shift_plans',
    )
    employee = models.ForeignKey(
        'users.Employee',
        verbose_name='Сотрудник',
        on_delete=models.SET_NULL,
        related_name='equipment_shift_plans',
        null=True,
        blank=True,
    )
    plan_trips = models.PositiveIntegerField('План рейсов', null=True, blank=True)
    plan_volume_m3 = models.DecimalField('План объема, м3', max_digits=12, decimal_places=2, null=True, blank=True)
    plan_tonnage = models.DecimalField('План тоннажа', max_digits=12, decimal_places=2, null=True, blank=True)
    calculation_mode = models.CharField(
        'Расчет выполнения',
        max_length=16,
        choices=PlanCalculationMode.choices,
        default=PlanCalculationMode.VOLUME,
    )
    is_active = models.BooleanField('Активен', default=True)
    comment = models.TextField('Комментарий', blank=True)
    created_at = models.DateTimeField('Создан', auto_now_add=True)
    updated_at = models.DateTimeField('Изменен', auto_now=True)

    class Meta:
        verbose_name = 'План техники на смену'
        verbose_name_plural = 'Планы техники на смену'
        ordering = ['shift_plan__date', 'shift_plan__shift_type', 'equipment__garage_number']
        unique_together = [('shift_plan', 'equipment')]

    def __str__(self):
        return f'{self.equipment} / {self.shift_plan}'
