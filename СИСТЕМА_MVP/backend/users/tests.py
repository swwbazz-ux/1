import json
import re
from datetime import datetime, timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.contrib.staticfiles import finders
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.html import escape
from openpyxl import load_workbook
from PIL import Image

from assignments.models import AssignmentStatus, EquipmentAssignment, ExcavatorDumpPointSetting, ExcavatorPlacement, HaulAssignment, WorkShiftType
from core.models import (
    OperationalStateEvent,
    OperationalStateVersion,
    bump_operational_state,
)
from core.production_time import production_work_date
from downtimes.models import DowntimeEvent, DowntimeReason
from references.models import (
    Dormitory,
    DormitoryBlock,
    DormitorySection,
    DumpPoint,
    Equipment,
    EquipmentModel,
    EquipmentType,
    RockType,
    TruckCapacityRule,
)
from reports.models import PilotFeedback, ReportTemplate, ReportType
from shifts.models import AchievementPrize, DriverShiftReadingConfirmation, EmployeeShift, EquipmentPlanGroup, EquipmentShiftPlan, PlanAssignmentStatus, PlanCalculationMode, ShiftClientAction, ShiftPlan
from trips.models import DispatcherActionLog, DispatcherActionType, FreeBucketAcceptance, FreeBucketAcceptanceStatus, Trip, TripClientAction, TripStatus

from .forms import AdminEmployeeEditForm
from .models import (
    AdminActionLog,
    AdminConflict,
    ContractorOrganization,
    DriverPrimaryRegistration,
    Employee,
    EmployeeAccess,
    Role,
)



def driver_stylesheet():
    """Стили экрана водителя вынесены из шаблона в отдельный файл, поэтому
    проверки вёрстки читают его, а не HTML-ответ."""
    return Path(finders.find('css/driver-shift-v1.css')).read_text(encoding='utf-8')


DRIVER_SCREEN_SCRIPTS = (
    'js/excavator-dashboard-drag-v1.js',
    'js/excavator-dump-return-swipe-v1.js',
    'js/driver-manual-excavator-workspace-v1.js',
    'js/driver-haptics-v1.js',
    'js/driver-native-push-v1.js',
    'js/driver-shift-fragment-v1.js',
    'js/driver-shift-gestures-v1.js',
    'js/driver-shift-voice-v1.js',
    'js/driver-shift-refresh-v1.js',
    'js/driver-shift-close-v1.js',
    'js/driver-shift-v1.js',
)


def driver_script():
    """Код экрана водителя вынесен из шаблона в static/js и разложен по темам,
    поэтому проверки поведения читают эти файлы, а не HTML-ответ."""
    return '\n'.join(
        Path(finders.find(name)).read_text(encoding='utf-8')
        for name in DRIVER_SCREEN_SCRIPTS
    )


class DriverCatalogSnapshotTests(TransactionTestCase):
    def test_driver_preflight_only_reads_current_drivers_published_assignment(self):
        url = reverse('driver_start_assignment')
        self.assertEqual(self.client.get(url).status_code, 401)
        role = Role.objects.create(code='driver', name='Водитель')
        driver = Employee.objects.create(full_name='Водитель', status=Employee.Status.ACTIVE)
        access = EmployeeAccess.objects.create(
            employee=driver, role=role, access_code='2000', status=EmployeeAccess.Status.ACTIVATED,
        )
        session = self.client.session
        session['employee_access_id'] = access.pk
        session.save()
        self.assertEqual(self.client.post(url).status_code, 405)
        self.assertEqual(self.client.get(url).json()['state'], 'no_active_assignment')
        kind = EquipmentType.objects.create(name='Самосвал')
        old = Equipment.objects.create(equipment_type=kind, garage_number='24')
        new = Equipment.objects.create(equipment_type=kind, garage_number='22')
        assignment = EquipmentAssignment.objects.create(
            employee=driver, role=role, equipment=old, shift_type='day', assigned_by=driver,
            status=AssignmentStatus.ACCEPTED, accepted_at=timezone.now(),
        )
        self.assertEqual(self.client.get(url).json()['truck_id'], old.pk)
        assignment.ended_at = timezone.now()
        assignment.save(update_fields=['ended_at'])
        EquipmentAssignment.objects.create(
            employee=driver, role=role, equipment=new, shift_type='night', assigned_by=driver,
            status=AssignmentStatus.ACCEPTED, accepted_at=timezone.now(),
        )
        response = self.client.get(url, {'employee_id': driver.pk + 1, 'truck_id': old.pk})
        self.assertIn('no-store', response.headers['Cache-Control'])
        self.assertEqual(response.json(), {
            'access_id': access.pk, 'open_shift_id': None, 'state': 'assigned',
            'truck_id': new.pk, 'truck_number': '22', 'shift_type': 'night',
        })
        self.assertFalse(EmployeeShift.objects.exists())
        shift = EmployeeShift.objects.create(
            employee=driver, equipment=old, shift_type='day', opened_at=timezone.now(), opened_by=driver,
        )
        self.assertEqual(self.client.get(url).json()['open_shift_id'], shift.pk)
        shift.refresh_from_db()
        self.assertIsNone(shift.closed_at)
        self.assertEqual(shift.equipment_id, old.pk)
        access.is_active = False
        access.save(update_fields=['is_active'])
        self.assertEqual(self.client.get(url).status_code, 401)

    # The catalog opens its own PostgreSQL REPEATABLE READ transaction for each request.
    def test_driver_catalog_endpoint_reads_latest_settings_and_requires_driver_access(self):
        url = reverse('driver_free_bucket_catalog')
        self.assertEqual(self.client.get(url).status_code, 401)
        driver = Employee.objects.create(full_name='Тестовый водитель', status=Employee.Status.ACTIVE)
        role = Role.objects.create(code='driver', name='Водитель самосвала')
        access = EmployeeAccess.objects.create(
            employee=driver, role=role, access_code='2000', status=EmployeeAccess.Status.ACTIVATED,
        )
        truck = Equipment.objects.create(equipment_type=EquipmentType.objects.create(name='Самосвал'), garage_number='10')
        EmployeeShift.objects.create(
            employee=driver, equipment=truck, shift_type='day', opened_at=timezone.now(), opened_by=driver,
        )
        session = self.client.session
        session['employee_access_id'] = access.pk
        session.save()
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='FB-LIVE')
        initial_rock = RockType.objects.create(name='Initial FB rock')
        new_rock = RockType.objects.create(name='Updated FB rock')
        initial_dump = DumpPoint.objects.create(name='Initial FB dump')
        new_dump = DumpPoint.objects.create(name='Updated FB dump')
        placement = ExcavatorPlacement.objects.create(
            excavator=excavator, zone=ExcavatorPlacement.Zone.ACTIVE,
            work_rock_type=initial_rock, work_dump_point=initial_dump,
            loading_horizon='120', loading_block='8',
        )
        first = self.client.get(url)
        self.assertEqual(first.status_code, 200)
        self.assertIn('no-store', first.headers['Cache-Control'])
        catalog = first.json()['catalog']
        self.assertEqual(catalog['excavators'][0]['rock_type_id'], initial_rock.pk)

        placement.work_rock_type = new_rock
        placement.work_dump_point = new_dump
        placement.save(update_fields=['work_rock_type', 'work_dump_point'])
        updated = self.client.get(url).json()['catalog']
        self.assertGreater(updated['version'], catalog['version'])
        entry = next(item for item in updated['excavators'] if item['id'] == excavator.pk)
        self.assertEqual(entry['rock_type_id'], new_rock.pk)
        self.assertEqual(entry['dump_points'][0]['id'], new_dump.pk)

        placement.zone = ExcavatorPlacement.Zone.INACTIVE
        placement.save(update_fields=['zone'])
        removed = self.client.get(url).json()['catalog']
        self.assertNotIn(excavator.pk, {item['id'] for item in removed['excavators']})


class AccessLoginTests(TestCase):
    def setUp(self):
        self.role = Role.objects.create(code='driver', name='Водитель самосвала')
        self.employee = Employee.objects.create(full_name='Тестовый водитель')
        self.access = EmployeeAccess.objects.create(
            employee=self.employee,
            role=self.role,
            access_code='2000',
        )

    def assign_driver_work(self, truck, *, shift_type='day'):
        if not truck.model_id:
            model, _ = EquipmentModel.objects.get_or_create(
                equipment_type=truck.equipment_type,
                name='БелАЗ тестовый',
                defaults={'fuel_capacity_limit_l': Decimal('2000')},
            )
            if model.fuel_capacity_limit_l is None:
                model.fuel_capacity_limit_l = Decimal('2000')
                model.save(update_fields=['fuel_capacity_limit_l'])
            truck.model = model
            truck.save(update_fields=['model'])
        group, _ = EquipmentPlanGroup.objects.get_or_create(
            code='driver-work-assignment-tests',
            defaults={
                'name': 'Самосвалы для тестов назначений',
                'calculation_mode': PlanCalculationMode.TRIPS,
                'plan_value': '18.00',
                'is_active': True,
            },
        )
        group.equipment.add(truck)
        return EquipmentAssignment.objects.create(
            employee=self.employee,
            role=self.role,
            equipment=truck,
            shift_type=shift_type,
            assigned_by=self.employee,
            status=AssignmentStatus.ACCEPTED,
            accepted_at=timezone.now(),
        )

    def create_registered_driver_shift(self, truck=None):
        self.employee.status = Employee.Status.ACTIVE
        self.employee.is_active = True
        self.employee.save(update_fields=['status', 'is_active'])
        self.access.status = EmployeeAccess.Status.ACTIVATED
        self.access.is_active = True
        self.access.save(update_fields=['status', 'is_active'])
        truck_type = truck.equipment_type if truck else EquipmentType.objects.create(name='Самосвал')
        truck = truck or Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        dormitory = Dormitory.objects.create(number='5')
        block = DormitoryBlock.objects.create(dormitory=dormitory, name='Блок 1')
        section = DormitorySection.objects.create(block=block, name='А')
        DriverPrimaryRegistration.objects.create(
            employee=self.employee,
            dormitory_section=section,
        )
        EmployeeShift.objects.create(
            employee=self.employee,
            shift_type='day',
            equipment=truck,
            start_fuel='1000.00',
            start_mileage='12560.00',
            start_engine_hours='1354.00',
            opened_at=timezone.now(),
            opened_by=self.employee,
        )
        session = self.client.session
        session['employee_access_id'] = self.access.id
        session.save()
        return truck

    def create_registered_driver_shift_with_capacity(self, *, garage_number='10-CLOSE', capacity='2000'):
        truck_type, _ = EquipmentType.objects.get_or_create(name='Самосвал')
        model = EquipmentModel.objects.create(
            equipment_type=truck_type,
            name=f'БелАЗ закрытие {garage_number}',
            fuel_capacity_limit_l=capacity,
        )
        truck = Equipment.objects.create(
            equipment_type=truck_type,
            model=model,
            garage_number=garage_number,
        )
        return self.create_registered_driver_shift(truck)

    def create_driver_trip(self, truck, *, status=TripStatus.LOADED_WAITING_UNLOAD):
        excavator_type, _ = EquipmentType.objects.get_or_create(name='Экскаватор')
        excavator, _ = Equipment.objects.get_or_create(
            equipment_type=excavator_type,
            garage_number='ЭКС-DW',
        )
        rock, _ = RockType.objects.get_or_create(name='Руда DW')
        dump_point, _ = DumpPoint.objects.get_or_create(name='ККД DW')
        shift = EmployeeShift.objects.get(employee=self.employee, closed_at__isnull=True)
        return Trip.objects.create(
            excavator=excavator,
            truck=truck,
            driver=self.employee,
            loading_shift=shift,
            rock_type=rock,
            dump_point=dump_point,
            assigned_dump_point=dump_point,
            status=status,
        )

    def test_driver_free_bucket_catalog_is_complete_and_contains_all_dump_points(self):
        from .views import driver_free_bucket_payload

        truck = self.create_registered_driver_shift()
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        primary = Equipment.objects.create(equipment_type=excavator_type, garage_number='FB-1')
        alternate = Equipment.objects.create(equipment_type=excavator_type, garage_number='FB-2')
        assignment = HaulAssignment.objects.create(
            truck=truck,
            excavator=primary,
            status=AssignmentStatus.ACCEPTED,
            accepted_at=timezone.now(),
        )
        rock = RockType.objects.create(name='Free bucket rock')
        north = DumpPoint.objects.create(name='Free bucket north')
        south = DumpPoint.objects.create(name='Free bucket south')
        ExcavatorPlacement.objects.create(
            excavator=primary,
            zone=ExcavatorPlacement.Zone.ACTIVE,
            work_rock_type=rock,
            work_dump_point=north,
            loading_horizon='Primary horizon',
            loading_block='Primary block',
        )
        alternate_placement = ExcavatorPlacement.objects.create(
            excavator=alternate,
            zone=ExcavatorPlacement.Zone.ACTIVE,
            work_rock_type=rock,
            loading_horizon='Alternate horizon',
            loading_block='Alternate block',
        )
        ExcavatorDumpPointSetting.objects.create(
            placement=alternate_placement,
            dump_point=north,
            transport_distance_km=Decimal('1.20'),
            position=0,
        )
        ExcavatorDumpPointSetting.objects.create(
            placement=alternate_placement,
            dump_point=south,
            transport_distance_km=Decimal('2.40'),
            position=1,
        )

        catalog, state, acceptance = driver_free_bucket_payload(
            current_truck=truck,
            current_assignment=assignment,
            version=41,
        )
        alternate_item = next(item for item in catalog['excavators'] if item['id'] == alternate.id)
        primary_item = next(item for item in catalog['excavators'] if item['id'] == primary.id)

        self.assertTrue(catalog['complete'])
        self.assertEqual(catalog['version'], 41)
        self.assertEqual([item['name'] for item in alternate_item['dump_points']], [north.name, south.name])
        self.assertTrue(alternate_item['available'])
        self.assertTrue(primary_item['is_primary'])
        self.assertFalse(state['active'])
        self.assertIsNone(acceptance)

    def test_loose_rock_without_block_is_available_only_with_active_destination(self):
        from .views import driver_free_bucket_payload

        machine = Equipment.objects.create(equipment_type=EquipmentType.objects.create(name='Экскаватор'), garage_number='ТВИ-4')
        rock = RockType.objects.create(name='Рыхлая порода')
        dump = DumpPoint.objects.create(name='Отвал')
        ExcavatorPlacement.objects.create(excavator=machine, zone=ExcavatorPlacement.Zone.ACTIVE,
                                         loading_horizon='135', work_rock_type=rock, work_dump_point=dump)

        def item():
            catalog, _, _ = driver_free_bucket_payload(current_truck=None, current_assignment=None, version=1)
            return next(row for row in catalog['excavators'] if row['id'] == machine.pk)

        self.assertTrue(item()['available'])
        self.create_registered_driver_shift()
        page = self.client.get(reverse('driver_shift'), HTTP_HOST='localhost')
        self.assertContains(page, 'Блок не указан')
        dump.is_active = False
        dump.save(update_fields=['is_active'])
        self.assertEqual(item()['missing_fields'], ['dump_points'])
        self.assertFalse(item()['available'])

    def test_driver_free_bucket_active_state_uses_immutable_acceptance_snapshot(self):
        from .views import driver_free_bucket_payload

        truck = self.create_registered_driver_shift()
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        primary = Equipment.objects.create(equipment_type=excavator_type, garage_number='FB-P')
        alternate = Equipment.objects.create(equipment_type=excavator_type, garage_number='FB-A')
        assignment = HaulAssignment.objects.create(
            truck=truck,
            excavator=primary,
            status=AssignmentStatus.ACCEPTED,
            accepted_at=timezone.now(),
        )
        current_rock = RockType.objects.create(name='Current placement rock')
        current_dump = DumpPoint.objects.create(name='Current placement dump')
        ExcavatorPlacement.objects.create(
            excavator=alternate,
            zone=ExcavatorPlacement.Zone.ACTIVE,
            work_rock_type=current_rock,
            work_dump_point=current_dump,
            loading_horizon='Current horizon',
            loading_block='Current block',
        )
        shift = EmployeeShift.objects.get(employee=self.employee, closed_at__isnull=True)
        acceptance = FreeBucketAcceptance.objects.create(
            client_acceptance_id='driver-free-bucket-snapshot-1',
            truck=truck,
            excavator=alternate,
            requested_by=self.employee,
            requesting_shift=shift,
            primary_assignment=assignment,
            status=FreeBucketAcceptanceStatus.REQUESTED,
            occurred_at=timezone.now(),
            work_context_snapshot={
                'format_version': 1,
                'rock_type_id': current_rock.id,
                'rock_type_name': 'Immutable rock',
                'loading_horizon': 'Immutable horizon',
                'loading_block': 'Immutable block',
                'dump_points': [
                    {'id': current_dump.id, 'name': 'Immutable dump', 'transport_distance_km': '3.10'},
                ],
            },
        )

        catalog, state, active = driver_free_bucket_payload(
            current_truck=truck,
            current_assignment=assignment,
            version=42,
            open_shift=shift,
        )

        self.assertEqual(active, acceptance)
        self.assertTrue(catalog['complete'])
        self.assertTrue(state['active'])
        self.assertEqual(state['selection']['rock_type'], 'Immutable rock')
        self.assertEqual(state['selection']['loading_horizon'], 'Immutable horizon')
        self.assertEqual(state['selection']['loading_block'], 'Immutable block')
        self.assertEqual(state['selection']['dump_point'], 'Immutable dump')
        self.assertEqual(state['selection']['dump_points'][0]['name'], 'Immutable dump')

        response = self.client.get('/driver/', HTTP_HOST='localhost')
        html = response.content.decode('utf-8')
        # Над кругом теперь барабан точек; значок свободного ковша переехал в него,
        # а порода и забой видны на скрытом экране ручного режима (проверка ниже).
        main_card = html.split('data-driver-point-drum', 1)[1].split('class="driver-work-dial-zone"', 1)[0]
        compact_label = f'Свободный ковш · {state["selection"]["label"]}'
        # Плашки «Свободный ковш · …» над барабаном больше нет (владелец, 28.09.2026):
        # признак режима — сама угловая кнопка свободного ковша, яркая, когда он включён.
        self.assertNotIn('data-driver-free-bucket-chip', main_card)
        self.assertNotIn(compact_label, main_card)
        self.assertIn('data-driver-point-name="Immutable dump"', main_card)
        self.assertNotIn('Current placement rock', main_card)
        manual_workspace = html.split('<section class="driver-manual-workspace"', 1)[1].split(
            '<nav class="mm-mobile-bottom-nav driver-bottom-nav"', 1,
        )[0]
        self.assertIn('data-driver-manual-free-bucket-open', manual_workspace)
        self.assertIn('Immutable rock', manual_workspace)
        self.assertIn('Immutable horizon', manual_workspace)
        self.assertIn('Immutable block', manual_workspace)
        self.assertIn('Immutable dump', manual_workspace)
        self.assertIn(f'data-driver-manual-excavator-id="{alternate.id}"', manual_workspace)
        self.assertNotIn('Current placement rock', manual_workspace)
        # Точка текущего размещения не должна быть ВЫБИРАЕМОЙ, пока действует
        # снимок приёмки. В разметке она присутствовать может: рабочее место
        # намеренно несёт запасной контекст в base_event_context, чтобы после
        # отмены свободного ковша вернуться в ручной режим сразу, не дожидаясь
        # ответа сервера. Поэтому проверяется признак карточки, а не строка.
        self.assertNotIn('data-eo-dump-name="Current placement dump"', manual_workspace)
        dial_zone = html.split('class="driver-work-dial-zone"', 1)[1].split(
            'class="driver-free-bucket-sheet"', 1,
        )[0]
        self.assertIn(
            f'data-driver-dial-label>{state["selection"]["label"]}</strong>',
            dial_zone,
        )
        self.assertNotIn(compact_label, dial_zone)

    def test_driver_free_bucket_rejects_inactive_rock_setting(self):
        from .views import driver_free_bucket_payload

        truck = self.create_registered_driver_shift()
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        alternate = Equipment.objects.create(equipment_type=excavator_type, garage_number='FB-INACTIVE')
        inactive_rock = RockType.objects.create(name='Inactive free bucket rock', is_active=False)
        dump_point = DumpPoint.objects.create(name='Active free bucket dump')
        ExcavatorPlacement.objects.create(
            excavator=alternate,
            zone=ExcavatorPlacement.Zone.ACTIVE,
            work_rock_type=inactive_rock,
            work_dump_point=dump_point,
            loading_horizon='Horizon',
            loading_block='Block',
        )

        catalog, _state, _acceptance = driver_free_bucket_payload(
            current_truck=truck,
            current_assignment=None,
            version=43,
        )
        item = next(candidate for candidate in catalog['excavators'] if candidate['id'] == alternate.id)

        self.assertFalse(item['available'])
        self.assertIn('rock_type', item['missing_fields'])
        self.assertIsNone(item['rock_type_id'])
        self.assertEqual(item['rock_type'], '')

    def test_registered_driver_opens_shift_screen(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        dormitory = Dormitory.objects.create(number='5')
        block = DormitoryBlock.objects.create(dormitory=dormitory, name='Блок 1')
        section = DormitorySection.objects.create(block=block, name='А')
        DriverPrimaryRegistration.objects.create(
            employee=self.employee,
            dormitory_section=section,
        )
        self.assign_driver_work(truck)

        response = self.client.post('/', {'access_code': '2000'}, follow=True, HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Работа водителя')
        self.assertContains(response, '>Начать смену<')
        self.assertContains(response, 'data-mobile-shift-role="driver"')
        self.assertContains(response, 'data-mobile-shift-state="closed"')
        self.assertNotContains(response, 'data-mobile-shift-field="fuel_limit"')
        self.assertNotContains(response, 'mobile-shift__field--reference')
        self.assertContains(response, 'Показатели техники')
        self.assertContains(response, 'Итог смены')
        self.assertContains(response, 'Смена закрыта')
        self.assertContains(response, '0 шт.')
        self.assertContains(response, 'mobile-shift__actions')
        self.assertContains(response, 'aria-label="Удерживайте 1 секунду, чтобы начать смену"')
        self.assertIn('function bindDriverShiftHoldAction(form, button, options)', driver_script())
        self.assertContains(response, '/static/js/mobile-shift-unified-v1.js')
        self.assertNotContains(response, 'class="driver-form-card"')
        self.assertEqual(self.client.session.get('employee_access_id'), self.access.id)

    def test_driver_active_shift_uses_shared_mobile_shift_component(self):
        self.create_registered_driver_shift()

        response = self.client.get(f"{reverse('driver_shift')}?tab=shift", HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="mobile-shift"')
        self.assertContains(response, 'data-mobile-shift-role="driver"')
        self.assertContains(response, 'data-mobile-shift-state="open"')
        self.assertContains(response, 'Показатели техники')
        self.assertContains(response, 'Итог смены')
        self.assertIn('data-driver-shift-close-button', driver_script())
        self.assertContains(response, 'aria-label="Удерживайте 1 секунду, чтобы закрыть смену"')
        self.assertIn('holdMs: 1000', driver_script())
        self.assertIn('data-driver-shift-inputs', driver_script())
        self.assertIn('data-driver-shift-scroll', driver_script())
        self.assertContains(response, "css/mobile-shift-unified-v1.css")
        self.assertNotContains(response, 'mobile-shift__assignment')
        self.assertContains(response, 'mobile-shift__readings')
        self.assertContains(response, 'mobile-shift__summary')
        self.assertContains(response, 'mobile-shift__actions')
        self.assertContains(response, 'mobile-shift-nav-icon')
        self.assertNotContains(response, 'data-driver-shift-inputs hidden')
        self.assertContains(response, 'data-mobile-shift-field="fuel"')
        self.assertContains(response, 'data-mobile-shift-field="mileage"')
        self.assertContains(response, 'data-mobile-shift-field="engine_hours"')
        self.assertNotContains(response, 'data-mobile-shift-field="fuel_limit"')
        self.assertNotContains(response, 'mobile-shift__field--reference')
        self.assertContains(response, 'inputmode="numeric"')
        self.assertContains(response, 'step="1"')
        self.assertNotContains(response, 'inputmode="decimal"')
        self.assertContains(response, '>Закрыть смену<')
        self.assertContains(response, '12560')
        self.assertContains(response, '1354')
        self.assertContains(response, '>Выйти<')
        self.assertContains(response, '/static/js/mobile-shift-unified-v1.js')
        self.assertIn('data-mobile-shift-label', driver_script())
        self.assertIn('if (logoutLabel) logoutLabel.textContent = "Выходим";', driver_script())
        self.assertNotContains(response, '>Закрытие смены<')
        self.assertNotContains(response, 'Проверить показания')
        self.assertNotContains(response, 'data-eo-shift-review')
        self.assertNotContains(response, 'data-driver-shift-review')
        self.assertNotContains(response, 'driverShiftCloseHoldGuard')
        self.assertContains(response, 'data-driver-manifest-view-open="report"')
        self.assertContains(response, 'data-driver-manifest-view-open="timeline"')
        self.assertContains(response, 'data-driver-report-delivery')
        self.assertContains(response, 'Подготовить путёвку')
        self.assertIn('Открыть группу', driver_script())
        self.assertContains(response, 'https://max.ru/join/haXmcD7Efa-2_dVX3_VLqfftNKU1QyMlnVTWgiQSDdE')
        self.assertNotContains(response, 'data-driver-report-share')
        self.assertNotContains(response, 'navigator.share')
        self.assertIn('buildDriverShiftReportText', driver_script())
        self.assertIn('createDriverReportDeliveryController', driver_script())
        self.assertIn('grid-auto-rows: minmax(64px, auto);', driver_stylesheet())
        self.assertIn('overflow-x: hidden;', driver_stylesheet())
        self.assertIn('overflow-y: auto;', driver_stylesheet())
        self.assertIn('overscroll-behavior-y: contain;', driver_stylesheet())
        self.assertIn('touch-action: pan-y;', driver_stylesheet())
        self.assertContains(response, 'Событий в текущей смене пока нет')

    def test_shared_shift_hold_distinguishes_soft_and_native_disabled_actions(self):
        backend_root = Path(__file__).resolve().parents[1]
        script = (backend_root / 'static' / 'js' / 'mobile-shift-unified-v1.js').read_text(encoding='utf-8')
        css = (backend_root / 'static' / 'css' / 'mobile-shift-unified-v1.css').read_text(encoding='utf-8')

        self.assertIn(
            'return !button.disabled && !button.hidden && !button.classList.contains("is-pending");',
            script,
        )
        self.assertIn(
            'if (!interactable() || button.getAttribute("aria-disabled") === "true") return false;',
            script,
        )
        self.assertIn('return typeof options.canStart !== "function" || options.canStart() !== false;', script)
        self.assertIn('function reportBlocked(event)', script)
        self.assertIn('if (!interactable()) return;', script)
        self.assertIn('if (typeof options.onBlockedPress === "function") options.onBlockedPress();', script)
        self.assertIn('.mobile-shift__action:disabled {', css)
        self.assertIn('.mobile-shift__action[aria-disabled="true"]:not(:disabled) {', css)
        self.assertIn('html[data-mobile-shift-orientation="landscape"] .mobile-shift {', css)
        self.assertIn('--ms-label-size: 9px;', css)
        self.assertIn('--ms-summary-size: 15px;', css)

    def test_driver_screen_includes_own_pwa_install_metadata(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        dormitory = Dormitory.objects.create(number='5')
        block = DormitoryBlock.objects.create(dormitory=dormitory, name='Блок 1')
        section = DormitorySection.objects.create(block=block, name='А')
        DriverPrimaryRegistration.objects.create(
            employee=self.employee,
            dormitory_section=section,
        )
        session = self.client.session
        session['employee_access_id'] = self.access.id
        session.save()

        response = self.client.get(reverse('driver_work'), HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse('driver_manifest'))
        self.assertContains(response, 'rel="manifest"')
        self.assertContains(response, '/driver-sw.js')
        self.assertContains(response, 'driver-mobile-shell-v405')
        self.assertContains(response, '/static/js/mobile-operational-sounds-v1.js')
        self.assertContains(
            response,
            '/static/js/driver-offline-outbox-v2.js?v=driver-mobile-shell-v405',
        )
        self.assertContains(
            response,
            '/static/css/mobile-shift-unified-v1.css?v=driver-mobile-shell-v405',
        )
        self.assertContains(
            response,
            '/static/js/mobile-shift-unified-v1.js?v=driver-mobile-shell-v405',
        )
        self.assertContains(response, 'data-mobile-sound-profile="driver"')
        self.assertIn('playDriverSound("truck_assigned")', driver_script())
        self.assertIn('driverAppliedActionVoice(actionKind, freshShell)', driver_script())
        self.assertIn('voice_shift_opened', driver_script())
        self.assertIn('voice_shift_closed', driver_script())
        self.assertIn('voice_downtime_started', driver_script())
        self.assertIn('voice_downtime_finished', driver_script())
        self.assertIn('voice_trip_finished', driver_script())
        self.assertNotContains(response, 'driverAppliedActionSound(actionKind, freshShell)')
        self.assertContains(response, 'data-driver-pwa-update-modal')
        self.assertContains(response, 'data-driver-pwa-update-badge')
        self.assertContains(
            response,
            'mode: "custom", path: "^/driver/(?:shift(?:/close)?/?)?$"',
        )
        self.assertIn('window.applyOperationalStateRefresh', driver_script())
        self.assertIn('window.bindDriverMobileShell', driver_script())
        self.assertIn('body.set("occurred_at", occurredAt)', driver_script())
        self.assertNotContains(response, '?version_check')
        self.assertNotContains(response, 'navigator.serviceWorker.register("/driver-sw.js"')
        self.assertNotContains(response, 'window.' + 'alert')
        self.assertIn('--driver-nav-total-h', driver_stylesheet())
        self.assertIn('--driver-edge: clamp(16px, 5vw, 34px)', driver_stylesheet())
        self.assertIn('--driver-header-h: 54px', driver_stylesheet())
        self.assertIn('--driver-header-total-h', driver_stylesheet())
        self.assertIn('--driver-nav-content-h: var(--mobile-shift-role-nav-h, 78px)', driver_stylesheet())
        self.assertIn('height: var(--driver-header-total-h)', driver_stylesheet())
        self.assertIn('height: var(--driver-nav-total-h, 78px)', driver_stylesheet())
        self.assertIn('grid-template-columns: minmax(0, 1fr) auto', driver_stylesheet())
        self.assertContains(response, 'class="driver-header-id')
        self.assertContains(response, 'Самосвал')
        self.assertIn('white-space: nowrap', driver_stylesheet())
        self.assertIn('text-overflow: clip', driver_stylesheet())
        self.assertIn('body.driver-mobile-screen .driver-online::after', driver_stylesheet())
        self.assertIn('display: none !important', driver_stylesheet())
        self.assertNotContains(response, '>Активная смена<')
        # Круг — строго во всю ширину колонки; ограничение по высоте только аварийное.
        self.assertIn('width: min(100%, 520px, calc(100dvh', driver_stylesheet())
        self.assertIn('grid-template-areas:', driver_stylesheet())
        self.assertIn('"pointdrum"', driver_stylesheet())
        self.assertIn('"dial"', driver_stylesheet())
        self.assertIn('"drum"', driver_stylesheet())
        self.assertIn('"assign"', driver_script())
        # Над кругом барабан точек, под ним барабан простоев: остаток высоты делят поровну.
        self.assertIn('grid-template-rows: minmax(0, 1fr) auto minmax(0, 1fr);', driver_stylesheet())
        self.assertIn('gap: var(--driver-work-gap)', driver_stylesheet())
        self.assertNotContains(response, 'class="driver-work-context-card"')
        self.assertContains(response, 'data-driver-point-drum')
        self.assertIn('--driver-work-column: min(100%, 720px)', driver_stylesheet())
        self.assertNotContains(response, 'data-driver-free-bucket-chip')
        self.assertNotContains(response, 'function enhanceDriverContextLine()')
        self.assertContains(response, 'class="driver-work-ticks"')
        self.assertContains(response, 'data-driver-dial-label')
        self.assertIn('className = "driver-work-label-line"', driver_script())
        self.assertIn('function splitDriverDialLabel(text)', driver_script())
        self.assertIn('function preferredDriverDialFontSize(coreWidth, lineCount, textLength)', driver_script())
        self.assertIn('function minimumDriverDialFontSize(lineCount, textLength)', driver_script())
        self.assertIn('function fitDriverDialLabel(label, force)', driver_script())
        self.assertIn('Math.min(60, Math.max(50, coreWidth * 0.23))', driver_script())
        self.assertIn('Math.min(54, Math.max(42, coreWidth * 0.2))', driver_script())
        self.assertIn('Math.min(48, Math.max(35, coreWidth * 0.18))', driver_script())
        self.assertIn('Math.min(40, Math.max(30, coreWidth * 0.15))', driver_script())
        self.assertIn('return 25', driver_script())
        self.assertIn('has-multiline-label', driver_script())
        self.assertIn('row-gap: 6px', driver_stylesheet())
        self.assertIn('row-gap: 4px', driver_stylesheet())
        self.assertIn('line-height: 1.04', driver_stylesheet())
        self.assertIn('font-size: 22px', driver_stylesheet())
        self.assertIn('font-size: 15px', driver_stylesheet())
        self.assertIn('linear-gradient(180deg, rgba(153,255,104,0.08)', driver_stylesheet())
        self.assertIn('linear-gradient(90deg, transparent, rgba(20,54,35,0.34)', driver_stylesheet())
        self.assertIn('body.driver-mobile-screen .driver-work-dial-button.is-loaded .driver-work-percent', driver_stylesheet())
        self.assertIn('body.driver-mobile-screen .driver-work-dial-core::before', driver_stylesheet())
        self.assertIn('isolation: isolate', driver_stylesheet())
        # Зелень загруженного круга — готовые слои; градиента по тексту и фильтров нет.
        self.assertContains(response, 'class="driver-work-loaded-halo"')
        self.assertContains(response, 'class="driver-work-loaded-tint"')
        self.assertNotContains(response, '-webkit-text-fill-color: transparent')
        self.assertNotContains(response, 'drop-shadow(0 3px 2px rgba(0,0,0,0.46))')
        self.assertIn('body.driver-mobile-screen .driver-work-dial-button.is-holding .driver-work-dial-core', driver_stylesheet())
        self.assertIn('transform: scale(0.985)', driver_stylesheet())
        self.assertIn('body.driver-mobile-screen .driver-work-ticks::before', driver_stylesheet())
        self.assertIn('body.driver-mobile-screen .driver-work-ticks::after', driver_stylesheet())
        self.assertIn('repeating-conic-gradient(from -0.35deg', driver_stylesheet())
        self.assertIn('stroke-linecap: round', driver_stylesheet())
        self.assertContains(response, 'class="driver-work-over-progress"')
        # Кольцо удержания: две половины-окна с полукольцами, которые только поворачиваются.
        self.assertContains(response, 'class="driver-work-hold-ring"')
        self.assertContains(response, 'class="driver-work-hold-half is-right"')
        self.assertContains(response, 'class="driver-work-hold-half is-left"')
        self.assertIn('.driver-work-hold-ring {', driver_stylesheet())
        self.assertIn('@keyframes driver-hold-right', driver_stylesheet())
        self.assertNotContains(response, 'driver-work-hold-bar')
        self.assertNotContains(response, '--driver-hold-color')
        self.assertNotContains(response, 'var(--driver-hold-angle)')
        self.assertNotContains(response, 'driver-work-hold-progress')
        self.assertNotContains(response, 'class="driver-work-hold-svg"')
        self.assertIn('width: 74%', driver_stylesheet())
        self.assertIn('width: max-content', driver_stylesheet())
        self.assertNotContains(response, '--driver-dial-size: clamp(260px, 76vw, 380px)')
        self.assertIn('var holdMs = Math.max(0, Number(options.holdMs || 2000))', driver_script())
        self.assertIn('if (typeof options.onProgress === "function")', driver_script())
        self.assertIn('timerId = window.setTimeout(complete, holdMs)', driver_script())
        self.assertContains(response, 'data-driver-progress=')
        self.assertIn('function syncDriverDialProgress()', driver_script())
        self.assertContains(response, '--driver-progress-capped')
        self.assertContains(response, '--driver-over-progress')
        self.assertIn('is-over-plan', driver_stylesheet())
        # Бирюзовой «ОТПРАВКИ» на круге нет (владелец, 30.09.2026): is-pending — только замок.
        self.assertIn('body.driver-mobile-screen .driver-work-dial-button.is-pending {\n    pointer-events: none;\n}', driver_stylesheet())
        self.assertNotIn('.driver-work-dial-button.is-pending .driver-work-label', driver_stylesheet())
        self.assertNotIn('.driver-work-dial-button.is-pending .driver-work-percent', driver_stylesheet())
        self.assertNotContains(response, 'data-driver-pending-label')
        self.assertIn('body.driver-mobile-screen .driver-work-assignment-note {', driver_stylesheet())
        self.assertIn('width: min(var(--driver-dial-size), 100%)', driver_stylesheet())
        self.assertIn('max-width: 520px', driver_stylesheet())
        self.assertIn('--driver-dial-size: clamp(320px, min(42vw, 58dvh), 520px)', driver_stylesheet())
        self.assertIn('max-width: 520px', driver_stylesheet())
        self.assertNotContains(response, 'width: min(var(--driver-dial-size), 57dvh, 100%)')
        self.assertNotContains(response, '"context dial"')
        self.assertNotContains(response, '"assign dial"')
        self.assertIn('grid-template-rows: auto minmax(0, 1fr) auto', driver_stylesheet())
        self.assertIn('[data-driver-tab-panel="downtimes"].is-active', driver_stylesheet())
        self.assertIn('max-height: 100%', driver_stylesheet())
        self.assertIn('padding: 0 0 max(10px, var(--driver-safe-bottom, 0px))', driver_stylesheet())
        self.assertIn('width: 100%', driver_stylesheet())
        self.assertIn('max-width: none', driver_stylesheet())
        # Пол ширины обязан уступать экрану: на телефоне с 1080 точками и
        # плотностью 3.5 видимая ширина 308.6, и жёсткие 320px выносили правый
        # столбец кнопок за край на каждом экране водителя.
        self.assertIn('min-width: min(320px, 100%)', driver_stylesheet())
        self.assertNotIn('min-width: 320px;', driver_stylesheet())
        self.assertNotContains(response, 'width: min(100vw, 430px)')
        self.assertNotContains(response, 'max-width: 430px')
        self.assertNotContains(response, 'margin: 0 auto')
        self.assertIn('position: fixed', driver_stylesheet())
        self.assertIn('right: 0', driver_stylesheet())
        self.assertIn('body.driver-mobile-screen .driver-bottom-nav .mm-mobile-nav-item.is-active::after', driver_stylesheet())
        self.assertIn('body.driver-mobile-screen .driver-bottom-nav .mm-mobile-nav-item:focus-visible', driver_stylesheet())
        self.assertIn('body.driver-mobile-screen .driver-nav-truck', driver_stylesheet())
        self.assertNotContains(response, 'driver-work-' + 'bottom-nav')

    def test_browser_driver_keeps_pwa_update_ui(self):
        self.create_registered_driver_shift()

        response = self.client.get(reverse('driver_work'), HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<small class="driver-shell-version" aria-label="Версия приложения">')
        self.assertContains(response, '<div class="driver-mobile-update-modal" data-driver-pwa-update-modal')
        self.assertContains(response, '<span class="driver-mobile-update-badge" data-driver-pwa-update-badge')
        self.assertContains(response, 'data-driver-tab-open="manifest" data-driver-pwa-update-nav-target')
        self.assertContains(response, 'data-driver-shift-update')

    def test_native_driver_hides_pwa_update_ui_but_keeps_operational_refresh(self):
        self.create_registered_driver_shift()

        response = self.client.get(
            reverse('driver_work'),
            HTTP_HOST='localhost',
            HTTP_USER_AGENT='Mozilla/5.0 CopperResourcesNative/driver',
        )

        self.assertEqual(response.status_code, 200)
        # Метка без версии — старая сборка. Версию оболочки показывать нельзя:
        # её примут за версию приложения. Лучше не показывать ничего.
        self.assertNotContains(response, '<small class="driver-shell-version"')
        self.assertContains(response, 'class="driver-native-app-version native-app-version"', count=1)
        self.assertContains(response, 'data-native-app-version=""', count=1)
        self.assertContains(response, 'data-native-client-version=""', count=1)
        self.assertNotContains(response, '<div class="driver-mobile-update-modal" data-driver-pwa-update-modal')
        self.assertNotContains(response, '<span class="driver-mobile-update-badge" data-driver-pwa-update-badge')
        self.assertNotContains(response, 'data-driver-tab-open="manifest" data-driver-pwa-update-nav-target')
        self.assertNotContains(response, 'js/push-notifications.js')

    def test_native_driver_shows_real_app_version_when_reported(self):
        """Приложение сообщает свою версию — показываем именно её.

        Раньше версии в приложении не было вообще: версию веб-оболочки
        спрятали как вводящую в заблуждение, а своей ещё не было. Теперь
        сборка дописывает её в User-Agent.
        """
        self.create_registered_driver_shift()

        response = self.client.get(
            reverse('driver_work'),
            HTTP_HOST='localhost',
            HTTP_USER_AGENT='Mozilla/5.0 (Linux; Android 13; wv) CopperResourcesNative/driver/0.1.3 Mobile Safari/537.36',
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, '<small class="driver-shell-version"')
        self.assertContains(response, 'class="driver-native-app-version native-app-version"', count=1)
        self.assertContains(response, 'data-native-app-version="0.1.3"', count=1)
        self.assertContains(response, 'data-native-client-version="0.1.3"', count=1)
        self.assertContains(response, '>Версия 0.1.3</span>', count=1)
        # Проверяем именно сам элемент версии: строка «driver-mobile-shell-»
        # есть на странице и в других местах (service worker, метаданные),
        # поэтому голый поиск подстроки ложно падает.
        self.assertNotContains(
            response,
            'aria-label="Текущая версия приложения">Версия driver-mobile-shell-',
        )

    def test_driver_manifest_is_installable_pwa_manifest(self):
        response = self.client.get(reverse('driver_manifest'), HTTP_HOST='localhost')
        payload = response.json()

        self.assertEqual(response.status_code, 200)
        self.assertIn('application/manifest+json', response['Content-Type'])
        self.assertEqual(payload['name'], 'Водитель самосвала')
        self.assertEqual(payload['start_url'], '/driver/')
        self.assertEqual(payload['scope'], '/driver/')
        self.assertEqual(payload['display'], 'standalone')
        self.assertEqual(payload['orientation'], 'portrait')
        self.assertTrue(payload['icons'])

    def test_driver_service_worker_caches_driver_assets_and_reports_version(self):
        response = self.client.get(reverse('driver_service_worker'), HTTP_HOST='localhost')
        script = response.content.decode('utf-8')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Service-Worker-Allowed'], '/driver/')
        self.assertIn('driver-mobile-shell-v405', script)
        self.assertIn(
            'const PRIVACY_POLICY_URL = "/company/privacy/?from=role-login";',
            script,
        )
        self.assertRegex(
            script,
            r'const CORE_ASSETS = \[[\s\S]*?PRIVACY_POLICY_URL,',
        )
        core_assets = script.split('const CORE_ASSETS = [', 1)[1].split('];', 1)[0]
        for asset_url in re.findall(r'"(/static/[^"?]+)(?:\?[^"\s]*)?"', core_assets):
            with self.subTest(core_asset=asset_url):
                self.assertIsNotNone(
                    finders.find(asset_url.removeprefix('/static/')),
                    f'Driver service worker requires missing static asset {asset_url}',
                )
        privacy_branch = script.index('if (url.pathname === PRIVACY_POLICY_PATH)')
        generic_navigation_branch = script.index('if (request.mode === "navigate"')
        self.assertLess(privacy_branch, generic_navigation_branch)
        self.assertIn(
            'networkFirst(request, PRIVACY_POLICY_URL)',
            script[privacy_branch:generic_navigation_branch],
        )
        self.assertIn('"/static/portal/css/portal-shell-v5.css?v=7"', script)
        self.assertIn('/static/css/mobile-role-login-v1.css', script)
        self.assertIn('/static/img/start/start-hero-v1.webp', script)
        self.assertIn('/static/img/start/start-hero-v1.jpg', script)
        self.assertIn('/driver/', script)
        self.assertIn('/driver/shift/', script)
        self.assertIn('/driver.webmanifest', script)
        self.assertIn('/static/css/app.css', script)
        self.assertIn('/static/css/native-app-update-v1.css', script)
        self.assertIn('/static/js/role-readonly.js', script)
        self.assertIn('/static/js/driver-offline-outbox-v2.js', script)
        self.assertNotIn('/static/js/driver-unload-outbox-v1.js', script)
        self.assertIn('async function isValidatedDriverShell', script)
        self.assertIn('html.includes("data-driver-shell")', script)
        self.assertIn('function driverShellStaticDependencies', script)
        self.assertIn('async function driverShellClosureComplete', script)
        self.assertIn('cacheAuthenticatedDriverShell(cache, url, response)', script)
        # Оболочка — проверенная копия из кэша сразу, свежая в фоне (30.09.2026).
        self.assertIn('cacheFirstDriverShell(event, request)', script)
        self.assertIn('NETWORK_FALLBACK_TIMEOUT_MS', script)
        self.assertIn('/static/img/equipment/excavator-gray.png', script)
        self.assertIn('/static/js/driver-local-shift-v1.js', script)
        self.assertIn('migratePreviousAuthenticatedShell()', script)
        self.assertIn('if (!prepared) return [];', script)
        self.assertIn('Authenticated driver shell is unavailable', script)
        self.assertIn('const requests = await source.keys();', script)
        self.assertIn('await target.put(request, response.clone());', script)
        self.assertIn('/static/css/mobile-shift-unified-v1.css', script)
        self.assertIn('/static/js/mobile-shift-unified-v1.js', script)
        self.assertIn('/static/js/mobile-operational-sounds-v1.js', script)
        self.assertIn('/static/audio/driver/driver_truck_assigned.wav', script)
        self.assertIn('/static/audio/driver/driver_action_ok.wav', script)
        self.assertIn('/static/audio/driver/driver_action_error.wav', script)
        self.assertIn('/static/audio/driver/driver_connection_lost.wav', script)
        self.assertIn('/static/audio/driver/driver_connection_restored.wav', script)
        self.assertIn('/static/audio/driver/driver_shift_start.wav', script)
        self.assertIn('/static/audio/driver/driver_shift_end.wav', script)
        self.assertIn('/static/audio/driver/driver_assignment_notice.wav', script)
        self.assertIn('/static/audio/driver/driver_action_success_notice.wav', script)
        self.assertIn('/static/audio/driver/driver_assignment_removed_notice.wav', script)
        self.assertIn('/static/audio/driver/driver_shift_notice.wav', script)
        self.assertIn('/static/audio/driver/driver_action_failed_notice.wav', script)
        self.assertIn('/static/audio/driver/driver_connection_lost_notice.wav', script)
        self.assertIn('/static/audio/driver/driver_connection_restored_notice.wav', script)
        self.assertNotIn('ignoreSearch: true', script)
        # Статика водителя не ждёт сеть: с версией — из кэша, прочая — из кэша
        # с обновлением в фоне (30.09.2026).
        self.assertIn('cacheFirstVersionedStatic(request)', script)
        self.assertIn('staleWhileRevalidateStatic(event, request)', script)
        self.assertIn('GET_VERSION', script)
        self.assertIn('SKIP_WAITING', script)
        self.assertIn('skipWaiting', script)
        install_handler = script.split('const APP_CONTRACT_VERSION', maxsplit=1)[0]
        self.assertNotIn('skipWaiting', install_handler)
        self.assertIn('clients.claim', script)
        self.assertIn('key.startsWith(CACHE_PREFIX)', script)

    def test_admin_opens_system_admin_dashboard(self):
        admin_role = Role.objects.create(code='admin', name='Администратор')
        admin_employee = Employee.objects.create(full_name='Администратор MVP', status=Employee.Status.ACTIVE)
        EmployeeAccess.objects.create(
            employee=admin_employee,
            role=admin_role,
            access_code='1000',
            status=EmployeeAccess.Status.ACTIVATED,
        )

        login_response = self.client.post('/', {'access_code': '1000'}, follow=True, HTTP_HOST='localhost')
        dashboard_response = self.client.get('/system-admin/', HTTP_HOST='localhost')

        self.assertRedirects(login_response, '/system-admin/', target_status_code=200)
        self.assertEqual(dashboard_response.status_code, 200)
        self.assertContains(dashboard_response, 'Админка MVP')
        self.assertContains(dashboard_response, 'Создать сотрудника')
        self.assertContains(dashboard_response, 'Справочники')
        self.assertContains(dashboard_response, 'href="/system-admin/employees/"')
        self.assertContains(dashboard_response, 'href="/system-admin/employees/?status=active"')
        self.assertContains(dashboard_response, 'href="/system-admin/employees/?access_status=not_activated"')
        self.assertContains(dashboard_response, 'href="/system-admin/employees/?access_status=blocked"')
        self.assertContains(dashboard_response, 'href="/system-admin/employees/?access_status=deactivated"')
        self.assertContains(dashboard_response, 'Журнал действий')

    def test_admin_can_reset_shift_test_data_without_deleting_base_data(self):
        admin_role = Role.objects.create(code='admin', name='Администратор')
        driver_role = Role.objects.create(code='driver_reset_test', name='Водитель самосвала')
        admin_employee = Employee.objects.create(full_name='Администратор MVP', status=Employee.Status.ACTIVE)
        driver = Employee.objects.create(full_name='Тестовый водитель', status=Employee.Status.ACTIVE)
        admin_access = EmployeeAccess.objects.create(
            employee=admin_employee,
            role=admin_role,
            access_code='1000',
            status=EmployeeAccess.Status.ACTIVATED,
            is_active=True,
        )
        EmployeeAccess.objects.create(
            employee=driver,
            role=driver_role,
            access_code='2000',
            status=EmployeeAccess.Status.ACTIVATED,
            is_active=True,
        )
        equipment_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck = Equipment.objects.create(equipment_type=equipment_type, garage_number='10')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='8')
        rock_type = RockType.objects.create(name='Скальная порода', density=Decimal('2.6'), loosening_factor=Decimal('1.5000'))
        dump_point = DumpPoint.objects.create(name='ККД')
        shift = EmployeeShift.objects.create(
            employee=driver,
            shift_type='day',
            equipment=truck,
            opened_at=timezone.now(),
            opened_by=driver,
        )
        plan = ShiftPlan.objects.create(name='Дневной план', plan_volume_m3=Decimal('1000'))
        downtime_reason, _ = DowntimeReason.objects.get_or_create(
            name='Ожидание разгрузки',
            defaults={'show_for_truck_driver': True},
        )
        trip = Trip.objects.create(
            excavator=excavator,
            truck=truck,
            driver=driver,
            unloading_shift=shift,
            rock_type=rock_type,
            dump_point=dump_point,
            volume_m3=Decimal('49.4'),
            tonnage=Decimal('128.44'),
            status=TripStatus.COMPLETED,
            completed_at=timezone.now(),
        )
        TripClientAction.objects.create(
            action_type='trip_unloaded',
            client_action_id='reset-test-action',
            trip=trip,
            actor=driver,
        )
        DispatcherActionLog.objects.create(
            actor=admin_employee,
            action_type=DispatcherActionType.COMPLETE_TRIP,
            trip=trip,
            target_summary='Тестовый рейс',
        )
        DowntimeEvent.objects.create(
            equipment=truck,
            employee=driver,
            reason=downtime_reason,
            started_at=timezone.now() - timedelta(minutes=20),
            ended_at=timezone.now(),
        )
        bump_operational_state(
            'Trip:test_reset_fixture',
            event_type='trip_changed',
            object_type='Trip',
            object_id=trip.id,
        )
        old_journal_epoch = OperationalStateVersion.objects.get(key='production').journal_epoch

        session = self.client.session
        session['employee_access_id'] = admin_access.id
        session.save()
        response = self.client.post(reverse('system_admin_reset_shift_test_data'), follow=True, HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Trip.objects.count(), 0)
        self.assertEqual(TripClientAction.objects.count(), 0)
        self.assertEqual(DispatcherActionLog.objects.count(), 0)
        self.assertEqual(DowntimeEvent.objects.count(), 0)
        self.assertTrue(Employee.objects.filter(id=admin_employee.id).exists())
        self.assertTrue(Employee.objects.filter(id=driver.id).exists())
        self.assertTrue(Equipment.objects.filter(id=truck.id).exists())
        self.assertTrue(Equipment.objects.filter(id=excavator.id).exists())
        self.assertTrue(RockType.objects.filter(id=rock_type.id).exists())
        self.assertTrue(DumpPoint.objects.filter(id=dump_point.id).exists())
        self.assertTrue(EmployeeShift.objects.filter(id=shift.id).exists())
        self.assertTrue(ShiftPlan.objects.filter(id=plan.id).exists())
        self.assertTrue(OperationalStateEvent.objects.filter(event_type='test_shift_data_reset').exists())
        self.assertNotEqual(
            OperationalStateVersion.objects.get(key='production').journal_epoch,
            old_journal_epoch,
        )
        self.assertTrue(AdminActionLog.objects.filter(action='Сброшены тестовые показатели смены').exists())

    def test_admin_employee_list_can_filter_by_access_status(self):
        admin_role = Role.objects.create(code='admin', name='Администратор')
        driver_role = Role.objects.create(code='driver_access_filter', name='Водитель самосвала')
        admin_employee = Employee.objects.create(full_name='Администратор MVP', status=Employee.Status.ACTIVE)
        waiting_employee = Employee.objects.create(full_name='Ожидает активации', status=Employee.Status.NOT_ACTIVATED)
        active_employee = Employee.objects.create(full_name='Активный водитель', status=Employee.Status.ACTIVE)
        EmployeeAccess.objects.create(
            employee=admin_employee,
            role=admin_role,
            access_code='1000',
            status=EmployeeAccess.Status.ACTIVATED,
            is_active=True,
        )
        EmployeeAccess.objects.create(
            employee=waiting_employee,
            role=driver_role,
            access_code='200001',
            status=EmployeeAccess.Status.NOT_ACTIVATED,
            is_active=True,
        )
        EmployeeAccess.objects.create(
            employee=active_employee,
            role=driver_role,
            access_code='200002',
            status=EmployeeAccess.Status.ACTIVATED,
            is_active=True,
        )

        self.client.post('/', {'access_code': '1000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.get('/system-admin/employees/?access_status=not_activated', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Ожидает активации')
        self.assertNotContains(response, 'Активный водитель')
        self.assertContains(response, 'name="access_status"')

    def test_admin_cannot_block_own_access(self):
        admin_role = Role.objects.create(code='admin', name='Администратор')
        admin_employee = Employee.objects.create(full_name='Администратор MVP', status=Employee.Status.ACTIVE)
        admin_access = EmployeeAccess.objects.create(
            employee=admin_employee,
            role=admin_role,
            access_code='1000',
            status=EmployeeAccess.Status.ACTIVATED,
            is_active=True,
        )

        self.client.post('/', {'access_code': '1000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.post(
            f'/system-admin/accesses/{admin_access.id}/block/',
            {'reason': 'Случайная самоблокировка'},
            follow=True,
            HTTP_HOST='localhost',
        )
        admin_access.refresh_from_db()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(admin_access.status, EmployeeAccess.Status.ACTIVATED)
        self.assertTrue(admin_access.is_active)

    def test_admin_cannot_deactivate_own_employee_card(self):
        admin_role = Role.objects.create(code='admin', name='Администратор')
        admin_employee = Employee.objects.create(full_name='Администратор MVP', status=Employee.Status.ACTIVE)
        EmployeeAccess.objects.create(
            employee=admin_employee,
            role=admin_role,
            access_code='1000',
            status=EmployeeAccess.Status.ACTIVATED,
            is_active=True,
        )

        self.client.post('/', {'access_code': '1000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.post(
            f'/system-admin/employees/{admin_employee.id}/deactivate/',
            follow=True,
            HTTP_HOST='localhost',
        )
        admin_employee.refresh_from_db()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(admin_employee.status, Employee.Status.ACTIVE)
        self.assertTrue(admin_employee.is_active)

    def test_admin_employee_card_has_photo_upload_block(self):
        admin_role = Role.objects.create(code='admin', name='Admin')
        admin_employee = Employee.objects.create(full_name='Admin MVP', status=Employee.Status.ACTIVE)
        employee = Employee.objects.create(full_name='Employee With Photo')
        EmployeeAccess.objects.create(
            employee=admin_employee,
            role=admin_role,
            access_code='1000',
            status=EmployeeAccess.Status.ACTIVATED,
            is_active=True,
        )

        self.client.post('/', {'access_code': '1000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.get(f'/system-admin/employees/{employee.id}/', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'employee-card-profile')
        self.assertContains(response, 'employee-card-photo')
        self.assertContains(response, 'employee-card-photo-actions')
        self.assertContains(response, 'name="position"')
        self.assertContains(response, 'Кадровая должность')
        self.assertContains(response, 'type="file"')

    def test_admin_employee_card_keeps_selected_role_and_primary_pin_status(self):
        admin_role = Role.objects.create(code='admin', name='Администратор')
        driver_role = self.role
        admin_employee = Employee.objects.create(full_name='Администратор MVP', status=Employee.Status.ACTIVE)
        employee = Employee.objects.create(
            full_name='Водитель с доступом',
            phone='+79990000000',
            status=Employee.Status.ACTIVE,
        )
        employee_access = EmployeeAccess.objects.create(
            employee=employee,
            role=driver_role,
            access_code='246824',
            status=EmployeeAccess.Status.NOT_ACTIVATED,
            primary_code_issued_at=timezone.now(),
            is_active=True,
        )
        EmployeeAccess.objects.create(
            employee=admin_employee,
            role=admin_role,
            access_code='1000',
            status=EmployeeAccess.Status.ACTIVATED,
            is_active=True,
        )

        self.client.post('/', {'access_code': '1000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.get(f'/system-admin/employees/{employee.id}/', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'<option value="{driver_role.id}" selected>', html=False)
        self.assertContains(response, '2468')
        self.assertContains(response, 'ожидает первого входа')
        self.assertContains(response, 'employee-login-share')
        expected_start_url = 'http://localhost/install/driver/'
        self.assertContains(response, 'Скопировать для MAX', count=1)
        self.assertContains(response, f'<span>{expected_start_url}</span>')
        self.assertContains(response, f'data-login-url="{expected_start_url}"', html=False)
        self.assertContains(response, 'Телефон: +79990000000')
        self.assertContains(response, 'Пин код: 246824')
        self.assertContains(response, 'Скопировать')
        self.assertContains(response, 'Отправить')

        employee_access.access_code = '8642'
        employee_access.status = EmployeeAccess.Status.ACTIVATED
        employee_access.activated_at = timezone.now()
        employee_access.last_login_at = timezone.now()
        employee_access.save(update_fields=['access_code', 'status', 'activated_at', 'last_login_at'])

        activated_response = self.client.get(f'/system-admin/employees/{employee.id}/', HTTP_HOST='localhost')

        self.assertContains(activated_response, f'<option value="{driver_role.id}" selected>', html=False)
        self.assertContains(activated_response, 'Пинкод активирован')
        self.assertNotContains(activated_response, 'employee-login-share')
        self.assertNotContains(activated_response, '8642')

        reset_response = self.client.post(
            f'/system-admin/employees/{employee.id}/generate-access/',
            {'role': driver_role.id},
            follow=True,
            HTTP_HOST='localhost',
        )
        employee_access.refresh_from_db()

        self.assertEqual(reset_response.status_code, 200)
        self.assertEqual(employee_access.status, EmployeeAccess.Status.NOT_ACTIVATED)
        self.assertIsNone(employee_access.activated_at)
        self.assertNotEqual(employee_access.access_code, '8642')
        self.assertContains(reset_response, employee_access.access_code)
        self.assertContains(reset_response, 'Телефон: +79990000000')
        self.assertContains(reset_response, f'Пин код: {employee_access.access_code}')
        self.assertContains(reset_response, 'ожидает первого входа')
        self.assertNotContains(reset_response, '8642')

    def test_admin_can_change_employee_role_without_resetting_credentials(self):
        admin_role = Role.objects.create(code='admin', name='Администратор')
        manager_role = Role.objects.create(code='manager_role_change', name='Руководство')
        driver_role = Role.objects.create(code='driver_role_change', name='Водитель самосвала')
        admin_employee = Employee.objects.create(full_name='Администратор MVP', status=Employee.Status.ACTIVE)
        employee = Employee.objects.create(full_name='Сотрудник для смены роли', status=Employee.Status.ACTIVE)
        admin_access = EmployeeAccess.objects.create(
            employee=admin_employee,
            role=admin_role,
            access_code='100000',
            status=EmployeeAccess.Status.ACTIVATED,
            is_active=True,
        )
        activated_at = timezone.now() - timedelta(days=10)
        last_login_at = timezone.now() - timedelta(hours=2)
        employee_access = EmployeeAccess.objects.create(
            employee=employee,
            role=manager_role,
            access_code='654321',
            status=EmployeeAccess.Status.ACTIVATED,
            activated_at=activated_at,
            last_login_at=last_login_at,
            is_active=True,
        )
        session = self.client.session
        session['employee_access_id'] = admin_access.id
        session.save()

        lock_order = []
        employee_select_for_update = Employee.objects.select_for_update
        access_select_for_update = EmployeeAccess.objects.select_for_update

        def lock_employee(*args, **kwargs):
            lock_order.append('employee')
            return employee_select_for_update(*args, **kwargs)

        def lock_access(*args, **kwargs):
            lock_order.append('access')
            return access_select_for_update(*args, **kwargs)

        with (
            patch.object(Employee.objects, 'select_for_update', side_effect=lock_employee),
            patch.object(EmployeeAccess.objects, 'select_for_update', side_effect=lock_access),
        ):
            response = self.client.post(
                reverse('system_admin_change_access_role', args=[employee_access.id]),
                {'role': driver_role.id},
                follow=True,
                HTTP_HOST='localhost',
            )
        employee_access.refresh_from_db()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(employee_access.role, driver_role)
        self.assertEqual(employee_access.access_code, '654321')
        self.assertEqual(employee_access.status, EmployeeAccess.Status.ACTIVATED)
        self.assertEqual(employee_access.activated_at, activated_at)
        # T-021: смена прав отзывает прежний вход, поэтому поколение сессии
        # (last_login_at) осознанно сдвигается вперёд, а не сохраняется.
        self.assertIsNotNone(employee_access.last_login_at)
        self.assertGreater(employee_access.last_login_at, last_login_at)
        self.assertTrue(employee_access.is_active)
        self.assertEqual(lock_order[:2], ['employee', 'access'])
        self.assertEqual(EmployeeAccess.objects.filter(employee=employee).count(), 1)
        self.assertContains(response, f'<option value="{driver_role.id}" selected>', html=False)
        self.assertTrue(
            AdminActionLog.objects.filter(
                action='Изменена роль доступа сотрудника',
                old_value=manager_role.name,
                new_value=driver_role.name,
            ).exists()
        )

    def test_employee_card_has_separate_role_change_and_pin_reset_actions(self):
        admin_role = Role.objects.create(code='admin', name='Администратор')
        manager_role = Role.objects.create(code='manager_role_ui', name='Руководство')
        admin_employee = Employee.objects.create(full_name='Администратор MVP', status=Employee.Status.ACTIVE)
        employee = Employee.objects.create(full_name='Сотрудник с ролью', status=Employee.Status.ACTIVE)
        admin_access = EmployeeAccess.objects.create(
            employee=admin_employee,
            role=admin_role,
            access_code='100000',
            status=EmployeeAccess.Status.ACTIVATED,
            is_active=True,
        )
        employee_access = EmployeeAccess.objects.create(
            employee=employee,
            role=manager_role,
            access_code='654321',
            status=EmployeeAccess.Status.ACTIVATED,
            is_active=True,
        )
        session = self.client.session
        session['employee_access_id'] = admin_access.id
        session.save()

        response = self.client.get(
            reverse('system_admin_employee_detail', args=[employee.id]),
            HTTP_HOST='localhost',
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse('system_admin_change_access_role', args=[employee_access.id]))
        self.assertContains(response, 'Сохранить роль')
        self.assertContains(response, 'PIN, пароль и статус активации останутся прежними.')
        self.assertContains(response, 'Сбросить PIN')
        self.assertContains(response, f'name="role" value="{manager_role.id}"', html=False)

    def test_role_change_clears_incompatible_permanent_equipment_assignment(self):
        admin_role = Role.objects.create(code='admin', name='Администратор')
        driver_role = self.role
        manager_role = Role.objects.create(code='manager_role_assignment', name='Руководство')
        admin_employee = Employee.objects.create(full_name='Администратор MVP', status=Employee.Status.ACTIVE)
        employee = Employee.objects.create(full_name='Водитель со старым назначением', status=Employee.Status.ACTIVE)
        admin_access = EmployeeAccess.objects.create(
            employee=admin_employee,
            role=admin_role,
            access_code='100000',
            status=EmployeeAccess.Status.ACTIVATED,
            is_active=True,
        )
        employee_access = EmployeeAccess.objects.create(
            employee=employee,
            role=driver_role,
            access_code='654321',
            status=EmployeeAccess.Status.ACTIVATED,
            is_active=True,
        )
        truck_type = EquipmentType.objects.create(name='Самосвал')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        assignment = EquipmentAssignment.objects.create(
            employee=employee,
            role=driver_role,
            equipment=truck,
            shift_type='day',
            assigned_by=admin_employee,
            status=AssignmentStatus.ACCEPTED,
            accepted_at=timezone.now(),
        )
        session = self.client.session
        session['employee_access_id'] = admin_access.id
        session.save()

        response = self.client.post(
            reverse('system_admin_change_access_role', args=[employee_access.id]),
            {'role': manager_role.id},
            follow=True,
            HTTP_HOST='localhost',
        )
        assignment.refresh_from_db()

        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(assignment.ended_at)
        self.assertEqual(assignment.ended_by, admin_employee)
        employee_access.refresh_from_db()
        self.assertEqual(employee_access.role, manager_role)

    def test_role_change_is_blocked_while_employee_shift_is_open(self):
        admin_role = Role.objects.create(code='admin', name='Администратор')
        manager_role = Role.objects.create(code='manager_role_open_shift', name='Руководство')
        driver_role = Role.objects.create(code='driver_role_open_shift', name='Водитель самосвала')
        admin_employee = Employee.objects.create(full_name='Администратор MVP', status=Employee.Status.ACTIVE)
        employee = Employee.objects.create(full_name='Сотрудник в открытой смене', status=Employee.Status.ACTIVE)
        admin_access = EmployeeAccess.objects.create(
            employee=admin_employee,
            role=admin_role,
            access_code='100000',
            status=EmployeeAccess.Status.ACTIVATED,
            is_active=True,
        )
        employee_access = EmployeeAccess.objects.create(
            employee=employee,
            role=manager_role,
            access_code='654321',
            status=EmployeeAccess.Status.ACTIVATED,
            is_active=True,
        )
        EmployeeShift.objects.create(
            employee=employee,
            shift_type='day',
            opened_at=timezone.now(),
            opened_by=employee,
        )
        session = self.client.session
        session['employee_access_id'] = admin_access.id
        session.save()

        response = self.client.post(
            reverse('system_admin_change_access_role', args=[employee_access.id]),
            {'role': driver_role.id},
            follow=True,
            HTTP_HOST='localhost',
        )
        employee_access.refresh_from_db()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(employee_access.role, manager_role)
        self.assertEqual(employee_access.access_code, '654321')
        self.assertFalse(AdminActionLog.objects.filter(action='Изменена роль доступа сотрудника').exists())

    def test_role_change_does_not_create_duplicate_employee_role_access(self):
        admin_role = Role.objects.create(code='admin', name='Администратор')
        manager_role = Role.objects.create(code='manager_role_duplicate', name='Руководство')
        driver_role = Role.objects.create(code='driver_role_duplicate', name='Водитель самосвала')
        admin_employee = Employee.objects.create(full_name='Администратор MVP', status=Employee.Status.ACTIVE)
        employee = Employee.objects.create(full_name='Сотрудник с двумя доступами', status=Employee.Status.ACTIVE)
        admin_access = EmployeeAccess.objects.create(
            employee=admin_employee,
            role=admin_role,
            access_code='100000',
            status=EmployeeAccess.Status.ACTIVATED,
            is_active=True,
        )
        manager_access = EmployeeAccess.objects.create(
            employee=employee,
            role=manager_role,
            access_code='654321',
            status=EmployeeAccess.Status.ACTIVATED,
            is_active=True,
        )
        EmployeeAccess.objects.create(
            employee=employee,
            role=driver_role,
            access_code='123456',
            status=EmployeeAccess.Status.DEACTIVATED,
            is_active=False,
        )
        session = self.client.session
        session['employee_access_id'] = admin_access.id
        session.save()

        response = self.client.post(
            reverse('system_admin_change_access_role', args=[manager_access.id]),
            {'role': driver_role.id},
            follow=True,
            HTTP_HOST='localhost',
        )
        manager_access.refresh_from_db()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(manager_access.role, manager_role)
        self.assertEqual(manager_access.access_code, '654321')
        self.assertEqual(EmployeeAccess.objects.filter(employee=employee).count(), 2)

    def test_admin_cannot_change_own_access_role(self):
        admin_role = Role.objects.create(code='admin', name='Администратор')
        manager_role = Role.objects.create(code='manager_role_self_change', name='Руководство')
        admin_employee = Employee.objects.create(full_name='Администратор MVP', status=Employee.Status.ACTIVE)
        admin_access = EmployeeAccess.objects.create(
            employee=admin_employee,
            role=admin_role,
            access_code='100000',
            status=EmployeeAccess.Status.ACTIVATED,
            is_active=True,
        )
        session = self.client.session
        session['employee_access_id'] = admin_access.id
        session.save()

        response = self.client.post(
            reverse('system_admin_change_access_role', args=[admin_access.id]),
            {'role': manager_role.id},
            follow=True,
            HTTP_HOST='localhost',
        )
        admin_access.refresh_from_db()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(admin_access.role, admin_role)
        self.assertEqual(admin_access.access_code, '100000')
        self.assertTrue(admin_access.is_active)

    def test_admin_employee_card_with_photo_has_remove_confirmation_and_modal(self):
        with TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                admin_role = Role.objects.create(code='admin', name='Admin')
                admin_employee = Employee.objects.create(full_name='Admin MVP', status=Employee.Status.ACTIVE)
                employee = Employee.objects.create(full_name='Employee With Photo', status=Employee.Status.ACTIVE)
                employee.photo.save('employee_photos/current.jpg', ContentFile(b'photo'), save=True)
                EmployeeAccess.objects.create(
                    employee=admin_employee,
                    role=admin_role,
                    access_code='1000',
                    status=EmployeeAccess.Status.ACTIVATED,
                    is_active=True,
                )

                self.client.post('/', {'access_code': '1000'}, follow=True, HTTP_HOST='localhost')
                response = self.client.get(f'/system-admin/employees/{employee.id}/', HTTP_HOST='localhost')

                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'employee-card-photo-action is-add')
                self.assertContains(response, 'employee-card-photo-action is-remove')
                self.assertContains(response, 'data-confirm="Удалить фото сотрудника?"')
                self.assertContains(response, 'app-confirm-modal')
                self.assertContains(response, 'data-confirm-accept')
                self.assertContains(response, 'data-confirm-cancel')
                self.assertNotContains(response, 'onclick="return window.confirm')
                self.assertContains(response, 'employee-card-photo-modal')

    def test_employee_photo_rejects_non_image_file(self):
        employee = Employee.objects.create(full_name='Employee Photo Validation')
        upload = SimpleUploadedFile('note.txt', b'not-image', content_type='text/plain')

        form = AdminEmployeeEditForm(
            data={'full_name': employee.full_name, 'status': Employee.Status.ACTIVE},
            files={'photo': upload},
            instance=employee,
        )

        self.assertFalse(form.is_valid())
        self.assertIn('photo', form.errors)

    def test_employee_photo_upload_is_converted_to_jpeg(self):
        employee = Employee.objects.create(full_name='Employee Photo Compression')
        image_buffer = BytesIO()
        image = Image.new('RGB', (900, 700), color=(40, 180, 150))
        image.save(image_buffer, format='PNG')
        upload = SimpleUploadedFile('photo.png', image_buffer.getvalue(), content_type='image/png')

        form = AdminEmployeeEditForm(
            data={'full_name': employee.full_name, 'status': Employee.Status.ACTIVE},
            files={'photo': upload},
            instance=employee,
        )

        self.assertTrue(form.is_valid(), form.errors)
        photo = form.cleaned_data['photo']
        self.assertTrue(photo.name.endswith('.jpg'))
        self.assertLessEqual(photo.size, 5 * 1024 * 1024)

    def test_admin_can_replace_existing_employee_photo(self):
        with TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                admin_role = Role.objects.create(code='admin', name='Admin')
                admin_employee = Employee.objects.create(full_name='Admin MVP', status=Employee.Status.ACTIVE)
                employee = Employee.objects.create(full_name='Employee Replace Photo', status=Employee.Status.ACTIVE)
                employee.photo.save('employee_photos/old.jpg', ContentFile(b'old-photo'), save=True)
                old_photo_name = employee.photo.name
                EmployeeAccess.objects.create(
                    employee=admin_employee,
                    role=admin_role,
                    access_code='1000',
                    status=EmployeeAccess.Status.ACTIVATED,
                    is_active=True,
                )
                image_buffer = BytesIO()
                Image.new('RGB', (700, 700), color=(120, 80, 40)).save(image_buffer, format='PNG')
                upload = SimpleUploadedFile('new-photo.png', image_buffer.getvalue(), content_type='image/png')

                self.client.post('/', {'access_code': '1000'}, follow=True, HTTP_HOST='localhost')
                response = self.client.post(
                    f'/system-admin/employees/{employee.id}/',
                    {'full_name': employee.full_name, 'status': Employee.Status.ACTIVE, 'photo': upload},
                    follow=True,
                    HTTP_HOST='localhost',
                )
                employee.refresh_from_db()

                self.assertEqual(response.status_code, 200)
                self.assertNotEqual(employee.photo.name, old_photo_name)
                self.assertTrue(employee.photo.name.endswith('.jpg'))
                self.assertFalse(employee.photo.storage.exists(old_photo_name))
                self.assertTrue(employee.photo.storage.exists(employee.photo.name))

    def test_admin_can_remove_existing_employee_photo(self):
        with TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                admin_role = Role.objects.create(code='admin', name='Admin')
                admin_employee = Employee.objects.create(full_name='Admin MVP', status=Employee.Status.ACTIVE)
                employee = Employee.objects.create(full_name='Employee Remove Photo', status=Employee.Status.ACTIVE)
                employee.photo.save('employee_photos/remove.jpg', ContentFile(b'old-photo'), save=True)
                old_photo_name = employee.photo.name
                EmployeeAccess.objects.create(
                    employee=admin_employee,
                    role=admin_role,
                    access_code='1000',
                    status=EmployeeAccess.Status.ACTIVATED,
                    is_active=True,
                )

                self.client.post('/', {'access_code': '1000'}, follow=True, HTTP_HOST='localhost')
                response = self.client.post(
                    f'/system-admin/employees/{employee.id}/',
                    {'remove_photo': '1'},
                    follow=True,
                    HTTP_HOST='localhost',
                )
                employee.refresh_from_db()

                self.assertEqual(response.status_code, 200)
                self.assertFalse(employee.photo)
                self.assertFalse(employee.photo.storage.exists(old_photo_name))
                self.assertTrue(
                    AdminActionLog.objects.filter(
                        object_repr=str(employee),
                        action='Удалено фото сотрудника',
                    ).exists()
                )

    def test_admin_opens_references_registry(self):
        admin_role = Role.objects.create(code='admin', name='Администратор')
        admin_employee = Employee.objects.create(full_name='Администратор MVP', status=Employee.Status.ACTIVE)
        EmployeeAccess.objects.create(
            employee=admin_employee,
            role=admin_role,
            access_code='1000',
            status=EmployeeAccess.Status.ACTIVATED,
        )
        EquipmentType.objects.create(name='Самосвал')
        RockType.objects.create(name='Скальная порода', density='2.6000', loosening_factor='1.5000')
        DumpPoint.objects.create(name='ККД')

        self.client.post('/', {'access_code': '1000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.get('/system-admin/references/', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Справочники админки')
        self.assertContains(response, 'Виды техники')
        self.assertContains(response, 'Модели техники')
        self.assertContains(response, 'Породы')
        self.assertContains(response, 'Точки разгрузки')
        self.assertContains(response, 'Ежесменные планы техники')
        self.assertContains(response, 'Приз за 100% плана')
        self.assertContains(response, 'Сменные планы (история)')
        self.assertContains(response, 'Планы техники (история)')
        self.assertContains(response, '/admin/references/equipmenttype/')
        self.assertContains(response, '/system-admin/references/equipment-models/')
        self.assertContains(response, '/system-admin/references/equipment/')
        self.assertContains(response, '/system-admin/references/equipment-plan-groups/')
        self.assertContains(response, '/system-admin/references/achievement-prizes/')
        self.assertContains(response, '/system-admin/references/shift-plans/')
        self.assertContains(response, '/system-admin/references/equipment-shift-plans/')

        from references.models import LoadingPoint

        self.assertContains(response, '/system-admin/references/loading-points/')
        path = '/system-admin/references/loading-points/'
        response = self.client.post(path, {'name': 'Буфер № 2', 'is_active': 'on'}, HTTP_HOST='localhost')
        self.assertEqual(response.status_code, 302)
        point = LoadingPoint.objects.get(name='Буфер № 2')
        self.client.post(path, {'record_id': point.pk, 'name': 'Буфер Восточный', 'is_active': 'on'}, HTTP_HOST='localhost')
        point.refresh_from_db()
        self.assertEqual(point.name, 'Буфер Восточный')

        detail_response = self.client.get('/system-admin/references/equipment/', HTTP_HOST='localhost')

        self.assertEqual(detail_response.status_code, 200)
        self.assertContains(detail_response, 'reference-detail-page')
        self.assertContains(detail_response, '/admin/references/equipment/')

    def test_admin_adds_contractor_excavator_model_and_equipment(self):
        admin_role = Role.objects.create(code='admin', name='Администратор')
        admin_employee = Employee.objects.create(full_name='Администратор MVP', status=Employee.Status.ACTIVE)
        EmployeeAccess.objects.create(
            employee=admin_employee,
            role=admin_role,
            access_code='1000',
            status=EmployeeAccess.Status.ACTIVATED,
        )
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck_type = EquipmentType.objects.create(name='Самосвал')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='40')
        contractor = ContractorOrganization.objects.create(
            name='ООО «Подрядный экскаватор»',
            short_name='Подрядный экскаватор',
        )

        self.client.post('/', {'access_code': '1000'}, follow=True, HTTP_HOST='localhost')
        model_page = self.client.get('/system-admin/references/equipment-models/', HTTP_HOST='localhost')
        equipment_page = self.client.get('/system-admin/references/equipment/', HTTP_HOST='localhost')

        self.assertContains(model_page, 'Модели техники')
        self.assertContains(model_page, 'фактический объем ковша')
        self.assertContains(equipment_page, 'Снимите флажок, если техника принадлежит подрядчику.')

        model_response = self.client.post(
            '/system-admin/references/equipment-models/',
            {
                'action': 'save',
                'equipment_type': str(excavator_type.id),
                'name': 'Komatsu',
                'body_volume_m3': '4.50',
                'payload_tons': '',
                'fuel_capacity_limit_l': '',
                'is_active': 'on',
            },
            HTTP_HOST='localhost',
        )
        equipment_model = EquipmentModel.objects.get(name='Komatsu')

        equipment_url = '/system-admin/references/equipment/'
        equipment_data = {
            'action': 'save',
            'equipment_type': str(excavator_type.id),
            'model': str(equipment_model.id),
            'garage_number': '40',
            'vin': '',
            'contractor_organization': str(contractor.id),
            'is_active': 'on',
        }
        equipment_response = self.client.post(
            equipment_url,
            equipment_data,
            HTTP_HOST='localhost',
        )
        self.assertEqual(equipment_response.status_code, 302)
        equipment = Equipment.objects.get(equipment_type=excavator_type, garage_number='40')

        self.assertEqual(model_response.status_code, 302)
        self.assertEqual(equipment_model.body_volume_m3, Decimal('4.50'))
        self.assertEqual(equipment.model, equipment_model)
        self.assertFalse(equipment.is_own)
        self.assertEqual(equipment.contractor_organization, contractor)

        edit_response = self.client.post(
            equipment_url,
            {**equipment_data, 'record_id': str(equipment.pk), 'vin': 'KOMATSU-40'},
            HTTP_HOST='localhost',
        )
        self.assertEqual(edit_response.status_code, 302)
        equipment.refresh_from_db()
        self.assertEqual(equipment.vin, 'KOMATSU-40')

        other_model = EquipmentModel.objects.create(equipment_type=excavator_type, name='SANY')
        for duplicate_type, duplicate_model in ((truck_type, ''), (excavator_type, str(other_model.pk))):
            with self.subTest(equipment_type=duplicate_type.name):
                duplicate_response = self.client.post(
                    equipment_url,
                    {
                        **equipment_data,
                        'equipment_type': str(duplicate_type.pk),
                        'model': duplicate_model,
                        'is_own': 'on',
                        'contractor_organization': '',
                    },
                    HTTP_HOST='localhost',
                )
                self.assertContains(
                    duplicate_response,
                    'Техника этого вида с таким гаражным номером уже существует.',
                )

        self.assertSetEqual(
            set(Equipment.objects.filter(garage_number='40').values_list('pk', flat=True)),
            {truck.pk, equipment.pk},
        )

    def test_admin_saves_active_achievement_prize_image_from_reference_screen(self):
        admin_role = Role.objects.create(code='admin', name='Администратор')
        admin_employee = Employee.objects.create(full_name='Администратор MVP', status=Employee.Status.ACTIVE)
        EmployeeAccess.objects.create(
            employee=admin_employee,
            role=admin_role,
            access_code='1000',
            status=EmployeeAccess.Status.ACTIVATED,
        )
        self.client.post('/', {'access_code': '1000'}, follow=True, HTTP_HOST='localhost')

        with TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            page = self.client.get('/system-admin/references/achievement-prizes/', HTTP_HOST='localhost')
            self.assertContains(page, 'Приз за 100% плана')
            self.assertContains(page, 'Призовая картинка')
            image_bytes = BytesIO()
            Image.new('RGB', (8, 8), color='green').save(image_bytes, format='PNG')
            image_bytes.seek(0)

            response = self.client.post(
                '/system-admin/references/achievement-prizes/',
                {
                    'title': 'План выполнен',
                    'image': SimpleUploadedFile('prize.png', image_bytes.read(), content_type='image/png'),
                    'is_active': 'on',
                },
                HTTP_HOST='localhost',
            )

            self.assertEqual(response.status_code, 302)
            prize = AchievementPrize.objects.get(title='План выполнен')
            self.assertTrue(prize.is_active)
            self.assertTrue(prize.image.name.startswith('achievement_prizes/'))

    def test_admin_saves_shift_plans_from_reference_screen(self):
        admin_role = Role.objects.create(code='admin', name='Администратор')
        admin_employee = Employee.objects.create(full_name='Администратор MVP', status=Employee.Status.ACTIVE)
        EmployeeAccess.objects.create(
            employee=admin_employee,
            role=admin_role,
            access_code='1000',
            status=EmployeeAccess.Status.ACTIVATED,
        )
        equipment_type = EquipmentType.objects.create(name='Самосвал')
        equipment = Equipment.objects.create(equipment_type=equipment_type, garage_number='25', is_active=True)

        self.client.post('/', {'access_code': '1000'}, follow=True, HTTP_HOST='localhost')
        group_plan_page = self.client.get('/system-admin/references/equipment-plan-groups/', HTTP_HOST='localhost')
        self.assertContains(group_plan_page, 'Ежесменные планы техники')
        self.assertContains(group_plan_page, 'Группа техники')
        self.assertContains(group_plan_page, 'Тип расчета')
        self.assertContains(group_plan_page, 'Значение плана')
        self.assertContains(group_plan_page, 'Техника в группе')
        self.assertContains(group_plan_page, 'Дата начала действия')
        self.assertNotContains(group_plan_page, 'Расчетная смена')

        group_plan_response = self.client.post(
            '/system-admin/references/equipment-plan-groups/',
            {
                'name': 'Самосвалы БелАЗ админ',
                'code': 'belaz-admin-test',
                'calculation_mode': PlanCalculationMode.TRIPS,
                'plan_value': '18.00',
                'equipment': [str(equipment.id)],
                'is_active': 'on',
                'active_from': timezone.localdate().isoformat(),
                'comment': 'Ежесменный план без даты и day/night',
            },
            HTTP_HOST='localhost',
        )
        group_plan = EquipmentPlanGroup.objects.get(code='belaz-admin-test')

        self.assertEqual(group_plan_response.status_code, 302)
        self.assertEqual(group_plan.calculation_mode, PlanCalculationMode.TRIPS)
        self.assertEqual(group_plan.plan_value, Decimal('18.00'))
        self.assertEqual(group_plan.updated_by, admin_employee)
        self.assertEqual(list(group_plan.equipment.all()), [equipment])

        shift_plan_page = self.client.get('/system-admin/references/shift-plans/', HTTP_HOST='localhost')
        self.assertContains(shift_plan_page, 'Тип плана')
        self.assertContains(shift_plan_page, 'План объема, м3')
        self.assertNotContains(shift_plan_page, 'Дата смены')
        self.assertNotContains(shift_plan_page, 'План тоннажа')
        self.assertNotContains(shift_plan_page, 'План рейсов')

        shift_plan_response = self.client.post(
            '/system-admin/references/shift-plans/',
            {
                'plan_scope': 'day_shift',
                'name': 'План дневной смены',
                'plan_volume_m3': '2500.00',
                'is_active': 'on',
                'comment': 'Ручной план администратора',
            },
            HTTP_HOST='localhost',
        )
        shift_plan = ShiftPlan.objects.get(name='План дневной смены')

        self.assertEqual(shift_plan_response.status_code, 302)
        self.assertEqual(shift_plan.plan_scope, 'day_shift')
        self.assertEqual(shift_plan.plan_volume_m3, Decimal('2500.00'))
        self.assertIsNone(shift_plan.plan_trips)
        self.assertIsNone(shift_plan.plan_tonnage)

        equipment_plan_response = self.client.post(
            '/system-admin/references/equipment-shift-plans/',
            {
                'shift_plan': str(shift_plan.id),
                'equipment': str(equipment.id),
                'employee': '',
                'plan_trips': '20',
                'plan_volume_m3': '500.00',
                'calculation_mode': 'trips',
                'is_active': 'on',
                'comment': 'План самосвала',
            },
            HTTP_HOST='localhost',
        )
        equipment_plan = EquipmentShiftPlan.objects.get(shift_plan=shift_plan, equipment=equipment)

        self.assertEqual(equipment_plan_response.status_code, 302)
        self.assertEqual(equipment_plan.plan_trips, 20)
        self.assertIsNone(equipment_plan.plan_tonnage)
        self.assertEqual(equipment_plan.calculation_mode, 'trips')

    def test_admin_plan_group_editor_uses_checkboxes_and_validates_equipment(self):
        admin_role = Role.objects.create(code='admin', name='Администратор')
        admin_employee = Employee.objects.create(full_name='Администратор MVP', status=Employee.Status.ACTIVE)
        EmployeeAccess.objects.create(
            employee=admin_employee,
            role=admin_role,
            access_code='1000',
            status=EmployeeAccess.Status.ACTIVATED,
        )
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        belaz_model = EquipmentModel.objects.create(equipment_type=truck_type, name='БелАЗ 7513D')
        truck = Equipment.objects.create(equipment_type=truck_type, model=belaz_model, garage_number='25', is_active=True)
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='2', is_active=True)
        group = EquipmentPlanGroup.objects.get(code='excavators_3000')
        group.plan_value = '3000.00'
        group.is_active = True
        group.save(update_fields=['plan_value', 'is_active'])

        self.client.post('/', {'access_code': '1000'}, follow=True, HTTP_HOST='localhost')
        page = self.client.get(
            f'/system-admin/references/equipment-plan-groups/?edit={group.id}',
            HTTP_HOST='localhost',
        )
        self.assertContains(page, 'reference-checkbox-panel')
        self.assertContains(page, 'type="checkbox"')
        self.assertContains(page, 'Самосвал 25')
        self.assertContains(page, 'Экскаватор 2')

        bad_response = self.client.post(
            f'/system-admin/references/equipment-plan-groups/?edit={group.id}',
            {
                'record_id': str(group.id),
                'name': 'Экскаваторы 3000',
                'code': 'excavators_3000',
                'calculation_mode': PlanCalculationMode.VOLUME,
                'plan_value': '3000.00',
                'equipment': [str(truck.id)],
                'is_active': 'on',
                'active_from': timezone.localdate().isoformat(),
                'comment': '',
            },
            HTTP_HOST='localhost',
        )
        group.refresh_from_db()
        self.assertEqual(bad_response.status_code, 200)
        self.assertContains(bad_response, 'нельзя сохранить')
        self.assertEqual(group.equipment.count(), 0)

        good_response = self.client.post(
            f'/system-admin/references/equipment-plan-groups/?edit={group.id}',
            {
                'record_id': str(group.id),
                'name': 'Экскаваторы 3000',
                'code': 'excavators_3000',
                'calculation_mode': PlanCalculationMode.VOLUME,
                'plan_value': '3000.00',
                'equipment': [str(excavator.id)],
                'is_active': 'on',
                'active_from': timezone.localdate().isoformat(),
                'comment': '',
            },
            HTTP_HOST='localhost',
        )
        group.refresh_from_db()
        reload_response = self.client.get(
            f'/system-admin/references/equipment-plan-groups/?edit={group.id}',
            HTTP_HOST='localhost',
        )

        self.assertEqual(good_response.status_code, 302)
        self.assertEqual(list(group.equipment.all()), [excavator])
        self.assertContains(reload_response, 'Экскаватор 2')

    def test_reference_detail_save_keeps_selected_record_and_filters(self):
        admin_role = Role.objects.create(code='admin', name='Администратор')
        admin_employee = Employee.objects.create(full_name='Администратор MVP', status=Employee.Status.ACTIVE)
        EmployeeAccess.objects.create(
            employee=admin_employee,
            role=admin_role,
            access_code='1000',
            status=EmployeeAccess.Status.ACTIVATED,
        )
        equipment_type = EquipmentType.objects.create(name='Самосвал')
        equipment = Equipment.objects.create(equipment_type=equipment_type, garage_number='A-101', is_active=True)

        self.client.post('/', {'access_code': '1000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.post(
            f'/system-admin/references/equipment/?q=A&status=active&edit={equipment.id}',
            {
                'action': 'save',
                'record_id': str(equipment.id),
                'equipment_type': str(equipment_type.id),
                'model': '',
                'garage_number': 'A-102',
                'vin': '',
                'is_own': 'on',
                'is_active': 'on',
            },
            HTTP_HOST='localhost',
        )
        equipment.refresh_from_db()

        self.assertEqual(response.status_code, 302)
        self.assertEqual(equipment.garage_number, 'A-102')
        self.assertIn(f'/system-admin/references/equipment/?q=A&status=active&edit={equipment.id}', response['Location'])

    def test_admin_opens_conflicts_registry(self):
        admin_role = Role.objects.create(code='admin', name='Администратор')
        admin_employee = Employee.objects.create(full_name='Администратор MVP', status=Employee.Status.ACTIVE)
        EmployeeAccess.objects.create(
            employee=admin_employee,
            role=admin_role,
            access_code='1000',
            status=EmployeeAccess.Status.ACTIVATED,
        )
        employee = Employee.objects.create(full_name='Сотрудник с конфликтом')
        AdminConflict.objects.create(
            employee=employee,
            role=admin_role,
            conflict_type='Тестовый конфликт',
            process='Админка MVP',
            description='Проверка журнала конфликтов',
        )

        self.client.post('/', {'access_code': '1000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.get('/system-admin/conflicts/', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Конфликты админки')
        self.assertContains(response, 'Тестовый конфликт')
        self.assertContains(response, 'Сотрудник с конфликтом')
        self.assertContains(response, 'Excel')

    def test_admin_updates_conflict_status(self):
        admin_role = Role.objects.create(code='admin', name='Администратор')
        admin_employee = Employee.objects.create(full_name='Администратор MVP', status=Employee.Status.ACTIVE)
        EmployeeAccess.objects.create(
            employee=admin_employee,
            role=admin_role,
            access_code='1000',
            status=EmployeeAccess.Status.ACTIVATED,
        )
        conflict = AdminConflict.objects.create(
            employee=admin_employee,
            role=admin_role,
            conflict_type='Проверка статуса',
            process='Админка MVP',
            description='Проверка смены статуса конфликта',
        )

        self.client.post('/', {'access_code': '1000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.post(
            f'/system-admin/conflicts/{conflict.id}/in-progress/',
            follow=True,
            HTTP_HOST='localhost',
        )
        conflict.refresh_from_db()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(conflict.status, AdminConflict.Status.IN_PROGRESS)
        self.assertEqual(conflict.resolved_by, admin_employee)
        self.assertIsNotNone(conflict.resolved_at)
        self.assertTrue(AdminActionLog.objects.filter(action='Изменен статус административного конфликта').exists())

    def test_admin_opens_action_log_registry(self):
        admin_role = Role.objects.create(code='admin', name='Администратор')
        admin_employee = Employee.objects.create(full_name='Администратор MVP', status=Employee.Status.ACTIVE)
        EmployeeAccess.objects.create(
            employee=admin_employee,
            role=admin_role,
            access_code='1000',
            status=EmployeeAccess.Status.ACTIVATED,
        )
        AdminActionLog.objects.create(
            actor=admin_employee,
            action='Тестовое действие',
            object_type='Employee',
            object_repr='Тестовый объект',
            comment='Проверка журнала действий',
        )

        self.client.post('/', {'access_code': '1000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.get('/system-admin/logs/?q=Тестовое', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Журнал действий админки')
        self.assertContains(response, 'Тестовое действие')
        self.assertContains(response, 'Тестовый объект')
        self.assertContains(response, 'Excel')

    def test_admin_creates_employee_with_primary_pin_and_exports_accesses(self):
        admin_role = Role.objects.create(code='admin', name='Администратор')
        driver_role = self.role
        admin_employee = Employee.objects.create(full_name='Администратор MVP', status=Employee.Status.ACTIVE)
        EmployeeAccess.objects.create(
            employee=admin_employee,
            role=admin_role,
            access_code='1000',
            status=EmployeeAccess.Status.ACTIVATED,
        )

        self.client.post('/', {'access_code': '1000'}, follow=True, HTTP_HOST='localhost')
        create_response = self.client.post(
            '/system-admin/employees/create/',
            {
                'full_name': 'Новый водитель',
                'personnel_number': '001',
                'phone': '+79990000000',
                'status': Employee.Status.NOT_ACTIVATED,
                'comment': 'Первичная загрузка',
                'role': driver_role.id,
                'generate_access': 'on',
            },
            follow=True,
            HTTP_HOST='localhost',
        )

        employee = Employee.objects.get(full_name='Новый водитель')
        access = EmployeeAccess.objects.get(employee=employee)

        self.assertEqual(create_response.status_code, 200)
        self.assertEqual(access.role, driver_role)
        self.assertEqual(access.status, EmployeeAccess.Status.NOT_ACTIVATED)
        self.assertEqual(len(access.access_code), 6)
        self.assertTrue(access.access_code.isdigit())
        self.assertTrue(AdminActionLog.objects.filter(action='Создан сотрудник и выдан первичный пинкод').exists())
        self.assertContains(create_response, 'Сотрудник создан.')
        self.assertNotContains(create_response, f'Первичный пинкод: {access.access_code}')
        self.assertContains(create_response, 'Пин код:')

        save_response = self.client.post(
            f'/system-admin/employees/{employee.id}/',
            {
                'full_name': employee.full_name,
                'position': 'Водитель',
                'personnel_number': employee.personnel_number,
                'phone': employee.phone,
                'status': employee.status,
                'comment': 'Данные дополнены',
                'hired_at': '',
                'dismissed_at': '',
                'rotation': '',
                'residence_text': '',
                'hr_data': '',
            },
            follow=True,
            HTTP_HOST='localhost',
        )
        employee.refresh_from_db()

        self.assertEqual(save_response.status_code, 200)
        self.assertEqual(employee.comment, 'Данные дополнены')
        self.assertContains(save_response, 'Карточка сотрудника сохранена.')

        block_response = self.client.post(
            f'/system-admin/accesses/{access.id}/block/',
            {'reason': 'Проверка блокировки'},
            follow=True,
            HTTP_HOST='localhost',
        )
        access.refresh_from_db()

        self.assertEqual(block_response.status_code, 200)
        self.assertEqual(access.status, EmployeeAccess.Status.BLOCKED)
        self.assertFalse(access.is_active)

        export_response = self.client.get('/system-admin/export/accesses/', HTTP_HOST='localhost')
        self.assertEqual(export_response.status_code, 200)
        workbook = load_workbook(BytesIO(export_response.content))
        self.assertIn('Доступы', workbook.sheetnames)
        values = [cell.value for row in workbook['Доступы'].iter_rows() for cell in row]
        self.assertIn('Новый водитель', values)
        self.assertIn('Водитель самосвала', values)

    def test_employee_create_form_contains_position_shift_and_role_filtered_equipment(self):
        admin_role = Role.objects.create(code='admin', name='Администратор')
        excavator_role = Role.objects.create(code='excavator_operator', name='Машинист экскаватора')
        admin_employee = Employee.objects.create(full_name='Администратор MVP', status=Employee.Status.ACTIVE)
        EmployeeAccess.objects.create(
            employee=admin_employee,
            role=admin_role,
            access_code='1000',
            status=EmployeeAccess.Status.ACTIVATED,
        )
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10', is_active=True)
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1', is_active=True)

        self.client.post('/', {'access_code': '1000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.get('/system-admin/employees/create/', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="position"', html=False)
        self.assertContains(response, 'name="role"', html=False)
        self.assertContains(response, 'name="assignment_shift_type"', html=False)
        self.assertContains(response, 'name="assignment_equipment"', html=False)
        self.assertContains(response, f'value="{self.role.id}" data-work-role="driver"', html=False)
        self.assertContains(response, f'value="{excavator_role.id}" data-work-role="excavator_operator"', html=False)
        self.assertContains(response, f'value="{truck.id}" data-base-label="Самосвал 10" data-work-role="driver"', html=False)
        self.assertContains(response, f'value="{excavator.id}" data-base-label="Экскаватор 1" data-work-role="excavator_operator"', html=False)
        self.assertContains(response, 'employee-work-assignment-meta')
        html = response.content.decode('utf-8')
        expected_order = [
            'name="full_name"',
            'name="birth_date"',
            'name="personnel_number"',
            'name="sex"',
            'name="personnel_department"',
            'name="phone"',
            'name="personnel_position"',
            'name="employment_type"',
            'name="contractor_organization"',
            'name="contractor_access_from"',
            'name="contractor_access_until"',
            'name="base_specialization"',
            'id="employee-status-readonly"',
            'name="hired_at"',
            'name="dismissed_at"',
            'name="work_schedule"',
            'name="brigade_number"',
            'name="watch_composition"',
            'name="comment"',
            'name="role"',
            'name="assignment_shift_type"',
            'name="assignment_equipment"',
        ]
        positions = [html.index(marker) for marker in expected_order]
        self.assertEqual(positions, sorted(positions))

    def test_admin_creates_employee_with_work_shift_and_equipment_assignment(self):
        admin_role = Role.objects.create(code='admin', name='Администратор')
        admin_employee = Employee.objects.create(full_name='Администратор MVP', status=Employee.Status.ACTIVE)
        EmployeeAccess.objects.create(
            employee=admin_employee,
            role=admin_role,
            access_code='1000',
            status=EmployeeAccess.Status.ACTIVATED,
        )
        truck_type = EquipmentType.objects.create(name='Самосвал')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10', is_active=True)

        self.client.post('/', {'access_code': '1000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.post(
            '/system-admin/employees/create/',
            {
                'full_name': 'Водитель с назначением',
                'position': 'Водитель автомобиля',
                'phone': '+79990000001',
                'status': Employee.Status.NOT_ACTIVATED,
                'role': self.role.id,
                'assignment_shift_type': WorkShiftType.SHIFT_1,
                'assignment_equipment': truck.id,
            },
            follow=True,
            HTTP_HOST='localhost',
        )
        employee = Employee.objects.get(full_name='Водитель с назначением')
        access = EmployeeAccess.objects.get(employee=employee)
        assignment = EquipmentAssignment.objects.get(employee=employee, ended_at__isnull=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(employee.position, 'Водитель автомобиля')
        self.assertEqual(access.role, self.role)
        self.assertEqual(access.access_code, '')
        self.assertEqual(access.status, EmployeeAccess.Status.NOT_ACTIVATED)
        self.assertIsNone(access.primary_code_issued_at)
        self.assertEqual(assignment.role, self.role)
        self.assertEqual(assignment.shift_type, WorkShiftType.SHIFT_1)
        self.assertEqual(assignment.equipment, truck)
        self.assertEqual(assignment.status, AssignmentStatus.ACCEPTED)
        self.assertContains(response, 'Смена 1')
        self.assertContains(response, 'Самосвал 10')

    def test_employee_creation_rolls_back_when_equipment_becomes_occupied(self):
        admin_role = Role.objects.create(code='admin', name='Администратор')
        admin_employee = Employee.objects.create(full_name='Администратор MVP', status=Employee.Status.ACTIVE)
        occupied_employee = Employee.objects.create(full_name='Занявший технику', status=Employee.Status.ACTIVE)
        EmployeeAccess.objects.create(
            employee=admin_employee,
            role=admin_role,
            access_code='1000',
            status=EmployeeAccess.Status.ACTIVATED,
        )
        EmployeeAccess.objects.create(
            employee=occupied_employee,
            role=self.role,
            access_code='2000',
            status=EmployeeAccess.Status.ACTIVATED,
        )
        truck_type = EquipmentType.objects.create(name='Самосвал')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10', is_active=True)
        EquipmentAssignment.objects.create(
            employee=occupied_employee,
            role=self.role,
            equipment=truck,
            shift_type=WorkShiftType.SHIFT_1,
            assigned_by=admin_employee,
            status=AssignmentStatus.ACCEPTED,
            accepted_at=timezone.now(),
        )

        self.client.post('/', {'access_code': '1000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.post(
            '/system-admin/employees/create/',
            {
                'full_name': 'Конфликтующий водитель',
                'position': 'Водитель автомобиля',
                'phone': '+79990000002',
                'status': Employee.Status.NOT_ACTIVATED,
                'role': self.role.id,
                'assignment_shift_type': WorkShiftType.SHIFT_1,
                'assignment_equipment': truck.id,
                'generate_access': 'on',
            },
            HTTP_HOST='localhost',
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Employee.objects.filter(full_name='Конфликтующий водитель').exists())
        self.assertContains(response, 'Эта техника уже назначена другому сотруднику в выбранной смене.')
        self.assertContains(response, 'data-busy-day="Занявший технику"', html=False)

    def test_primary_pin_requires_activation_and_becomes_invalid(self):
        driver_role = self.role
        employee = Employee.objects.create(full_name='Водитель с первичным пинкодом', phone='+79000001111')
        access = EmployeeAccess.objects.create(
            employee=employee,
            role=driver_role,
            access_code='246824',
            status=EmployeeAccess.Status.NOT_ACTIVATED,
            primary_code_issued_at=timezone.now(),
        )

        login_response = self.client.post(
            '/',
            {'phone': '+79000001111', 'access_code': '246824'},
            follow=True,
            HTTP_HOST='localhost',
        )
        self.assertRedirects(login_response, '/activate-access/', target_status_code=200)
        self.assertContains(login_response, 'Это вы?')
        self.assertContains(
            login_response,
            'придумайте пинкод, с ним будете заходить дальше',
        )
        self.assertContains(login_response, '+7 ••• •••-11-11')
        self.assertNotContains(login_response, 'name="phone"')
        self.assertContains(login_response, 'name="new_access_code"')
        self.assertContains(login_response, 'maxlength="6"', count=2)

        activation_response = self.client.post(
            '/activate-access/',
            {'new_access_code': '864286', 'confirm_access_code': '864286'},
            follow=True,
            HTTP_HOST='localhost',
        )
        access.refresh_from_db()
        employee.refresh_from_db()

        self.assertEqual(activation_response.status_code, 200)
        self.assertEqual(access.access_code, '864286')
        self.assertEqual(access.status, EmployeeAccess.Status.ACTIVATED)
        self.assertEqual(employee.status, Employee.Status.ACTIVE)
        self.assertIsNone(EmployeeAccess.objects.filter(access_code='246824').first())

        self.client.get('/logout/', follow=True, HTTP_HOST='localhost')
        old_code_response = self.client.post('/', {'access_code': '246824'}, follow=True, HTTP_HOST='localhost')
        self.assertContains(old_code_response, 'Телефон или пинкод указаны неверно.')

        new_code_response = self.client.post(
            '/',
            {'phone': '+79000001111', 'access_code': access.access_code},
            follow=True,
            HTTP_HOST='localhost',
        )
        self.assertEqual(new_code_response.status_code, 200)
        self.assertEqual(self.client.session.get('employee_access_id'), access.id)

    def test_activation_allows_same_pin_for_different_phone_numbers(self):
        driver_role = self.role
        first_employee = Employee.objects.create(full_name='Водитель с постоянным пинкодом', phone='+79000001111')
        EmployeeAccess.objects.create(
            employee=first_employee,
            role=driver_role,
            access_code='864286',
            status=EmployeeAccess.Status.ACTIVATED,
            is_active=True,
        )
        second_employee = Employee.objects.create(full_name='Водитель с первичным пинкодом', phone='+79000002222')
        EmployeeAccess.objects.create(
            employee=second_employee,
            role=driver_role,
            access_code='246824',
            status=EmployeeAccess.Status.NOT_ACTIVATED,
            primary_code_issued_at=timezone.now(),
            is_active=True,
        )

        self.client.post('/', {'phone': '+79000002222', 'access_code': '246824'}, follow=True, HTTP_HOST='localhost')
        response = self.client.post(
            '/activate-access/',
            {'new_access_code': '864286', 'confirm_access_code': '864286'},
            follow=True,
            HTTP_HOST='localhost',
        )
        second_access = EmployeeAccess.objects.get(employee=second_employee)

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'Этот пинкод нельзя использовать')
        self.assertNotContains(response, 'Такой пинкод уже используется')
        self.assertEqual(second_access.access_code, '864286')
        self.assertEqual(second_access.status, EmployeeAccess.Status.ACTIVATED)

    def test_activation_rejects_temporary_and_weak_pin(self):
        employee = Employee.objects.create(full_name='Водитель с временным PIN', phone='+79000003333')
        access = EmployeeAccess.objects.create(
            employee=employee,
            role=self.role,
            access_code='246824',
            status=EmployeeAccess.Status.NOT_ACTIVATED,
            primary_code_issued_at=timezone.now(),
        )

        self.client.post('/', {'phone': '+79000003333', 'access_code': '246824'}, HTTP_HOST='localhost')

        same_pin_response = self.client.post(
            '/activate-access/',
            {'new_access_code': '246824', 'confirm_access_code': '246824'},
            HTTP_HOST='localhost',
        )
        self.assertEqual(same_pin_response.status_code, 200)
        self.assertContains(same_pin_response, 'Новый PIN не должен совпадать с временным.')

        weak_pin_response = self.client.post(
            '/activate-access/',
            {'new_access_code': '111111', 'confirm_access_code': '111111'},
            HTTP_HOST='localhost',
        )
        self.assertEqual(weak_pin_response.status_code, 200)
        self.assertContains(weak_pin_response, 'Этот PIN слишком простой.')

        access.refresh_from_db()
        self.assertEqual(access.access_code, '246824')
        self.assertEqual(access.status, EmployeeAccess.Status.NOT_ACTIVATED)

    def test_activation_rejects_invalid_pin_length_and_mismatch(self):
        employee = Employee.objects.create(full_name='Водитель с ошибкой PIN', phone='+79000004444')
        access = EmployeeAccess.objects.create(
            employee=employee,
            role=self.role,
            access_code='246824',
            status=EmployeeAccess.Status.NOT_ACTIVATED,
            primary_code_issued_at=timezone.now(),
        )

        self.client.post('/', {'phone': '+79000004444', 'access_code': '246824'}, HTTP_HOST='localhost')
        invalid_response = self.client.post(
            '/activate-access/',
            {'new_access_code': '8642867', 'confirm_access_code': '864286'},
            HTTP_HOST='localhost',
        )
        self.assertEqual(invalid_response.status_code, 200)
        self.assertContains(invalid_response, 'Убедитесь, что это значение содержит не более 6 символов')

        mismatch_response = self.client.post(
            '/activate-access/',
            {'new_access_code': '864286', 'confirm_access_code': '864287'},
            HTTP_HOST='localhost',
        )
        self.assertEqual(mismatch_response.status_code, 200)
        self.assertContains(mismatch_response, 'PIN-коды не совпадают.')

        access.refresh_from_db()
        self.assertEqual(access.status, EmployeeAccess.Status.NOT_ACTIVATED)

    def test_admin_can_delete_employee_without_production_history(self):
        admin_role = Role.objects.create(code='admin', name='Администратор')
        admin_employee = Employee.objects.create(full_name='Администратор MVP', status=Employee.Status.ACTIVE)
        EmployeeAccess.objects.create(
            employee=admin_employee,
            role=admin_role,
            access_code='1000',
            status=EmployeeAccess.Status.ACTIVATED,
        )
        employee = Employee.objects.create(full_name='Сотрудник без истории')

        self.client.post('/', {'access_code': '1000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.post(
            f'/system-admin/employees/{employee.id}/delete/',
            follow=True,
            HTTP_HOST='localhost',
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Employee.objects.filter(id=employee.id).exists())
        self.assertContains(response, 'удален')

    def test_admin_cannot_delete_employee_with_production_history(self):
        admin_role = Role.objects.create(code='admin', name='Администратор')
        admin_employee = Employee.objects.create(full_name='Администратор MVP', status=Employee.Status.ACTIVE)
        EmployeeAccess.objects.create(
            employee=admin_employee,
            role=admin_role,
            access_code='1000',
            status=EmployeeAccess.Status.ACTIVATED,
        )
        employee = Employee.objects.create(full_name='Сотрудник с историей')
        EmployeeShift.objects.create(
            employee=employee,
            shift_type='day',
            opened_at=timezone.now() - timedelta(hours=1),
            closed_at=timezone.now(),
        )

        self.client.post('/', {'access_code': '1000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.post(
            f'/system-admin/employees/{employee.id}/delete/',
            follow=True,
            HTTP_HOST='localhost',
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(Employee.objects.filter(id=employee.id).exists())
        self.assertTrue(AdminConflict.objects.filter(employee=employee, conflict_type='Попытка удаления сотрудника с историей').exists())
        self.assertContains(response, 'Удаление запрещено')

    def test_wrong_access_code_stays_on_login(self):
        response = self.client.post('/', {'access_code': 'wrong'}, follow=True, HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Телефон или пинкод указаны неверно.')
        self.assertIsNone(self.client.session.get('employee_access_id'))
        self.assertContains(response, 'login-page')

    def test_interface_map_opens_without_login(self):
        response = self.client.get('/interfaces/', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Назад')
        self.assertContains(response, 'Главная')
        self.assertContains(response, 'Карта интерфейсов')
        self.assertContains(response, 'Карта интерфейсов MVP')
        self.assertContains(response, '/reports/volume/')
        self.assertContains(response, '/reports/templates/')
        self.assertContains(response, '/reports/management/')
        self.assertContains(response, '/reports/management/export/')
        self.assertContains(response, '/reports/pilot-checklist/')
        self.assertContains(response, '/reports/pilot-scenario/')
        self.assertContains(response, '/reports/pilot-feedback/')
        self.assertContains(response, '/system-admin/employees/')
        self.assertContains(response, '/system-admin/references/')
        self.assertContains(response, '/system-admin/conflicts/')
        self.assertContains(response, '/system-admin/logs/')
        self.assertContains(response, 'Excel-выгрузка витрины руководства')
        self.assertContains(response, 'Чеклист пилотной проверки отчетов')
        self.assertContains(response, 'Сценарий пилотного запуска')
        self.assertContains(response, 'Журнал замечаний пилота')
        self.assertContains(response, '6000')

    def test_manager_can_open_pilot_report_checklist(self):
        manager_role = Role.objects.create(code='manager', name='Руководство')
        manager = Employee.objects.create(full_name='Тестовое руководство')
        EmployeeAccess.objects.create(employee=manager, role=manager_role, access_code='6000')

        self.client.post('/', {'access_code': '6000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.get('/reports/pilot-checklist/', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Чеклист пилотной проверки отчетов')
        self.assertContains(response, '9 из 10')
        self.assertContains(response, '99%')
        self.assertContains(response, 'Сверка со старыми Excel-формами')
        self.assertContains(response, 'Отчет_Коппер. Рисорсез_Март.xlsx')
        self.assertContains(response, 'почасовой Март.xlsx')
        self.assertContains(response, '/reports/volume/?group_by=completed_hour')
        self.assertContains(response, 'ОР ККД СКДР март.xlsx')
        self.assertContains(response, 'удельный_веса_руд_и_пород_Малмыжского_местородения.xlsx')
        self.assertContains(response, '/admin/references/rocktype/')
        self.assertContains(response, 'КИП/КТГ и КИО/КТГ')
        self.assertContains(response, '/reports/management/')
        self.assertContains(response, '/reports/management/export/')
        self.assertContains(response, '/dispatcher/control/')
        self.assertContains(response, '/reports/volume/')
        self.assertContains(response, '/reports/volume/export/')
        self.assertContains(response, '/reports/templates/')
        self.assertContains(response, '/reports/customer-daily/')
        self.assertContains(response, '/reports/customer-daily/export/')
        self.assertContains(response, '/reports/downtimes/')
        self.assertContains(response, '/reports/downtimes/export/')
        self.assertContains(response, '/reports/pilot-scenario/')
        self.assertContains(response, '/reports/pilot-feedback/')

    def test_manager_can_open_pilot_launch_scenario(self):
        manager_role = Role.objects.create(code='manager', name='Руководство')
        manager = Employee.objects.create(full_name='Тестовое руководство')
        EmployeeAccess.objects.create(employee=manager, role=manager_role, access_code='6000')

        self.client.post('/', {'access_code': '6000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.get('/reports/pilot-scenario/', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Сценарий пилотного запуска')
        self.assertContains(response, '9 из 10')
        self.assertContains(response, '99%')
        self.assertContains(response, 'Расстановка техники')
        self.assertContains(response, 'Работа водителя')
        self.assertContains(response, 'Диспетчерский контроль')
        self.assertContains(response, 'Вопросы для фиксации во время пилота')
        self.assertContains(response, '/reports/pilot-feedback/')
        self.assertContains(response, '31_ЖУРНАЛ_ЗАМЕЧАНИЙ_ПИЛОТА.md')

    def test_manager_can_create_pilot_feedback_and_export_it(self):
        manager_role = Role.objects.create(code='manager', name='Руководство')
        manager = Employee.objects.create(full_name='Тестовое руководство')
        EmployeeAccess.objects.create(employee=manager, role=manager_role, access_code='6000')

        self.client.post('/', {'access_code': '6000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.post(
            '/reports/pilot-feedback/',
            {
                'title': 'Не хватает столбца для сверки',
                'category': 'report',
                'priority': 'p1',
                'status': 'new',
                'screen': 'Суточный отчет',
                'description': 'На пилоте нужно сверить старую форму заказчика.',
                'decision': 'Добавить в список доработок после проверки.',
            },
            follow=True,
            HTTP_HOST='localhost',
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Журнал замечаний пилота')
        self.assertContains(response, 'Не хватает столбца для сверки')
        self.assertContains(response, 'P1 - исправить до запуска')
        self.assertContains(response, 'В работу')
        self.assertContains(response, 'Решено')
        self.assertContains(response, 'Отклонено')
        self.assertEqual(PilotFeedback.objects.count(), 1)
        feedback = PilotFeedback.objects.first()
        self.assertEqual(feedback.created_by, manager)

        status_response = self.client.post(
            '/reports/pilot-feedback/',
            {
                'action': 'change_status',
                'feedback_id': str(feedback.id),
                'status': 'decided',
            },
            follow=True,
            HTTP_HOST='localhost',
        )

        self.assertEqual(status_response.status_code, 200)
        feedback.refresh_from_db()
        self.assertEqual(feedback.status, 'decided')
        self.assertContains(status_response, 'Решение принято')

        export_response = self.client.get('/reports/pilot-feedback/export/', HTTP_HOST='localhost')

        self.assertEqual(export_response.status_code, 200)
        self.assertEqual(
            export_response['Content-Type'],
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        workbook = load_workbook(BytesIO(export_response.content))
        self.assertIn('Замечания пилота', workbook.sheetnames)
        sheet = workbook['Замечания пилота']
        self.assertEqual(sheet['A1'].value, 'Журнал замечаний пилотного запуска')
        self.assertEqual(sheet['F5'].value, 'Не хватает столбца для сверки')

    def test_driver_goes_straight_to_work_without_housing_registration(self):
        """Экран «Первичная регистрация водителя» больше не заслоняет работу.

        Он спрашивал секцию проживания, а её в системе никто не читал: данные
        писались один раз и нигде не использовались. Расселение будет вести
        делопроизводитель отдельно, так что держать полсотни водителей на этом
        экране незачем.
        """
        truck_type = EquipmentType.objects.create(name='Самосвал')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        self.assign_driver_work(truck)

        login_response = self.client.post('/', {'access_code': '2000'}, follow=True, HTTP_HOST='localhost')

        self.assertEqual(login_response.status_code, 200)
        self.assertNotContains(login_response, 'Первичная регистрация водителя')
        self.assertContains(login_response, '>Начать смену<')

    def test_driver_can_open_shift_after_registration(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        truck_model = EquipmentModel.objects.create(
            equipment_type=truck_type,
            name='БелАЗ тестовый',
            fuel_capacity_limit_l='2000',
        )
        truck = Equipment.objects.create(equipment_type=truck_type, model=truck_model, garage_number='10')
        group = EquipmentPlanGroup.objects.create(
            name='Самосвалы БелАЗ водитель',
            code='belaz-driver-start-test',
            calculation_mode=PlanCalculationMode.TRIPS,
            plan_value='18.00',
            is_active=True,
            active_from=production_work_date(),
        )
        group.equipment.add(truck)
        EquipmentAssignment.objects.create(
            employee=self.employee,
            role=self.role,
            equipment=truck,
            shift_type='day',
            assigned_by=self.employee,
            status=AssignmentStatus.ACCEPTED,
            accepted_at=timezone.now(),
        )
        dormitory = Dormitory.objects.create(number='5')
        block = DormitoryBlock.objects.create(dormitory=dormitory, name='Блок 1')
        section = DormitorySection.objects.create(block=block, name='А')

        self.client.post('/', {'access_code': '2000'}, follow=True, HTTP_HOST='localhost')
        self.client.post(
            '/driver/registration/',
            {'dormitory_section': section.id},
            follow=True,
            HTTP_HOST='localhost',
        )
        response = self.client.post(
            '/driver/shift/',
            {'shift_type': 'day', 'truck': truck.id, 'start_fuel': '100', 'start_mileage': '2500', 'start_engine_hours': '700'},
            follow=True,
            HTTP_HOST='localhost',
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Смена открыта')
        shift = self.employee.employeeshift_set.get(closed_at__isnull=True)
        self.assertEqual(shift.plan_group_name, 'Самосвалы БелАЗ водитель')
        self.assertEqual(shift.plan_status, PlanAssignmentStatus.ASSIGNED)
        self.assertEqual(shift.plan_calculation_mode, PlanCalculationMode.TRIPS)
        self.assertEqual(shift.plan_value, Decimal('18.00'))
        self.assertFalse(ShiftPlan.objects.exists())

    def test_driver_can_close_shift_and_next_opening_uses_last_end_values(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        dormitory = Dormitory.objects.create(number='5')
        block = DormitoryBlock.objects.create(dormitory=dormitory, name='Блок 1')
        section = DormitorySection.objects.create(block=block, name='А')
        self.assign_driver_work(truck)

        self.client.post('/', {'access_code': '2000'}, follow=True, HTTP_HOST='localhost')
        self.client.post(
            '/driver/registration/',
            {'dormitory_section': section.id},
            follow=True,
            HTTP_HOST='localhost',
        )
        self.client.post(
            '/driver/shift/',
            {'shift_type': 'day', 'truck': truck.id, 'start_fuel': '100', 'start_mileage': '2500', 'start_engine_hours': '700'},
            follow=True,
            HTTP_HOST='localhost',
        )

        close_response = self.client.post(
            '/driver/shift/close/',
            {'end_fuel': '90', 'end_mileage': '2600', 'end_engine_hours': '712', 'client_action_id': 'close-handoff'},
            follow=True,
            HTTP_HOST='localhost',
        )
        shift = EmployeeShift.objects.get(employee=self.employee)

        self.assertEqual(close_response.status_code, 200)
        self.assertContains(close_response, 'Смена закрыта')
        self.assertTrue(close_response.redirect_chain)
        self.assertEqual(close_response.redirect_chain[-1][0], '/driver/?tab=manifest')
        self.assertContains(close_response, 'data-driver-tab-panel="manifest"')
        self.assertContains(close_response, 'driver-panel driver-tab is-active')
        self.assertIsNotNone(shift.closed_at)
        self.assertEqual(shift.end_fuel, 90)
        self.assertEqual(shift.end_mileage, 2600)
        self.assertEqual(shift.end_engine_hours, 712)

        next_open_response = self.client.get(f'/driver/shift/?truck={truck.id}', HTTP_HOST='localhost')
        self.assertContains(next_open_response, 'value="90')
        self.assertContains(next_open_response, 'value="2600')
        self.assertContains(next_open_response, 'value="712')

    def test_native_driver_can_close_shift_with_json_and_repeat_the_same_action(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10-JSON')
        self.assign_driver_work(truck)
        self.client.post('/', {'access_code': '2000'}, follow=True, HTTP_HOST='localhost')
        self.client.post(
            '/driver/shift/',
            {
                'shift_type': 'day',
                'truck': truck.id,
                'start_fuel': '100',
                'start_mileage': '2500',
                'start_engine_hours': '700',
            },
            follow=True,
            HTTP_HOST='localhost',
        )
        payload = {
            'shift_id': str(EmployeeShift.objects.get(employee=self.employee, closed_at__isnull=True).pk),
            'end_fuel': '90',
            'end_mileage': '2600',
            'end_engine_hours': '712',
            'client_action_id': 'native-close-json',
            'occurred_at': timezone.now().isoformat(),
        }

        response = self.client.post(
            '/driver/shift/close/',
            payload,
            HTTP_ACCEPT='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            HTTP_HOST='localhost',
        )
        repeated = self.client.post(
            '/driver/shift/close/',
            payload,
            HTTP_ACCEPT='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            HTTP_HOST='localhost',
        )
        mismatched = self.client.post(
            '/driver/shift/close/',
            dict(payload, end_mileage='2601'),
            HTTP_ACCEPT='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            HTTP_HOST='localhost',
        )
        mismatched_time = self.client.post(
            '/driver/shift/close/',
            dict(
                payload,
                occurred_at=(parse_datetime(payload['occurred_at']) + timedelta(seconds=1)).isoformat(),
            ),
            HTTP_ACCEPT='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            HTTP_HOST='localhost',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'applied')
        self.assertEqual(repeated.status_code, 200)
        self.assertEqual(repeated.json()['status'], 'already_applied')
        self.assertEqual(mismatched.status_code, 409)
        self.assertEqual(mismatched.json()['code'], 'client_action_conflict')
        self.assertEqual(mismatched_time.status_code, 409)
        self.assertEqual(mismatched_time.json()['code'], 'client_action_conflict')
        self.assertEqual(
            ShiftClientAction.objects.filter(
                action_type='driver_shift_closed',
                client_action_id='native-close-json',
            ).count(),
            1,
        )
        action = ShiftClientAction.objects.get(client_action_id='native-close-json')
        self.assertRegex(action.request_signature, r'^[0-9a-f]{64}$')
        action.shift.refresh_from_db()
        self.assertEqual(
            action.shift.closed_at.isoformat(),
            parse_datetime(payload['occurred_at']).isoformat(),
        )

    def test_native_driver_shift_close_returns_validation_errors_as_json(self):
        truck = self.create_registered_driver_shift()

        response = self.client.post(
            '/driver/shift/close/',
            {
                'end_fuel': '',
                'end_mileage': '12000',
                'end_engine_hours': '1300',
                'client_action_id': 'native-close-invalid',
            },
            HTTP_ACCEPT='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            HTTP_HOST='localhost',
        )

        self.assertEqual(response.status_code, 422)
        self.assertFalse(response.json()['ok'])
        self.assertIn('end_fuel', response.json()['field_errors'])
        self.assertTrue(EmployeeShift.objects.filter(equipment=truck, closed_at__isnull=True).exists())
        self.assertFalse(
            ShiftClientAction.objects.filter(client_action_id='native-close-invalid').exists()
        )

    def test_native_driver_shift_close_rejects_a_different_shift_id(self):
        truck = self.create_registered_driver_shift()
        open_shift = EmployeeShift.objects.get(equipment=truck, closed_at__isnull=True)

        response = self.client.post(
            '/driver/shift/close/',
            {
                'shift_id': str(open_shift.pk + 1000),
                'end_fuel': '90',
                'end_mileage': '12000',
                'end_engine_hours': '1300',
                'client_action_id': 'native-close-wrong-shift',
            },
            HTTP_ACCEPT='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            HTTP_HOST='localhost',
        )

        self.assertEqual(response.status_code, 409)
        self.assertFalse(response.json()['ok'])
        open_shift.refresh_from_db()
        self.assertIsNone(open_shift.closed_at)
        self.assertFalse(
            ShiftClientAction.objects.filter(client_action_id='native-close-wrong-shift').exists()
        )

    def test_suspicious_driver_readings_return_confirmation_without_closing(self):
        truck = self.create_registered_driver_shift_with_capacity(garage_number='10-WARN')
        shift = EmployeeShift.objects.get(equipment=truck, closed_at__isnull=True)

        response = self.client.post(
            '/driver/shift/close/',
            {
                'shift_id': str(shift.pk),
                'end_fuel': '2100',
                'end_mileage': '12950',
                'end_engine_hours': '1367',
                'client_action_id': 'native-close-warning',
            },
            HTTP_ACCEPT='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            HTTP_HOST='localhost',
        )

        self.assertEqual(response.status_code, 422)
        payload = response.json()
        self.assertTrue(payload['confirmation_required'])
        self.assertTrue(payload['confirmation_token'])
        self.assertEqual(
            [warning['code'] for warning in payload['warnings']],
            ['fuel_above_capacity', 'mileage_delta_high', 'engine_hours_delta_high'],
        )
        self.assertIn('12 560 км', payload['warnings'][1]['message'])
        self.assertIn('12 950 км', payload['warnings'][1]['message'])
        self.assertIn('390 км', payload['warnings'][1]['message'])
        shift.refresh_from_db()
        self.assertIsNone(shift.closed_at)
        self.assertIsNone(shift.end_fuel)
        self.assertFalse(ShiftClientAction.objects.filter(client_action_id='native-close-warning').exists())
        self.assertFalse(DriverShiftReadingConfirmation.objects.exists())

    def test_confirmed_suspicious_driver_readings_close_exactly_once_and_create_audit(self):
        truck = self.create_registered_driver_shift_with_capacity(garage_number='10-CONFIRM')
        shift = EmployeeShift.objects.get(equipment=truck, closed_at__isnull=True)
        data = {
            'shift_id': str(shift.pk),
            'end_fuel': '2100',
            'end_mileage': '12950',
            'end_engine_hours': '1367',
            'client_action_id': 'native-close-confirmed',
        }
        first = self.client.post(
            '/driver/shift/close/',
            data,
            HTTP_ACCEPT='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            HTTP_HOST='localhost',
        )
        confirmed_data = dict(data, reading_confirmation_token=first.json()['confirmation_token'])

        confirmed = self.client.post(
            '/driver/shift/close/',
            confirmed_data,
            HTTP_ACCEPT='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            HTTP_HOST='localhost',
        )
        repeated = self.client.post(
            '/driver/shift/close/',
            confirmed_data,
            HTTP_ACCEPT='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            HTTP_HOST='localhost',
        )

        self.assertEqual(confirmed.status_code, 200)
        self.assertEqual(confirmed.json()['status'], 'applied')
        self.assertEqual(repeated.status_code, 200)
        self.assertEqual(repeated.json()['status'], 'already_applied')
        shift.refresh_from_db()
        self.assertIsNotNone(shift.closed_at)
        self.assertEqual(shift.end_fuel, Decimal('2100'))
        self.assertEqual(shift.end_mileage, Decimal('12950'))
        self.assertEqual(shift.end_engine_hours, Decimal('1367'))
        audit = DriverShiftReadingConfirmation.objects.get(shift=shift)
        self.assertEqual(audit.employee, self.employee)
        self.assertEqual(audit.client_action_id, 'native-close-confirmed')
        self.assertEqual(len(audit.warnings), 3)
        self.assertEqual(ShiftClientAction.objects.filter(client_action_id='native-close-confirmed').count(), 1)

    def test_changed_confirmation_reading_is_rejected_and_new_check_is_required(self):
        truck = self.create_registered_driver_shift_with_capacity(garage_number='10-EDIT')
        shift = EmployeeShift.objects.get(equipment=truck, closed_at__isnull=True)
        data = {
            'shift_id': str(shift.pk),
            'end_fuel': '900',
            'end_mileage': '12950',
            'end_engine_hours': '1360',
            'client_action_id': 'native-close-edited',
        }
        first = self.client.post(
            '/driver/shift/close/',
            data,
            HTTP_ACCEPT='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            HTTP_HOST='localhost',
        )
        changed = dict(
            data,
            end_mileage='12951',
            reading_confirmation_token=first.json()['confirmation_token'],
        )

        response = self.client.post(
            '/driver/shift/close/',
            changed,
            HTTP_ACCEPT='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            HTTP_HOST='localhost',
        )

        self.assertEqual(response.status_code, 422)
        self.assertFalse(response.json()['confirmation_required'])
        self.assertIn('изменились', response.json()['error'])
        shift.refresh_from_db()
        self.assertIsNone(shift.closed_at)
        self.assertFalse(ShiftClientAction.objects.filter(client_action_id='native-close-edited').exists())

    def test_missing_start_reading_requires_driver_confirmation(self):
        truck = self.create_registered_driver_shift_with_capacity(garage_number='10-MISSING')
        shift = EmployeeShift.objects.get(equipment=truck, closed_at__isnull=True)
        shift.start_mileage = None
        shift.save(update_fields=['start_mileage'])

        response = self.client.post(
            '/driver/shift/close/',
            {
                'shift_id': str(shift.pk),
                'end_fuel': '900',
                'end_mileage': '12950',
                'end_engine_hours': '1360',
                'client_action_id': 'native-close-missing-start',
            },
            HTTP_ACCEPT='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            HTTP_HOST='localhost',
        )

        self.assertEqual(response.status_code, 422)
        self.assertEqual(
            [warning['code'] for warning in response.json()['warnings']],
            ['mileage_start_missing'],
        )
        self.assertIn('сравнить разницу невозможно', response.json()['warnings'][0]['message'])

    def test_driver_close_keeps_blank_negative_nonnumeric_and_fractional_values_hard(self):
        truck = self.create_registered_driver_shift_with_capacity(garage_number='10-HARD')
        shift = EmployeeShift.objects.get(equipment=truck, closed_at__isnull=True)
        cases = (
            ('blank', '', 'end_fuel'),
            ('negative', '-1', 'end_fuel'),
            ('nonnumeric', 'abc', 'end_fuel'),
            ('fractional', '10.5', 'end_fuel'),
        )
        for suffix, fuel, field_name in cases:
            with self.subTest(suffix=suffix):
                response = self.client.post(
                    '/driver/shift/close/',
                    {
                        'shift_id': str(shift.pk),
                        'end_fuel': fuel,
                        'end_mileage': '12600',
                        'end_engine_hours': '1360',
                        'client_action_id': f'native-close-hard-{suffix}',
                    },
                    HTTP_ACCEPT='application/json',
                    HTTP_X_REQUESTED_WITH='XMLHttpRequest',
                    HTTP_HOST='localhost',
                )
                self.assertEqual(response.status_code, 422)
                self.assertFalse(response.json()['confirmation_required'])
                self.assertIn(field_name, response.json()['field_errors'])
        shift.refresh_from_db()
        self.assertIsNone(shift.closed_at)

    def test_non_json_suspicious_close_renders_confirmation_dialog_with_values(self):
        truck = self.create_registered_driver_shift_with_capacity(garage_number='10-HTML')
        shift = EmployeeShift.objects.get(equipment=truck, closed_at__isnull=True)

        response = self.client.post(
            '/driver/shift/close/',
            {
                'shift_id': str(shift.pk),
                'end_fuel': '2100',
                'end_mileage': '12950',
                'end_engine_hours': '1367',
                'client_action_id': 'html-close-warning',
            },
            HTTP_HOST='localhost',
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-driver-reading-confirmation')
        self.assertContains(response, 'Вернуться и проверить')
        self.assertContains(response, 'Всё верно — закрыть смену')
        self.assertContains(response, '12 950 км')
        self.assertContains(response, 'value="2100')
        shift.refresh_from_db()
        self.assertIsNone(shift.closed_at)

    def test_driver_shift_rejects_fractional_readings(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10-1')
        self.assign_driver_work(truck)
        self.client.post('/', {'access_code': '2000'}, follow=True, HTTP_HOST='localhost')

        response = self.client.post(
            '/driver/shift/',
            {
                'start_fuel': '100.5',
                'start_mileage': '2500',
                'start_engine_hours': '700',
            },
            follow=True,
            HTTP_HOST='localhost',
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Укажите целое число без точки и запятой.')
        self.assertFalse(EmployeeShift.objects.filter(employee=self.employee, closed_at__isnull=True).exists())

    def test_driver_manifest_data_carries_the_whole_shift_with_phone_ids(self):
        # Путёвка на телефоне сводит свой журнал с данными сервера по серверным
        # и местным номерам. Раньше путёвка брала первые 30 рейсов смены —
        # 31-й и дальше молча пропадали и из путёвки, и из счётчиков точек.
        truck = self.create_registered_driver_shift()
        shift = EmployeeShift.objects.get(employee=self.employee, closed_at__isnull=True)
        now = timezone.now()
        EmployeeShift.objects.filter(pk=shift.pk).update(opened_at=now - timedelta(hours=10))
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='7')
        rock = RockType.objects.create(name='Скальная масса')
        dump_point = DumpPoint.objects.create(name='Отвал 3')
        trips = []
        for index in range(35):
            trips.append(Trip.objects.create(
                excavator=excavator,
                truck=truck,
                driver=self.employee,
                unloading_shift=shift,
                rock_type=rock,
                dump_point=dump_point,
                status=TripStatus.COMPLETED,
                loaded_at=now - timedelta(minutes=400 - index * 10),
                completed_at=now - timedelta(minutes=395 - index * 10),
            ))
        TripClientAction.objects.create(
            action_type='driver_manual_loaded',
            client_action_id='driver-manual-load:phone-35',
            trip=trips[-1],
            actor=self.employee,
        )

        response = self.client.get('/driver/?tab=manifest', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'data-driver-report-shift-id="{shift.pk}"')
        self.assertContains(response, 'data-driver-report-trip-total="35"')
        self.assertContains(response, 'data-driver-manifest-data="{&quot;shift&quot;')
        data = response.context['driver_manifest_data']
        self.assertEqual(data['shift']['id'], shift.id)
        self.assertEqual(len(data['trips']), 35)
        last = next(row for row in data['trips'] if row['id'] == trips[-1].id)
        self.assertEqual(last['local_ids'], ['driver-manual-load:phone-35'])
        self.assertEqual(last['excavator'], '7')
        self.assertEqual(last['dump_point'], 'Отвал 3')
        self.assertEqual(last['status'], TripStatus.COMPLETED)
        self.assertEqual(data['labels']['excavators'][str(excavator.id)], '7')
        self.assertEqual(data['utc_offset_minutes'], 600)

    def test_driver_manifest_version_precedes_source_reads_and_exposes_reason_flows(self):
        from core.models import OperationalStateVersion
        from users.views import driver_open_shift_queryset

        self.create_registered_driver_shift()
        OperationalStateVersion.objects.update_or_create(key='production', defaults={'version': 40})

        def concurrent_source_read(employee):
            # Закрытие на другом устройстве между началом запроса и чтением
            # строк: прежние данные не должны получить новую версию 41.
            OperationalStateVersion.objects.filter(key='production').update(version=41)
            return driver_open_shift_queryset(employee)

        with patch('users.views.driver_open_shift_queryset', side_effect=concurrent_source_read):
            response = self.client.get('/driver/?tab=manifest', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        payload = response.context['driver_manifest_data']
        self.assertEqual(payload['state_version'], 40)
        reason = DowntimeReason.objects.get(name='Ожидание погрузки')
        self.assertEqual(payload['labels']['reason_flows'][str(reason.id)], 'waiting_loading')

    def test_driver_new_watch_shows_current_truck_and_keeps_old_truck_only_in_report(self):
        previous = self.create_registered_driver_shift_with_capacity(garage_number='24')
        closed = timezone.now() - timedelta(days=21)
        EmployeeShift.objects.filter(employee=self.employee).update(
            opened_at=closed - timedelta(hours=10), closed_at=closed, closed_by=self.employee,
            end_fuel=810, end_mileage=9991, end_engine_hours=442,
        )
        current = Equipment.objects.create(equipment_type=previous.equipment_type, garage_number='22')
        self.assign_driver_work(current, shift_type='night')

        response = self.client.get('/driver/', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="driver-header-truck">Самосвал 22<')
        self.assertContains(response, f'data-start-assignment-url="{reverse("driver_start_assignment")}"')
        self.assertContains(response, f'data-driver-prepared-truck-id="{current.pk}"')
        self.assertContains(response, f'data-driver-current-truck-id="{current.pk}"')
        self.assertContains(response, 'data-driver-shift-type="night"')
        self.assertContains(response, 'data-driver-report-truck="24"')
        self.assertIsNone(response.context['previous_reading_shift'])
        for field in ('start_fuel', 'start_mileage', 'start_engine_hours'):
            self.assertIsNone(response.context['form'][field].value())
        self.assertFalse(EmployeeShift.objects.filter(employee=self.employee, closed_at__isnull=True).exists())

    def test_driver_manifest_keeps_last_closed_shift_report(self):
        truck = self.create_registered_driver_shift()
        shift = EmployeeShift.objects.get(employee=self.employee, closed_at__isnull=True)
        now = timezone.now()
        shift.opened_at = now - timedelta(hours=2)
        shift.closed_at = now
        shift.end_fuel = Decimal('90.00')
        shift.end_mileage = Decimal('2600.00')
        shift.end_engine_hours = Decimal('712.00')
        shift.closed_by = self.employee
        shift.save(update_fields=[
            'opened_at',
            'closed_at',
            'end_fuel',
            'end_mileage',
            'end_engine_hours',
            'closed_by',
        ])

        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='7')
        rock = RockType.objects.create(name='Скальная масса')
        dump_point = DumpPoint.objects.create(name='Отвал 3')
        trip = Trip.objects.create(
            excavator=excavator,
            truck=truck,
            driver=self.employee,
            loading_shift=shift,
            unloading_shift=shift,
            rock_type=rock,
            dump_point=dump_point,
            status=TripStatus.COMPLETED,
            completed_at=now - timedelta(minutes=30),
        )
        Trip.objects.filter(pk=trip.pk).update(created_at=now - timedelta(hours=1))
        reason = DowntimeReason.objects.create(
            name='Тест заправка после закрытия',
            short_label='Заправка',
            show_for_truck_driver=True,
        )
        DowntimeEvent.objects.create(
            equipment=truck,
            employee=self.employee,
            reason=reason,
            started_at=now - timedelta(minutes=25),
            ended_at=now - timedelta(minutes=15),
        )

        response = self.client.get('/driver/?tab=manifest', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-driver-tab-panel="manifest"')
        self.assertContains(response, 'data-driver-report-truck="10"')
        self.assertContains(response, 'data-driver-report-trip-total="1"')
        self.assertContains(response, 'data-driver-report-downtime-total="10 мин."')
        self.assertContains(response, 'data-driver-report-end-fuel="90')
        self.assertContains(response, 'data-driver-report-end-mileage="2600')
        self.assertContains(response, 'data-driver-report-end-engine-hours="712')
        self.assertContains(response, 'data-excavator="7" data-dump-point="Отвал 3"')
        self.assertContains(response, 'Заправка')
        self.assertContains(response, 'data-driver-report-trip-scroll')
        self.assertContains(response, 'data-driver-report-downtime-scroll')
        self.assertContains(response, 'class="driver-report-section-scroll"', count=2)

    def test_driver_sees_assigned_excavator_without_accept_action(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        dormitory = Dormitory.objects.create(number='5')
        block = DormitoryBlock.objects.create(dormitory=dormitory, name='Блок 1')
        section = DormitorySection.objects.create(block=block, name='А')
        self.assign_driver_work(truck)

        self.client.post('/', {'access_code': '2000'}, follow=True, HTTP_HOST='localhost')
        self.client.post(
            '/driver/registration/',
            {'dormitory_section': section.id},
            follow=True,
            HTTP_HOST='localhost',
        )
        self.client.post(
            '/driver/shift/',
            {'shift_type': 'day', 'truck': truck.id, 'start_fuel': '100', 'start_mileage': '2500', 'start_engine_hours': '700'},
            follow=True,
            HTTP_HOST='localhost',
        )
        assignment = HaulAssignment.objects.create(truck=truck, excavator=excavator)

        shift_response = self.client.get('/driver/shift/', HTTP_HOST='localhost')
        self.assertContains(shift_response, 'data-driver-point-drum')
        self.assertContains(shift_response, 'ВЫ НАЗНАЧЕНЫ НА ЭКС-1')
        self.assertContains(shift_response, 'mobile-dial-action--spare is-assignment')
        self.assertContains(shift_response, 'НА ЗАГРУЗКУ')
        self.assertContains(shift_response, '1')
        self.assertContains(shift_response, 'driver-work-dial-button is-empty')
        forbidden_driver_labels = (
            'НОВОЕ ' + 'НАЗНАЧЕНИЕ',
            'принять ' + 'назначение',
        )
        for label in forbidden_driver_labels:
            self.assertNotContains(shift_response, label)

        accept_response = self.client.post(
            f'/driver/assignment/{assignment.id}/accept/',
            HTTP_HOST='localhost',
        )
        assignment.refresh_from_db()

        self.assertEqual(accept_response.status_code, 302)
        self.assertEqual(assignment.status, AssignmentStatus.ACCEPTED)
        self.assertIsNotNone(assignment.accepted_at)
        accepted_response = self.client.get('/driver/shift/', HTTP_HOST='localhost')
        self.assertContains(accepted_response, 'К-1')
        self.assertContains(accepted_response, 'ЭКС-1')
        self.assertNotContains(accepted_response, 'ВЫ НАЗНАЧЕНЫ НА ЭКС-1')

    def test_driver_manual_workspace_reuses_excavator_dashboard_with_primary_context(self):
        truck = self.create_registered_driver_shift()
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='ЭКС-91')
        assignment = HaulAssignment.objects.create(
            truck=truck,
            excavator=excavator,
            status=AssignmentStatus.ACCEPTED,
            accepted_at=timezone.now(),
        )
        rock = RockType.objects.create(name='Первичная руда')
        first = DumpPoint.objects.create(name='СКЛАД 2.1')
        second = DumpPoint.objects.create(name='ККД')
        alternate = DumpPoint.objects.create(name='ПОДСЫПКА')
        placement = ExcavatorPlacement.objects.create(
            excavator=excavator,
            zone=ExcavatorPlacement.Zone.ACTIVE,
            work_rock_type=rock,
            work_dump_point=first,
            loading_horizon='15',
            loading_block='55',
        )
        ExcavatorDumpPointSetting.objects.create(
            placement=placement,
            dump_point=first,
            transport_distance_km=Decimal('1.20'),
            position=0,
        )
        ExcavatorDumpPointSetting.objects.create(
            placement=placement,
            dump_point=second,
            transport_distance_km=Decimal('2.40'),
            position=1,
        )

        driver_shift = EmployeeShift.objects.get(employee=self.employee, closed_at__isnull=True)
        for point in (first, first, second):
            Trip.objects.create(
                truck=truck,
                excavator=excavator,
                driver=self.employee,
                loading_shift=driver_shift,
                unloading_shift=driver_shift,
                rock_type=rock,
                dump_point=point,
                assigned_dump_point=point,
                status=TripStatus.COMPLETED,
                completed_at=timezone.now(),
            )

        response = self.client.get('/driver/', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-driver-dial-manual-toggle')
        self.assertContains(response, 'data-driver-manual-workspace')
        self.assertContains(response, 'data-driver-manual-free-bucket-open')
        self.assertContains(response, 'data-driver-manual-action-row', count=1)
        self.assertEqual(
            response.content.decode().count(' data-driver-manual-trip-timer role="timer"'),
            1,
        )
        self.assertContains(response, 'data-driver-manual-trip-timer-value', count=1)
        self.assertContains(response, 'ОЖИДАЕТ ОТПРАВКИ')
        self.assertContains(response, 'data-driver-manual-source-row', count=1)
        response_html = response.content.decode()
        base_context_match = re.search(
            r'<script id="driver-manual-workspace-base-context-data" type="application/json">(.*?)</script>',
            response_html,
        )
        self.assertIsNotNone(base_context_match)
        base_context = json.loads(base_context_match.group(1))
        self.assertEqual(base_context['authority_type'], 'assignment')
        self.assertEqual(base_context['assignment_id'], assignment.id)
        self.assertEqual(base_context['excavator_id'], excavator.id)
        self.assertEqual(
            [point['id'] for point in base_context['dump_points']],
            [first.id, second.id],
        )
        self.assertEqual(
            [point['completed_count'] for point in base_context['dump_points']],
            [2, 1],
        )
        self.assertEqual(
            [point['is_last_sent'] for point in base_context['dump_points']],
            [False, True],
        )
        self.assertEqual(
            [point['id'] for point in base_context['reroute_points']],
            [second.id, alternate.id, first.id],
        )
        self.assertContains(response, '<i data-driver-manual-primary-point ', count=2)
        self.assertContains(response, '<i data-driver-manual-reroute-point ', count=3)
        self.assertRegex(
            response.content.decode(),
            rf'data-driver-manual-primary-point-id="{second.id}"[^>]*data-driver-manual-primary-point-count="1"[^>]*data-driver-manual-primary-point-last="true"',
        )
        self.assertContains(response, 'ОБЫЧНЫЙ РЕЖИМ')
        self.assertContains(response, 'ИЗМЕНИТЬ ТОЧКУ')
        self.assertContains(response, 'Сначала создайте рейс')
        self.assertContains(response, 'data-driver-manual-excavator-id="%s"' % excavator.id)
        self.assertContains(response, 'data-driver-manual-dump-target', count=2)
        self.assertRegex(
            response.content.decode(),
            rf'data-eo-dump-target="{first.id}"[^>]*data-driver-manual-completed-count="2"[^>]*data-driver-manual-last-sent="false"',
        )
        self.assertRegex(
            response.content.decode(),
            rf'data-eo-dump-target="{second.id}"[^>]*data-driver-manual-completed-count="1"[^>]*data-driver-manual-last-sent="true"',
        )
        self.assertContains(response, 'СКЛАД 2.1')
        self.assertContains(response, 'ККД')
        self.assertContains(response, 'Первичная руда')
        self.assertContains(response, 'Гор. 15')
        self.assertContains(response, 'Бл. 55')
        self.assertContains(response, 'data-driver-manual-result')
        self.assertNotContains(response, 'рейс не создан')
        self.assertContains(response, '/static/js/excavator-dashboard-drag-v1.js?v=driver-mobile-shell-v405')
        self.assertContains(response, '/static/js/excavator-dump-return-swipe-v1.js?v=driver-mobile-shell-v405')
        self.assertContains(response, '/static/js/driver-manual-excavator-workspace-v1.js?v=driver-mobile-shell-v405')
        self.assertContains(response, '/static/css/excavator-work-v55-shift.css?v=driver-mobile-shell-v405')
        self.assertContains(response, '/static/css/excavator-manual-loading-v1.css?v=driver-mobile-shell-v405')
        self.assertContains(response, '/static/css/excavator-free-bucket-v1.css?v=driver-mobile-shell-v405')

        active_trip = Trip.objects.create(
            truck=truck,
            excavator=excavator,
            driver=self.employee,
            loading_shift=EmployeeShift.objects.get(employee=self.employee, closed_at__isnull=True),
            rock_type=rock,
            dump_point=first,
            assigned_dump_point=first,
            status=TripStatus.LOADED_WAITING_UNLOAD,
        )
        blocked = self.client.get('/driver/', HTTP_HOST='localhost')
        self.assertNotContains(blocked, 'data-driver-dial-manual-toggle')
        self.assertContains(blocked, 'Ручной режим недоступен во время активного рейса')

        TripClientAction.objects.create(
            trip=active_trip,
            actor=self.employee,
            action_type='driver_manual_loaded',
            client_action_id='driver-manual-render-test',
        )
        restored_manual = self.client.get('/driver/', HTTP_HOST='localhost')
        self.assertContains(restored_manual, 'data-driver-dial-manual-toggle')
        self.assertContains(restored_manual, 'data-driver-active-trip-origin="driver_manual"')
        self.assertContains(restored_manual, f'data-driver-active-trip-id="{active_trip.id}"')
        self.assertContains(restored_manual, 'data-driver-has-loaded-trip="false"')
        self.assertRegex(
            restored_manual.content.decode(),
            r'<div class="driver-work-dial is-empty[^>]*>',
        )
        self.assertNotContains(restored_manual, f'data-driver-trip-id="{active_trip.id}"')
        self.assertRegex(
            restored_manual.content.decode(),
            r'data-driver-hold-button[^>]*disabled aria-disabled="true"',
        )

        restored_context_match = re.search(
            r'<script id="driver-manual-workspace-base-context-data" type="application/json">(.*?)</script>',
            restored_manual.content.decode(),
        )
        self.assertIsNotNone(restored_context_match)
        restored_context = json.loads(restored_context_match.group(1))
        self.assertEqual(
            [point['completed_count'] for point in restored_context['dump_points']],
            [3, 1],
        )

        active_trip.status = TripStatus.CANCELLED
        active_trip.cancelled_at = timezone.now()
        active_trip.save(update_fields=['status', 'cancelled_at'])
        after_cancel = self.client.get('/driver/', HTTP_HOST='localhost')
        cancelled_context_match = re.search(
            r'<script id="driver-manual-workspace-base-context-data" type="application/json">(.*?)</script>',
            after_cancel.content.decode(),
        )
        self.assertIsNotNone(cancelled_context_match)
        cancelled_context = json.loads(cancelled_context_match.group(1))
        self.assertEqual(
            [point['completed_count'] for point in cancelled_context['dump_points']],
            [2, 1],
        )

    def test_driver_manual_workspace_shows_honest_empty_assignment(self):
        self.create_registered_driver_shift()

        response = self.client.get('/driver/', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-driver-dial-manual-toggle')
        self.assertContains(response, 'Нет назначения')
        self.assertContains(response, 'Экскаватор не назначен')
        self.assertContains(response, 'Нет точек')
        self.assertContains(response, 'Нет настроенных точек разгрузки')

    def test_driver_receives_dispatcher_assignment_excavator_context_and_loaded_trip_chain(self):
        self.employee.full_name = 'Петров Петр Петрович'
        self.employee.save(update_fields=['full_name'])
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck_model = EquipmentModel.objects.create(
            equipment_type=truck_type,
            name='БелАЗ 7513D',
        )
        truck = Equipment.objects.create(
            equipment_type=truck_type,
            model=truck_model,
            garage_number='54',
        )
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        rock = RockType.objects.create(name='Скальная порода', density=Decimal('2.6000'), loosening_factor=Decimal('1.5000'))
        dump_point = DumpPoint.objects.create(name='ККД')
        placement = ExcavatorPlacement.objects.create(
            excavator=excavator,
            zone=ExcavatorPlacement.Zone.ACTIVE,
            loading_horizon='90',
            loading_block='41',
            work_rock_type=rock,
            work_dump_point=DumpPoint.objects.create(name='Рудный склад'),
        )
        truck = self.create_registered_driver_shift(truck=truck)
        TruckCapacityRule.objects.create(
            equipment_model=truck.model,
            rock_type=rock,
            volume_m3=Decimal('49.40'),
        )

        dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
        dispatcher = Employee.objects.create(
            full_name='Тестовый диспетчер',
            status=Employee.Status.ACTIVE,
            is_active=True,
        )
        dispatcher_access = EmployeeAccess.objects.create(
            employee=dispatcher,
            role=dispatcher_role,
            access_code='5000',
            status=EmployeeAccess.Status.ACTIVATED,
            is_active=True,
        )
        EmployeeShift.objects.create(
            employee=dispatcher,
            shift_type='day',
            opened_at=timezone.now(),
            opened_by=dispatcher,
        )
        dispatcher_client = self.client_class(HTTP_HOST='localhost')
        dispatcher_session = dispatcher_client.session
        dispatcher_session['employee_access_id'] = dispatcher_access.id
        dispatcher_session.save()

        assign_response = dispatcher_client.post(
            '/dispatcher/control/truck/assign/',
            data=json.dumps({
                'action': 'assign',
                'truck_id': truck.id,
                'excavator_id': excavator.id,
                'expected_assignment_state_id': 0,
                'client_action_id': 'driver-chain-dispatcher-assign-1',
            }),
            content_type='application/json',
            HTTP_HOST='localhost',
        )
        self.assertEqual(assign_response.status_code, 200, assign_response.json())
        self.assertTrue(assign_response.json()['ok'])
        assignment = HaulAssignment.objects.get(truck=truck, excavator=excavator)
        initial_driver_response = self.client.get('/driver/', HTTP_HOST='localhost')
        self.assertEqual(assignment.status, AssignmentStatus.PENDING)
        self.assertEqual(assignment.truck, truck)
        self.assertContains(initial_driver_response, 'Самосвал 54 · Петров П.П.')
        self.assertContains(initial_driver_response, 'ВЫ НАЗНАЧЕНЫ НА ЭКС-1')
        self.assertContains(initial_driver_response, 'НА ЗАГРУЗКУ')
        self.assertContains(initial_driver_response, 'mobile-dial-action--spare is-assignment')

        accept_response = self.client.post(
            reverse('driver_accept_assignment', args=[assignment.id]),
            HTTP_HOST='localhost',
        )
        assignment.refresh_from_db()
        self.assertEqual(accept_response.status_code, 302)
        # «ПРИНЯТЬ» = «Перейти сейчас» (решение 136, владелец 02.10.2026): перевод
        # применён временем нажатия, а не через 5 минут.
        self.assertEqual(assignment.status, AssignmentStatus.ACCEPTED)
        self.assertIsNotNone(assignment.accepted_at)
        self.assertEqual(assignment.effective_at, assignment.accepted_at)

        excavator_role = Role.objects.create(code='excavator_operator', name='Машинист экскаватора')
        excavator_operator = Employee.objects.create(
            full_name='Тестовый машинист',
            status=Employee.Status.ACTIVE,
            is_active=True,
        )
        excavator_access = EmployeeAccess.objects.create(
            employee=excavator_operator,
            role=excavator_role,
            access_code='3000',
            status=EmployeeAccess.Status.ACTIVATED,
            is_active=True,
        )
        EmployeeShift.objects.create(
            employee=excavator_operator,
            shift_type='day',
            equipment=excavator,
            opened_at=timezone.now(),
            opened_by=excavator_operator,
        )
        operator_client = self.client_class(HTTP_HOST='localhost')
        operator_session = operator_client.session
        operator_session['employee_access_id'] = excavator_access.id
        operator_session.save()

        settings_response = operator_client.post(
            reverse('excavator_work_settings'),
            data=json.dumps({
                'client_action_id': 'driver-chain-settings-1',
                'rock_type_id': rock.id,
                'dump_point_ids': [dump_point.id],
                'loading_horizon': '75',
                'loading_block': '52',
            }),
            content_type='application/json',
            HTTP_HOST='localhost',
        )
        context_driver_response = self.client.get('/driver/', HTTP_HOST='localhost')

        self.assertEqual(settings_response.status_code, 200, settings_response.json())
        placement.refresh_from_db()
        self.assertEqual(placement.loading_horizon, '75')
        self.assertEqual(placement.loading_block, '52')
        self.assertEqual(placement.work_dump_point_id, dump_point.id)
        self.assertContains(context_driver_response, 'ЭКС-1')
        self.assertEqual(context_driver_response.context['driver_complex_label'], 'К-1')
        # Над кругом — барабан точек, назначенных экскаватору (горизонт и порода теперь
        # только на скрытом экране ручного режима).
        self.assertContains(context_driver_response, f'data-driver-point-id="{dump_point.id}"')
        self.assertContains(context_driver_response, 'driver-work-dial-button is-empty')

        load_response = operator_client.post(
            reverse('excavator_truck_loaded'),
            data=json.dumps({
                'client_action_id': 'driver-chain-truck-loaded-1',
                'truck_id': truck.id,
                'excavator_id': excavator.id,
                'dump_point_id': dump_point.id,
                'rock_type_id': rock.id,
                'loading_horizon': '75',
                'loading_block': '52',
            }),
            content_type='application/json',
            HTTP_HOST='localhost',
        )
        assignment.refresh_from_db()
        trip = Trip.objects.get(truck=truck, excavator=excavator)
        loaded_driver_response = self.client.get('/driver/', HTTP_HOST='localhost')

        self.assertEqual(load_response.status_code, 200)
        self.assertEqual(load_response.json()['action'], 'truck_loaded')
        self.assertEqual(assignment.status, AssignmentStatus.ACCEPTED)
        self.assertEqual(trip.status, TripStatus.LOADED_WAITING_UNLOAD)
        self.assertEqual(trip.truck, truck)
        self.assertContains(loaded_driver_response, 'ККД')
        self.assertContains(loaded_driver_response, 'ТОЧКА РАЗГРУЗКИ')
        self.assertContains(loaded_driver_response, 'driver-work-dial-button is-loaded')
        self.assertContains(loaded_driver_response, 'ЭКС-1')
        self.assertEqual(loaded_driver_response.context['driver_complex_label'], 'К-1')
        self.assertContains(loaded_driver_response, f'data-driver-point-id="{dump_point.id}"')

        complete_response = self.client.post(
            f'/driver/trip/{trip.id}/complete/',
            {'client_action_id': 'driver-chain-trip-unloaded-1'},
            follow=True,
            HTTP_HOST='localhost',
        )
        trip.refresh_from_db()
        empty_driver_response = self.client.get('/driver/', HTTP_HOST='localhost')

        self.assertEqual(complete_response.status_code, 200)
        self.assertEqual(trip.status, TripStatus.COMPLETED)
        self.assertEqual(trip.driver, self.employee)
        self.assertContains(empty_driver_response, 'ЭКС-1')
        self.assertContains(empty_driver_response, 'НА ЗАГРУЗКУ')
        self.assertContains(empty_driver_response, 'driver-work-dial-button is-empty')
        self.assertContains(empty_driver_response, 'ЭКС-1')
        self.assertEqual(empty_driver_response.context['driver_complex_label'], 'К-1')
        self.assertContains(empty_driver_response, f'data-driver-point-id="{dump_point.id}"')
        self.assertTrue(
            OperationalStateEvent.objects.filter(
                event_type='assignment_changed',
                object_type='HaulAssignment',
                object_id=str(assignment.id),
            ).exists()
        )
        self.assertTrue(
            OperationalStateEvent.objects.filter(
                event_type='trip_changed',
                object_type='Trip',
                object_id=str(trip.id),
                payload__action='truck_loaded',
            ).exists()
        )

    def test_driver_shows_reassignment_button_only_for_other_pending_complex(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        excavator_one = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        excavator_two = Equipment.objects.create(equipment_type=excavator_type, garage_number='2')
        dormitory = Dormitory.objects.create(number='5')
        block = DormitoryBlock.objects.create(dormitory=dormitory, name='Блок 1')
        section = DormitorySection.objects.create(block=block, name='А')
        self.assign_driver_work(truck)

        self.client.post('/', {'access_code': '2000'}, follow=True, HTTP_HOST='localhost')
        self.client.post(
            '/driver/registration/',
            {'dormitory_section': section.id},
            follow=True,
            HTTP_HOST='localhost',
        )
        self.client.post(
            '/driver/shift/',
            {'shift_type': 'day', 'truck': truck.id, 'start_fuel': '100', 'start_mileage': '2500', 'start_engine_hours': '700'},
            follow=True,
            HTTP_HOST='localhost',
        )
        HaulAssignment.objects.create(
            truck=truck,
            excavator=excavator_one,
            status=AssignmentStatus.ACCEPTED,
            accepted_at=timezone.now() - timedelta(minutes=20),
        )
        pending = HaulAssignment.objects.create(
            truck=truck,
            excavator=excavator_two,
            status=AssignmentStatus.PENDING,
        )
        HaulAssignment.objects.filter(id=pending.id).update(assigned_at=timezone.now() - timedelta(seconds=1))

        shift_response = self.client.get('/driver/shift/', HTTP_HOST='localhost')

        self.assertContains(shift_response, 'К-1')
        self.assertContains(shift_response, 'ЭКС-1')
        self.assertContains(shift_response, 'ВЫ НАЗНАЧЕНЫ НА ЭКС-2')
        self.assertContains(shift_response, 'mobile-dial-action--spare is-assignment')
        self.assertNotContains(shift_response, '668:')

    def test_excavator_creates_trip_and_driver_completes_it(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        rock = RockType.objects.create(name='Скальная порода', density=Decimal('2.6000'), loosening_factor=Decimal('1.5000'))
        dump_point = DumpPoint.objects.create(name='ККД')
        skdr_point = DumpPoint.objects.create(name='СКДР')
        dormitory = Dormitory.objects.create(number='5')
        block = DormitoryBlock.objects.create(dormitory=dormitory, name='Блок 1')
        section = DormitorySection.objects.create(block=block, name='А')
        excavator_role = Role.objects.create(code='excavator_operator', name='Машинист экскаватора')
        excavator_operator = Employee.objects.create(full_name='Тестовый машинист')
        EmployeeAccess.objects.create(employee=excavator_operator, role=excavator_role, access_code='3000')
        operator_shift = EmployeeShift.objects.create(
            employee=excavator_operator,
            shift_type='day',
            equipment=excavator,
            opened_at=timezone.now(),
        )
        self.assign_driver_work(truck)
        TruckCapacityRule.objects.create(
            equipment_model=truck.model,
            rock_type=rock,
            volume_m3=Decimal('49.40'),
        )

        driver_client = self.client
        driver_client.post('/', {'access_code': '2000'}, follow=True, HTTP_HOST='localhost')
        driver_client.post(
            '/driver/registration/',
            {'dormitory_section': section.id},
            follow=True,
            HTTP_HOST='localhost',
        )
        driver_client.post(
            '/driver/shift/',
            {'shift_type': 'day', 'truck': truck.id, 'start_fuel': '100', 'start_mileage': '2500', 'start_engine_hours': '700'},
            follow=True,
            HTTP_HOST='localhost',
        )
        assignment = HaulAssignment.objects.create(truck=truck, excavator=excavator, status=AssignmentStatus.ACCEPTED)

        operator_client = self.client_class(HTTP_HOST='localhost')
        operator_client.post('/', {'access_code': '3000'}, follow=True, HTTP_HOST='localhost')
        trip_response = operator_client.post(
            '/excavator/work/',
            {
                'client_action_id': 'legacy-trip-create-1',
                'assignment': assignment.id,
                'rock_type': rock.id,
                'dump_point': dump_point.id,
                'planned_volume_m3': '7000',
                'loading_horizon': '75',
                'loading_block': '52',
                'transport_distance_km': '3.10',
                'downtime_text': 'зачистка забоя',
                'note': 'проверка параметров отчета',
            },
            follow=True,
            HTTP_HOST='localhost',
        )
        self.assertEqual(trip_response.status_code, 200)
        trip = Trip.objects.get()
        self.assertEqual(trip.status, TripStatus.LOADED_WAITING_UNLOAD)
        self.assertEqual(trip.volume_m3, Decimal('49.40'))
        self.assertEqual(trip.tonnage, Decimal('128.44'))
        self.assertEqual(trip.loading_shift, operator_shift)
        self.assertEqual(trip.planned_volume_m3, Decimal('7000.00'))
        self.assertEqual(trip.loading_horizon, '75')
        self.assertEqual(trip.loading_block, '52')
        self.assertEqual(trip.transport_distance_km, Decimal('3.10'))
        self.assertEqual(trip.downtime_text, 'зачистка забоя')
        self.assertEqual(trip.note, 'проверка параметров отчета')

        next_trip_form_response = operator_client.get('/excavator/work/', HTTP_HOST='localhost')
        self.assertContains(next_trip_form_response, 'value="7000')
        self.assertContains(next_trip_form_response, 'value="75"')
        self.assertContains(next_trip_form_response, 'value="52"')
        self.assertContains(next_trip_form_response, 'value="3.10"')

        driver_shift_response = driver_client.get('/driver/shift/', HTTP_HOST='localhost')
        self.assertContains(driver_shift_response, 'ККД')
        self.assertContains(driver_shift_response, 'ТОЧКА РАЗГРУЗКИ')
        self.assertContains(driver_shift_response, 'Изменить точку разгрузки')
        self.assertNotContains(driver_shift_response, 'Активный рейс')
        self.assertNotContains(driver_shift_response, 'Разгрузился')

        change_point_response = driver_client.post(
            f'/driver/trip/{trip.id}/change-unload-point/',
            {'client_action_id': 'driver-change-point-1', 'dump_point': skdr_point.id},
            follow=True,
            HTTP_HOST='localhost',
        )
        trip.refresh_from_db()

        self.assertEqual(change_point_response.status_code, 200)
        self.assertEqual(trip.assigned_dump_point, dump_point)
        self.assertEqual(trip.actual_dump_point, skdr_point)
        self.assertEqual(trip.dump_point, skdr_point)
        self.assertTrue(
            TripClientAction.objects.filter(
                action_type='change_actual_unload_point',
                client_action_id='driver-change-point-1',
                trip=trip,
                actor=self.employee,
            ).exists()
        )

        complete_response = driver_client.post(
            f'/driver/trip/{trip.id}/complete/',
            {'client_action_id': 'driver-unload-test-1'},
            follow=True,
            HTTP_HOST='localhost',
        )
        trip.refresh_from_db()

        self.assertEqual(complete_response.status_code, 200)
        self.assertEqual(trip.status, TripStatus.COMPLETED)
        self.assertEqual(trip.driver, self.employee)
        self.assertIsNotNone(trip.completed_at)
        self.assertFalse(trip.is_carryover)
        self.assertTrue(
            TripClientAction.objects.filter(
                action_type='trip_unloaded',
                client_action_id='driver-unload-test-1',
                trip=trip,
                actor=self.employee,
            ).exists()
        )

    def test_driver_dump_point_modal_uses_compact_action_and_all_active_points(self):
        truck = self.create_registered_driver_shift()
        trip = self.create_driver_trip(truck)
        for index in range(12):
            DumpPoint.objects.create(name=f'Точка {index:02d}')
        inactive = DumpPoint.objects.create(name='Закрытая точка', is_active=False)

        response = self.client.get(reverse('driver_shift'), HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-mobile-dial-action="manual" disabled aria-disabled="true"')
        self.assertContains(response, 'data-mobile-dial-action="dump-point" data-driver-point-open')
        self.assertContains(response, 'data-mobile-dial-action="free-bucket" disabled aria-disabled="true"')
        self.assertContains(response, 'Изменить точку разгрузки')
        self.assertContains(response, f'Рейс №{trip.id}')
        self.assertContains(response, 'Текущая')
        self.assertContains(response, 'Точка 11')
        self.assertNotContains(response, inactive.name)
        self.assertNotContains(response, 'driver-work-context-card" role="button"')

    def test_driver_dump_point_action_is_disabled_without_open_trip(self):
        self.create_registered_driver_shift()

        response = self.client.get(reverse('driver_shift'), HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-mobile-dial-action="dump-point" disabled aria-disabled="true"')
        self.assertNotContains(response, 'data-mobile-dial-action="dump-point" data-driver-point-open')
        # Окно смены точки есть всегда, но закрыто, а его плитки неактивны: открыть его
        # без рейса нечем. Постоянная разметка нужна, чтобы разгрузка не меняла структуру
        # экрана и его можно было обновлять послойно.
        self.assertContains(response, 'aria-labelledby="driver-unload-title" hidden>')
        self.assertNotContains(response, "driver_change_unload_point")
        self.assertNotContains(response, '<form method="post" action="/driver/trip/')

    def test_driver_selecting_current_dump_point_is_server_noop(self):
        truck = self.create_registered_driver_shift()
        trip = self.create_driver_trip(truck)
        before_event_count = OperationalStateEvent.objects.count()

        response = self.client.post(
            reverse('driver_change_unload_point', args=[trip.id]),
            {'client_action_id': 'driver-current-point-noop', 'dump_point': trip.dump_point_id},
            HTTP_HOST='localhost',
        )

        self.assertEqual(response.status_code, 302)
        trip.refresh_from_db()
        self.assertEqual(trip.assigned_dump_point_id, trip.dump_point_id)
        self.assertIsNone(trip.actual_dump_point_id)
        self.assertEqual(Trip.objects.count(), 1)
        self.assertFalse(
            TripClientAction.objects.filter(client_action_id='driver-current-point-noop').exists()
        )
        self.assertEqual(OperationalStateEvent.objects.count(), before_event_count)

    def test_driver_dump_point_action_id_cannot_be_reused_for_another_point(self):
        truck = self.create_registered_driver_shift()
        trip = self.create_driver_trip(truck)
        first_point = DumpPoint.objects.create(name='Склад для первого выбора')
        incompatible_point = DumpPoint.objects.create(name='Склад для подмены')
        url = reverse('driver_change_unload_point', args=[trip.id])

        first_response = self.client.post(
            url,
            {'client_action_id': 'driver-point-immutable', 'dump_point': first_point.id},
            HTTP_HOST='localhost',
        )
        exact_repeat_response = self.client.post(
            url,
            {'client_action_id': 'driver-point-immutable', 'dump_point': first_point.id},
            HTTP_HOST='localhost',
        )
        repeated_response = self.client.post(
            url,
            {'client_action_id': 'driver-point-immutable', 'dump_point': incompatible_point.id},
            follow=True,
            HTTP_HOST='localhost',
        )

        self.assertEqual(first_response.status_code, 302)
        self.assertEqual(exact_repeat_response.status_code, 302)
        self.assertEqual(repeated_response.status_code, 200)
        self.assertContains(repeated_response, 'Идентификатор действия уже использован для другого выбора.')
        trip.refresh_from_db()
        self.assertEqual(trip.actual_dump_point_id, first_point.id)
        self.assertEqual(trip.dump_point_id, first_point.id)
        self.assertEqual(
            TripClientAction.objects.filter(
                action_type='change_actual_unload_point',
                client_action_id='driver-point-immutable',
            ).count(),
            1,
        )

    def test_driver_sees_truck_loaded_event_from_excavator_realtime_shell(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        rock = RockType.objects.create(name='Скальная порода', density=Decimal('2.6000'), loosening_factor=Decimal('1.5000'))
        dump_point = DumpPoint.objects.create(name='ККД')
        dormitory = Dormitory.objects.create(number='5')
        block = DormitoryBlock.objects.create(dormitory=dormitory, name='Блок 1')
        section = DormitorySection.objects.create(block=block, name='А')
        self.assign_driver_work(truck)
        TruckCapacityRule.objects.create(
            equipment_model=truck.model,
            rock_type=rock,
            volume_m3=Decimal('49.40'),
        )
        excavator_role = Role.objects.create(code='excavator_operator', name='Машинист экскаватора')
        excavator_operator = Employee.objects.create(
            full_name='Тестовый машинист',
            status=Employee.Status.ACTIVE,
            is_active=True,
        )
        EmployeeAccess.objects.create(employee=excavator_operator, role=excavator_role, access_code='3000')
        driver = Employee.objects.create(full_name='Тестовый водитель')
        EmployeeShift.objects.create(
            employee=driver,
            shift_type='day',
            equipment=truck,
            opened_at=timezone.now(),
        )
        EmployeeShift.objects.create(
            employee=excavator_operator,
            shift_type='day',
            equipment=excavator,
            opened_at=timezone.now(),
        )

        driver_client = self.client
        driver_client.post('/', {'access_code': '2000'}, follow=True, HTTP_HOST='localhost')
        driver_client.post(
            '/driver/registration/',
            {'dormitory_section': section.id},
            follow=True,
            HTTP_HOST='localhost',
        )
        driver_client.post(
            '/driver/shift/',
            {
                'shift_type': 'day',
                'truck': truck.id,
                'start_fuel': '100',
                'start_mileage': '2500',
                'start_engine_hours': '700',
            },
            follow=True,
            HTTP_HOST='localhost',
        )
        assignment = HaulAssignment.objects.create(
            truck=truck,
            excavator=excavator,
            status=AssignmentStatus.ACCEPTED,
        )

        operator_client = self.client_class(HTTP_HOST='localhost')
        operator_client.post('/', {'access_code': '3000'}, follow=True, HTTP_HOST='localhost')
        response = operator_client.post(
            '/excavator/truck-loaded/',
            data=json.dumps({
                'client_action_id': 'truck-loaded-driver-sync-1',
                'truck_id': truck.id,
                'excavator_id': excavator.id,
                'dump_point_id': dump_point.id,
                'rock_type_id': rock.id,
            }),
            content_type='application/json',
            HTTP_HOST='localhost',
        )
        trip = Trip.objects.get()
        driver_shift_response = driver_client.get('/driver/shift/', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['action'], 'truck_loaded')
        self.assertEqual(trip.status, TripStatus.LOADED_WAITING_UNLOAD)
        self.assertEqual(trip.assigned_dump_point, dump_point)
        self.assertEqual(assignment.truck, truck)
        self.assertContains(driver_shift_response, 'ККД')
        self.assertContains(driver_shift_response, 'window.applyOperationalStateRefresh')
        self.assertContains(driver_shift_response, 'data-realtime-mode="custom"')
        self.assertContains(driver_shift_response, 'driver-mobile-shell-v405')

    def test_driver_quick_reasons_render_stars_and_drum_subset(self):
        self.create_registered_driver_shift()
        DowntimeReason.objects.all().update(show_for_truck_driver=False)
        reasons = [
            DowntimeReason.objects.create(name=f'Быстрая причина {index}', short_label=f'Б{index}', show_for_truck_driver=True, sort_order=index)
            for index in range(1, 6)
        ]
        self.access.driver_quick_reasons = [reasons[0].id, reasons[2].id, reasons[4].id]
        self.access.save(update_fields=['driver_quick_reasons'])
        response = self.client.get(reverse('driver_work') + '?tab=work')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-driver-reason-star-id="%d" aria-pressed="true"' % reasons[0].id)
        self.assertContains(response, 'data-driver-reason-star-id="%d" aria-pressed="false"' % reasons[1].id)
        self.assertContains(response, 'data-driver-drum-reason-id="%d" data-driver-drum-quick="1"' % reasons[0].id)
        self.assertContains(response, 'data-driver-drum-reason-id="%d" data-driver-drum-quick="0" hidden' % reasons[1].id)

    def test_driver_quick_reasons_default_shows_every_reason_in_drum(self):
        self.create_registered_driver_shift()
        DowntimeReason.objects.all().update(show_for_truck_driver=False)
        reasons = [
            DowntimeReason.objects.create(name=f'Обычная причина {index}', short_label=f'О{index}', show_for_truck_driver=True, sort_order=index)
            for index in range(1, 4)
        ]
        # Набор короче минимума считается незаданным — в барабане все причины.
        self.access.driver_quick_reasons = [reasons[0].id]
        self.access.save(update_fields=['driver_quick_reasons'])
        response = self.client.get(reverse('driver_work') + '?tab=work')
        for reason in reasons:
            self.assertContains(response, 'data-driver-drum-reason-id="%d" data-driver-drum-quick="1"' % reason.id)
        self.assertNotContains(response, 'data-driver-drum-quick="0"')

    def test_driver_quick_reasons_endpoint_enforces_minimum_and_keeps_reference_order(self):
        self.create_registered_driver_shift()
        DowntimeReason.objects.all().update(show_for_truck_driver=False)
        reasons = [
            DowntimeReason.objects.create(name=f'Настройка {index}', short_label=f'Н{index}', show_for_truck_driver=True, sort_order=index)
            for index in range(1, 5)
        ]
        url = reverse('driver_quick_reasons')
        response = self.client.post(url, data=json.dumps({'reason_ids': [reasons[0].id, reasons[1].id]}), content_type='application/json')
        self.assertEqual(response.status_code, 422)
        response = self.client.post(
            url,
            data=json.dumps({'reason_ids': [reasons[3].id, reasons[0].id, 999999, reasons[2].id]}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        self.access.refresh_from_db()
        self.assertEqual(self.access.driver_quick_reasons, [reasons[0].id, reasons[2].id, reasons[3].id])
        self.assertIsNotNone(self.access.driver_quick_reasons_updated_at)
        response = self.client.post(url, data=json.dumps({'reason_ids': []}), content_type='application/json')
        self.assertEqual(response.status_code, 200)
        self.access.refresh_from_db()
        self.assertEqual(self.access.driver_quick_reasons, [])

    def test_driver_downtime_buttons_are_rendered_from_server_reference(self):
        truck = self.create_registered_driver_shift()
        DowntimeReason.objects.all().update(show_for_truck_driver=False)
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        waiting_reason = DowntimeReason.objects.create(
            name='Тест водитель фронт работ',
            short_label='Фронт',
            show_for_truck_driver=True,
            sort_order=10,
        )
        truck_reason = DowntimeReason.objects.create(
            name='Тест водитель чистка кузова',
            short_label='Кузов',
            equipment_type=truck.equipment_type,
            show_for_truck_driver=True,
            sort_order=20,
        )
        hidden_reason = DowntimeReason.objects.create(
            name='Тест водитель скрытый простой',
            short_label='Скрытый',
            show_for_truck_driver=False,
        )
        excavator_reason = DowntimeReason.objects.create(
            name='Тест водитель чужой экскаватор',
            short_label='Забой',
            equipment_type=excavator_type,
            show_for_truck_driver=True,
        )

        response = self.client.get('/driver/?tab=downtimes', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="driver-downtime-title-row"')
        self.assertContains(response, '>Простои<')
        self.assertContains(response, 'data-driver-downtime-refresh')
        self.assertContains(response, 'driver-downtime-state-icon-play')
        self.assertContains(response, 'driver-downtime-state-icon-pause')
        self.assertContains(response, 'class="driver-downtime-list"')
        self.assertContains(response, 'aria-label="Начать простой: Фронт"')
        self.assertIn('registerDriverDowntimeAction', driver_script())
        self.assertNotContains(response, 'registerDriverDowntimeHold')
        self.assertNotContains(response, 'Удерживайте полсекунды')
        self.assertNotContains(response, 'driverShiftOpenConfirmed')
        self.assertContains(response, f'data-driver-downtime-reason-id="{waiting_reason.id}"')
        self.assertContains(response, f'name="reason_id" value="{waiting_reason.id}"')
        self.assertContains(response, 'Фронт')
        self.assertContains(response, f'data-driver-downtime-reason-id="{truck_reason.id}"')
        self.assertContains(response, 'Кузов')
        self.assertNotContains(response, hidden_reason.button_label)
        self.assertNotContains(response, excavator_reason.button_label)

    def test_driver_downtime_empty_state_uses_reference_message(self):
        self.create_registered_driver_shift()
        DowntimeReason.objects.all().update(show_for_truck_driver=False)

        response = self.client.get('/driver/?tab=downtimes', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Активные причины простоев для самосвалов не найдены')

    def test_driver_inactive_downtime_timer_shows_shift_total(self):
        truck = self.create_registered_driver_shift()
        shift = EmployeeShift.objects.get(employee=self.employee, closed_at__isnull=True)
        shift.opened_at = timezone.now() - timedelta(hours=1)
        shift.save(update_fields=['opened_at'])
        reason = DowntimeReason.objects.create(name='Тест итог простоя', show_for_truck_driver=True)
        started_at = timezone.now() - timedelta(minutes=25)
        DowntimeEvent.objects.create(
            equipment=truck,
            employee=self.employee,
            reason=reason,
            started_at=started_at,
            ended_at=started_at + timedelta(minutes=20),
        )

        response = self.client.get('/driver/?tab=downtimes', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-driver-shift-downtime-seconds="1200"')
        self.assertContains(response, '>00:20:00</b>')
        self.assertContains(response, 'data-driver-reason-seconds="1200"')
        self.assertContains(response, 'is-used')
        self.assertContains(response, 'data-driver-reason-duration')
        self.assertContains(response, 'data-duration="20 мин."')
        self.assertContains(response, 'data-driver-report-downtime-total="20 мин."')
        self.assertNotContains(response, 'driver-downtime-card status-yellow is-active')

    def test_driver_downtime_json_keeps_per_reason_shift_totals(self):
        truck = self.create_registered_driver_shift()
        shift = EmployeeShift.objects.get(employee=self.employee, closed_at__isnull=True)
        now = datetime(2026, 9, 15, 1, 0, tzinfo=ZoneInfo('UTC'))
        shift.opened_at = now - timedelta(hours=1)
        shift.save(update_fields=['opened_at'])
        first_reason = DowntimeReason.objects.create(
            name='Тест история простоя 1',
            short_label='История 1',
            show_for_truck_driver=True,
        )
        second_reason = DowntimeReason.objects.create(
            name='Тест история простоя 2',
            short_label='История 2',
            show_for_truck_driver=True,
        )
        DowntimeEvent.objects.create(
            equipment=truck,
            employee=self.employee,
            reason=first_reason,
            started_at=now - timedelta(minutes=10),
            ended_at=now - timedelta(minutes=8),
        )

        with patch('users.views.timezone.now', return_value=now):
            start_response = self.client.post(
                reverse('driver_downtime_action'),
                data=json.dumps({'action': 'start', 'reason_id': second_reason.id}),
                content_type='application/json',
                HTTP_X_REQUESTED_WITH='XMLHttpRequest',
                HTTP_ACCEPT='application/json',
                HTTP_HOST='localhost',
            )

        self.assertEqual(start_response.status_code, 200)
        start_payload = start_response.json()
        self.assertEqual(start_payload['reason_totals'][str(first_reason.id)], 120)
        self.assertEqual(start_payload['reason_totals'].get(str(second_reason.id), 0), 0)
        self.assertEqual(start_payload['reason_id'], second_reason.id)
        self.assertTrue(start_payload['active'])

        with patch('users.views.timezone.now', return_value=now + timedelta(seconds=7)):
            close_response = self.client.post(
                reverse('driver_downtime_action'),
                data=json.dumps({'action': 'close'}),
                content_type='application/json',
                HTTP_X_REQUESTED_WITH='XMLHttpRequest',
                HTTP_ACCEPT='application/json',
                HTTP_HOST='localhost',
            )

        self.assertEqual(close_response.status_code, 200)
        close_payload = close_response.json()
        self.assertFalse(close_payload['active'])
        self.assertEqual(close_payload['reason_totals'][str(second_reason.id)], 7)
        self.assertEqual(close_payload['reason_totals'][str(first_reason.id)], 120)

    def test_driver_downtime_switch_closes_previous_interval_without_resetting_total(self):
        truck = self.create_registered_driver_shift()
        shift = EmployeeShift.objects.get(employee=self.employee, closed_at__isnull=True)
        base_time = timezone.now()
        shift.opened_at = base_time - timedelta(hours=1)
        shift.save(update_fields=['opened_at'])
        first_reason = DowntimeReason.objects.create(
            name='Тест переключения 1',
            short_label='Первый',
            show_for_truck_driver=True,
        )
        second_reason = DowntimeReason.objects.create(
            name='Тест переключения 2',
            short_label='Второй',
            show_for_truck_driver=True,
        )

        def post_reason(reason, at):
            with patch('users.views.timezone.now', return_value=at):
                return self.client.post(
                    reverse('driver_downtime_action'),
                    data=json.dumps({'action': 'start', 'reason_id': reason.id}),
                    content_type='application/json',
                    HTTP_X_REQUESTED_WITH='XMLHttpRequest',
                    HTTP_ACCEPT='application/json',
                    HTTP_HOST='localhost',
                )

        first_response = post_reason(first_reason, base_time)
        switch_response = post_reason(second_reason, base_time + timedelta(seconds=7))
        repeat_response = post_reason(second_reason, base_time + timedelta(seconds=10))
        with patch('users.views.timezone.now', return_value=base_time + timedelta(seconds=12)):
            close_response = self.client.post(
                reverse('driver_downtime_action'),
                data=json.dumps({'action': 'close'}),
                content_type='application/json',
                HTTP_X_REQUESTED_WITH='XMLHttpRequest',
                HTTP_ACCEPT='application/json',
                HTTP_HOST='localhost',
            )

        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(switch_response.status_code, 200)
        self.assertEqual(switch_response.json()['action'], 'downtime_switched')
        self.assertEqual(repeat_response.status_code, 200)
        self.assertEqual(repeat_response.json()['action'], 'downtime_unchanged')
        self.assertEqual(close_response.status_code, 200)
        intervals = list(DowntimeEvent.objects.filter(equipment=truck).order_by('started_at', 'id'))
        self.assertEqual(len(intervals), 2)
        self.assertEqual(intervals[0].reason, first_reason)
        self.assertEqual(intervals[0].started_at, base_time)
        self.assertEqual(intervals[0].ended_at, base_time + timedelta(seconds=7))
        self.assertEqual(intervals[1].reason, second_reason)
        self.assertEqual(intervals[1].started_at, base_time + timedelta(seconds=7))
        self.assertEqual(intervals[1].ended_at, base_time + timedelta(seconds=12))
        close_payload = close_response.json()
        self.assertEqual(close_payload['reason_totals'][str(first_reason.id)], 7)
        self.assertEqual(close_payload['reason_totals'][str(second_reason.id)], 5)
        self.assertEqual(close_payload['shift_total_seconds'], 12)

    def test_driver_downtime_action_validates_reason_by_workplace_and_equipment_type(self):
        truck = self.create_registered_driver_shift()
        DowntimeReason.objects.all().update(show_for_truck_driver=False)
        allowed_reason = DowntimeReason.objects.create(
            name='Тест водитель ожидание разгрузки',
            short_label='Разгрузка',
            show_for_truck_driver=True,
        )
        forbidden_reason = DowntimeReason.objects.create(
            name='Тест водитель диагностика механика',
            short_label='Диагностика',
            equipment_type=truck.equipment_type,
            show_for_truck_driver=False,
            show_for_mechanic=True,
        )

        forbidden_response = self.client.post(
            reverse('driver_downtime_action'),
            {'reason_id': forbidden_reason.id},
            follow=True,
            HTTP_HOST='localhost',
        )
        self.client.post(
            reverse('driver_downtime_action'),
            {'reason_id': allowed_reason.id},
            follow=True,
            HTTP_HOST='localhost',
        )

        self.assertEqual(forbidden_response.status_code, 200)
        self.assertContains(forbidden_response, 'Причина простоя не найдена')
        self.assertEqual(DowntimeEvent.objects.count(), 1)
        event = DowntimeEvent.objects.get()
        self.assertEqual(event.reason, allowed_reason)
        self.assertEqual(event.equipment, truck)
        self.assertEqual(event.employee, self.employee)

    def test_driver_unloading_wait_buttons_are_unavailable_until_truck_is_loaded(self):
        self.create_registered_driver_shift()

        response = self.client.get('/driver/?tab=downtimes', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context['driver_has_loaded_trip'])
        self.assertContains(response, 'data-driver-has-loaded-trip="false"')
        self.assertContains(response, 'data-driver-downtime-flow="waiting_unload"', count=3)
        self.assertContains(response, 'data-driver-unavailable-message="Доступно только после погрузки"', count=3)
        waiting_loading = next(
            reason
            for reason in response.context['downtime_reasons']
            if reason.name == 'Ожидание погрузки'
        )
        self.assertEqual(waiting_loading.driver_workflow, 'waiting_loading')
        self.assertFalse(waiting_loading.driver_requires_loaded_trip)

    def test_driver_unloading_wait_is_rejected_without_loaded_trip(self):
        truck = self.create_registered_driver_shift()
        unloading_wait_names = (
            'Ожидание разгрузки',
            'Ожидание разгрузки ККД',
            'Ожидание разгрузки СКДР',
        )

        for reason in DowntimeReason.objects.filter(name__in=unloading_wait_names).order_by('name'):
            with self.subTest(reason=reason.name):
                response = self.client.post(
                    reverse('driver_downtime_action'),
                    data=json.dumps({
                        'action': 'start',
                        'reason_id': reason.id,
                        'client_action_id': f'empty-{reason.id}',
                    }),
                    content_type='application/json',
                    HTTP_HOST='localhost',
                    HTTP_ACCEPT='application/json',
                    HTTP_X_REQUESTED_WITH='XMLHttpRequest',
                )

                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.json()['code'], 'loaded_trip_required')
                self.assertEqual(response.json()['workflow'], 'waiting_unload')
                self.assertFalse(DowntimeEvent.objects.filter(equipment=truck).exists())

    def test_driver_waiting_loading_html_start_redirects_to_work(self):
        truck = self.create_registered_driver_shift()
        reason = DowntimeReason.objects.get(name='Ожидание погрузки')

        response = self.client.post(
            reverse('driver_downtime_action'),
            {'reason_id': reason.id},
            HTTP_HOST='localhost',
        )

        self.assertRedirects(
            response,
            f'{reverse("driver_work")}?tab=work',
            fetch_redirect_response=False,
        )
        event = DowntimeEvent.objects.get(equipment=truck, ended_at__isnull=True)
        self.assertEqual(event.employee, self.employee)
        self.assertEqual(event.reason, reason)

    def test_driver_waiting_loading_renders_yellow_inactive_work_dial(self):
        truck = self.create_registered_driver_shift()
        reason = DowntimeReason.objects.get(name='Ожидание погрузки')
        DowntimeEvent.objects.create(
            equipment=truck,
            employee=self.employee,
            reason=reason,
            started_at=timezone.now() - timedelta(minutes=2),
        )

        response = self.client.get('/driver/?tab=work', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context['active_trip'])
        self.assertTrue(response.context['driver_waiting_operation_active'])
        self.assertTrue(response.context['driver_loading_wait_active'])
        self.assertFalse(response.context['driver_unloading_wait_active'])
        self.assertContains(
            response,
            'driver-work-dial is-empty is-waiting-operation is-waiting-loading',
        )
        # Круг устроен одинаково в обоих состояниях: без рейса та же кнопка выключена.
        self.assertContains(
            response,
            'driver-work-dial-button is-empty is-waiting-operation is-waiting-loading" '
            'type="button" data-driver-work-dial-control data-driver-hold-button '
            'disabled aria-disabled="true"',
        )
        self.assertContains(response, '>ОЖИДАНИЕ ПОГРУЗКИ</em>')
        self.assertNotContains(response, '>ПРИЧИНА ПРОСТОЯ</em>')
        self.assertNotContains(response, 'data-driver-unload-one-tap="true"')

    def test_driver_unloading_wait_renders_yellow_hold_work_dial(self):
        truck = self.create_registered_driver_shift()
        trip = self.create_driver_trip(truck)
        reason = DowntimeReason.objects.get(name='Ожидание разгрузки ККД')
        DowntimeEvent.objects.create(
            equipment=truck,
            employee=self.employee,
            reason=reason,
            started_at=timezone.now() - timedelta(minutes=2),
        )

        response = self.client.get('/driver/?tab=work', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['active_trip'], trip)
        self.assertTrue(response.context['driver_waiting_operation_active'])
        self.assertFalse(response.context['driver_loading_wait_active'])
        self.assertTrue(response.context['driver_unloading_wait_active'])
        self.assertContains(
            response,
            'driver-work-dial is-loaded is-waiting-operation is-waiting-unload',
        )
        self.assertContains(
            response,
            'driver-work-dial-button is-loaded is-waiting-operation is-waiting-unload',
        )
        # Разгрузка и в ожидании разгрузки — удержанием со шкалой, не одним касанием.
        self.assertContains(response, 'data-driver-unload-one-tap="false"')
        self.assertContains(response, 'Удерживайте 1 секунду.')
        self.assertContains(response, '>ОЖИДАНИЕ ККД</em>')

    def test_driver_waiting_loading_is_rejected_after_trip_is_loaded(self):
        truck = self.create_registered_driver_shift()
        self.create_driver_trip(truck)
        reason = DowntimeReason.objects.get(name='Ожидание погрузки')

        screen_response = self.client.get(
            '/driver/?tab=downtimes',
            HTTP_HOST='localhost',
        )
        action_response = self.client.post(
            reverse('driver_downtime_action'),
            data=json.dumps({'action': 'start', 'reason_id': reason.id}),
            content_type='application/json',
            HTTP_HOST='localhost',
            HTTP_ACCEPT='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )

        self.assertEqual(screen_response.status_code, 200)
        self.assertContains(
            screen_response,
            'data-driver-unavailable-message="Самосвал уже загружен"',
            # Ожидание погрузки, заправка, ТО, чистка кузова — только на пустом самосвале.
            count=4,
        )
        self.assertEqual(action_response.status_code, 409)
        self.assertEqual(action_response.json()['code'], 'empty_truck_required')
        self.assertEqual(action_response.json()['workflow'], 'waiting_loading')
        self.assertFalse(DowntimeEvent.objects.filter(equipment=truck).exists())

    def test_driver_legacy_active_trip_blocks_waiting_loading_in_ui_and_endpoint(self):
        truck = self.create_registered_driver_shift()
        self.create_driver_trip(truck, status=TripStatus.ACTIVE)
        reason = DowntimeReason.objects.get(name='Ожидание погрузки')

        screen_response = self.client.get(
            '/driver/?tab=downtimes',
            HTTP_HOST='localhost',
        )
        action_response = self.client.post(
            reverse('driver_downtime_action'),
            data=json.dumps({'action': 'start', 'reason_id': reason.id}),
            content_type='application/json',
            HTTP_HOST='localhost',
            HTTP_ACCEPT='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )

        self.assertEqual(screen_response.status_code, 200)
        self.assertTrue(screen_response.context['driver_has_open_trip'])
        self.assertFalse(screen_response.context['driver_has_loaded_trip'])
        self.assertContains(screen_response, 'data-driver-has-open-trip="true"')
        self.assertContains(
            screen_response,
            'data-driver-unavailable-message="Самосвал уже загружен"',
            # Ожидание погрузки, заправка, ТО, чистка кузова — только на пустом самосвале.
            count=4,
        )
        self.assertEqual(action_response.status_code, 409)
        self.assertEqual(action_response.json()['code'], 'empty_truck_required')
        self.assertFalse(DowntimeEvent.objects.filter(equipment=truck).exists())

    def test_driver_point_unloading_wait_requires_trip_to_that_point(self):
        truck = self.create_registered_driver_shift()
        trip = self.create_driver_trip(truck)
        skdr, _ = DumpPoint.objects.get_or_create(name='СКДР')
        Trip.objects.filter(pk=trip.pk).update(dump_point=skdr, assigned_dump_point=skdr)
        reason = DowntimeReason.objects.get(name='Ожидание разгрузки ККД')

        response = self.client.post(
            reverse('driver_downtime_action'),
            data=json.dumps({'action': 'start', 'reason_id': reason.id}),
            content_type='application/json',
            HTTP_HOST='localhost',
            HTTP_ACCEPT='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['code'], 'dump_point_mismatch')
        self.assertFalse(DowntimeEvent.objects.filter(equipment=truck).exists())
        page = self.client.get('/driver/', HTTP_HOST='localhost')
        self.assertContains(page, 'data-driver-unavailable-message="Только при рейсе на ККД"')

    def test_driver_empty_only_downtimes_are_blocked_on_loaded_truck(self):
        truck = self.create_registered_driver_shift()
        self.create_driver_trip(truck)
        for name in ('Чистка кузова', 'ТО', 'Заправка'):
            with self.subTest(reason=name):
                reason = DowntimeReason.objects.get(name=name)
                response = self.client.post(
                    reverse('driver_downtime_action'),
                    data=json.dumps({'action': 'start', 'reason_id': reason.id}),
                    content_type='application/json',
                    HTTP_HOST='localhost',
                    HTTP_ACCEPT='application/json',
                    HTTP_X_REQUESTED_WITH='XMLHttpRequest',
                )
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.json()['code'], 'empty_truck_required')
        self.assertFalse(DowntimeEvent.objects.filter(equipment=truck).exists())

    def test_driver_unloading_wait_rejects_legacy_active_trip(self):
        truck = self.create_registered_driver_shift()
        self.create_driver_trip(truck, status=TripStatus.ACTIVE)
        reason = DowntimeReason.objects.get(name='Ожидание разгрузки ККД')

        response = self.client.post(
            reverse('driver_downtime_action'),
            data=json.dumps({'action': 'start', 'reason_id': reason.id}),
            content_type='application/json',
            HTTP_HOST='localhost',
            HTTP_ACCEPT='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['code'], 'loaded_trip_required')
        self.assertFalse(DowntimeEvent.objects.filter(equipment=truck).exists())

    def test_driver_loaded_truck_can_start_each_unloading_wait_flow(self):
        truck = self.create_registered_driver_shift()
        trip = self.create_driver_trip(truck)
        unloading_wait_names = (
            'Ожидание разгрузки',
            'Ожидание разгрузки ККД',
            'Ожидание разгрузки СКДР',
        )
        # Ожидание разгрузки на конкретной точке — только при рейсе на эту точку.
        point_for_reason = {
            'Ожидание разгрузки ККД': 'ККД',
            'Ожидание разгрузки СКДР': 'СКДР',
        }

        for reason in DowntimeReason.objects.filter(name__in=unloading_wait_names).order_by('name'):
            with self.subTest(reason=reason.name):
                if reason.name in point_for_reason:
                    point, _ = DumpPoint.objects.get_or_create(name=point_for_reason[reason.name])
                    Trip.objects.filter(pk=trip.pk).update(dump_point=point, assigned_dump_point=point)
                response = self.client.post(
                    reverse('driver_downtime_action'),
                    data=json.dumps({
                        'action': 'start',
                        'reason_id': reason.id,
                        'client_action_id': f'loaded-{reason.id}',
                    }),
                    content_type='application/json',
                    HTTP_HOST='localhost',
                    HTTP_ACCEPT='application/json',
                    HTTP_X_REQUESTED_WITH='XMLHttpRequest',
                )

                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()['workflow'], 'waiting_unload')
                self.assertTrue(response.json()['requires_loaded_trip'])
                self.assertEqual(response.json()['reason_label'], reason.button_label)

        html_response = self.client.post(
            reverse('driver_downtime_action'),
            {'reason_id': DowntimeReason.objects.get(name='Ожидание разгрузки').id},
            HTTP_HOST='localhost',
        )
        self.assertRedirects(
            html_response,
            f'{reverse("driver_work")}?tab=work',
            fetch_redirect_response=False,
        )

    def test_invalid_unloading_wait_switch_keeps_waiting_loading_event(self):
        truck = self.create_registered_driver_shift()
        waiting_loading = DowntimeReason.objects.get(name='Ожидание погрузки')
        event = DowntimeEvent.objects.create(
            equipment=truck,
            employee=self.employee,
            reason=waiting_loading,
            started_at=timezone.now() - timedelta(minutes=2),
        )
        unloading_wait = DowntimeReason.objects.get(name='Ожидание разгрузки СКДР')

        response = self.client.post(
            reverse('driver_downtime_action'),
            data=json.dumps({'action': 'start', 'reason_id': unloading_wait.id}),
            content_type='application/json',
            HTTP_HOST='localhost',
            HTTP_ACCEPT='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )

        self.assertEqual(response.status_code, 409)
        event.refresh_from_db()
        self.assertEqual(event.reason, waiting_loading)
        self.assertIsNone(event.ended_at)

    def test_driver_downtime_reference_change_is_visible_after_server_refresh(self):
        self.create_registered_driver_shift()
        DowntimeReason.objects.all().update(show_for_truck_driver=False)
        DowntimeReason.objects.create(
            name='Тест водитель ожидание погрузки',
            short_label='Погрузка',
            show_for_truck_driver=True,
        )

        initial_response = self.client.get('/driver/?tab=downtimes', HTTP_HOST='localhost')
        new_reason = DowntimeReason.objects.create(
            name='Тест водитель климатические условия',
            short_label='Погода',
            show_for_truck_driver=True,
            sort_order=30,
        )
        refreshed_response = self.client.get(
            '/driver/?tab=downtimes&_driver_refresh=1',
            HTTP_HOST='localhost',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )

        self.assertContains(initial_response, 'Погрузка')
        self.assertNotContains(initial_response, 'Погода')
        self.assertContains(refreshed_response, f'data-driver-downtime-reason-id="{new_reason.id}"')
        self.assertContains(refreshed_response, 'Погода')
        self.assertContains(refreshed_response, 'window.applyOperationalStateRefresh')
        self.assertTrue(
            OperationalStateEvent.objects.filter(
                event_type='reference_changed',
                object_type='DowntimeReason',
                object_id=str(new_reason.id),
            ).exists()
        )

    def test_trip_becomes_carryover_when_loading_and_unloading_shift_types_differ(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        rock = RockType.objects.create(name='Скальная порода', density='2.6000', loosening_factor='1.5000')
        dump_point = DumpPoint.objects.create(name='ККД')
        dormitory = Dormitory.objects.create(number='5')
        block = DormitoryBlock.objects.create(dormitory=dormitory, name='Блок 1')
        section = DormitorySection.objects.create(block=block, name='А')
        self.assign_driver_work(truck, shift_type='night')
        excavator_operator = Employee.objects.create(full_name='Тестовый машинист')
        loading_shift = EmployeeShift.objects.create(
            employee=excavator_operator,
            shift_type='day',
            equipment=excavator,
            opened_at=timezone.now(),
            closed_at=timezone.now(),
        )

        self.client.post('/', {'access_code': '2000'}, follow=True, HTTP_HOST='localhost')
        self.client.post(
            '/driver/registration/',
            {'dormitory_section': section.id},
            follow=True,
            HTTP_HOST='localhost',
        )
        self.client.post(
            '/driver/shift/',
            {'shift_type': 'night', 'truck': truck.id, 'start_fuel': '100', 'start_mileage': '2500', 'start_engine_hours': '700'},
            follow=True,
            HTTP_HOST='localhost',
        )
        trip = Trip.objects.create(
            excavator=excavator,
            truck=truck,
            excavator_operator=excavator_operator,
            loading_shift=loading_shift,
            rock_type=rock,
            dump_point=dump_point,
            status=TripStatus.ACTIVE,
            volume_m3='57.00',
        )

        self.client.post(
            f'/driver/trip/{trip.id}/complete/',
            {'client_action_id': 'driver-unload-carryover-1'},
            follow=True,
            HTTP_HOST='localhost',
        )
        trip.refresh_from_db()

        self.assertEqual(trip.status, TripStatus.COMPLETED)
        self.assertTrue(trip.is_carryover)
        self.assertEqual(trip.unloading_shift.shift_type, 'night')

    def test_trip_volume_and_tonnage_are_calculated_from_capacity_rule_and_density(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck_model = EquipmentModel.objects.create(
            equipment_type=truck_type,
            name='БЕЛАЗ тест',
            body_volume_m3='40.00',
        )
        truck = Equipment.objects.create(equipment_type=truck_type, model=truck_model, garage_number='10')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        rock = RockType.objects.create(name='Скальная порода', density='2.50', loosening_factor='1.5000')
        dump_point = DumpPoint.objects.create(name='ККД')
        excavator_role = Role.objects.create(code='excavator_operator', name='Машинист экскаватора')
        excavator_operator = Employee.objects.create(
            full_name='Тестовый машинист',
            status=Employee.Status.ACTIVE,
            is_active=True,
        )
        excavator_access = EmployeeAccess.objects.create(
            employee=excavator_operator,
            role=excavator_role,
            access_code='3000',
            is_active=True,
            status=EmployeeAccess.Status.ACTIVATED,
        )
        driver = Employee.objects.create(full_name='Тестовый водитель')
        driver_shift = EmployeeShift.objects.create(
            employee=driver,
            shift_type='day',
            equipment=truck,
            opened_at=timezone.now(),
        )
        EmployeeShift.objects.create(
            employee=excavator_operator,
            shift_type='day',
            equipment=excavator,
            opened_at=timezone.now(),
        )
        assignment = HaulAssignment.objects.create(truck=truck, excavator=excavator, status=AssignmentStatus.ACCEPTED)
        TruckCapacityRule.objects.create(equipment_model=truck_model, rock_type=rock, volume_m3='38.00')

        operator_client = self.client_class(HTTP_HOST='localhost')
        operator_session = operator_client.session
        operator_session['employee_access_id'] = excavator_access.id
        operator_session.save()
        operator_client.post(
            '/excavator/work/',
            {
                'client_action_id': 'legacy-capacity-trip-create-1',
                'assignment': assignment.id,
                'rock_type': rock.id,
                'dump_point': dump_point.id,
            },
            follow=True,
            HTTP_HOST='localhost',
        )
        trip = Trip.objects.get()

        self.assertEqual(trip.status, TripStatus.LOADED_WAITING_UNLOAD)
        self.assertEqual(trip.volume_m3, Decimal('38.00'))
        self.assertEqual(trip.tonnage, Decimal('95.00'))

        from trips.views import finalize_trip_unloaded

        finalize_trip_unloaded(
            trip,
            driver=driver,
            unloading_shift=driver_shift,
        )
        trip.refresh_from_db()

        self.assertEqual(trip.status, TripStatus.COMPLETED)
        self.assertEqual(trip.volume_m3, Decimal('38.00'))
        self.assertEqual(trip.tonnage, Decimal('95.00'))

    def test_dispatcher_can_see_volume_report(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        rock = RockType.objects.create(name='Скальная порода', density='2.6000', loosening_factor='1.5000')
        dump_point = DumpPoint.objects.create(name='ККД')
        dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
        dispatcher = Employee.objects.create(full_name='Тестовый диспетчер')
        EmployeeAccess.objects.create(employee=dispatcher, role=dispatcher_role, access_code='5000')
        Trip.objects.create(
            excavator=excavator,
            truck=truck,
            rock_type=rock,
            dump_point=dump_point,
            status=TripStatus.COMPLETED,
            volume_m3='57.00',
            completed_at=timezone.now(),
        )

        response = self.client.post('/', {'access_code': '5000'}, follow=True, HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Диспетчерский пульт')

        report_response = self.client.get('/reports/volume/', HTTP_HOST='localhost')
        self.assertEqual(report_response.status_code, 200)
        self.assertContains(report_response, 'Отчет по объемам')
        self.assertContains(report_response, '57')

        export_response = self.client.get('/reports/volume/export/', HTTP_HOST='localhost')
        self.assertEqual(export_response.status_code, 200)
        self.assertEqual(
            export_response['Content-Type'],
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )

    def test_dispatcher_can_open_mining_volumes_dashboard_and_export_it(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        rock = RockType.objects.create(name='Скальная порода', density='2.6000', loosening_factor='1.5000')
        dump_point = DumpPoint.objects.create(name='ККД')
        dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
        dispatcher = Employee.objects.create(full_name='Тестовый диспетчер')
        EmployeeAccess.objects.create(employee=dispatcher, role=dispatcher_role, access_code='5000')
        EmployeeShift.objects.create(employee=dispatcher, shift_type='day', opened_at=timezone.now(), opened_by=dispatcher)
        Trip.objects.create(
            excavator=excavator,
            truck=truck,
            rock_type=rock,
            dump_point=dump_point,
            loading_horizon='245',
            loading_block='7',
            status=TripStatus.COMPLETED,
            planned_volume_m3='100.00',
            volume_m3='57.00',
            tonnage='142.50',
            completed_at=timezone.now(),
        )

        self.client.post('/', {'access_code': '5000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.get('/dispatcher/mining-volumes/', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Горные объемы')
        self.assertContains(response, '57')
        self.assertContains(response, 'ККД')

        export_response = self.client.get('/dispatcher/mining-volumes/export/', HTTP_HOST='localhost')
        workbook = load_workbook(BytesIO(export_response.content))
        values = [
            cell
            for row in workbook.active.iter_rows(values_only=True)
            for cell in row
            if cell not in {None, ''}
        ]

        self.assertEqual(export_response.status_code, 200)
        self.assertEqual(
            export_response['Content-Type'],
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        self.assertIn('Горные объемы диспетчера', values)
        self.assertIn('ККД', values)

    def test_dispatcher_can_open_transport_dashboard_and_export_it(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='15')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        rock = RockType.objects.create(name='Скальная порода', density='2.6000', loosening_factor='1.5000')
        dump_point = DumpPoint.objects.create(name='ККД')
        driver = Employee.objects.create(full_name='Водитель автотранспорта MVP')
        dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
        dispatcher = Employee.objects.create(full_name='Тестовый диспетчер')
        EmployeeAccess.objects.create(employee=dispatcher, role=dispatcher_role, access_code='5010')
        selected_date = timezone.localdate()
        opened_at = timezone.make_aware(datetime.combine(selected_date, datetime.min.time().replace(hour=8)))
        closed_at = timezone.make_aware(datetime.combine(selected_date, datetime.min.time().replace(hour=12)))
        EmployeeShift.objects.create(
            employee=driver,
            shift_type='day',
            equipment=truck,
            start_fuel=Decimal('100.00'),
            end_fuel=Decimal('80.00'),
            start_mileage=Decimal('2500.00'),
            end_mileage=Decimal('2600.00'),
            start_engine_hours=Decimal('700.00'),
            end_engine_hours=Decimal('712.00'),
            opened_at=opened_at,
            closed_at=closed_at,
        )
        Trip.objects.create(
            excavator=excavator,
            truck=truck,
            rock_type=rock,
            dump_point=dump_point,
            status=TripStatus.COMPLETED,
            volume_m3='57.00',
            tonnage='142.50',
            completed_at=closed_at,
        )

        self.client.post('/', {'access_code': '5010'}, follow=True, HTTP_HOST='localhost')
        response = self.client.get(
            '/dispatcher/transport/',
            {'date': selected_date.isoformat()},
            HTTP_HOST='localhost',
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Автотранспорт')
        self.assertContains(response, '15')
        self.assertContains(response, 'Водитель автотранспорта MVP')
        self.assertContains(response, '20,0')

        export_response = self.client.get(
            '/dispatcher/transport/export/',
            {'date': selected_date.isoformat()},
            HTTP_HOST='localhost',
        )
        workbook = load_workbook(BytesIO(export_response.content))
        values = [
            cell
            for row in workbook.active.iter_rows(values_only=True)
            for cell in row
            if cell not in {None, ''}
        ]

        self.assertEqual(export_response.status_code, 200)
        self.assertEqual(
            export_response['Content-Type'],
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        self.assertIn('Автотранспорт диспетчера', values)
        self.assertIn('15', values)
        self.assertIn('Водитель автотранспорта MVP', values)

    def test_dispatcher_transport_legacy_night_trip_survives_all_night_filters_on_page_and_excel(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='LEGACY-15')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='LEGACY-1')
        rock = RockType.objects.create(name='Руда legacy')
        dump_point = DumpPoint.objects.create(name='ККД legacy')
        dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
        dispatcher = Employee.objects.create(full_name='Диспетчер legacy')
        EmployeeAccess.objects.create(employee=dispatcher, role=dispatcher_role, access_code='5011')
        production_date = datetime(2026, 7, 23).date()
        completed_at = datetime(2026, 7, 24, 1, 30, tzinfo=ZoneInfo('Asia/Vladivostok'))
        Trip.objects.create(
            excavator=excavator,
            truck=truck,
            rock_type=rock,
            dump_point=dump_point,
            status=TripStatus.COMPLETED,
            volume_m3='41.00',
            tonnage='102.50',
            completed_at=completed_at,
            unloading_shift=None,
        )
        self.client.post('/', {'access_code': '5011'}, follow=True, HTTP_HOST='localhost')

        def page_trip_count(shift_type):
            response = self.client.get(
                '/dispatcher/transport/',
                {'date': production_date.isoformat(), 'shift_type': shift_type},
                HTTP_HOST='localhost',
            )
            self.assertEqual(response.status_code, 200)
            return response.context['kpis']['trips']

        def excel_trip_count(shift_type):
            response = self.client.get(
                '/dispatcher/transport/export/',
                {'date': production_date.isoformat(), 'shift_type': shift_type},
                HTTP_HOST='localhost',
            )
            self.assertEqual(response.status_code, 200)
            workbook = load_workbook(BytesIO(response.content), data_only=True)
            values = {
                row[0]: row[1]
                for row in workbook.active.iter_rows(min_row=1, max_col=2, values_only=True)
                if row[0]
            }
            return values['Рейсы']

        self.assertEqual(page_trip_count(''), 1)
        self.assertEqual(page_trip_count('day'), 0)
        self.assertEqual(page_trip_count('night'), 1)
        self.assertEqual(excel_trip_count(''), 1)
        self.assertEqual(excel_trip_count('day'), 0)
        self.assertEqual(excel_trip_count('night'), 1)

    def test_control_instant_appears_on_production_date_pages_and_excel(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='КОНТРОЛЬ-15')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='КОНТРОЛЬ-1')
        rock = RockType.objects.create(name='Руда контроль 01:30')
        dump_point = DumpPoint.objects.create(name='ККД контроль 01:30')
        dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
        dispatcher = Employee.objects.create(full_name='Диспетчер контроль 01:30')
        EmployeeAccess.objects.create(employee=dispatcher, role=dispatcher_role, access_code='5012')
        control_instant = datetime(2026, 7, 24, 1, 30, tzinfo=ZoneInfo('Asia/Vladivostok'))
        production_date = datetime(2026, 7, 23).date()
        trip = Trip.objects.create(
            excavator=excavator,
            truck=truck,
            rock_type=rock,
            dump_point=dump_point,
            status=TripStatus.COMPLETED,
            volume_m3='43.00',
            completed_at=control_instant,
        )
        reason = DowntimeReason.objects.create(
            name='Простой контроль 01:30',
            equipment_type=excavator_type,
        )
        DowntimeEvent.objects.create(
            equipment=excavator,
            employee=dispatcher,
            reason=reason,
            started_at=control_instant,
        )
        action = DispatcherActionLog.objects.create(
            actor=dispatcher,
            action_type=DispatcherActionType.COMPLETE_TRIP,
            trip=trip,
            target_summary='Действие контроль 01:30',
        )
        DispatcherActionLog.objects.filter(pk=action.pk).update(created_at=control_instant)
        self.client.post('/', {'access_code': '5012'}, follow=True, HTTP_HOST='localhost')

        query = {'date': production_date.isoformat()}
        mining_page = self.client.get(
            '/dispatcher/mining-volumes/',
            {**query, 'shift_type': 'night'},
            HTTP_HOST='localhost',
        )
        downtime_page = self.client.get('/dispatcher/downtimes/', query, HTTP_HOST='localhost')
        shift_log_page = self.client.get('/dispatcher/shift-log/', query, HTTP_HOST='localhost')

        self.assertEqual(mining_page.context['kpis']['trips'], 1)
        self.assertEqual(downtime_page.context['kpis']['events'], 1)
        self.assertEqual(shift_log_page.context['kpis']['trips'], 1)
        self.assertEqual(shift_log_page.context['kpis']['downtimes'], 1)
        self.assertEqual(shift_log_page.context['kpis']['actions'], 1)

        for url, marker in (
            ('/dispatcher/mining-volumes/export/', 'ККД контроль 01:30'),
            ('/dispatcher/downtimes/export/', 'Простой контроль 01:30'),
            ('/dispatcher/shift-log/export/', 'Действие контроль 01:30'),
        ):
            export = self.client.get(url, query, HTTP_HOST='localhost')
            self.assertEqual(export.status_code, 200)
            workbook = load_workbook(BytesIO(export.content), data_only=True)
            values = {
                cell
                for row in workbook.active.iter_rows(values_only=True)
                for cell in row
                if cell not in {None, ''}
            }
            self.assertIn(marker, values)

    def test_dispatcher_transport_separates_same_truck_by_unloading_shift(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='15')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        rock = RockType.objects.create(name='Скальная порода', density='2.6000', loosening_factor='1.5000')
        dump_point = DumpPoint.objects.create(name='ККД')
        day_driver = Employee.objects.create(full_name='Водитель день')
        night_driver = Employee.objects.create(full_name='Водитель ночь')
        dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
        dispatcher = Employee.objects.create(full_name='Тестовый диспетчер')
        EmployeeAccess.objects.create(employee=dispatcher, role=dispatcher_role, access_code='5011')
        selected_date = timezone.localdate()
        day_opened = timezone.make_aware(datetime.combine(selected_date, datetime.min.time().replace(hour=7)))
        night_opened = timezone.make_aware(datetime.combine(selected_date, datetime.min.time().replace(hour=19)))
        day_shift = EmployeeShift.objects.create(
            employee=day_driver,
            shift_type='day',
            equipment=truck,
            opened_at=day_opened,
            closed_at=day_opened + timedelta(hours=12),
        )
        night_shift = EmployeeShift.objects.create(
            employee=night_driver,
            shift_type='night',
            equipment=truck,
            opened_at=night_opened,
            closed_at=night_opened + timedelta(hours=12),
        )
        for shift, volumes in ((day_shift, ('47.00', '47.00')), (night_shift, ('47.00', '57.00'))):
            for index, volume in enumerate(volumes):
                completed_at = shift.opened_at + timedelta(minutes=index + 1)
                if shift == night_shift and index == 1:
                    completed_at = night_shift.opened_at + timedelta(hours=6, minutes=30)
                Trip.objects.create(
                    excavator=excavator,
                    truck=truck,
                    rock_type=rock,
                    dump_point=dump_point,
                    unloading_shift=shift,
                    status=TripStatus.COMPLETED,
                    volume_m3=volume,
                    tonnage='100.00',
                    completed_at=completed_at,
                )

        self.client.post('/', {'access_code': '5011'}, follow=True, HTTP_HOST='localhost')
        all_response = self.client.get(
            f'/dispatcher/transport/?date={selected_date:%Y-%m-%d}',
            HTTP_HOST='localhost',
        )
        day_response = self.client.get(
            f'/dispatcher/transport/?date={selected_date:%Y-%m-%d}&shift_type=day',
            HTTP_HOST='localhost',
        )
        night_response = self.client.get(
            f'/dispatcher/transport/?date={selected_date:%Y-%m-%d}&shift_type=night',
            HTTP_HOST='localhost',
        )
        next_date_response = self.client.get(
            f'/dispatcher/transport/?date={selected_date + timedelta(days=1):%Y-%m-%d}',
            HTTP_HOST='localhost',
        )

        self.assertEqual(all_response.context['kpis']['trips'], 4)
        self.assertEqual(all_response.context['kpis']['volume'], '198')
        self.assertEqual([row['trips'] for row in all_response.context['rows']], [2, 2])
        self.assertEqual(day_response.context['kpis']['trips'], 2)
        self.assertEqual(day_response.context['kpis']['volume'], '94')
        self.assertEqual(night_response.context['kpis']['trips'], 2)
        self.assertEqual(night_response.context['kpis']['volume'], '104')
        self.assertEqual(next_date_response.context['kpis']['trips'], 0)
        self.assertEqual(next_date_response.context['kpis']['volume'], '0')

        export_response = self.client.get(
            f'/dispatcher/transport/export/?date={selected_date:%Y-%m-%d}',
            HTTP_HOST='localhost',
        )
        workbook = load_workbook(BytesIO(export_response.content), data_only=True)
        sheet_values = list(workbook.active.iter_rows(values_only=True))
        self.assertIn(('Рейсы', 4), [row[:2] for row in sheet_values])
        self.assertIn(('Объем', '198'), [row[:2] for row in sheet_values])

    def test_dispatcher_can_open_downtimes_dashboard_and_export_it(self):
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='6')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='34')
        dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
        dispatcher = Employee.objects.create(full_name='Тестовый диспетчер')
        EmployeeAccess.objects.create(employee=dispatcher, role=dispatcher_role, access_code='5020')
        critical_reason = DowntimeReason.objects.create(
            name='Аварийная поломка',
            equipment_type=excavator_type,
            is_critical=True,
        )
        waiting_reason = DowntimeReason.objects.get(name='Ожидание разгрузки')
        waiting_reason.equipment_type = truck_type
        waiting_reason.save(update_fields=['equipment_type'])
        selected_date = timezone.localdate()
        started_at = timezone.make_aware(datetime.combine(selected_date, datetime.min.time().replace(hour=9)))
        DowntimeEvent.objects.create(
            equipment=excavator,
            employee=dispatcher,
            reason=critical_reason,
            started_at=started_at,
            comment='Демо диагностика',
        )
        DowntimeEvent.objects.create(
            equipment=truck,
            employee=dispatcher,
            reason=waiting_reason,
            started_at=started_at,
            ended_at=started_at + timedelta(minutes=45),
        )

        self.client.post('/', {'access_code': '5020'}, follow=True, HTTP_HOST='localhost')
        response = self.client.get(
            '/dispatcher/downtimes/',
            {'date': selected_date.isoformat()},
            HTTP_HOST='localhost',
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Простои и отклонения')
        self.assertContains(response, 'Аварийная поломка')
        self.assertContains(response, '6')
        self.assertContains(response, '34')

        export_response = self.client.get(
            '/dispatcher/downtimes/export/',
            {'date': selected_date.isoformat()},
            HTTP_HOST='localhost',
        )
        workbook = load_workbook(BytesIO(export_response.content))
        values = [
            cell
            for row in workbook.active.iter_rows(values_only=True)
            for cell in row
            if cell not in {None, ''}
        ]

        self.assertEqual(export_response.status_code, 200)
        self.assertEqual(
            export_response['Content-Type'],
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        self.assertIn('Простои и отклонения диспетчера', values)
        self.assertIn('Аварийная поломка', values)
        self.assertIn('Экскаватор 6', values)

    def test_dispatcher_can_open_shift_log_and_export_it(self):
        excavator_type = EquipmentType.objects.create(name='Excavator')
        truck_type = EquipmentType.objects.create(name='Truck')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        rock = RockType.objects.create(name='Oxide')
        dump_point = DumpPoint.objects.create(name='KKD')
        dispatcher_role = Role.objects.create(code='dispatcher', name='Dispatcher')
        dispatcher = Employee.objects.create(full_name='Shift log dispatcher')
        driver = Employee.objects.create(full_name='Shift log driver')
        EmployeeAccess.objects.create(employee=dispatcher, role=dispatcher_role, access_code='5030')
        event_time = timezone.now()
        trip = Trip.objects.create(
            excavator=excavator,
            truck=truck,
            driver=driver,
            rock_type=rock,
            dump_point=dump_point,
            loading_horizon='245',
            loading_block='7',
            status=TripStatus.COMPLETED,
            volume_m3='57.00',
            tonnage='142.50',
            completed_at=event_time,
        )
        DispatcherActionLog.objects.create(
            actor=dispatcher,
            action_type=DispatcherActionType.COMPLETE_TRIP,
            trip=trip,
            target_summary='Trip 10 completed manually',
            reason='Shift reconciliation demo',
        )
        reason = DowntimeReason.objects.create(name='Shift log diagnostics', equipment_type=excavator_type, is_critical=True)
        DowntimeEvent.objects.create(
            equipment=excavator,
            employee=dispatcher,
            reason=reason,
            started_at=event_time,
            comment='Shift timeline check',
        )

        self.client.post('/', {'access_code': '5030'}, follow=True, HTTP_HOST='localhost')
        response = self.client.get('/dispatcher/shift-log/', HTTP_HOST='localhost')
        export_response = self.client.get('/dispatcher/shift-log/export/', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Trip 10 completed manually')
        self.assertContains(response, 'Shift log diagnostics')
        self.assertContains(response, 'Truck 10')
        self.assertEqual(
            export_response['Content-Type'],
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        workbook = load_workbook(BytesIO(export_response.content))
        values = [
            cell
            for row in workbook.active.iter_rows(values_only=True)
            for cell in row
            if cell not in {None, ''}
        ]
        self.assertIn('Журнал смены диспетчера', values)
        self.assertIn('Trip 10 completed manually', values)
        self.assertIn('Shift log diagnostics', values)

    def test_dispatcher_can_open_reports_center_and_export_it(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='15')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        rock = RockType.objects.create(name='Скальная порода', density='2.6000', loosening_factor='1.5000')
        dump_point = DumpPoint.objects.create(name='ККД')
        dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
        dispatcher = Employee.objects.create(full_name='Диспетчер отчетов')
        driver = Employee.objects.create(full_name='Водитель отчетов')
        EmployeeAccess.objects.create(employee=dispatcher, role=dispatcher_role, access_code='5040')
        selected_date = timezone.localdate()
        opened_at = timezone.make_aware(datetime.combine(selected_date, datetime.min.time().replace(hour=8)))
        closed_at = timezone.make_aware(datetime.combine(selected_date, datetime.min.time().replace(hour=12)))
        EmployeeShift.objects.create(
            employee=driver,
            shift_type='day',
            equipment=truck,
            start_fuel=Decimal('100.00'),
            end_fuel=Decimal('80.00'),
            start_mileage=Decimal('2500.00'),
            end_mileage=Decimal('2600.00'),
            start_engine_hours=Decimal('700.00'),
            end_engine_hours=Decimal('712.00'),
            opened_at=opened_at,
            closed_at=closed_at,
        )
        trip = Trip.objects.create(
            excavator=excavator,
            truck=truck,
            driver=driver,
            rock_type=rock,
            dump_point=dump_point,
            status=TripStatus.COMPLETED,
            planned_volume_m3='100.00',
            volume_m3='57.00',
            tonnage='142.50',
            completed_at=closed_at,
        )
        DispatcherActionLog.objects.create(
            actor=dispatcher,
            action_type=DispatcherActionType.COMPLETE_TRIP,
            trip=trip,
            target_summary='Отчетный рейс закрыт',
        )
        ReportTemplate.objects.create(
            name='Демо шаблон диспетчера',
            report_type=ReportType.SHIFT_VOLUME,
            columns=['truck', 'volume_m3'],
            created_by=dispatcher,
        )

        self.client.post('/', {'access_code': '5040'}, follow=True, HTTP_HOST='localhost')
        query = f'?date={selected_date.isoformat()}&shift_type=day'
        response = self.client.get(reverse('dispatcher_reports') + query, HTTP_HOST='localhost')
        export_response = self.client.get(reverse('dispatcher_reports_export') + query, HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Отчеты диспетчера')
        self.assertEqual(
            [tile['kind'] for tile in response.context['report_tiles']],
            ['shift-hourly-grid', 'shift-hourly-max', 'unloading-wait'],
        )
        self.assertEqual(response.context['kpis']['reports'], 3)
        self.assertContains(response, 'data-report-period>', count=1)
        self.assertContains(response, 'data-shift="day" aria-pressed="true"')
        self.assertContains(response, 'data-day-step=', count=2)
        self.assertContains(response, f'href="{escape(reverse("dispatcher_reports_export") + query)}"')
        initial = self.client.get(reverse('dispatcher_reports'), HTTP_HOST='localhost')
        self.assertContains(initial, 'data-shift="" aria-pressed="true"')
        initial_query = f'?date={initial.context["filters"]["date_value"]}&shift_type='
        for route in (
            'dispatcher_reports_export', 'dispatcher_shift_hourly_grid', 'dispatcher_shift_hourly_max',
            'dispatcher_unloading_wait',
        ):
            self.assertContains(initial, f'href="{escape(reverse(route) + initial_query)}"')
        self.assertContains(response, 'Часовая сетка смены')
        self.assertNotContains(response, 'Почасовая сводка смены')
        self.assertContains(response, 'Демо шаблон диспетчера')
        self.assertContains(response, 'Конструктор')
        grid_url = reverse('dispatcher_shift_hourly_grid') + query
        self.assertContains(response, f'href="{escape(grid_url)}"')
        grid = self.client.get(grid_url, HTTP_HOST='localhost')
        self.assertContains(grid, 'id="hourly-grid-table"')
        customer_url = reverse('dispatcher_shift_hourly_max') + query
        self.assertContains(response, f'href="{escape(customer_url)}"')
        self.assertContains(grid, f'href="{escape(customer_url)}"')
        customer = self.client.get(customer_url, HTTP_HOST='localhost')
        self.assertContains(customer, 'Скопировать для MAX')
        self.assertContains(customer, 'ИТОГО')
        self.assertNotContains(customer, 'name="correction_reason"')
        self.assertEqual(self.client.post(customer_url, HTTP_HOST='localhost').status_code, 405)
        self.assertContains(grid, reverse('dispatcher_shift_hourly_export'))
        self.assertContains(grid, reverse('dispatcher_reports'))
        for route in ('dispatcher_shift_trucks', 'dispatcher_shift_excavation', 'dispatcher_shift_hourly'):
            self.assertNotContains(grid, f'href="{reverse(route)}?')
        self.assertEqual(
            export_response['Content-Type'],
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        workbook = load_workbook(BytesIO(export_response.content))
        values = [
            cell
            for row in workbook.active.iter_rows(values_only=True)
            for cell in row
            if cell not in {None, ''}
        ]
        self.assertIn('Отчеты диспетчерской', values)
        first_column = [cell.value for cell in workbook.active['A'] if cell.value]
        titles = first_column[first_column.index('Отчет') + 1:first_column.index('Активные шаблоны')]
        self.assertEqual(titles, ['Часовая сетка смены', 'Почасовой для заказчика', 'Простои ККД и СКДР'])
        self.assertIn('Демо шаблон диспетчера', values)

        corrected = self.client.post(grid_url, {
            'trip_id': trip.pk, 'correction_reason': 'Проверка замера', 'volume_m3': '57.50',
        }, HTTP_HOST='localhost')
        self.assertRedirects(corrected, grid_url, fetch_redirect_response=False)
        trip.refresh_from_db()
        self.assertEqual(trip.volume_m3, Decimal('57.50'))

    def test_dispatcher_can_open_management_showcase_and_export_it(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='15')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        rock = RockType.objects.create(name='Скальная порода', density='2.6000', loosening_factor='1.5000')
        dump_point = DumpPoint.objects.create(name='ККД')
        dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
        dispatcher = Employee.objects.create(full_name='Диспетчер витрины')
        driver = Employee.objects.create(full_name='Водитель витрины')
        EmployeeAccess.objects.create(employee=dispatcher, role=dispatcher_role, access_code='5050')
        selected_date = timezone.localdate()
        opened_at = timezone.make_aware(datetime.combine(selected_date, datetime.min.time().replace(hour=8)))
        closed_at = timezone.make_aware(datetime.combine(selected_date, datetime.min.time().replace(hour=12)))
        EmployeeShift.objects.create(
            employee=driver,
            shift_type='day',
            equipment=truck,
            start_fuel=Decimal('100.00'),
            end_fuel=None,
            start_mileage=Decimal('2500.00'),
            end_mileage=None,
            start_engine_hours=Decimal('700.00'),
            end_engine_hours=None,
            opened_at=opened_at,
        )
        trip = Trip.objects.create(
            excavator=excavator,
            truck=truck,
            driver=driver,
            rock_type=rock,
            dump_point=dump_point,
            status=TripStatus.COMPLETED,
            planned_volume_m3='100.00',
            volume_m3='96.00',
            tonnage='240.00',
            loading_horizon='245',
            loading_block='7',
            completed_at=closed_at,
        )
        DispatcherActionLog.objects.create(
            actor=dispatcher,
            action_type=DispatcherActionType.COMPLETE_TRIP,
            trip=trip,
            target_summary='Рейс витрины закрыт',
        )
        reason = DowntimeReason.objects.create(name='Диагностика витрины', equipment_type=truck_type, is_critical=True)
        DowntimeEvent.objects.create(
            equipment=truck,
            employee=dispatcher,
            reason=reason,
            started_at=opened_at,
            comment='Проверка витрины',
        )

        self.client.post('/', {'access_code': '5050'}, follow=True, HTTP_HOST='localhost')
        response = self.client.get(
            '/dispatcher/management/',
            {'date': selected_date.isoformat()},
            HTTP_HOST='localhost',
        )
        export_response = self.client.get(
            '/dispatcher/management/export/',
            {'date': selected_date.isoformat()},
            HTTP_HOST='localhost',
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Витрина диспетчерской')
        self.assertContains(response, 'Итог смены')
        self.assertContains(response, 'Комплексы')
        self.assertContains(response, 'ККД')
        self.assertEqual(
            export_response['Content-Type'],
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        workbook = load_workbook(BytesIO(export_response.content))
        values = [
            cell
            for row in workbook.active.iter_rows(values_only=True)
            for cell in row
            if cell not in {None, ''}
        ]
        self.assertIn('Витрина диспетчерской', values)
        self.assertIn('Итог смены', values)
        self.assertIn('К-1', values)
        self.assertIn('ККД', values)

    def test_dispatcher_opens_control_panel_with_active_trips_and_pending_assignments(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        second_truck = Equipment.objects.create(equipment_type=truck_type, garage_number='11')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        rock = RockType.objects.create(name='Скальная порода', density='2.6000', loosening_factor='1.5000')
        dump_point = DumpPoint.objects.create(name='ККД')
        dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
        dispatcher = Employee.objects.create(full_name='Тестовый диспетчер')
        EmployeeAccess.objects.create(employee=dispatcher, role=dispatcher_role, access_code='5000')
        EmployeeShift.objects.create(employee=dispatcher, shift_type='day', opened_at=timezone.now(), opened_by=dispatcher)
        Trip.objects.create(
            excavator=excavator,
            truck=truck,
            rock_type=rock,
            dump_point=dump_point,
            status=TripStatus.ACTIVE,
            volume_m3='57.00',
        )
        HaulAssignment.objects.create(
            truck=second_truck,
            excavator=excavator,
            status=AssignmentStatus.PENDING,
        )
        HaulAssignment.objects.create(
            truck=truck,
            excavator=excavator,
            status=AssignmentStatus.ACCEPTED,
            accepted_at=timezone.now(),
        )

        response = self.client.post('/', {'access_code': '5000'}, follow=True, HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Диспетчерский пульт')
        self.assertContains(response, 'Активные рейсы')
        self.assertContains(response, 'Назначения ждут подтверждения')
        self.assertContains(response, 'Принятые назначения в работе')
        self.assertContains(response, '57')
        self.assertContains(response, 'Открыть отчет по объемам')
        self.assertContains(response, 'Суточный отчет заказчику')

    def test_dispatcher_control_panel_can_filter_by_truck(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        second_truck = Equipment.objects.create(equipment_type=truck_type, garage_number='11')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        rock = RockType.objects.create(name='Скальная порода', density='2.6000', loosening_factor='1.5000')
        dump_point = DumpPoint.objects.create(name='ККД')
        dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
        dispatcher = Employee.objects.create(full_name='Тестовый диспетчер')
        EmployeeAccess.objects.create(employee=dispatcher, role=dispatcher_role, access_code='5000')
        Trip.objects.create(
            excavator=excavator,
            truck=truck,
            rock_type=rock,
            dump_point=dump_point,
            status=TripStatus.ACTIVE,
            volume_m3='11.00',
        )
        Trip.objects.create(
            excavator=excavator,
            truck=second_truck,
            rock_type=rock,
            dump_point=dump_point,
            status=TripStatus.ACTIVE,
            volume_m3='22.00',
        )

        self.client.post('/', {'access_code': '5000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.get(f'/dispatcher/control/?truck={truck.id}', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '11')
        self.assertNotContains(response, '22,00')

    def test_dispatcher_control_panel_can_hide_accepted_assignments(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
        dispatcher = Employee.objects.create(full_name='Тестовый диспетчер')
        EmployeeAccess.objects.create(employee=dispatcher, role=dispatcher_role, access_code='5000')
        EmployeeShift.objects.create(employee=dispatcher, shift_type='day', opened_at=timezone.now(), opened_by=dispatcher)
        HaulAssignment.objects.create(
            truck=truck,
            excavator=excavator,
            status=AssignmentStatus.ACCEPTED,
            accepted_at=timezone.now(),
        )

        self.client.post('/', {'access_code': '5000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.get('/dispatcher/control/?show_accepted_assignments=0', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Принятых назначений в работе сейчас нет.')

    def test_dispatcher_cannot_change_complexes_without_open_shift(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
        dispatcher = Employee.objects.create(
            full_name='Тестовый диспетчер',
            status=Employee.Status.ACTIVE,
            is_active=True,
        )
        access = EmployeeAccess.objects.create(
            employee=dispatcher,
            role=dispatcher_role,
            access_code='5000',
            status=EmployeeAccess.Status.ACTIVATED,
            is_active=True,
        )
        ExcavatorPlacement.objects.create(excavator=excavator, zone=ExcavatorPlacement.Zone.INACTIVE)
        session = self.client.session
        session['employee_access_id'] = access.id
        session.save()

        response = self.client.post(
            '/dispatcher/control/truck/assign/',
            data=json.dumps({
                'action': 'assign',
                'truck_id': truck.id,
                'excavator_id': excavator.id,
            }),
            content_type='application/json',
            HTTP_HOST='localhost',
        )

        self.assertEqual(response.status_code, 409)
        self.assertFalse(HaulAssignment.objects.filter(truck=truck, excavator=excavator).exists())
        placement = ExcavatorPlacement.objects.get(excavator=excavator)
        self.assertEqual(placement.zone, ExcavatorPlacement.Zone.INACTIVE)

    def test_dispatcher_shift_metrics_follow_loading_shift_attribution(self):
        fixed_now = datetime(
            2026, 9, 21, 10, 0,
            tzinfo=ZoneInfo('Asia/Vladivostok'),
        )

        with patch('django.utils.timezone.now', return_value=fixed_now):
            truck_type = EquipmentType.objects.create(name='Самосвал')
            excavator_type = EquipmentType.objects.create(name='Экскаватор')
            old_truck = Equipment.objects.create(equipment_type=truck_type, garage_number='09')
            current_truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10')
            excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
            rock = RockType.objects.create(
                name='Скальная порода',
                density='2.6000',
                loosening_factor='1.5000',
            )
            dump_point = DumpPoint.objects.create(name='ККД')
            dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
            dispatcher = Employee.objects.create(full_name='Тестовый диспетчер')
            access = EmployeeAccess.objects.create(
                employee=dispatcher,
                role=dispatcher_role,
                access_code='5000',
            )
            old_operator = Employee.objects.create(full_name='Машинист прошлой смены')
            current_operator = Employee.objects.create(full_name='Машинист текущей смены')
            old_loading_shift = EmployeeShift.objects.create(
                employee=old_operator,
                shift_type='night',
                equipment=excavator,
                opened_at=fixed_now.replace(hour=19) - timedelta(days=1),
                closed_at=fixed_now.replace(hour=7),
            )
            current_loading_shift = EmployeeShift.objects.create(
                employee=current_operator,
                shift_type='day',
                equipment=excavator,
                opened_at=fixed_now.replace(hour=7),
            )
            EmployeeShift.objects.create(
                employee=dispatcher,
                shift_type='day',
                workplace_code='dispatcher',
                opened_at=fixed_now.replace(hour=7),
                opened_by=dispatcher,
            )
            Trip.objects.create(
                excavator=excavator,
                truck=old_truck,
                loading_shift=old_loading_shift,
                rock_type=rock,
                dump_point=dump_point,
                status=TripStatus.LOADED_WAITING_UNLOAD,
                volume_m3=Decimal('57.00'),
            )
            Trip.objects.create(
                excavator=excavator,
                truck=current_truck,
                loading_shift=current_loading_shift,
                rock_type=rock,
                dump_point=dump_point,
                status=TripStatus.LOADED_WAITING_UNLOAD,
                volume_m3=Decimal('22.00'),
            )
            session = self.client.session
            session['employee_access_id'] = access.id
            session.save()

            response = self.client.get('/dispatcher/control/', HTTP_HOST='localhost')

            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                response.context['dispatcher_dashboard']['dispatcher_kpis']['fact_tons'],
                '22',
            )

    def test_dispatcher_service_action_preserves_current_filters(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        second_truck = Equipment.objects.create(equipment_type=truck_type, garage_number='11')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        rock = RockType.objects.create(name='Скальная порода', density='2.6000', loosening_factor='1.5000')
        dump_point = DumpPoint.objects.create(name='ККД')
        dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
        dispatcher = Employee.objects.create(full_name='Тестовый диспетчер')
        EmployeeAccess.objects.create(employee=dispatcher, role=dispatcher_role, access_code='5000')
        EmployeeShift.objects.create(employee=dispatcher, shift_type='day', opened_at=timezone.now(), opened_by=dispatcher)
        target_trip = Trip.objects.create(
            excavator=excavator,
            truck=truck,
            rock_type=rock,
            dump_point=dump_point,
            status=TripStatus.ACTIVE,
            volume_m3='11.00',
        )
        Trip.objects.create(
            excavator=excavator,
            truck=second_truck,
            rock_type=rock,
            dump_point=dump_point,
            status=TripStatus.ACTIVE,
            volume_m3='22.00',
        )

        self.client.post('/', {'access_code': '5000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.post(
            f'/dispatcher/trips/{target_trip.id}/cancel/',
            {
                'reason': 'Фильтр должен сохраниться',
                'truck': str(truck.id),
                'show_active_trips': '1',
                'show_pending_assignments': '0',
                'show_accepted_assignments': '0',
            },
            follow=True,
            HTTP_HOST='localhost',
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.redirect_chain)
        self.assertTrue(
            response.redirect_chain[-1][0].endswith(
                f'/dispatcher/control/?truck={truck.id}&show_active_trips=1&show_pending_assignments=0&show_accepted_assignments=0'
            )
        )
        self.assertNotContains(response, '22,00')

    def test_dispatcher_sees_open_shifts_and_can_service_close_driver_shift(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        truck_model = EquipmentModel.objects.create(
            equipment_type=truck_type,
            name='БЕЛАЗ для служебного закрытия',
            fuel_capacity_limit_l=2000,
        )
        truck = Equipment.objects.create(
            equipment_type=truck_type,
            model=truck_model,
            garage_number='10',
        )
        dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
        driver_role, _ = Role.objects.get_or_create(code='driver', defaults={'name': 'Водитель самосвала'})
        dispatcher = Employee.objects.create(full_name='Тестовый диспетчер')
        driver = Employee.objects.create(full_name='Тестовый водитель')
        EmployeeAccess.objects.create(employee=dispatcher, role=dispatcher_role, access_code='5000')
        EmployeeAccess.objects.create(employee=driver, role=driver_role, access_code='2100')
        EmployeeShift.objects.create(
            employee=dispatcher,
            shift_type='day',
            workplace_code='dispatcher',
            opened_at=timezone.now(),
            opened_by=dispatcher,
        )
        shift = EmployeeShift.objects.create(
            employee=driver,
            shift_type='day',
            workplace_code='driver',
            equipment=truck,
            start_fuel='100.00',
            start_mileage='1000.00',
            start_engine_hours='100.00',
            opened_at=timezone.now(),
            opened_by=driver,
        )

        self.client.post('/', {'access_code': '5000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.get('/dispatcher/control/', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Незакрытые смены')
        self.assertContains(response, 'Тестовый водитель')
        self.assertContains(response, 'Водитель самосвала')
        self.assertContains(response, 'Закрыть служебно')

        close_response = self.client.post(
            f'/dispatcher/shifts/{shift.id}/service-close/',
            {
                'reason': 'Сотрудник не смог закрыть смену',
                'end_fuel': '90.00',
                'end_mileage': '1001.00',
                'end_engine_hours': '101.00',
            },
            follow=True,
            HTTP_HOST='localhost',
        )
        shift.refresh_from_db()

        self.assertEqual(close_response.status_code, 200)
        self.assertIsNotNone(shift.closed_at)
        self.assertTrue(shift.is_service_closed)
        self.assertEqual(shift.closed_by, dispatcher)
        self.assertContains(close_response, 'Открытых смен сейчас нет.')
        action = DispatcherActionLog.objects.get()
        self.assertEqual(action.actor, dispatcher)
        self.assertEqual(action.action_type, DispatcherActionType.SERVICE_CLOSE_SHIFT)
        self.assertEqual(action.reason, 'Сотрудник не смог закрыть смену')

    def test_manager_cannot_service_close_shift(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        manager_role = Role.objects.create(code='manager', name='Руководство')
        driver_role, _ = Role.objects.get_or_create(code='driver', defaults={'name': 'Водитель самосвала'})
        manager = Employee.objects.create(full_name='Тестовый руководитель')
        driver = Employee.objects.create(full_name='Тестовый водитель')
        EmployeeAccess.objects.create(employee=manager, role=manager_role, access_code='6000')
        EmployeeAccess.objects.create(employee=driver, role=driver_role, access_code='2101')
        shift = EmployeeShift.objects.create(
            employee=driver,
            shift_type='day',
            equipment=truck,
            opened_at=timezone.now(),
            opened_by=driver,
        )

        self.client.post('/', {'access_code': '6000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.post(
            f'/dispatcher/shifts/{shift.id}/service-close/',
            follow=True,
            HTTP_HOST='localhost',
        )
        shift.refresh_from_db()

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(shift.closed_at)
        self.assertFalse(shift.is_service_closed)

    def test_dispatcher_can_cancel_pending_assignment_from_control_panel(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
        dispatcher = Employee.objects.create(full_name='Тестовый диспетчер')
        EmployeeAccess.objects.create(employee=dispatcher, role=dispatcher_role, access_code='5000')
        EmployeeShift.objects.create(employee=dispatcher, shift_type='day', opened_at=timezone.now(), opened_by=dispatcher)
        assignment = HaulAssignment.objects.create(
            truck=truck,
            excavator=excavator,
            status=AssignmentStatus.PENDING,
        )

        self.client.post('/', {'access_code': '5000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.post(
            f'/dispatcher/assignments/{assignment.id}/cancel/',
            {'reason': 'Переназначение техники'},
            follow=True,
            HTTP_HOST='localhost',
        )
        assignment.refresh_from_db()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(assignment.status, AssignmentStatus.CANCELLED)
        self.assertIsNotNone(assignment.ended_at)
        self.assertContains(response, 'Ожидающих подтверждения назначений нет.')
        action = DispatcherActionLog.objects.get()
        self.assertEqual(action.action_type, DispatcherActionType.CANCEL_ASSIGNMENT)
        self.assertEqual(action.reason, 'Переназначение техники')

    def test_dispatcher_can_cancel_accepted_assignment_from_control_panel(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
        dispatcher = Employee.objects.create(full_name='Тестовый диспетчер')
        EmployeeAccess.objects.create(employee=dispatcher, role=dispatcher_role, access_code='5000')
        EmployeeShift.objects.create(employee=dispatcher, shift_type='day', opened_at=timezone.now(), opened_by=dispatcher)
        assignment = HaulAssignment.objects.create(
            truck=truck,
            excavator=excavator,
            status=AssignmentStatus.ACCEPTED,
            accepted_at=timezone.now(),
        )

        self.client.post('/', {'access_code': '5000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.post(
            f'/dispatcher/assignments/{assignment.id}/cancel/',
            follow=True,
            HTTP_HOST='localhost',
        )
        assignment.refresh_from_db()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(assignment.status, AssignmentStatus.ACCEPTED)
        self.assertIsNone(assignment.ended_at)
        self.assertTrue(
            HaulAssignment.objects.filter(
                truck=truck,
                status=AssignmentStatus.PENDING,
                action='release',
                ended_at__isnull=True,
            ).exists()
        )

    def test_dispatcher_can_service_complete_active_trip_from_control_panel(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        rock = RockType.objects.create(name='Скальная порода', density='2.6000', loosening_factor='1.5000')
        dump_point = DumpPoint.objects.create(name='ККД')
        dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
        driver_role, _ = Role.objects.get_or_create(code='driver', defaults={'name': 'Водитель самосвала'})
        dispatcher = Employee.objects.create(full_name='Тестовый диспетчер')
        driver = Employee.objects.create(full_name='Тестовый водитель')
        EmployeeAccess.objects.create(employee=dispatcher, role=dispatcher_role, access_code='5000')
        EmployeeAccess.objects.create(employee=driver, role=driver_role, access_code='2102')
        EmployeeShift.objects.create(employee=dispatcher, shift_type='day', opened_at=timezone.now(), opened_by=dispatcher)
        unloading_shift = EmployeeShift.objects.create(
            employee=driver,
            shift_type='day',
            equipment=truck,
            opened_at=timezone.now(),
            opened_by=driver,
        )
        trip = Trip.objects.create(
            excavator=excavator,
            truck=truck,
            rock_type=rock,
            dump_point=dump_point,
            status=TripStatus.ACTIVE,
            volume_m3='11.00',
        )

        self.client.post('/', {'access_code': '5000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.post(
            f'/dispatcher/trips/{trip.id}/complete/',
            {'reason': 'Водитель потерял связь'},
            follow=True,
            HTTP_HOST='localhost',
        )
        trip.refresh_from_db()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(trip.status, TripStatus.COMPLETED)
        self.assertEqual(trip.driver, driver)
        self.assertEqual(trip.unloading_shift, unloading_shift)
        self.assertIsNotNone(trip.completed_at)
        self.assertContains(response, 'Выполненных рейсов пока нет.', count=0)
        action = DispatcherActionLog.objects.get()
        self.assertEqual(action.action_type, DispatcherActionType.COMPLETE_TRIP)
        self.assertEqual(action.reason, 'Водитель потерял связь')

    def test_dispatcher_cannot_service_complete_active_trip_without_open_shift(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        rock = RockType.objects.create(name='Скальная порода', density='2.6000', loosening_factor='1.5000')
        dump_point = DumpPoint.objects.create(name='ККД')
        dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
        dispatcher = Employee.objects.create(full_name='Тестовый диспетчер')
        EmployeeAccess.objects.create(employee=dispatcher, role=dispatcher_role, access_code='5000')
        EmployeeShift.objects.create(employee=dispatcher, shift_type='day', opened_at=timezone.now(), opened_by=dispatcher)
        trip = Trip.objects.create(
            excavator=excavator,
            truck=truck,
            rock_type=rock,
            dump_point=dump_point,
            status=TripStatus.ACTIVE,
            volume_m3='11.00',
        )

        self.client.post('/', {'access_code': '5000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.post(
            f'/dispatcher/trips/{trip.id}/complete/',
            follow=True,
            HTTP_HOST='localhost',
        )
        trip.refresh_from_db()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(trip.status, TripStatus.ACTIVE)
        self.assertIsNone(trip.completed_at)

    def test_dispatcher_can_cancel_only_completed_trip_from_control_panel(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        rock = RockType.objects.create(name='Скальная порода', density='2.6000', loosening_factor='1.5000')
        dump_point = DumpPoint.objects.create(name='ККД')
        dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
        dispatcher = Employee.objects.create(full_name='Тестовый диспетчер')
        EmployeeAccess.objects.create(employee=dispatcher, role=dispatcher_role, access_code='5000')
        EmployeeShift.objects.create(employee=dispatcher, shift_type='day', opened_at=timezone.now(), opened_by=dispatcher)
        trip = Trip.objects.create(
            excavator=excavator,
            truck=truck,
            rock_type=rock,
            dump_point=dump_point,
            status=TripStatus.ACTIVE,
            volume_m3='11.00',
        )

        self.client.post('/', {'access_code': '5000'}, follow=True, HTTP_HOST='localhost')
        cancel_url = reverse('dispatcher_cancel_trip', args=[trip.pk])
        payload = {'reason': 'Ошибочно созданный рейс'}
        response = self.client.post(cancel_url, payload, HTTP_HOST='localhost', HTTP_ACCEPT='application/json')
        self.assertEqual(response.status_code, 409)
        trip.refresh_from_db()
        self.assertEqual(trip.status, TripStatus.ACTIVE)
        self.assertFalse(DispatcherActionLog.objects.exists())

        trip.status = TripStatus.COMPLETED
        trip.completed_at = timezone.now()
        trip.save(update_fields=['status', 'completed_at'])
        response = self.client.post(
            cancel_url,
            {**payload, 'completed_marker': trip.completed_at.isoformat()},
            HTTP_HOST='localhost',
            HTTP_ACCEPT='application/json',
        )
        trip.refresh_from_db()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'ok': True})
        self.assertEqual(trip.status, TripStatus.CANCELLED)
        action = DispatcherActionLog.objects.get()
        self.assertEqual(action.action_type, DispatcherActionType.CANCEL_TRIP)
        self.assertEqual(action.reason, 'Ошибочно созданный рейс')

    def test_volume_report_can_filter_by_loading_shift_type(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        rock = RockType.objects.create(name='Скальная порода', density='2.6000', loosening_factor='1.5000')
        dump_point = DumpPoint.objects.create(name='ККД')
        dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
        dispatcher = Employee.objects.create(full_name='Тестовый диспетчер')
        EmployeeAccess.objects.create(employee=dispatcher, role=dispatcher_role, access_code='5000')
        operator = Employee.objects.create(full_name='Машинист')
        closed_at = timezone.now()
        day_shift = EmployeeShift.objects.create(
            employee=operator,
            shift_type='day',
            opened_at=closed_at - timedelta(days=1),
            closed_at=closed_at - timedelta(hours=12),
        )
        night_shift = EmployeeShift.objects.create(
            employee=operator,
            shift_type='night',
            opened_at=closed_at - timedelta(hours=11),
            closed_at=closed_at,
        )
        Trip.objects.create(
            excavator=excavator,
            truck=truck,
            rock_type=rock,
            dump_point=dump_point,
            loading_shift=day_shift,
            status=TripStatus.COMPLETED,
            volume_m3='11.00',
            completed_at=timezone.now(),
        )
        Trip.objects.create(
            excavator=excavator,
            truck=truck,
            rock_type=rock,
            dump_point=dump_point,
            loading_shift=night_shift,
            status=TripStatus.COMPLETED,
            volume_m3='22.00',
            completed_at=timezone.now(),
        )

        self.client.post('/', {'access_code': '5000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.get('/reports/volume/?loading_shift_type=day', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '11')
        self.assertNotContains(response, '22,00')

    def test_volume_report_can_group_by_completed_hour_and_export_excel(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        rock = RockType.objects.create(name='Скальная порода', density='2.6000', loosening_factor='1.5000')
        dump_point = DumpPoint.objects.create(name='ККД')
        dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
        dispatcher = Employee.objects.create(full_name='Тестовый диспетчер')
        EmployeeAccess.objects.create(employee=dispatcher, role=dispatcher_role, access_code='5000')
        first_hour = timezone.make_aware(datetime(2026, 6, 17, 10, 15))
        second_hour = timezone.make_aware(datetime(2026, 6, 17, 11, 20))
        Trip.objects.create(
            excavator=excavator,
            truck=truck,
            rock_type=rock,
            dump_point=dump_point,
            status=TripStatus.COMPLETED,
            volume_m3='11.00',
            tonnage='25.00',
            completed_at=first_hour,
        )
        Trip.objects.create(
            excavator=excavator,
            truck=truck,
            rock_type=rock,
            dump_point=dump_point,
            status=TripStatus.COMPLETED,
            volume_m3='22.00',
            tonnage='50.00',
            completed_at=second_hour,
        )

        self.client.post('/', {'access_code': '5000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.get('/reports/volume/?group_by=completed_hour', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<th>Час выполнения рейса</th>', html=True)
        self.assertContains(response, 'первая MVP-замена старой формы')
        self.assertContains(response, '10:00')
        self.assertContains(response, '11:00')
        self.assertContains(response, '<th>Рейсы</th>', html=True)

        export_response = self.client.get('/reports/volume/export/?group_by=completed_hour', HTTP_HOST='localhost')
        workbook = load_workbook(BytesIO(export_response.content))
        values = [
            cell
            for row in workbook.active.iter_rows(values_only=True)
            for cell in row
            if cell not in {None, ''}
        ]

        self.assertEqual(export_response.status_code, 200)
        self.assertIn('Час выполнения рейса', values)
        self.assertIn('10:00', values)
        self.assertIn('11:00', values)
        self.assertIn('Итого', values)

    def test_volume_report_uses_selected_report_template_columns(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        rock = RockType.objects.create(name='Скальная порода', density='2.6000', loosening_factor='1.5000')
        dump_point = DumpPoint.objects.create(name='ККД')
        dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
        dispatcher = Employee.objects.create(full_name='Тестовый диспетчер')
        EmployeeAccess.objects.create(employee=dispatcher, role=dispatcher_role, access_code='5000')
        template = ReportTemplate.objects.create(
            name='Короткий отчет',
            report_type=ReportType.SHIFT_VOLUME,
            columns=['truck', 'planned_volume_m3', 'volume_m3', 'deviation_m3', 'plan_completion_percent'],
        )
        Trip.objects.create(
            excavator=excavator,
            truck=truck,
            rock_type=rock,
            dump_point=dump_point,
            status=TripStatus.COMPLETED,
            planned_volume_m3='10.00',
            volume_m3='11.00',
            completed_at=timezone.now(),
        )

        self.client.post('/', {'access_code': '5000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.get(f'/reports/volume/?template={template.id}', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<th>Самосвал</th>', html=True)
        self.assertContains(response, '<th>План, м3</th>', html=True)
        self.assertContains(response, '<th>Объем, м3</th>', html=True)
        self.assertContains(response, '<th>Отклонение, м3</th>', html=True)
        self.assertContains(response, '<th>Выполнение, %</th>', html=True)
        self.assertNotContains(response, '<th>Экскаватор</th>', html=True)
        self.assertContains(response, '11')
        self.assertContains(response, '1,00')
        self.assertContains(response, '110,00')

        export_response = self.client.get(f'/reports/volume/export/?template={template.id}', HTTP_HOST='localhost')
        workbook = load_workbook(BytesIO(export_response.content))
        values = [
            cell
            for row in workbook.active.iter_rows(values_only=True)
            for cell in row
            if cell not in {None, ''}
        ]

        self.assertEqual(export_response.status_code, 200)
        self.assertIn('Отклонение, м3', values)
        self.assertIn('Выполнение, %', values)
        self.assertIn(Decimal('1.00'), values)
        self.assertIn(Decimal('110.00'), values)

    def test_dispatcher_can_create_report_template_in_builder(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        second_truck = Equipment.objects.create(equipment_type=truck_type, garage_number='11')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        rock = RockType.objects.create(name='Скальная порода', density='2.6000', loosening_factor='1.5000')
        dump_point = DumpPoint.objects.create(name='ККД')
        dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
        dispatcher = Employee.objects.create(full_name='Тестовый диспетчер')
        EmployeeAccess.objects.create(employee=dispatcher, role=dispatcher_role, access_code='5000')
        Trip.objects.create(
            excavator=excavator,
            truck=truck,
            rock_type=rock,
            dump_point=dump_point,
            status=TripStatus.COMPLETED,
            volume_m3='11.00',
            completed_at=timezone.now(),
        )
        Trip.objects.create(
            excavator=excavator,
            truck=second_truck,
            rock_type=rock,
            dump_point=dump_point,
            status=TripStatus.COMPLETED,
            volume_m3='22.00',
            completed_at=timezone.now(),
        )

        self.client.post('/', {'access_code': '5000'}, follow=True, HTTP_HOST='localhost')
        builder_response = self.client.get('/reports/templates/', HTTP_HOST='localhost')

        self.assertEqual(builder_response.status_code, 200)
        self.assertContains(builder_response, 'Конструктор шаблонов отчетов')

        create_response = self.client.post(
            '/reports/templates/',
            {
                'name': 'Шаблон для заказчика',
                'columns': ['truck', 'volume_m3'],
                'column_label_truck': 'БелАЗ',
                'column_label_volume_m3': 'Факт, м3',
                'group_by': 'truck',
                'truck': str(truck.id),
                'is_active': 'on',
            },
            follow=True,
            HTTP_HOST='localhost',
        )
        template = ReportTemplate.objects.get(name='Шаблон для заказчика')

        self.assertEqual(create_response.status_code, 200)
        self.assertEqual(template.report_type, ReportType.SHIFT_VOLUME)
        self.assertEqual(template.columns, ['truck', 'volume_m3'])
        self.assertEqual(template.column_labels, {'truck': 'БелАЗ', 'volume_m3': 'Факт, м3'})
        self.assertEqual(template.filters, {'truck': str(truck.id)})
        self.assertEqual(template.group_by, 'truck')
        self.assertEqual(template.created_by, dispatcher)
        self.assertEqual(template.updated_by, dispatcher)

        report_response = self.client.get(f'/reports/volume/?template={template.id}', HTTP_HOST='localhost')

        self.assertEqual(report_response.status_code, 200)
        self.assertContains(report_response, '<th>БелАЗ</th>', html=True)
        self.assertContains(report_response, '<th>Факт, м3</th>', html=True)
        self.assertContains(report_response, '<th>Тоннаж</th>', html=True)
        self.assertContains(report_response, '<th>Рейсы</th>', html=True)
        self.assertNotContains(report_response, '<th>Экскаватор</th>', html=True)
        self.assertContains(report_response, '11')
        self.assertNotContains(report_response, '22,00')

        export_response = self.client.get(f'/reports/volume/export/?template={template.id}', HTTP_HOST='localhost')
        workbook = load_workbook(BytesIO(export_response.content))
        sheet = workbook.active
        values = [
            cell
            for row in sheet.iter_rows(values_only=True)
            for cell in row
            if cell not in {None, ''}
        ]

        self.assertEqual(export_response.status_code, 200)
        self.assertIn('Отчет по объемам', values)
        self.assertIn('Шаблон для заказчика', values)
        self.assertIn('БелАЗ', values)
        self.assertIn('Факт, м3', values)
        self.assertIn('Итого', values)
        self.assertNotIn(Decimal('22.00'), values)

    def test_dispatcher_can_open_customer_daily_report_and_export_it(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        rock = RockType.objects.create(name='Первичная сульфидная')
        dump_point = DumpPoint.objects.create(name='ККД')
        dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
        dispatcher = Employee.objects.create(full_name='Тестовый диспетчер')
        EmployeeAccess.objects.create(employee=dispatcher, role=dispatcher_role, access_code='5000')
        operator = Employee.objects.create(full_name='Машинист')
        report_date = datetime(2026, 6, 17, 10, 0)
        report_datetime = timezone.make_aware(report_date)
        previous_datetime = report_datetime - timedelta(days=1)
        loading_shift = EmployeeShift.objects.create(
            employee=operator,
            shift_type='day',
            equipment=excavator,
            opened_at=report_datetime,
            closed_at=report_datetime + timedelta(hours=1),
        )
        Trip.objects.create(
            excavator=excavator,
            truck=truck,
            rock_type=rock,
            dump_point=dump_point,
            loading_shift=loading_shift,
            status=TripStatus.COMPLETED,
            planned_volume_m3='7000.00',
            volume_m3='57.00',
            tonnage='142.50',
            loading_horizon='75',
            loading_block='52',
            transport_distance_km='3.10',
            downtime_text='зачистка забоя',
            note='ожидание разгрузки',
            completed_at=report_datetime,
        )
        previous_shift = EmployeeShift.objects.create(
            employee=operator,
            shift_type='day',
            equipment=excavator,
            opened_at=previous_datetime,
            closed_at=previous_datetime + timedelta(hours=1),
        )
        Trip.objects.create(
            excavator=excavator,
            truck=truck,
            rock_type=rock,
            dump_point=dump_point,
            loading_shift=previous_shift,
            status=TripStatus.COMPLETED,
            planned_volume_m3='1000.00',
            volume_m3='100.00',
            tonnage='250.00',
            loading_horizon='75',
            loading_block='52',
            transport_distance_km='3.10',
            completed_at=previous_datetime,
        )

        self.client.post('/', {'access_code': '5000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.get(
            f'/reports/customer-daily/?date={report_datetime:%Y-%m-%d}',
            HTTP_HOST='localhost',
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Суточный отчет заказчику')
        self.assertContains(response, 'Первичная сульфидная')
        self.assertContains(response, 'ККД')
        self.assertContains(response, '57')
        self.assertContains(response, '7000')
        self.assertContains(response, 'Отклонение')
        self.assertContains(response, '-6943')
        self.assertContains(response, '75')
        self.assertContains(response, '52')
        self.assertContains(response, '3,10')
        self.assertContains(response, 'зачистка забоя')
        self.assertContains(response, 'ожидание разгрузки')
        self.assertContains(response, 'С начала месяца')
        self.assertContains(response, '8000')
        self.assertContains(response, '157')
        self.assertContains(response, '-7843')
        self.assertContains(response, 'Сверка со старой Excel-формой заказчика')
        self.assertContains(response, 'Работа выемочного оборудования')
        self.assertContains(response, 'Средневзвешенное плечо')
        self.assertContains(response, 'Расчет выполненных работ по самосвалам')

        export_response = self.client.get(
            f'/reports/customer-daily/export/?date={report_datetime:%Y-%m-%d}',
            HTTP_HOST='localhost',
        )
        self.assertEqual(export_response.status_code, 200)
        self.assertEqual(
            export_response['Content-Type'],
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        workbook = load_workbook(BytesIO(export_response.content))
        self.assertIn('Сверка с Excel', workbook.sheetnames)
        reconciliation_values = [
            cell.value
            for row in workbook['Сверка с Excel'].iter_rows()
            for cell in row
        ]
        self.assertIn('Эталон для сверки: Отчет_Коппер. Рисорсез_Март.xlsx', reconciliation_values)
        self.assertIn('Работа выемочного оборудования', reconciliation_values)
        self.assertIn('Средневзвешенное плечо', reconciliation_values)

    def test_seed_demo_scenario_command_creates_ready_demo_data(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck_model = EquipmentModel.objects.create(equipment_type=truck_type, name='БЕЛАЗ тест')
        excavator_model = EquipmentModel.objects.create(equipment_type=excavator_type, name='Экскаватор тест')
        for garage_number in ('10', '11', '12'):
            Equipment.objects.create(
                equipment_type=truck_type,
                model=truck_model,
                garage_number=garage_number,
                is_active=True,
            )
        Equipment.objects.create(
            equipment_type=excavator_type,
            model=excavator_model,
            garage_number='1',
            is_active=True,
        )

        call_command('seed_demo_scenario')

        self.assertTrue(EmployeeAccess.objects.filter(access_code='200000', is_active=True).exists())
        self.assertTrue(EmployeeAccess.objects.filter(access_code='500000', is_active=True).exists())
        self.assertTrue(EmployeeAccess.objects.filter(access_code='600000', is_active=True).exists())
        self.assertTrue(EmployeeAccess.objects.filter(access_code='700000', is_active=True).exists())
        self.assertTrue(DriverPrimaryRegistration.objects.exists())
        self.assertTrue(EmployeeShift.objects.filter(closed_at__isnull=True).exists())
        self.assertTrue(HaulAssignment.objects.filter(status=AssignmentStatus.ACCEPTED).exists())
        self.assertTrue(Trip.objects.filter(status=TripStatus.LOADED_WAITING_UNLOAD).exists())
        self.assertTrue(DowntimeEvent.objects.filter(ended_at__isnull=True).exists())
        self.assertTrue(DowntimeEvent.objects.filter(ended_at__isnull=False).exists())
        self.assertTrue(DowntimeEvent.objects.filter(reason__is_critical=True, ended_at__isnull=True).exists())
        self.assertTrue(DowntimeEvent.objects.filter(reason__is_critical=False, ended_at__isnull=False).exists())
        self.assertTrue(ReportTemplate.objects.filter(name='Демо отчет по объемам', is_active=True).exists())
        self.assertTrue(PilotFeedback.objects.filter(title__startswith='Демо-замечание').exists())
        self.assertFalse(Equipment.objects.filter(garage_number__startswith='ДЕМО').exists())

    def test_seed_demo_scenario_reuses_reference_trucks_without_demo_trucks(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck_model = EquipmentModel.objects.create(equipment_type=truck_type, name='БЕЛАЗ тест')
        excavator_model = EquipmentModel.objects.create(equipment_type=excavator_type, name='Экскаватор тест')
        for garage_number in ('10', '11', '12'):
            Equipment.objects.create(
                equipment_type=truck_type,
                model=truck_model,
                garage_number=garage_number,
                is_active=True,
            )
        Equipment.objects.create(
            equipment_type=excavator_type,
            model=excavator_model,
            garage_number='1',
            is_active=True,
        )

        call_command('seed_demo_scenario')

        self.assertFalse(Equipment.objects.filter(garage_number__startswith='ДЕМО').exists())
        self.assertTrue(HaulAssignment.objects.filter(truck__garage_number='11', status=AssignmentStatus.PENDING).exists())
        self.assertTrue(Trip.objects.filter(truck__garage_number='12', status=TripStatus.COMPLETED).exists())

    def test_mechanic_opens_dashboard_and_creates_downtime_event(self):
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        rock = RockType.objects.create(name='Скальная порода', density='2.6000', loosening_factor='1.5000')
        dump_point = DumpPoint.objects.create(name='ККД')
        mechanic_role = Role.objects.create(code='mechanic', name='Механик')
        operator_role = Role.objects.create(code='excavator_operator', name='Машинист экскаватора')
        mechanic = Employee.objects.create(full_name='Тестовый механик')
        operator = Employee.objects.create(full_name='Тестовый машинист')
        EmployeeAccess.objects.create(employee=mechanic, role=mechanic_role, access_code='7000')
        EmployeeAccess.objects.create(employee=operator, role=operator_role, access_code='3000')
        trip = Trip.objects.create(
            excavator=excavator,
            truck=truck,
            rock_type=rock,
            dump_point=dump_point,
            excavator_operator=operator,
            status=TripStatus.ACTIVE,
            downtime_text='ожидание механика',
        )
        reason = DowntimeReason.objects.create(name='Тестовая диагностика механика', equipment_type=excavator_type, show_for_mechanic=True)

        login_response = self.client.post('/', {'access_code': '7000'}, follow=True, HTTP_HOST='localhost')
        dashboard_response = self.client.get('/mechanic/downtimes/', HTTP_HOST='localhost')
        create_response = self.client.post(
            f'/mechanic/downtimes/create/{trip.id}/',
            {
                f'trip_{trip.id}-reason': str(reason.id),
                f'trip_{trip.id}-comment': 'Выехали на диагностику',
            },
            follow=True,
            HTTP_HOST='localhost',
        )

        self.assertRedirects(login_response, '/mechanic/downtimes/', target_status_code=200)
        self.assertEqual(dashboard_response.status_code, 200)
        self.assertContains(dashboard_response, f'/mechanic/downtimes/create/{trip.id}/')
        self.assertEqual(create_response.status_code, 200)
        self.assertTrue(DowntimeEvent.objects.filter(equipment=excavator, ended_at__isnull=True).exists())
        event = DowntimeEvent.objects.get(equipment=excavator, ended_at__isnull=True)
        self.assertEqual(event.reason, reason)
        self.assertEqual(event.employee, mechanic)

    def test_mechanic_cannot_open_second_active_downtime_for_same_equipment(self):
        excavator_type = EquipmentType.objects.create(name='Excavator')
        truck_type = EquipmentType.objects.create(name='Truck')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        rock = RockType.objects.create(name='Rock')
        dump_point = DumpPoint.objects.create(name='Dump')
        mechanic_role = Role.objects.create(code='mechanic', name='Mechanic')
        Role.objects.create(code='excavator_operator', name='Operator')
        mechanic = Employee.objects.create(full_name='Mechanic MVP')
        operator = Employee.objects.create(full_name='Operator MVP')
        EmployeeAccess.objects.create(employee=mechanic, role=mechanic_role, access_code='7000')
        reason = DowntimeReason.objects.create(name='Diagnostics', equipment_type=excavator_type, show_for_mechanic=True)
        existing_reason = DowntimeReason.objects.create(name='Engine', equipment_type=excavator_type)
        DowntimeEvent.objects.create(
            equipment=excavator,
            employee=mechanic,
            reason=existing_reason,
            started_at=timezone.now() - timedelta(minutes=20),
        )
        trip = Trip.objects.create(
            excavator=excavator,
            truck=truck,
            rock_type=rock,
            dump_point=dump_point,
            excavator_operator=operator,
            status=TripStatus.ACTIVE,
            downtime_text='waiting mechanic',
        )

        self.client.post('/', {'access_code': '7000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.post(
            f'/mechanic/downtimes/create/{trip.id}/',
            {
                f'trip_{trip.id}-reason': str(reason.id),
                f'trip_{trip.id}-comment': 'second event',
            },
            follow=True,
            HTTP_HOST='localhost',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(DowntimeEvent.objects.filter(equipment=excavator, ended_at__isnull=True).count(), 1)

    def test_mechanic_can_close_open_downtime_event(self):
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        mechanic_role = Role.objects.create(code='mechanic', name='Механик')
        mechanic = Employee.objects.create(full_name='Тестовый механик')
        EmployeeAccess.objects.create(employee=mechanic, role=mechanic_role, access_code='7000')
        reason = DowntimeReason.objects.create(name='Тестовый текущий ремонт', equipment_type=excavator_type)
        event = DowntimeEvent.objects.create(
            equipment=excavator,
            employee=mechanic,
            reason=reason,
            started_at=timezone.now() - timedelta(minutes=25),
            comment='Проверка',
        )

        self.client.post('/', {'access_code': '7000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.post(
            f'/mechanic/downtimes/{event.id}/close/',
            follow=True,
            HTTP_HOST='localhost',
        )
        event.refresh_from_db()

        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(event.ended_at)
        self.assertFalse(DowntimeEvent.objects.filter(id=event.id, ended_at__isnull=True).exists())

    def test_mechanic_dashboard_shows_recent_closed_downtimes_with_duration(self):
        excavator_type = EquipmentType.objects.create(name='Excavator')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        mechanic_role = Role.objects.create(code='mechanic', name='Mechanic')
        mechanic = Employee.objects.create(full_name='Mechanic MVP')
        EmployeeAccess.objects.create(employee=mechanic, role=mechanic_role, access_code='7000')
        reason = DowntimeReason.objects.create(
            name='Hydraulics',
            equipment_type=excavator_type,
            show_for_mechanic=True,
        )
        DowntimeEvent.objects.create(
            equipment=excavator,
            employee=mechanic,
            reason=reason,
            started_at=timezone.now() - timedelta(hours=1, minutes=30),
            ended_at=timezone.now(),
            comment='Closed downtime',
        )

        self.client.post('/', {'access_code': '7000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.get('/mechanic/downtimes/', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Hydraulics')
        self.assertContains(response, 'Closed downtime')
        self.assertContains(response, '1 ч 30 мин')

    def test_downtime_daily_summary_page_and_excel_use_production_date_after_midnight(self):
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='СВОДКА-23')
        dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
        dispatcher = Employee.objects.create(full_name='Диспетчер сводки')
        EmployeeAccess.objects.create(employee=dispatcher, role=dispatcher_role, access_code='7099')
        reason = DowntimeReason.objects.create(
            name='Сводка после полуночи',
            equipment_type=excavator_type,
        )
        started_at = datetime(2026, 7, 24, 1, 30, tzinfo=ZoneInfo('Asia/Vladivostok'))
        DowntimeEvent.objects.create(
            equipment=excavator,
            employee=dispatcher,
            reason=reason,
            started_at=started_at,
            ended_at=started_at + timedelta(hours=1),
        )
        self.client.post('/', {'access_code': '7099'}, follow=True, HTTP_HOST='localhost')
        query = {'date_from': '2026-07-23', 'date_to': '2026-07-23'}

        page = self.client.get('/reports/downtimes/', query, HTTP_HOST='localhost')
        export = self.client.get('/reports/downtimes/export/', query, HTTP_HOST='localhost')

        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context['daily_summary'][0]['date'], datetime(2026, 7, 23).date())
        workbook = load_workbook(BytesIO(export.content), data_only=True)
        summary_dates = [
            workbook.active.cell(row=row, column=4).value
            for row in range(14, 25)
        ]
        self.assertIn('23.07.2026', summary_dates)
        self.assertNotIn('24.07.2026', summary_dates)

    def test_downtime_report_filters_open_events_and_exports_excel(self):
        excavator_type = EquipmentType.objects.create(name='Excavator')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        mechanic_role = Role.objects.create(code='mechanic', name='Mechanic')
        mechanic = Employee.objects.create(full_name='Mechanic MVP')
        EmployeeAccess.objects.create(employee=mechanic, role=mechanic_role, access_code='7000')
        open_reason = DowntimeReason.objects.create(name='Open diagnostics', equipment_type=excavator_type)
        closed_reason = DowntimeReason.objects.create(name='Closed repair', equipment_type=excavator_type)
        started_at = timezone.make_aware(datetime(2026, 6, 17, 9, 0))
        DowntimeEvent.objects.create(
            equipment=excavator,
            employee=mechanic,
            reason=open_reason,
            started_at=started_at,
            comment='Hidden old open event',
        )
        for index in range(200):
            DowntimeEvent.objects.create(
                equipment=excavator,
                employee=mechanic,
                reason=open_reason,
                started_at=started_at + timedelta(minutes=index + 1),
                comment=f'Visible open event {index}',
            )
        DowntimeEvent.objects.create(
            equipment=excavator,
            employee=mechanic,
            reason=closed_reason,
            started_at=started_at,
            ended_at=started_at + timedelta(hours=1),
            comment='Closed event',
        )

        self.client.post('/', {'access_code': '7000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.get('/reports/downtimes/?status=open&date_from=2026-06-17&date_to=2026-06-17', HTTP_HOST='localhost')
        export_response = self.client.get('/reports/downtimes/export/?status=open&date_from=2026-06-17&date_to=2026-06-17', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '/reports/customer-daily/?date=2026-06-17')
        self.assertContains(response, 'Open diagnostics')
        self.assertContains(response, 'Visible open event 199')
        self.assertContains(response, '200 из 201')
        self.assertNotContains(response, 'Hidden old open event')
        self.assertContains(response, '17.06.2026')
        self.assertNotContains(response, 'Closed event')
        self.assertEqual(
            export_response['Content-Type'],
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        workbook = load_workbook(BytesIO(export_response.content))
        values = [cell.value for row in workbook.active.iter_rows() for cell in row]
        self.assertIn('Сводка по датам', values)
        self.assertIn('17.06.2026', values)
        self.assertIn('Open diagnostics', values)
        self.assertIn('Hidden old open event', values)
        self.assertIn('Visible open event 199', values)
        self.assertNotIn('Closed repair', values)

        critical_reason = DowntimeReason.objects.create(name='Critical engine', equipment_type=excavator_type, is_critical=True)
        DowntimeEvent.objects.create(
            equipment=excavator,
            employee=mechanic,
            reason=critical_reason,
            started_at=started_at + timedelta(hours=5),
            comment='Critical only',
        )
        critical_response = self.client.get('/reports/downtimes/?critical=yes', HTTP_HOST='localhost')
        self.assertContains(critical_response, 'Critical engine')
        self.assertContains(critical_response, 'Critical only')
        self.assertNotContains(critical_response, 'Visible open event 199')

    def test_downtime_report_shows_unloading_waiting_reconciliation(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        truck_10 = Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        truck_25 = Equipment.objects.create(equipment_type=truck_type, garage_number='25')
        dispatcher_role = Role.objects.create(code='dispatcher', name='Диспетчер')
        dispatcher = Employee.objects.create(full_name='Тестовый диспетчер')
        EmployeeAccess.objects.create(employee=dispatcher, role=dispatcher_role, access_code='5000')
        kkd_reason = DowntimeReason.objects.get(name='Ожидание разгрузки ККД')
        skdr_reason = DowntimeReason.objects.get(name='Ожидание разгрузки СКДР')
        kkd_reason.equipment_type = truck_type
        skdr_reason.equipment_type = truck_type
        kkd_reason.save(update_fields=['equipment_type'])
        skdr_reason.save(update_fields=['equipment_type'])
        started_at = timezone.make_aware(datetime(2026, 6, 17, 9, 0))
        DowntimeEvent.objects.create(
            equipment=truck_10,
            employee=dispatcher,
            reason=kkd_reason,
            started_at=started_at,
            ended_at=started_at + timedelta(minutes=45),
            comment='Очередь на ККД',
        )
        DowntimeEvent.objects.create(
            equipment=truck_25,
            employee=dispatcher,
            reason=skdr_reason,
            started_at=started_at + timedelta(hours=1),
            ended_at=started_at + timedelta(hours=1, minutes=30),
            comment='Очередь на СКДР',
        )

        self.client.post('/', {'access_code': '5000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.get('/reports/downtimes/?date_from=2026-06-17&date_to=2026-06-17', HTTP_HOST='localhost')
        export_response = self.client.get('/reports/downtimes/export/?date_from=2026-06-17&date_to=2026-06-17', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Сверка ОР ККД/СКДР')
        self.assertContains(response, 'Покрытие старой формы ОР ККД/СКДР')
        self.assertContains(response, 'Ожидание разгрузки ККД')
        self.assertContains(response, 'Ожидание разгрузки СКДР')
        self.assertContains(response, '75,00 мин')
        workbook = load_workbook(BytesIO(export_response.content))
        self.assertIn('ОР ККД СКДР', workbook.sheetnames)
        values = [cell.value for row in workbook['ОР ККД СКДР'].iter_rows() for cell in row]
        self.assertIn('Сверка ожидания разгрузки ККД/СКДР', values)
        self.assertIn('Ожидание разгрузки ККД', values)
        self.assertIn('Ожидание разгрузки СКДР', values)
        self.assertIn('Источник старой формы: ОР ККД СКДР март.xlsx', values)

    def test_dispatcher_control_shows_open_mechanic_downtimes(self):
        excavator_type = EquipmentType.objects.create(name='Excavator')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        dispatcher_role = Role.objects.create(code='dispatcher', name='Dispatcher')
        Role.objects.create(code='mechanic', name='Mechanic')
        dispatcher = Employee.objects.create(full_name='Dispatcher MVP')
        mechanic = Employee.objects.create(full_name='Mechanic MVP')
        EmployeeAccess.objects.create(employee=dispatcher, role=dispatcher_role, access_code='5000')
        reason = DowntimeReason.objects.create(name='Diagnostics', equipment_type=excavator_type)
        DowntimeEvent.objects.create(
            equipment=excavator,
            employee=mechanic,
            reason=reason,
            started_at=timezone.now() - timedelta(minutes=10),
            comment='Check hydraulics',
        )

        self.client.post('/', {'access_code': '5000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.get('/dispatcher/control/', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '/mechanic/downtimes/')
        self.assertContains(response, 'Diagnostics')
        self.assertContains(response, 'Check hydraulics')

    def test_customer_daily_report_shows_mechanic_downtimes_and_exports_them(self):
        excavator_type = EquipmentType.objects.create(name='Excavator')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        dispatcher_role = Role.objects.create(code='dispatcher', name='Dispatcher')
        Role.objects.create(code='mechanic', name='Mechanic')
        dispatcher = Employee.objects.create(full_name='Dispatcher MVP')
        mechanic = Employee.objects.create(full_name='Mechanic MVP')
        EmployeeAccess.objects.create(employee=dispatcher, role=dispatcher_role, access_code='5000')
        reason = DowntimeReason.objects.create(
            name='Hydraulics',
            equipment_type=excavator_type,
            show_for_mechanic=True,
        )
        started_at = timezone.make_aware(datetime(2026, 6, 17, 9, 0))
        ended_at = timezone.make_aware(datetime(2026, 6, 17, 10, 30))
        DowntimeEvent.objects.create(
            equipment=excavator,
            employee=mechanic,
            reason=reason,
            started_at=started_at,
            ended_at=ended_at,
            comment='Replace hose',
        )

        self.client.post('/', {'access_code': '5000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.get('/reports/customer-daily/?date=2026-06-17', HTTP_HOST='localhost')
        export_response = self.client.get('/reports/customer-daily/export/?date=2026-06-17', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Hydraulics')
        self.assertContains(response, 'Replace hose')
        workbook = load_workbook(BytesIO(export_response.content))
        sheet = workbook.active
        values = [cell.value for row in sheet.iter_rows() for cell in row]
        self.assertIn('Hydraulics', values)
        self.assertIn('Replace hose', values)
        self.assertIn('Первая смена', values)
        self.assertIn('Вторая смена', values)
        self.assertNotIn('I смена (дневная 07:00 - 19:00)', values)

    def test_management_dashboard_shows_open_mechanic_downtimes(self):
        excavator_type = EquipmentType.objects.create(name='Excavator')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        manager_role = Role.objects.create(code='manager', name='Manager')
        Role.objects.create(code='mechanic', name='Mechanic')
        manager = Employee.objects.create(full_name='Manager MVP')
        mechanic = Employee.objects.create(full_name='Mechanic MVP')
        EmployeeAccess.objects.create(employee=manager, role=manager_role, access_code='6000')
        reason = DowntimeReason.objects.create(
            name='Engine',
            equipment_type=excavator_type,
            show_for_mechanic=True,
        )
        DowntimeEvent.objects.create(
            equipment=excavator,
            employee=mechanic,
            reason=reason,
            started_at=timezone.now() - timedelta(minutes=40),
            comment='No start',
        )

        self.client.post('/', {'access_code': '6000'}, follow=True, HTTP_HOST='localhost')
        response = self.client.get('/reports/management/', HTTP_HOST='localhost')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Engine')
        self.assertContains(response, 'No start')
        self.assertContains(response, '/mechanic/downtimes/')

    def test_manager_opens_management_dashboard(self):
        truck_type = EquipmentType.objects.create(name='Самосвал')
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        truck = Equipment.objects.create(equipment_type=truck_type, garage_number='10')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='1')
        rock = RockType.objects.create(name='Скальная порода', density='2.6000', loosening_factor='1.5000')
        dump_point = DumpPoint.objects.create(name='ККД')
        manager_role = Role.objects.create(code='manager', name='Руководство')
        manager = Employee.objects.create(full_name='Тестовое руководство')
        operator = Employee.objects.create(full_name='Тестовый машинист')
        EmployeeAccess.objects.create(employee=manager, role=manager_role, access_code='6000')
        report_datetime = timezone.make_aware(datetime(2026, 6, 17, 10, 0))
        previous_datetime = report_datetime - timedelta(days=1)
        day_shift = EmployeeShift.objects.create(
            employee=operator,
            shift_type='day',
            equipment=excavator,
            opened_at=report_datetime,
        )
        Trip.objects.create(
            excavator=excavator,
            truck=truck,
            rock_type=rock,
            dump_point=dump_point,
            status=TripStatus.COMPLETED,
            loading_shift=day_shift,
            planned_volume_m3='60.00',
            volume_m3='57.00',
            tonnage='142.50',
            completed_at=report_datetime,
        )
        Trip.objects.create(
            excavator=excavator,
            truck=truck,
            rock_type=rock,
            dump_point=dump_point,
            status=TripStatus.COMPLETED,
            planned_volume_m3='20.00',
            volume_m3='22.00',
            tonnage='55.00',
            completed_at=previous_datetime,
        )

        login_response = self.client.post('/', {'access_code': '6000'}, follow=True, HTTP_HOST='localhost')
        dashboard_response = self.client.get('/reports/management/?date=2026-06-17', HTTP_HOST='localhost')
        export_response = self.client.get('/reports/management/export/?date=2026-06-17', HTTP_HOST='localhost')

        self.assertRedirects(login_response, '/reports/management/', target_status_code=200)
        self.assertEqual(dashboard_response.status_code, 200)
        self.assertEqual(export_response.status_code, 200)
        self.assertEqual(
            export_response['Content-Type'],
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        self.assertContains(dashboard_response, 'Витрина руководства')
        for label in (
            'Погружено экскаваторами', '(по отметкам о погрузке в приложении)',
            'Разгружено самосвалами', '(по завершённым рейсам в приложении)', 'Завершённые рейсы за выбранные сутки',
            'План по завершённым рейсам', 'До плана', 'Работа по сменам', 'Первая смена', 'Вторая смена',
            'Завершённые рейсы за 7 дней', 'План за 7 дней', 'Выполнение плана за 7 дней',
            'Погрузка по экскаваторам', 'Открытые механические простои',
            '/reports/pilot-checklist/', '/reports/pilot-feedback/', '/reports/management/export/?date=2026-06-17',
            '16.06', '17.06', '95%', '98,8%', '142,5',
        ):
            self.assertContains(dashboard_response, label)
        workbook = load_workbook(BytesIO(export_response.content))
        self.assertIn('Сводка', workbook.sheetnames)
        self.assertIn('Динамика 7 дней', workbook.sheetnames)
        self.assertIn('Смены 1 и 2', workbook.sheetnames)
        values = [cell.value for sheet in workbook.worksheets for row in sheet.iter_rows() for cell in row]
        self.assertIn('Витрина руководства', values)
        self.assertIn('Факт за 7 дней, м3', values)
        self.assertIn('Выполнение за неделю, %', values)
        self.assertIn('Первая смена', values)
        self.assertIn(Decimal('79.00'), values)
        self.assertIn(98.8, values)

# Create your tests here.

