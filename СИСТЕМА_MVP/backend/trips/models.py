from django.db import models
from django.utils import timezone


class TripStatus(models.TextChoices):
    ACTIVE = 'active', 'Активный'
    LOADED_WAITING_UNLOAD = 'loaded_waiting_unload', 'На разгрузку'
    COMPLETED = 'completed', 'Выполнен'
    UNCONTROLLED = 'uncontrolled', 'Разгрузка непроконтролированная'
    CANCELLED = 'cancelled', 'Отменен'


class DispatcherActionType(models.TextChoices):
    SERVICE_CLOSE_SHIFT = 'service_close_shift', 'Служебное закрытие смены'
    CANCEL_ASSIGNMENT = 'cancel_assignment', 'Снятие назначения'
    CANCEL_TRIP = 'cancel_trip', 'Отмена рейса'
    COMPLETE_TRIP = 'complete_trip', 'Служебное завершение рейса'
    MANUAL_TRIP = 'manual_trip', 'Ручной рейс диспетчера'
    CLOSE_DOWNTIME = 'close_downtime', 'Завершение простоя'
    EQUIPMENT_SETTINGS = 'equipment_settings', 'Настройки экскаватора'
    REPORT_SOURCE_CORRECTION = 'report_source_correction', 'Коррекция рейса'


class FreeBucketAcceptanceStatus(models.TextChoices):
    REQUESTED = 'requested', 'Запрошен водителем'
    ACCEPTED = 'accepted', 'Принят под свободный ковш'
    CANCELLED = 'cancelled', 'Отменён до погрузки'
    USED = 'used', 'Погружен'
    CLOSED = 'closed', 'Завершён'


# Принятое/использованное/закрытое право обязано знать, кто его принял: машинист
# (operator) либо отметка водителя без машиниста (accepted_by_driver_action).
_FREE_BUCKET_ACCEPTED_BY_SOMEONE = (
    models.Q(operator__isnull=False)
    | models.Q(accepted_by_driver_action=True, requested_by__isnull=False, accepted_at__isnull=False)
)


class FreeBucketAcceptance(models.Model):
    """One temporary, single-load acceptance without changing primary haul assignment."""

    client_acceptance_id = models.CharField('Неизменяемый ID временного приёма', max_length=128, unique=True)
    truck = models.ForeignKey(
        'references.Equipment', verbose_name='Самосвал', on_delete=models.PROTECT,
        related_name='free_bucket_truck_acceptances',
    )
    excavator = models.ForeignKey(
        'references.Equipment', verbose_name='Экскаватор', on_delete=models.PROTECT,
        related_name='free_bucket_excavator_acceptances',
    )
    operator = models.ForeignKey(
        'users.Employee', verbose_name='Машинист экскаватора', on_delete=models.PROTECT,
        related_name='free_bucket_acceptances', null=True, blank=True,
    )
    loading_shift = models.ForeignKey(
        'shifts.EmployeeShift', verbose_name='Смена приёма', on_delete=models.PROTECT,
        related_name='free_bucket_acceptances', null=True, blank=True,
    )
    requested_by = models.ForeignKey(
        'users.Employee', verbose_name='Водитель, запросивший свободный ковш', on_delete=models.PROTECT,
        related_name='requested_free_bucket_acceptances', null=True, blank=True,
    )
    requesting_shift = models.ForeignKey(
        'shifts.EmployeeShift', verbose_name='Смена водителя при запросе', on_delete=models.PROTECT,
        related_name='requested_free_bucket_acceptances', null=True, blank=True,
    )
    primary_assignment = models.ForeignKey(
        'assignments.HaulAssignment', verbose_name='Основное закрепление при приёме',
        on_delete=models.SET_NULL, null=True, blank=True, related_name='free_bucket_acceptances',
    )
    status = models.CharField(
        'Состояние временного приёма', max_length=16,
        choices=FreeBucketAcceptanceStatus.choices,
        default=FreeBucketAcceptanceStatus.ACCEPTED,
    )
    occurred_at = models.DateTimeField('Принят на устройстве')
    received_at = models.DateTimeField('Принят сервером', default=timezone.now)
    accepted_at = models.DateTimeField('Согласован с машинистом', null=True, blank=True)
    # Ручной режим: у экскаватора никого с приложением, подтверждать запрос некому.
    # Погрузку определяет водитель (правило владельца 3), и его отметка сама
    # принимает запрос временем погрузки. Только с этим признаком принятие живёт
    # без машиниста и его смены (см. ограничения ниже); если машинист на смене
    # был, он записывается, признак всё равно стоит — кнопку нажимал не он.
    accepted_by_driver_action = models.BooleanField('Принят отметкой водителя', default=False)
    cancelled_at = models.DateTimeField('Отменён', null=True, blank=True)
    used_at = models.DateTimeField('Погружен', null=True, blank=True)
    closed_at = models.DateTimeField('Закрыт', null=True, blank=True)
    used_trip = models.OneToOneField(
        'trips.Trip', verbose_name='Рейс свободного ковша', on_delete=models.PROTECT,
        null=True, blank=True, related_name='free_bucket_acceptance',
    )
    work_context_snapshot = models.JSONField('Контекст погрузки при выборе', default=dict, blank=True)

    class Meta:
        verbose_name = 'Приём под свободный ковш'
        verbose_name_plural = 'Приёмы под свободный ковш'
        ordering = ['-occurred_at', '-id']
        constraints = [
            models.UniqueConstraint(
                fields=['truck'],
                condition=models.Q(status__in=[
                    FreeBucketAcceptanceStatus.REQUESTED,
                    FreeBucketAcceptanceStatus.ACCEPTED,
                    FreeBucketAcceptanceStatus.USED,
                ]),
                name='unique_open_free_bucket_acceptance_per_truck',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(requested_by__isnull=True, requesting_shift__isnull=True)
                    | models.Q(requested_by__isnull=False, requesting_shift__isnull=False)
                ),
                name='free_bucket_request_fields_consistent',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(operator__isnull=True, loading_shift__isnull=True, accepted_at__isnull=True)
                    | models.Q(operator__isnull=False, loading_shift__isnull=False, accepted_at__isnull=False)
                    # Принято отметкой водителя без машиниста на смене: время есть, машиниста нет.
                    | models.Q(
                        accepted_by_driver_action=True,
                        requested_by__isnull=False,
                        operator__isnull=True,
                        loading_shift__isnull=True,
                        accepted_at__isnull=False,
                    )
                ),
                name='free_bucket_accept_fields_consistent',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        status=FreeBucketAcceptanceStatus.REQUESTED,
                        requested_by__isnull=False,
                        operator__isnull=True,
                        accepted_by_driver_action=False,
                        cancelled_at__isnull=True,
                        used_at__isnull=True,
                        used_trip__isnull=True,
                        closed_at__isnull=True,
                    )
                    | (
                        models.Q(
                            status=FreeBucketAcceptanceStatus.ACCEPTED,
                            cancelled_at__isnull=True,
                            used_at__isnull=True,
                            used_trip__isnull=True,
                            closed_at__isnull=True,
                        )
                        & _FREE_BUCKET_ACCEPTED_BY_SOMEONE
                    )
                    | models.Q(
                        status=FreeBucketAcceptanceStatus.CANCELLED,
                        requested_by__isnull=False,
                        cancelled_at__isnull=False,
                        used_at__isnull=True,
                        used_trip__isnull=True,
                        closed_at__isnull=True,
                    )
                    | models.Q(
                        status=FreeBucketAcceptanceStatus.CANCELLED,
                        operator__isnull=False,
                        cancelled_at__isnull=False,
                        used_at__isnull=True,
                        used_trip__isnull=True,
                        closed_at__isnull=True,
                    )
                    | (
                        models.Q(
                            status=FreeBucketAcceptanceStatus.USED,
                            cancelled_at__isnull=True,
                            used_at__isnull=False,
                            used_trip__isnull=False,
                            closed_at__isnull=True,
                        )
                        & _FREE_BUCKET_ACCEPTED_BY_SOMEONE
                    )
                    | (
                        models.Q(
                            status=FreeBucketAcceptanceStatus.CLOSED,
                            cancelled_at__isnull=True,
                            used_at__isnull=False,
                            used_trip__isnull=False,
                            closed_at__isnull=False,
                        )
                        & _FREE_BUCKET_ACCEPTED_BY_SOMEONE
                    )
                ),
                name='free_bucket_status_fields_consistent',
            ),
        ]
        indexes = [
            models.Index(fields=['excavator', 'status'], name='free_bucket_exc_status'),
            models.Index(fields=['truck', 'status'], name='free_bucket_truck_status'),
        ]


class Trip(models.Model):
    excavator = models.ForeignKey('references.Equipment', verbose_name='Экскаватор', on_delete=models.PROTECT, related_name='excavator_trips')
    truck = models.ForeignKey('references.Equipment', verbose_name='Самосвал', on_delete=models.PROTECT, related_name='truck_trips')
    excavator_operator = models.ForeignKey('users.Employee', verbose_name='Машинист экскаватора', on_delete=models.PROTECT, related_name='excavator_trips', null=True, blank=True)
    driver = models.ForeignKey('users.Employee', verbose_name='Водитель', on_delete=models.PROTECT, related_name='driver_trips', null=True, blank=True)
    loading_shift = models.ForeignKey('shifts.EmployeeShift', verbose_name='Смена загрузки', on_delete=models.PROTECT, related_name='loaded_trips', null=True, blank=True)
    unloading_shift = models.ForeignKey('shifts.EmployeeShift', verbose_name='Смена разгрузки', on_delete=models.PROTECT, related_name='unloaded_trips', null=True, blank=True)
    rock_type = models.ForeignKey('references.RockType', verbose_name='Порода', on_delete=models.PROTECT)
    dump_point = models.ForeignKey('references.DumpPoint', verbose_name='Точка разгрузки', on_delete=models.PROTECT)
    assigned_dump_point = models.ForeignKey(
        'references.DumpPoint',
        verbose_name='Назначенная точка разгрузки',
        on_delete=models.PROTECT,
        related_name='assigned_trips',
        null=True,
        blank=True,
    )
    actual_dump_point = models.ForeignKey(
        'references.DumpPoint',
        verbose_name='Фактическая точка разгрузки',
        on_delete=models.PROTECT,
        related_name='actual_trips',
        null=True,
        blank=True,
    )
    planned_volume_m3 = models.DecimalField('Плановое задание, м3', max_digits=10, decimal_places=2, null=True, blank=True)
    volume_m3 = models.DecimalField('Объем, м3', max_digits=10, decimal_places=2, null=True, blank=True)
    tonnage = models.DecimalField('Тоннаж', max_digits=10, decimal_places=2, null=True, blank=True)
    loading_horizon = models.CharField('Горизонт погрузки', max_length=64, blank=True)
    loading_point = models.CharField('Точка отгрузки', max_length=64, blank=True, default='')
    loading_block = models.CharField('Блок', max_length=64, blank=True)
    transport_distance_km = models.DecimalField('Плечо транспортировки, км', max_digits=8, decimal_places=2, null=True, blank=True)
    downtime_text = models.CharField('Простои', max_length=255, blank=True)
    note = models.TextField('Примечание', blank=True)
    status = models.CharField('Статус', max_length=32, choices=TripStatus.choices, default=TripStatus.ACTIVE)
    created_at = models.DateTimeField('Создан', auto_now_add=True)
    loaded_at = models.DateTimeField('Погрузка совершена', null=True, blank=True)
    load_received_at = models.DateTimeField('Погрузка получена сервером', null=True, blank=True)
    load_time_source = models.CharField(
        'Источник времени погрузки', max_length=24, default='unknown',
        choices=[('unknown', 'Неизвестно'), ('excavator_device', 'Часы устройства машиниста'),
                 ('driver_device', 'Часы устройства водителя'),
                 ('server_receipt', 'Время получения сервером')],
    )
    completed_at = models.DateTimeField('Выполнен', null=True, blank=True)
    cancelled_at = models.DateTimeField('Отменён', null=True, blank=True)
    is_carryover = models.BooleanField('Переходящий рейс', default=False)
    driver_participation_recorded = models.BooleanField('Участие водителя зафиксировано при отправке', default=False)
    driver_control_shift = models.ForeignKey(
        'shifts.EmployeeShift', verbose_name='Смена водителя, получившая рейс',
        on_delete=models.PROTECT, related_name='controlled_trips', null=True, blank=True,
    )
    operationally_closed_at = models.DateTimeField('Снят с оперативного контроля', null=True, blank=True)
    closure_recorded_by = models.ForeignKey(
        'users.Employee', verbose_name='Автор следующей отгрузки',
        on_delete=models.PROTECT, related_name='uncontrolled_trip_closures', null=True, blank=True,
    )
    superseded_by = models.OneToOneField(
        'self', verbose_name='Следующая отгрузка — основание снятия с контроля',
        on_delete=models.PROTECT, related_name='superseded_trip', null=True, blank=True,
    )
    unload_received_at = models.DateTimeField('Подтверждение разгрузки получено сервером', null=True, blank=True)
    unload_time_source = models.CharField(
        'Источник времени разгрузки', max_length=24, default='unknown',
        choices=[('unknown', 'Неизвестно'), ('driver_device', 'Часы устройства водителя'),
                 ('server_receipt', 'Время получения сервером')],
    )

    class Meta:
        verbose_name = 'Рейс'
        verbose_name_plural = 'Рейсы'
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['truck'],
                condition=models.Q(status__in=(
                    TripStatus.ACTIVE,
                    TripStatus.LOADED_WAITING_UNLOAD,
                )),
                name='uniq_open_trip_per_truck',
            ),
        ]

    @property
    def loading_location(self):
        return self.loading_point or ' / '.join(part for part in (self.loading_horizon, self.loading_block) if part)

    def save(self, *args, **kwargs):
        if (
            self.status == TripStatus.CANCELLED
            and self.cancelled_at is None
        ):
            self.cancelled_at = timezone.now()
            update_fields = kwargs.get('update_fields')
            if update_fields is not None:
                kwargs['update_fields'] = tuple(dict.fromkeys((
                    *update_fields,
                    'cancelled_at',
                )))
        return super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.truck} -> {self.dump_point} ({self.rock_type})'


OPEN_TRIP_STATUSES = (TripStatus.ACTIVE, TripStatus.LOADED_WAITING_UNLOAD)


class TripClientAction(models.Model):
    action_type = models.CharField('Тип действия клиента', max_length=64)
    client_action_id = models.CharField('ID действия клиента', max_length=128)
    trip = models.ForeignKey('trips.Trip', verbose_name='Рейс', on_delete=models.PROTECT, related_name='client_actions')
    actor = models.ForeignKey('users.Employee', verbose_name='Кто выполнил действие', on_delete=models.PROTECT, related_name='trip_client_actions')
    created_at = models.DateTimeField('Создано', auto_now_add=True)

    class Meta:
        verbose_name = 'Клиентское действие рейса'
        verbose_name_plural = 'Клиентские действия рейсов'
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(fields=['action_type', 'client_action_id'], name='unique_trip_client_action'),
        ]

    def __str__(self):
        return f'{self.action_type}: {self.client_action_id}'


class DispatcherActionLog(models.Model):
    actor = models.ForeignKey('users.Employee', verbose_name='Кто выполнил действие', on_delete=models.PROTECT, related_name='dispatcher_action_logs')
    action_type = models.CharField('Тип действия', max_length=64, choices=DispatcherActionType.choices)
    trip = models.ForeignKey('trips.Trip', verbose_name='Рейс', on_delete=models.SET_NULL, null=True, blank=True, related_name='dispatcher_action_logs')
    shift = models.ForeignKey('shifts.EmployeeShift', verbose_name='Смена', on_delete=models.SET_NULL, null=True, blank=True, related_name='dispatcher_action_logs')
    haul_assignment = models.ForeignKey('assignments.HaulAssignment', verbose_name='Назначение', on_delete=models.SET_NULL, null=True, blank=True, related_name='dispatcher_action_logs')
    target_summary = models.CharField('Краткое описание объекта', max_length=255)
    reason = models.CharField('Причина действия', max_length=255, blank=True)
    actor_role_code = models.CharField('Роль исполнителя', max_length=64, blank=True)
    duty_shift = models.ForeignKey(
        'shifts.EmployeeShift', verbose_name='Собственная смена диспетчера',
        on_delete=models.SET_NULL, null=True, blank=True, related_name='duty_operations',
    )
    duty_detail = models.TextField('Подробности для журнала руководства', blank=True)
    created_at = models.DateTimeField('Когда выполнено', auto_now_add=True)

    class Meta:
        verbose_name = 'Диспетчерское действие'
        verbose_name_plural = 'Диспетчерские действия'
        ordering = ['-created_at']
        indexes = [models.Index(fields=['actor_role_code', 'created_at'], name='dispatch_log_role_time_idx')]

    def __str__(self):
        return f'{self.get_action_type_display()}: {self.target_summary}'


class DispatcherDutyTracking(models.Model):
    """Дата начала достоверного учёта поста, в том числе непринятых смен."""

    started_at = models.DateTimeField('Начало учёта', default=timezone.now)
    history_from = models.DateField('Показывать смены с', null=True, blank=True)


class DispatcherDutyWindow(models.Model):
    class State(models.TextChoices):
        VISIBLE = 'visible', 'Пульт на экране'
        HIDDEN = 'hidden', 'Пульт свёрнут'
        CLOSED = 'closed', 'Окно закрыто'
        SIGNED_OUT = 'signed_out', 'Выход из приложения'
        ARCHIVE_VISIBLE = 'archive_visible', 'Архивная отметка открытого пульта'

    shift = models.ForeignKey('shifts.EmployeeShift', on_delete=models.CASCADE, related_name='duty_windows')
    session_digest = models.CharField('Отпечаток сессии', max_length=64)
    window_id = models.UUIDField('Окно пульта')
    state = models.CharField('Состояние', max_length=16, choices=State.choices)
    started_at = models.DateTimeField('Начало интервала')
    last_seen_at = models.DateTimeField('Последнее подтверждение')
    last_sequence = models.PositiveBigIntegerField('Номер сигнала')

    class Meta:
        indexes = [
            models.Index(fields=['shift', 'session_digest', 'window_id', '-id'], name='dispatch_window_latest_idx'),
        ]
