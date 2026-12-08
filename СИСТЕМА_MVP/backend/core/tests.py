from pathlib import Path
from tempfile import TemporaryDirectory

from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from assignments.models import AssignmentStatus, ExcavatorPlacement, HaulAssignment
from references.models import Equipment, EquipmentType
from shifts.models import EmployeeShift
from users.models import Employee, EmployeeAccess, Role

from .checks import media_storage_writable_check
from .models import OperationalStateEvent, OperationalStateVersion


class MediaStorageWritableCheckTests(SimpleTestCase):
    def test_existing_media_and_employee_photo_directories_pass_check(self):
        with TemporaryDirectory() as media_root:
            Path(media_root, 'employee_photos').mkdir()

            with override_settings(MEDIA_ROOT=media_root):
                errors = media_storage_writable_check(None)

        self.assertEqual(errors, [])

    def test_missing_media_root_returns_clear_error(self):
        with TemporaryDirectory() as parent_dir:
            missing_media_root = Path(parent_dir, 'missing-media')

            with override_settings(MEDIA_ROOT=missing_media_root):
                errors = media_storage_writable_check(None)

        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].id, 'core.E001')


class OperationalStateVersionViewTests(TestCase):
    def setUp(self):
        self.employee = Employee.objects.create(
            full_name='Тестовый диспетчер',
            phone='79000000999',
            is_active=True,
            status=Employee.Status.ACTIVE,
        )
        self.role = Role.objects.create(code='dispatcher', name='Диспетчер', is_active=True)
        self.access = EmployeeAccess.objects.create(
            employee=self.employee,
            role=self.role,
            access_code='999999',
            status=EmployeeAccess.Status.ACTIVATED,
            is_active=True,
        )
        self.url = reverse('operational_state_version')

    def authorize(self):
        session = self.client.session
        session['employee_access_id'] = self.access.id
        session.save()

    def test_realtime_state_requires_employee_session(self):
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['authenticated'], False)

    def test_realtime_state_returns_current_version_for_authorized_user(self):
        OperationalStateVersion.objects.update_or_create(
            key='production',
            defaults={'version': 7, 'reason': 'test'},
        )
        self.authorize()

        response = self.client.get(self.url, {'after': 7})

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload['authenticated'], True)
        self.assertEqual(payload['key'], 'production')
        self.assertEqual(payload['version'], 7)
        self.assertEqual(payload['events'], [])
        self.assertNotIn('reason', payload)
        self.assertNotIn('updated_at', payload)

    def test_generic_host_reports_requested_dispatcher_contract(self):
        self.authorize()

        response = self.client.get(
            self.url,
            {'include_events': '0', 'role_app_code': 'dispatcher'},
            HTTP_HOST='localhost',
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload['role_active'])
        self.assertEqual(payload['session_role_code'], 'dispatcher')
        self.assertEqual(payload['role_app_code'], 'dispatcher')
        self.assertTrue(payload['role_shell_version'].startswith('dispatcher-'))

    def test_driver_background_connection_is_required_only_during_open_driver_shift(self):
        driver_role = Role.objects.create(code='driver', name='Водитель', is_active=True)
        self.access.role = driver_role
        self.access.save(update_fields=['role'])
        self.authorize()

        inactive = self.client.get(
            self.url,
            {'include_events': '0', 'role_app_code': 'driver'},
            HTTP_HOST='localhost',
        ).json()
        self.assertFalse(inactive['has_active_shift'])
        self.assertEqual(inactive['active_shift_id'], '')
        self.assertFalse(inactive['background_connection_required'])

        shift = EmployeeShift.objects.create(
            employee=self.employee,
            shift_type='day',
            workplace_code='driver',
            opened_at=timezone.now(),
            opened_by=self.employee,
        )
        active = self.client.get(
            self.url,
            {'include_events': '0', 'role_app_code': 'driver'},
            HTTP_HOST='localhost',
        ).json()
        self.assertTrue(active['role_active'])
        self.assertTrue(active['has_active_shift'])
        self.assertEqual(active['active_shift_id'], str(shift.id))
        self.assertTrue(active['background_connection_required'])

        shift.closed_at = timezone.now()
        shift.closed_by = self.employee
        shift.save(update_fields=['closed_at', 'closed_by'])
        closed = self.client.get(
            self.url,
            {'include_events': '0', 'role_app_code': 'driver'},
            HTTP_HOST='localhost',
        ).json()
        self.assertFalse(closed['background_connection_required'])

    def test_excavator_background_connection_rejects_another_workplace_shift(self):
        excavator_role = Role.objects.create(
            code='excavator_operator',
            name='Машинист экскаватора',
            is_active=True,
        )
        self.access.role = excavator_role
        self.access.save(update_fields=['role'])
        self.authorize()
        EmployeeShift.objects.create(
            employee=self.employee,
            shift_type='day',
            workplace_code='driver',
            opened_at=timezone.now(),
            opened_by=self.employee,
        )

        payload = self.client.get(
            self.url,
            {'include_events': '0', 'role_app_code': 'excavator'},
            HTTP_HOST='localhost',
        ).json()

        self.assertTrue(payload['role_active'])
        self.assertEqual(payload['role_app_code'], 'excavator_operator')
        self.assertFalse(payload['has_active_shift'])
        self.assertFalse(payload['background_connection_required'])

    def test_old_dispatcher_screen_is_readonly_after_session_role_changes(self):
        admin_role = Role.objects.create(
            code='admin',
            name='Администратор',
            is_active=True,
        )
        self.access.role = admin_role
        self.access.save(update_fields=['role'])
        self.authorize()

        response = self.client.get(
            self.url,
            {'include_events': '0', 'role_app_code': 'dispatcher'},
            HTTP_HOST='localhost',
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload['role_active'])
        self.assertEqual(payload['session_role_code'], 'admin')
        self.assertEqual(payload['role_app_code'], 'dispatcher')
        self.assertTrue(payload['role_shell_version'].startswith('dispatcher-'))

    @override_settings(
        ROLE_APP_BASE_DOMAINS=('localhost',),
        ALLOWED_HOSTS=['dispatcher.localhost'],
    )
    def test_isolated_host_wins_over_requested_role_contract(self):
        admin_role = Role.objects.create(
            code='admin',
            name='Администратор',
            is_active=True,
        )
        self.access.role = admin_role
        self.access.save(update_fields=['role'])
        self.authorize()

        response = self.client.get(
            self.url,
            {'include_events': '0', 'role_app_code': 'admin'},
            HTTP_HOST='dispatcher.localhost',
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload['role_active'])
        self.assertEqual(payload['role_app_code'], 'dispatcher')

    def test_equipment_save_bumps_operational_state_version(self):
        equipment_type = EquipmentType.objects.create(name='Экскаватор')

        equipment = Equipment.objects.create(equipment_type=equipment_type, garage_number='Э-99', is_active=True)

        state = OperationalStateVersion.objects.get(key='production')
        event = OperationalStateEvent.objects.get(
            key=state.key,
            event_type='equipment_changed',
            object_id=str(equipment.pk),
        )
        self.assertEqual(event.reason, 'Equipment:save')
        self.assertEqual(event.object_type, 'Equipment')
        self.assertEqual(event.payload['action'], 'save')

        catalog_event = OperationalStateEvent.objects.get(key=state.key, version=state.version)
        self.assertLess(event.version, catalog_event.version)
        self.assertEqual(state.reason, 'DriverExcavatorCatalog:changed')
        self.assertEqual(catalog_event.reason, state.reason)
        self.assertEqual(catalog_event.event_type, 'driver_catalog_changed')
        self.assertEqual(catalog_event.payload, {'role_code': 'driver'})

    def test_assignment_event_carries_assignment_id_in_object_id(self):
        """Экран Водителя склеивает раннее событие и разметку по этому номеру.

        Ранняя озвучка берёт ключ операции из ``object_id`` события, а резервный
        путь по DOM — из ``data-driver-assignment-id`` формы. Если сервер
        перестанет класть сюда номер назначения, два пути перестанут узнавать
        одну операцию и водитель услышит её дважды.
        """
        excavator_type = EquipmentType.objects.create(name='Экскаватор погрузки')
        truck_type = EquipmentType.objects.create(name='Самосвал погрузки')
        excavator = Equipment.objects.create(
            equipment_type=excavator_type, garage_number='Э-41', is_active=True
        )
        truck = Equipment.objects.create(
            equipment_type=truck_type, garage_number='С-18', is_active=True
        )
        assignment = HaulAssignment.objects.create(
            truck=truck,
            excavator=excavator,
            action='assign',
            status=AssignmentStatus.PENDING,
            effective_at=timezone.now(),
        )

        from assignments.services import _emit_assignment_changed

        _emit_assignment_changed(
            action='assignment_pending',
            truck_id=truck.id,
            excavator_ids=[excavator.id],
            assignment_id=assignment.id,
            target_excavator_id=excavator.id,
        )

        event = OperationalStateEvent.objects.filter(
            event_type='assignment_changed'
        ).latest('version')
        self.assertEqual(event.object_type, 'HaulAssignment')
        self.assertEqual(event.object_id, str(assignment.id))
        self.assertEqual(event.payload['action'], 'assignment_pending')
        self.assertEqual(event.payload['target_excavator_number'], 'Э-41')

    def test_employee_save_bumps_operational_state_for_open_workplaces(self):
        after = OperationalStateVersion.objects.get(key='production').version

        self.employee.full_name = 'Updated dispatcher'
        self.employee.save(update_fields=['full_name'])
        self.authorize()

        response = self.client.get(self.url, {'after': after})

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(len(payload['events']), 1)
        self.assertEqual(payload['events'][0]['type'], 'employee_changed')
        self.assertEqual(payload['events'][0]['object_type'], 'Employee')
        self.assertEqual(payload['events'][0]['object_id'], str(self.employee.id))
        self.assertEqual(payload['events'][0]['payload']['employee_id'], self.employee.id)
        self.assertEqual(payload['events'][0]['payload']['action'], 'save')

    def test_realtime_state_returns_events_after_requested_version(self):
        equipment_type = EquipmentType.objects.create(name='Экскаватор')
        after = OperationalStateVersion.objects.get(key='production').version
        equipment = Equipment.objects.create(equipment_type=equipment_type, garage_number='Э-100', is_active=True)
        self.authorize()

        response = self.client.get(self.url, {'after': after})

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload['version'], OperationalStateVersion.objects.get(key='production').version)
        self.assertEqual(len(payload['events']), 1)
        self.assertEqual(payload['events'][0]['type'], 'equipment_changed')
        self.assertEqual(payload['events'][0]['object_type'], 'Equipment')
        self.assertEqual(payload['events'][0]['object_id'], str(equipment.id))

    def test_realtime_state_can_skip_events_for_light_polling(self):
        equipment_type = EquipmentType.objects.create(name='Экскаватор')
        after = OperationalStateVersion.objects.get(key='production').version
        Equipment.objects.create(equipment_type=equipment_type, garage_number='Э-102', is_active=True)
        self.authorize()

        response = self.client.get(self.url, {'after': after, 'include_events': '0'})

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload['version'], OperationalStateVersion.objects.get(key='production').version)
        self.assertEqual(payload['events'], [])
        self.assertEqual(payload['events_truncated'], False)

    def test_disabling_active_excavator_releases_complex_and_frees_trucks(self):
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator = Equipment.objects.create(
            equipment_type=excavator_type,
            garage_number='Э-101',
            is_active=True,
        )
        truck = Equipment.objects.create(
            equipment_type=truck_type,
            garage_number='С-101',
            is_active=True,
        )
        placement = ExcavatorPlacement.objects.create(
            excavator=excavator,
            zone=ExcavatorPlacement.Zone.ACTIVE,
        )
        assignment = HaulAssignment.objects.create(
            excavator=excavator,
            truck=truck,
            status=AssignmentStatus.ACCEPTED,
        )

        excavator.is_active = False
        excavator.save(update_fields=['is_active'])

        placement.refresh_from_db()
        assignment.refresh_from_db()
        self.assertEqual(placement.zone, ExcavatorPlacement.Zone.INACTIVE)
        self.assertIsNotNone(assignment.ended_at)
        event = (
            OperationalStateEvent.objects
            .filter(
                event_type='assignment_changed',
                object_type='Equipment',
                object_id=str(excavator.id),
                payload__action='release_disabled_excavator',
            )
            .latest('version')
        )
        self.assertEqual(event.payload['excavator_id'], excavator.id)
        self.assertEqual(event.payload['truck_ids'], [truck.id])
