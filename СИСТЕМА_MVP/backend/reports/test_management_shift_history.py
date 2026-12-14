from datetime import date, datetime
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse

from core.models import OfflineFieldEvent, OfflineFieldEventStatus
from core.production_time import BUSINESS_TIME_ZONE
from downtimes.models import DowntimeEvent, DowntimeReason
from references.models import DumpPoint, Equipment, EquipmentType, RockType
from reports.management_shift_history import build_live_fleet
from shifts.models import EmployeeShift, EquipmentPlanGroup, PlanAssignmentStatus, PlanCalculationMode, ShiftType
from trips.models import Trip, TripClientAction, TripStatus
from users.models import Employee, EmployeeAccess, Role


def _site_scope(*, queryset, site_code):
    return queryset.exclude(full_name='За пределами участка')


def _at(day, hour, minute=0):
    return datetime(2026, 11, day, hour, minute, tzinfo=BUSINESS_TIME_ZONE)


class ManagementShiftHistoryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        manager = Role.objects.create(code='manager', name='Руководство')
        dispatcher = Role.objects.create(code='dispatcher', name='Диспетчер')
        cls.operator = Employee.objects.create(
            full_name='Машинист с закрытыми данными', status=Employee.Status.ACTIVE,
        )
        cls.manager_access = cls._access(manager, 'Руководитель с закрытыми данными')
        cls.outside_access = cls._access(manager, 'За пределами участка')
        cls.dispatcher_access = cls._access(dispatcher, 'Диспетчер тестовый')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck_type = EquipmentType.objects.create(name='Самосвал')
        cls.excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='105')
        cls.empty = Equipment.objects.create(equipment_type=excavator_type, garage_number='206')
        cls.truck = Equipment.objects.create(equipment_type=truck_type, garage_number='44')
        cls.assigned = DumpPoint.objects.create(name='Отвал №2')
        cls.actual = DumpPoint.objects.create(name='Фактическая точка')
        cls.rock = RockType.objects.create(name='Руда', density=2)
        cls.reason = DowntimeReason.objects.create(name='Замена рукава')

    @staticmethod
    def _access(role, name):
        return EmployeeAccess.objects.create(
            employee=Employee.objects.create(full_name=name, status=Employee.Status.ACTIVE),
            role=role, access_code='778899', status=EmployeeAccess.Status.ACTIVATED,
        )

    def login(self, access):
        session = self.client.session
        session['employee_access_id'] = access.pk
        session.save()

    def get_history(self, equipment=None, day=date(2026, 11, 26), shift=ShiftType.NIGHT, **extra):
        url = (
            reverse('management_shift_history_detail', args=[equipment.pk])
            if equipment else reverse('management_shift_history')
        )
        return self.client.get(url, {'date': day.isoformat(), 'shift_type': shift, **extra})

    def create_trip(self, **overrides):
        return Trip.objects.create(**{
            'excavator': self.excavator, 'truck': self.truck, 'rock_type': self.rock,
            'dump_point': self.actual, 'actual_dump_point': self.actual,
            'excavator_operator': self.operator, 'status': TripStatus.COMPLETED,
            **overrides,
        })

    def test_live_fleet_counts_own_shifts_and_links_after_midnight(self):
        night = EmployeeShift.objects.create(
            employee=self.operator, equipment=self.excavator, shift_type=ShiftType.NIGHT,
            workplace_code='excavator_operator', opened_at=_at(26, 18, 50),
        )
        self.create_trip(loading_shift=night, loaded_at=_at(27, 0, 30))
        closed = Equipment.objects.create(equipment_type=self.truck.equipment_type, garage_number='17')
        driver = Employee.objects.create(full_name='Водитель тестовой машины')
        EmployeeShift.objects.create(employee=driver, equipment=self.excavator, shift_type=ShiftType.NIGHT,
                                     workplace_code='excavator_operator', opened_at=_at(26, 19), closed_at=_at(26, 20))
        EmployeeShift.objects.create(employee=driver, equipment=closed, shift_type=ShiftType.NIGHT,
                                     workplace_code='driver', opened_at=_at(26, 19), closed_at=_at(27, 0, 40))
        # A previous unclosed shift, a future opening, an archived vehicle, and a
        # shift recorded for another workplace must not add current participants.
        EmployeeShift.objects.create(employee=driver, equipment=self.empty, shift_type=ShiftType.DAY,
                                     workplace_code='excavator_operator', opened_at=_at(26, 7))
        future = Equipment.objects.create(equipment_type=self.truck.equipment_type, garage_number='91')
        EmployeeShift.objects.create(employee=self.outside_access.employee, equipment=future, shift_type=ShiftType.NIGHT,
                                     workplace_code='driver', opened_at=_at(27, 2))
        wrong = Equipment.objects.create(equipment_type=self.truck.equipment_type, garage_number='29')
        EmployeeShift.objects.create(employee=self.dispatcher_access.employee, equipment=wrong, shift_type=ShiftType.NIGHT,
                                     workplace_code='dispatcher', opened_at=_at(26, 19))
        Equipment.objects.create(equipment_type=self.truck.equipment_type, garage_number='Архив', is_active=False)

        with self.assertNumQueries(4):
            fleet = build_live_fleet(_at(27, 1))
        self.assertEqual(fleet['period'].production_date, date(2026, 11, 26))
        excavators, trucks = fleet['groups']
        self.assertEqual((excavators['total'], trucks['total']), (2, 4))
        self.assertEqual([[r['number'] for r in b['rows']] for b in excavators['buckets']], [['105'], ['206']])
        self.assertEqual([[r['number'] for r in b['rows']] for b in trucks['buckets']], [[], ['17', '29', '44', '91']])
        self.assertEqual(trucks['buckets'][1]['rows'][0]['status_label'], 'Закрыта в 00:40')

        self.login(self.manager_access)
        with patch('reports.views.timezone.now', return_value=_at(27, 1)):
            response = self.client.get(reverse('management_dashboard'), {'date': '2026-10-12'})
        self.assertEqual(response.context['selected_date'], date(2026, 10, 12))
        self.assertContains(response, 'data-overview-source-button="live-truck-outside"')
        self.assertContains(response, f'{reverse("management_shift_history_detail", args=[self.truck.pk])}'
                                      '?date=2026-11-26&amp;shift_type=night#history-card')
        self.assertContains(response, 'Закрыта в 00:40')
        self.assertNotContains(response, driver.full_name)
        card = self.get_history(self.truck, _fragment='card')
        self.assertContains(card, f'data-equipment-id="{self.truck.pk}"')

    @override_settings(PORTAL_EMPLOYEE_SCOPE_PROVIDER='reports.test_management_shift_history._site_scope')
    def test_live_fleet_respects_same_site_as_history_and_includes_legacy_workplace(self):
        for employee, equipment in ((self.operator, self.truck), (self.outside_access.employee, self.empty)):
            EmployeeShift.objects.create(employee=employee, equipment=equipment, shift_type=ShiftType.DAY,
                                         workplace_code='', opened_at=_at(26, 6, 55))

        def fragment_for(access):
            self.login(access)
            with patch('reports.views.timezone.now', return_value=_at(26, 10)):
                response = self.client.get(reverse('management_dashboard'), {'_operational_fragment': 'management-overview'})
            return response.json()['html']

        html = fragment_for(self.manager_access)
        visible = reverse('management_shift_history_detail', args=[self.truck.pk])
        self.assertIn(f'{visible}?date=2026-11-26&amp;shift_type=day#history-card', html)
        self.assertIn('Открыта в 06:55', html)
        self.assertIn('В доступном парке нет техники этого вида.', html)
        for outside in (self.excavator, self.empty):
            self.assertNotIn(reverse('management_shift_history_detail', args=[outside.pk]), html)
        self.assertNotIn('data-overview-source-button="live-', fragment_for(self.outside_access))

    def test_history_over_candidate_limit_includes_every_trip(self):
        self.login(self.manager_access)
        Trip.objects.bulk_create([
            Trip(excavator=self.excavator, truck=self.truck, rock_type=self.rock, dump_point=self.actual,
                 completed_at=_at(27, 1), status=TripStatus.COMPLETED)
            for _ in range(4001)
        ])
        result = self.get_history()
        self.assertEqual(result.context['trucks'][0].history_trip_count, 4001)
        self.assertEqual(next(item for item in result.context['excavators']
                              if item.pk == self.excavator.pk).history_trip_count, 4001)

    def test_history_includes_late_linked_trips_for_each_shift_and_skips_unrelated_periods(self):
        self.login(self.manager_access)
        excavator_shift = EmployeeShift.objects.create(
            employee=self.operator, equipment=self.excavator, shift_type=ShiftType.NIGHT,
            workplace_code='excavator_operator', opened_at=_at(26, 19),
        )
        truck_shift = EmployeeShift.objects.create(
            employee=Employee.objects.create(full_name='Тестовый водитель', status=Employee.Status.ACTIVE),
            equipment=self.truck, shift_type=ShiftType.NIGHT, workplace_code='driver', opened_at=_at(26, 19),
        )
        late = {'loaded_at': _at(28, 12), 'completed_at': _at(28, 13)}
        self.create_trip(loading_shift=excavator_shift, **late)
        self.create_trip(driver_control_shift=truck_shift, **late)
        self.create_trip(unloading_shift=truck_shift, **late)
        self.create_trip(**late)
        self.create_trip(loaded_at=_at(27, 1), load_time_source='driver_device', completed_at=_at(28, 13))
        self.create_trip(completed_at=_at(27, 6))
        self.create_trip(completed_at=_at(27, 7))
        page = self.get_history()
        self.assertEqual(next(item for item in page.context['excavators']
                              if item.pk == self.excavator.pk).history_trip_count, 3)
        self.assertEqual(page.context['trucks'][0].history_trip_count, 2)
        card = self.get_history(self.truck, _fragment='card')
        self.assertEqual(card.context['sent_count'], 4)
        self.assertEqual(card.context['completed_count'], 2)
        self.assertEqual(card.context['excavators'], [])
        self.assertEqual([item.pk for item in card.context['trucks']], [self.truck.pk])

    def test_night_crosses_midnight_and_late_trip_and_receipt_replay_count_once(self):
        self.login(self.manager_access)
        night = EmployeeShift.objects.create(
            employee=self.operator, equipment=self.excavator, shift_type=ShiftType.NIGHT,
            workplace_code='excavator_operator', opened_at=_at(26, 18, 50), closed_at=_at(27, 7, 8),
        )
        trip = self.create_trip(
            loading_shift=night, loaded_at=_at(27, 1, 12), load_time_source='excavator_device',
            load_received_at=_at(27, 11), completed_at=_at(27, 11, 10), assigned_dump_point=self.assigned,
        )
        Trip.objects.filter(pk=trip.pk).update(created_at=_at(27, 11))
        for action in ('load', 'receipt'):
            TripClientAction.objects.create(
                actor=self.operator, trip=trip, action_type='truck_loaded', client_action_id=action,
            )
        DowntimeEvent.objects.create(
            equipment=self.excavator, reason=self.reason, started_at=_at(26, 23, 50), ended_at=_at(27, 0, 20),
        )
        response = self.get_history(self.excavator)
        self.assertContains(response, '26.11 18:50:00')
        self.assertContains(response, '27.11 07:08:00')
        self.assertContains(response, '27.11 01:12:00')
        self.assertContains(response, '30 мин')
        self.assertContains(response, 'Отвал №2')
        self.assertNotContains(response, 'Фактическая точка')
        self.assertContains(response, f'data-start="{int(trip.loaded_at.timestamp())}"')
        self.assertNotContains(response, f'data-start="{int(trip.load_received_at.timestamp())}"')
        self.assertNotContains(response, self.operator.full_name)
        self.assertNotContains(response, self.manager_access.employee.full_name)
        self.assertEqual((response.context['sent_count'], response.context['completed_count']), (1, 1))
        self.assertEqual([event.kind for event in response.context['events']], ['shift', 'downtime', 'trip', 'shift'])
        filtered = self.get_history(self.excavator, event='downtime')
        self.assertEqual([event.kind for event in filtered.context['visible_events']], ['downtime'])
        self.assertContains(filtered, '?date=2026-11-26&amp;shift_type=night">К выбору техники')
        self.assertNotContains(self.get_history(self.excavator, date(2026, 11, 27), ShiftType.DAY), 'Отправка самосвала')
        self.assertContains(self.get_history(self.empty), 'Нет данных за выбранную смену.')

    def test_receipt_only_legacy_trip_has_no_time_marker(self):
        self.login(self.manager_access)
        trip = self.create_trip(
            status=TripStatus.UNCONTROLLED, loaded_at=_at(27, 1, 27),
            load_received_at=_at(27, 1, 27), load_time_source='server_receipt',
        )
        Trip.objects.filter(pk=trip.pk).update(created_at=_at(27, 1, 27))
        response = self.get_history(self.excavator)
        self.assertContains(response, 'Получено сервером')
        received = int(trip.load_received_at.timestamp())
        self.assertContains(response, f'data-received-at="{received}"')
        self.assertNotContains(response, f'data-start="{received}"')
        self.assertEqual(response.context['sent_count'], 1)
        self.assertEqual(response.context['completed_count'], 0)
        self.assertEqual(response.context['opened'], 'Нет данных')
        self.assertIsNone(response.context['visible_events'][0].at)
        self.assertContains(response, 'data-start=""')

    def test_default_uses_production_date_and_distinguishes_open_shift_from_zero(self):
        self.login(self.manager_access)
        EmployeeShift.objects.create(
            employee=self.operator, equipment=self.excavator, shift_type=ShiftType.NIGHT, opened_at=_at(26, 19),
        )
        with patch('reports.views.timezone.now', return_value=_at(27, 2)):
            response = self.client.get(reverse('management_shift_history_detail', args=[self.excavator.pk]))
        self.assertEqual(response.context['date_value'], '2026-11-26')
        self.assertEqual(response.context['shift_type'], ShiftType.NIGHT)
        self.assertContains(response, 'Смена ещё идёт')
        self.assertEqual(response.context['sent_count'], 0)
        self.assertEqual(response.context['downtime_total'], '0 мин')
        with patch('reports.views.timezone.now', return_value=_at(27, 8)):
            self.assertContains(self.get_history(self.excavator), 'Не закрыта')

    def test_report_uses_original_device_time_when_the_accounting_time_was_substituted(self):
        self.login(self.manager_access)
        night = EmployeeShift.objects.create(
            employee=self.operator, equipment=self.excavator, shift_type=ShiftType.NIGHT,
            opened_at=_at(26, 19), closed_at=_at(27, 7),
        )
        trip = self.create_trip(
            loading_shift=night, status=TripStatus.UNCONTROLLED, loaded_at=_at(27, 2, 5),
            load_time_source='excavator_device',
        )
        operator_role = Role.objects.create(code='excavator_operator', name='Машинист')
        operator_access = EmployeeAccess.objects.create(employee=self.operator, role=operator_role)
        OfflineFieldEvent.objects.create(
            event_id='clock-adjusted-trip', event_type='excavator.trip.loaded', actor=self.operator,
            access=operator_access, role_code=operator_role.code, device_id='test-device', sequence=1,
            occurred_at=_at(27, 10), received_at=trip.loaded_at, trip=trip, shift=night,
            status=OfflineFieldEventStatus.ACCEPTED, result_payload={'time_source': 'server_receipt'},
        )
        response = self.get_history(self.excavator)
        self.assertContains(response, 'Получено сервером')
        received = int(trip.loaded_at.timestamp())
        self.assertContains(response, '27.11 02:05:00')
        self.assertNotContains(response, f'data-start="{received}"')
        self.assertContains(response, f'data-start="{int(_at(27, 10).timestamp())}"')
        self.assertEqual(response.context['sent_count'], 1)

    def test_fleet_shows_shift_status_and_snapshot_plan_for_both_equipment_types(self):
        self.login(self.manager_access)
        plan = dict(
            plan_status=PlanAssignmentStatus.ASSIGNED, plan_calculation_mode=PlanCalculationMode.TRIPS, plan_value=2,
        )
        excavator_shift = EmployeeShift.objects.create(
            employee=self.operator, equipment=self.excavator, shift_type=ShiftType.NIGHT,
            workplace_code='excavator_operator', opened_at=_at(26, 19), closed_at=_at(27, 7), **plan,
        )
        truck_shift = EmployeeShift.objects.create(
            employee=self.operator, equipment=self.truck, shift_type=ShiftType.NIGHT,
            workplace_code='driver', opened_at=_at(26, 19), **plan,
        )
        self.create_trip(loading_shift=excavator_shift, unloading_shift=truck_shift, completed_at=_at(27, 1))
        self.create_trip(loading_shift=excavator_shift, status=TripStatus.UNCONTROLLED)
        self.create_trip(loading_shift=excavator_shift, status=TripStatus.CANCELLED)

        with patch('reports.views.timezone.now', return_value=_at(27, 8)):
            result = self.get_history()
        excavators = {item.pk: item for item in result.context['excavators']}
        truck, = result.context['trucks']
        self.assertEqual(excavators[self.excavator.pk].history_state, 'closed')
        self.assertEqual(excavators[self.excavator.pk].history_plan['percent'], 100)
        self.assertEqual(truck.history_state_label, 'Смена не закрыта')
        self.assertEqual(truck.history_plan['percent'], 50)
        self.assertEqual(excavators[self.excavator.pk].history_trip_count, 2)
        self.assertEqual(truck.history_trip_count, 1)
        self.assertIsNone(excavators[self.empty.pk].history_trip_count)
        self.assertEqual(excavators[self.empty.pk].history_state, 'empty')
        self.assertIsNone(excavators[self.empty.pk].history_plan)
        fragment = self.get_history(self.excavator, _fragment='card')
        self.assertNotContains(fragment, 'shift-history-plan-percent')

    def test_truck_without_driver_shift_uses_dispatcher_group_plan_and_loads(self):
        self.login(self.manager_access)
        group = EquipmentPlanGroup.objects.create(
            code='history-truck-plan', name='План группы', calculation_mode=PlanCalculationMode.TRIPS,
            plan_value=2, active_from=date(2026, 11, 26),
        )
        group.equipment.add(self.truck)
        EquipmentPlanGroup.objects.filter(pk=group.pk).update(updated_at=_at(26, 18))
        self.create_trip(
            loaded_at=_at(26, 22), load_time_source='excavator_device', status=TripStatus.LOADED_WAITING_UNLOAD,
        )
        self.create_trip(
            loaded_at=_at(26, 23), load_time_source='excavator_device', status=TripStatus.CANCELLED,
        )

        with patch('reports.views.timezone.now', return_value=_at(27, 8)):
            response = self.get_history()
            truck, = response.context['trucks']
            self.assertFalse(truck.history_has_shift)
            self.assertEqual(truck.history_trip_count, 0)
            self.assertEqual(truck.history_plan['percent'], 50)
            self.assertContains(response, '50% по погрузкам')

            EquipmentPlanGroup.objects.filter(pk=group.pk).update(plan_value=5, updated_at=_at(27, 8))
            historical_truck, = self.get_history().context['trucks']
            self.assertIsNone(historical_truck.history_plan)
            self.assertIn('Есть погрузки', historical_truck.history_state_label)

    @override_settings(PORTAL_EMPLOYEE_SCOPE_PROVIDER='reports.test_management_shift_history._site_scope')
    def test_driver_load_marks_an_unstaffed_excavator_and_uses_its_group_plan(self):
        self.login(self.manager_access)
        group = EquipmentPlanGroup.objects.create(
            code='history-excavator-plan', name='План экскаватора', calculation_mode=PlanCalculationMode.TRIPS,
            plan_value=4, active_from=date(2026, 11, 26),
        )
        group.equipment.add(self.excavator)
        EquipmentPlanGroup.objects.filter(pk=group.pk).update(updated_at=_at(26, 18))
        self.create_trip(
            excavator_operator=None, driver=self.operator, loaded_at=_at(26, 22),
            load_time_source='driver_device', status=TripStatus.UNCONTROLLED,
        )
        self.create_trip(
            excavator_operator=None, driver=self.outside_access.employee, loaded_at=_at(26, 23),
            load_time_source='driver_device', status=TripStatus.UNCONTROLLED,
        )
        self.create_trip(
            excavator_operator=None, driver=self.operator, loaded_at=_at(27, 1),
            load_time_source='driver_device', status=TripStatus.CANCELLED,
        )
        with patch('reports.views.timezone.now', return_value=_at(27, 8)):
            response = self.get_history()
            excavator, = response.context['excavators']
            self.assertTrue(excavator.history_driver_load_outside_shift)
            self.assertEqual(excavator.history_trip_count, 1)
            self.assertEqual(excavator.history_plan['percent'], 25)
            self.assertContains(response, 'data-excavator-driver-load')

            EquipmentPlanGroup.objects.filter(pk=group.pk).update(updated_at=_at(27, 8))
            tile, = self.get_history().context['excavators']
            self.assertTrue(tile.history_driver_load_outside_shift)
            self.assertIsNone(tile.history_plan)

    def test_fleet_links_use_numeric_then_natural_series_order_for_both_types(self):
        self.login(self.manager_access)
        Equipment.objects.filter(pk__in=[self.excavator.pk, self.empty.pk, self.truck.pk]).update(is_active=False)
        expected = {
            'excavators': ['1', '3', '4', '5', '6', '7', '8', '99', '308', '528', '530',
                           'Cat-9', 'ТВИ 4', 'ТВИ-9', 'ТВИ-16'],
            'trucks': ['2', '11', '47', '101', '2А', 'HOWO-3', 'HOWO 12', 'HOWO-20'],
        }
        ids = {}
        for fleet, machine in (('excavators', self.excavator), ('trucks', self.truck)):
            for number in reversed(expected[fleet]):
                ids[number] = Equipment.objects.create(equipment_type=machine.equipment_type, garage_number=number).pk
        response = self.get_history()
        html = response.content.decode()
        for fleet, numbers in expected.items():
            with self.subTest(fleet=fleet):
                self.assertEqual(
                    [(machine.garage_number, machine.pk) for machine in response.context[fleet]],
                    [(number, ids[number]) for number in numbers],
                )
                positions = [
                    html.index(reverse('management_shift_history_detail', args=[ids[number]]))
                    for number in numbers
                ]
                self.assertEqual(positions, sorted(positions))

    def test_card_fragment_returns_only_the_requested_machine_including_empty_id_58(self):
        self.login(self.manager_access)
        empty = Equipment.objects.create(pk=58, equipment_type=self.excavator.equipment_type, garage_number='6')
        full = self.get_history(empty)
        fragment = self.get_history(empty, _fragment='card')
        self.assertContains(fragment, 'id="history-card"', count=1)
        self.assertContains(fragment, 'data-equipment-id="58"')
        self.assertContains(fragment, 'Экскаватор №6')
        self.assertContains(fragment, 'Нет данных за выбранную смену.')
        self.assertNotContains(fragment, '<html')
        self.assertNotContains(fragment, 'id="history-selection"')
        self.assertNotContains(fragment, 'class="shift-history-fleet"')
        self.assertContains(full, fragment.content.strip())
        self.assertContains(full, 'class="shift-history-fleet"')
        self.assertIn('no-store', fragment.headers['Cache-Control'])

        shift = EmployeeShift.objects.create(
            employee=self.operator, equipment=self.excavator, shift_type=ShiftType.NIGHT,
            opened_at=_at(26, 19), closed_at=_at(27, 7),
        )
        self.create_trip(loading_shift=shift, loaded_at=_at(27, 1, 12), load_time_source='excavator_device')
        other = self.get_history(self.excavator, _fragment='card')
        self.assertContains(other, f'data-equipment-id="{self.excavator.pk}"')
        self.assertContains(other, '27.11 01:12:00')
        self.assertNotContains(other, 'data-equipment-id="58"')

    @override_settings(PORTAL_EMPLOYEE_SCOPE_PROVIDER='reports.test_management_shift_history._site_scope')
    def test_card_fragment_checks_session_role_and_site(self):
        self.assertRedirects(self.get_history(self.excavator, _fragment='card'), reverse('login'),
                             fetch_redirect_response=False)
        self.login(self.dispatcher_access)
        self.assertEqual(self.get_history(self.excavator, _fragment='card').status_code, 403)
        self.login(self.outside_access)
        self.assertEqual(self.get_history(self.excavator, _fragment='card').status_code, 403)
        self.login(self.manager_access)
        self.assertEqual(self.get_history(self.excavator, _fragment='card').status_code, 404)

    def test_registered_downtime_only_counts_intersection_once(self):
        self.login(self.manager_access)
        for started, ended in [(_at(26, 18, 40), _at(26, 19, 20)), (_at(26, 19, 10), _at(26, 19, 35))]:
            DowntimeEvent.objects.create(equipment=self.excavator, reason=self.reason, started_at=started, ended_at=ended)
        response = self.get_history(self.excavator)
        self.assertEqual(response.context['downtime_total'], '35 мин')
        self.assertEqual(response.context['downtime_count'], 2)
        self.assertContains(response, '26.11 18:40:00')
        self.assertContains(response, '40 мин')

    @override_settings(PORTAL_EMPLOYEE_SCOPE_PROVIDER='reports.test_management_shift_history._site_scope')
    def test_deputy_shift_history_uses_own_routes_and_inherits_access_barriers(self):
        deputy_role = Role.objects.get(code='deputy_mining_manager')
        deputy = self._access(deputy_role, 'Заместитель для проверки')
        outsider = self._access(deputy_role, 'За пределами участка')
        listing = reverse('deputy_shift_history')
        detail = reverse('deputy_shift_history_detail', args=[self.excavator.pk])
        excluded = reverse('deputy_shift_history_detail', args=[self.empty.pk])
        query = {'date': '2026-11-26', 'shift_type': 'night'}
        fragment = {**query, '_fragment': 'card'}
        self.create_trip(status=TripStatus.UNCONTROLLED, loaded_at=_at(26, 22), load_time_source='excavator_device')
        EmployeeShift.objects.create(
            employee=outsider.employee, equipment=self.empty, shift_type=ShiftType.NIGHT, opened_at=_at(26, 19),
        )
        self.assertRedirects(self.client.get(detail, fragment), reverse('login'), fetch_redirect_response=False)
        for access in (self.dispatcher_access, self.manager_access, outsider):
            self.login(access)
            self.assertEqual(self.client.get(listing, query).status_code, 403)
            self.assertEqual(self.client.get(detail, fragment).status_code, 403)

        self.login(deputy)
        placement_reports = self.client.get(reverse('deputy_mining_manager_reports'))
        self.assertContains(placement_reports, f'href="{listing}"')
        fleet = self.client.get(listing, query)
        self.assertContains(fleet, detail)
        self.assertContains(fleet, 'deputy-console-header')
        self.assertNotContains(fleet, excluded)
        card = self.client.get(detail, fragment)
        self.assertContains(card, 'Экскаватор №105')
        self.assertContains(card, '26.11 22:00:00')
        self.assertContains(card, listing)
        self.assertNotContains(card, 'deputy-console-header')
        self.assertIn('no-store', card.headers['Cache-Control'])
        self.assertEqual(self.client.get(excluded, fragment).status_code, 404)
        self.assertEqual(self.client.post(detail, query).status_code, 405)
        self.assertEqual(self.get_history().status_code, 403)
        EmployeeAccess.objects.filter(pk=deputy.pk).update(status=EmployeeAccess.Status.BLOCKED)
        self.assertEqual(self.client.get(detail, fragment).status_code, 403)

    def test_role_and_method_barriers_on_direct_link(self):
        detail = reverse('management_shift_history_detail', args=[self.excavator.pk])
        self.assertRedirects(self.client.get(detail), reverse('login'), fetch_redirect_response=False)
        admin = self._access(Role.objects.create(code='admin', name='Администратор'), 'Администратор участка')
        for access in (self.dispatcher_access, admin):
            self.login(access)
            self.assertEqual(self.get_history().status_code, 403)
            self.assertEqual(self.client.get(detail).status_code, 403)
        self.login(self.manager_access)
        self.assertEqual(self.client.post(detail).status_code, 405)
        bulldozer = Equipment.objects.create(
            equipment_type=EquipmentType.objects.create(name='Бульдозер'), garage_number='Б-7',
        )
        self.assertEqual(self.get_history(bulldozer).status_code, 404)
        EmployeeAccess.objects.filter(pk=self.manager_access.pk).update(status=EmployeeAccess.Status.BLOCKED)
        self.assertEqual(self.client.get(detail).status_code, 403)

    @override_settings(PORTAL_EMPLOYEE_SCOPE_PROVIDER='reports.test_management_shift_history._site_scope')
    def test_configured_site_scope_protects_view_and_equipment(self):
        night = EmployeeShift.objects.create(
            employee=self.outside_access.employee, equipment=self.excavator,
            shift_type=ShiftType.NIGHT, opened_at=_at(26, 19), closed_at=_at(27, 7),
        )
        self.create_trip(loading_shift=night, assigned_dump_point=self.assigned)
        self.login(self.outside_access)
        self.assertEqual(self.get_history(self.excavator).status_code, 403)
        self.login(self.manager_access)
        self.assertNotContains(self.get_history(), 'Экскаватор №105')
        self.assertEqual(self.get_history(self.excavator).status_code, 404)
