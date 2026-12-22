import json
from decimal import Decimal

from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from assignments.models import ExcavatorDumpPointSetting, ExcavatorPlacement
from core.models import OperationalStateEvent
from downtimes.models import DowntimeEvent, DowntimeReason
from references.equipment_states import upsert_default_equipment_states
from references.models import DumpPoint, Equipment, EquipmentModel, EquipmentState, EquipmentType, RockType
from shifts.models import EmployeeShift
from trips.models import Trip, TripStatus
from trips.trip_creation import calculate_trip_volume_and_tonnage
from users.active_role import ACTIVE_ROLE_CODE_SESSION_KEY, ACTIVE_ROLE_GENERATION_SESSION_KEY
from users.models import AdminActionLog, ContractorOrganization, Employee, EmployeeAccess, Role


class DispatcherCatalogTests(TestCase):
    def setUp(self):
        dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
        driver_role = Role.objects.create(code='driver', name='Водитель')
        employee = Employee.objects.create(
            full_name='Диспетчер QA', phone='79000000801', status=Employee.Status.ACTIVE,
        )
        self.dispatcher = EmployeeAccess.objects.create(
            employee=employee, role=dispatcher_role, status=EmployeeAccess.Status.ACTIVATED,
            last_login_at=timezone.now(),
        )
        self.driver = EmployeeAccess.objects.create(
            employee=employee, role=driver_role, status=EmployeeAccess.Status.ACTIVATED,
        )
        self.set_session(self.client, self.dispatcher)
        self.truck_type = EquipmentType.objects.create(name='Самосвал')
        self.excavator_type = EquipmentType.objects.create(name='Экскаватор')
        self.truck_model = EquipmentModel.objects.create(
            equipment_type=self.truck_type, name='БелАЗ QA', body_volume_m3='50',
        )
        self.excavator_model = EquipmentModel.objects.create(
            equipment_type=self.excavator_type, name='Экскаватор QA',
        )

    @staticmethod
    def set_session(client, access):
        session = client.session
        session['employee_access_id'] = access.id
        session[ACTIVE_ROLE_CODE_SESSION_KEY] = access.role.code
        if access.last_login_at:
            session[ACTIVE_ROLE_GENERATION_SESSION_KEY] = access.last_login_at.isoformat()
        session.save()

    @staticmethod
    def url(section):
        return reverse('dispatcher_catalog_section', args=[section])

    def test_catalog_sets_quiet_defaults_before_loading_the_list_refresh_handler(self):
        response = self.client.get(self.url('downtimes'))
        catalog_mode = '{name: "dispatcher-catalog", role: "dispatcher", mode: "connection"'
        fallback_mode = '{name: "dispatcher-reports", role: "dispatcher", mode: "connection"'
        self.assertNotContains(response, 'data-app-realtime-update')
        self.assertContains(response, 'configureDispatcherRealtime')
        self.assertContains(response, catalog_mode)
        self.assertContains(response, fallback_mode)
        html = response.content.decode()
        self.assertLess(html.index(catalog_mode), html.index(fallback_mode))

    def test_reorder_updates_the_worker_catalog_and_preserves_color_and_other_role_order(self):
        upsert_default_equipment_states()
        repair = EquipmentState.objects.get(code='repair')
        driver_url = reverse('dispatcher_catalog_downtimes', args=['driver'])
        excavator_url = reverse('dispatcher_catalog_downtimes', args=['excavator'])
        driver = DowntimeReason.for_workplace('truck_driver', self.truck_type)
        excavator = DowntimeReason.for_workplace('excavator_operator', self.excavator_type)
        for url, reasons, other, name in (
            (driver_url, driver, excavator, 'Регулировка проезда QA'),
            (excavator_url, excavator, driver, 'Подготовка забоя QA'),
        ):
            created = self.client.post(url, {'name': name, 'equipment_state': repair.pk})
            new_reason = DowntimeReason.objects.get(name=name)
            self.assertRedirects(created, f'{url}#downtime-preview-{new_reason.pk}')
            previous = [str(pk) for pk in reasons.values_list('pk', flat=True)]
            self.assertEqual(previous[-1], str(new_reason.pk))
            self.assertEqual(
                [str(row['reason'].pk) for row in self.client.get(url).context['preview_rows']], previous,
            )
            other_before = list(other.values_list('pk', flat=True))
            ordered = previous[-1:] + previous[:-1]
            payload = {'action': 'reorder', 'moved': previous[-1], 'previous': previous, 'ordered': ordered}
            response = self.client.post(url, payload)
            self.assertEqual(response.status_code, 200)
            self.assertEqual([str(pk) for pk in reasons.values_list('pk', flat=True)], ordered)
            self.assertEqual(list(other.values_list('pk', flat=True)), other_before)
            new_reason.refresh_from_db()
            self.assertEqual(new_reason.effective_color_group, 'orange')
            self.assertEqual(self.client.post(url, payload).status_code, 409)
            unauthorized = {**payload, 'previous': ordered, 'ordered': [*previous[:-1], '0']}
            self.assertEqual(self.client.post(url, unauthorized).status_code, 400)
        self.assertEqual(OperationalStateEvent.objects.filter(reason='DowntimeReason:reorder').count(), 2)

    def test_creates_downtime_for_chosen_workplace_and_single_dump_point(self):
        upsert_default_equipment_states()
        waiting = EquipmentState.objects.get(code='waiting')
        driver_url = reverse('dispatcher_catalog_downtimes', args=['driver'])
        created = self.client.post(
            driver_url, {'name': 'Проверка отвала', 'equipment_state': waiting.pk, 'workplace': 'common'},
        )
        reason = DowntimeReason.objects.get(name='Проверка отвала')
        self.assertRedirects(created, f'{driver_url}#downtime-preview-{reason.pk}')
        self.assertIn(reason, DowntimeReason.for_workplace('truck_driver', self.truck_type))
        self.assertNotIn(reason, DowntimeReason.for_workplace('excavator_operator', self.excavator_type))
        common_url = reverse('dispatcher_catalog_downtimes', args=['common'])
        common_driver_preview = self.client.get(common_url)
        self.assertNotIn(reason.name, [row.name for row in common_driver_preview.context['rows']])
        self.assertContains(common_driver_preview, reason.name)
        self.assertNotContains(self.client.get(common_url, {'preview': 'excavator'}), reason.name)
        created = self.client.post(common_url, {'name': 'Общий простой QA', 'equipment_state': waiting.pk})
        common = DowntimeReason.objects.get(name='Общий простой QA')
        self.assertRedirects(created, f'{common_url}#downtime-preview-{common.pk}')
        self.assertIn(common, DowntimeReason.for_workplace('truck_driver', self.truck_type))
        self.assertIn(common, DowntimeReason.for_workplace('excavator_operator', self.excavator_type))
        self.assertRedirects(
            self.client.post(self.url('dump-points'), {'name': 'Северный отвал QA'}),
            self.url('dump-points'),
        )
        point = DumpPoint.objects.get(name='Северный отвал QA', is_active=True)
        self.assertTrue(OperationalStateEvent.objects.filter(
            object_type='DumpPoint', object_id=point.pk, event_type='reference_changed',
        ).exists())
        duplicate = self.client.post(self.url('dump-points'), {'name': 'Северный отвал QA'})
        self.assertContains(duplicate, 'Такая запись уже есть в справочнике.')
        self.assertEqual(DumpPoint.objects.filter(name=point.name).count(), 1)

    def test_point_editor_updates_the_shared_reference_and_archives_without_deleting_trips(self):
        url = self.url('dump-points')
        point = DumpPoint.objects.create(name='Отвал 1')
        edit = reverse('dispatcher_catalog_dump_point_edit', args=[point.pk])
        trip = Trip.objects.create(
            dump_point=point, actual_dump_point=point, assigned_dump_point=point, status=TripStatus.COMPLETED,
            rock_type=RockType.objects.create(name='Скала'),
            truck=Equipment.objects.create(equipment_type=self.truck_type, garage_number='Т-12'),
            excavator=Equipment.objects.create(equipment_type=self.excavator_type, garage_number='Э-7'),
        )
        listing = self.client.get(url, {'q': 'отвал'})
        self.assertContains(listing, f'{edit}?q=')
        self.assertNotContains(listing, 'data-catalog-order-form')
        self.assertContains(self.client.get(edit), 'Убрать из выбора')
        self.assertRedirects(self.client.post(edit, {'name': ' Отвал  2 ', 'initial_name': point.name}), url)
        point.refresh_from_db()
        self.assertEqual(point.name, 'Отвал 2')
        self.assertContains(self.client.post(url, {'name': 'отвал 2'}), 'Такая запись уже есть')
        self.assertRedirects(self.client.post(edit, {'initial_name': point.name, 'action': 'remove'}), url)
        trip.refresh_from_db()
        self.assertEqual((trip.dump_point_id, trip.actual_dump_point_id, trip.assigned_dump_point_id), (point.pk,) * 3)
        self.assertFalse(trip.dump_point.is_active)
        self.assertEqual(trip.status, TripStatus.COMPLETED)
        archived = self.client.get(url)
        self.assertNotContains(archived, f'data-catalog-id="{point.pk}"')
        self.assertContains(archived, 'Убраны из выбора (1)')
        self.assertContains(self.client.post(url, {'name': 'отвал  2'}), 'уже есть в архиве')
        self.assertContains(self.client.get(edit), 'Вернуть в выбор')
        self.assertRedirects(self.client.post(edit, {'initial_name': point.name, 'action': 'restore'}), url)
        self.assertContains(self.client.get(url), f'data-catalog-id="{point.pk}"')
        self.assertEqual(AdminActionLog.objects.filter(object_type='DumpPoint', object_id=point.pk).count(), 3)
        self.assertEqual(OperationalStateEvent.objects.filter(
            object_type='DumpPoint', object_id=point.pk, event_type='reference_changed',
        ).count(), 4)

    def test_cannot_change_an_in_flight_destination_or_remove_one_from_a_working_excavator(self):
        point = DumpPoint.objects.create(name='Отвал')
        edit = reverse('dispatcher_catalog_dump_point_edit', args=[point.pk])
        remove = {'initial_name': point.name, 'action': 'remove'}
        excavator = Equipment.objects.create(equipment_type=self.excavator_type, garage_number='Э-7')
        placement = ExcavatorPlacement.objects.create(
            excavator=excavator, zone=ExcavatorPlacement.Zone.ACTIVE, work_dump_point=point,
        )
        self.assertContains(self.client.post(edit, remove, follow=True), 'Экскаваторы № Э-7')
        placement.work_dump_point = None
        placement.zone = ExcavatorPlacement.Zone.INACTIVE
        placement.save()
        setting = ExcavatorDumpPointSetting.objects.create(placement=placement, dump_point=point)
        EmployeeShift.objects.create(
            employee=self.dispatcher.employee, shift_type='day', equipment=excavator, opened_at=timezone.now(),
        )
        self.assertContains(self.client.post(edit, remove, follow=True), 'Экскаваторы № Э-7')
        setting.delete()
        trip = Trip.objects.create(
            excavator=excavator, truck=Equipment.objects.create(equipment_type=self.truck_type, garage_number='51'),
            dump_point=point, rock_type=RockType.objects.create(name='Скала'), status=TripStatus.LOADED_WAITING_UNLOAD,
        )
        self.assertContains(self.client.post(edit, remove, follow=True), 'самосвалы № 51')
        self.assertContains(self.client.post(edit, {'initial_name': point.name, 'name': 'ККД'}), 'самосвалы № 51')
        point.refresh_from_db()
        trip.refresh_from_db()
        self.assertTrue(point.is_active)
        self.assertEqual(point.name, 'Отвал')
        self.assertEqual(trip.status, TripStatus.LOADED_WAITING_UNLOAD)
        self.assertEqual(trip.dump_point_id, point.pk)

    def test_point_changes_recheck_permissions_and_do_not_overwrite_newer_edits(self):
        point = DumpPoint.objects.create(name='Север')
        edit = reverse('dispatcher_catalog_dump_point_edit', args=[point.pk])
        data = {'name': 'Юг', 'initial_name': point.name}
        self.set_session(self.client, self.driver)
        self.assertEqual(self.client.get(edit).status_code, 403)
        self.assertEqual(self.client.post(edit, data).status_code, 403)
        self.set_session(self.client, self.dispatcher)
        self.assertEqual(self.client.post(edit, {**data, 'action': 'delete'}).status_code, 400)
        point.name = 'Запад'
        point.save()
        self.assertContains(self.client.post(edit, data, follow=True), 'Точка уже изменена')
        self.assertContains(self.client.post(edit, {**data, 'action': 'remove'}, follow=True), 'Точка уже изменена')
        point.refresh_from_db()
        self.assertEqual((point.name, point.is_active), ('Запад', True))

    def test_point_order_is_shared_by_the_dispatcher_and_operator_without_rerouting_trips(self):
        url = self.url('dump-points')
        points = [DumpPoint.objects.create(name=label) for label in ('А', 'Б', 'В')]
        a, b, c = points
        operator = Employee.objects.create(full_name='Машинист QA', status=Employee.Status.ACTIVE)
        operator_access = EmployeeAccess.objects.create(
            employee=operator, role=Role.objects.create(code='excavator_operator', name='Машинист'),
            status=EmployeeAccess.Status.ACTIVATED, last_login_at=timezone.now(),
        )
        cab = Client()
        self.set_session(cab, operator_access)
        excavator = Equipment.objects.create(equipment_type=self.excavator_type, model=self.excavator_model, garage_number='Э-7')
        EmployeeShift.objects.create(employee=operator, shift_type='day', equipment=excavator, opened_at=timezone.now())
        rock = RockType.objects.create(name='Скала', density='2.5', loosening_factor='1.5')
        placement = ExcavatorPlacement.objects.create(
            excavator=excavator, work_rock_type=rock, work_dump_point=a, transport_distance_km='2.50',
        )
        for n, point in enumerate((a, c)):
            ExcavatorDumpPointSetting.objects.create(
                placement=placement, dump_point=point, transport_distance_km=('2.50', '4.00')[n], position=n,
            )
        previous = [a.pk, b.pk, c.pk]
        ordered = [c.pk, a.pk, b.pk]
        data = {'action': 'reorder', 'moved': c.pk, 'previous': previous, 'ordered': ordered}
        self.assertEqual(self.client.post(url + '?q=А', data).status_code, 400)
        self.assertEqual(cab.post(url, data).status_code, 403)
        self.assertEqual(self.client.post(url, {**data, 'ordered': [c.pk, b.pk, a.pk]}).status_code, 400)
        self.assertEqual(self.client.post(url, data).json(), {'ok': True})
        self.assertEqual(self.client.post(url, data).status_code, 409)
        self.assertEqual(OperationalStateEvent.objects.filter(reason='DumpPoint:reorder').count(), 1)
        self.assertEqual([row.point_id for row in self.client.get(url).context['rows']], ordered)
        screen = cab.get(reverse('excavator_work'))
        self.assertEqual([card['point'].pk for card in screen.context['dump_choice_cards']], ordered)
        self.assertEqual([card['point'].pk for card in screen.context['dump_cards']], [c.pk, a.pk])
        self.assertEqual(screen.context['default_dump_point'], a.pk)
        response = cab.post(reverse('excavator_work_settings'), data=json.dumps({
            'client_action_id': 'dump-button-order', 'rock_type_id': rock.pk,
            'dump_point_ids': [c.pk, a.pk], 'loading_horizon': '135', 'loading_block': '253',
        }), content_type='application/json')
        self.assertEqual(response.status_code, 200)
        placement.refresh_from_db()
        self.assertEqual(placement.work_dump_point_id, a.pk)
        self.assertEqual(placement.transport_distance_km, Decimal('2.50'))
        self.assertEqual(list(placement.dump_point_settings.values_list('dump_point_id', 'transport_distance_km')),
                         [(a.pk, Decimal('2.50')), (c.pk, Decimal('4.00'))])
        edit = reverse('dispatcher_catalog_dump_point_edit', args=[b.pk])
        self.client.post(edit, {'name': 'Б 2', 'initial_name': b.name})
        self.client.post(edit, {'action': 'remove', 'initial_name': 'Б 2'})
        self.assertEqual([row.point_id for row in self.client.get(url).context['rows']], [c.pk, a.pk])
        self.client.post(edit, {'action': 'restore', 'initial_name': 'Б 2'})
        self.client.post(url, {'name': 'А 2'})
        screen = cab.get(reverse('excavator_work'))
        self.assertEqual([card['name'] for card in screen.context['dump_choice_cards']], ['В', 'А', 'Б 2', 'А 2'])

    def test_edit_remove_and_restore_keep_recorded_downtime_and_notify_workplaces(self):
        reason = DowntimeReason.objects.create(name='Осмотр QA', show_for_truck_driver=True)
        truck = Equipment.objects.create(equipment_type=self.truck_type, garage_number='121')
        event = DowntimeEvent.objects.create(equipment=truck, reason=reason, started_at=timezone.now())
        edit_url = reverse('dispatcher_catalog_downtime_edit', args=['driver', reason.pk])
        list_url = reverse('dispatcher_catalog_downtimes', args=['driver'])
        self.assertContains(self.client.get(edit_url), 'Редактировать причину')
        self.assertRedirects(self.client.post(edit_url, {'name': reason.name}), list_url)
        self.assertRedirects(self.client.post(edit_url, {'name': 'Проверка машины', 'short_label': 'Проверка'}), list_url)
        reason.refresh_from_db()
        self.assertEqual(reason.name, 'Осмотр QA')
        self.assertEqual(reason.button_label, 'Проверка')
        for action, active in [('remove', False), ('restore', True)]:
            with self.subTest(action=action):
                self.assertRedirects(self.client.post(edit_url, {'action': action}), list_url)
                self.assertEqual(
                    DowntimeReason.for_workplace('truck_driver', self.truck_type).filter(pk=reason.pk).exists(),
                    active,
                )
                self.assertFalse(DowntimeReason.for_workplace('excavator_operator').filter(pk=reason.pk).exists())
                event.refresh_from_db()
                self.assertEqual(event.reason_id, reason.pk)
                self.assertIsNone(event.ended_at)
        self.assertEqual(OperationalStateEvent.objects.filter(
            object_type='DowntimeReason', object_id=reason.pk, event_type='reference_changed',
        ).count(), 4)

    def test_cannot_manage_protected_causes_or_rename_to_a_duplicate(self):
        ordinary = DowntimeReason.objects.create(name='Обычная причина', show_for_truck_driver=True)
        automatic, _ = DowntimeReason.objects.update_or_create(
            name='Ожидание погрузки',
            defaults={'show_for_truck_driver': True, 'show_for_excavator_operator': False, 'is_active': True},
        )
        shared = DowntimeReason.objects.create(name='Для механика', show_for_truck_driver=True, show_for_mechanic=True)
        for reason in (automatic, shared):
            protected_url = reverse('dispatcher_catalog_downtime_edit', args=['driver', reason.pk])
            self.assertEqual(self.client.get(protected_url).status_code, 403)
            self.assertEqual(self.client.post(protected_url, {'action': 'remove'}).status_code, 403)
            reason.refresh_from_db()
            self.assertTrue(reason.is_active)
        edit_url = reverse('dispatcher_catalog_downtime_edit', args=['driver', ordinary.pk])
        self.assertEqual(self.client.get(reverse('dispatcher_catalog_downtime_edit',
                                                 args=['common', ordinary.pk])).status_code, 404)
        self.assertContains(self.client.post(edit_url, {'name': shared.name}), 'Такая запись уже есть')
        self.assertContains(self.client.post(edit_url, {'name': 'перегон экскаватора'}), 'название используется системой')
        self.set_session(self.client, self.driver)
        self.assertEqual(self.client.post(edit_url, {'action': 'remove'}).status_code, 403)
        ordinary.refresh_from_db()
        self.assertEqual(ordinary.name, 'Обычная причина')
        self.assertTrue(ordinary.is_active)

    def test_creates_equipment_with_model_for_its_kind_and_preserves_number_uniqueness(self):
        contractor = ContractorOrganization.objects.create(name='Подрядчик QA')
        excavator_url = self.url('excavators')
        truck_url = self.url('trucks')
        self.assertContains(
            self.client.post(truck_url, {'garage_number': 'QA-12', 'model': self.excavator_model.id}),
            'Выберите корректный вариант',
        )
        self.assertRedirects(
            self.client.post(excavator_url, {'garage_number': 'QA-12', 'model': self.excavator_model.id}),
            excavator_url,
        )
        self.assertRedirects(
            self.client.post(truck_url, {
                'garage_number': 'QA-12', 'model': self.truck_model.id,
                'contractor_organization': contractor.id,
            }),
            truck_url,
        )
        truck = Equipment.objects.get(equipment_type=self.truck_type, garage_number='QA-12')
        self.assertTrue(truck.is_active)
        self.assertFalse(truck.is_own)
        self.assertEqual(truck.contractor_organization, contractor)
        truck.is_active = False
        truck.save()
        duplicate = self.client.post(truck_url, {'garage_number': 'qa-12', 'model': self.truck_model.id})
        self.assertContains(duplicate, 'Такая запись уже есть в справочнике.')

    def test_rock_requires_capacity_for_trucks_without_baseline_and_calculates_trip(self):
        self.truck_model.body_volume_m3 = None
        self.truck_model.save()
        truck = Equipment.objects.create(
            equipment_type=self.truck_type, model=self.truck_model, garage_number='QA-11',
        )
        rock_url = self.url('rocks')
        data = {'name': 'Гранит QA', 'density': '2,5', 'loosening_factor': '1,4'}
        self.assertFormError(self.client.post(rock_url, data).context['form'], f'volume_{self.truck_model.pk}',
                             'Обязательное поле.')
        self.assertFalse(RockType.objects.filter(name=data['name']).exists())
        data[f'volume_{self.truck_model.pk}'] = '40,5'
        self.assertRedirects(self.client.post(rock_url, data), rock_url)
        rock = RockType.objects.get(name=data['name'])
        self.assertEqual(calculate_trip_volume_and_tonnage(truck, rock), (Decimal('40.50'), Decimal('101.25')))
        self.assertContains(
            self.client.post(rock_url, {**data, 'name': 'Другая порода', 'density': '0'}),
            'Введите число больше нуля.',
        )

    def test_rejects_foreign_role_stale_generation_and_post_without_csrf(self):
        url = self.url('dump-points')
        data = {'name': 'Не должна сохраниться'}
        fresh = Client(enforce_csrf_checks=True)
        self.set_session(fresh, self.dispatcher)
        self.assertEqual(fresh.post(url, data).status_code, 403)
        self.set_session(self.client, self.driver)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(url, data).status_code, 403)
        self.set_session(self.client, self.dispatcher)
        self.dispatcher.last_login_at = timezone.now()
        self.dispatcher.save(update_fields=['last_login_at'])
        self.assertEqual(self.client.post(url, data).status_code, 409)
        self.assertFalse(DumpPoint.objects.filter(name=data['name']).exists())

    def test_search_shows_the_actual_reason_color_and_keeps_archived_reasons_recoverable(self):
        upsert_default_equipment_states()
        state = EquipmentState.objects.get(code='waiting')
        state.color_group = 'blue'
        state.save(update_fields=['color_group'])
        url = reverse('dispatcher_catalog_downtimes', args=['common'])
        name = 'Ожидание СВХ QA'
        created = self.client.post(url, {'name': name, 'equipment_state': state.pk})
        reason = DowntimeReason.objects.get(name=name)
        self.assertRedirects(created, f'{url}#downtime-preview-{reason.pk}')
        edit_url = reverse('dispatcher_catalog_downtime_edit', args=['common', reason.pk])
        listing = self.client.get(url, {'q': name})
        self.assertEqual(listing.context['rows'][0].state_color, 'blue')
        self.assertEqual(listing.context['preview_rows'][0]['reason'].pk, reason.pk)
        self.assertContains(listing, 'data-tone="blue"')
        self.assertContains(listing, 'truck-gray.png')
        self.assertContains(listing, 'excavator-gray.png')
        for action in ('remove', 'remove'):
            self.assertRedirects(self.client.post(edit_url, {'action': action}), url)
        archived = self.client.get(url, {'q': name})
        self.assertEqual(archived.context['rows'], [])
        self.assertEqual(archived.context['archived_rows'][0].edit_url, edit_url)
        self.assertContains(self.client.get(edit_url), 'Вернуть в выбор')
        self.assertRedirects(self.client.post(edit_url, {'action': 'restore'}), url)
        self.assertEqual(AdminActionLog.objects.filter(
            actor=self.dispatcher.employee, object_type='DowntimeReason', object_id=reason.pk,
        ).count(), 3)
