import json
import re
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit

from django.contrib.staticfiles import finders
from django.core.exceptions import ValidationError
from django.core.management import CommandError, call_command
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import models
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import Workbook, load_workbook
from PIL import Image

from references.models import (
    Dormitory,
    DormitoryBlock,
    DormitorySection,
    Equipment,
    EquipmentModel,
    EquipmentType,
)
from rotations.models import RotationCollectionCycle, RotationResponse, WatchExtensionCase
from settlement.housing_preparation import activate_preparation, preparation_context
from settlement.models import EmployeeBedOccupancy, HousingPreparation, PhysicalBed, PhysicalRoom
from shifts.models import EmployeeShift, EmployeeWatchShiftChange, WatchPeriod
from users.active_role import ACTIVE_ROLE_GENERATION_SESSION_KEY
from users.live_monitor import create_observer_token
from users.models import (
    ContractorOrganization,
    DeputySeat,
    DriverPrimaryRegistration,
    Employee,
    EmployeeAccess,
    PersonnelPosition,
    ProductionSpecialization,
    Role,
    TemporaryWorkTransfer,
    WatchComposition,
    WatchRuleState,
    WorkSchedule,
)
from users.work_profiles import employee_has_effective_access_role

from .models import (
    AssignmentStatus, CrewOffEquipment, CrewPlan, CrewPlanSlot, CrewPlanStatus, EquipmentAssignment,
    OffEquipmentStatus, WorkShiftType,
)
from .crew_categories import AUXILIARY_CATEGORIES
from .housing_crew import open_housing_crew
from .off_equipment import off_equipment_on
from .services import (
    get_active_equipment_assignment,
    get_or_create_crew_draft,
    production_work_date,
    set_active_equipment_assignment,
)


class DeputyPlanningViewTests(TestCase):

    def housing_workspaces(self):
        outgoing, outgoing_access = self.create_employee_with_access(
            'Арбузов Тестовый Заместитель', self.deputy_role, phone='+79000006001', access_code='690001',
        )
        self.deputy.full_name = 'Косарев Тестовый Заместитель'
        self.deputy.save(update_fields=['full_name'])
        incoming, _ = self.create_employee_with_access(
            'Входящий Тестовый Водитель', self.driver_role, phone='+79000006002',
            access_code='690002', position='Водитель самосвала', rotation='График №12 Бригада 1',
        )
        unassigned, _ = self.create_employee_with_access(
            'Свободный Тестовый Водитель', self.driver_role, phone='+79000006003',
            access_code='690003', position='Водитель самосвала', rotation='График №12 Бригада 1',
        )
        day = production_work_date()
        room = PhysicalRoom.objects.create(
            dormitory=Dormitory.objects.create(number='601'), floor=1, number=1, capacity=3,
            transfer_status=PhysicalRoom.TransferStatus.TRANSFERRED, corridor_side='left', side_position=1,
        )
        beds = [
            PhysicalBed.objects.create(room=room, stable_id=f'qa-bed-{position}', block='A', position=position)
            for position in (1, 2)
        ]
        DeputySeat.objects.filter(employee=self.deputy).update(employee=None)
        DeputySeat.objects.update_or_create(code='a', defaults={'employee': outgoing})
        DeputySeat.objects.update_or_create(code='b', defaults={'employee': self.deputy})
        current = HousingPreparation.objects.create(
            outgoing_deputy=self.deputy, incoming_deputy=outgoing, outgoing_watch_seat='b', incoming_watch_seat='a',
            arrival_from=day, arrival_until=day, created_by=outgoing_access, state=HousingPreparation.State.ACTIVE,
            beds={beds[0].stable_id: {'employee': self.driver.pk, 'shift': 'day'}},
        )
        future = HousingPreparation.objects.create(
            outgoing_deputy=outgoing, incoming_deputy=self.deputy, outgoing_watch_seat='a', incoming_watch_seat='b',
            arrival_from=day, arrival_until=day + timedelta(days=2), created_by=outgoing_access,
            beds={
                beds[0].stable_id: {'employee': incoming.pk, 'shift': 'day'},
                beds[1].stable_id: {'employee': unassigned.pk, 'shift': 'day'},
            },
        )
        return current, future, incoming, unassigned, outgoing_access, room

    def housing_plan(self, board):
        response = self.client.get(reverse('deputy_mining_manager_placement_data'), {'housing': board.pk, 'role': 'driver'})
        self.assertEqual(response.status_code, 200, response.content)
        return CrewPlan.objects.get(pk=response.json()['payload']['plan']['id'])

    def set_housing_seat(self, plan, employee, *, equipment=None, shift=WorkShiftType.SHIFT_2, **overrides):
        return self.client.post(reverse('deputy_mining_manager_slot'), {
            'plan_id': plan.pk, 'expected_version': plan.version, 'equipment_id': (equipment or self.truck_2).pk,
            'employee_id': employee.pk if employee else None, 'shift_type': shift, **overrides,
        }, content_type='application/json')

    def transfer_housing_plan(self, plan):
        return self.client.post(reverse('deputy_mining_manager_publish'), {
            'plan_id': plan.pk, 'expected_version': plan.version,
        }, content_type='application/json')

    def exchange_shifts(self, plan, *, versions=None):
        return self.client.post(reverse('deputy_mining_manager_swap_shifts'), {
            'plan_id': plan.pk, 'expected_version': plan.version,
            'preview': versions is None, 'versions': versions,
        }, content_type='application/json')

    def _upload_previous_watch(self, board, workbook, confirmation='', *, sheet=''):
        return self.client.post(reverse('deputy_mining_manager_housing_import', args=[board.pk]), {
            'workbook': SimpleUploadedFile('Прошлая расстановка.xlsx', workbook),
            'draft_confirmation': confirmation, 'source_sheet': sheet,
        })

    def test_previous_watch_import_previews_only_arrivals_and_preserves_manual_assignments(self):
        _, board, incoming, newcomer, outgoing_access, room = self.housing_workspaces()
        operator, _ = self.create_employee_with_access(
            'Машинист прошлого заезда', self.excavator_role, phone='+79000006019',
            access_code='690019', position='Машинист экскаватора', rotation='График №12 Бригада 1',
        )
        equipment_type = EquipmentType.objects.create(name='Экскаватор')
        excavator = Equipment.objects.create(equipment_type=equipment_type, garage_number='5')
        bed = PhysicalBed.objects.create(room=room, stable_id='qa-bed-3', block='A', position=3)
        board.beds[bed.stable_id] = {'employee': operator.pk, 'shift': 'day'}
        board.save(update_fields=['beds'])
        current_url = reverse('deputy_mining_manager_placement')
        button = 'Загрузить прошлую расстановку'
        self.assertNotContains(self.client.get(current_url), button)
        self.assertContains(self.client.get(current_url, {'housing': board.pk}), button)

        workbook = self.crew_excel_bytes([
            ['Самосвал', self.truck_1.garage_number, self.driver.full_name, ''],
            ['Самосвал', self.truck_2.garage_number, '', incoming.full_name],
            ['Экскаватор', excavator.garage_number, operator.full_name, ''],
        ])
        preview_response = self._upload_previous_watch(board, workbook)
        self.assertEqual(preview_response.status_code, 200, preview_response.content)
        preview = preview_response.context['preview']
        self.assertEqual([seat.employee.pk for seat in preview['assignments']], [incoming.pk, operator.pk])
        self.assertFalse(CrewPlan.objects.filter(housing_preparation=board, role=self.excavator_role).exists())
        self.assertEqual(preview['unassigned'], [newcomer.full_name])
        self.assertIn(self.driver.full_name, preview['skipped'][0])
        plan = CrewPlan.objects.get(housing_preparation=board, role=self.driver_role)
        self.assertFalse(plan.slots.exclude(employee=None).exists())

        denied_client = Client()
        self.authenticate(denied_client, outgoing_access)
        self.assertEqual(denied_client.get(reverse('deputy_mining_manager_housing_import', args=[board.pk])).status_code, 404)
        self.assertEqual(self.set_housing_seat(plan, newcomer, equipment=self.truck_1, shift='day').status_code, 200)
        stale = self._upload_previous_watch(board, workbook, preview_response.context['draft_confirmation'])
        self.assertEqual(stale.status_code, 409)
        self.assertIsNone(plan.slots.get(equipment=self.truck_2, shift_type='night').employee_id)

        saved = self._upload_previous_watch(board, workbook, stale.context['draft_confirmation'])
        self.assertEqual(saved.status_code, 200, saved.content)
        self.assertEqual(saved.context['saved_count'], 2)
        excavator_seat = CrewPlanSlot.objects.get(
            plan__housing_preparation=board, equipment=excavator, shift_type='day',
        )
        self.assertEqual(excavator_seat.employee_id, operator.pk)
        self.assertEqual(plan.slots.get(equipment=self.truck_2, shift_type='night').employee_id, incoming.pk)
        self.assertEqual(plan.slots.get(equipment=self.truck_1, shift_type='day').employee_id, newcomer.pk)
        repeat = self._upload_previous_watch(board, workbook)
        self.assertEqual(repeat.context['preview']['already'], 2)
        self.assertNotIn('draft_confirmation', repeat.context)
        self.assertFalse(CrewPlan.objects.filter(status=CrewPlanStatus.PUBLISHED).exists())
        self.assertEqual(EquipmentAssignment.objects.get(pk=self.original_assignment.pk).employee_id, self.driver.pk)

    def test_previous_watch_import_chooses_dated_sheet_and_reads_both_equipment_blocks(self):
        _, board, incoming, trainee, _, _ = self.housing_workspaces()
        workbook = Workbook()
        for index, name in enumerate(('14.09', '14.12')):
            sheet = workbook.active if index == 0 else workbook.create_sheet()
            sheet.title = name
            sheet.append(['ГТО', 'Г/М', 'Мастер', 'Мастер', 'ГТО', 'Г/М', 'Мастер', 'Мастер'])
            sheet.append([None, None, 1, 2, None, None, 1, 2])
            sheet.append(['Самосвал', self.truck_1.garage_number, 'РЕМОНТ', None,
                          'Самосвал БЕЛАЗ-7513', self.truck_2.garage_number, None,
                          'Входящий Т.В   Свободный Т.Вмаш'])
        data = BytesIO()
        workbook.save(data)
        contents = data.getvalue()

        pick = self._upload_previous_watch(board, contents)
        self.assertEqual(pick.context['source_sheets'], ['14.09', '14.12'])
        self.assertNotIn('draft_confirmation', pick.context)
        preview = self._upload_previous_watch(board, contents, sheet='14.09')
        self.assertEqual(preview.status_code, 200, preview.content)
        self.assertEqual([(seat.employee.pk, seat.position, seat.address) for seat in preview.context['preview']['assignments']],
                         [(incoming.pk, 'primary', 'H3'), (trainee.pk, 'secondary', 'H3')])
        token = preview.context['draft_confirmation']
        stale = self._upload_previous_watch(board, contents, token, sheet='14.12')
        self.assertEqual(stale.status_code, 409)
        self.assertFalse(CrewPlan.objects.filter(housing_preparation=board).exists())
        confirmed = self._upload_previous_watch(board, contents, token, sheet='14.09')
        self.assertEqual(confirmed.status_code, 200)
        seat = CrewPlanSlot.objects.get(plan__housing_preparation=board, equipment=self.truck_2, shift_type='night')
        self.assertEqual((seat.employee_id, seat.secondary_employee_id), (incoming.pk, trainee.pk))

    def test_previous_watch_import_accepts_downloaded_report_with_secondary_seat(self):
        from .deputy_views import build_deputy_crew_plan_workbook

        _, board, incoming, trainee, _, _ = self.housing_workspaces()
        old = self.create_draft()
        old.slots.filter(equipment=self.truck_2, shift_type='night').update(employee=incoming, secondary_employee=trainee)
        Equipment.objects.filter(pk=self.truck_2.pk).update(is_in_repair=True)
        data = BytesIO()
        build_deputy_crew_plan_workbook(old, actor=self.deputy).save(data)
        sheet = load_workbook(BytesIO(data.getvalue())).active
        self.assertEqual(sheet['D4'].value, 'Входящий Т.В.\nСтажёр: Свободный Т.В.')
        Equipment.objects.filter(pk=self.truck_2.pk).update(is_in_repair=False)
        preview = self._upload_previous_watch(board, data.getvalue())
        self.assertEqual(preview.status_code, 200, preview.content)
        self.assertEqual([(seat.employee.pk, seat.position, seat.shift) for seat in preview.context['preview']['assignments']],
                         [(incoming.pk, 'primary', 'night'), (trainee.pk, 'secondary', 'night')])
        self.assertFalse(CrewPlan.objects.filter(housing_preparation=board).exists())
        response = self._upload_previous_watch(board, data.getvalue(), preview.context['draft_confirmation'])
        self.assertEqual(response.status_code, 200, response.content)
        new_slot = CrewPlanSlot.objects.get(plan__housing_preparation=board, equipment=self.truck_2, shift_type='night')
        self.assertEqual((new_slot.employee_id, new_slot.secondary_employee_id), (incoming.pk, trainee.pk))
        self.assertFalse(new_slot.equipment.is_in_repair)

    def test_previous_watch_import_never_guesses_between_identical_initials(self):
        _, board, incoming, other, _, _ = self.housing_workspaces()
        Employee.objects.filter(pk=incoming.pk).update(full_name='Фёдоров Борис Акимович')
        Employee.objects.filter(pk=other.pk).update(full_name='Федоров Богдан Алексеевич')
        old = self.create_draft()
        old.slots.filter(equipment=self.truck_2, shift_type='night').update(employee=incoming)
        data = self.client.get(reverse('deputy_mining_manager_export', args=[old.pk])).content
        response = self._upload_previous_watch(board, data)
        self.assertEqual(response.status_code, 200)
        preview = response.context['preview']
        self.assertEqual(preview['assignments'], [])
        self.assertTrue(any('Фёдоров Б.А.' in msg and 'вручную' in msg for msg in preview['messages']))
        self.assertNotIn('draft_confirmation', response.context)
        self.assertFalse(CrewPlan.objects.filter(housing_preparation=board).exists())

    def test_previous_watch_import_leaves_duplicates_and_occupied_seats_for_review(self):
        _, board, incoming, newcomer, _, _ = self.housing_workspaces()
        plan = self.housing_plan(board)
        self.assertEqual(self.set_housing_seat(plan, newcomer, shift='day').status_code, 200)
        workbook = self.crew_excel_bytes([
            ['Самосвал', self.truck_1.garage_number, incoming.full_name, incoming.full_name],
            ['Самосвал', self.truck_2.garage_number, incoming.full_name, ''],
        ])
        response = self._upload_previous_watch(board, workbook)
        self.assertEqual(response.status_code, 200)
        preview = response.context['preview']
        self.assertEqual(preview['assignments'], [])
        self.assertEqual(len(preview['messages']), 3)
        self.assertNotIn('draft_confirmation', response.context)
        self.assertEqual(plan.slots.get(equipment=self.truck_2, shift_type='day').employee_id, newcomer.pk)

    def test_bulk_shift_swap_moves_full_crews_and_unopened_category_in_draft(self):
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        excavator = Equipment.objects.create(equipment_type=excavator_type, garage_number='3')
        operator, _ = self.create_employee_with_access(
            'Тестовый Машинист Экскаватора', self.excavator_role,
            phone='+79000006004', access_code='690004', position='Машинист экскаватора',
        )
        set_active_equipment_assignment(
            employee=operator, role=self.excavator_role, equipment=excavator,
            shift_type=WorkShiftType.SHIFT_2, assigned_by=self.deputy,
        )
        plan = self.create_draft()
        trainee, _ = self.create_employee_with_access(
            'Тестовый Стажёр Самосвала', self.driver_role, phone='+79000006005', access_code='690005',
        )
        reported, _ = self.create_employee_with_access(
            'Фактический Тестовый Водитель', self.driver_role, phone='+79000006006', access_code='690006',
        )
        plan.slots.filter(equipment=self.truck_1, shift_type='day').update(secondary_employee=trainee)
        plan.slots.filter(equipment=self.truck_1, shift_type='night').update(reported_employee=reported)

        preview = self.exchange_shifts(plan)
        self.assertEqual(preview.status_code, 200, preview.content)
        self.assertFalse(CrewPlan.objects.filter(role=self.excavator_role).exists())
        self.assertEqual(plan.slots.get(equipment=self.truck_1, shift_type='day').employee_id, self.driver.pk)
        versions = preview.json()['payload']['versions']

        swapped = self.exchange_shifts(plan, versions=versions)
        self.assertEqual(swapped.status_code, 200, swapped.content)
        day = plan.slots.get(equipment=self.truck_1, shift_type='day')
        night = plan.slots.get(equipment=self.truck_1, shift_type='night')
        self.assertEqual((day.employee_id, day.baseline_employee_id, day.reported_employee_id),
                         (None, self.driver.pk, reported.pk))
        self.assertEqual((night.employee_id, night.secondary_employee_id), (self.driver.pk, trainee.pk))
        self.assertEqual(CrewPlan.objects.get(role=self.excavator_role).slots.get(
            equipment=excavator, shift_type='day',
        ).employee_id, operator.pk)
        self.original_assignment.refresh_from_db()
        self.assertEqual(self.original_assignment.shift_type, 'day')
        self.assertFalse(CrewPlan.objects.filter(status=CrewPlanStatus.PUBLISHED).exists())
        self.assertEqual(self.exchange_shifts(plan, versions=versions).status_code, 409)

    def test_bulk_shift_swap_checks_other_draft_versions_and_isolates_housing(self):
        _, future, incoming, _, outgoing_access, _ = self.housing_workspaces()
        housing_plan = self.housing_plan(future)
        self.assertEqual(self.set_housing_seat(housing_plan, incoming).status_code, 200)
        housing_plan.refresh_from_db()
        daily = self.create_draft()
        other = get_or_create_crew_draft(role=self.excavator_role)[0]
        self.assertEqual(self.exchange_shifts(daily).status_code, 403)
        self.authenticate(self.client, outgoing_access)
        preview = self.exchange_shifts(daily).json()['payload']
        CrewPlan.objects.filter(pk=other.pk).update(version=other.version + 1)
        self.assertEqual(self.exchange_shifts(daily, versions=preview['versions']).status_code, 409)
        self.assertEqual(daily.slots.get(equipment=self.truck_1, shift_type='day').employee_id, self.driver.pk)

        self.authenticate(self.client, self.deputy_access)
        preview = self.exchange_shifts(housing_plan).json()['payload']
        other_deputy = Client()
        self.authenticate(other_deputy, outgoing_access)
        denied = other_deputy.post(reverse('deputy_mining_manager_swap_shifts'), {
            'plan_id': housing_plan.pk, 'expected_version': housing_plan.version,
            'preview': False, 'versions': preview['versions'],
        }, content_type='application/json')
        self.assertEqual(denied.status_code, 404)
        self.assertEqual(self.exchange_shifts(housing_plan, versions=preview['versions']).status_code, 200)
        self.assertEqual(housing_plan.slots.get(equipment=self.truck_2, shift_type='day').employee_id, incoming.pk)
        self.assertEqual(daily.slots.get(equipment=self.truck_1, shift_type='day').employee_id, self.driver.pk)

    def test_housing_workspace_shares_board_ui_and_scopes_search_and_access_by_housing_id(self):
        current, future, incoming, unassigned, outgoing_access, _ = self.housing_workspaces()
        url = reverse('deputy_mining_manager_placement')
        people_url = reverse('deputy_placement_people')
        off_equipment_url = reverse('deputy_off_equipment')
        regular = self.client.get(url, {'role': 'driver'})
        prepared = self.client.get(url, {'role': 'driver', 'housing': future.pk})
        self.assertTemplateUsed(regular, 'assignments/deputy_mining_manager_placement.html')
        self.assertTemplateUsed(prepared, 'assignments/deputy_mining_manager_placement.html')
        for screen in (regular, prepared):
            self.assertTemplateUsed(screen, 'assignments/includes/deputy_watch_switcher.html')
            self.assertContains(screen, 'data-deputy-watch-workspaces', count=1)
            header = screen.content.decode().split('</header>', 1)[0]
            self.assertLess(header.index('class="admin-console-nav"'), header.index('data-deputy-watch-workspaces'))
            self.assertLess(header.index('data-deputy-watch-workspaces'), header.index('class="admin-console-actions"'))
            self.assertIn('data-deputy-watch-current', header)
            self.assertIn('aria-describedby="deputy-watch-instructions"', header)
            self.assertIn('role="tooltip" id="deputy-watch-instructions"', header)
        self.assertContains(prepared, 'data-deputy-watch-source', count=1)
        self.assertContains(prepared, 'aria-keyshortcuts="Shift+Enter"')
        self.assertContains(prepared, 'Действующая вахта')
        self.assertContains(prepared, '<strong>Вахта №1 · Арбузов</strong>', html=True)
        self.assertContains(prepared, '<strong>Вахта №2 · Косарев</strong>', html=True)
        self.assertContains(prepared, 'Чтобы поменять вахты местами, перетащите «Следующий заезд» на «Действующую вахту».')
        self.assertNotContains(prepared, 'Проекты заезда')
        self.assertContains(self.client.get(reverse('deputy_mining_manager_reports')), 'Проекты заезда по бригадам')
        live_payload = regular.context['planning_payload']
        future_payload = prepared.context['planning_payload']
        self.assertEqual(live_payload['summary']['equipment_total'], future_payload['summary']['equipment_total'])
        self.assertEqual(future_payload['summary']['assigned_count'], 0)
        plan = self.housing_plan(future)
        self.assertEqual(plan.status, CrewPlanStatus.PREPARATION)
        self.assertEqual(self.set_housing_seat(plan, self.driver).status_code, 400)
        self.assertEqual(self.set_housing_seat(plan, incoming, factual=True).status_code, 400)
        saved = self.set_housing_seat(plan, incoming)
        self.assertEqual(saved.status_code, 200, saved.content)
        self.assertEqual(self.set_housing_seat(plan, unassigned).status_code, 409)
        self.assertEqual(EquipmentAssignment.objects.get(pk=self.original_assignment.pk).employee_id, self.driver.pk)
        people = {row['id']: row for row in self.client.get(people_url, {'housing': future.pk}).json()['people']}
        self.assertEqual(set(people), {incoming.pk, unassigned.pk})
        self.assertEqual(people[incoming.pk]['places'][0]['shift'], 'night')
        overview = self.client.get(off_equipment_url, {'housing': future.pk})
        self.assertEqual([row['employee'].pk for row in overview.context['rows']], [unassigned.pk])
        self.assertContains(overview, f'name="housing" value="{future.pk}"')
        self.assertEqual(self.client.post(off_equipment_url + f'?housing={future.pk}').status_code, 403)

        old_client = Client()
        self.authenticate(old_client, outgoing_access)
        outgoing_screen = old_client.get(url)
        self.assertContains(outgoing_screen, 'План следующего заезда готовит замначальника Косарев.')
        self.assertNotContains(outgoing_screen, 'data-deputy-watch-source')
        self.assertEqual(old_client.get(url, {'housing': current.pk}).status_code, 200)
        preview = old_client.get(url, {'housing': future.pk})
        self.assertContains(preview, 'Только просмотр')
        self.assertNotContains(preview, 'data-deputy-watch-source')
        self.assertNotContains(preview, 'Загрузить прошлую расстановку')
        board = old_client.get(reverse('deputy_mining_manager_placement_data'), {'housing': future.pk}).json()['payload']
        self.assertFalse(board['plan']['editable'])
        self.assertEqual(board['employees'], [])
        self.assertEqual(board['endpoints'], {})
        self.assertFalse(board['plan']['arrival_url'])
        self.assertEqual(board['summary']['assigned_count'], 1)
        for link in (people_url, off_equipment_url):
            self.assertEqual(old_client.get(link, {'housing': future.pk}).status_code, 404)
        export = reverse('deputy_mining_manager_export', args=[plan.pk])
        self.assertEqual(old_client.get(export).status_code, 404)
        self.assertEqual(old_client.get(export, {'format': 'image'}).status_code, 404)
        self.assertEqual(old_client.post(reverse('deputy_mining_manager_slot'), {
            'plan_id': plan.pk, 'expected_version': plan.version, 'equipment_id': self.truck_2.pk,
            'employee_id': incoming.pk, 'shift_type': 'night',
        }, content_type='application/json').status_code, 404)

    def test_incoming_deputy_seat_passes_housing_plan_to_successor(self):
        current, future, incoming, _, _, _ = self.housing_workspaces()
        plan = self.housing_plan(future)
        self.assertEqual(self.set_housing_seat(plan, incoming).status_code, 200)
        successor, access = self.create_employee_with_access(
            'Преемник вахты QA', self.deputy_role, phone='+79000006091', access_code='690091',
        )
        DeputySeat.objects.filter(code='b').update(employee=successor)
        url = reverse('deputy_mining_manager_placement_data')
        self.assertIn(self.client.get(url, {'housing': future.pk}).status_code, (403, 404))
        admin_role, _ = Role.objects.get_or_create(code='admin', defaults={'name': 'Администратор'})
        EmployeeAccess.objects.create(employee=successor, role=admin_role, access_code='690092',
                                      status=EmployeeAccess.Status.ACTIVATED)
        self.authenticate(self.client, access)
        payload = self.client.get(url, {'housing': future.pk}).json()['payload']
        self.assertEqual(payload['plan']['id'], plan.pk)
        self.assertEqual(self.client.get(url, {'housing': current.pk}).status_code, 404)
        plan.refresh_from_db()
        self.assertTrue(plan.slots.filter(employee=incoming, equipment=self.truck_2).exists())
        self.assertEqual(future.incoming_deputy_id, self.deputy.pk)

    def test_housing_activation_keeps_beds_and_daily_crew_and_allows_explicit_transfer(self):
        current, future, incoming, _, clerk_access, room = self.housing_workspaces()
        plan = self.housing_plan(future)
        self.assertEqual(self.set_housing_seat(plan, incoming).status_code, 200)
        plan.refresh_from_db()
        self.assertEqual(self.transfer_housing_plan(plan).status_code, 400)
        rooms = list(PhysicalRoom.objects.filter(pk=room.pk).prefetch_related('beds'))
        preparation_context(rooms, employee_photo_url=lambda _: '')
        preview_bed = next(bed for bed in rooms[0].beds.all() if bed.stable_id == 'qa-bed-1').prepared_map_bed
        self.assertEqual(preview_bed.preparation_shift, 'night')
        self.assertEqual(preview_bed.tooltip_work_label, f'По плану: {self.truck_2} · Ночь')
        occupancy_before = EmployeeBedOccupancy.objects.count()
        activate_preparation(board_id=future.pk, revision=future.revision, access=clerk_access)
        current.refresh_from_db()
        future.refresh_from_db()
        self.assertEqual(current.state, HousingPreparation.State.ARCHIVED)
        self.assertEqual(future.state, HousingPreparation.State.ACTIVE)
        self.assertEqual(future.beds['qa-bed-1'], {'employee': incoming.pk, 'shift': 'day'})
        self.assertEqual(EmployeeBedOccupancy.objects.count(), occupancy_before)
        self.assertFalse(CrewPlan.objects.filter(status__in=['draft', 'published']).exists())
        self.assertEqual(EquipmentAssignment.objects.get(pk=self.original_assignment.pk).employee_id, self.driver.pk)

        with patch('assignments.housing_crew.production_work_date', return_value=future.arrival_from - timedelta(days=1)):
            self.assertEqual(self.transfer_housing_plan(plan).status_code, 400)
        response = self.transfer_housing_plan(plan)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn('placement_redirect', response.json()['payload'])
        daily = CrewPlan.objects.get(status=CrewPlanStatus.DRAFT)
        self.assertEqual(daily.slots.get(equipment=self.truck_2, shift_type='night').employee_id, incoming.pk)
        self.assertEqual(daily.slots.get(equipment=self.truck_1, shift_type='day').employee_id, self.driver.pk)
        self.assertFalse(CrewPlan.objects.filter(status=CrewPlanStatus.PUBLISHED).exists())
        self.assertFalse(EquipmentAssignment.objects.filter(employee=incoming).exists())
        self.assertEqual(self.transfer_housing_plan(plan).status_code, 400)
        plan.refresh_from_db()
        self.assertIsNotNone(plan.preparation_transferred_at)
        self.assertEqual(self.set_housing_seat(plan, None).status_code, 400)

    def _prepared_watch_with_two_crews(self):
        _, board, driver, trainee, clerk_access, room = self.housing_workspaces()
        plan = self.housing_plan(board)
        plan.slots.filter(equipment=self.truck_2, shift_type='night').update(employee=driver, secondary_employee=trainee)
        excavator = Equipment.objects.create(equipment_type=EquipmentType.objects.create(name='Экскаватор'), garage_number='3')
        operator, _ = self.create_employee_with_access(
            'Тестовый машинист', self.excavator_role, rotation='График №12 Бригада 1', phone='+79000006004', access_code='690004', position='Машинист экскаватора',
        )
        bed = PhysicalBed.objects.create(room=room, stable_id='qa-bed-3', block='A', position=3)
        board.beds[bed.stable_id] = {'employee': operator.pk, 'shift': 'day'}
        board.save(update_fields=['beds'])
        other = open_housing_crew(board, role=self.excavator_role, actor=self.deputy)
        other.slots.filter(equipment=excavator, shift_type='day').update(employee=operator)
        activate_preparation(board_id=board.pk, revision=board.revision, access=clerk_access)
        board.refresh_from_db()
        return board, plan, other, excavator, operator

    def _swap_url(self, board):
        return reverse('deputy_mining_manager_watch_transfer', args=[board.pk]) + '?operation=swap'

    def _confirm_watch(self, board):
        url = self._swap_url(board)
        preview = self.client.get(url).json()['payload']
        self.assertTrue(preview['publish_all'])
        return self.client.post(url, {'publish_all': True, 'snapshot': preview['snapshot']},
                                content_type='application/json')

    def test_watch_swap_legacy_confirmation_cannot_publish(self):
        board, *_ = self._prepared_watch_with_two_crews()
        url = self._swap_url(board)
        preview = self.client.get(url).json()['payload']
        self.assertEqual(preview['equipment_count'], 3)
        self.assertContains(self.client.get(reverse('deputy_mining_manager_placement'), {'housing': board.pk}),
                            'Сменить и опубликовать')
        response = self.client.post(url, {'snapshot': preview['snapshot']}, content_type='application/json')
        self.assertEqual(response.status_code, 409)
        self.assertFalse(CrewPlan.objects.filter(status='published').exists())
        self.assertFalse(board.crew_plans.filter(preparation_transferred_at__isnull=False).exists())
        self.assertIsNone(EquipmentAssignment.objects.get().ended_at)

    def test_watch_swap_rolls_back_even_after_the_last_publication(self):
        from .crew_watch_swap import saved_handover
        from .services import _publish_crew_plan_once
        from users.models import AdminActionLog

        board, *_ = self._prepared_watch_with_two_crews()
        self.create_draft()

        def snapshot():
            return [list(model.objects.order_by('pk').values()) for model in (
                CrewPlan, CrewPlanSlot, EquipmentAssignment, EmployeeAccess, AdminActionLog, CrewOffEquipment,
            )]

        before = snapshot()
        published = []

        def fail_late(**kwargs):
            plan = _publish_crew_plan_once(**kwargs)
            published.append(plan.role.code)
            if plan.role == self.excavator_role:
                raise ValidationError('Проверка отката.', code='stale_baseline')
            return plan

        with patch('assignments.services._publish_crew_plan_once', side_effect=fail_late):
            result = self._confirm_watch(board)
        self.assertEqual(result.status_code, 409, result.content)
        self.assertIn('Экскаваторы', result.json()['error'])
        self.assertIn('driver', published)
        self.assertIsNone(saved_handover(board))
        self.assertEqual(before, snapshot())
        self.assertEqual(self._confirm_watch(board).status_code, 200)

    def test_watch_swap_keeps_open_shift_and_its_assignment_untouched(self):
        board, *_ = self._prepared_watch_with_two_crews()
        shift = EmployeeShift.objects.create(
            employee=self.driver, equipment=self.truck_1, shift_type='day',
            opened_at=timezone.now(), opened_by=self.driver,
        )
        attached = EquipmentAssignment.objects.create(
            employee=self.driver, equipment=self.truck_1, role=self.driver_role, shift_type='day',
            shift=shift, status=AssignmentStatus.ACCEPTED, assigned_by=self.deputy,
        )
        before = EmployeeShift.objects.values().get(pk=shift.pk), EquipmentAssignment.objects.values().get(pk=attached.pk)
        response = self._confirm_watch(board)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(before, (EmployeeShift.objects.values().get(pk=shift.pk),
                                  EquipmentAssignment.objects.values().get(pk=attached.pk)))
        self.original_assignment.refresh_from_db()
        self.assertIsNotNone(self.original_assignment.ended_at)

    def test_watch_swap_one_history_edition_and_next_day_only_new_crew(self):
        from .crew_watch_swap import saved_handover
        from .deputy_views import CREW_REPORT_ROLES, _crew_excel_equipment, editions_for_day

        board, prepared, other, excavator, operator = self._prepared_watch_with_two_crews()
        self._add_auxiliary_crews(board)
        # A recorded occupant must never turn into an official binding.
        other.slots.filter(employee=operator).update(reported_employee=operator, employee=None)
        result = self._confirm_watch(board)
        self.assertEqual(result.status_code, 200, result.content)
        receipt = saved_handover(board)
        published = CrewPlan.objects.filter(status='published')
        self.assertEqual(published.count(), 11)
        self.assertEqual(set(published.values_list('published_at', flat=True)), {receipt.created_at})
        self.assertFalse(EquipmentAssignment.objects.filter(employee=operator).exists())
        editions = editions_for_day(production_work_date(), CREW_REPORT_ROLES, now=timezone.now(),
                                    include_equipment=_crew_excel_equipment)
        self.assertEqual(len(editions), 1)
        self.assertEqual(set(editions[0].plans), set(CREW_REPORT_ROLES))
        self.assertEqual(editions[0].fleet[excavator][1]['day'], (operator.pk, None))
        self.assertEqual(editions[0].watch, receipt.new_value)
        tomorrow = production_work_date() + timedelta(days=1)
        fields = ('equipment_id', 'shift_type', 'employee_id', 'secondary_employee_id', 'reported_employee_id')
        with patch('assignments.services.production_work_date', return_value=tomorrow):
            for plan in board.crew_plans.select_related('role'):
                next_day, _ = get_or_create_crew_draft(role=plan.role, actor=self.deputy)
                self.assertEqual(set(plan.slots.values_list(*fields)), set(next_day.slots.values_list(*fields)),
                                 plan.role.code)

    def test_watch_swap_can_exchange_people_between_previously_published_categories(self):
        from .services import publish_crew_plan

        board, *_ = self._prepared_watch_with_two_crews()
        self._add_auxiliary_crews(board)
        dozer, wheel = [
            board.crew_plans.get(role__code=code).slots.get(employee__isnull=False)
            for code in ('crew_dozer', 'crew_wheel_dozer')
        ]
        previous = []
        for seat, other in ((dozer, wheel), (wheel, dozer)):
            daily, _ = get_or_create_crew_draft(role=seat.plan.role, actor=self.deputy)
            daily.slots.filter(equipment=seat.equipment, shift_type=seat.shift_type).update(employee=other.employee)
            previous.append(publish_crew_plan(plan=daily, expected_version=daily.version, actor=self.deputy))
        response = self._confirm_watch(board)
        self.assertEqual(response.status_code, 200, response.content)
        for seat, old in zip((dozer, wheel), previous):
            old.refresh_from_db()
            self.assertEqual(old.status, CrewPlanStatus.SUPERSEDED)
            current = get_active_equipment_assignment(seat.employee)
            self.assertEqual((current.equipment_id, current.role_id, current.shift_type),
                             (seat.equipment_id, seat.plan.role_id, seat.shift_type))
            self.assertTrue(old.slots.filter(employee__isnull=False).exists())

    def test_watch_swap_unprepared_category_replaces_previous_crew_with_empty_seats(self):
        from .services import publish_crew_plan

        board, _, other, excavator, operator = self._prepared_watch_with_two_crews()
        other.delete()
        old, _ = get_or_create_crew_draft(role=self.excavator_role, actor=self.deputy)
        old.slots.filter(equipment=excavator, shift_type='day').update(employee=operator)
        publish_crew_plan(plan=old, expected_version=old.version, actor=self.deputy)
        response = self._confirm_watch(board)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn('Экскаваторы', response.json()['payload']['emptied'])
        self.assertIsNone(get_active_equipment_assignment(operator))
        published = CrewPlan.objects.get(role=self.excavator_role, status=CrewPlanStatus.PUBLISHED)
        self.assertEqual(published.slots.filter(equipment=excavator, employee=None).count(), 2)
        with patch('assignments.services.production_work_date', return_value=production_work_date() + timedelta(days=1)):
            next_day, _ = get_or_create_crew_draft(role=self.excavator_role, actor=self.deputy)
            self.assertFalse(next_day.slots.filter(employee__isnull=False).exists())

    def test_watch_swap_occupied_seats_and_unopened_category_publish_together_and_preserve_outgoing(self):
        board, plan, _, excavator, operator = self._prepared_watch_with_two_crews()
        daily = self.create_draft()
        daily.slots.filter(equipment=self.truck_1, shift_type='day').update(employee=None)
        daily.slots.filter(equipment=self.truck_2, shift_type='night').update(employee=self.driver)
        before = self.client.get(reverse('deputy_mining_manager_placement'), {'housing': board.pk})
        self.assertContains(before, '<strong>Вахта №1 · Арбузов</strong>', html=True)
        self.assertContains(before, '<strong>Вахта №2 · Косарев</strong>', html=True)
        self.assertContains(before, '?operation=swap')
        url = self._swap_url(board)
        preview = self.client.get(url).json()['payload']
        self.assertEqual(preview['assignment_count'], 3)
        self.assertEqual(preview['outgoing_count'], 1)
        self.assertFalse(CrewPlan.objects.filter(status='draft', role=self.excavator_role).exists())
        self.assertEqual(daily.slots.get(equipment=self.truck_2, shift_type='night').employee, self.driver)
        body = {'publish_all': True, 'snapshot': preview['snapshot']}
        outgoing = Client()
        self.authenticate(outgoing, board.created_by)
        self.assertEqual(outgoing.post(url, body, content_type='application/json').status_code, 404)
        response = self.client.post(url, body, content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        incoming = plan.slots.get(equipment=self.truck_2, shift_type='night')
        active = daily.slots.get(equipment=self.truck_2, shift_type='night')
        self.assertEqual((active.employee, active.secondary_employee), (incoming.employee, incoming.secondary_employee))
        self.assertEqual(CrewPlanSlot.objects.get(plan__status='published', equipment=excavator, shift_type='day').employee, operator)
        daily.refresh_from_db()
        self.assertEqual(daily.status, CrewPlanStatus.PUBLISHED)
        self.original_assignment.refresh_from_db()
        self.assertIsNotNone(self.original_assignment.ended_at)
        self.assertEqual(get_active_equipment_assignment(incoming.employee, 'driver').equipment, self.truck_2)
        self.assertEqual(get_active_equipment_assignment(operator, 'excavator_operator').equipment, excavator)
        self.assertEqual(self.client.post(url, body, content_type='application/json').status_code, 400)
        url = reverse('deputy_mining_manager_placement')
        after = self.client.get(url)
        self.assertEqual(after.context['current_deputy_name'], 'Вахта №2 · Косарев')
        self.assertContains(after, '<strong>Вахта №1 · Арбузов</strong>', html=True)
        self.assertNotContains(after, 'data-deputy-watch-source')
        self.assertEqual(self.client.get(url, {'housing': board.pk}).status_code, 302)
        params = {'role': 'driver', 'return_for': board.pk}
        self.assertEqual(self.client.get(url, params).status_code, 404)
        saved = outgoing.get(url, params)
        self.assertEqual(saved.status_code, 200)
        payload = saved.context['planning_payload']
        self.assertFalse(payload['plan']['editable'])
        self.assertFalse(payload['endpoints'])
        self.assertEqual(payload['summary']['assigned_count'], 1)
        self.assertEqual(next(row for row in payload['rows'] if row['equipment']['id'] == self.truck_2.pk)
                         ['slots'][1]['employee']['id'], self.driver.pk)
        self.assertTrue(all('return_for=' in category['url'] for category in payload['categories']))
        self.assertEqual(HousingPreparation.objects.get(pk=board.pk).beds, board.beds)

    def test_foreign_read_does_not_open_plans_or_sync_equipment(self):
        _, future, _, _, outgoing, _ = self.housing_workspaces()
        current = Client()
        self.authenticate(current, outgoing)
        page = reverse('deputy_mining_manager_placement')
        data = reverse('deputy_mining_manager_placement_data')
        for client, query in ((self.client, {}), (current, {'housing': future.pk})):
            with self.subTest(query=query):
                screen = client.get(page, query)
                self.assertContains(screen, 'data-deputy-watch-readonly')
                for action in ('data-publish-button', 'data-temporary-transfer-open',
                               'data-swap-shifts-dialog', 'Импорт из Excel'):
                    self.assertNotContains(screen, action)
                board = client.get(data, query).json()['payload']
                self.assertIsNone(board['plan']['id'])
                self.assertFalse(board['plan']['editable'])
                self.assertEqual(board['employees'], [])
                self.assertEqual(board['factual_candidates'], [])
                self.assertEqual(board['endpoints'], {})
                self.assertEqual(board['summary']['equipment_total'], 2)
                self.assertEqual(board['summary']['assigned_count'], 0 if query else 1)
        self.assertFalse(CrewPlan.objects.exists())
        self.assertFalse(CrewPlanSlot.objects.exists())
        self.assertEqual(EquipmentAssignment.objects.get().pk, self.original_assignment.pk)

    def test_handover_changes_daily_writer_even_for_open_tab_and_fresh_version(self):
        board, prepared, _, _, _ = self._prepared_watch_with_two_crews()
        daily = self.create_draft()
        old = Client()
        self.authenticate(old, board.created_by)
        data = reverse('deputy_mining_manager_placement_data')
        before = old.get(data).json()['payload']
        self.assertTrue(before['plan']['editable'])
        self.assertFalse(self.client.get(data).json()['payload']['plan']['editable'])
        url = self._swap_url(board)
        preview = self.client.get(url).json()['payload']
        self.assertEqual(self.client.post(url, {'publish_all': True, 'snapshot': preview['snapshot']},
                                          content_type='application/json').status_code, 200)
        daily.refresh_from_db()
        self.assertEqual(daily.status, CrewPlanStatus.PUBLISHED)
        published = daily
        daily = self.create_draft()
        after = old.get(data).json()['payload']
        self.assertNotEqual(after['plan']['id'], before['plan']['id'])
        self.assertFalse(after['plan']['editable'])
        self.assertEqual(after['endpoints'], {})
        self.assertTrue(self.client.get(data).json()['payload']['plan']['editable'])
        daily.refresh_from_db()
        driver = prepared.slots.get(equipment=self.truck_2, shift_type='night').employee
        self.assertEqual(daily.slots.get(equipment=self.truck_2, shift_type='night').employee, driver)

        def snapshot():
            return [list(model.objects.order_by('pk').values()) for model in (
                CrewPlan, CrewPlanSlot, CrewOffEquipment, EquipmentAssignment, TemporaryWorkTransfer,
            )]

        saved = snapshot()
        base = {'plan_id': daily.pk, 'expected_version': daily.version}
        move = {**base, 'employee_id': driver.pk, 'equipment_id': self.truck_1.pk, 'shift_type': 'day'}
        for name, body in (
            ('deputy_mining_manager_slot', {**move, 'expected_version': before['plan']['version']}),
            ('deputy_mining_manager_slot', move),
            ('deputy_mining_manager_slot', {**move, 'employee_id': None,
                                           'equipment_id': self.truck_2.pk, 'shift_type': 'night'}),
            ('deputy_mining_manager_swap_shifts', {**base, 'preview': True}),
            ('deputy_mining_manager_swap_shifts', {**base, 'preview': False, 'versions': {}}),
            ('deputy_mining_manager_publish', base),
            ('deputy_mining_manager_temporary_transfer_request', move),
            ('deputy_off_equipment_transfer', {**move, 'expected_plan_version': daily.version,
                                              'status': 'reserve', 'work_date': daily.work_date.isoformat()}),
        ):
            with self.subTest(endpoint=name, body=body):
                rejected = old.post(reverse(name), body, content_type='application/json')
                self.assertEqual(rejected.status_code, 403)
                self.assertEqual(rejected.json()['code'], 'watch_read_only')
        image_url = reverse('deputy_mining_manager_export', args=[daily.pk])
        self.assertEqual(old.get(image_url, {'format': 'image'}).status_code, 404)
        self.assertEqual(old.post(reverse('deputy_mining_manager_import')).status_code, 403)
        duty = reverse('deputy_off_equipment')
        self.assertContains(old.get(duty), 'Только просмотр')
        self.assertEqual(old.post(duty, {'employee_id': driver.pk}).status_code, 403)
        self.assertEqual(snapshot(), saved)
        # Exactly the same request succeeds for the new leader only.
        accepted = self.client.post(reverse('deputy_mining_manager_slot'), move, content_type='application/json')
        self.assertEqual(accepted.status_code, 200, accepted.content[:250])
        self.assertTrue(daily.slots.filter(equipment=self.truck_1, shift_type='day', employee=driver).exists())
        self.assertFalse(daily.slots.filter(equipment=self.truck_2, shift_type='night', employee=driver).exists())
        self.assertEqual(published.slots.get(equipment=self.truck_2, shift_type='night').employee, driver)

    def test_empty_incoming_plan_and_another_arrival_cannot_switch_the_daily_owner(self):
        _, board, _, _, outgoing, _ = self.housing_workspaces()
        self.housing_plan(board)
        activate_preparation(board_id=board.pk, revision=board.revision, access=outgoing)
        HousingPreparation.objects.create(
            outgoing_deputy=board.incoming_deputy, incoming_deputy=board.outgoing_deputy,
            outgoing_watch_seat='b', incoming_watch_seat='a', created_by=outgoing,
            arrival_from=board.arrival_from + timedelta(days=30), arrival_until=board.arrival_until + timedelta(days=30),
        )
        url = reverse('deputy_mining_manager_placement_data')
        self.assertFalse(self.client.get(url).json()['payload']['plan']['editable'])
        self.assertTrue(self.client.get(url, {'housing': board.pk}).json()['payload']['plan']['editable'])
        self.authenticate(self.client, outgoing)
        self.assertTrue(self.client.get(url).json()['payload']['plan']['editable'])
        self.assertFalse(self.client.get(url, {'housing': board.pk}).json()['payload']['plan']['editable'])

    def test_read_only_extension_badge_uses_the_receiving_deputy_after_handover(self):
        with TemporaryDirectory() as root, override_settings(PORTAL_PRIVATE_MEDIA_ROOT=root):
            _, board, _, _, outgoing, _ = self.housing_workspaces()
            end = board.arrival_from + timedelta(days=7)
            self.clerk_extension(board, end=end.isoformat())
            plan = self.housing_plan(board)
            self.assertEqual(self.set_housing_seat(plan, self.driver).status_code, 200)
            activate_preparation(board_id=board.pk, revision=board.revision, access=outgoing)
            url = self._swap_url(board)
            preview = self.client.get(url).json()['payload']
            response = self.client.post(url, {'publish_all': True, 'snapshot': preview['snapshot']}, content_type='application/json')
            self.assertEqual(response.status_code, 200, response.content[:200])
            for access, editable in ((self.deputy_access, True), (outgoing, False)):
                self.authenticate(self.client, access)
                payload = self.client.get(reverse('deputy_mining_manager_placement_data')).json()['payload']
                self.assertEqual(payload['plan']['editable'], editable)
                worker = next(s['employee'] for row in payload['rows'] for s in row['slots'] if s['employee'])
                self.assertEqual(worker['id'], self.driver.pk)
                self.assertEqual(worker['extension_until'], end.strftime('%d.%m.%Y'))

    def test_unknown_owner_does_not_grant_both_deputies_write_access(self):
        _, _, _, _, outgoing, _ = self.housing_workspaces()
        HousingPreparation.objects.all().update(state=HousingPreparation.State.ARCHIVED)
        daily = self.create_draft()
        for access in (outgoing, self.deputy_access):
            self.authenticate(self.client, access)
            self.assertFalse(self.client.get(reverse('deputy_mining_manager_placement_data')).json()['payload']['plan']['editable'])
            self.assertEqual(self.set_housing_seat(daily, self.driver).status_code, 403)

        # Removing one appointment must not give the remaining deputy archived ownership.
        DeputySeat.objects.filter(employee=outgoing.employee).update(employee=None)
        self.assertEqual(self.set_housing_seat(daily, self.driver).status_code, 403)

    def test_admin_can_work_on_daily_and_next_plans_without_owning_a_seat(self):
        _, future, arriving, _, _, _ = self.housing_workspaces()
        employee, access = self.create_employee_with_access(
            'Администратор расстановки', self.deputy_role, phone='+79000006093', access_code='690093',
        )
        role, _ = Role.objects.get_or_create(code='admin', defaults={'name': 'Администратор'})
        EmployeeAccess.objects.create(employee=employee, role=role, access_code='690094',
                                      status=EmployeeAccess.Status.ACTIVATED)
        self.authenticate(self.client, access)
        plan = self.housing_plan(future)
        self.assertEqual(self.set_housing_seat(plan, arriving).status_code, 200)
        daily = self.create_draft()
        self.assertEqual(self.set_housing_seat(daily, self.driver).status_code, 200)
        self.assertTrue(daily.slots.filter(equipment=self.truck_2, shift_type='night', employee=self.driver).exists())
        self.assertTrue(plan.slots.filter(equipment=self.truck_2, shift_type='night', employee=arriving).exists())

    def test_watch_swap_rechecks_both_sides_and_preserves_every_draft_on_failure(self):
        board, plan, other, _, operator = self._prepared_watch_with_two_crews()
        url = self._swap_url(board)
        daily = self.create_draft()
        for changed in (daily, other):
            snapshot = self.client.get(url).json()['payload']['snapshot']
            CrewPlan.objects.filter(pk=changed.pk).update(version=models.F('version') + 1)
            result = self.client.post(url, {'publish_all': True, 'snapshot': snapshot}, content_type='application/json')
            self.assertEqual(result.status_code, 409, result.content)
        other.slots.filter(employee=operator).update(reported_employee=self.driver, employee=None)
        snapshot = self.client.get(url).json()['payload']['snapshot']
        result = self.client.post(url, {'publish_all': True, 'snapshot': snapshot}, content_type='application/json')
        self.assertEqual(result.status_code, 400, result.content)
        self.assertFalse(CrewPlan.objects.filter(status='draft', role=self.excavator_role).exists())
        self.assertEqual(daily.slots.get(equipment=self.truck_1, shift_type='day').employee, self.driver)
        plan.refresh_from_db()
        self.assertIsNone(plan.preparation_transferred_at)

    def test_watch_swap_keeps_implicit_crews_for_next_arrival_when_incoming_category_empty(self):
        board, plan, _, _, _ = self._prepared_watch_with_two_crews()
        plan.slots.update(employee=None, secondary_employee=None)
        url = self._swap_url(board)
        preview = self.client.get(url).json()['payload']
        self.assertEqual(preview['emptied'], ['Самосвалы'])
        self.assertEqual(preview['outgoing_count'], 1)
        self.assertFalse(CrewPlan.objects.filter(status='draft').exists())
        response = self.client.post(url, {'publish_all': True, 'snapshot': preview['snapshot']}, content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        current = CrewPlanSlot.objects.get(plan__status='published', equipment=self.truck_1, shift_type='day')
        self.assertEqual((current.employee_id, current.baseline_employee_id), (None, self.driver.pk))
        self.assertFalse(EquipmentAssignment.objects.filter(ended_at__isnull=True, role=self.driver_role).exists())
        self.assertFalse(self.create_draft().slots.filter(employee__isnull=False).exists())

    def test_watch_swap_saved_crew_initializes_only_a_new_matching_watch_and_keeps_manual_edits(self):
        board, plan, _, _, _ = self._prepared_watch_with_two_crews()
        url = self._swap_url(board)
        snapshot = self.client.get(url).json()['payload']['snapshot']
        result = self.client.post(url, {'publish_all': True, 'snapshot': snapshot}, content_type='application/json')
        self.assertEqual(result.status_code, 200, result.content)
        future = HousingPreparation.objects.create(
            outgoing_deputy=board.incoming_deputy, incoming_deputy=board.outgoing_deputy,
            outgoing_watch_seat='b', incoming_watch_seat='a', created_by=board.created_by,
            beds={'qa-bed-1': {'employee': self.driver.pk, 'shift': 'day'}},
            arrival_from=board.arrival_from + timedelta(days=30), arrival_until=board.arrival_until + timedelta(days=30),
        )
        self.authenticate(self.client, board.created_by)
        response = self.client.get(reverse('deputy_mining_manager_placement'), {
            'role': 'excavator_operator', 'housing': future.pk,
        })
        self.assertEqual(response.status_code, 200)
        saved = self.housing_plan(future)
        seat = saved.slots.get(equipment=self.truck_1, shift_type='day')
        self.assertEqual(seat.employee_id, self.driver.pk)
        self.assertEqual(self.set_housing_seat(saved, None, equipment=self.truck_1, shift='day').status_code, 200)
        self.housing_plan(future)
        seat.refresh_from_db()
        self.assertIsNone(seat.employee_id)
        self.assertEqual(CrewPlan.objects.get(pk=plan.pk).housing_preparation_id, board.pk)
        self.assertFalse(EquipmentAssignment.objects.filter(employee=self.driver, ended_at__isnull=True).exists())
        self.assertEqual(EquipmentAssignment.objects.filter(ended_at__isnull=True).count(), 2)

    def test_watch_swap_requires_activation_arrival_date_and_unchanged_implicit_seats(self):
        _, board, arriving, _, clerk_access, _ = self.housing_workspaces()
        plan = self.housing_plan(board)
        self.assertEqual(self.set_housing_seat(plan, arriving).status_code, 200)
        url = self._swap_url(board)
        self.assertIn('активировать', self.client.get(url).json()['payload']['reason'])
        activate_preparation(board_id=board.pk, revision=board.revision, access=clerk_access)
        with patch('assignments.crew_watch_swap.production_work_date', return_value=board.arrival_from - timedelta(days=1)):
            self.assertIn('начала заезда', self.client.get(url).json()['payload']['reason'])
        snapshot = self.client.get(url).json()['payload']['snapshot']
        EquipmentAssignment.objects.filter(pk=self.original_assignment.pk).update(ended_at=timezone.now())
        result = self.client.post(url, {'publish_all': True, 'snapshot': snapshot}, content_type='application/json')
        self.assertEqual(result.status_code, 409, result.content)
        self.assertFalse(CrewPlan.objects.filter(status='draft').exists())
        self.assertFalse(board.crew_plans.filter(preparation_transferred_at__isnull=False).exists())

    def test_watch_swap_all_categories_and_both_positions(self):
        board, _, _, _, _ = self._prepared_watch_with_two_crews()
        self._add_auxiliary_crews(board)
        url = self._swap_url(board)
        preview = self.client.get(url).json()['payload']
        self.assertEqual((preview['category_count'], preview['assignment_count']), (11, 12))
        result = self.client.post(url, {'publish_all': True, 'snapshot': preview['snapshot']}, content_type='application/json')
        self.assertEqual(result.status_code, 200, result.content)
        for plan in board.crew_plans.all():
            daily = CrewPlan.objects.get(role=plan.role, status='published')
            self.assertTrue(plan.slots.filter(employee__isnull=False).exists())
            values = ('equipment_id', 'shift_type', 'employee_id', 'secondary_employee_id')
            self.assertEqual(list(plan.slots.values_list(*values)), list(daily.slots.values_list(*values)))
        live = EquipmentAssignment.objects.filter(ended_at__isnull=True)
        self.assertEqual(live.count(), 11)
        self.assertTrue(all(a.source_crew_plan_slot.plan.status == 'published' for a in live))
        self.assertFalse(live.filter(employee=self.driver).exists())

    def _add_tractor(self):
        kind, _ = EquipmentType.objects.get_or_create(name='Тягач')
        return Equipment.objects.create(equipment_type=kind, garage_number='53')

    def _add_auxiliary_crews(self, board):
        tractor = self._add_tractor()
        call_command('prepare_deputy_fleet', tractor_only=True)
        for code, category in AUXILIARY_CATEGORIES.items():
            role, _ = Role.objects.get_or_create(code=code, defaults={'name': category.label})
            kind, _ = EquipmentType.objects.get_or_create(name=category.equipment_type)
            equipment = tractor if code == 'crew_tractor' else Equipment.objects.create(
                equipment_type=kind, garage_number=f'{kind.name} № {category.numbers[0]}',
            )
            person = Employee.objects.create(full_name=f'Тест {category.label}', rotation='График №12 Бригада 1', status=Employee.Status.ACTIVE,
                                             base_specialization=ProductionSpecialization.objects.get(code=category.specialization))
            board.beds[code] = {'employee': person.pk, 'shift': 'day'}
            prepared = open_housing_crew(board, role=role, actor=self.deputy)
            self.assertEqual(prepared.slots.filter(equipment=equipment, shift_type='day').update(employee=person), 1)
        board.save(update_fields=['beds'])

    def test_watch_transfer_copies_all_categories_both_shifts_and_second_seats(self):
        board, plan, _, _, _ = self._prepared_watch_with_two_crews()
        self._add_auxiliary_crews(board)
        url = reverse('deputy_mining_manager_watch_transfer', args=[board.pk])
        preview = self.client.get(url).json()['payload']
        self.assertEqual((preview['category_count'], preview['assignment_count']), (11, 12))
        self.assertFalse(CrewPlan.objects.filter(status=CrewPlanStatus.DRAFT).exists())
        self.assertEqual(self.transfer_housing_plan(plan).status_code, 409)  # cached one-category client
        response = self.client.post(url, {'snapshot': preview['snapshot']}, content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        seats = CrewPlanSlot.objects.filter(plan__housing_preparation=board).filter(
            models.Q(employee__isnull=False) | models.Q(secondary_employee__isnull=False),
        )
        for slot in seats:
            daily = CrewPlanSlot.objects.get(plan__status=CrewPlanStatus.DRAFT, plan__role_id=slot.plan.role_id,
                                             equipment_id=slot.equipment_id, shift_type=slot.shift_type)
            self.assertEqual((daily.employee_id, daily.secondary_employee_id), (slot.employee_id, slot.secondary_employee_id))
        self.assertEqual(CrewPlan.objects.filter(housing_preparation=board, preparation_transferred_at__isnull=False).count(), 11)
        self.assertEqual(self.client.post(url, {'snapshot': preview['snapshot']}, content_type='application/json').status_code, 400)
        self.assertFalse(CrewPlan.objects.filter(status=CrewPlanStatus.PUBLISHED).exists())
        self.assertEqual(EquipmentAssignment.objects.count(), 1)

    def test_watch_transfer_rechecks_unopened_category_and_rolls_back_other_categories_on_conflict(self):
        board, _, other, excavator, _ = self._prepared_watch_with_two_crews()
        url = reverse('deputy_mining_manager_watch_transfer', args=[board.pk])
        preview = self.client.get(url).json()['payload']
        CrewPlan.objects.filter(pk=other.pk).update(version=models.F('version') + 1)
        response = self.client.post(url, {'snapshot': preview['snapshot']}, content_type='application/json')
        self.assertEqual(response.status_code, 409)
        self.assertFalse(CrewPlan.objects.filter(status=CrewPlanStatus.DRAFT).exists())
        daily, _ = get_or_create_crew_draft(role=self.excavator_role, actor=self.deputy)
        daily.slots.filter(equipment=excavator, shift_type='day').update(employee=self.driver)
        snapshot = self.client.get(url).json()['payload']['snapshot']
        result = self.client.post(url, {'snapshot': snapshot}, content_type='application/json')
        self.assertEqual(result.status_code, 400)
        self.assertEqual(result.json()['code'], 'occupied_draft_slot')
        self.assertFalse(CrewPlan.objects.filter(status=CrewPlanStatus.DRAFT, role=self.driver_role).exists())
        self.assertFalse(CrewPlan.objects.filter(housing_preparation=board, preparation_transferred_at__isnull=False).exists())
        self.assertEqual(daily.slots.get(equipment=excavator, shift_type='day').employee_id, self.driver.pk)

    def test_watch_transfer_resumes_after_legacy_transfer_and_excludes_other_watch(self):
        board, plan, other, excavator, operator = self._prepared_watch_with_two_crews()
        plan.preparation_transferred_at = timezone.now()
        plan.save(update_fields=['preparation_transferred_at'])
        url = reverse('deputy_mining_manager_watch_transfer', args=[board.pk])
        outgoing = Client()
        self.authenticate(outgoing, board.created_by)
        self.assertEqual(outgoing.get(url).status_code, 404)
        preview = self.client.get(url).json()['payload']
        self.assertEqual(preview['snapshot']['versions'], {str(other.pk): other.version})
        response = outgoing.post(url, {'snapshot': preview['snapshot']}, content_type='application/json')
        self.assertEqual(response.status_code, 404)
        result = self.client.post(url, {'snapshot': preview['snapshot']}, content_type='application/json')
        self.assertEqual(result.status_code, 200, result.content)
        self.assertFalse(CrewPlan.objects.filter(status=CrewPlanStatus.DRAFT, role=plan.role).exists())
        self.assertEqual(CrewPlanSlot.objects.get(plan__status=CrewPlanStatus.DRAFT,
                                                 equipment=excavator, shift_type='day').employee_id, operator.pk)

    def test_housing_transfer_rolls_back_if_it_would_overwrite_current_crew(self):
        _, future, incoming, unassigned, clerk_access, _ = self.housing_workspaces()
        plan = self.housing_plan(future)
        self.assertEqual(self.set_housing_seat(plan, incoming, equipment=self.truck_1, shift='day').status_code, 200)
        plan.refresh_from_db()
        self.assertEqual(self.set_housing_seat(plan, unassigned).status_code, 200)
        plan.refresh_from_db()
        activate_preparation(board_id=future.pk, revision=future.revision, access=clerk_access)
        daily = self.create_draft()
        self.assertEqual(self.set_housing_seat(daily, self.driver).status_code, 403)
        self.authenticate(self.client, clerk_access)  # Пока не передана техника, действует прежняя вахта.
        self.assertEqual(self.set_housing_seat(daily, self.driver).status_code, 200)
        self.authenticate(self.client, self.deputy_access)
        response = self.transfer_housing_plan(plan)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['code'], 'occupied_draft_slot')
        self.assertIsNone(daily.slots.get(equipment=self.truck_1, shift_type='day').employee_id)
        self.assertEqual(daily.slots.get(equipment=self.truck_2, shift_type='night').employee_id, self.driver.pk)
        plan.refresh_from_db()
        self.assertIsNone(plan.preparation_transferred_at)

    def test_employee_card_transfer_publishes_only_the_removal_and_preserves_other_draft_edits(self):
        original = self.create_draft()
        self.publish(original)
        other = Employee.objects.create(
            full_name='Резервов Проверочный Водитель', status=Employee.Status.ACTIVE,
            work_schedule=WorkSchedule.objects.get(code='schedule_12'), brigade_number=3,
            work_category=Employee.WorkCategory.DRIVER,
        )
        draft = self.create_draft()
        edited = self.client.post(reverse('deputy_mining_manager_slot'), {
            'plan_id': draft.pk, 'expected_version': draft.version, 'equipment_id': self.truck_2.pk,
            'shift_type': WorkShiftType.SHIFT_2, 'employee_id': other.pk,
        }, content_type='application/json')
        self.assertEqual(edited.status_code, 200, edited.content)
        draft.refresh_from_db()
        response = self.client.post(reverse('deputy_off_equipment_transfer'), {
            'plan_id': draft.pk, 'expected_plan_version': draft.version, 'work_date': draft.work_date.isoformat(),
            'employee_id': self.driver.pk, 'status': OffEquipmentStatus.SUSPENDED,
            'shift_type': WorkShiftType.SHIFT_1, 'location': 'Площадка сборки',
        }, content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        original.refresh_from_db()
        self.assertEqual(original.status, CrewPlanStatus.SUPERSEDED)
        self.assertTrue(original.slots.filter(employee=self.driver).exists())
        live = CrewPlan.objects.get(role=self.driver_role, work_date=draft.work_date, status=CrewPlanStatus.PUBLISHED)
        self.assertFalse(live.slots.filter(employee_id__in=[self.driver.pk, other.pk]).exists())
        next_draft = CrewPlan.objects.get(pk=response.json()['payload']['plan']['id'])
        self.assertTrue(next_draft.slots.filter(equipment=self.truck_2, employee=other, baseline_employee=None).exists())
        self.assertFalse(EquipmentAssignment.objects.filter(employee=self.driver, ended_at__isnull=True).exists())
        duty = CrewOffEquipment.objects.get(employee=self.driver, work_date=draft.work_date)
        self.assertEqual((duty.status, duty.location), (OffEquipmentStatus.SUSPENDED, 'Площадка сборки'))
        self.assertContains(self.client.get(reverse('deputy_off_equipment')), self.driver.full_name)

    def test_employee_card_transfer_checks_draft_version_and_open_shift(self):
        plan = self.create_draft()
        body = {
            'plan_id': plan.pk, 'expected_plan_version': plan.version, 'work_date': plan.work_date.isoformat(),
            'employee_id': self.driver.pk, 'status': OffEquipmentStatus.RESERVE, 'shift_type': WorkShiftType.SHIFT_1,
        }
        url = reverse('deputy_off_equipment_transfer')
        stale = self.client.post(url, {**body, 'expected_plan_version': plan.version + 1}, content_type='application/json')
        self.assertEqual(stale.status_code, 409, stale.content)
        EmployeeShift.objects.create(
            employee=self.driver, equipment=self.truck_1, shift_type=WorkShiftType.SHIFT_1,
            opened_at=timezone.now(), opened_by=self.driver,
        )
        opened = self.client.post(url, body, content_type='application/json')
        self.assertEqual(opened.status_code, 400)
        self.assertIn('открыта смена', opened.json()['error'])
        self.assertTrue(plan.slots.filter(equipment=self.truck_1, employee=self.driver).exists())
        self.assertFalse(CrewOffEquipment.objects.filter(employee=self.driver).exists())

    def test_employee_card_can_move_a_free_legacy_driver_into_reserve(self):
        worker, _access = self.create_employee_with_access(
            'Проверкин Свободный Водитель', self.driver_role, phone='+79000000972', access_code='219972',
        )
        plan = self.create_draft()
        response = self.client.post(reverse('deputy_off_equipment_transfer'), {
            'plan_id': plan.pk, 'expected_plan_version': plan.version, 'work_date': plan.work_date.isoformat(),
            'employee_id': worker.pk, 'status': OffEquipmentStatus.RESERVE, 'shift_type': WorkShiftType.SHIFT_2,
        }, content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['payload']['plan']['id'], plan.pk)
        self.assertEqual(CrewOffEquipment.objects.get(employee=worker).status, OffEquipmentStatus.RESERVE)
        self.assertFalse(CrewPlan.objects.filter(status=CrewPlanStatus.PUBLISHED).exists())

    def test_off_equipment_publication_is_read_by_settlement_and_blocks_equipment_until_return(self):
        from types import SimpleNamespace

        from settlement.views import _employee_profiles, _resident_work_display

        moment = timezone.now()
        day = production_work_date(moment)
        person = Employee.objects.create(
            full_name='Проверкин Тестовый Водитель', status=Employee.Status.ACTIVE,
            work_schedule=WorkSchedule.objects.get(code='schedule_12'), brigade_number=3,
            work_category=Employee.WorkCategory.DRIVER,
        )
        url = reverse('deputy_off_equipment')
        search_url = url + '?q=Проверкин'
        self.assertContains(self.client.get(search_url), 'Требует уточнения')
        body = {
            'employee_id': person.pk, 'work_date': day.isoformat(), 'status': OffEquipmentStatus.SUSPENDED,
            'shift_type': WorkShiftType.SHIFT_1, 'location': 'Площадка сборки · помощь слесарям',
        }
        self.assertRedirects(self.client.post(search_url, body), search_url, fetch_redirect_response=False)
        entry = CrewOffEquipment.objects.get(employee=person, work_date=day)
        self.assertEqual(entry.status, OffEquipmentStatus.SUSPENDED)
        self.assertTrue(off_equipment_on(day + timedelta(days=1), employee_ids=[person.pk]).exists())

        resident = SimpleNamespace(organization='')
        profile = _employee_profiles([person], moment=moment, settlement_date=day)[person.pk]
        display = _resident_work_display(resident, None, profile, from_excel=True)
        self.assertIn('Площадка сборки', display['work_label'])
        self.assertEqual(display['assignment_warning'], '')

        response = self.upload_crew_excel(
            [['Самосвал БЕЛАЗ', self.truck_2.garage_number, person.full_name, None]],
            selections={'factual': '1'},
        )
        self.assertContains(response, OffEquipmentStatus.SUSPENDED.label, status_code=400)
        self.assertFalse(CrewPlan.objects.filter(status=CrewPlanStatus.PUBLISHED).exists())

        plan = self.create_draft()
        slot_body = {
            'plan_id': plan.pk, 'expected_version': plan.version, 'equipment_id': self.truck_2.pk,
            'shift_type': WorkShiftType.SHIFT_1, 'employee_id': person.pk, 'factual': True,
        }
        response = self.client.post(reverse('deputy_mining_manager_slot'), slot_body, content_type='application/json')
        self.assertEqual(response.json()['code'], 'crew_off_equipment')
        body['expected_version'] = entry.updated_at.isoformat()
        response = self.client.post(search_url, {**body, 'status': OffEquipmentStatus.RESERVE})
        self.assertContains(response, 'Сначала подтвердите возврат', status_code=400)
        response = self.client.post(search_url, {**body, 'status': OffEquipmentStatus.CLEARED})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(off_equipment_on(day + timedelta(days=1), employee_ids=[person.pk]).exists())
        self.assertEqual(self.client.post(
            reverse('deputy_mining_manager_slot'), slot_body, content_type='application/json',
        ).status_code, 200)

    def test_reserve_is_cleared_only_when_the_crew_is_published(self):
        person = Employee.objects.create(
            full_name='Резервов Тестовый Водитель', status=Employee.Status.ACTIVE,
            work_schedule=WorkSchedule.objects.get(code='schedule_12'), brigade_number=3,
            work_category=Employee.WorkCategory.DRIVER,
        )
        day = production_work_date()
        url = reverse('deputy_off_equipment')
        data = {'work_date': day.isoformat(), 'status': OffEquipmentStatus.RESERVE, 'shift_type': WorkShiftType.SHIFT_1}
        self.assertEqual(self.client.post(url, {**data, 'employee_id': self.driver.pk}).status_code, 400)
        self.assertEqual(self.client.post(url, {**data, 'employee_id': person.pk}).status_code, 302)
        plan = self.create_draft()
        response = self.client.post(reverse('deputy_mining_manager_slot'), {
            'plan_id': plan.pk, 'expected_version': plan.version, 'equipment_id': self.truck_2.pk,
            'shift_type': WorkShiftType.SHIFT_1, 'employee_id': person.pk,
        }, content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(off_equipment_on(day, employee_ids=[person.pk]).exists())
        published = self.client.post(reverse('deputy_mining_manager_publish'), {
            'plan_id': plan.pk, 'expected_version': response.json()['payload']['plan']['version'],
        }, content_type='application/json')
        self.assertEqual(published.status_code, 200, published.content)
        self.assertFalse(off_equipment_on(day, employee_ids=[person.pk]).exists())

    def setUp(self):
        self.deputy_role, _created = Role.objects.update_or_create(
            code='deputy_mining_manager',
            defaults={
                'name': 'Зам. начальника горного участка',
                'is_active': True,
            },
        )
        self.driver_role = Role.objects.create(code='driver', name='Водитель самосвала')
        self.excavator_role = Role.objects.create(
            code='excavator_operator',
            name='Машинист экскаватора',
        )
        self.deputy, self.deputy_access = self.create_employee_with_access(
            'Заместитель начальника участка',
            self.deputy_role,
            phone='+79000000010',
            access_code='610001',
        )
        DeputySeat.objects.update_or_create(code='a', defaults={'employee': self.deputy})
        self.driver, self.driver_access = self.create_employee_with_access(
            'Иванов Сергей Петрович',
            self.driver_role,
            phone='+79000000001',
            access_code='210001',
            personnel_number='Т-001',
            position='Водитель самосвала',
            rotation='График №12/1 Бригада 1',
        )

        self.truck_type = EquipmentType.objects.create(name='Самосвал')
        self.truck_model = EquipmentModel.objects.create(
            equipment_type=self.truck_type,
            name='БелАЗ тестовый',
            fuel_capacity_limit_l='2000',
        )
        self.truck_1 = Equipment.objects.create(
            equipment_type=self.truck_type,
            model=self.truck_model,
            garage_number='Т-01',
        )
        self.truck_2 = Equipment.objects.create(
            equipment_type=self.truck_type,
            model=self.truck_model,
            garage_number='Т-02',
        )
        self.original_assignment, _created = set_active_equipment_assignment(
            employee=self.driver,
            role=self.driver_role,
            equipment=self.truck_1,
            shift_type=WorkShiftType.SHIFT_1,
            assigned_by=self.deputy,
        )

        dormitory = Dormitory.objects.create(number='Тест')
        block = DormitoryBlock.objects.create(dormitory=dormitory, name='Блок')
        section = DormitorySection.objects.create(block=block, name='Секция')
        DriverPrimaryRegistration.objects.create(
            employee=self.driver,
            dormitory_section=section,
        )

        self.authenticate(self.client, self.deputy_access)

    def create_employee_with_access(
        self,
        full_name,
        role,
        *,
        phone,
        access_code,
        **employee_fields,
    ):
        if role != self.deputy_role and not {'rotation', 'brigade_number', 'work_schedule'}.intersection(employee_fields):
            employee_fields['rotation'] = 'График №12/1 Бригада 1'
        employee = Employee.objects.create(
            full_name=full_name,
            phone=phone,
            status=Employee.Status.ACTIVE,
            is_active=True,
            **employee_fields,
        )
        access = EmployeeAccess.objects.create(
            employee=employee,
            role=role,
            access_code=access_code,
            status=EmployeeAccess.Status.ACTIVATED,
            is_active=True,
        )
        return employee, access

    def authenticate(self, client, access):
        session = client.session
        session['employee_access_id'] = access.id
        session.save()

    def test_crew_plan_marks_new_driver_without_changing_assignment(self):
        from .deputy_views import build_crew_plan_payload

        self.driver.hired_at = timezone.localdate()
        self.driver.save(update_fields=['hired_at'])
        plan = self.create_draft()
        payload = build_crew_plan_payload(plan, deputy=self.deputy)
        person = next(
            slot['employee'] for row in payload['rows'] for slot in row['slots']
            if slot['employee'] and slot['employee']['id'] == self.driver.pk
        )
        self.assertEqual(person['newcomer'], 'Новенький')
        self.original_assignment.refresh_from_db()
        self.assertEqual(self.original_assignment.employee_id, self.driver.pk)
        self.assertEqual(self.original_assignment.equipment_id, self.truck_1.pk)

    def test_newcomer_overview_uses_visible_seats_and_off_equipment_shift_without_creating_plans(self):
        day = production_work_date()
        self.driver.hired_at = day
        self.driver.save(update_fields=['hired_at'])
        reserve, _ = self.create_employee_with_access(
            'Резерв Тестовая', self.driver_role, phone='+79000000441', access_code='210441',
            hired_at=day - timedelta(days=4), sex=Employee.Sex.FEMALE,
        )
        opened = timezone.now() - timedelta(days=2)
        EmployeeShift.objects.create(
            employee=reserve, shift_type='day', opened_at=opened, closed_at=opened + timedelta(hours=1),
        )
        CrewOffEquipment.objects.create(
            work_date=production_work_date(), employee=reserve, status=OffEquipmentStatus.RESERVE, shift_type='night',
        )
        other, _ = self.create_employee_with_access(
            'Другая Вахта', self.driver_role, phone='+79000000442', access_code='210442',
            hired_at=day, work_schedule=WorkSchedule.objects.get(code='schedule_12'), brigade_number=1,
        )

        people = {row['id']: row for row in self.client.get(reverse('deputy_placement_people')).json()['people']}
        self.assertNotIn(other.pk, people)
        self.assertEqual(people[self.driver.pk]['newcomer'], 'Новенький')
        self.assertEqual(people[self.driver.pk]['newcomer_group'], 'assigned')
        self.assertEqual(people[self.driver.pk]['places'][0]['number'], 'Т-01')
        self.assertEqual(people[self.driver.pk]['places'][0]['shift'], 'day')
        self.assertEqual(people[reserve.pk]['newcomer'], 'Первая вахта')
        self.assertEqual(people[reserve.pk]['off_equipment'], 'Резерв')
        self.assertTrue(people[reserve.pk]['is_reserve'])
        self.assertEqual(people[reserve.pk]['off_equipment_shift'], '')
        self.assertEqual(people[reserve.pk]['places'], [])
        self.assertEqual(people[reserve.pk]['newcomer_group'], 'waiting')
        self.assertFalse(CrewPlan.objects.exists())

    def test_newcomer_groups_in_plan_keep_people_without_a_machine_separate_from_other_professions(self):
        call_command('prepare_deputy_fleet')
        _, board, incoming, free, _, _ = self.housing_workspaces()
        Employee.objects.filter(pk__in=[incoming.pk, free.pk, self.driver.pk]).update(hired_at=board.arrival_from)
        driver = Employee.objects.create(
            full_name='Выбор специализации', personnel_position=PersonnelPosition.objects.get(
                name='Водитель автомобиля грузового'),
            status=Employee.Status.ACTIVE, hired_at=board.arrival_from, rotation='График №12 Бригада 1',
        )
        mechanic = Employee.objects.create(
            full_name='Механик без техники', position='Механик', status=Employee.Status.ACTIVE,
            hired_at=board.arrival_from, rotation='График №12 Бригада 1',
        )
        plan = self.housing_plan(board)
        plan.slots.filter(equipment=self.truck_1, shift_type='night').update(secondary_employee=incoming)
        before = list(plan.slots.order_by('pk').values())
        query = {'housing': board.pk, 'date': board.arrival_from}
        people = {row['id']: row for row in self.client.get(reverse('deputy_placement_people'), query).json()['people']}
        self.assertEqual({pk: row['newcomer_group'] for pk, row in people.items()}, {
            incoming.pk: 'assigned', free.pk: 'waiting', driver.pk: 'waiting', mechanic.pk: 'other',
        })
        self.assertEqual(people[incoming.pk]['places'][0]['position'], 'secondary')
        self.assertEqual(people[incoming.pk]['places'][0]['shift'], 'night')
        self.assertEqual(people[mechanic.pk]['position_label'], 'Механик')
        self.assertTrue(people[driver.pk]['needs_specialization'])
        self.assertEqual(people[driver.pk]['choice_roles'], [])
        self.assertEqual(people[driver.pk]['off_equipment'], 'Требует уточнения')
        self.assertEqual(list(plan.slots.order_by('pk').values()), before)
        self.assertEqual(CrewPlan.objects.count(), 1)

    def create_draft(self):
        plan, _created = get_or_create_crew_draft(
            role=self.driver_role,
            actor=self.deputy,
        )
        return plan

    def crew_excel_bytes(self, rows):
        workbook = Workbook()
        workbook.active.title = 'Старая версия'
        sheet = workbook.create_sheet('Лист1')
        sheet.append([None, None, 'смена 1', 'смена 2'])
        for row in rows:
            sheet.append(row)
        data = BytesIO()
        workbook.save(data)
        return data.getvalue()

    def upload_crew_excel(self, rows, *, work_date=None, confirmation='', selections=None):
        payload = rows if isinstance(rows, bytes) else self.crew_excel_bytes(rows)
        return self.client.post(
            reverse('deputy_mining_manager_import'),
            {
                'work_date': (work_date or production_work_date()).isoformat(),
                'workbook': SimpleUploadedFile('Расстановка.xlsx', payload),
                'draft_confirmation': confirmation,
                **(selections or {}),
            },
        )

    def test_new_schedule_assigns_later_hires_to_one_deputy_without_a_brigade(self):
        from rotations.employee_watch_profile_changes import watch_profiles_on_date
        from users.watch_rules import save_watch_rules, watch_rule_editor

        today = timezone.localdate()
        schedule = WorkSchedule.objects.create(code='new_schedule_17', name='Новый график №17', brigade_count=0)
        first_hire, _ = self.create_employee_with_access(
            'Первый водитель нового графика', self.driver_role, phone='+79000009511', access_code='910511',
            work_schedule=schedule,
        )
        other, other_access = self.create_employee_with_access(
            'Второй заместитель по должности', self.deputy_role, phone='+79000009512', access_code='910512',
        )
        DeputySeat.objects.filter(code='b').update(employee=other)
        admin_role, _ = Role.objects.get_or_create(code='admin', defaults={'name': 'Администратор'})
        _, admin_access = self.create_employee_with_access(
            'Администратор графиков', admin_role, phone='+79000009513', access_code='910513',
        )
        self.assertFalse(watch_profiles_on_date(today, [first_hire.pk])[first_hire.pk].watch_seat)
        save_watch_rules(effective_from=today, changes={schedule.code: {0: 'b'}},
                         expected_revision=watch_rule_editor(today)['revision'], actor_access_id=admin_access.pk)
        later_hire, _ = self.create_employee_with_access(
            'Новый водитель после привязки', self.driver_role, phone='+79000009514', access_code='910514',
            work_schedule=schedule, hired_at=today,
        )
        workers = {first_hire.pk, later_hire.pk}
        url = reverse('deputy_placement_people')
        with patch('assignments.deputy_views.production_work_date', return_value=today), patch(
            'assignments.crew_search.production_work_date', return_value=today,
        ):
            self.assertTrue(workers.isdisjoint(row['id'] for row in self.client.get(url).json()['people']))
            self.authenticate(self.client, other_access)
            self.assertTrue(workers.issubset(row['id'] for row in self.client.get(url).json()['people']))
        before = watch_profiles_on_date(today - timedelta(days=1), workers)
        self.assertTrue(all(not profile.watch_seat for profile in before.values()))
        self.original_assignment.refresh_from_db()
        self.assertIsNone(self.original_assignment.ended_at)

    def test_successor_inherits_only_numbered_watch_without_changing_assignments(self):
        successor, access = self.create_employee_with_access(
            'Руководитель с другой фамилией', self.deputy_role, phone='+79000009051', access_code='910051',
        )
        other, _ = self.create_employee_with_access(
            'Водитель другой вахты', self.driver_role, phone='+79000009052', access_code='910052',
            work_schedule=WorkSchedule.objects.get(code='schedule_12'), brigade_number=1,
        )
        own, _ = self.create_employee_with_access(
            'Водитель первой вахты', self.driver_role, phone='+79000009053', access_code='910053',
            work_schedule=WorkSchedule.objects.get(code='schedule_11'), brigade_number=2,
        )
        url = reverse('deputy_placement_people')
        DeputySeat.objects.filter(code='a').update(employee=successor)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.authenticate(self.client, access)
        visible = {row['id'] for row in self.client.get(url).json()['people']}
        self.assertIn(own.pk, visible)
        self.assertNotIn(other.pk, visible)
        denied = self.upload_crew_excel([['Самосвал', self.truck_2.garage_number, other.full_name, None]])
        self.assertContains(denied, 'не входит в эту вахту', status_code=400)
        self.original_assignment.refresh_from_db()
        self.assertIsNone(self.original_assignment.ended_at)
        self.assertEqual(self.original_assignment.equipment_id, self.truck_1.pk)

    def test_excel_import_publishes_a_swap_and_repeat_is_a_no_op(self):
        second, _ = self.create_employee_with_access(
            'Петров Николай Иванович',
            self.driver_role,
            phone='+79000000011',
            access_code='210011',
            position='Водитель самосвала',
        )
        set_active_equipment_assignment(
            employee=second, role=self.driver_role, equipment=self.truck_1,
            shift_type=WorkShiftType.SHIFT_2, assigned_by=self.deputy,
        )
        rows = [
            ['Самосвал БЕЛАЗ', self.truck_1.garage_number, 'Петров Н. И.', self.driver.full_name],
            ['Автокран', '103', None, 'Машинист крана'],
        ]
        response = self.upload_crew_excel(rows)
        self.assertContains(response, 'Расстановка опубликована')
        self.assertContains(response, 'Автокран')
        plan = CrewPlan.objects.get(role=self.driver_role, status=CrewPlanStatus.PUBLISHED)
        self.assertEqual(plan.published_by, self.deputy)
        self.assertEqual(get_active_equipment_assignment(second, 'driver').shift_type, WorkShiftType.SHIFT_1)
        self.assertEqual(get_active_equipment_assignment(self.driver, 'driver').shift_type, WorkShiftType.SHIFT_2)
        self.assertContains(self.upload_crew_excel(rows), 'Назначения уже совпадают')
        self.assertEqual(CrewPlan.objects.filter(role=self.driver_role, published_at__isnull=False).count(), 1)

    def test_equipment_icons_match_tabs_rows_and_off_equipment_navigation(self):
        from django.contrib.staticfiles import finders
        from django.templatetags.static import static

        self._add_tractor()
        call_command('prepare_deputy_fleet')
        Equipment.objects.create(equipment_type=EquipmentType.objects.create(name='Экскаватор'), garage_number='6')
        icons = {
            'driver': 'truck-green.png', 'excavator_operator': 'excavator-green.png',
            'crew_bus': 'bus.svg', 'crew_kdm': 'kdm.svg', 'crew_prm': 'prm.svg',
            'crew_tractor': 'tractor.svg',
            'crew_planner': 'planner.svg', 'crew_dozer': 'dozer.svg',
            'crew_wheel_dozer': 'wheel-dozer.svg', 'crew_grader': 'grader.svg', 'crew_roller': 'roller.svg',
        }
        duty = self.client.get(reverse('deputy_off_equipment'))
        for role, filename in icons.items():
            with self.subTest(role=role):
                path = f'img/equipment/{filename}'
                self.assertTrue(finders.find(path))
                url = static(path)
                self.assertContains(duty, f'src="{url}"')
                data = self.client.get(reverse('deputy_mining_manager_placement_data'), {'role': role}).json()['payload']
                tabs = {item['code']: item['icon_url'] for item in data['categories']}
                self.assertEqual(tabs[role], url)
                self.assertEqual({row['equipment']['icon_url'] for row in data['rows']}, {url})

    def test_tractor_setup_uses_existing_directory_without_changing_crews_or_access(self):
        with self.assertRaisesMessage(CommandError, 'нет действующей техники'):
            call_command('prepare_deputy_fleet', tractor_only=True)
        machine = Equipment.objects.create(equipment_type=self.truck_type, garage_number='53')
        self.create_draft()
        machine.equipment_type = EquipmentType.objects.create(name='Тягач')
        machine.save(update_fields=['equipment_type'])

        def snapshot():
            return [list(model.objects.order_by('pk').values()) for model in (
                Equipment, EquipmentType, CrewPlan, CrewPlanSlot, EquipmentAssignment, Employee, EmployeeAccess,
            )]

        before = snapshot()
        roles = set(Role.objects.values_list('code', flat=True))
        call_command('prepare_deputy_fleet', tractor_only=True, dry_run=True)
        self.assertFalse(Role.objects.filter(code='crew_tractor').exists())
        self.assertFalse(ProductionSpecialization.objects.filter(code='cargo_tractor_driver').exists())
        for _ in range(2):
            call_command('prepare_deputy_fleet', tractor_only=True)
        self.assertEqual(set(Role.objects.values_list('code', flat=True)) - roles, {'crew_tractor'})
        self.assertFalse(ProductionSpecialization.objects.filter(code='cargo_tractor_driver').exists())
        self.assertEqual(snapshot(), before)
        call_command('prepare_deputy_fleet')
        self.assertEqual(list(Equipment.objects.filter(garage_number='53')), [machine])

    def test_tractor_tab_for_both_watches_uses_type_not_garage_number(self):
        tractor = Equipment.objects.create(equipment_type=EquipmentType.objects.create(name='тягач'), garage_number='53')
        call_command('prepare_deputy_fleet', tractor_only=True)
        Equipment.objects.create(equipment_type=tractor.equipment_type, garage_number='7')
        Equipment.objects.create(equipment_type=tractor.equipment_type, garage_number='54', is_active=False)
        Equipment.objects.create(equipment_type=self.truck_type, garage_number='53')
        _, board, *_ = self.housing_workspaces()
        url = reverse('deputy_mining_manager_placement_data')
        for query in ({}, {'housing': board.pk}):
            trucks = self.client.get(url, query).json()['payload']
            tab = next(c for c in trucks['categories'] if c['code'] == 'crew_tractor')
            self.assertEqual(tab['label'], 'Тягачи')
            self.assertNotIn(tractor.pk, [r['equipment']['id'] for r in trucks['rows']])
            self.assertIn('53', [r['equipment']['label'] for r in trucks['rows']])
            data = self.client.get(url, {**query, 'role': 'crew_tractor'}).json()['payload']
            self.assertEqual(data['role']['primary_label'], 'Водитель')
            self.assertEqual(data['secondary_employee_label'], 'Стажёр')
            self.assertEqual([r['equipment']['label'] for r in data['rows']], ['7', '53'])
            row = data['rows'][1]
            self.assertEqual(row['equipment']['id'], tractor.pk)
            self.assertEqual(row['equipment']['type_label'].casefold(), 'тягач')
            self.assertEqual({s['shift_type'] for s in row['slots']}, {'day', 'night'})

    def test_retyped_published_truck_appears_once_in_live_exports_without_opening_tractor_plan(self):
        machine = Equipment.objects.create(equipment_type=self.truck_type, garage_number='53')
        trucks = self.create_draft()
        self.publish(trucks)
        machine.equipment_type = EquipmentType.objects.create(name='Тягач')
        machine.save(update_fields=['equipment_type'])
        call_command('prepare_deputy_fleet', tractor_only=True)
        before = list(CrewPlanSlot.objects.order_by('pk').values())
        url = reverse('deputy_mining_manager_export', args=[trucks.pk])
        for params in ({}, {'contractors': '1'}, {'format': 'image'}):
            result = self.client.get(url, params)
            if 'format' in params:
                pairs = [(r['type'], r['number']) for r in result.json()['rows']]
            else:
                pairs = [row[:2] for row in load_workbook(BytesIO(result.content)).active.iter_rows(
                    min_row=3, values_only=True,
                )]
            self.assertEqual([kind for kind, number in pairs if number == '53'], ['Тягач'])
        self.assertEqual(list(CrewPlanSlot.objects.order_by('pk').values()), before)
        self.assertFalse(CrewPlan.objects.filter(role__code='crew_tractor').exists())

    def _retype_assigned_truck(self):
        machine = self.truck_1
        machine.garage_number = '53'
        machine.save(update_fields=['garage_number'])
        trucks = self.create_draft()
        self.publish(trucks)
        machine.equipment_type = EquipmentType.objects.create(name='Тягач')
        machine.save(update_fields=['equipment_type'])
        call_command('prepare_deputy_fleet', tractor_only=True)
        return trucks, get_or_create_crew_draft(role='crew_tractor', actor=self.deputy)[0]

    def _tractor_picker(self):
        response = self.client.get(reverse('deputy_mining_manager_placement_data'), {'role': 'crew_tractor'})
        self.assertEqual(response.status_code, 200)
        return response.json()['payload']

    def test_tractor_picker_includes_all_driver_titles_of_this_watch_but_not_office_staff(self):
        self._add_tractor()
        call_command('prepare_deputy_fleet', tractor_only=True)

        def person(name, code=None, title='', rotation='График №12/1 Бригада 1'):
            return Employee.objects.create(
                full_name=name, status=Employee.Status.ACTIVE, rotation=rotation, position=title,
                personnel_position=PersonnelPosition.objects.get(code=code) if code else None,
            )

        haul = person('Уряшев Тестовый', 'position_001')
        cargo = person('Условный Грузовой', 'position_003')
        legacy = person('Условный Водитель', title='Водитель автомобиля грузового')
        drivers = [
            person('Условный Легковой', 'position_007'),
            person('Условный Погрузчик', 'position_008'),
            person('Условный Спецмашина', title='Водитель специального автомобиля'),
            person('Условный Экспедитор', title='Водитель-экспедитор'),
        ]
        excluded = [
            person('Условный Табельщик', title='Табельщик'),
            person('Диспетчер с прежней специализацией', title='Диспетчер'),
            person('Условный Делопроизводитель', 'position_020', title='Водитель самосвала'),
            person('Условный Слесарь', 'position_005'),
            person('Условный Офис', title='Инструктор водителей'),
            person('Условный Другой вахты', 'position_001', rotation='График №12 Бригада 1'),
        ]
        Employee.objects.filter(pk=excluded[1].pk).update(
            base_specialization=ProductionSpecialization.objects.get(code='haul_truck_driver'),
        )
        data = self._tractor_picker()
        candidates = {p['id'] for p in data['factual_candidates'] + data['employees']}
        self.assertTrue({haul.pk, cargo.pk, legacy.pk} <= candidates)
        self.assertTrue({p.pk for p in drivers} <= {p['id'] for p in data['factual_candidates']})
        self.assertFalse(candidates.intersection(p.pk for p in excluded))

    def test_tractor_picker_can_find_a_driver_of_another_machine_without_freeing_his_seat(self):
        self.truck_1.garage_number = '54'
        self.truck_1.save(update_fields=['garage_number'])
        self.original_assignment.shift_type = 'night'
        self.original_assignment.save(update_fields=['shift_type'])
        self.publish(self.create_draft())
        self._add_tractor()
        call_command('prepare_deputy_fleet', tractor_only=True)
        before = list(EquipmentAssignment.objects.order_by('pk').values())
        data = self._tractor_picker()
        self.assertNotIn(self.driver.pk, {p['id'] for p in data['employees']})
        found = [p for p in data.get('booked_drivers', []) if p['id'] == self.driver.pk]
        self.assertEqual(len(found), 1)
        self.assertIn('54', found[0]['assigned_label'])
        self.assertIn('ночь', found[0]['assigned_label'].casefold())
        self.assertTrue(found[0]['truck_move'])
        self.assertFalse(found[0]['busy'])
        self.assertEqual(list(EquipmentAssignment.objects.order_by('pk').values()), before)

    def _tractor_move(self, *, draft_only=False):
        self.truck_1.garage_number = '54'
        self.truck_1.save(update_fields=['garage_number'])
        self.original_assignment.shift_type = 'night'
        self.original_assignment.save(update_fields=['shift_type'])
        if draft_only:
            self.original_assignment.delete()
            self.create_draft().slots.filter(equipment=self.truck_1, shift_type='night').update(employee=self.driver)
        else:
            self.publish(self.create_draft())
        tractor = self._add_tractor()
        call_command('prepare_deputy_fleet', tractor_only=True)
        data = self._tractor_picker()
        person = next(p for p in data['booked_drivers'] if p['id'] == self.driver.pk)
        return dict(plan_id=data['plan']['id'], expected_version=data['plan']['version'], equipment_id=tractor.pk,
                    shift_type='night', position='primary', employee_id=self.driver.pk, truck_move=person['truck_move'])

    def _tractor_post(self, body, *, publish=False, status=200):
        response = self.client.post(reverse('deputy_mining_manager_' + ('publish' if publish else 'slot')),
                                    body, content_type='application/json')
        self.assertEqual(response.status_code, status, response.content[:500])
        return response.json().get('payload')

    def test_tractor_move_only_publishes_the_one_truck_release_and_target_after_confirmation(self):
        body = self._tractor_move()
        before = list(EquipmentAssignment.objects.order_by('pk').values())
        data = self._tractor_post(body)
        self.assertEqual(list(EquipmentAssignment.objects.order_by('pk').values()), before)
        self.assertEqual(data['summary']['conflict_count'], 0)
        self.assertEqual(data['plan']['truck_moves'], self._tractor_picker()['plan']['truck_moves'])
        trucks = self.create_draft()
        self.assertFalse(trucks.slots.filter(employee=self.driver).exists())
        other, _ = self.create_employee_with_access(
            'Другой Водитель', self.driver_role, phone='+79000000011', access_code='210002',
            position='Водитель самосвала', rotation='График №12/1 Бригада 1',
        )
        trucks.slots.filter(equipment=self.truck_2, shift_type='day').update(employee=other)
        self._tractor_post(dict(plan_id=trucks.pk, expected_version=trucks.version), publish=True, status=400)
        publish = dict(plan_id=body['plan_id'], expected_version=data['plan']['version'])
        self._tractor_post(publish, publish=True, status=409)
        self.assertEqual(list(EquipmentAssignment.objects.order_by('pk').values()), before)
        result = self._tractor_post(dict(publish, truck_moves=data['plan']['truck_moves']['token']), publish=True)
        self.assertIsNone(result['plan']['truck_moves'])
        live = EquipmentAssignment.objects.get(employee=self.driver, ended_at__isnull=True)
        self.assertEqual((live.equipment_id, live.shift_type), (body['equipment_id'], 'night'))
        previous = EquipmentAssignment.objects.get(employee=self.driver, equipment=self.truck_1,
                                                   status=AssignmentStatus.ACCEPTED, ended_at=live.accepted_at)
        self.assertEqual(previous.ended_at, live.accepted_at)
        self.assertFalse(EquipmentAssignment.objects.filter(employee=other).exists())
        self.assertTrue(self.create_draft().slots.filter(employee=other, equipment=self.truck_2, shift_type='day').exists())
        self.assertEqual(CrewPlanSlot.objects.filter(plan__status='published', employee=self.driver).count(), 1)

    def test_tractor_move_cancel_restores_truck_draft_and_never_touches_live_assignments(self):
        body = self._tractor_move()
        before = list(EquipmentAssignment.objects.order_by('pk').values())
        self._tractor_post(dict(body, truck_move='stale'), status=409)
        self.assertTrue(self.create_draft().slots.filter(employee=self.driver).exists())
        data = self._tractor_post(body)
        body.pop('truck_move')
        result = self._tractor_post(dict(body, employee_id=None, expected_version=data['plan']['version']))
        self.assertIsNone(result['plan']['truck_moves'])
        self.assertTrue(self.create_draft().slots.filter(employee=self.driver, shift_type='night').exists())
        self.assertEqual(list(EquipmentAssignment.objects.order_by('pk').values()), before)

    def test_tractor_move_from_unpublished_truck_seat_has_no_live_side_effect(self):
        body = self._tractor_move(draft_only=True)
        data = self._tractor_post(body)
        self.assertFalse(self.create_draft().slots.filter(employee=self.driver).exists())
        self.assertFalse(EquipmentAssignment.objects.exists())
        self._tractor_post(dict(plan_id=body['plan_id'], expected_version=data['plan']['version'],
                                truck_moves=data['plan']['truck_moves']['token']), publish=True)
        self.assertEqual(EquipmentAssignment.objects.get().equipment_id, body['equipment_id'])
        self.assertFalse(CrewPlan.objects.filter(role=self.driver_role, status='published').exists())

    def test_tractor_move_keeps_open_shift_and_changes_next_assignment_only_after_publication(self):
        from .services import get_field_assignment

        body = self._tractor_move()
        shift = EmployeeShift.objects.create(
            employee=self.driver, equipment=self.truck_1, shift_type='night', opened_at=timezone.now(),
            opened_by=self.driver,
        )
        attached = EquipmentAssignment.objects.create(
            employee=self.driver, equipment=self.truck_1, role=self.driver_role, shift_type='night',
            shift=shift, status=AssignmentStatus.ACCEPTED, assigned_by=self.deputy,
        )
        before = EmployeeShift.objects.values().get(pk=shift.pk), EquipmentAssignment.objects.values().get(pk=attached.pk)
        data = self._tractor_post(body)
        self.assertEqual(get_field_assignment(self.driver, 'driver').equipment_id, self.truck_1.pk)
        self._tractor_post(dict(plan_id=body['plan_id'], expected_version=data['plan']['version'],
                                truck_moves=data['plan']['truck_moves']['token']), publish=True)
        current = get_field_assignment(self.driver, 'driver')
        self.assertEqual((current.equipment_id, current.shift_type), (body['equipment_id'], 'night'))
        self.assertEqual(before, (EmployeeShift.objects.values().get(pk=shift.pk),
                                  EquipmentAssignment.objects.values().get(pk=attached.pk)))

    def test_tractor_move_rechecks_role_and_source_draft_at_confirmation(self):
        body = self._tractor_move()
        self._tractor_post(dict(body, position='secondary'), status=400)
        self._tractor_post(dict(body, factual=True), status=400)
        trucks = self.create_draft()
        trucks.version += 1
        trucks.save(update_fields=['version'])
        self._tractor_post(body, status=409)
        self.assertTrue(trucks.slots.filter(employee=self.driver).exists())

    def test_tractor_move_rechecks_extension_at_confirmation_and_publication(self):
        people = self.create_watch_roster()
        person = people['Продление']
        set_active_equipment_assignment(employee=person, role=self.driver_role, equipment=self.truck_2,
                                        shift_type='night', assigned_by=self.deputy)
        trucks = self.create_draft()
        tractor = self._add_tractor()
        call_command('prepare_deputy_fleet', tractor_only=True)
        data = self._tractor_picker()
        token = next(p['truck_move'] for p in data['booked_drivers'] if p['id'] == person.pk)
        body = dict(plan_id=data['plan']['id'], expected_version=data['plan']['version'], equipment_id=tractor.pk,
                    shift_type='night', employee_id=person.pk, truck_move=token)
        extension = WatchExtensionCase.objects.filter(response__employee=person)
        extension.update(decision_status='rejected')
        self.assertFalse(any(p['id'] == person.pk for p in self._tractor_picker()['booked_drivers']))
        self._tractor_post(body, status=400)
        self.assertTrue(trucks.slots.filter(employee=person).exists())
        extension.update(decision_status='approved')
        data = self._tractor_post(body)
        extension.update(decision_status='rejected')
        self._tractor_post(dict(plan_id=body['plan_id'], expected_version=data['plan']['version'],
                                truck_moves=data['plan']['truck_moves']['token']), publish=True, status=400)
        self.assertEqual(get_active_equipment_assignment(person, 'driver').equipment_id, self.truck_2.pk)

    def test_tractor_publication_failure_rolls_back_both_categories(self):
        body = self._tractor_move()
        data = self._tractor_post(body)
        before = list(EquipmentAssignment.objects.order_by('pk').values())
        plans = list(CrewPlan.objects.order_by('pk').values())
        # A late directory change fails tractor validation after the truck revision was prepared.
        Equipment.objects.filter(pk=body['equipment_id']).update(is_active=False)
        self._tractor_post(dict(plan_id=body['plan_id'], expected_version=data['plan']['version'],
                                truck_moves=data['plan']['truck_moves']['token']), publish=True, status=409)
        self.assertEqual(list(EquipmentAssignment.objects.order_by('pk').values()), before)
        self.assertEqual(list(CrewPlan.objects.order_by('pk').values()), plans)
        self.assertTrue(CrewPlanSlot.objects.filter(plan_id=body['plan_id'], employee=self.driver).exists())

    def test_tractor_move_preserves_other_bindings_and_works_before_truck_tab_was_opened(self):
        other, _ = self.create_employee_with_access(
            'Другой Водитель', self.driver_role, phone='+79000000592', access_code='210592',
            position='Водитель самосвала',
        )
        other_binding, _ = set_active_equipment_assignment(
            employee=other, role=self.driver_role, equipment=self.truck_2, shift_type='day', assigned_by=self.deputy,
        )
        before = EquipmentAssignment.objects.values().get(pk=other_binding.pk)
        tractor = self._add_tractor()
        call_command('prepare_deputy_fleet', tractor_only=True)
        data = self._tractor_picker()
        self.assertFalse(CrewPlan.objects.filter(role=self.driver_role).exists())
        person = next(p for p in data['booked_drivers'] if p['id'] == self.driver.pk)
        data = self._tractor_post(dict(plan_id=data['plan']['id'], expected_version=data['plan']['version'],
                                       equipment_id=tractor.pk, shift_type='night', employee_id=self.driver.pk,
                                       truck_move=person['truck_move']))
        self._tractor_post(dict(plan_id=data['plan']['id'], expected_version=data['plan']['version'],
                                truck_moves=data['plan']['truck_moves']['token']), publish=True)
        self.assertEqual(before, EquipmentAssignment.objects.values().get(pk=other_binding.pk))

    def test_retyped_haul_driver_is_a_regular_tractor_driver_and_keeps_profile_on_save(self):
        trucks, plan = self._retype_assigned_truck()
        self.driver.personnel_position = PersonnelPosition.objects.get(code='position_001')
        self.driver.base_specialization = ProductionSpecialization.objects.get(code='haul_truck_driver')
        self.driver.save(update_fields=['personnel_position', 'base_specialization'])
        before = list(EquipmentAssignment.objects.order_by('pk').values())
        old_slots = list(trucks.slots.order_by('pk').values())
        for sync in (False, True):
            if sync:
                self.create_draft()
            data = self._tractor_picker()
            candidate = next(p for p in data['employees'] if p['id'] == self.driver.pk)
            self.assertEqual(set(candidate['eligible_positions']), {'primary', 'secondary'})
            self.assertNotIn(self.driver.pk, {p['id'] for p in data['factual_candidates']})
        body = dict(plan_id=plan.pk, expected_version=plan.version, equipment_id=self.truck_1.pk,
                    shift_type='day', employee_id=self.driver.pk)
        response = self.client.post(reverse('deputy_mining_manager_slot'), body, content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()['payload']
        self.assertEqual(data['summary']['conflict_count'], 0)
        slot = data['rows'][0]['slots'][0]
        self.assertEqual(slot['employee']['id'], self.driver.pk)
        self.assertFalse(slot['reported_name'])
        self.assertIsNone(slot['specialization_review'])
        self.assertEqual(list(trucks.slots.order_by('pk').values()), old_slots)
        self.assertEqual(list(EquipmentAssignment.objects.order_by('pk').values()), before)
        self.driver.refresh_from_db()
        self.assertEqual(self.driver.base_specialization.code, 'haul_truck_driver')

    def test_existing_factual_haul_driver_on_tractor_has_no_warning_and_is_not_rewritten(self):
        _, plan = self._retype_assigned_truck()
        self.driver.personnel_position = PersonnelPosition.objects.get(code='position_001')
        self.driver.base_specialization = ProductionSpecialization.objects.get(code='haul_truck_driver')
        self.driver.save(update_fields=['personnel_position', 'base_specialization'])
        plan.slots.filter(equipment=self.truck_1, shift_type='day').update(reported_employee=self.driver)
        before = list(plan.slots.order_by('pk').values())
        data = self._tractor_picker()
        slot = data['rows'][0]['slots'][0]
        self.assertEqual(slot['reported_name'], self.driver.full_name)
        self.assertFalse(slot['specialization_review']['warning'])
        self.assertTrue(slot['specialization_review']['can_assign'])
        self.assertEqual(slot['specialization_review']['required'], self.driver.base_specialization.name)
        self.assertNotIn(self.driver.pk, {p['id'] for p in data['employees'] + data['factual_candidates']})
        self.assertEqual(list(plan.slots.order_by('pk').values()), before)
        _, plan = self.autosave_slot(plan, equipment=self.truck_1, shift_type='day', employee=self.driver)
        confirmed = plan.slots.get(equipment=self.truck_1, shift_type='day')
        self.assertEqual(confirmed.employee_id, self.driver.pk)
        self.assertIsNone(confirmed.reported_employee_id)

    def test_existing_legacy_tractor_profile_remains_valid_but_is_not_offered(self):
        self._add_tractor()
        legacy = ProductionSpecialization.objects.create(code='cargo_tractor_driver', name='Водитель тягача')
        cargo = PersonnelPosition.objects.get(code='position_003')
        cargo.allowed_specializations.add(legacy)
        person = Employee.objects.create(full_name='Старый Водитель', status=Employee.Status.ACTIVE,
                                         rotation=self.driver.rotation, base_specialization=legacy)
        undecided = Employee.objects.create(full_name='Грузовой Водитель', status=Employee.Status.ACTIVE,
                                            rotation=self.driver.rotation, personnel_position=cargo)
        call_command('prepare_deputy_fleet', tractor_only=True)
        data = self._tractor_picker()
        self.assertIn(person.pk, {p['id'] for p in data['employees']})
        item = next(p for p in data['factual_candidates'] if p['id'] == undecided.pk)
        self.assertNotIn(legacy.pk, {choice['id'] for choice in item['specialization_choices']})

    def test_retyped_truck_does_not_release_driver_of_another_vehicle_with_same_number(self):
        self.truck_1.garage_number = '53'
        self.truck_1.save(update_fields=['garage_number'])
        self.publish(self.create_draft())
        tractor = self._add_tractor()
        call_command('prepare_deputy_fleet', tractor_only=True)
        data = self._tractor_picker()
        self.assertNotIn(self.driver.pk, {p['id'] for p in data['employees'] + data['factual_candidates']})
        body = dict(plan_id=data['plan']['id'], expected_version=data['plan']['version'], equipment_id=tractor.pk,
                    shift_type='day', employee_id=self.driver.pk, factual=True)
        response = self.client.post(reverse('deputy_mining_manager_slot'), body, content_type='application/json')
        self.assertEqual(response.status_code, 400)
        # A regular driver is checked against the live assignment before draft duplicates.
        self.assertEqual(response.json()['code'], 'assignment_conflict')
        target = CrewPlanSlot.objects.get(plan_id=body['plan_id'], equipment=tractor, shift_type='day')
        self.assertIsNone(target.employee_id)
        self.assertIsNone(target.reported_employee_id)
        self.assertTrue(EquipmentAssignment.objects.filter(
            employee=self.driver, equipment=self.truck_1, ended_at__isnull=True,
        ).exists())

    def test_retyped_truck_releases_old_factual_seat_but_preserves_a_real_reservation(self):
        trucks, plan = self._retype_assigned_truck()
        person, _ = self.create_employee_with_access(
            'Водитель из фактической расстановки', self.driver_role, phone='+79000000531', access_code='210531',
        )
        trucks.slots.filter(equipment=self.truck_1, shift_type='night').update(reported_employee=person)
        self.assertIn(person.pk, {p['id'] for p in self._tractor_picker()['employees']})
        draft = self.create_draft()
        draft.slots.filter(equipment=self.truck_2, shift_type='night').update(secondary_employee=person)
        data = self._tractor_picker()
        self.assertNotIn(person.pk, {p['id'] for p in data['employees'] + data['factual_candidates']})
        body = dict(plan_id=plan.pk, expected_version=plan.version, equipment_id=self.truck_1.pk,
                    shift_type='night', employee_id=person.pk, factual=True)
        response = self.client.post(reverse('deputy_mining_manager_slot'), body, content_type='application/json')
        self.assertEqual(response.json()['code'], 'duplicate_employee')

    def test_legacy_driver_role_only_does_not_make_office_staff_eligible_for_tractors(self):
        self._add_tractor()
        call_command('prepare_deputy_fleet', tractor_only=True)
        driver, _ = self.create_employee_with_access(
            'Водитель без профиля', self.driver_role, phone='+79000000532', access_code='210532',
            position='Водитель самосвала',
        )
        clerk, _ = self.create_employee_with_access(
            'Табельщик с прежним доступом', self.driver_role, phone='+79000000533', access_code='210533',
            position='Табельщик',
        )
        data = self._tractor_picker()
        self.assertIn(driver.pk, {p['id'] for p in data['employees']})
        self.assertNotIn(clerk.pk, {p['id'] for p in data['employees'] + data['factual_candidates']})
        people = self.client.get(reverse('deputy_placement_people')).json()['people']
        self.assertIn('crew_tractor', next(p for p in people if p['id'] == driver.pk)['roles'])
        self.assertNotIn('crew_tractor', next(p for p in people if p['id'] == clerk.pk)['roles'])
        plan = CrewPlan.objects.get(pk=data['plan']['id'])
        self.autosave_slot(plan, equipment=Equipment.objects.get(garage_number='53'), shift_type='day', employee=driver)

    def test_retyped_truck_cannot_displace_another_active_driver_on_publication(self):
        _, plan = self._retype_assigned_truck()
        other = Employee.objects.create(
            full_name='Другой водитель', status=Employee.Status.ACTIVE, rotation='График №12/1 Бригада 1',
            base_specialization=ProductionSpecialization.objects.get(code='haul_truck_driver'),
        )
        _, plan = self.autosave_slot(plan, equipment=self.truck_1, shift_type='day', employee=other)
        before = list(EquipmentAssignment.objects.order_by('pk').values())
        response = self.client.post(reverse('deputy_mining_manager_publish'),
                                    dict(plan_id=plan.pk, expected_version=plan.version), content_type='application/json')
        self.assertEqual(response.json()['code'], 'assignment_conflict')
        self.assertEqual(list(EquipmentAssignment.objects.order_by('pk').values()), before)
        plan.refresh_from_db()
        self.assertEqual(plan.status, CrewPlanStatus.DRAFT)

    def test_tractor_export_keeps_both_shifts_and_distinguishes_same_number_truck(self):
        from .crew_excel_import import read_crew_excel

        tractor = self._add_tractor()
        Equipment.objects.create(equipment_type=self.truck_type, garage_number='53')
        call_command('prepare_deputy_fleet', tractor_only=True)
        plan, _ = get_or_create_crew_draft(role='crew_tractor', actor=self.deputy)
        spec = ProductionSpecialization.objects.get(code='haul_truck_driver')
        for shift, name in [('day', 'Дневной Иван Иванович'), ('night', 'Ночной Иван Иванович')]:
            driver = Employee.objects.create(full_name=name, status=Employee.Status.ACTIVE, base_specialization=spec)
            plan.slots.filter(equipment=tractor, shift_type=shift).update(employee=driver)
        url = reverse('deputy_mining_manager_export', args=[plan.pk])
        image = self.client.get(url, {'format': 'image'}).json()['rows']
        self.assertEqual([(r['type'], r['day'], r['night']) for r in image if r['number'] == '53'], [
            ('Тягач', 'Дневной И.И.', 'Ночной И.И.'), ('Самосвал', '', ''),
        ])
        grouped, _ = read_crew_excel(self.client.get(url).content, allow_export=True)
        self.assertEqual([(r.number, r.shift, r.value) for r in grouped['crew_tractor']], [
            ('53', 'day', 'Дневной И.И.'), ('53', 'night', 'Ночной И.И.'),
        ])

    def test_auxiliary_fleet_tabs_and_publication(self):
        from .crew_categories import AUXILIARY_CATEGORIES

        self._add_tractor()
        call_command('prepare_deputy_fleet')
        call_command('prepare_deputy_fleet')
        for code, category in AUXILIARY_CATEGORIES.items():
            with self.subTest(category=code):
                response = self.client.get(reverse('deputy_mining_manager_placement'), {'role': code})
                payload = response.context['planning_payload']
                self.assertEqual(len(payload['categories']), 11)
                self.assertEqual(len(payload['rows']), 1 if code == 'crew_tractor' else len(category.numbers))
                self.assertTrue(all(len(row['slots']) == 2 for row in payload['rows']))
                self.assertTrue(payload['role']['supports_secondary'])
                self.assertEqual(payload['role']['secondary_kind'], 'trainee')
                self.assertEqual(payload['secondary_employee_label'], 'Стажёр')
                self.assertNotIn(self.driver.id, {e['id'] for e in payload['employees']})
        self.driver.base_specialization = ProductionSpecialization.objects.get(code='bulldozer_operator')
        self.driver.save(update_fields=['base_specialization'])
        self.original_assignment.ended_at = timezone.now()
        self.original_assignment.save(update_fields=['ended_at'])
        rows = [['Колесник', 1, None, self.driver.full_name], ['Бульдозер', 1, 'Снять', None]]
        self.assertContains(self.upload_crew_excel(rows), 'Расстановка опубликована')
        plan = CrewPlan.objects.get(role__code='crew_wheel_dozer', status=CrewPlanStatus.PUBLISHED)
        slot = plan.slots.get(employee=self.driver)
        self.assertEqual(slot.shift_type, WorkShiftType.SHIFT_2)
        self.assertEqual(slot.equipment.equipment_type.name, 'Колёсный бульдозер')
        report = self.client.get(reverse('deputy_mining_manager_placement'), {'role': plan.role.code, 'plan': plan.id})
        self.assertFalse(report.context['planning_payload']['plan']['editable'])
        trucks = self.client.get(reverse('deputy_mining_manager_placement')).context['planning_payload']
        self.assertFalse(any(row['equipment']['label'].startswith('53') for row in trucks['rows']))

    def test_people_search_before_visiting_category_and_after_draft_change(self):
        url = reverse('deputy_placement_people')
        self.assertEqual(Client().get(url).status_code, 403)
        self.authenticate(self.client, self.driver_access)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.authenticate(self.client, self.deputy_access)
        second, _ = self.create_employee_with_access(
            self.driver.full_name, self.driver_role, phone='+79000000401', access_code='210401',
            personnel_number='Т-402',
        )
        def people():
            response = self.client.get(url)
            self.assertIn('no-store', response['Cache-Control'])
            return {p['id']: p for p in response.json()['people']}

        entries = people()
        self.assertFalse(CrewPlan.objects.exists())
        self.assertEqual(entries[self.driver.pk]['places'], [
            dict(role='driver', equipment=self.truck_1.pk, number='Т-01', shift='day', position='primary'),
        ])
        self.assertEqual(entries[second.pk]['places'], [])
        self.assertEqual(entries[second.pk]['roles'], ['driver'])
        self.assertNotIn(self.deputy.pk, entries)
        plan = self.create_draft()
        plan.slots.filter(employee=self.driver).update(employee=None)
        plan.slots.filter(equipment=self.truck_2, shift_type='night').update(
            reported_employee=second, secondary_employee=self.driver,
        )
        entries = people()
        for person, position in [(second, 'primary'), (self.driver, 'secondary')]:
            self.assertEqual(entries[person.pk]['places'], [
                dict(role='driver', equipment=self.truck_2.pk, number='Т-02', shift='night', position=position),
            ])

    def set_watch_shift(self, employee, *, effective_on, shift_type):
        day = production_work_date()
        composition, _ = WatchComposition.objects.get_or_create(
            code='watch-shift-review', defaults={'name': 'Проверка смены на вахте'},
        )
        models.QuerySet.update(Employee.objects.filter(pk=employee.pk), watch_composition=composition)
        watch, _ = WatchPeriod.objects.get_or_create(
            watch_composition=composition, starts_on=day, ends_on=day + timedelta(days=3),
            defaults={'name': 'Тестовая вахта'},
        )
        EmployeeWatchShiftChange.objects.create(
            employee=employee, watch_period=watch, effective_on=effective_on,
            changed_by_access=self.deputy_access, shift_type=shift_type,
        )

    def test_watch_shift_conflict_follows_assignment_until_publication(self):
        day = production_work_date()
        self.set_watch_shift(self.driver, effective_on=day, shift_type='night')
        url = reverse('deputy_mining_manager_placement')
        poll = {'watch_shift_changes': '1', 'role': self.excavator_role.code}

        def conflicts():
            response = self.client.get(url, poll)
            self.assertEqual(response.status_code, 200)
            return response.json()['conflicts']

        def assert_day_conflict(*, needs_publish):
            conflict, = conflicts()
            self.assertEqual(
                (conflict['employee_id'], conflict['role'], conflict['equipment'], conflict['shift'],
                 conflict['shift_type'], conflict['needs_publish']),
                (self.driver.pk, 'driver', self.truck_1.pk, 'day', 'night', needs_publish),
            )

        assert_day_conflict(needs_publish=False)
        self.assertFalse(CrewPlan.objects.exists())
        self.publish(self.create_draft())
        draft = self.create_draft()
        assert_day_conflict(needs_publish=False)
        self.assertEqual(self.client.get(url, {**poll, 'date': (day - timedelta(days=1)).isoformat()}).json()['conflicts'], [])
        draft.slots.filter(employee=self.driver).update(employee=None)
        draft.slots.filter(equipment=self.truck_1, shift_type='night').update(employee=self.driver)
        assert_day_conflict(needs_publish=True)
        self.publish(draft)
        self.assertEqual(conflicts(), [])

    def test_watch_shift_for_unassigned_employee_needs_no_deputy_action(self):
        day = production_work_date()
        self.set_watch_shift(self.driver, effective_on=day + timedelta(days=1), shift_type='night')
        worker, _ = self.create_employee_with_access(
            'Резервов Тестовый Водитель', self.driver_role, phone='+79000000423', access_code='210423',
            work_schedule=WorkSchedule.objects.get(code='schedule_12'), brigade_number=3, personnel_number='DUTY-423',
        )
        CrewOffEquipment.objects.create(
            work_date=day, employee=worker, status=OffEquipmentStatus.RESERVE, shift_type='night',
        )
        self.set_watch_shift(worker, effective_on=day, shift_type='day')
        response = self.client.get(reverse('deputy_mining_manager_placement'), {'watch_shift_changes': '1'})
        self.assertEqual(response.json()['conflicts'], [])
        changes = {row['employee_id']: row for row in response.json()['rows']}
        self.assertTrue(changes[self.driver.pk]['pending'])
        self.assertEqual(changes[worker.pk]['shift_label'], 'День')
        overview = self.client.get(reverse('deputy_off_equipment'), {'q': worker.personnel_number})
        row, = [item for item in overview.context['rows'] if item['employee'].pk == worker.pk]
        # The timetable and the old record keep their own shift. Standby has no shift.
        self.assertEqual(row['shift'], '')
        self.assertEqual(row['shift_label'], '')
        self.assertEqual(row['entry'].shift_type, 'night')

    def test_people_search_finds_off_equipment_without_changing_assignability(self):
        day = production_work_date()
        position = PersonnelPosition.objects.create(
            name='Машинист специальной техники', code='qa_search_off_equipment', requires_equipment=True,
        )
        review, suspended, other_brigade = [
            Employee.objects.create(
                full_name=name, personnel_position=position, brigade_number=brigade,
                work_schedule=WorkSchedule.objects.get(code='schedule_12'),
                status=Employee.Status.ACTIVE,
            ) for name, brigade in [
                ('Мальков Иван Петрович', 3), ('Мальков Пётр Иванович', 3), ('Мальков Олег Игоревич', 1),
            ]
        ]
        CrewOffEquipment.objects.create(
            work_date=day, employee=suspended, status=OffEquipmentStatus.SUSPENDED,
        )
        url = reverse('deputy_placement_people')
        entries = {row['id']: row for row in self.client.get(url).json()['people']}
        for worker, label in [
            (review, 'Требует уточнения'), (suspended, 'Отстранён от управления техникой'),
        ]:
            self.assertEqual(entries[worker.pk]['off_equipment'], label)
            self.assertEqual(entries[worker.pk]['places'], [])
            self.assertEqual(entries[worker.pk]['roles'], [])
            page = self.client.get(reverse('deputy_off_equipment'), {'q': worker.full_name})
            self.assertContains(page, f'id="duty-employee-{worker.pk}"')
            spelling = worker.full_name.lower().replace('ё', 'е')
            self.assertContains(self.client.get(reverse('deputy_off_equipment'), {'q': spelling}),
                                f'id="duty-employee-{worker.pk}"')
        self.assertNotIn(other_brigade.pk, entries)
        history = self.client.get(url, {'date': (day - timedelta(days=1)).isoformat()}).json()
        self.assertNotIn(review.pk, {row['id'] for row in history['people']})
        self.assertFalse(CrewPlan.objects.exists())

    def test_reported_primary_visible_in_publication_without_operational_assignment(self):
        call_command('prepare_deputy_fleet')
        # The worker must be released from the current truck before joining a roller crew.
        self.original_assignment.ended_at = timezone.now()
        self.original_assignment.save(update_fields=['ended_at'])
        before = list(EmployeeAccess.objects.values_list('id', 'role_id', 'is_active'))
        book = self.crew_excel_bytes([['Каток', '', self.driver.full_name, None]])
        self.assertContains(self.upload_crew_excel(book), 'специализация', status_code=400)
        request = {
            'work_date': production_work_date().isoformat(), 'factual': '1',
            'workbook': SimpleUploadedFile('Расстановка.xlsx', book),
        }
        self.assertContains(self.client.post(reverse('deputy_mining_manager_import'), request), 'Расстановка опубликована')
        plan = CrewPlan.objects.get(role__code='crew_roller', status=CrewPlanStatus.PUBLISHED)
        slot = plan.slots.get(shift_type=WorkShiftType.SHIFT_1)
        self.assertEqual(slot.reported_employee, self.driver)
        self.assertIsNone(slot.employee_id)
        self.assertFalse(EquipmentAssignment.objects.filter(role=plan.role).exists())
        self.assertEqual(before, list(EmployeeAccess.objects.values_list('id', 'role_id', 'is_active')))
        for params in [{'role': plan.role.code, 'plan': plan.pk}, {'role': plan.role.code}]:
            page = self.client.get(reverse('deputy_mining_manager_placement'), params)
            payload = page.context['planning_payload']
            self.assertEqual(payload['rows'][0]['slots'][0]['reported_name'], self.driver.full_name)
            review = payload['rows'][0]['slots'][0]['specialization_review']
            self.assertEqual(review['employee_id'], self.driver.pk)
            self.assertEqual(review['position'], self.driver.position)
            self.assertEqual(review['required'], ProductionSpecialization.objects.get(code='roller_operator').name)
            self.assertEqual(review['issue'], 'Не соответствует производственной специализации')
            self.assertFalse(review['can_assign'])
            self.assertTrue(review['warning'])
            self.assertEqual(payload['summary']['assigned_count'], 1)
        clear = self.upload_crew_excel([['Каток', '', 'Снять', None]])
        self.assertContains(clear, 'Расстановка опубликована')
        self.assertFalse(CrewPlan.objects.filter(role=plan.role, status=CrewPlanStatus.PUBLISHED, slots__reported_employee=self.driver).exists())

    def test_other_category_reserves_all_seats_in_draft_and_current_publication(self):
        call_command('prepare_deputy_fleet')
        spare, _ = self.create_employee_with_access('Тестовый Свободный Водитель', self.driver_role,
                                                     phone='+79000000087', access_code='219987')
        truck_plan = self.create_draft()
        roller, _ = get_or_create_crew_draft(role='crew_roller')
        slot = roller.slots.filter(shift_type=WorkShiftType.SHIFT_2).get()
        url = reverse('deputy_mining_manager_slot')
        body = dict(plan_id=truck_plan.pk, expected_version=truck_plan.version, equipment_id=self.truck_2.pk,
                    shift_type=WorkShiftType.SHIFT_1, employee_id=spare.pk)
        for status in (CrewPlanStatus.DRAFT, CrewPlanStatus.PUBLISHED):
            roller.status = status
            roller.save(update_fields=['status'])
            for field in ('employee', 'secondary_employee', 'reported_employee'):
                with self.subTest(field=field, status=status):
                    setattr(slot, field, spare)
                    slot.save(update_fields=[field])
                    response = self.client.post(url, body, content_type='application/json')
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(response.json()['code'], 'duplicate_employee')
                    for detail in ('Каток', 'вторая смена', spare.full_name):
                        self.assertIn(detail, response.json()['error'])
                    plan = self.client.get(reverse('deputy_mining_manager_placement')).context['planning_payload']
                    self.assertNotIn(spare.pk, [p['id'] for p in plan['employees']])
                    setattr(slot, field, None)
                    slot.save(update_fields=[field])
        slot.reported_employee = spare
        slot.save(update_fields=['reported_employee'])
        roller.status = CrewPlanStatus.SUPERSEDED
        roller.save(update_fields=['status'])
        self.assertEqual(self.client.post(url, body, content_type='application/json').status_code, 200)

    def test_factual_excel_duplicates_between_tabs_roll_back_the_whole_workbook(self):
        call_command('prepare_deputy_fleet')
        person = Employee.objects.create(full_name='Проверочный Рабочий Участка', status=Employee.Status.ACTIVE,
                                         work_schedule=WorkSchedule.objects.get(code='schedule_12'), brigade_number=3)
        rows = [['Вахтовый автобус', '103', person.full_name, None], ['Каток', '', person.full_name, None]]
        response = self.client.post(reverse('deputy_mining_manager_import'), {
            'work_date': production_work_date().isoformat(), 'factual': '1',
            'workbook': SimpleUploadedFile('Расстановка.xlsx', self.crew_excel_bytes(rows)),
        })
        self.assertContains(response, person.full_name, status_code=400)
        self.assertContains(response, 'уже в экипаже', status_code=400)
        self.assertFalse(CrewPlan.objects.filter(status=CrewPlanStatus.PUBLISHED).exists())
        self.assertFalse(CrewPlanSlot.objects.filter(reported_employee=person).exists())

    def test_excel_can_release_previous_factual_place_later_in_same_workbook(self):
        call_command('prepare_deputy_fleet')
        person = Employee.objects.create(full_name='Переводимый Рабочий Участка', status=Employee.Status.ACTIVE,
                                         work_schedule=WorkSchedule.objects.get(code='schedule_12'), brigade_number=3)

        def publish(rows):
            response = self.client.post(reverse('deputy_mining_manager_import'), {
                'work_date': production_work_date().isoformat(), 'factual': '1',
                'workbook': SimpleUploadedFile('Перенос.xlsx', self.crew_excel_bytes(rows)),
            })
            self.assertContains(response, 'Расстановка опубликована')

        publish([['Каток', '', person.full_name, None]])
        publish([['Вахтовый автобус', '103', person.full_name, None], ['Каток', '', 'Снять', None]])
        current = CrewPlanSlot.objects.filter(plan__status=CrewPlanStatus.PUBLISHED, reported_employee=person)
        self.assertEqual(list(current.values_list('plan__role__code', flat=True)), ['crew_bus'])

    def test_existing_double_booking_visible_and_single_plan_publication_rejected(self):
        call_command('prepare_deputy_fleet')
        plan, _ = get_or_create_crew_draft(role='crew_roller')
        slot = plan.slots.get(shift_type=WorkShiftType.SHIFT_1)
        slot.reported_employee = self.driver
        slot.save(update_fields=['reported_employee'])
        payload = self.client.get(reverse('deputy_mining_manager_placement'), {'role': 'crew_roller'}).context['planning_payload']
        self.assertEqual(payload['summary']['conflict_count'], 1)
        self.assertIn(self.truck_1.garage_number, payload['rows'][0]['slots'][0]['issue'])
        response = self.client.post(reverse('deputy_mining_manager_publish'),
                                    {'plan_id':plan.pk, 'expected_version':plan.version}, content_type='application/json')
        self.assertEqual(response.status_code, 400)
        self.assertIn(self.truck_1.garage_number, response.json()['error'])
        plan.refresh_from_db()
        self.assertEqual(plan.status, CrewPlanStatus.DRAFT)

    def test_manual_factual_placement_publishes_with_nonblocking_specialization_warning(self):
        person, _ = self.create_employee_with_access(
            'Машинист из фактической смены', self.excavator_role,
            phone='+79000000091', access_code='219991', rotation='График №12/1 Бригада 1',
        )
        placement_url = reverse('deputy_mining_manager_placement')
        response = self.client.get(placement_url)
        data = response.context['planning_payload']
        self.assertIn(person.pk, {item['id'] for item in data['factual_candidates']})
        self.assertNotIn(person.pk, {item['id'] for item in data['employees']})
        slot_url = reverse('deputy_mining_manager_slot')
        body = {
            'plan_id': data['plan']['id'], 'expected_version': data['plan']['version'],
            'equipment_id': self.truck_2.pk, 'shift_type': WorkShiftType.SHIFT_2,
            'employee_id': person.pk,
        }
        response = self.client.post(slot_url, body, content_type='application/json')
        self.assertEqual(response.json()['code'], 'invalid_work_category')

        response = self.client.post(slot_url, {**body, 'factual': True}, content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()['payload']
        slots = [slot for row in data['rows'] for slot in row['slots']]
        flagged = next(slot for slot in slots if slot.get('reported_name') == person.full_name)
        self.assertTrue(flagged['specialization_review']['warning'])
        self.assertEqual(data['summary']['conflict_count'], 0)

        response = self.client.post(
            reverse('deputy_mining_manager_publish'),
            {'plan_id': body['plan_id'], 'expected_version': data['plan']['version']},
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(CrewPlanSlot.objects.filter(
            plan__status=CrewPlanStatus.PUBLISHED, reported_employee=person, equipment=self.truck_2,
        ).exists())
        self.assertFalse(EquipmentAssignment.objects.filter(employee=person, role=self.driver_role).exists())

    def test_truck_driver_report_can_become_a_work_assignment_after_approved_transfer(self):
        from .deputy_views import build_crew_plan_payload
        from users.work_profiles import approve_temporary_work_transfer

        base = ProductionSpecialization.objects.get(code='cargo_kdm_driver')
        target = ProductionSpecialization.objects.get(code='haul_truck_driver')
        target.access_role = self.driver_role
        target.save(update_fields=['access_role'])
        person = Employee.objects.create(
            full_name='Тестовый водитель грузового автомобиля',
            personnel_position=PersonnelPosition.objects.get(name='Водитель автомобиля грузового'),
            status=Employee.Status.ACTIVE, base_specialization=base,
            work_schedule=WorkSchedule.objects.get(code='schedule_12'), brigade_number=3,
        )
        period = WatchPeriod.objects.create(
            name='Текущая вахта', starts_on=timezone.localdate(), ends_on=timezone.localdate(), is_active=True,
        )
        plan = self.create_draft()
        data = build_crew_plan_payload(plan, deputy=self.deputy)
        candidate = next(e for e in data['factual_candidates'] if e['id'] == person.pk)
        self.assertEqual(candidate['specialization_name'], base.name)
        self.assertEqual(candidate['specialization_issue'], 'Специализация отличается')
        self.assertEqual(candidate['specialization_choices'], [])
        self.assertTrue(data['temporary_transfer']['available'])
        body = {
            'plan_id': plan.pk, 'expected_version': plan.version, 'equipment_id': self.truck_2.pk,
            'shift_type': WorkShiftType.SHIFT_2, 'employee_id': person.pk,
        }
        slot_url = reverse('deputy_mining_manager_slot')
        recorded = self.client.post(slot_url, {**body, 'factual': True}, content_type='application/json')
        self.assertEqual(recorded.status_code, 200, recorded.content)
        self.assertFalse(TemporaryWorkTransfer.objects.filter(employee=person).exists())
        self.assertFalse(EquipmentAssignment.objects.filter(employee=person).exists())
        slot = plan.slots.get(equipment=self.truck_2, shift_type=WorkShiftType.SHIFT_2)
        self.assertIsNone(slot.employee_id)
        self.assertEqual(slot.reported_employee_id, person.pk)

        request = self.client.post(reverse('deputy_mining_manager_temporary_transfer_request'), {
            'plan_id': plan.pk, 'employee_id': person.pk, 'watch_period_id': period.pk,
            'target_specialization_id': target.pk, 'reason': 'Подмена',
        }, content_type='application/json')
        self.assertEqual(request.status_code, 200, request.content)
        body['expected_version'] = recorded.json()['payload']['plan']['version']
        pending = self.client.post(slot_url, body, content_type='application/json')
        self.assertEqual(pending.json()['code'], 'invalid_work_category')
        reviewer = Employee.objects.create(full_name='Сотрудник ОУП')
        approve_temporary_work_transfer(transfer=TemporaryWorkTransfer.objects.get(employee=person), reviewed_by=reviewer)
        plan.refresh_from_db()
        data = build_crew_plan_payload(plan, deputy=self.deputy)
        review = next(s['specialization_review'] for row in data['rows'] for s in row['slots']
                      if s.get('reported_name') == person.full_name)
        self.assertTrue(review['can_assign'])
        assigned = self.client.post(slot_url, body, content_type='application/json')
        self.assertEqual(assigned.status_code, 200, assigned.content)
        slot.refresh_from_db()
        self.assertIsNone(slot.reported_employee_id)
        self.assertEqual(slot.employee_id, person.pk)
        published = self.client.post(reverse('deputy_mining_manager_publish'), {
            'plan_id': plan.pk, 'expected_version': assigned.json()['payload']['plan']['version'],
        }, content_type='application/json')
        self.assertEqual(published.status_code, 200, published.content)
        self.assertTrue(EquipmentAssignment.objects.filter(
            employee=person, role=self.driver_role, equipment=self.truck_2, shift_type=WorkShiftType.SHIFT_2,
            ended_at__isnull=True,
        ).exists())
        person.refresh_from_db()
        self.assertEqual(person.base_specialization, base)

    def test_future_day_picker_only_offers_planned_assignments(self):
        from .deputy_views import build_crew_plan_payload

        person, _ = self.create_employee_with_access(
            'Тестовый машинист', self.excavator_role, phone='+79000000091', access_code='219991',
        )
        tomorrow, _ = get_or_create_crew_draft(
            role=self.driver_role, actor=self.deputy, work_date=production_work_date() + timedelta(days=1),
        )
        data = build_crew_plan_payload(tomorrow, deputy=self.deputy)
        self.assertTrue(data['plan']['editable'])
        self.assertIn(person.pk, {e['id'] for e in data['temporary_transfer']['candidates']})
        self.assertEqual(data['factual_candidates'], [])
        self.assertFalse(data['temporary_transfer']['available'])

    def test_deputy_uses_unique_specialization_without_a_saved_value(self):
        specialization = ProductionSpecialization.objects.get(code='haul_truck_driver')
        specialization.access_role = self.driver_role
        specialization.save(update_fields=['access_role'])
        position = PersonnelPosition.objects.get(default_specialization=specialization)
        person = Employee.objects.create(
            full_name='Водитель из фактической смены', personnel_position=position, status=Employee.Status.ACTIVE,
            work_schedule=WorkSchedule.objects.get(code='schedule_12'), brigade_number=3,
        )
        plan = self.create_draft()
        url = reverse('deputy_mining_manager_placement')
        payload = self.client.get(url).context['planning_payload']
        self.assertIn(person.pk, {item['id'] for item in payload['employees']})
        self.assertNotIn(person.pk, {item['id'] for item in payload['factual_candidates']})
        self.assertFalse(employee_has_effective_access_role(person, self.driver_role.code))

        slot = plan.slots.get(equipment=self.truck_2, shift_type=WorkShiftType.SHIFT_1)
        plan.slots.filter(pk=slot.pk).update(reported_employee=person)
        payload = self.client.get(url).context['planning_payload']
        review = next(slot['specialization_review'] for row in payload['rows'] for slot in row['slots']
                      if slot['reported_name'] == person.full_name)
        self.assertEqual(review['base'], '')
        self.assertEqual(review['current'], specialization.name)
        self.assertFalse(review['warning'])
        self.assertTrue(review['can_assign'])
        person.refresh_from_db()
        self.assertIsNone(person.base_specialization_id)

        response = self.client.post(reverse('deputy_mining_manager_slot'), {
            'plan_id': plan.pk, 'expected_version': payload['plan']['version'],
            'equipment_id': self.truck_2.pk, 'shift_type': WorkShiftType.SHIFT_1, 'employee_id': person.pk,
        }, content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        slot.refresh_from_db()
        self.assertEqual(slot.employee_id, person.pk)
        self.assertIsNone(slot.reported_employee_id)
        person.refresh_from_db()
        self.assertIsNone(person.base_specialization_id)
        published = self.client.post(reverse('deputy_mining_manager_publish'), {
            'plan_id': plan.pk, 'expected_version': response.json()['payload']['plan']['version'],
        }, content_type='application/json')
        self.assertEqual(published.status_code, 200, published.content)
        self.assertTrue(EquipmentAssignment.objects.filter(employee=person, equipment=self.truck_2).exists())
        person.refresh_from_db()
        self.assertEqual(person.base_specialization, specialization)
        self.assertTrue(employee_has_effective_access_role(person, 'driver'))
        self.assertEqual(person.accesses.get(role=self.driver_role).status, EmployeeAccess.Status.NOT_ACTIVATED)

    def test_confirmed_arrival_enters_daily_list_only_when_watch_is_active(self):
        from settlement.housing_preparation import activate_preparation
        _, board, _, _, outgoing, _ = self.housing_workspaces()
        person = Employee.objects.create(
            full_name='Подтверждённый Тестовый Водитель', status=Employee.Status.ACTIVE,
            personnel_position=PersonnelPosition.objects.get(name='Водитель автомобиля грузового'),
            work_schedule=WorkSchedule.objects.get(code='schedule_12'), brigade_number=1,
        )
        decision = self.client.post(reverse('deputy_arrival_decision', args=[board.pk]), {
            'employee': person.pk, 'decision': 'confirm', 'revision': board.revision,
        })
        self.assertEqual(decision.status_code, 200)
        url = reverse('deputy_off_equipment')
        self.assertNotContains(self.client.get(url), person.full_name)
        self.assertContains(self.client.get(url, {'q': person.full_name}), 'Вне списка суток')
        activate_preparation(board_id=board.pk, revision=board.revision + 1, access=outgoing)
        self.assertContains(self.client.get(url), person.full_name)
        self.assertNotContains(self.client.get(url, {'q': person.full_name}), 'Вне списка суток')

    def test_driver_with_multiple_specializations_is_searchable_before_choosing_machine(self):
        call_command('prepare_deputy_fleet')
        person = Employee.objects.create(
            full_name='Мирсанов Тестовый Водитель', personnel_number='QA-1240',
            personnel_position=PersonnelPosition.objects.get(name='Водитель автомобиля грузового'),
            work_schedule=WorkSchedule.objects.get(code='schedule_12'), brigade_number=3, status=Employee.Status.ACTIVE,
            hired_at=production_work_date(),
        )
        def result():
            return next(p for p in self.client.get(reverse('deputy_placement_people')).json()['people']
                        if p['id'] == person.pk)
        def duty():
            return self.client.get(reverse('deputy_off_equipment'), {'q': person.full_name})
        hit = result()
        self.assertEqual(hit['newcomer_group'], 'waiting')
        self.assertTrue(hit['needs_specialization'])
        self.assertEqual(hit['off_equipment'], '')
        self.assertEqual(hit['roles'], [])
        self.assertTrue({'crew_prm', 'crew_kdm'}.issubset(hit['choice_roles']))
        self.assertNotIn('driver', hit['choice_roles'])
        self.assertContains(duty(), f'#pick-{person.pk}"')
        self.assertFalse(CrewPlan.objects.exists())
        person.refresh_from_db()
        self.assertIsNone(person.base_specialization_id)
        CrewOffEquipment.objects.create(
            work_date=production_work_date(), employee=person, status=OffEquipmentStatus.SUSPENDED,
        )
        suspended = result()
        self.assertFalse(suspended['choice_roles'])
        self.assertIn('Отстранён', suspended['off_equipment'])
        self.assertEqual(suspended['newcomer_group'], 'other')
        self.assertTrue(suspended['assignment_blocked'])
        self.assertNotContains(duty(), f'#pick-{person.pk}"')

    def test_deputy_can_save_a_matching_specialization_with_the_assignment(self):
        role, _ = Role.objects.get_or_create(code='crew_kdm', defaults={'name': 'КДМ'})
        equipment_type, _ = EquipmentType.objects.get_or_create(name='КДМ')
        equipment = Equipment.objects.create(equipment_type=equipment_type, garage_number='055')
        position = PersonnelPosition.objects.get(name='Водитель автомобиля грузового')
        person = Employee.objects.create(
            full_name='Тестовый водитель грузового автомобиля', personnel_position=position, status=Employee.Status.ACTIVE,
            work_schedule=WorkSchedule.objects.get(code='schedule_12'), brigade_number=3,
        )
        correct = ProductionSpecialization.objects.get(code='cargo_kdm_driver')
        wrong = ProductionSpecialization.objects.get(code='cargo_prm_driver')
        page = self.client.get(reverse('deputy_mining_manager_placement'), {'role': role.code})
        payload = page.context['planning_payload']
        candidate = next(item for item in payload['factual_candidates'] if item['id'] == person.pk)
        self.assertEqual(candidate['specialization_choices'], [{
            'id': correct.pk, 'name': correct.name, 'positions': ['primary', 'secondary'],
        }])
        slot_url = reverse('deputy_mining_manager_slot')
        body = {
            'plan_id': payload['plan']['id'], 'expected_version': payload['plan']['version'],
            'equipment_id': equipment.pk, 'shift_type': WorkShiftType.SHIFT_1, 'employee_id': person.pk,
        }
        response = self.client.post(slot_url, {**body, 'specialization_id': wrong.pk}, content_type='application/json')
        self.assertEqual(response.json()['code'], 'specialization_choice_changed')
        person.refresh_from_db()
        self.assertIsNone(person.base_specialization_id)
        slot = CrewPlanSlot.objects.get(plan_id=body['plan_id'], equipment=equipment, shift_type=WorkShiftType.SHIFT_1)
        self.assertIsNone(slot.employee_id)

        response = self.client.post(slot_url, {**body, 'factual': True}, content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        slot.refresh_from_db()
        self.assertEqual(slot.reported_employee_id, person.pk)
        person.refresh_from_db()
        self.assertIsNone(person.base_specialization_id)

        body['expected_version'] = response.json()['payload']['plan']['version']
        response = self.client.post(slot_url, {**body, 'specialization_id': correct.pk}, content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        person.refresh_from_db()
        slot.refresh_from_db()
        self.assertEqual(person.base_specialization_id, correct.pk)
        self.assertEqual(slot.employee_id, person.pk)
        self.assertIsNone(slot.reported_employee_id)
        self.assertFalse(EmployeeAccess.objects.filter(employee=person).exists())
        self.assertFalse(EquipmentAssignment.objects.filter(employee=person).exists())

    def test_reported_truck_driver_has_no_operational_grant(self):
        person = Employee.objects.create(full_name='Тестовый водитель без специализации', status=Employee.Status.ACTIVE,
                                         work_schedule=WorkSchedule.objects.get(code='schedule_12'), brigade_number=3)
        response = self.client.post(reverse('deputy_mining_manager_import'), {
            'work_date': production_work_date().isoformat(), 'factual': '1',
            'workbook': SimpleUploadedFile('Расстановка.xlsx', self.crew_excel_bytes([
                ['Самосвал', self.truck_2.garage_number, person.full_name, None],
            ])),
        })
        self.assertContains(response, 'Расстановка опубликована')
        slot = CrewPlanSlot.objects.get(plan__status=CrewPlanStatus.PUBLISHED, reported_employee=person)
        self.assertEqual(slot.equipment, self.truck_2)
        self.assertIsNone(slot.employee_id)
        self.assertFalse(EquipmentAssignment.objects.filter(employee=person).exists())
        self.assertFalse(EmployeeAccess.objects.filter(employee=person).exists())

    def test_excel_shows_sheet_and_directory_spellings_without_assigning_a_similar_name(self):
        for misspelled in (
            'Иванов Сергей Павлович', 'Иванов Серегй Петрович', 'Ивнаов Сергей Петрович',
            'Иванов Серегй',
        ):
            with self.subTest(name=misspelled):
                response = self.upload_crew_excel([
                    ['Самосвал', self.truck_2.garage_number, misspelled, None],
                ])
                self.assertContains(response, f'В Excel — «{misspelled}»', status_code=422)
                self.assertContains(response, 'name="employee_C2_1"', status_code=422)
                self.assertContains(response, f'{self.driver.full_name} · таб. Т-001', status_code=422)
        self.assertFalse(CrewPlan.objects.filter(published_at__isnull=False).exists())
        self.original_assignment.refresh_from_db()
        self.assertIsNone(self.original_assignment.ended_at)

    def test_excel_namesakes_offer_only_own_watch_and_still_require_explicit_selection(self):
        name = 'Однофамилов Тестовый Кандидат'
        schedule = WorkSchedule.objects.get(code='schedule_12')
        own, _ = self.create_employee_with_access(name, self.driver_role, phone='+79000008331', access_code='qa831',
                                                  work_schedule=schedule, brigade_number=3, personnel_number='Q-331')
        foreign, _ = self.create_employee_with_access(name, self.driver_role, phone='+79000008332', access_code='qa832',
                                                      work_schedule=schedule, brigade_number=1, personnel_number='Q-332')
        rows = [['Самосвал', self.truck_2.garage_number, name, None]]
        for choices in ({}, {'employee_C2_1': str(foreign.pk)}):
            page = self.upload_crew_excel(rows, selections=choices)
            self.assertContains(page, own.personnel_number, status_code=422)
            self.assertNotContains(page, foreign.personnel_number, status_code=422)
            self.assertEqual([employee.pk for employee in page.context['employee_choices'][0]['options']], [own.pk])
            self.assertFalse(CrewPlan.objects.filter(status=CrewPlanStatus.PUBLISHED).exists())
        self.assertContains(self.upload_crew_excel(rows, selections={'employee_C2_1': str(own.pk)}),
                            'Расстановка опубликована')
        self.assertEqual(get_active_equipment_assignment(own, 'driver').equipment_id, self.truck_2.pk)

    def test_excel_employee_choice_is_explicit_and_carried_into_draft_confirmation(self):
        plan = self.create_draft()
        self.autosave_slot(plan, equipment=self.truck_2, shift_type=WorkShiftType.SHIFT_1, employee=self.driver)
        namesake, _ = self.create_employee_with_access(
            self.driver.full_name, self.driver_role, personnel_number='Т-009',
            phone='+79000000009', access_code='210009', position='Водитель самосвала',
        )
        workbook = self.crew_excel_bytes([
            ['Самосвал', self.truck_1.garage_number, 'Снять', self.driver.full_name],
        ])
        invalid = self.upload_crew_excel(workbook, selections={'employee_D2_1': str(self.deputy.pk)})
        self.assertContains(invalid, 'name="employee_D2_1"', status_code=422)
        self.assertContains(invalid, 'таб. Т-009', status_code=422)
        selection = {'employee_D2_1': str(self.driver.pk)}
        review = self.upload_crew_excel(workbook, selections=selection)
        self.assertEqual(review.status_code, 409)
        self.assertContains(
            review, f'type="hidden" name="employee_D2_1" value="{self.driver.pk}"', status_code=409,
        )
        token = review.context['draft_confirmation']
        changed = self.upload_crew_excel(
            workbook, confirmation=token, selections={'employee_D2_1': str(namesake.pk)},
        )
        self.assertEqual(changed.status_code, 409)
        self.assertFalse(CrewPlan.objects.filter(status=CrewPlanStatus.PUBLISHED).exists())
        final = self.upload_crew_excel(workbook, confirmation=token, selections=selection)
        self.assertContains(final, 'Расстановка опубликована')
        self.assertEqual(
            plan.slots.get(equipment=self.truck_1, shift_type=WorkShiftType.SHIFT_2).employee, self.driver,
        )

    def test_excel_import_rolls_back_all_categories_on_an_invalid_row(self):
        response = self.upload_crew_excel([
            ['Самосвал', self.truck_1.garage_number, 'Снять', None],
            ['Экскаватор 3000', '999', self.driver.full_name, None],
        ])
        self.assertContains(response, 'C3. Номер техники', status_code=400)
        self.assertFalse(CrewPlan.objects.filter(published_at__isnull=False).exists())
        self.original_assignment.refresh_from_db()
        self.assertIsNone(self.original_assignment.ended_at)

    def test_excel_import_publishes_excavator_and_truck_plans_together(self):
        excavator_type = EquipmentType.objects.create(name='Экскаватор')
        excavator_model = EquipmentModel.objects.create(
            equipment_type=excavator_type, name='Экскаватор 3000',
        )
        excavator = Equipment.objects.create(
            equipment_type=excavator_type, model=excavator_model, garage_number='3',
        )
        operator, _ = self.create_employee_with_access(
            'Машинист Александр Викторович',
            self.excavator_role,
            phone='+79000000012',
            access_code='210012',
            position='Машинист экскаватора',
        )
        trainee, _ = self.create_employee_with_access(
            'Машинист Иван Викторович',
            self.excavator_role,
            phone='+79000000014',
            access_code='210014',
            position='Машинист экскаватора',
        )
        response = self.upload_crew_excel([
            ['Самосвал', self.truck_1.garage_number, 'Снять', self.driver.full_name],
            ['Экскаватор 3000', '003', None, f'{operator.full_name}\n{trainee.full_name}'],
        ])
        self.assertContains(response, 'Расстановка опубликована')
        self.assertEqual(CrewPlan.objects.filter(status=CrewPlanStatus.PUBLISHED).count(), 2)
        assignment = get_active_equipment_assignment(operator, 'excavator_operator')
        self.assertEqual(assignment.equipment, excavator)
        self.assertEqual(assignment.shift_type, WorkShiftType.SHIFT_2)
        slot = CrewPlanSlot.objects.get(
            plan__status=CrewPlanStatus.PUBLISHED,
            equipment=excavator,
            shift_type=WorkShiftType.SHIFT_2,
        )
        self.assertEqual(slot.secondary_employee, trainee)
        self.assertIsNone(get_active_equipment_assignment(trainee, 'excavator_operator'))

    def test_secondary_seats_match_the_machine_even_on_direct_writes(self):
        from .crew_categories import AUXILIARY_CATEGORIES

        self._add_tractor()
        call_command('prepare_deputy_fleet')
        for code, category in AUXILIARY_CATEGORIES.items():
            with self.subTest(role=code):
                person = Employee.objects.create(
                    full_name=f'Тестовый сотрудник {code}', rotation='График №12/1 Бригада 1',
                    status=Employee.Status.ACTIVE,
                    base_specialization=ProductionSpecialization.objects.get(code=category.specialization),
                )
                page = self.client.get(reverse('deputy_mining_manager_placement_data'), {'role': code})
                payload = page.json()['payload']
                seat = payload['rows'][0]
                candidate = next(p for p in payload['employees'] if p['id'] == person.pk)
                body = {
                    'plan_id': payload['plan']['id'], 'expected_version': payload['plan']['version'],
                    'equipment_id': seat['equipment']['id'], 'shift_type': 'night',
                    'employee_id': person.pk, 'position': 'secondary',
                }
                response = self.client.post(reverse('deputy_mining_manager_slot'), body, content_type='application/json')
                slot = CrewPlanSlot.objects.get(plan_id=body['plan_id'], equipment_id=body['equipment_id'], shift_type='night')
                self.assertIsNone(slot.employee_id)
                self.assertIn('secondary', candidate['eligible_positions'])
                self.assertEqual(response.status_code, 200, response.content[:200])
                self.assertEqual(slot.secondary_employee_id, person.pk)
                self.assertEqual(response.json()['payload']['role']['secondary_kind'], 'trainee')

        url = reverse('deputy_secondary_crew', args=[body['plan_id']])
        query = {'kind': 'trainee', 'shift': 'night'}
        rows = self.client.get(url, query).json()['rows']
        self.assertEqual({row['role'] for row in rows}, set(AUXILIARY_CATEGORIES))
        self.assertEqual(next(row['machine'] for row in rows if row['role'] == 'crew_roller'), 'Каток')
        book = load_workbook(BytesIO(self.client.get(url, {**query, 'format': 'xlsx'}).content))
        self.assertEqual(list(book.active.values)[2:], [
            (i, row['full_name'], 'Стажёр', row['machine'], 'Ночь') for i, row in enumerate(rows, 1)
        ])

    def test_day_crew_publication_preserves_operator_and_trainee_without_app_access(self):
        from .crew_categories import AUXILIARY_CATEGORIES

        self._add_tractor()
        call_command('prepare_deputy_fleet')
        for code in ('crew_dozer', 'crew_wheel_dozer', 'crew_grader', 'crew_roller', 'crew_tractor'):
            with self.subTest(role=code):
                plan, _ = get_or_create_crew_draft(role=code, actor=self.deputy)
                slot = plan.slots.filter(shift_type=WorkShiftType.SHIFT_1).order_by('pk').first()
                specialization = ProductionSpecialization.objects.get(code=AUXILIARY_CATEGORIES[code].specialization)
                operator, trainee = [
                    Employee.objects.create(
                        full_name=f'{title} {code}', rotation='График №12/1 Бригада 1',
                        status=Employee.Status.ACTIVE, base_specialization=specialization,
                    )
                    for title in ('Машинист', 'Стажёр')
                ]
                self.autosave_slot(plan, equipment=slot.equipment, shift_type=slot.shift_type, employee=operator)
                self.autosave_slot(
                    plan, equipment=slot.equipment, shift_type=slot.shift_type, employee=trainee, position='secondary',
                )
                self.publish(plan)
                slot.refresh_from_db()
                self.assertEqual(slot.employee, operator)
                self.assertEqual(slot.secondary_employee, trainee)
                self.assertFalse(trainee.accesses.exists())

    def test_secondary_list_and_print_cover_all_own_categories_and_only_selected_seats(self):
        call_command('prepare_deputy_fleet')
        machine = Equipment.objects.create(equipment_type=EquipmentType.objects.create(name='Экскаватор'),
                                           garage_number='Экскаватор № 3')
        helper = Employee.objects.create(full_name='Помощников Иван', rotation='График №12/1 Бригада 1')
        trainee = Employee.objects.create(full_name='Стажёров Пётр', rotation='График №12/1 Бригада 1')
        driver, _ = get_or_create_crew_draft(role=self.driver_role, actor=self.deputy)
        excavators, _ = get_or_create_crew_draft(role=self.excavator_role, actor=self.deputy)
        buses, _ = get_or_create_crew_draft(role=Role.objects.get(code='crew_bus'), actor=self.deputy)
        excavators.slots.filter(equipment=machine, shift_type='night').update(secondary_employee=helper)
        buses.slots.filter(equipment__garage_number__endswith='007', shift_type='day').update(secondary_employee=trainee)
        Equipment.objects.filter(pk=self.truck_2.pk).update(is_own=False)
        driver.slots.filter(equipment=self.truck_2, shift_type='night').update(secondary_employee=self.deputy)
        url = reverse('deputy_secondary_crew', args=[driver.pk])
        before = list(CrewPlanSlot.objects.order_by('pk').values())
        result = self.client.get(url).json()
        self.assertEqual(result['access_id'], self.deputy_access.pk)
        self.assertEqual([(r['id'], r['kind'], r['number'], r['shift']) for r in result['rows']], [
            (helper.pk, 'assistant', '3', 'night'), (trainee.pk, 'trainee', '007', 'day'),
        ])
        self.assertEqual(self.client.get(url, {'shift': 'day', 'kind': 'assistant'}).json()['rows'], [])
        self.assertEqual(self.client.get(url, {'kind': 'primary'}).status_code, 400)
        for kind, shift, expected in [('all', 'all', result['rows']), ('assistant', 'night', result['rows'][:1]),
                                      ('trainee', 'day', result['rows'][1:])]:
            response = self.client.get(url, {'format': 'xlsx', 'kind': kind, 'shift': shift})
            book = load_workbook(BytesIO(response.content))
            self.assertEqual(len(book.sheetnames), 1)
            sheet = book.active
            self.assertEqual(sheet.page_setup.orientation, 'portrait')
            self.assertEqual(str(sheet.page_setup.paperSize), sheet.PAPERSIZE_A4)
            self.assertEqual(sheet.page_setup.fitToWidth, 1)
            self.assertEqual(sheet.page_setup.fitToHeight, 0)
            self.assertEqual(sheet.print_title_rows.replace('$', ''), '1:2')
            self.assertEqual(list(sheet.values)[2:], [
                (i, row['full_name'], row['label'], row['machine'], row['shift_label'])
                for i, row in enumerate(expected, 1)
            ])
        self.assertEqual(CrewPlan.objects.count(), 3)
        self.assertEqual(list(CrewPlanSlot.objects.order_by('pk').values()), before)

    def test_secondary_list_and_download_separate_current_from_next_watch_on_same_date(self):
        current, future, incoming, trainee, outgoing_access, _ = self.housing_workspaces()
        plan = self.housing_plan(future)
        plan.slots.filter(equipment=self.truck_1, shift_type='day').update(secondary_employee=trainee)
        active, _ = get_or_create_crew_draft(role=self.driver_role, actor=outgoing_access.employee)
        active.slots.filter(equipment=self.truck_2, shift_type='night').update(secondary_employee=self.driver)
        prepared_url = reverse('deputy_secondary_crew', args=[plan.pk])
        active_url = reverse('deputy_secondary_crew', args=[active.pk])
        other = Client()
        self.authenticate(other, outgoing_access)
        self.assertEqual([r['id'] for r in self.client.get(prepared_url).json()['rows']], [trainee.pk])
        self.assertEqual([r['id'] for r in other.get(active_url).json()['rows']], [self.driver.pk])
        for fmt in ('json', 'xlsx'):
            self.assertEqual(other.get(prepared_url, {'format': fmt}).status_code, 404)
            self.assertEqual(self.client.get(active_url, {'format': fmt}).status_code, 404)
            self.assertEqual(Client().get(active_url, {'format': fmt}).status_code, 403)

    def test_excavator_second_place_is_always_an_assistant(self):
        excavator = Equipment.objects.create(
            equipment_type=EquipmentType.objects.create(name='Экскаватор'),
            garage_number='3',
        )
        operator, _ = self.create_employee_with_access(
            'Машинист Иван Викторович',
            self.excavator_role,
            phone='+79000000014',
            access_code='210014',
            position='Машинист экскаватора',
        )
        assistant = Employee.objects.create(
            full_name='Помощник Иван Викторович',
            work_schedule=WorkSchedule.objects.get(code='schedule_12'), brigade_number=3,
            status=Employee.Status.ACTIVE,
            base_specialization=ProductionSpecialization.objects.get(code='assistant_excavator_operator'),
        )
        plan, _created = get_or_create_crew_draft(role=self.excavator_role, actor=self.deputy)
        response = self.client.get(
            reverse('deputy_mining_manager_placement'),
            {'role': self.excavator_role.code},
            HTTP_HOST='localhost',
        )
        payload = response.context['planning_payload']
        self.assertEqual(payload['secondary_employee_label'], 'Помощник машиниста')
        eligible_positions = {row['id']: row['eligible_positions'] for row in payload['employees']}
        self.assertEqual(eligible_positions[operator.id], ['primary', 'secondary'])
        self.assertEqual(eligible_positions[assistant.id], ['secondary'])

        for employee in (operator, assistant):
            response, plan = self.autosave_slot(
                plan,
                equipment=excavator,
                shift_type=WorkShiftType.SHIFT_1,
                employee=employee,
                position='secondary',
            )
            slot = response.json()['payload']['rows'][0]['slots'][0]
            self.assertEqual(slot['secondary_label'], 'Помощник машиниста')
            self.assertEqual(slot['secondary_employee']['id'], employee.id)

    def test_excel_import_preserves_unspecified_slots_and_rejects_duplicates(self):
        response = self.upload_crew_excel([['Самосвал', self.truck_2.garage_number, self.driver.full_name, None]])
        self.assertContains(response, 'Сотрудник оказался назначен дважды', status_code=400)
        self.assertFalse(CrewPlan.objects.filter(published_at__isnull=False).exists())
        self.assertEqual(get_active_equipment_assignment(self.driver, 'driver'), self.original_assignment)

    def test_excel_import_does_not_publish_hand_edited_draft(self):
        plan = self.create_draft()
        self.autosave_slot(plan, equipment=self.truck_2, shift_type=WorkShiftType.SHIFT_1, employee=self.driver)
        response = self.upload_crew_excel([['Самосвал', self.truck_1.garage_number, self.driver.full_name, None]])
        self.assertContains(response, 'есть ручные правки', status_code=409)
        self.assertContains(response, 'Заменить черновик и опубликовать', status_code=409)
        plan.refresh_from_db()
        self.assertEqual(plan.status, CrewPlanStatus.DRAFT)
        self.assertEqual(plan.slots.get(equipment=self.truck_2, shift_type=WorkShiftType.SHIFT_1).employee, self.driver)

    def test_excel_import_replaces_draft_and_publishes_only_excel_changes(self):
        plan = self.create_draft()
        self.autosave_slot(plan, equipment=self.truck_2, shift_type=WorkShiftType.SHIFT_1, employee=self.driver)
        workbook = self.crew_excel_bytes([
            ['Самосвал', self.truck_1.garage_number, 'Снять', self.driver.full_name],
        ])
        preview = self.upload_crew_excel(workbook)
        self.assertEqual(preview.status_code, 409)
        self.assertFalse(CrewPlan.objects.filter(status=CrewPlanStatus.PUBLISHED).exists())
        response = self.upload_crew_excel(workbook, confirmation=preview.context['draft_confirmation'])
        self.assertContains(response, 'Расстановка опубликована')
        plan.refresh_from_db()
        self.assertEqual(plan.status, CrewPlanStatus.PUBLISHED)
        self.assertIsNone(plan.slots.get(equipment=self.truck_2, shift_type=WorkShiftType.SHIFT_1).employee)
        current = get_active_equipment_assignment(self.driver, 'driver')
        self.assertEqual((current.equipment, current.shift_type), (self.truck_1, WorkShiftType.SHIFT_2))

    def test_excel_import_requires_confirmation_again_if_file_or_draft_changed(self):
        plan = self.create_draft()
        self.autosave_slot(plan, equipment=self.truck_2, shift_type=WorkShiftType.SHIFT_1, employee=self.driver)
        workbook = self.crew_excel_bytes([['Самосвал', self.truck_1.garage_number, 'Снять', self.driver.full_name]])
        preview = self.upload_crew_excel(workbook)
        token = preview.context['draft_confirmation']
        changed_file = self.crew_excel_bytes([['Самосвал', self.truck_1.garage_number, 'Снять', None]])
        self.assertContains(
            self.upload_crew_excel(changed_file, confirmation=token),
            'Подтверди замену заново',
            status_code=409,
        )
        plan.refresh_from_db()
        self.autosave_slot(plan, equipment=self.truck_2, shift_type=WorkShiftType.SHIFT_2, employee=self.driver)
        response = self.upload_crew_excel(workbook, confirmation=token)
        self.assertContains(response, 'Подтверди замену заново', status_code=409)
        plan.refresh_from_db()
        self.assertEqual(plan.status, CrewPlanStatus.DRAFT)
        self.assertEqual(plan.slots.get(equipment=self.truck_2, shift_type=WorkShiftType.SHIFT_2).employee, self.driver)
        self.assertEqual(get_active_equipment_assignment(self.driver, 'driver'), self.original_assignment)

    def test_excel_import_keeps_the_draft_if_confirmed_workbook_has_an_error(self):
        plan = self.create_draft()
        self.autosave_slot(plan, equipment=self.truck_2, shift_type=WorkShiftType.SHIFT_1, employee=self.driver)
        workbook = self.crew_excel_bytes([['Самосвал', '999', self.driver.full_name, None]])
        preview = self.upload_crew_excel(workbook)
        response = self.upload_crew_excel(workbook, confirmation=preview.context['draft_confirmation'])
        self.assertContains(response, 'C2. Номер техники', status_code=400)
        self.assertFalse(CrewPlan.objects.filter(status=CrewPlanStatus.PUBLISHED).exists())
        self.assertEqual(plan.slots.get(equipment=self.truck_2, shift_type=WorkShiftType.SHIFT_1).employee, self.driver)

    def test_excel_import_rejects_an_old_date_and_other_roles(self):
        url = reverse('deputy_mining_manager_import')
        self.assertContains(self.client.get(url), 'Загрузить и опубликовать')
        response = self.upload_crew_excel(
            [['Самосвал', self.truck_1.garage_number, 'Снять', None]],
            work_date=production_work_date() - timedelta(days=1),
        )
        self.assertContains(response, 'Производственные сутки изменились', status_code=400)
        self.authenticate(self.client, self.driver_access)
        self.assertRedirects(self.client.get(url), reverse('role_home'), fetch_redirect_response=False)
        response = self.upload_crew_excel([['Самосвал', self.truck_1.garage_number, 'Снять', None]])
        self.assertRedirects(response, reverse('role_home'), fetch_redirect_response=False)
        self.assertFalse(CrewPlan.objects.filter(published_at__isnull=False).exists())

    def autosave_slot(self, plan, *, equipment, shift_type, employee, position='primary'):
        response = self.client.post(
            reverse('deputy_mining_manager_slot'),
            data=json.dumps({
                'plan_id': plan.id,
                'expected_version': plan.version,
                'equipment_id': equipment.id,
                'shift_type': shift_type,
                'employee_id': employee.id if employee else None,
                'position': position,
            }),
            content_type='application/json',
            HTTP_HOST='localhost',
        )
        self.assertEqual(response.status_code, 200, response.content)
        plan.refresh_from_db()
        return response, plan

    def autosave_driver_on_second_truck(self, plan):
        return self.autosave_slot(
            plan,
            equipment=self.truck_2,
            shift_type=WorkShiftType.SHIFT_1,
            employee=self.driver,
        )

    def publish(self, plan):
        response = self.client.post(
            reverse('deputy_mining_manager_publish'),
            data=json.dumps({
                'plan_id': plan.id,
                'expected_version': plan.version,
            }),
            content_type='application/json',
            HTTP_HOST='localhost',
        )
        self.assertEqual(response.status_code, 200, response.content)
        return response

    def _draft_with_trainee(self):
        trainee = Employee.objects.create(
            full_name='Стажёр Иван Иванович', phone='+79000000078', status=Employee.Status.ACTIVE,
            rotation='График №12/1 Бригада 1', work_category='driver',
            base_specialization=ProductionSpecialization.objects.get(code='haul_truck_driver'),
        )
        plan = self.create_draft()
        plan.slots.filter(employee=self.driver).update(secondary_employee=trainee)
        return plan, trainee

    def _previous_daily_pair(self):
        plan, trainee = self._draft_with_trainee()
        self.publish(plan)
        published = CrewPlan.objects.get(role=self.driver_role, status=CrewPlanStatus.PUBLISHED)
        published.work_date -= timedelta(days=1)
        CrewPlan.objects.filter(role=self.driver_role, work_date=production_work_date()).update(
            work_date=published.work_date,
        )
        return published, trainee

    def test_daily_pair_export_draft_publish_and_manual_removal(self):
        from .services import crew_export_slots
        previous, trainee = self._previous_daily_pair()
        preview = CrewPlan(role=self.driver_role, work_date=production_work_date())
        projected = crew_export_slots(preview, [])
        self.assertEqual([s.employee_id for s in projected if s.secondary_employee_id == trainee.pk], [self.driver.pk])
        from .deputy_views import _secondary_crew_rows
        self.assertIn(trainee.pk, [r['id'] for r in _secondary_crew_rows(preview, self.deputy, None)])
        draft = self.create_draft()
        seat = draft.slots.get(secondary_employee=trainee)
        self.assertEqual(seat.baseline_secondary_employee_id, trainee.pk)
        self.publish(draft)
        draft = self.create_draft()
        draft.slots.filter(secondary_employee=trainee).update(secondary_employee=None)
        self.assertFalse(self.create_draft().slots.filter(secondary_employee=trainee).exists())
        self.publish(draft)
        self.assertFalse(self.create_draft().slots.filter(secondary_employee=trainee).exists())

    def test_daily_pair_does_not_cross_handover(self):
        from users.models import AdminActionLog
        from .crew_watch_swap import SWAP_ACTION
        previous, trainee = self._previous_daily_pair()
        AdminActionLog.objects.create(action_code=SWAP_ACTION, actor=self.deputy, action='Передача')
        self.assertFalse(self.create_draft().slots.filter(secondary_employee=trainee).exists())

    def test_daily_pair_expired_primary_and_reported_operator(self):
        from .services import crew_export_slots
        previous, trainee = self._previous_daily_pair()
        EquipmentAssignment.objects.filter(employee=self.driver).update(ended_at=timezone.now())
        preview = CrewPlan(role=self.driver_role, work_date=production_work_date())
        self.assertFalse(any(s.secondary_employee_id for s in crew_export_slots(preview, [])))
        # The publish endpoint also opens a new draft based on that publication.
        CrewPlanSlot.objects.filter(plan__work_date=previous.work_date, secondary_employee=trainee).update(
            employee=None, baseline_employee=None, reported_employee=self.driver, baseline_reported_employee=self.driver,
        )
        seat = self.create_draft().slots.get(secondary_employee=trainee)
        self.assertIsNone(seat.employee_id)
        self.assertEqual((seat.reported_employee_id, seat.baseline_reported_employee_id),
                         (self.driver.pk, self.driver.pk))
        self.assertFalse(EquipmentAssignment.objects.filter(employee=self.driver, ended_at=None).exists())

    def _yesterday_fact(self, *, status=CrewPlanStatus.PUBLISHED):
        person = Employee.objects.create(full_name='Смирнов Павел Игоревич', status=Employee.Status.ACTIVE)
        plan = CrewPlan.objects.create(
            role=self.driver_role, work_date=production_work_date() - timedelta(days=1),
            status=status, published_at=timezone.now() if status == CrewPlanStatus.PUBLISHED else None,
        )
        return CrewPlanSlot.objects.create(
            plan=plan, equipment=self.truck_2, shift_type='night', reported_employee=person,
        )

    def test_daily_fact_projection_draft_publish_and_clear(self):
        from .deputy_views import _crew_slot_excel_value, build_crew_plan_payload
        source = self._yesterday_fact()
        person = source.reported_employee
        preview = CrewPlan(role=self.driver_role, work_date=production_work_date())
        payload = build_crew_plan_payload(preview, deputy=self.deputy, for_export=True)
        facts = [s for row in payload['rows'] for s in row['slots'] if s.get('reported_name')]
        self.assertEqual([s['reported_name'] for s in facts], [person.full_name])
        self.assertIn('Смирнов', _crew_slot_excel_value(facts[0]))
        self.assertFalse(CrewPlan.objects.filter(work_date=preview.work_date).exists())
        draft = self.create_draft()
        seat = draft.slots.get(equipment=self.truck_2, shift_type='night')
        self.assertEqual((seat.reported_employee, seat.baseline_reported_employee), (person, person))
        self.assertIsNone(seat.employee_id)
        self.publish(draft)
        self.assertFalse(EquipmentAssignment.objects.filter(employee=person).exists())
        self.assertFalse(person.accesses.exists())
        draft = self.create_draft()
        draft.slots.filter(reported_employee=person).update(reported_employee=None)
        self.assertFalse(self.create_draft().slots.filter(reported_employee=person).exists())
        self.publish(draft)
        self.assertFalse(self.create_draft().slots.filter(reported_employee=person).exists())

    def test_daily_fact_latest_draft_only_and_pending_confirmation(self):
        from .services import crew_export_slots
        source = self._yesterday_fact(status=CrewPlanStatus.DRAFT)
        preview = CrewPlan(role=self.driver_role, work_date=production_work_date())

        def facts():
            return [s.reported_employee_id for s in crew_export_slots(preview, []) if s.reported_employee_id]

        person = source.reported_employee
        self.assertEqual(facts(), [person.pk])
        source.plan.slots.update(employee=person, baseline_reported_employee=person, reported_employee=None)
        self.assertEqual(facts(), [person.pk])
        source.plan.slots.update(employee=None)
        self.assertFalse(facts())
        source.plan.slots.update(employee=person, baseline_reported_employee=None)
        self.assertFalse(facts())

    def test_daily_fact_unpublished_edit_is_visible_only_in_working_export(self):
        from .deputy_views import build_deputy_crew_plan_workbook
        source = self._yesterday_fact(status=CrewPlanStatus.DRAFT)
        other = CrewPlan.objects.create(
            role=self.excavator_role, work_date=production_work_date(), status=CrewPlanStatus.PUBLISHED,
            published_at=timezone.now(),
        )
        working = CrewPlan(role=self.excavator_role, work_date=other.work_date)

        def night(plan):
            sheet = build_deputy_crew_plan_workbook(plan, actor=self.deputy).active
            return next(row[3] for row in sheet.values if row[1] == self.truck_2.garage_number)

        self.assertEqual(night(working), 'Смирнов П.И.')
        self.assertFalse(night(other))
        source.plan.status = CrewPlanStatus.PUBLISHED
        source.plan.published_at = timezone.now()
        source.plan.save(update_fields=['status', 'published_at'])
        self.assertEqual(night(other), 'Смирнов П.И.')

    def test_daily_fact_respects_current_seats_and_roster(self):
        from .services import crew_export_slots
        source = self._yesterday_fact()
        person = source.reported_employee
        preview = CrewPlan(role=self.driver_role, work_date=production_work_date())

        def facts():
            return [s.reported_employee_id for s in crew_export_slots(preview, []) if s.reported_employee_id]

        source.plan.slots.update(equipment=self.truck_1, shift_type='day')
        self.assertFalse(facts())
        source.plan.slots.update(equipment=self.truck_2, reported_employee=self.driver)
        self.assertFalse(facts())
        source.plan.slots.update(reported_employee=person)
        other = CrewPlan.objects.create(work_date=preview.work_date, role=self.excavator_role)
        excavator = Equipment.objects.create(
            equipment_type=EquipmentType.objects.get_or_create(name='Экскаватор')[0], garage_number='Э-12',
        )
        other.slots.create(equipment=excavator, shift_type='day', secondary_employee=person)
        self.assertFalse(facts())
        other.delete()
        CrewOffEquipment.objects.create(employee=person, work_date=preview.work_date, status=OffEquipmentStatus.SUSPENDED)
        self.assertFalse(facts())
        CrewOffEquipment.objects.filter(employee=person).delete()
        Employee.objects.filter(pk=person.pk).update(is_active=False)
        self.assertFalse(facts())

    def test_daily_fact_saved_edit_and_new_equipment_do_not_duplicate_a_worker(self):
        from .services import crew_export_slots
        source = self._yesterday_fact()
        person = source.reported_employee
        tomorrow = CrewPlan(role=self.driver_role, work_date=production_work_date() + timedelta(days=1))
        self.assertFalse(any(s.reported_employee_id for s in crew_export_slots(tomorrow, [])))
        self.truck_2.is_active = False
        self.truck_2.save(update_fields=['is_active'])
        draft = self.create_draft()
        draft.slots.filter(equipment=self.truck_1, shift_type='night').update(reported_employee=person)
        self.truck_2.is_active = True
        self.truck_2.save(update_fields=['is_active'])
        seats = crew_export_slots(draft, list(draft.slots.all()))
        self.assertEqual([s.equipment_id for s in seats if s.reported_employee_id], [self.truck_1.pk])
        self.assertEqual(self.create_draft().slots.get(reported_employee=person).equipment_id, self.truck_1.pk)

    def test_daily_fact_stops_at_handover_or_newer_empty_plan(self):
        from .crew_watch_swap import SWAP_ACTION
        from .services import crew_export_slots
        from users.models import AdminActionLog
        source = self._yesterday_fact()
        preview = CrewPlan(role=self.driver_role, work_date=production_work_date())
        newer = CrewPlan.objects.create(work_date=source.plan.work_date, role=self.driver_role, revision=2)
        newer.slots.create(equipment=self.truck_2, shift_type='night')
        self.assertFalse(any(s.reported_employee_id for s in crew_export_slots(preview, [])))
        newer.delete()
        self.assertTrue(any(s.reported_employee_id for s in crew_export_slots(preview, [])))
        AdminActionLog.objects.create(action_code=SWAP_ACTION)
        self.assertFalse(any(s.reported_employee_id for s in crew_export_slots(preview, [])))

    def _new_haul_driver(self, *, saved=False):
        spec = ProductionSpecialization.objects.get(code='haul_truck_driver')
        spec.access_role = self.driver_role
        spec.save(update_fields=['access_role'])
        return Employee.objects.create(
            full_name='Новый Тестовый Водитель', phone='+79000000079', status=Employee.Status.ACTIVE,
            rotation='График №12/1 Бригада 1', personnel_position=PersonnelPosition.objects.get(default_specialization=spec),
            base_specialization=spec if saved else None,
        )

    def test_primary_access_activated_by_employee_and_republication_keeps_pin(self):
        from users.models import AdminActionLog
        from .services import get_field_assignment
        person = self._new_haul_driver(saved=True)
        plan = self.create_draft()
        self.autosave_slot(plan, equipment=self.truck_2, shift_type='night', employee=person)
        self.assertFalse(person.accesses.exists())
        self.publish(plan)
        assignment = get_field_assignment(person, 'driver')
        self.assertEqual((assignment.equipment_id, assignment.shift_type), (self.truck_2.pk, 'night'))
        access = person.accesses.get(role=self.driver_role)
        self.assertEqual(access.status, EmployeeAccess.Status.NOT_ACTIVATED)
        self.assertFalse(access.access_code)
        phone = Client()
        phone.post('/', {'phone': person.phone}, HTTP_HOST='localhost')
        self.assertEqual(phone.session.get('pending_activation_access_id'), access.pk)
        phone.post('/activate-access/', {'new_access_code': '864286', 'confirm_access_code': '864286'},
                   HTTP_HOST='localhost')
        access.refresh_from_db()
        self.assertEqual(access.status, EmployeeAccess.Status.ACTIVATED)
        self.publish(self.create_draft())
        after = person.accesses.get()
        self.assertEqual((after.pk, after.access_code, after.status), (access.pk, access.access_code, access.status))
        self.assertEqual(AdminActionLog.objects.filter(action_code='crew_primary_access_prepared').count(), 1)

    def test_primary_access_denials_survive_publication(self):
        person = self._new_haul_driver()
        plan = self.create_draft()
        self.autosave_slot(plan, equipment=self.truck_2, shift_type='night', employee=person)
        person.accesses.create(role=self.driver_role, access_code='123456')
        for status, enabled in ((EmployeeAccess.Status.BLOCKED, True),
                                (EmployeeAccess.Status.DEACTIVATED, False),
                                (EmployeeAccess.Status.ACTIVATED, False)):
            person.accesses.update(status=status, is_active=enabled)
            before = person.accesses.values().get()
            self.publish(plan)
            person.refresh_from_db()
            self.assertEqual(person.accesses.values().get(), before)
            self.assertIsNone(person.base_specialization_id)
            plan = self.create_draft()

    def test_primary_access_existing_pin_needs_only_missing_profile(self):
        person = self._new_haul_driver()
        person.accesses.create(role=self.driver_role, status=EmployeeAccess.Status.ACTIVATED, access_code='123456')
        before = person.accesses.values().get()
        plan = self.create_draft()
        self.autosave_slot(plan, equipment=self.truck_2, shift_type='night', employee=person)
        self.publish(plan)
        person.refresh_from_db()
        self.assertTrue(employee_has_effective_access_role(person, 'driver'))
        self.assertEqual(person.accesses.values().get(), before)

    def test_primary_access_does_not_bypass_other_field_app_block(self):
        person = self._new_haul_driver(saved=True)
        person.accesses.create(role=self.excavator_role, status=EmployeeAccess.Status.BLOCKED, access_code='123456')
        before = person.accesses.values().get()
        plan = self.create_draft()
        self.autosave_slot(plan, equipment=self.truck_2, shift_type='night', employee=person)
        self.publish(plan)
        self.assertEqual(person.accesses.values().get(), before)

    def test_primary_access_does_not_rewrite_open_shift_or_infer_its_profile(self):
        person = self._new_haul_driver()
        shift = EmployeeShift.objects.create(
            employee=person, equipment=self.truck_2, shift_type='night', opened_at=timezone.now(), opened_by=person,
        )
        before = EmployeeShift.objects.values().get(pk=shift.pk)
        plan = self.create_draft()
        self.autosave_slot(plan, equipment=self.truck_2, shift_type='night', employee=person)
        self.publish(plan)
        person.refresh_from_db()
        self.assertEqual(EmployeeShift.objects.values().get(pk=shift.pk), before)
        self.assertIsNone(person.base_specialization_id)
        self.assertFalse(person.accesses.exists())

    def test_primary_access_approved_transfer_is_not_permanent(self):
        person = self._new_haul_driver()
        today = timezone.localdate()
        period = WatchPeriod.objects.create(name='Перевод', starts_on=today, ends_on=today, is_active=True)
        TemporaryWorkTransfer.objects.create(
            employee=person, target_specialization=ProductionSpecialization.objects.get(code='haul_truck_driver'),
            watch_period=period, effective_from=today, effective_to=today, status=TemporaryWorkTransfer.Status.APPROVED,
        )
        plan = self.create_draft()
        self.autosave_slot(plan, equipment=self.truck_2, shift_type='night', employee=person)
        self.publish(plan)
        person.refresh_from_db()
        self.assertIsNone(person.base_specialization_id)
        self.assertEqual(person.accesses.get(role=self.driver_role).status, EmployeeAccess.Status.NOT_ACTIVATED)

    def test_primary_access_rollback_includes_inferred_profile(self):
        person = self._new_haul_driver()
        plan = self.create_draft()
        self.autosave_slot(plan, equipment=self.truck_2, shift_type='night', employee=person)
        with patch('assignments.services.clear_assigned_reserves', side_effect=RuntimeError('test rollback')):
            with self.assertRaisesMessage(RuntimeError, 'test rollback'):
                self.publish(plan)
        person.refresh_from_db()
        self.assertIsNone(person.base_specialization_id)
        self.assertFalse(person.accesses.exists())
        self.assertFalse(EquipmentAssignment.objects.filter(employee=person).exists())

    def test_primary_access_tractor_uses_driver_app(self):
        from .services import get_field_assignment
        tractor = self._add_tractor()
        call_command('prepare_deputy_fleet', tractor_only=True)
        person = self._new_haul_driver()
        plan, _ = get_or_create_crew_draft(role='crew_tractor', actor=self.deputy)
        self.autosave_slot(plan, equipment=tractor, shift_type='day', employee=person)
        self.publish(plan)
        person.refresh_from_db()
        self.assertEqual(person.base_specialization.code, 'haul_truck_driver')
        self.assertEqual(person.accesses.get().role, self.driver_role)
        self.assertEqual(get_field_assignment(person, 'driver').equipment_id, tractor.pk)

    def test_primary_access_watch_swap_prepares_both_apps_only_after_confirmation(self):
        board, plan, _, _, operator = self._prepared_watch_with_two_crews()
        driver = plan.slots.get(employee__isnull=False).employee
        for person, role in ((driver, self.driver_role), (operator, self.excavator_role)):
            person.work_category = role.code
            person.save(update_fields=['work_category'])
            person.accesses.all().delete()
        self.assertEqual(self.client.get(self._swap_url(board)).status_code, 200)
        self.assertFalse(driver.accesses.exists() or operator.accesses.exists())
        response = self._confirm_watch(board)
        self.assertEqual(response.status_code, 200, response.content)
        for person, role in ((driver, self.driver_role), (operator, self.excavator_role)):
            self.assertEqual(person.accesses.get(role=role).status, EmployeeAccess.Status.NOT_ACTIVATED)

    def test_partner_access_on_publication(self):
        from users.models import AdminActionLog
        plan, trainee = self._draft_with_trainee()
        self.assertFalse(trainee.accesses.exists())
        self.publish(plan)
        access = trainee.accesses.get(role=self.driver_role)
        self.assertEqual(access.status, EmployeeAccess.Status.NOT_ACTIVATED)
        self.assertFalse(access.access_code)
        self.assertIsNone(access.activated_at)
        self.publish(self.create_draft())
        self.assertEqual(trainee.accesses.get().pk, access.pk)
        self.assertEqual(AdminActionLog.objects.filter(action_code='crew_partner_access_prepared').count(), 1)

    def test_partner_access_rollback(self):
        plan, trainee = self._draft_with_trainee()
        with patch('assignments.services.clear_assigned_reserves', side_effect=RuntimeError('test rollback')):
            with self.assertRaisesMessage(RuntimeError, 'test rollback'):
                self.publish(plan)
        plan.refresh_from_db()
        self.assertEqual(plan.status, CrewPlanStatus.DRAFT)
        self.assertFalse(trainee.accesses.exists())

    def test_partner_access_republish_missing(self):
        plan, trainee = self._draft_with_trainee()
        with patch('assignments.services._prepare_crew_access'):
            self.publish(plan)
        self.assertFalse(trainee.accesses.exists())
        self.publish(self.create_draft())
        self.assertEqual(trainee.accesses.get().status, EmployeeAccess.Status.NOT_ACTIVATED)

    def test_partner_access_personal_activation(self):
        plan, trainee = self._draft_with_trainee()
        self.publish(plan)
        phone = Client()
        phone.post('/', {'phone': trainee.phone}, HTTP_HOST='localhost')
        self.assertEqual(phone.session.get('pending_activation_access_id'), trainee.accesses.get().pk)
        phone.post('/activate-access/', {'new_access_code': '864286', 'confirm_access_code': '864286'},
                   HTTP_HOST='localhost')
        self.assertEqual(trainee.accesses.get().status, EmployeeAccess.Status.ACTIVATED)

    def test_partner_access_existing_denials_and_pins_survive(self):
        plan, trainee = self._draft_with_trainee()
        access = EmployeeAccess.objects.create(employee=trainee, role=self.driver_role, access_code='123456')
        for status in EmployeeAccess.Status.values:
            enabled = status != EmployeeAccess.Status.DEACTIVATED
            trainee.accesses.update(status=status, is_active=enabled)
            self.publish(plan)
            self.assertEqual(list(trainee.accesses.values_list('pk', 'status', 'is_active', 'access_code')),
                             [(access.pk, status, enabled, '123456')])
            plan = self.create_draft()

    def test_partner_access_for_assistant(self):
        excavator = Equipment.objects.create(equipment_type=EquipmentType.objects.create(name='Экскаватор'),
                                             garage_number='3')
        operator, _ = self.create_employee_with_access(
            'Машинист Иван Викторович', self.excavator_role, phone='+79000000014',
            access_code='210014', position='Машинист экскаватора',
        )
        assistant = Employee.objects.create(
            full_name='Помощник Иван Викторович', phone='+79000000078', rotation='График №12/1 Бригада 1',
            status=Employee.Status.ACTIVE,
            base_specialization=ProductionSpecialization.objects.get(code='assistant_excavator_operator'),
        )
        plan, _ = get_or_create_crew_draft(role=self.excavator_role, actor=self.deputy)
        plan.slots.filter(equipment=excavator, shift_type='day').update(employee=operator, secondary_employee=assistant)
        self.publish(plan)
        self.assertEqual(assistant.accesses.get(role=self.excavator_role).status, EmployeeAccess.Status.NOT_ACTIVATED)

    def test_category_publication_statuses_are_independent_by_role(self):
        driver_plan = self.create_draft()
        self.publish(driver_plan)
        excavator_plan, _created = get_or_create_crew_draft(
            role=self.excavator_role,
            work_date=driver_plan.work_date,
            actor=self.deputy,
        )

        response = self.client.get(
            reverse('deputy_mining_manager_placement'),
            {'role': self.excavator_role.code, 'date': driver_plan.work_date.isoformat()},
            HTTP_HOST='localhost',
        )

        self.assertEqual(response.status_code, 200)
        categories = {
            category['code']: category
            for category in response.context['planning_payload']['categories']
        }
        self.assertEqual(categories['driver']['status_label'], 'Опубликовано')
        self.assertEqual(categories['driver']['revision'], driver_plan.revision)
        self.assertTrue(categories['driver']['published_at_label'])
        self.assertEqual(categories['excavator_operator']['status_label'], 'Черновик')
        self.assertEqual(categories['excavator_operator']['revision'], excavator_plan.revision)
        self.assertEqual(categories['excavator_operator']['published_at_label'], '')

    def test_dispatcher_card_shows_only_current_published_factual_crew(self):
        person = Employee.objects.create(full_name='Водитель из фактического состава', status=Employee.Status.ACTIVE)
        dispatcher_role, _ = Role.objects.get_or_create(code='dispatcher', defaults={'name': 'Горный диспетчер'})
        _, dispatcher_access = self.create_employee_with_access(
            'Тестовый диспетчер', dispatcher_role, phone='+79000000073', access_code='217773',
        )

        def read_card(board_name, detail_name):
            page = self.client.get(reverse(board_name))
            detail = reverse(detail_name, args=('equipment', self.truck_2.pk))
            response = self.client.get(detail, {'state_version': page.context['operational_state_version']})
            self.assertEqual(response.status_code, 200)
            return response.json()['card']

        day = datetime(2026, 11, 27, 11, 0, tzinfo=ZoneInfo('Asia/Vladivostok'))
        with patch('core.production_time.timezone.now', return_value=day):
            plan = self.create_draft()
            plan.slots.filter(equipment=self.truck_2, shift_type=WorkShiftType.SHIFT_1).update(reported_employee=person)
            board, detail = 'deputy_dispatcher_control', 'deputy_dispatcher_equipment_detail'
            self.assertIsNone(read_card(board, detail)['employee'])
            published = self.client.post(
                reverse('deputy_mining_manager_publish'),
                {'plan_id': plan.pk, 'expected_version': plan.version},
                content_type='application/json',
            )
            self.assertEqual(published.status_code, 200, published.content)
            card = read_card(board, detail)
            self.assertEqual(card['employee']['name'], person.full_name)
            self.assertIn('По опубликованной расстановке', card['employee']['presence_label'])
            self.assertIsNone(card['shift'])
            self.assertFalse((card['manual_trip'] or {}).get('can_add'))
            self.authenticate(self.client, dispatcher_access)
            dispatcher_card = read_card('dispatcher_control', 'dispatcher_equipment_detail')
            self.assertEqual(dispatcher_card['employee'], card['employee'])

            with patch('core.production_time.timezone.now', return_value=day + timedelta(hours=9)):
                self.assertIsNone(read_card('dispatcher_control', 'dispatcher_equipment_detail')['employee'])
        self.assertFalse(EquipmentAssignment.objects.filter(employee=person).exists())
        self.assertFalse(EmployeeAccess.objects.filter(employee=person).exists())

    def test_dispatcher_board_is_live_and_read_only_for_deputy(self):
        board = reverse('deputy_dispatcher_control')
        detail = reverse('deputy_dispatcher_equipment_detail', args=('equipment', self.truck_1.pk))
        self.assertContains(self.client.get(reverse('deputy_mining_manager_placement')), board)
        with patch('trips.views.reconcile_due_haul_assignments') as reconcile:
            page = self.client.get(board)
            fragment = self.client.get(board, {'_operational_fragment': 'dispatcher'})
            version = page.context['operational_state_version']
            card = self.client.get(detail, {'state_version': version})
        reconcile.assert_not_called()
        self.assertContains(page, 'data-dispatcher-view-only="true"')
        self.assertContains(page, 'Только просмотр')
        self.assertContains(page, 'data-dispatcher-equipment-search')
        self.assertNotContains(page, 'data-dispatcher-move-url')
        self.assertNotContains(page, 'draggable="true"')
        self.assertNotContains(page, 'data-gd-setting-save')
        self.assertEqual(fragment.status_code, 200)
        self.assertIn('Только просмотр', fragment.json()['html'])
        for html in (page.content.decode(), fragment.json()['html']):
            self.assertIn(f'href="{reverse("deputy_mining_manager_placement")}">← Вернуться в расстановку</a>', html)
            self.assertNotIn(f'href="{reverse("logout")}"', html)
            self.assertNotIn('Ручной рейс', html)
        self.assertEqual(card.status_code, 200)
        self.assertEqual(self.client.post(board).status_code, 405)
        self.assertEqual(self.client.post(detail).status_code, 403)
        for name in ('dispatcher_assign_truck', 'dispatcher_move_excavator'):
            self.assertEqual(self.client.post(reverse(name), {}, content_type='application/json').status_code, 403)
        self.assertRedirects(Client().get(board), 'https://deputy.driverform.ru/', fetch_redirect_response=False)
        self.authenticate(self.client, self.driver_access)
        self.assertEqual(self.client.get(board).status_code, 403)
        self.assertEqual(self.client.get(detail, {'state_version': version}).status_code, 403)

    @override_settings(ALLOWED_HOSTS=['www.driverform.ru', 'deputy.driverform.ru', 'dispatcher.driverform.ru'])
    def test_deputy_dispatcher_expired_session_returns_to_deputy_login_from_each_host(self):
        board = reverse('deputy_dispatcher_control')
        poll = reverse('deputy_dispatcher_state')
        detail = reverse('deputy_dispatcher_equipment_detail', args=('equipment', self.truck_1.pk))
        login_url = 'https://deputy.driverform.ru/'
        self.deputy_access.last_login_at = timezone.now()
        self.deputy_access.save(update_fields=['last_login_at'])

        for host in ('www.driverform.ru', 'deputy.driverform.ru', 'dispatcher.driverform.ru'):
            with self.subTest(host=host):
                session = self.client.session
                session[ACTIVE_ROLE_GENERATION_SESSION_KEY] = self.deputy_access.last_login_at.isoformat()
                session.save()
                page = self.client.get(board, HTTP_HOST=host)
                self.assertContains(page, f'loginUrl: "{login_url}"')
                self.assertTrue(self.client.get(poll, HTTP_HOST=host).json()['role_active'])

                session = self.client.session
                session[ACTIVE_ROLE_GENERATION_SESSION_KEY] = (self.deputy_access.last_login_at - timedelta(seconds=1)).isoformat()
                session.save()
                self.assertRedirects(self.client.get(board, HTTP_HOST=host), login_url, fetch_redirect_response=False)
                for response in (
                    self.client.get(poll, HTTP_HOST=host),
                    self.client.get(board, {'_operational_fragment': 'dispatcher'}, HTTP_HOST=host),
                    self.client.get(detail, {'state_version': page.context['operational_state_version']}, HTTP_HOST=host),
                ):
                    self.assertEqual(response.status_code, 401)

    @override_settings(ALLOWED_HOSTS=['deputy.driverform.ru'])
    def test_relogin_after_deputy_dispatcher_session_expiry_opens_placement_and_allows_roundtrip(self):
        host = {'HTTP_HOST': 'deputy.driverform.ru', 'secure': True}
        board = reverse('deputy_dispatcher_control')
        placement = reverse('deputy_mining_manager_placement')
        login = reverse('login')
        for stale_session in (False, True):
            with self.subTest(stale_session=stale_session):
                client = Client()
                if stale_session:
                    self.deputy_access.last_login_at = timezone.now()
                    self.deputy_access.save(update_fields=['last_login_at'])
                    self.authenticate(client, self.deputy_access)
                    session = client.session
                    session[ACTIVE_ROLE_GENERATION_SESSION_KEY] = (
                        self.deputy_access.last_login_at - timedelta(seconds=1)
                    ).isoformat()
                    session.save()

                expired = client.get(board, **host)
                self.assertRedirects(expired, 'https://deputy.driverform.ru/', fetch_redirect_response=False)
                self.assertContains(client.get(login, **host), 'Вход · Расстановка')
                signed_in = client.post(
                    login,
                    {'phone': self.deputy.phone, 'access_code': '610001'},
                    HTTP_X_REQUESTED_WITH='XMLHttpRequest',
                    **host,
                )
                self.assertEqual(signed_in.json(), {'ok': True, 'redirect_url': placement})
                roster = client.get(placement, **host)
                self.assertContains(roster, self.deputy.full_name)
                self.assertContains(roster, f'href="{board}">Диспетчерский пульт</a>')
                in_board = client.get(board, **host)
                self.assertContains(in_board, f'href="{placement}">← Вернуться в расстановку</a>')
                self.assertContains(client.get(placement, **host), self.deputy.full_name)

    def test_dispatcher_viewer_polls_production_events_without_running_reconciliation(self):
        from core.models import bump_operational_state

        endpoint = reverse('deputy_dispatcher_state')
        current = self.client.get(reverse('deputy_dispatcher_control')).context['operational_state_version']
        bump_operational_state(event_type='trip_changed', payload={'internal_detail': 'hidden'})
        with patch('assignments.services.reconcile_due_haul_assignments_throttled') as reconcile:
            response = self.client.get(endpoint, {'after': current, 'role_app_code': 'deputy_mining_manager'})
        reconcile.assert_not_called()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['role_active'])
        self.assertEqual(response.json()['events'], [{'type': 'trip_changed', 'version': current + 1}])
        self.assertFalse(self.client.get(reverse('operational_state_version'), {'after': current}).json()['events'])
        self.authenticate(self.client, self.driver_access)
        self.assertEqual(self.client.get(endpoint, {'after': current}).status_code, 403)

    def test_category_data_uses_the_same_plan_and_permissions_as_page(self):
        endpoint = reverse('deputy_mining_manager_placement_data')
        for client in (Client(), self.client):
            if client is self.client:
                self.authenticate(client, self.driver_access)
            self.assertEqual(client.get(endpoint).status_code, 403)
        self.authenticate(self.client, self.deputy_access)
        for query in ({'role': 'driver'}, {'role': 'excavator_operator'},
                      {'role': 'driver', 'date': (production_work_date() - timedelta(days=1)).isoformat()}):
            page = self.client.get(reverse('deputy_mining_manager_placement'), query)
            response = self.client.get(endpoint, query)
            initial = re.search(r'<script id="deputy-planning-data" type="application/json">(.*?)</script>',
                                page.content.decode(), re.S)
            self.assertEqual(response.json()['payload'], json.loads(initial.group(1)))
            self.assertEqual(response.json()['access_id'], self.deputy_access.pk)
            self.assertIn('no-store', response.headers['Cache-Control'])

    def test_profile_is_available_only_to_deputy_and_role_home_routes_to_board(self):
        response = self.client.get(reverse('role_home'), HTTP_HOST='localhost')
        self.assertRedirects(
            response,
            reverse('deputy_mining_manager_placement'),
            fetch_redirect_response=False,
        )

        driver_client = Client()
        self.authenticate(driver_client, self.driver_access)
        for view_name in (
            'deputy_mining_manager_placement',
            'deputy_mining_manager_reports',
        ):
            forbidden_page = driver_client.get(reverse(view_name), HTTP_HOST='localhost')
            self.assertRedirects(
                forbidden_page,
                reverse('role_home'),
                fetch_redirect_response=False,
            )

        plan = self.create_draft()
        forbidden_slot = driver_client.post(
            reverse('deputy_mining_manager_slot'),
            data=json.dumps({
                'plan_id': plan.id,
                'expected_version': plan.version,
                'equipment_id': self.truck_2.id,
                'shift_type': WorkShiftType.SHIFT_1,
                'employee_id': self.driver.id,
            }),
            content_type='application/json',
            HTTP_HOST='localhost',
        )
        forbidden_publish = driver_client.post(
            reverse('deputy_mining_manager_publish'),
            data=json.dumps({'plan_id': plan.id, 'expected_version': plan.version}),
            content_type='application/json',
            HTTP_HOST='localhost',
        )
        self.assertEqual(forbidden_slot.status_code, 403)
        self.assertEqual(forbidden_publish.status_code, 403)

    def test_deputy_pages_expose_shared_pwa_metadata(self):
        for view_name in (
            'deputy_mining_manager_placement',
            'deputy_mining_manager_reports',
        ):
            response = self.client.get(reverse(view_name), HTTP_HOST='localhost')

            self.assertEqual(response.status_code, 200)
            self.assertContains(response, reverse('deputy_mining_manager_manifest'))
            self.assertContains(response, 'rel="manifest"')
            self.assertContains(response, 'name="theme-color" content="#2E7D52"')
            self.assertContains(response, 'name="apple-mobile-web-app-capable" content="yes"')
            self.assertContains(response, 'deputy-mining-manager-180.png')
            self.assertContains(response, 'deputy-mining-manager-pwa-v1.js')

    def test_unseated_admin_requires_both_accesses_and_keeps_housing_scope(self):
        current, future, incoming, _, _, _ = self.housing_workspaces()
        DeputySeat.objects.filter(employee=self.deputy).update(employee=None)
        url = reverse('deputy_mining_manager_placement')
        data = reverse('deputy_mining_manager_placement_data')
        self.assertEqual(self.client.get(url).status_code, 403)
        role, _ = Role.objects.get_or_create(code='admin', defaults={'name': 'Администратор'})
        admin = EmployeeAccess.objects.create(
            employee=self.deputy, role=role, access_code='110098', status=EmployeeAccess.Status.ACTIVATED,
        )
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client.get(data).json()['payload']['brigades'], ['1', '2', '3', '4'])
        for board, scope in ((current, ['1', '2']), (future, ['3', '4'])):
            result = self.client.get(data, {'housing': board.pk})
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.json()['payload']['brigades'], scope)
        self.assertFalse(DeputySeat.objects.filter(employee=self.deputy).exists())
        admin.is_active = False
        admin.save(update_fields=['is_active'])
        self.assertEqual(self.client.get(data).status_code, 403)

    def test_deputy_header_identity_uses_own_active_admin_profile_and_photo(self):
        admin_access = EmployeeAccess.objects.create(
            employee=self.deputy, role=Role.objects.create(code='admin', name='Администратор'),
            access_code='110098', status=EmployeeAccess.Status.ACTIVATED,
        )
        with TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            buffer = BytesIO()
            Image.new('RGB', (1, 1)).save(buffer, format='PNG')
            self.deputy.photo.save('avatar.png', SimpleUploadedFile('avatar.png', buffer.getvalue()))
            for route in (
                'deputy_off_equipment', 'deputy_mining_manager_placement',
                'deputy_mining_manager_import', 'deputy_mining_manager_reports',
                'deputy_mining_manager_arrival_roster_routing',
            ):
                with self.subTest(route=route):
                    response = self.client.get(reverse(route))
                    self.assertContains(response, '<em title="Администратор">Администратор</em>', html=True)
                    self.assertContains(response, f'src="{self.deputy.photo.url}"')
                    self.assertEqual(response.context['access'].pk, self.deputy_access.pk)

            admin_access.status = EmployeeAccess.Status.BLOCKED
            admin_access.save(update_fields=['status'])
            self.deputy.photo.storage.delete(self.deputy.photo.name)
            response = self.client.get(reverse('deputy_off_equipment'))
            self.assertContains(response, f'<em title="{self.deputy_role.name}">{self.deputy_role.name}</em>', html=True)
            self.assertContains(response, '<span class="admin-console-avatar" aria-hidden="true">З</span>', html=True)
            self.assertNotContains(response, self.deputy.photo.url)

    def test_deputy_header_identity_shows_signed_observer_without_changing_target(self):
        admin, admin_access = self.create_employee_with_access(
            'Администратор Проверочный', Role.objects.create(code='admin', name='Администратор'),
            phone='+79000000199', access_code='110099',
        )
        url = reverse('deputy_off_equipment')
        token = create_observer_token(actor_access=admin_access, target_access=self.deputy_access)
        response = self.client.get(url, {'observe': token})
        self.assertContains(response, f'<strong title="{admin.full_name}">{admin.full_name}</strong>', html=True)
        self.assertContains(response, '<em title="Администратор">Администратор</em>', html=True)
        self.assertEqual(response.context['access'], self.deputy_access)
        self.assertEqual(response.context['observer_employee'], self.deputy)
        self.assertEqual(self.client.post(url + '?observe=' + token, {}).status_code, 403)
        self.authenticate(self.client, admin_access)
        self.assertRedirects(self.client.get(url), reverse('role_home'), fetch_redirect_response=False)

    def test_deputy_placement_has_compact_header_and_reports_keep_subtitle(self):
        placement = self.client.get(reverse('deputy_mining_manager_placement'), HTTP_HOST='localhost')
        self.assertContains(placement, '<h1>Расстановка</h1>', html=True)
        self.assertNotContains(placement, 'Расстановка сотрудников по технике на две смены.')

        reports = self.client.get(reverse('deputy_mining_manager_reports'), HTTP_HOST='localhost')
        self.assertContains(reports, '<p>История опубликованных расстановок по технике.</p>', html=True)

    def test_deputy_can_submit_bounded_transfer_request_for_oup_review(self):
        haul_specialization = ProductionSpecialization.objects.get(code='haul_truck_driver')
        haul_specialization.access_role = self.driver_role
        haul_specialization.save(update_fields=['access_role'])
        kdm_specialization = ProductionSpecialization.objects.get(code='cargo_kdm_driver')
        generic_driver_position = PersonnelPosition.objects.get(name='Водитель автомобиля грузового')
        candidate = Employee.objects.create(
            full_name='Петров Водитель КДМ',
            work_schedule=WorkSchedule.objects.get(code='schedule_12'), brigade_number=3,
            phone='+79000000020',
            status=Employee.Status.ACTIVE,
            personnel_position=generic_driver_position,
            base_specialization=kdm_specialization,
            position=generic_driver_position.name,
        )
        watch_period = WatchPeriod.objects.create(
            name='Текущая вахта',
            starts_on=timezone.localdate(),
            ends_on=timezone.localdate(),
            is_active=True,
        )
        plan = self.create_draft()

        screen_response = self.client.get(
            f'{reverse("deputy_mining_manager_placement")}?role=driver',
            HTTP_HOST='localhost',
        )
        self.assertContains(screen_response, 'data-temporary-transfer-open', html=False)
        self.assertContains(screen_response, 'data-temporary-transfer-dialog', html=False)
        self.assertContains(screen_response, 'Действует только до конца выбранной текущей вахты.')

        response = self.client.post(
            reverse('deputy_mining_manager_temporary_transfer_request'),
            data=json.dumps({
                'plan_id': plan.id,
                'employee_id': candidate.id,
                'target_specialization_id': haul_specialization.id,
                'watch_period_id': watch_period.id,
                'reason': 'Подмена на самосвале',
            }),
            content_type='application/json',
            HTTP_HOST='localhost',
        )

        self.assertEqual(response.status_code, 200, response.content)
        transfer = TemporaryWorkTransfer.objects.get(employee=candidate)
        self.assertEqual(transfer.status, TemporaryWorkTransfer.Status.REQUESTED)
        self.assertEqual(transfer.target_specialization, haul_specialization)
        self.assertEqual(transfer.requested_by, self.deputy)
        self.assertEqual(transfer.effective_to, watch_period.ends_on)

    def test_deputy_manifest_is_installable_landscape_pwa(self):
        response = Client().get(
            reverse('deputy_mining_manager_manifest'),
            HTTP_HOST='localhost',
        )
        manifest = json.loads(response.content.decode('utf-8'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/manifest+json; charset=utf-8')
        self.assertEqual(response['Cache-Control'], 'no-cache')
        self.assertEqual(response['X-Content-Type-Options'], 'nosniff')
        self.assertEqual(manifest['id'], reverse('deputy_mining_manager_placement'))
        self.assertEqual(manifest['start_url'], reverse('deputy_mining_manager_placement'))
        self.assertEqual(manifest['scope'], '/deputy-mining-manager/')
        self.assertEqual(manifest['display'], 'standalone')
        self.assertEqual(manifest['orientation'], 'landscape')
        self.assertTrue(any(icon.get('sizes') == '192x192' for icon in manifest['icons']))
        self.assertTrue(any(icon.get('sizes') == '512x512' for icon in manifest['icons']))
        self.assertTrue(any(icon.get('purpose') == 'maskable' for icon in manifest['icons']))
        self.assertEqual(
            {shortcut['url'] for shortcut in manifest['shortcuts']},
            {
                reverse('deputy_mining_manager_placement'),
                reverse('deputy_mining_manager_reports'),
            },
        )

    def test_deputy_pwa_icons_have_declared_dimensions(self):
        icon_root = Path(__file__).resolve().parents[1] / 'static' / 'img' / 'pwa'
        expected_sizes = {
            'deputy-mining-manager-180.png': (180, 180),
            'deputy-mining-manager-192.png': (192, 192),
            'deputy-mining-manager-512.png': (512, 512),
            'deputy-mining-manager-maskable-512.png': (512, 512),
        }

        for filename, expected_size in expected_sizes.items():
            with self.subTest(filename=filename):
                with Image.open(icon_root / filename) as icon:
                    self.assertEqual(icon.size, expected_size)
                    self.assertEqual(icon.format, 'PNG')

        manifest_response = Client().get(
            reverse('deputy_mining_manager_manifest'),
            HTTP_HOST='localhost',
        )
        manifest = json.loads(manifest_response.content.decode('utf-8'))
        for icon in manifest['icons']:
            with self.subTest(manifest_icon=icon['src']):
                static_path = urlsplit(icon['src']).path.removeprefix('/static/')
                resolved_path = finders.find(static_path)
                self.assertIsNotNone(resolved_path)
                declared_size = tuple(int(value) for value in icon['sizes'].split('x'))
                with Image.open(resolved_path) as image:
                    self.assertEqual(image.size, declared_size)

    def test_deputy_service_worker_keeps_planning_data_network_only(self):
        response = Client().get(
            reverse('deputy_mining_manager_service_worker'),
            HTTP_HOST='localhost',
        )
        script = response.content.decode('utf-8')
        core_assets = script.split('const CORE_ASSETS = [', 1)[1].split('];', 1)[0]

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/javascript; charset=utf-8')
        self.assertEqual(response['Cache-Control'], 'no-cache')
        self.assertEqual(response['Service-Worker-Allowed'], '/deputy-mining-manager/')
        self.assertEqual(response['X-Content-Type-Options'], 'nosniff')
        self.assertIn('deputy-mining-manager-desktop-shell-', script)
        self.assertIn(
            'const CACHE_NAME = "deputy-mining-manager-desktop-shell-v31";',
            script,
        )
        self.assertIn('/static/js/role-readonly.js', script)
        self.assertIn('key.startsWith(CACHE_PREFIX) && key !== CACHE_NAME', script)
        self.assertIn('removeCachedPlanningDocuments()', script)
        self.assertIn('LEGACY_ROOT_FALLBACK_URL', script)
        self.assertIn('cacheName.startsWith(LEGACY_CACHE_PREFIX)', script)
        self.assertIn('cachedHtml.includes("data-deputy-planning-root")', script)
        self.assertIn('if (request.method !== "GET") return;', script)
        self.assertIn('networkOnlyNavigation(request)', script)
        self.assertIn('STATIC_ASSET_PATHS.has(url.pathname)', script)
        self.assertIn('networkFirstStatic(request)', script)
        self.assertIn('const cacheKey = canonicalStaticRequest(request);', script)
        self.assertIn('`${url.origin}${url.pathname}${url.search}`', script)
        self.assertNotIn('ignoreSearch', script)
        self.assertIn('fetch(request, { cache: "no-store" })', script)
        self.assertNotIn('cacheFirst(request)', script)
        self.assertIn('Для работы с расстановкой требуется сеть.', script)
        self.assertIn('SKIP_WAITING', script)
        self.assertIn('GET_VERSION', script)
        self.assertIn('/static/css/deputy-mining-manager-v3.css', core_assets)
        self.assertIn('/static/js/deputy-mining-manager-v3.js', core_assets)
        self.assertIn('/static/css/deputy-placement-phone.css', core_assets)
        self.assertIn('/static/js/deputy-placement-phone.js', core_assets)
        self.assertIn('/static/js/deputy-secondary-crew.js', core_assets)
        self.assertIn('/static/js/deputy-crew-image.js', core_assets)
        self.assertIn('/static/js/deputy-mining-manager-pwa-v1.js', core_assets)
        self.assertIn('/static/img/equipment/truck-green.png', core_assets)
        self.assertIn('/static/img/equipment/excavator-green.png', core_assets)
        self.assertNotIn('"/deputy-mining-manager/"', core_assets)
        self.assertNotIn('/reports/', core_assets)
        self.assertNotIn('/slot/', core_assets)
        self.assertNotIn('/publish/', core_assets)
        self.assertNotIn('/media/', core_assets)

        for static_url in re.findall(r'"(/static/[^"?]+)"', core_assets):
            with self.subTest(core_asset=static_url):
                self.assertIsNotNone(finders.find(static_url.removeprefix('/static/')))

    def test_deputy_pwa_registration_updates_without_forced_page_reload(self):
        registration_script = (
            Path(__file__).resolve().parents[1]
            / 'static'
            / 'js'
            / 'deputy-mining-manager-pwa-v1.js'
        ).read_text(encoding='utf-8')

        self.assertIn('navigator.serviceWorker.register(WORKER_URL, { scope: PWA_SCOPE })', registration_script)
        self.assertIn(
            f'var WORKER_URL = "{reverse("deputy_mining_manager_service_worker")}";',
            registration_script,
        )
        self.assertIn(
            f'var APP_PATH_PREFIX = "{reverse("deputy_mining_manager_placement")}";',
            registration_script,
        )
        self.assertIn('meta[name="role-app-scope"]', registration_script)
        self.assertIn('registrationRef.update()', registration_script)
        self.assertIn('visibilitychange', registration_script)
        self.assertIn('window.addEventListener("focus"', registration_script)
        self.assertIn('window.addEventListener("online"', registration_script)
        self.assertIn('SKIP_WAITING', registration_script)
        self.assertIn('removeCachedPlanningDocuments()', registration_script)
        self.assertNotIn('/mining-master/assignments/', registration_script)
        self.assertNotIn('controllerchange', registration_script)
        self.assertNotIn('location.reload', registration_script)

    def test_deputy_layout_uses_shared_compact_header_and_balanced_columns(self):
        stylesheet = (
            Path(__file__).resolve().parents[1]
            / 'static'
            / 'css'
            / 'deputy-mining-manager-v3.css'
        ).read_text(encoding='utf-8')

        self.assertIn('--admin-console-header-height: 64px;', stylesheet)
        self.assertIn('--admin-console-header-height: 119px;', stylesheet)
        self.assertIn(
            'grid-template-columns: 36px 64px;',
            stylesheet,
        )
        self.assertIn(
            '.deputy-shell .admin-theme-button { width: 36px; min-width: 36px; }',
            stylesheet,
        )
        self.assertIn('grid-template-columns: repeat(3, minmax(0, 1fr));', stylesheet)
        self.assertIn(
            'top: calc(var(--admin-console-header-height) + 16px);',
            stylesheet,
        )
        self.assertIn(
            'height: calc((100dvh / var(--admin-interface-scale)) - var(--admin-console-header-height));',
            stylesheet,
        )

        header_template = (
            Path(__file__).resolve().parents[1]
            / 'templates'
            / 'includes'
            / 'deputy_mining_manager_header.html'
        ).read_text(encoding='utf-8')
        self.assertIn('data-theme-icon="sun"', header_template)
        self.assertIn('<p>{{ screen_subtitle|default:', header_template)
        self.assertNotRegex(
            header_template,
            r'<button\b[^>]*data-admin-theme-toggle[^>]*>\s*\S+.*?</button>',
        )
        self.assertIn(
            'grid-template-columns: clamp(360px, 21vw, 400px) minmax(0, 1fr);',
            stylesheet,
        )
        self.assertRegex(
            stylesheet,
            r'\.deputy-assignment-table th:first-child\s*\{\s*width:\s*24%;',
        )
        self.assertRegex(
            stylesheet,
            r'\.deputy-assignment-table th:not\(:first-child\)\s*\{\s*width:\s*38%;',
        )

    def test_admin_repair_actions_reach_truck_and_excavator_boards(self):
        admin_role = Role.objects.create(code='admin', name='Администратор')
        _, access = self.create_employee_with_access(
            'Администратор тестовый', admin_role, phone='+79000000099', access_code='110099',
        )
        admin = Client()
        self.authenticate(admin, access)
        excavator = Equipment.objects.create(
            equipment_type=EquipmentType.objects.create(name='Экскаватор'), garage_number='Э-01',
        )
        catalog = reverse('system_admin_reference_detail', args=['equipment'])
        board = reverse('deputy_mining_manager_placement')
        for machine, role in ((self.truck_1, self.driver_role), (excavator, self.excavator_role)):
            for action, marked in (('start_repair', True), ('finish_repair', False)):
                with self.subTest(role=role.code, action=action):
                    response = admin.post(f'{catalog}?edit={machine.pk}', {
                        'action': action, 'record_id': machine.pk,
                    }, HTTP_HOST='localhost')
                    self.assertEqual(response.status_code, 302)
                    response = self.client.get(board, {'role': role.code}, HTTP_HOST='localhost')
                    self.assertEqual(response.status_code, 200)
                    rows = response.context['planning_payload']['rows']
                    flags = {row['equipment']['id']: row['equipment']['is_in_repair'] for row in rows}
                    self.assertEqual(flags[machine.pk], marked)
                    self.assertFalse(any(flag for pk, flag in flags.items() if pk != machine.pk))

    def test_repair_marks_the_machine_without_losing_or_blocking_assignments(self):
        from .deputy_views import build_crew_plan_payload

        plan = self.create_draft()
        original = build_crew_plan_payload(plan, deputy=self.deputy)
        Equipment.objects.filter(pk=self.truck_1.pk).update(is_in_repair=True)
        marked = build_crew_plan_payload(plan, deputy=self.deputy)
        self.assertEqual(original['summary'], marked['summary'])
        self.assertEqual(original['rows'][0]['slots'], marked['rows'][0]['slots'])
        self.assertEqual(marked['rows'][0]['equipment']['status_label'], 'В ремонте')
        self.assertTrue(marked['rows'][0]['equipment']['is_in_repair'])
        self.assertFalse(marked['rows'][1]['equipment']['is_in_repair'])
        other, _ = self.create_employee_with_access(
            'Водитель ночной смены', self.driver_role, phone='+79000104101', access_code='620021',
        )
        _, plan = self.autosave_slot(plan, equipment=self.truck_1, shift_type=WorkShiftType.SHIFT_2, employee=other)
        Equipment.objects.filter(pk=self.truck_1.pk).update(is_in_repair=False)
        restored = build_crew_plan_payload(plan, deputy=self.deputy)
        self.assertFalse(restored['rows'][0]['equipment']['is_in_repair'])
        self.assertEqual(restored['rows'][0]['equipment']['status_label'], '')
        self.assertEqual({s['employee']['id'] for s in restored['rows'][0]['slots']}, {self.driver.pk, other.pk})
        self.original_assignment.refresh_from_db()
        self.assertEqual(self.original_assignment.employee_id, self.driver.pk)
        self.assertEqual(self.original_assignment.equipment_id, self.truck_1.pk)
        self.assertIsNone(self.original_assignment.ended_at)

    def test_get_board_builds_driver_plan_with_day_and_night_slots(self):
        response = self.client.get(
            reverse('deputy_mining_manager_placement'),
            HTTP_HOST='localhost',
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'assignments/deputy_mining_manager_placement.html')
        payload = response.context['planning_payload']
        self.assertEqual(payload['role']['code'], 'driver')
        self.assertEqual(payload['summary']['equipment_total'], 2)
        self.assertEqual(payload['summary']['assigned_count'], 1)
        self.assertEqual(payload['summary']['unfilled_count'], 3)
        self.assertEqual(len(payload['rows']), 2)
        self.assertTrue(all(len(row['slots']) == 2 for row in payload['rows']))
        self.assertEqual(
            payload['endpoints']['export'],
            reverse('deputy_mining_manager_export', args=[payload['plan']['id']]),
        )
        self.assertContains(response, 'data-copy-crew-image', count=1)
        self.assertContains(response, 'Своя техника без ПРМ и тестовых машин')
        self.assertContains(response, 'data-export-excel="own"', count=1)
        self.assertContains(response, 'data-export-excel="contractors"', count=1)

    def test_board_and_excel_use_natural_equipment_number_order(self):
        self.truck_1.garage_number = '10'
        self.truck_1.save(update_fields=['garage_number'])
        self.truck_2.garage_number = '2'
        self.truck_2.save(update_fields=['garage_number'])

        response = self.client.get(
            reverse('deputy_mining_manager_placement'),
            HTTP_HOST='localhost',
        )
        payload = response.context['planning_payload']
        self.assertEqual(
            [row['equipment']['label'] for row in payload['rows']],
            ['2', '10'],
        )

        export_response = self.client.get(
            payload['endpoints']['export'],
            HTTP_HOST='localhost',
        )
        sheet = load_workbook(BytesIO(export_response.content))['Расстановка']
        self.assertEqual(
            [sheet.cell(row_index, 2).value for row_index in range(3, sheet.max_row + 1)],
            ['2', '10'],
        )

    def test_excel_groups_truck_models_without_changing_board_order_or_shift(self):
        from .crew_excel_import import read_crew_excel
        from .deputy_views import build_crew_plan_payload

        self.truck_1.garage_number = '10'
        self.truck_1.save(update_fields=['garage_number'])
        self.truck_2.garage_number = '2'
        self.truck_2.save(update_fields=['garage_number'])
        for number, name in (('1', 'NHL'), ('11', 'NTE 200'), ('3', 'BelAZ 7513D'),
                             ('4', ''), ('5', 'БелАЗ / NHL'), ('6', 'Прочая модель')):
            model = EquipmentModel.objects.create(equipment_type=self.truck_type, name=name) if name else None
            Equipment.objects.create(equipment_type=self.truck_type, model=model, garage_number=number,
                                     is_in_repair=number == '1')
        plan = self.create_draft()
        plan.slots.filter(equipment__garage_number='1', shift_type='night').update(reported_employee=self.deputy)
        url = reverse('deputy_mining_manager_export', args=[plan.pk])
        for options in ({}, {'contractors': '1'}):
            with self.subTest(options=options):
                content = self.client.get(url, options).content
                sheet = load_workbook(BytesIO(content)).active
                rows = list(sheet.iter_rows(min_row=3, values_only=True))
                self.assertEqual([row[:2] for row in rows], [
                    ('Самосвал БелАЗ', '2'), ('Самосвал БелАЗ', '3'), ('Самосвал БелАЗ', '10'),
                    ('Самосвал NHL · ремонт', '1'), ('Самосвал NHL', '11'),
                    ('Самосвал', '4'), ('Самосвал', '5'), ('Самосвал', '6'),
                ])
                for i in range(3, 11):
                    for cell in sheet[i]:
                        self.assertEqual(cell.border.top.style, 'medium' if i in (3, 6, 7, 8) else 'thin')
                        self.assertEqual(cell.border.bottom.style, 'medium' if i in (5, 6, 7, 10) else 'thin')
                        self.assertEqual(cell.border.left.style, 'medium' if cell.column == 1 else 'thin')
                        self.assertEqual(cell.border.right.style, 'medium' if cell.column == 4 else 'thin')
                self.assertEqual(sheet['A6'].fill.fgColor.rgb, 'FFFFF1C4')
                grouped, _ = read_crew_excel(content, allow_export=True)
                self.assertEqual([(r.number, r.shift, r.value) for r in grouped['driver']], [
                    ('10', 'day', 'Иванов С.П.'), ('1', 'night', 'Заместитель Н.У.'),
                ])
        payload = build_crew_plan_payload(plan, deputy=self.deputy)
        self.assertEqual([row['equipment']['label'] for row in payload['rows']],
                         ['1', '2', '3', '4', '5', '6', '10', '11'])
        self.assertEqual({row['equipment']['type_label'] for row in payload['rows']}, {'Самосвал'})

    def test_excel_export_all_categories_from_any_tab_without_creating_plans(self):
        from .crew_excel_import import read_crew_excel

        self._add_tractor()
        call_command('prepare_deputy_fleet')
        machine = Equipment.objects.create(equipment_type=EquipmentType.objects.create(name='Экскаватор'),
                                           garage_number='Экскаватор № 1')
        operator, _ = self.create_employee_with_access(
            'Машинист Александр Викторович', self.excavator_role, phone='+79000000012',
            access_code='210012', position='Машинист экскаватора',
        )
        excavators, _ = get_or_create_crew_draft(role=self.excavator_role, actor=self.deputy)
        excavators.slots.filter(equipment=machine, shift_type='night').update(employee=operator)
        self.assertFalse(CrewPlan.objects.filter(role=self.driver_role).exists())
        before = list(CrewPlanSlot.objects.order_by('pk').values())
        response = self.client.get(reverse('deputy_mining_manager_export', args=[excavators.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(CrewPlan.objects.count(), 1)
        self.assertEqual(list(CrewPlanSlot.objects.order_by('pk').values()), before)
        workbook = load_workbook(BytesIO(response.content))
        self.assertEqual(workbook.sheetnames, ['Расстановка'])
        sheet = workbook.active
        rows = list(sheet.iter_rows(min_row=3, values_only=True))
        self.assertEqual(list(dict.fromkeys(r[0] for r in rows)), [
            'Экскаватор', 'Планировщик', 'Бульдозер', 'Колёсный бульдозер', 'Автогрейдер',
            'КДМ', 'Вахтовый автобус', 'Каток', 'Тягач', 'Самосвал БелАЗ',
        ])
        url = reverse('deputy_mining_manager_export', args=[excavators.pk])
        full = self.client.get(url, {'contractors': '1'})
        self.assertEqual(list(load_workbook(BytesIO(full.content)).active.iter_rows(
            min_row=3, values_only=True)), rows)
        image = self.client.get(url, {'format': 'image'}).json()
        self.assertEqual(
            [(r['type'], r['number'] or None, r['day'] or None, r['night'] or None) for r in image['rows']],
            rows,
        )
        self.assertEqual(len(rows), len({r[:2] for r in rows}))
        own = Equipment.objects.filter(is_active=True, is_own=True).exclude(equipment_type__name='ПРМ')
        self.assertEqual(len(rows), own.count())
        self.assertEqual(sheet.auto_filter.ref, f'A2:D{len(rows) + 2}')
        self.assertEqual(sheet.max_column, 4)
        self.assertEqual(sum(bool(name) for row in rows for name in row[2:]), 2)
        self.assertIn(('Тягач', '53'), [r[:2] for r in rows])
        self.assertIn(('Вахтовый автобус', '007'), [r[:2] for r in rows])
        grouped, _ = read_crew_excel(response.content, allow_export=True)
        self.assertEqual(set(grouped), {'driver', 'excavator_operator'})
        self.assertEqual(grouped['driver'][0].value, 'Иванов С.П.')
        self.assertEqual(grouped['driver'][0].shift, 'day')
        self.assertEqual(grouped['excavator_operator'][0].number, '1')
        self.assertEqual(grouped['excavator_operator'][0].shift, 'night')
        self.assertEqual(grouped['excavator_operator'][0].value, 'Машинист А.В.')
        trucks = self.create_draft()
        from_trucks = self.client.get(reverse('deputy_mining_manager_export', args=[trucks.pk]))
        self.assertEqual(list(load_workbook(BytesIO(from_trucks.content)).active.iter_rows(
            min_row=3, values_only=True)), rows)
        trucks.slots.filter(employee=self.driver).update(employee=None)
        again = self.client.get(reverse('deputy_mining_manager_export', args=[excavators.pk]))
        self.assertNotIn('driver', read_crew_excel(again.content, allow_export=True)[0])

    def test_prm_tab_keeps_its_crew_but_both_excel_exports_and_max_skip_prm(self):
        call_command('prepare_deputy_fleet')
        Equipment.objects.create(equipment_type=self.truck_type, garage_number='035')
        Equipment.objects.create(
            equipment_type=EquipmentType.objects.get(name='ПРМ'), garage_number='036', is_own=False,
        )
        plan, _ = get_or_create_crew_draft(role='crew_prm', actor=self.deputy)
        slot = plan.slots.get(equipment__garage_number='035', shift_type='day')
        slot.employee = self.deputy
        slot.save(update_fields=['employee'])
        page = self.client.get(reverse('deputy_mining_manager_placement_data'), {'role': 'crew_prm'})
        payload = page.json()['payload']
        machine = next(row for row in payload['rows'] if row['equipment']['id'] == slot.equipment_id)
        day = next(s for s in machine['slots'] if s['shift_type'] == 'day')
        self.assertEqual(day['employee']['id'], self.deputy.pk)
        before = list(CrewPlanSlot.objects.order_by('pk').values())
        url = payload['endpoints']['export']
        for query in ({}, {'contractors': '1'}, {'format': 'image'}):
            with self.subTest(query=query):
                response = self.client.get(url, query)
                self.assertEqual(response.status_code, 200)
                if query.get('format') == 'image':
                    machines = [(r['type'], r['number']) for r in response.json()['rows']]
                else:
                    sheet = load_workbook(BytesIO(response.content)).active
                    machines = [r[:2] for r in sheet.iter_rows(min_row=3, values_only=True)]
                self.assertNotIn('ПРМ', {kind for kind, _ in machines})
                self.assertIn(('Самосвал', '035'), machines)
        self.assertEqual(list(CrewPlanSlot.objects.order_by('pk').values()), before)

    def test_excel_fleet_excludes_test_machines_and_only_adds_contractors_on_request(self):
        excavator = EquipmentType.objects.create(name='Экскаватор')
        for number in ('ЭКС-99', 'Экс 99', 'Экскаватор № 99', '99', '199'):
            Equipment.objects.create(equipment_type=excavator, garage_number=number)
        for number in ('ТЕСТ-1', 'тест 1', '99', '101'):
            Equipment.objects.create(equipment_type=self.truck_type, garage_number=number)
        organization = ContractorOrganization.objects.create(name='Подрядчик')
        # Legacy imports can carry a contractor even when the ownership flag is stale.
        Equipment.objects.create(
            equipment_type=self.truck_type, garage_number='200', is_own=True, contractor_organization=organization,
        )
        Equipment.objects.create(equipment_type=excavator, garage_number='201', is_own=False)
        plan = self.create_draft()
        plan.slots.filter(equipment__garage_number='ТЕСТ-1', shift_type='night').update(secondary_employee=self.driver)
        before = list(CrewPlanSlot.objects.order_by('pk').values())
        url = reverse('deputy_mining_manager_export', args=[plan.pk])
        expected = {('Самосвал БелАЗ', 'Т-01'), ('Самосвал БелАЗ', 'Т-02'), ('Самосвал', '99'),
                    ('Самосвал', '101'), ('Экскаватор', '199')}
        for query in ({}, {'contractors': '1'}, {'contractors': '0'}, {'contractors': 'unexpected'}):
            with self.subTest(query=query):
                response = self.client.get(url, query)
                rows = list(load_workbook(BytesIO(response.content)).active.iter_rows(min_row=3, values_only=True))
                extra = {('Самосвал', '200'), ('Экскаватор', '201')} if query.get('contractors') == '1' else set()
                self.assertCountEqual([row[:2] for row in rows], expected | extra)
                self.assertIn('crew_plan_with_contractors_' if extra else 'crew_plan_own_', response['Content-Disposition'])
        secondary = reverse('deputy_secondary_crew', args=[plan.pk])
        self.assertIn('ТЕСТ-1', [row['number'] for row in self.client.get(secondary).json()['rows']])
        report = self.client.get(secondary, {'format': 'xlsx'})
        self.assertEqual(list(load_workbook(BytesIO(report.content)).active.values)[2:], [])
        self.assertEqual(list(CrewPlanSlot.objects.order_by('pk').values()), before)

    def test_excel_export_only_own_equipment_in_current_and_incoming_plans(self):
        contractor = ContractorOrganization.objects.create(name='Тестовый подрядчик')
        truck = Equipment.objects.create(
            equipment_type=self.truck_type, garage_number='Т-03',
            is_own=False, contractor_organization=contractor,
        )
        _, board, person, _, _, _ = self.housing_workspaces()
        current = self.create_draft()
        incoming = self.housing_plan(board)
        incoming.slots.filter(equipment=truck, shift_type='night').update(reported_employee=person)
        # This category has no saved plan and is added in memory during export.
        Equipment.objects.create(
            equipment_type=EquipmentType.objects.create(name='Экскаватор'), garage_number='17',
            is_own=False, contractor_organization=contractor,
        )
        for plan in (current, incoming):
            with self.subTest(status=plan.status):
                self.assertEqual(plan.slots.filter(equipment=truck).count(), 2)
                response = self.client.get(reverse('deputy_mining_manager_export', args=[plan.pk]))
                self.assertEqual(response.status_code, 200)
                sheet = load_workbook(BytesIO(response.content)).active
                rows = list(sheet.iter_rows(min_row=3, values_only=True))
                self.assertEqual([row[:2] for row in rows], [('Самосвал БелАЗ', 'Т-01'), ('Самосвал БелАЗ', 'Т-02')])
                self.assertEqual(rows[1][2:], (None, None))
                full = self.client.get(reverse('deputy_mining_manager_export', args=[plan.pk]), {'contractors': '1'})
                all_rows = list(load_workbook(BytesIO(full.content)).active.iter_rows(min_row=3, values_only=True))
                self.assertIn(('Самосвал', 'Т-03'), [row[:2] for row in all_rows])
                self.assertIn(('Экскаватор', '17'), [row[:2] for row in all_rows])
                self.assertEqual(plan.slots.filter(equipment=truck).count(), 2)
        self.assertEqual(incoming.slots.get(equipment=truck, shift_type='night').reported_employee_id, person.pk)
        response = self.client.get(reverse('deputy_mining_manager_placement_data'), {'housing': board.pk, 'role': 'driver'})
        self.assertIn(truck.id, [row['equipment']['id'] for row in response.json()['payload']['rows']])

    def test_excel_export_only_own_equipment_in_published_and_archive(self):
        truck = Equipment.objects.create(
            equipment_type=self.truck_type, garage_number='Т-03', is_own=False,
            contractor_organization=ContractorOrganization.objects.create(name='Тестовый подрядчик'),
        )
        plan = self.create_draft()
        self.publish(plan)
        for status in (CrewPlanStatus.PUBLISHED, CrewPlanStatus.SUPERSEDED):
            with self.subTest(status=status):
                if status == CrewPlanStatus.SUPERSEDED:
                    CrewPlan.objects.filter(pk=plan.pk).update(status=status)
                response = self.client.get(reverse('deputy_mining_manager_export', args=[plan.pk]))
                sheet = load_workbook(BytesIO(response.content)).active
                self.assertEqual([row[1].value for row in sheet.iter_rows(min_row=3)], ['Т-01', 'Т-02'])
                self.assertEqual(plan.slots.filter(equipment=truck).count(), 2)

    def test_excel_export_separates_housing_from_current_and_other_arrivals(self):
        from .crew_excel_import import read_crew_excel

        _, board, incoming, _, _, _ = self.housing_workspaces()
        current = self.create_draft()
        prepared = self.housing_plan(board)
        prepared.slots.filter(equipment=self.truck_2, shift_type='night').update(employee=incoming)
        Equipment.objects.create(equipment_type=EquipmentType.objects.create(name='Экскаватор'), garage_number='3')
        other, _ = get_or_create_crew_draft(role=self.excavator_role, actor=self.deputy)
        other.slots.filter(shift_type='day').update(reported_employee=self.driver)
        response = self.client.get(reverse('deputy_mining_manager_export', args=[prepared.pk]))
        grouped, _ = read_crew_excel(response.content, allow_export=True)
        self.assertEqual(list(grouped), ['driver'])
        self.assertEqual(len(grouped['driver']), 1)
        self.assertEqual(grouped['driver'][0].value, 'Входящий Т.В.')
        sheet = load_workbook(BytesIO(response.content)).active
        self.assertEqual(sheet['A3'].value, 'Экскаватор')
        self.assertIsNone(sheet['C3'].value)
        self.assertEqual(CrewPlan.objects.filter(housing_preparation=board).count(), 1)
        daily = self.client.get(reverse('deputy_mining_manager_export', args=[current.pk]))
        grouped, _ = read_crew_excel(daily.content, allow_export=True)
        self.assertEqual(len(grouped['driver']), 1)
        self.assertEqual(grouped['driver'][0].value, 'Иванов С.П.')
        self.assertEqual(grouped['excavator_operator'][0].value, 'Иванов С.П.')

    def test_excel_export_published_excludes_pending_edits_and_unrelated_dates(self):
        published = self.create_draft()
        self.publish(published)
        machine = Equipment.objects.create(equipment_type=EquipmentType.objects.create(name='Экскаватор'),
                                           garage_number='3')
        for delta, status, revision in ((0, CrewPlanStatus.PUBLISHED, 1), (0, CrewPlanStatus.DRAFT, 2),
                                        (-1, CrewPlanStatus.PUBLISHED, 1)):
            plan = CrewPlan.objects.create(work_date=published.work_date + timedelta(days=delta),
                                           role=self.excavator_role, status=status, revision=revision)
            CrewPlanSlot.objects.create(plan=plan, equipment=machine, shift_type='night',
                                        employee=self.driver if delta or revision == 2 else None)
        response = self.client.get(reverse('deputy_mining_manager_export', args=[published.pk]))
        sheet = load_workbook(BytesIO(response.content)).active
        self.assertEqual(sheet.max_row, 5)
        self.assertEqual(sheet['A3'].value, 'Экскаватор')
        self.assertIsNone(sheet['D3'].value)

    def test_excel_export_after_publication_keeps_unopened_fleet_and_excludes_other_drafts(self):
        plan = self.create_draft()
        self.publish(plan)
        call_command('prepare_deputy_fleet')
        bus, _ = get_or_create_crew_draft(role='crew_bus', actor=self.deputy)
        bus.slots.filter(shift_type='day').update(reported_employee=self.driver)
        response = self.client.get(reverse('deputy_mining_manager_export', args=[plan.pk]))
        sheet = load_workbook(BytesIO(response.content)).active
        rows = list(sheet.iter_rows(min_row=3, values_only=True))
        self.assertIn('Опубликован', sheet.parent.properties.contentStatus)
        self.assertIn(('Каток', None), [r[:2] for r in rows])
        self.assertEqual([r[2] for r in rows if r[0] == 'Вахтовый автобус'], [None] * 3)
        self.assertFalse(CrewPlan.objects.filter(role__code='crew_roller').exists())

    def test_excel_export_archive_uses_only_revisions_published_at_that_time(self):
        point = timezone.now()
        day = production_work_date() - timedelta(days=1)
        plan = CrewPlan.objects.create(work_date=day, role=self.driver_role, status=CrewPlanStatus.SUPERSEDED,
                                       published_at=point)
        machine = Equipment.objects.create(equipment_type=EquipmentType.objects.create(name='Экскаватор'),
                                           garage_number='3')
        for revision, delta, status in ((1, -1, CrewPlanStatus.SUPERSEDED), (2, 1, CrewPlanStatus.PUBLISHED)):
            other = CrewPlan.objects.create(
                work_date=day, role=self.excavator_role, status=status, revision=revision,
                published_at=point + timedelta(minutes=delta),
            )
            CrewPlanSlot.objects.create(plan=other, equipment=machine, shift_type='night',
                                        reported_employee=self.driver if revision == 1 else None)
        response = self.client.get(reverse('deputy_mining_manager_export', args=[plan.pk]))
        sheet = load_workbook(BytesIO(response.content)).active
        self.assertEqual(sheet.max_row, 3)
        self.assertEqual(sheet['D3'].value, 'Иванов С.П.')

    def test_previous_watch_import_recognizes_plural_tab_labels_in_compact_reports(self):
        from .crew_excel_import import read_crew_excel

        workbook = Workbook()
        sheet = workbook.active
        sheet.title = 'Расстановка'
        sheet.append([production_work_date()])
        sheet.append(['№', 'Вид техники', 'День', 'Ночь'])
        sheet.append(['10', 'Самосвалы', self.driver.full_name, None])
        sheet.append([None, 'Каток', None, None])
        sheet.append(['01', 'Экскаваторы\nВ РЕМОНТЕ', None, 'Иванов Пётр Сергеевич'])
        data = BytesIO()
        workbook.save(data)
        rows, _ = read_crew_excel(data.getvalue(), allow_export=True)
        self.assertEqual([(k, v.number, v.shift) for k in rows for v in rows[k]], [
            ('driver', '10', 'day'), ('excavator_operator', '01', 'night'),
        ])

    def test_previous_watch_keeps_paired_and_secondary_only_seats_from_both_print_layouts(self):
        from .crew_excel_import import read_crew_excel
        from .housing_crew_excel import _exported_people

        for repair, assistant, trainee in (
            (' · ремонт', 'Помощник: ', 'Стажёр: '),
            ('\nВ РЕМОНТЕ', 'Помощник машиниста:\n', 'Стажёр:\n'),
        ):
            with self.subTest(repair=repair):
                workbook = Workbook()
                sheet = workbook.active
                sheet.title = 'Расстановка'
                sheet.append([production_work_date()])
                sheet.append(['Вид техники', '№', 'День', 'Ночь'])
                sheet.append(['Экскаватор' + repair, '2', 'Иванов И.И.\n' + assistant + 'Петров П.П.', None])
                sheet.append(['Тягач', '53', None, trainee + 'Сидоров С.С.'])
                data = BytesIO()
                workbook.save(data)
                groups, _ = read_crew_excel(data.getvalue(), allow_export=True)
                self.assertEqual(_exported_people(groups['excavator_operator'][0].value), ['Иванов И.И.', 'Петров П.П.'])
                self.assertEqual(_exported_people(groups['crew_tractor'][0].value), ['', 'Сидоров С.С.'])

    def test_previous_watch_import_keeps_single_category_export_compatibility(self):
        from .crew_excel_import import read_crew_excel

        workbook = Workbook()
        sheet = workbook.active
        sheet['A3'] = 'Категория: Самосвалы'
        sheet['A7'], sheet['C7'], sheet['D7'] = 'Техника', 'Первая смена', 'Вторая смена'
        sheet['A8'], sheet['B8'], sheet['C8'] = 'Т-01', 'БелАЗ', self.driver.full_name
        data = BytesIO()
        workbook.save(data)
        rows, _ = read_crew_excel(data.getvalue(), allow_export=True)
        self.assertEqual(list(rows), ['driver'])
        self.assertEqual(rows['driver'][0].number, 'Т-01')

    def test_previous_watch_import_keeps_previous_all_equipment_export(self):
        from .crew_excel_import import read_crew_excel

        workbook = Workbook()
        sheet = workbook.active
        sheet['A3'] = 'Все виды техники'
        sheet['A7'], sheet['B7'] = 'Техника', 'Вид техники'
        sheet['C7'], sheet['D7'] = 'Первая смена', 'Вторая смена'
        sheet.append(['01', 'Самосвалы', self.driver.full_name, 'Не назначен'])
        sheet.append(['01', 'Экскаваторы', 'Не назначен', 'Иванов Пётр Сергеевич'])
        data = BytesIO()
        workbook.save(data)
        rows, _ = read_crew_excel(data.getvalue(), allow_export=True)
        self.assertEqual([(key, slot.address, slot.shift) for key in rows for slot in rows[key]], [
            ('driver', 'C8', 'day'), ('excavator_operator', 'D9', 'night'),
        ])

    def test_repair_export_prints_status_and_fixed_local_time_without_changing_assignments(self):
        from .crew_excel_import import read_crew_excel

        contractor = Equipment.objects.create(
            equipment_type=EquipmentType.objects.create(name='Экскаватор'), garage_number='17',
            is_own=False, contractor_organization=ContractorOrganization.objects.create(name='Подрядчик'),
            is_in_repair=True,
        )
        plan = self.create_draft()
        url = reverse('deputy_mining_manager_export', args=[plan.pk])
        before = list(plan.slots.order_by('pk').values())
        Equipment.objects.filter(pk=self.truck_1.pk).update(is_in_repair=True)
        generated = datetime(2027, 1, 13, 23, 58, 42, tzinfo=ZoneInfo('Asia/Vladivostok'))
        for include in (False, True):
            with self.subTest(contractors=include), patch('assignments.deputy_views.business_localtime', return_value=generated):
                response = self.client.get(url, {'contractors': '1'} if include else {})
                sheet = load_workbook(BytesIO(response.content)).active
                self.assertEqual(sheet['A1'].value.date(), plan.work_date)
                self.assertEqual(sheet['D1'].value, datetime(2027, 1, 13, 23, 58))
                self.assertIn('Выгружено', sheet['D1'].number_format)
                self.assertEqual(sheet['D1'].alignment.horizontal, 'right')
                self.assertEqual(sheet.print_title_rows, '$1:$2')
                self.assertFalse(sheet.page_setup.blackAndWhite)
                self.assertEqual(sheet.max_row, 5 if include else 4)
                truck = 4 if include else 3
                self.assertEqual(sheet[f'A{truck}'].value, 'Самосвал БелАЗ · ремонт')
                self.assertEqual(sheet[f'C{truck}'].value, 'Иванов С.П.')
                self.assertIsNone(sheet[f'D{truck}'].value)
                self.assertFalse(sheet[f'A{truck}'].font.bold)
                self.assertTrue(sheet[f'A{truck}'].alignment.shrinkToFit)
                self.assertTrue(sheet[f'B{truck}'].font.bold)
                self.assertTrue(sheet[f'B{truck + 1}'].font.bold)
                self.assertFalse(sheet[f'A{truck + 1}'].font.bold)
                self.assertEqual(sheet.page_setup.fitToHeight, 1)
                self.assertEqual(sheet.row_dimensions[truck].height, sheet.row_dimensions[truck + 1].height)
                for cell in sheet[truck]:
                    self.assertEqual(cell.fill.patternType, 'solid')
                    self.assertEqual(cell.fill.fgColor.rgb, 'FFFFF1C4')
                self.assertTrue(all(not cell.fill.patternType for cell in sheet[truck + 1]))
                if include:
                    self.assertEqual(sheet['B3'].value, contractor.garage_number)
                    self.assertEqual(sheet['A3'].value, 'Экскаватор · ремонт')
                    for cell in sheet[3]:
                        self.assertEqual(cell.border.top.style, 'medium')
                        self.assertEqual(cell.border.bottom.style, 'medium')
                records, _ = read_crew_excel(response.content, allow_export=True)
                self.assertEqual([(s.number, s.value, s.shift) for s in records['driver']],
                                 [(self.truck_1.garage_number, 'Иванов С.П.', 'day')])
        Equipment.objects.filter(pk=self.truck_1.pk).update(is_in_repair=False)
        sheet = load_workbook(BytesIO(self.client.get(url).content)).active
        self.assertEqual(sheet['A3'].value, 'Самосвал БелАЗ')
        self.assertTrue(all(not cell.fill.patternType for cell in sheet[3]))
        self.assertEqual(list(plan.slots.order_by('pk').values()), before)

    def test_excel_export_contains_current_draft_and_is_ready_for_print(self):
        plan = self.create_draft()
        _response, plan = self.autosave_slot(
            plan,
            equipment=self.truck_2,
            shift_type=WorkShiftType.SHIFT_2,
            employee=self.driver,
        )

        response = self.client.get(
            reverse('deputy_mining_manager_export', args=[plan.id]),
            HTTP_HOST='localhost',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response['Content-Type'],
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        self.assertIn('attachment; filename="crew_plan_own_', response['Content-Disposition'])
        self.assertIn("filename*=UTF-8''", response['Content-Disposition'])
        self.assertEqual(response['Cache-Control'], 'private, no-store, max-age=0')
        workbook = load_workbook(BytesIO(response.content))
        sheet = workbook['Расстановка']
        self.assertEqual(sheet['A1'].value.date(), plan.work_date)
        self.assertEqual([cell.value for cell in sheet[2]], ['Вид техники', '№', 'День', 'Ночь'])
        self.assertGreater(sheet.column_dimensions['A'].width, sheet.column_dimensions['B'].width)
        self.assertTrue(sheet.page_setup.blackAndWhite)
        for row in sheet.iter_rows(min_row=2):
            for cell in row:
                self.assertIsNone(cell.fill.patternType)
                self.assertEqual(cell.font.name, 'Times New Roman')
                self.assertEqual(cell.border.bottom.style, 'medium' if cell.row >= 3 else 'thin')
        self.assertEqual(workbook.properties.contentStatus, 'Черновик')
        rows_by_equipment = {
            sheet.cell(row_index, 2).value: row_index
            for row_index in range(3, sheet.max_row + 1)
        }
        truck_2_row = rows_by_equipment['Т-02']
        self.assertIsNone(sheet.cell(truck_2_row, 3).value)
        self.assertEqual(sheet.cell(truck_2_row, 4).value, 'Иванов С.П.')
        self.assertEqual(sheet.page_setup.orientation, 'portrait')
        self.assertEqual(sheet.page_setup.paperSize, 9)
        self.assertEqual(sheet.page_setup.fitToWidth, 1)
        self.assertTrue(sheet.sheet_properties.pageSetUpPr.fitToPage)
        self.assertEqual(sheet.page_setup.fitToHeight, 1)
        self.assertEqual(sheet.freeze_panes, 'C3')
        self.assertEqual(sheet.print_title_rows, '$1:$2')
        self.assertEqual(sheet.print_area, "'Расстановка'!$A$3:$D$3,'Расстановка'!$A$4:$D$4")
        self.assertIsNone(sheet.oddFooter.center.text)

    def test_excel_duplex_keeps_a_full_fleet_readable_without_dropping_seats(self):
        from .deputy_views import build_deputy_crew_plan_workbook

        # A typical two-sided A4 roster, including repairs and paired crews.
        rows = [
            dict(type='Самосвал БелАЗ' if n <= 54 else 'Экскаватор', number=str(n),
                 day='Иванов И.И.', night='Петров П.П.', repair=n <= 11)
            for n in range(1, 84)
        ]
        for row in rows[-4:]:
            row['night'] += '\nПомощник машиниста:\nСидоров С.С.'
        rows[11]['day'] = 'Александровский-Преображенский А.А.'
        plan = self.create_draft()
        with patch('assignments.deputy_views._crew_export_rows', return_value=rows):
            sheet = build_deputy_crew_plan_workbook(plan, actor=self.deputy).active

        self.assertEqual(sheet.max_row, len(rows) + 2)
        self.assertEqual(sheet['D85'].value, 'Петров П.П.\nПомощник: Сидоров С.С.')
        self.assertEqual(sheet['D85'].font.sz, 13)
        self.assertAlmostEqual(sheet.row_dimensions[85].height, 2 * sheet.row_dimensions[15].height, delta=1.5)
        self.assertGreater(sheet.row_dimensions[14].height, sheet.row_dimensions[15].height)
        self._assert_balanced_crew_pages(sheet)

    def _assert_balanced_crew_pages(self, sheet):
        from openpyxl.utils import range_boundaries

        areas = [range_boundaries(area.split('!')[1]) for area in sheet.print_area.split(',')]
        self.assertEqual(len(areas), 2)
        split = areas[0][3]
        self.assertEqual(areas, [(1, 3, 4, split), (1, split + 1, 4, sheet.max_row)])
        self.assertEqual(sheet.print_title_rows, '$1:$2')
        self.assertTrue(sheet.sheet_properties.pageSetUpPr.fitToPage)
        self.assertEqual((sheet.page_setup.fitToWidth, sheet.page_setup.fitToHeight), (1, 1))
        margins = sheet.page_margins
        page_height = (297 / 25.4 - margins.top - margins.bottom) * 72
        titles = sheet.row_dimensions[1].height + sheet.row_dimensions[2].height
        heights = []
        for _, start, _, end in areas:
            self.assertTrue(all(c.border.top.style == 'medium' for c in sheet[start]))
            self.assertTrue(all(c.border.bottom.style == 'medium' for c in sheet[end]))
            height = titles + sum(sheet.row_dimensions[i].height for i in range(start, end + 1))
            self.assertAlmostEqual(height, page_height, delta=page_height * .012)
            heights.append(height)
        self.assertAlmostEqual(*heights, delta=.75)
        return split

    def test_duplex_print_balances_line_counts_instead_of_machine_counts(self):
        from .deputy_views import build_deputy_crew_plan_workbook

        rows = [dict(type='Самосвал БелАЗ', number=str(n), day='Иванов И.И.', night='', repair=n % 3 == 0)
                for n in range(81)]
        for row in rows[:27]:
            row['day'] += '\nСтажёр:\nПетров П.П.'
        with patch('assignments.deputy_views._crew_export_rows', return_value=rows):
            sheet = build_deputy_crew_plan_workbook(self.create_draft(), actor=self.deputy).active
        # 27 paired crews occupy as much space as 54 drivers on their own.
        self.assertEqual(self._assert_balanced_crew_pages(sheet), 29)
        self.assertEqual(sheet['B29'].value, '26')
        self.assertEqual(sheet['B30'].value, '27')

    def test_duplex_full_day_and_night_crews_round_trip_in_both_roles(self):
        from .crew_excel_import import read_crew_excel
        from .deputy_views import build_deputy_crew_plan_workbook
        from .housing_crew_excel import _exported_people

        rows = []
        for n in range(81):
            role = 'Помощник машиниста' if n < 8 else 'Стажёр'
            rows.append(dict(
                type='Экскаватор' if n < 8 else 'Самосвал БелАЗ', number=str(n + 1), repair=n % 4 == 0,
                day=f'Иванов И.И.\n{role}:\nСидоров С.С.', night=f'Фомин Ф.Ф.\n{role}:\nОрлов О.О.',
            ))
        rows[-1]['day'] = 'Константиновский К.К.\nСтажёр:\nАлександровский-Преображенский А.А.'
        data = BytesIO()
        with patch('assignments.deputy_views._crew_export_rows', return_value=rows):
            build_deputy_crew_plan_workbook(self.create_draft(), actor=self.deputy).save(data)
        sheet = load_workbook(BytesIO(data.getvalue())).active
        self._assert_balanced_crew_pages(sheet)
        self.assertEqual(sheet['C3'].value, 'Иванов И.И. · Помощник: Сидоров С.С.')
        self.assertIn(' · Стажёр: ', sheet['D11'].value)
        self.assertTrue(sheet['C3'].alignment.shrinkToFit)
        self.assertGreaterEqual(sheet['C3'].font.sz, 10)
        self.assertTrue(sheet['C83'].alignment.wrap_text)
        self.assertGreater(sheet.row_dimensions[83].height, sheet.row_dimensions[82].height)
        groups, _ = read_crew_excel(data.getvalue(), allow_export=True)
        self.assertEqual(set(groups), {'excavator_operator', 'driver'})
        records = [record for group in groups.values() for record in group]
        self.assertEqual(len(records), 162)
        for record in records:
            original = rows[int(record.number) - 1][record.shift]
            self.assertEqual(_exported_people(record.value), _exported_people(original))

    def test_excel_export_never_turns_employee_text_into_formula(self):
        self.driver.full_name = '=HYPERLINK("https://example.invalid";"Открыть")'
        self.driver.save(update_fields=['full_name'])
        plan = self.create_draft()

        response = self.client.get(
            reverse('deputy_mining_manager_export', args=[plan.id]),
            HTTP_HOST='localhost',
        )

        workbook = load_workbook(BytesIO(response.content), data_only=False)
        sheet = workbook['Расстановка']
        employee_cell = next(
            sheet.cell(row_index, 3)
            for row_index in range(3, sheet.max_row + 1)
            if sheet.cell(row_index, 2).value == 'Т-01'
        )
        self.assertTrue(employee_cell.value.startswith("'="))
        self.assertEqual(employee_cell.data_type, 's')

    def test_image_uses_only_excel_print_fields_across_the_whole_own_fleet(self):
        plan = self.create_draft()
        nhl = EquipmentModel.objects.create(equipment_type=self.truck_type, name='NHL NTE200')
        self.truck_2.model = nhl
        self.truck_2.is_in_repair = True
        self.truck_2.save(update_fields=['model', 'is_in_repair'])
        plan.slots.filter(equipment=self.truck_2, shift_type='night').update(
            secondary_employee=self.deputy,
        )
        Equipment.objects.create(equipment_type=self.truck_type, garage_number='ТЕСТ-1')
        excavator = EquipmentType.objects.create(name='Экскаватор')
        for number, own in [('1', True), ('ЭКС-99', True), ('2', False)]:
            Equipment.objects.create(equipment_type=excavator, garage_number=number, is_own=own)
        url = reverse('deputy_mining_manager_export', args=[plan.pk])
        before = list(CrewPlanSlot.objects.order_by('pk').values())
        response = self.client.get(url, {'format': 'image', 'contractors': '1'})
        self.assertIn('no-store', response['Cache-Control'])
        data = response.json()
        self.assertEqual(data['date'], plan.work_date.strftime('%d.%m.%Y'))
        self.assertEqual(data['status'], 'Черновик')
        self.assertEqual(data['access_id'], self.deputy_access.pk)
        self.assertEqual(data['columns'], ['Вид техники', '№', 'День', 'Ночь'])
        self.assertEqual(data['rows'], [
            {'type': 'Экскаватор', 'number': '1', 'day': '', 'night': '', 'repair': False},
            {'type': 'Самосвал БелАЗ', 'number': 'Т-01', 'day': 'Иванов С.П.', 'night': '', 'repair': False},
            {'type': 'Самосвал NHL', 'number': 'Т-02', 'day': '',
             'night': 'Стажёр:\nЗаместитель Н.У.', 'repair': True},
        ])
        self.assertEqual(list(CrewPlanSlot.objects.order_by('pk').values()), before)
        self.assertEqual(CrewPlan.objects.count(), 1)

    def test_image_uses_selected_incoming_watch_and_not_daily_assignments(self):
        _, board, incoming, _, _, _ = self.housing_workspaces()
        self.create_draft()
        future = self.housing_plan(board)
        future.slots.filter(equipment=self.truck_2, shift_type='night').update(employee=incoming)
        url = reverse('deputy_mining_manager_export', args=[future.pk])
        data = self.client.get(url, {'format': 'image'}).json()
        self.assertEqual(data['plan_id'], future.pk)
        self.assertEqual(data['status'], future.get_status_display())
        self.assertEqual(data['rows'][0]['day'], '')
        self.assertEqual(data['rows'][1]['night'], 'Входящий Т.В.')

    def test_excel_export_is_restricted_to_deputy_and_known_plan(self):
        plan = self.create_draft()
        driver_client = Client()
        self.authenticate(driver_client, self.driver_access)

        self.assertRedirects(driver_client.get(
            reverse('deputy_mining_manager_export', args=[plan.id]), {'format': 'image'},
        ), reverse('role_home'), fetch_redirect_response=False)
        forbidden_response = driver_client.get(
            reverse('deputy_mining_manager_export', args=[plan.id]),
            HTTP_HOST='localhost',
        )
        missing_response = self.client.get(
            reverse('deputy_mining_manager_export', args=[plan.id + 9999]),
            HTTP_HOST='localhost',
        )

        self.assertRedirects(
            forbidden_response,
            reverse('role_home'),
            fetch_redirect_response=False,
        )
        self.assertEqual(missing_response.status_code, 404)

    def create_watch_roster(self):
        work_date = production_work_date()
        composition = WatchComposition.objects.create(name='Принимающая вахта', code='qa-extension-receiver')
        self.deputy, self.deputy_access = self.create_employee_with_access(
            'Руководитель принимающей вахты', self.deputy_role, phone='+79000102003',
            access_code='620003', watch_composition=composition,
        )
        DeputySeat.objects.filter(code='a').update(employee=self.deputy)
        self.authenticate(self.client, self.deputy_access)
        period = WatchPeriod.objects.create(
            name='Вахта для продления', starts_on=work_date, ends_on=work_date, watch_composition=composition,
        )
        cycle = RotationCollectionCycle.objects.create(
            name='Сбор', target_watch_period=period, response_deadline=timezone.now(),
        )
        people = {}
        for index, (label, brigade, status, start, end) in enumerate([
            ('Своя', 2, '', 0, 0),
            ('Чужая', 3, '', 0, 0),
            ('Продление', 4, 'approved', 0, 0),
            ('Ожидание', 3, 'pending', -1, 1),
            ('Отказ', 3, 'rejected', -1, 1),
            ('Истекло', 4, 'approved', -2, -1),
            ('Будущее', 4, 'approved', 1, 2),
        ]):
            person, _ = self.create_employee_with_access(
                label, self.driver_role, phone=f'+7900010100{index}', access_code=f'29000{index}',
                rotation=f'График №12/1 Бригада {brigade}',
            )
            people[label] = person
            if status:
                response = RotationResponse.objects.create(cycle=cycle, employee=person)
                WatchExtensionCase.objects.create(
                    response=response, extension_start=work_date + timedelta(days=start),
                    extension_end=work_date + timedelta(days=end), decision_status=status,
                    decision_by=self.deputy if status != 'pending' else None,
                    decision_at=timezone.now() if status != 'pending' else None,
                )
        return people

    def test_watch_roster_includes_only_own_brigades_and_current_approved_extensions(self):
        work_date = production_work_date()
        people = self.create_watch_roster()
        excavator_operator, _ = self.create_employee_with_access(
            'Машинист чужой вахты', self.excavator_role, phone='+79000102001', access_code='620002',
            rotation='График №12/1 Бригада 3',
        )
        other_deputy, other_access = self.create_employee_with_access(
            'Второй заместитель', self.deputy_role, phone='+79000102000', access_code='620001',
        )

        DeputySeat.objects.update_or_create(code='b', defaults={'employee': other_deputy})
        upcoming = HousingPreparation.objects.create(
            outgoing_watch_seat='a', incoming_watch_seat='b', created_by=self.deputy_access,
            arrival_from=work_date, arrival_until=work_date,
        )
        url = reverse('deputy_mining_manager_placement')
        response = self.client.get(url)
        self.assertNotContains(response, 'data-brigade-filter="3"')
        payload = response.context['planning_payload']
        self.assertEqual({item['full_name'] for item in payload['employees']}, {'Своя', 'Продление'})
        self.assertContains(response, 'data-brigade-filter="watch" aria-pressed="true"')
        self.assertNotContains(response, 'data-brigade-filter="all"')
        self.assertEqual(payload['other_watch_employees'], [])
        search_url = reverse('deputy_placement_people')
        searchable_ids = {row['id'] for row in self.client.get(search_url).json()['people']}
        self.assertIn(people['Продление'].pk, searchable_ids)
        self.assertNotIn(people['Чужая'].pk, searchable_ids)
        self.assertNotIn(excavator_operator.pk, searchable_ids)

        other_period = WatchPeriod.objects.create(
            name='Другая принимающая вахта', starts_on=work_date, ends_on=work_date,
            watch_composition=WatchComposition.objects.create(name='Другой состав', code='qa-extension-other'),
        )
        other_cycle = RotationCollectionCycle.objects.create(
            name='Другой сбор', target_watch_period=other_period, response_deadline=timezone.now(),
        )
        WatchExtensionCase.objects.create(
            response=RotationResponse.objects.create(cycle=other_cycle, employee=people['Чужая']),
            extension_start=work_date, extension_end=work_date, decision_status='approved',
            decision_by=self.deputy, decision_at=timezone.now(),
        )
        refreshed = self.client.get(url).context['planning_payload']
        self.assertNotIn(people['Чужая'].pk, {item['id'] for item in refreshed['employees']})
        searchable_ids = {row['id'] for row in self.client.get(search_url).json()['people']}
        self.assertNotIn(people['Чужая'].pk, searchable_ids)
        extension = next(item for item in payload['employees'] if item['id'] == people['Продление'].pk)
        expiry = datetime.combine(work_date + timedelta(days=1), time(7), ZoneInfo('Asia/Vladivostok'))
        self.assertEqual(extension['extension_expires_at'], expiry.isoformat())
        plan = CrewPlan.objects.get(pk=payload['plan']['id'])
        blocked = self.client.post(reverse('deputy_mining_manager_slot'), {
            'plan_id': plan.pk, 'expected_version': plan.version, 'equipment_id': self.truck_2.pk,
            'shift_type': WorkShiftType.SHIFT_2, 'employee_id': people['Ожидание'].pk,
        }, content_type='application/json')
        self.assertEqual(blocked.status_code, 400)
        for shift in (WorkShiftType.SHIFT_1, WorkShiftType.SHIFT_2):
            saved, plan = self.autosave_slot(plan, equipment=self.truck_2, shift_type=shift, employee=people['Продление'])
            board = saved.json()['payload']
            self.assertEqual(board['brigades'], ['1', '2'])
            slot = next(slot for row in board['rows'] for slot in row['slots']
                        if slot['employee'] and slot['employee']['id'] == people['Продление'].pk)
            self.assertEqual(slot['shift_type'], shift)
            self.assertEqual(slot['employee']['extension_until'], work_date.strftime('%d.%m.%Y'))
        self.authenticate(self.client, other_access)
        self.assertEqual(self.set_housing_seat(plan, people['Продление']).status_code, 403)
        self.assertFalse(self.client.get(url).context['planning_payload']['plan']['editable'])
        # Check the second leader's candidate list when that seat holds the working watch.
        upcoming.outgoing_watch_seat, upcoming.incoming_watch_seat = 'b', 'a'
        upcoming.save(update_fields=['outgoing_watch_seat', 'incoming_watch_seat'])
        response = self.client.get(url)
        self.assertNotContains(response, 'data-brigade-filter="1"')
        board = response.context['planning_payload']
        self.assertEqual({item['full_name'] for item in board['employees']},
                         {'Чужая', 'Ожидание', 'Отказ', 'Истекло', 'Будущее'})
        self.assertFalse(any(item['extension_until'] for item in board['employees']))
        self.assertEqual(board['summary']['assigned_count'], 2)

    def test_deputy_can_move_current_crew_for_other_or_unclassified_brigade(self):
        plan = self.create_draft()
        for index, (rotation, shift) in enumerate([
            ('Бригада 3', WorkShiftType.SHIFT_1),
            ('', WorkShiftType.SHIFT_2),
        ]):
            person, _ = self.create_employee_with_access(
                f'Машинист тестовый {index}', self.driver_role,
                phone=f'+7900010410{index}', access_code=f'62002{index}', rotation=rotation,
            )
            plan.slots.filter(equipment=self.truck_2, shift_type=shift).update(employee=person)
            _, plan = self.autosave_slot(plan, equipment=self.truck_1, shift_type=shift, employee=person)
            self.assertEqual(plan.slots.filter(employee=person).count(), 1)
            self.assertTrue(plan.slots.filter(equipment=self.truck_1, shift_type=shift, employee=person).exists())

        other, _ = self.create_employee_with_access(
            'Свободный сотрудник другой вахты', self.driver_role,
            phone='+79000104001', access_code='620012', rotation='График №12/1 Бригада 3',
        )
        denied = self.client.post(reverse('deputy_mining_manager_slot'), {
            'plan_id': plan.pk, 'expected_version': plan.version, 'equipment_id': self.truck_2.pk,
            'shift_type': WorkShiftType.SHIFT_2, 'employee_id': other.pk,
            'source_equipment_id': self.truck_1.pk, 'source_shift_type': WorkShiftType.SHIFT_1,
        }, content_type='application/json')
        self.assertEqual(denied.status_code, 400)
        self.assertIn('нет согласованного продления', denied.json()['error'])
        self.assertFalse(plan.slots.filter(employee=other).exists())

    def test_legacy_1c_schedules_scope_deputy_candidates_and_keep_assigned_equipment(self):
        day = production_work_date()
        old11 = 'График №11/1 (1 сменный, 2-х бригадный) (вахта 30 дней) Бригада №2'
        old12 = 'График сменности №12/1 (2-х сменный, 4-х бригадный)(30 дней, 30 ночей) Бригада №3'
        workers = []
        rotations = (
            old11, old12, old11.replace('/1', ''), old12.replace('/1', ''), old11 + ', затем Бригада №1',
            'Дневная смена, бригада 2', 'Участок А Бригада №3',
        )
        for i, rotation in enumerate(rotations):
            person, _ = self.create_employee_with_access(
                f'Водитель из кадрового списка {i}', self.driver_role, phone=f'+7900000610{i}',
                access_code=f'97100{i}', rotation=rotation,
            )
            workers.append(person.pk)
        booked, _ = self.create_employee_with_access(
            'Назначенный водитель из кадрового списка', self.driver_role, phone='+79000006110',
            access_code='971010', rotation=old11,
        )
        assignment, _ = set_active_equipment_assignment(
            employee=booked, role=self.driver_role, equipment=self.truck_2, shift_type=WorkShiftType.SHIFT_2,
            assigned_by=self.deputy,
        )
        plan = self.create_draft()
        arbuzov = {workers[2], workers[3]}
        kosarev = {workers[0], workers[1]}
        for scope, expected in [(('1', '2'), arbuzov), (('3', '4'), kosarev)]:
            with self.subTest(scope=scope):
                DeputySeat.objects.filter(employee=self.deputy).update(employee=None)
                DeputySeat.objects.filter(code='a' if scope == ('1', '2') else 'b').update(employee=self.deputy)
                board = self.client.get(reverse('deputy_mining_manager_placement')).context['planning_payload']
                search = self.client.get(reverse('deputy_placement_people'), {'date': day.isoformat()}).json()
                self.assertEqual({row['id'] for row in board['employees']}.intersection(workers), expected)
                self.assertEqual({row['id'] for row in search['people']}.intersection(workers), expected)
                denied = self.client.post(reverse('deputy_mining_manager_slot'), {
                    'plan_id': plan.pk, 'expected_version': plan.version, 'equipment_id': self.truck_2.pk,
                    'shift_type': WorkShiftType.SHIFT_1, 'employee_id': workers[4],
                }, content_type='application/json')
                self.assertEqual(denied.status_code, 400, denied.content)
                self.assertTrue(plan.slots.filter(
                    employee=booked, equipment=self.truck_2, shift_type=WorkShiftType.SHIFT_2,
                ).exists())
                assignment.refresh_from_db()
                self.assertIsNone(assignment.ended_at)
                self.assertEqual(assignment.equipment_id, self.truck_2.pk)

    def test_number_without_schedule_cannot_grant_watch_or_add_brigade_buttons(self):
        schedule = WorkSchedule.objects.get(code='schedule_12')
        legacy, _ = self.create_employee_with_access(
            'Водитель без нового графика', self.driver_role, phone='+79000105101', access_code='625101',
            position='Водитель самосвала', rotation='Бригада 2',
        )
        third, _ = self.create_employee_with_access(
            'Водитель третьей бригады', self.driver_role, phone='+79000105102', access_code='625102',
            position='Водитель самосвала', work_schedule=schedule, brigade_number=3,
        )
        fourth, _ = self.create_employee_with_access(
            'Водитель четвертой бригады', self.driver_role, phone='+79000105103', access_code='625103',
            position='Водитель самосвала', work_schedule=schedule, brigade_number=4,
        )
        foreign, _ = self.create_employee_with_access(
            'Водитель чужой вахты на технике', self.driver_role, phone='+79000105104', access_code='625104',
            position='Водитель самосвала', work_schedule=schedule, brigade_number=1,
        )
        plan = self.create_draft()
        plan.slots.filter(equipment=self.truck_2, shift_type='night').update(employee=foreign)
        page = self.client.get(reverse('deputy_mining_manager_placement'))
        payload = page.context['planning_payload']
        # The existing driver is on №12/1 Б1; the new hires are on №12 Б3 and Б4.
        self.assertEqual(payload['brigade_filters'], ['1', '3', '4'])
        self.assertNotIn(legacy.pk, {row['id'] for row in payload['employees']})
        self.assertTrue({third.pk, fourth.pk} <= {row['id'] for row in payload['employees']})
        people = self.client.get(reverse('deputy_placement_people')).json()['people']
        self.assertNotIn(foreign.pk, {row['id'] for row in people})
        seat = plan.slots.get(equipment=self.truck_2, shift_type='night')
        self.assertEqual(seat.employee_id, foreign.pk)

    def test_pending_housing_status_keeps_planned_equipment_and_allows_confirmation(self):
        from .housing_crew import housing_roster
        from settlement.preparation_people import preparation_watch_people

        _, board, person, _, _, _ = self.housing_workspaces()
        board.beds = {}
        board.save(update_fields=['beds'])
        plan = self.housing_plan(board)
        self.assertEqual(self.set_housing_seat(plan, person).status_code, 200)
        board.refresh_from_db()
        roster = housing_roster(board)
        board.arrival_decisions = {str(person.pk): {'coming': None}}
        board.save(update_fields=['arrival_decisions'])
        self.assertEqual(housing_roster(board), roster)
        row = next(r for r in preparation_watch_people(board) if r['id'] == person.pk)
        self.assertFalse(row['confirmed'])
        self.assertIn(str(self.truck_2), row['assignment_label'])
        result = self.client.post(reverse('deputy_arrival_decision', args=[board.pk]), {
            'employee': person.pk, 'revision': board.revision, 'decision': 'confirm',
        })
        self.assertEqual(result.status_code, 200)
        board.refresh_from_db()
        self.assertIn(person.pk, housing_roster(board)[1])

    def test_arrival_without_bed_decision_is_scoped_and_reversible(self):
        from .housing_crew import housing_roster
        from settlement.preparation_people import preparation_watch_people
        _, board, person, other, outgoing, _ = self.housing_workspaces()
        board.beds = {}
        board.save(update_fields=['beds'])
        plan = self.housing_plan(board)
        url = reverse('deputy_arrival_decision', args=[board.pk])
        duty = reverse('deputy_off_equipment')
        response = self.client.get(duty, {'housing': board.pk, 'q': person.full_name})
        self.assertContains(response, 'Нет в списке заезда')
        self.assertEqual(housing_roster(board), ({person.pk, other.pk}, set()))
        def decide(action, employee=person):
            return self.client.post(url, {'employee': employee.pk, 'revision': board.revision, 'decision': action})
        other_client = Client()
        self.authenticate(other_client, outgoing)
        self.assertEqual(other_client.post(url).status_code, 404)
        self.assertEqual(decide('confirm', self.driver).status_code, 404)
        self.assertEqual(decide('decline').status_code, 200)
        self.assertEqual(decide('confirm').status_code, 409)
        board.refresh_from_db()
        self.assertNotIn(person.pk, housing_roster(board)[0])
        self.assertNotIn(person.pk, {r['id'] for r in preparation_watch_people(board)})
        self.assertEqual(self.set_housing_seat(plan, person).status_code, 400)
        self.assertContains(self.client.get(duty, {'housing': board.pk, 'q': person.full_name}), 'Вернуть в подбор')
        self.assertEqual(decide('restore').status_code, 200)
        board.refresh_from_db()
        self.assertEqual(self.set_housing_seat(plan, person).status_code, 200)
        self.assertEqual(decide('decline').status_code, 409)
        self.assertEqual(decide('confirm').status_code, 200)
        board.refresh_from_db()
        self.assertEqual(housing_roster(board)[1], {person.pk})
        row = next(r for r in preparation_watch_people(board) if r['id'] == person.pk)
        self.assertTrue(row['confirmed'])
        self.assertEqual(row['shift'], 'night')
        self.assertIn(str(self.truck_2), row['assignment_label'])
        self.assertEqual(board.beds, {})

    def test_room_conflict_uses_crew_shift_and_clears_after_reversal(self):
        _, board, person, _, _, room = self.housing_workspaces()
        room.dormitory.number = '5'
        room.dormitory.save(update_fields=['number'])
        PhysicalBed.objects.create(room=room, stable_id='qa-bed-3', block='A', position=3)
        board.beds['qa-bed-2']['shift'] = 'night'
        board.beds['qa-bed-3'] = {'employee': self.driver.pk, 'shift': 'night'}
        board.save(update_fields=['beds'])
        plan = self.housing_plan(board)
        def issues():
            return self.client.get(reverse('deputy_mining_manager_placement'), {
                'housing': board.pk, 'watch_shift_changes': '1',
            }).json()['housing_conflicts']
        self.assertEqual(issues(), [])
        self.assertEqual(self.set_housing_seat(plan, person).status_code, 200)
        conflict, = issues()
        self.assertIn('3 в ночную смену', conflict['location'])
        self.assertIn(person.full_name, conflict['employees'])
        self.assertNotIn(self.driver.full_name, conflict['employees'])
        plan.slots.filter(employee=person).update(employee=None)
        self.assertEqual(issues(), [])

    def clerk_extension(self, board, **changes):
        from settlement.current_housing_draft import CurrentHousingDraft
        from settlement.preparation_extensions import preparation_extension_storage

        row = dict(name=self.driver.full_name, number=self.driver.personnel_number,
                   approval='согласован', start='', end=board.arrival_from.isoformat())
        row.update(changes)
        draft = CurrentHousingDraft.from_workbook('Продления.xlsx', b'', board.arrival_from)
        storage = preparation_extension_storage(board)
        with storage.locked():
            storage.save(draft.with_review({'extensions': [row]}))
        return storage

    def test_clerk_extension_joins_only_receiving_plan_and_requires_manual_assignment(self):
        with TemporaryDirectory() as root, override_settings(PORTAL_PRIVATE_MEDIA_ROOT=root):
            current, board, _, _, _, _ = self.housing_workspaces()
            Employee.objects.filter(pk=self.driver.pk).update(hired_at=board.arrival_from)
            board.beds['qa-bed-1']['employee'] = self.driver.pk
            board.save(update_fields=['beds'])
            end = board.arrival_from + timedelta(days=30)
            self.clerk_extension(board, end='', manual_end={'employee': self.driver.pk, 'date': end.isoformat()})
            query = {'housing': board.pk, 'role': 'driver'}
            data = self.client.get(reverse('deputy_mining_manager_placement_data'), query).json()['payload']
            worker = next(row for row in data['employees'] if row['id'] == self.driver.pk)
            self.assertFalse(worker['in_deputy_watch'])
            self.assertEqual(worker['extension_until'], end.strftime('%d.%m.%Y'))
            search = reverse('deputy_placement_people')
            candidate = next(r for r in self.client.get(search, query).json()['people'] if r['id'] == self.driver.pk)
            self.assertEqual(candidate['newcomer_group'], 'waiting')
            self.assertEqual(candidate['extension_until'], end.strftime('%d.%m.%Y'))
            self.assertNotIn(self.driver.pk, {r['id'] for r in self.client.get(search).json()['people']})
            self.assertContains(self.client.get(reverse('deputy_off_equipment'), query), self.driver.full_name)
            workbook = self.crew_excel_bytes([['Самосвал', self.truck_1.garage_number, self.driver.full_name, '']])
            preview = self._upload_previous_watch(board, workbook).context['preview']
            self.assertFalse(preview['assignments'])
            plan = CrewPlan.objects.get(pk=data['plan']['id'])
            response = self.set_housing_seat(plan, self.driver)
            self.assertEqual(response.status_code, 200, response.content)
            self.assertTrue(plan.slots.filter(employee=self.driver).exists())
            self.driver.refresh_from_db()
            self.assertEqual(self.driver.rotation, 'График №12/1 Бригада 1')
            self.assertFalse(CrewPlanSlot.objects.filter(plan__housing_preparation=current, employee=self.driver).exists())

    def test_extension_badge_follows_employee_in_assigned_and_reported_seats(self):
        with TemporaryDirectory() as root, override_settings(PORTAL_PRIVATE_MEDIA_ROOT=root):
            _, board, *_ = self.housing_workspaces()
            self.clerk_extension(board, end=(board.arrival_from + timedelta(days=30)).isoformat())
            query = {'housing': board.pk, 'role': 'driver'}
            url = reverse('deputy_mining_manager_placement_data')
            data = self.client.get(url, query).json()['payload']
            worker = next(e for e in data['employees'] if e['id'] == self.driver.pk)
            self.assertTrue(worker['extension_until'])
            plan = CrewPlan.objects.get(pk=data['plan']['id'])
            self.assertEqual(self.set_housing_seat(plan, self.driver).status_code, 200)
            seat = plan.slots.get(employee=self.driver)
            for key in ('employee', 'specialization_review'):
                if key == 'specialization_review':
                    seat.employee = None
                    seat.reported_employee = self.driver
                    seat.save(update_fields=['employee', 'reported_employee'])
                rows = self.client.get(url, query).json()['payload']['rows']
                person = next(s[key] for row in rows for s in row['slots'] if s[key])
                self.assertEqual(person['extension_until'], worker['extension_until'])
                self.assertEqual(person['extension_expires_at'], worker['extension_expires_at'])

    def test_clerk_extension_rechecked_for_dates_identity_and_withdrawal(self):
        from .housing_crew import housing_crew_member_ids

        with TemporaryDirectory() as root, override_settings(PORTAL_PRIVATE_MEDIA_ROOT=root):
            _, board, *_ = self.housing_workspaces()
            day = board.arrival_from
            storage = self.clerk_extension(board)
            self.assertIn(self.driver.pk, housing_crew_member_ids(board))  # No bed required, last day inclusive.
            plan = self.housing_plan(board)
            draft = storage.load()
            for extra in ({'removed_rows': {'0': {}}}, {'extensions': draft.review['extensions'] * 2}):
                storage.save(draft.with_review({**draft.review, **extra}))
                self.assertNotIn(self.driver.pk, housing_crew_member_ids(board))
            for changes in [
                {'approval': ''}, {'approval': 'не согласован'}, {'end': ''}, {'number': 'wrong'},
                {'end': (day - timedelta(days=1)).isoformat()},
                {'start': (day + timedelta(days=1)).isoformat(), 'end': (day + timedelta(days=5)).isoformat()},
                {'override': {'employee': self.driver.pk, 'approval': 'не согласован'}},
            ]:
                with self.subTest(changes=changes):
                    self.clerk_extension(board, **changes)
                    self.assertNotIn(self.driver.pk, housing_crew_member_ids(board))
            self.assertEqual(self.set_housing_seat(plan, self.driver).status_code, 400)
            self.assertFalse(plan.slots.filter(employee=self.driver).exists())
            storage.save(draft)
            board.arrival_decisions = {str(self.driver.pk): {'coming': False, 'housing_reason': 'extension_cancelled'}}
            self.assertNotIn(self.driver.pk, housing_crew_member_ids(board))

    def test_clerk_extension_dates_follow_production_day_even_on_an_older_plan(self):
        from .housing_crew import housing_crew_member_ids

        with TemporaryDirectory() as root, override_settings(PORTAL_PRIVATE_MEDIA_ROOT=root):
            _, board, *_ = self.housing_workspaces()
            today = board.arrival_from
            board.arrival_from = today - timedelta(days=1)
            self.clerk_extension(board, start=today.isoformat(), end=today.isoformat())
            self.assertIn(self.driver.pk, housing_crew_member_ids(board))
            self.clerk_extension(board, end=board.arrival_from.isoformat())
            self.assertNotIn(self.driver.pk, housing_crew_member_ids(board))

    def test_clerk_extension_is_live_only_after_activation_and_until_its_end(self):
        from .deputy_scope import _deputy_extensions

        with TemporaryDirectory() as root, override_settings(PORTAL_PRIVATE_MEDIA_ROOT=root):
            current, board, *_ = self.housing_workspaces()
            day = board.arrival_from
            self.clerk_extension(board)
            self.assertNotIn(self.driver.pk, _deputy_extensions(self.deputy, day, include_clerk=True))
            current.state = HousingPreparation.State.ARCHIVED
            current.save(update_fields=['state'])
            board.state = HousingPreparation.State.ACTIVE
            board.save(update_fields=['state'])
            self.assertNotIn(self.driver.pk, _deputy_extensions(self.deputy, day))  # Official routing unchanged.
            self.assertIn(self.driver.pk, _deputy_extensions(self.deputy, day, include_clerk=True))
            self.assertNotIn(self.driver.pk, _deputy_extensions(self.deputy, day, employee_ids=[], include_clerk=True))
            self.assertNotIn(self.driver.pk, _deputy_extensions(current.incoming_deputy, day, include_clerk=True))
            self.assertNotIn(self.driver.pk, _deputy_extensions(self.deputy, day + timedelta(days=1), include_clerk=True))
            search = self.client.get(reverse('deputy_placement_people')).json()['people']
            self.assertIn(self.driver.pk, {r['id'] for r in search})

    def test_prepared_watch_does_not_offer_foreign_employee_from_housing_map(self):
        _, board, first, second, _, _ = self.housing_workspaces()
        schedule = WorkSchedule.objects.get(code='schedule_12')
        own, _ = self.create_employee_with_access(
            'Водитель заезда своей вахты', self.driver_role, phone='+79000105105', access_code='625105',
            position='Водитель самосвала', work_schedule=schedule, brigade_number=1,
        )
        foreign, _ = self.create_employee_with_access(
            'Водитель заезда чужой вахты', self.driver_role, phone='+79000105106', access_code='625106',
            position='Водитель самосвала', work_schedule=schedule, brigade_number=3,
        )
        board.beds['qa-bed-1']['employee'] = own.pk
        board.beds['qa-bed-2']['employee'] = foreign.pk
        board.save(update_fields=['beds'])
        payload = self.client.get(reverse('deputy_mining_manager_placement_data'), {
            'housing': board.pk, 'role': 'driver',
        }).json()['payload']
        self.assertEqual(payload['brigade_filters'], ['1'])
        self.assertEqual({row['id'] for row in payload['employees']}, {own.pk, first.pk, second.pk})
        people = self.client.get(reverse('deputy_placement_people'), {'housing': board.pk}).json()['people']
        self.assertEqual({row['id'] for row in people}, {own.pk, first.pk, second.pk})
        plan = CrewPlan.objects.get(pk=payload['plan']['id'])
        self.assertEqual(self.set_housing_seat(plan, foreign).status_code, 400)
        self.assertEqual(self.set_housing_seat(plan, own).status_code, 200)

    def test_mixed_schedules_follow_applied_profile_on_plan_date_for_display_and_writes(self):
        from rotations.employee_watch_profile_changes import (
            apply_employee_watch_profile_change, create_employee_watch_profile_change_draft, watch_profiles_on_date,
        )
        from rotations.models import EmployeeWatchProfileChange
        from shifts.watch_shift_changes import watch_shift_editor

        today = production_work_date()
        start = timezone.localdate() + timedelta(days=3)
        regular = WorkSchedule.objects.get(code='schedule_12')
        legacy_rotation = 'График №12/1 Бригада №1'
        composition = WatchComposition.objects.create(name='Состав для проверки перевода', code='test-transfer-watch')
        previous = WatchComposition.objects.create(name='Состав до перевода', code='test-previous-watch')
        WatchPeriod.objects.create(name='Заезд прежнего состава', starts_on=start, ends_on=start + timedelta(days=29),
                                   watch_composition=previous)
        target = WatchPeriod.objects.create(
            name='Дата изменения профиля', starts_on=start, ends_on=start + timedelta(days=29),
            watch_composition=composition,
        )
        role, _ = Role.objects.get_or_create(code='timekeeper', defaults={'name': 'Табельщик'})
        _, actor = self.create_employee_with_access(
            'Табельщик Расстановки', role, phone='+79000006011', access_code='970011',
        )
        before, _ = self.create_employee_with_access(
            'Сотрудник Перед Переходом', self.driver_role, phone='+79000006012', access_code='970012',
            rotation=legacy_rotation,
        )
        after, _ = self.create_employee_with_access(
            'Сотрудник После Перехода', self.driver_role, phone='+79000006013', access_code='970013',
            work_schedule=regular, brigade_number=1, watch_composition=previous, rotation=legacy_rotation,
        )
        for employee, brigade in [(before, 2), (after, 4)]:
            change = create_employee_watch_profile_change_draft(
                employee_id=employee.pk, effective_watch_period_id=target.pk, new_work_schedule_id=regular.pk,
                new_brigade_number=brigade, new_watch_composition_id=composition.pk, actor_access_id=actor.pk,
                basis_kind=EmployeeWatchProfileChange.BasisKind.EMPLOYEE_APPLICATION,
                basis_number=str(employee.pk), basis_date=today, basis='Перевод по заявлению',
            )
            apply_employee_watch_profile_change(change_id=change.pk, actor_access_id=actor.pk)
        with self.assertNumQueries(3):
            profiles = watch_profiles_on_date(start, [before.pk, after.pk], strict=True)
        self.assertEqual(profiles[after.pk].brigade_number, 4)
        self.assertEqual(watch_shift_editor(after, start)['watch_id'], target.pk)
        after.refresh_from_db()
        self.assertEqual(after.watch_composition_id, previous.pk)
        EmployeeWatchShiftChange.objects.create(employee=after, watch_period=target, effective_on=start,
                                               changed_by_access=actor, shift_type='night')
        future, _ = get_or_create_crew_draft(role=self.driver_role, actor=self.deputy, work_date=start)
        url = reverse('deputy_mining_manager_placement')
        current = self.client.get(url).context['planning_payload']
        self.assertIn(before.pk, {row['id'] for row in current['employees']})
        self.assertNotIn(after.pk, {row['id'] for row in current['employees']})
        response = self.client.get(url, {'date': start.isoformat()})
        board = response.context['planning_payload']
        free = {row['id']: row for row in board['employees']}
        self.assertEqual(free[after.pk]['brigade_code'], '4')
        self.assertTrue(free[after.pk]['in_deputy_watch'])
        self.assertNotIn(before.pk, free)
        self.assertContains(response, 'data-brigade-filter="4"')
        self.assertNotContains(response, 'data-brigade-filter="2"')
        poll = self.client.get(url, {'watch_shift_changes': '1', 'date': start.isoformat()}).json()
        self.assertIn(after.pk, {row['employee_id'] for row in poll['rows']})
        people = self.client.get(reverse('deputy_placement_people'), {'date': start.isoformat()}).json()['people']
        self.assertIn('driver', next(row['roles'] for row in people if row['id'] == after.pk))
        duty_url = reverse('deputy_off_equipment')
        with patch('assignments.off_equipment_views.production_work_date', return_value=start):
            overview = self.client.get(duty_url, {'q': 'Сотрудник'})
            ids = {row['employee'].pk for row in overview.context['rows']}
            self.assertIn(after.pk, ids)
            self.assertNotIn(before.pk, ids)
            denied_duty = self.client.post(duty_url, {
                'employee_id': before.pk, 'work_date': start, 'status': OffEquipmentStatus.SUSPENDED,
            })
            self.assertContains(denied_duty, 'Сотрудник недоступен для изменения в вашей вахте', status_code=400)
        denied = self.client.post(reverse('deputy_mining_manager_slot'), {
            'plan_id': future.pk, 'expected_version': future.version, 'equipment_id': self.truck_2.pk,
            'shift_type': WorkShiftType.SHIFT_1, 'employee_id': before.pk,
        }, content_type='application/json')
        self.assertEqual(denied.status_code, 400, denied.content)
        self.autosave_slot(future, equipment=self.truck_2, shift_type=WorkShiftType.SHIFT_1, employee=after)
        before.refresh_from_db()
        self.assertEqual(
            (before.work_schedule_id, before.brigade_number, before.rotation), (None, None, legacy_rotation),
        )

    def test_move_reported_crew_keeps_warning_and_checks_source_and_target(self):
        person, _ = self.create_employee_with_access(
            'Фактический сотрудник другой вахты', self.excavator_role,
            phone='+79000104002', access_code='620013', rotation='График №12/1 Бригада 3',
        )
        plan = self.create_draft()
        source = plan.slots.get(equipment=self.truck_1, shift_type=WorkShiftType.SHIFT_2)
        source.reported_employee = person
        source.save(update_fields=['reported_employee'])
        body = {
            'plan_id': plan.pk, 'expected_version': plan.version, 'equipment_id': self.truck_2.pk,
            'shift_type': WorkShiftType.SHIFT_2, 'employee_id': person.pk,
            'move_reported': True, 'source_equipment_id': self.truck_1.pk, 'source_shift_type': WorkShiftType.SHIFT_2,
        }
        url = reverse('deputy_mining_manager_slot')
        occupied = self.client.post(url, {**body, 'equipment_id': self.truck_1.pk, 'shift_type': WorkShiftType.SHIFT_1},
                                    content_type='application/json')
        self.assertEqual(occupied.json()['code'], 'reported_target_occupied')
        stale = self.client.post(url, {**body, 'source_shift_type': WorkShiftType.SHIFT_1}, content_type='application/json')
        self.assertEqual(stale.status_code, 409)
        moved = self.client.post(url, body, content_type='application/json')
        self.assertEqual(moved.status_code, 200, moved.content)
        source.refresh_from_db()
        self.assertIsNone(source.reported_employee_id)
        self.assertEqual(plan.slots.filter(reported_employee=person).count(), 1)
        target = plan.slots.get(reported_employee=person)
        self.assertEqual(target.equipment_id, self.truck_2.pk)
        self.assertIsNone(target.employee_id)
        row = next(r for r in moved.json()['payload']['rows'] if r['equipment']['id'] == self.truck_2.pk)
        self.assertTrue(row['slots'][1]['specialization_review']['warning'])

    def test_board_payload_exposes_brigade_and_record_details_without_new_schema(self):
        second_driver, _second_access = self.create_employee_with_access(
            'Петров Алексей Иванович',
            self.driver_role,
            phone='+79000000002',
            access_code='210002',
            rotation='График №12/1 Бригада 2',
        )
        unclassified_driver, _unclassified_access = self.create_employee_with_access(
            'Сидоров Николай Петрович',
            self.driver_role,
            phone='+79000000003',
            access_code='210003',
            rotation='Вахта 15/15',
        )
        schedule = WorkSchedule.objects.get(code='schedule_12')
        third_brigade_driver, _third_access = self.create_employee_with_access(
            'Кузнецов Андрей Сергеевич',
            self.driver_role,
            phone='+79000000004',
            access_code='210004',
            work_schedule=schedule,
            brigade_number=3,
            rotation='устаревшее значение',
        )
        fourth_brigade_driver, _fourth_access = self.create_employee_with_access(
            'Орлов Михаил Андреевич',
            self.driver_role,
            phone='+79000000005',
            access_code='210005',
            work_schedule=schedule,
            brigade_number=4,
        )

        response = self.client.get(
            reverse('deputy_mining_manager_placement'),
            HTTP_HOST='localhost',
        )

        payload = response.context['planning_payload']
        assigned_employee = next(
            slot['employee']
            for row in payload['rows']
            for slot in row['slots']
            if slot['employee'] and slot['employee']['id'] == self.driver.id
        )
        free_employee = next(item for item in payload['employees'] if item['id'] == second_driver.id)
        self.assertNotIn(unclassified_driver.pk, {item['id'] for item in payload['employees']})
        third_brigade_employee = next(item for item in payload['employees'] if item['id'] == third_brigade_driver.id)
        fourth_brigade_employee = next(item for item in payload['employees'] if item['id'] == fourth_brigade_driver.id)
        equipment = payload['rows'][0]['equipment']
        self.assertEqual(assigned_employee['brigade_code'], '1')
        self.assertEqual(assigned_employee['brigade_label'], 'Бригада 1')
        self.assertEqual(assigned_employee['phone'], '+79000000001')
        self.assertEqual(free_employee['brigade_code'], '2')
        self.assertEqual(third_brigade_employee['brigade_code'], '3')
        self.assertEqual(third_brigade_employee['rotation_label'], schedule.name)
        self.assertEqual(fourth_brigade_employee['brigade_code'], '4')
        self.assertEqual(equipment['type_label'], 'Самосвал')
        self.assertEqual(equipment['ownership_label'], 'Собственная')
        self.assertEqual(equipment['status_label'], '')
        self.assertContains(response, 'data-brigade-filter="1"')
        self.assertContains(response, 'data-brigade-filter="2"')
        self.assertContains(response, 'data-brigade-filter="3"')
        self.assertContains(response, 'data-brigade-filter="4"')
        self.assertContains(response, 'data-record-dialog')

    def test_autosave_changes_draft_but_not_equipment_assignment(self):
        plan = self.create_draft()

        response, plan = self.autosave_driver_on_second_truck(plan)

        self.assertTrue(response.json()['ok'])
        self.original_assignment.refresh_from_db()
        self.assertIsNone(self.original_assignment.ended_at)
        self.assertEqual(
            get_active_equipment_assignment(self.driver, 'driver').equipment,
            self.truck_1,
        )
        self.assertEqual(
            plan.slots.get(
                equipment=self.truck_2,
                shift_type=WorkShiftType.SHIFT_1,
            ).employee,
            self.driver,
        )

    def test_autosave_moves_employee_between_equipment_and_shift(self):
        plan = self.create_draft()

        response, plan = self.autosave_slot(
            plan,
            equipment=self.truck_2,
            shift_type=WorkShiftType.SHIFT_2,
            employee=self.driver,
        )

        self.assertTrue(response.json()['ok'])
        self.assertIsNone(
            plan.slots.get(
                equipment=self.truck_1,
                shift_type=WorkShiftType.SHIFT_1,
            ).employee,
        )
        self.assertEqual(
            plan.slots.get(
                equipment=self.truck_2,
                shift_type=WorkShiftType.SHIFT_2,
            ).employee,
            self.driver,
        )
        active_assignment = get_active_equipment_assignment(self.driver, 'driver')
        self.assertEqual(active_assignment.equipment, self.truck_1)
        self.assertEqual(active_assignment.shift_type, WorkShiftType.SHIFT_1)

    def test_autosave_clears_slot_and_returns_employee_to_free_pool(self):
        plan = self.create_draft()

        response, plan = self.autosave_slot(
            plan,
            equipment=self.truck_1,
            shift_type=WorkShiftType.SHIFT_1,
            employee=None,
        )

        self.assertIsNone(
            plan.slots.get(
                equipment=self.truck_1,
                shift_type=WorkShiftType.SHIFT_1,
            ).employee,
        )
        free_employee_ids = {
            item['id'] for item in response.json()['payload']['employees']
        }
        self.assertIn(self.driver.id, free_employee_ids)
        self.assertEqual(
            get_active_equipment_assignment(self.driver, 'driver').equipment,
            self.truck_1,
        )

    def test_autosave_locks_only_slot_table_with_nullable_employee_join(self):
        plan = self.create_draft()

        with patch.object(
            CrewPlanSlot.objects,
            'select_for_update',
            wraps=CrewPlanSlot.objects.select_for_update,
        ) as slot_lock:
            self.autosave_slot(
                plan,
                equipment=self.truck_1,
                shift_type=WorkShiftType.SHIFT_1,
                employee=None,
            )

        self.assertTrue(any(
            call.kwargs.get('of') == ('self',)
            for call in slot_lock.call_args_list
        ))

    def test_publish_replaces_base_equipment_assignment(self):
        plan = self.create_draft()
        _response, plan = self.autosave_driver_on_second_truck(plan)

        response = self.publish(plan)

        self.assertTrue(response.json()['published'])
        plan.refresh_from_db()
        self.assertEqual(plan.status, CrewPlanStatus.PUBLISHED)
        published_export_url = response.json()['payload']['endpoints']['export']
        self.assertEqual(
            published_export_url,
            reverse('deputy_mining_manager_export', args=[plan.id]),
        )
        exported_sheet = load_workbook(BytesIO(self.client.get(
            published_export_url,
            HTTP_HOST='localhost',
        ).content))['Расстановка']
        self.assertIn('Опубликован', exported_sheet.parent.properties.contentStatus)
        self.original_assignment.refresh_from_db()
        self.assertIsNotNone(self.original_assignment.ended_at)
        self.assertEqual(self.original_assignment.ended_by, self.deputy)
        active_assignment = get_active_equipment_assignment(self.driver, 'driver')
        self.assertEqual(active_assignment.equipment, self.truck_2)
        self.assertEqual(active_assignment.shift_type, WorkShiftType.SHIFT_1)
        self.assertEqual(active_assignment.assigned_by, self.deputy)
        self.assertEqual(
            EquipmentAssignment.objects.filter(
                employee=self.driver,
                role=self.driver_role,
                status=AssignmentStatus.ACCEPTED,
                ended_at__isnull=True,
            ).count(),
            1,
        )

    def test_publish_locks_only_slot_table_with_nullable_employee_joins(self):
        plan = self.create_draft()

        with patch.object(
            CrewPlanSlot.objects,
            'select_for_update',
            wraps=CrewPlanSlot.objects.select_for_update,
        ) as slot_lock:
            self.publish(plan)

        self.assertTrue(any(
            call.kwargs.get('of') == ('self',)
            for call in slot_lock.call_args_list
        ))

    def test_published_move_is_visible_in_admin_employee_card(self):
        admin_role = Role.objects.create(code='admin', name='Администратор')
        _admin, admin_access = self.create_employee_with_access(
            'Администратор тестовый',
            admin_role,
            phone='+79000000099',
            access_code='110099',
        )
        admin_client = Client()
        self.authenticate(admin_client, admin_access)
        plan = self.create_draft()
        _response, plan = self.autosave_slot(
            plan,
            equipment=self.truck_2,
            shift_type=WorkShiftType.SHIFT_2,
            employee=self.driver,
        )

        self.publish(plan)
        response = admin_client.get(
            reverse('system_admin_employee_detail', args=[self.driver.id]),
            HTTP_HOST='localhost',
        )

        self.assertEqual(response.status_code, 200)
        active_assignment = response.context['active_equipment_assignment']
        self.assertEqual(active_assignment.equipment, self.truck_2)
        self.assertEqual(active_assignment.shift_type, WorkShiftType.SHIFT_2)

    def test_published_removal_is_visible_in_admin_employee_card(self):
        admin_role = Role.objects.create(code='admin', name='Администратор')
        _admin, admin_access = self.create_employee_with_access(
            'Администратор тестовый',
            admin_role,
            phone='+79000000099',
            access_code='110099',
        )
        admin_client = Client()
        self.authenticate(admin_client, admin_access)
        plan = self.create_draft()
        _response, plan = self.autosave_slot(
            plan,
            equipment=self.truck_1,
            shift_type=WorkShiftType.SHIFT_1,
            employee=None,
        )

        self.publish(plan)
        response = admin_client.get(
            reverse('system_admin_employee_detail', args=[self.driver.id]),
            HTTP_HOST='localhost',
        )

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context['active_equipment_assignment'])
        self.assertContains(response, 'Рабочее назначение не задано')

    def test_publish_does_not_change_snapshot_of_already_open_shift(self):
        open_shift = EmployeeShift.objects.create(
            employee=self.driver,
            equipment=self.truck_1,
            shift_type=WorkShiftType.SHIFT_1,
            opened_at=timezone.now(),
            opened_by=self.driver,
        )
        plan = self.create_draft()
        _response, plan = self.autosave_driver_on_second_truck(plan)

        self.publish(plan)

        open_shift.refresh_from_db()
        self.assertEqual(open_shift.equipment, self.truck_1)
        self.assertEqual(open_shift.shift_type, WorkShiftType.SHIFT_1)
        self.assertIsNone(open_shift.closed_at)
        self.assertEqual(
            get_active_equipment_assignment(self.driver, 'driver').equipment,
            self.truck_2,
        )

    def test_driver_login_sees_new_equipment_after_publication(self):
        plan = self.create_draft()
        _response, plan = self.autosave_driver_on_second_truck(plan)
        self.publish(plan)
        driver_client = Client()

        response = driver_client.post(
            reverse('login'),
            {
                'phone': '+7 (900) 000-00-01',
                'access_code': '210001',
            },
            follow=True,
            HTTP_HOST='localhost',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(driver_client.session['employee_access_id'], self.driver_access.id)
        self.assertEqual(response.context['work_assignment_state'], 'assigned')
        self.assertEqual(response.context['work_assignment_equipment'], self.truck_2)
        self.assertEqual(response.context['work_assignment'].shift_type, WorkShiftType.SHIFT_1)

    def test_reports_page_lists_published_crew_plan(self):
        plan = self.create_draft()
        self.publish(plan)

        response = self.client.get(
            reverse('deputy_mining_manager_reports'),
            HTTP_HOST='localhost',
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'reports/deputy_mining_manager_reports.html')
        publications = response.context['publications']
        self.assertEqual(len(publications), 1)
        self.assertEqual(publications[0].id, plan.id)
        self.assertEqual(publications[0].slot_count, 4)
        self.assertEqual(publications[0].assigned_count, 1)
        self.assertIn(f'plan={plan.id}', publications[0].url)

        detail_response = self.client.get(publications[0].url, HTTP_HOST='localhost')
        self.assertEqual(detail_response.status_code, 200)
        detail_payload = detail_response.context['planning_payload']
        self.assertEqual(detail_payload['plan']['id'], plan.id)
        self.assertEqual(detail_payload['plan']['status'], CrewPlanStatus.PUBLISHED)
        self.assertFalse(detail_payload['plan']['editable'])
        self.assertEqual(detail_payload['employees'], [])

    def test_deputy_rejects_not_activated_access(self):
        _, access = self.create_employee_with_access(
            'Депутат без активации T-021',
            self.deputy_role,
            phone='+79000000031',
            access_code='610031',
        )
        access.status = EmployeeAccess.Status.NOT_ACTIVATED
        access.save(update_fields=['status'])

        deputy_client = Client()
        self.authenticate(deputy_client, access)
        response = deputy_client.get(
            reverse('deputy_mining_manager_placement'),
            HTTP_HOST='localhost',
        )

        self.assertRedirects(
            response,
            reverse('role_home'),
            fetch_redirect_response=False,
        )

    def test_deputy_rejects_stale_session_generation(self):
        deputy_client = Client()
        self.authenticate(deputy_client, self.deputy_access)
        session = deputy_client.session
        session['active_role_access_id'] = self.deputy_access.id
        session['active_role_code'] = self.deputy_role.code
        session['active_role_login_at'] = (
            timezone.now() - timedelta(days=2)
        ).isoformat()
        session.save()
        self.deputy_access.last_login_at = timezone.now()
        self.deputy_access.save(update_fields=['last_login_at'])

        response = deputy_client.get(
            reverse('deputy_mining_manager_placement'),
            HTTP_HOST='localhost',
        )

        self.assertRedirects(
            response,
            reverse('role_home'),
            fetch_redirect_response=False,
        )


class DeputyDriverStartTransactionTests(TransactionTestCase):
    # The driver's preflight starts a real REPEATABLE READ transaction. A TestCase
    # savepoint cannot change its isolation level after publishing assignments.
    setUp = DeputyPlanningViewTests.setUp
    create_employee_with_access = DeputyPlanningViewTests.create_employee_with_access
    authenticate = DeputyPlanningViewTests.authenticate
    create_draft = DeputyPlanningViewTests.create_draft
    _retype_assigned_truck = DeputyPlanningViewTests._retype_assigned_truck
    _tractor_picker = DeputyPlanningViewTests._tractor_picker
    autosave_slot = DeputyPlanningViewTests.autosave_slot
    publish = DeputyPlanningViewTests.publish

    def test_retyped_truck_with_same_specialization_replaces_only_own_assignment_on_publication(self):
        # TransactionTestCase flushes the row seeded by users.0033 between tests.
        WatchRuleState.objects.get_or_create(key=1)
        trucks, plan = self._retype_assigned_truck()
        self.driver.base_specialization, _ = ProductionSpecialization.objects.get_or_create(
            code='haul_truck_driver', defaults={'name': 'Водитель самосвала'},
        )
        self.driver.save(update_fields=['base_specialization'])
        shift = EmployeeShift.objects.create(employee=self.driver, equipment=self.truck_1, shift_type='day',
                                             opened_at=timezone.now(), opened_by=self.driver)
        previous = EquipmentAssignment.objects.get(employee=self.driver, ended_at__isnull=True)
        data = self._tractor_picker()
        self.assertIn(self.driver.pk, {p['id'] for p in data['employees']})
        people = self.client.get(reverse('deputy_placement_people')).json()['people']
        person = next(p for p in people if p['id'] == self.driver.pk)
        self.assertIn('crew_tractor', person['roles'])
        self.assertEqual(person['places'], [])
        _, plan = self.autosave_slot(plan, equipment=self.truck_1, shift_type='day', employee=self.driver)
        previous.refresh_from_db()
        self.assertIsNone(previous.ended_at)
        self.publish(plan)
        previous.refresh_from_db()
        self.assertIsNotNone(previous.ended_at)
        current = EquipmentAssignment.objects.get(employee=self.driver, ended_at__isnull=True)
        self.assertEqual((current.equipment_id, current.role_id, current.shift_type),
                         (self.truck_1.pk, plan.role_id, 'day'))
        self.assertEqual(current.source_crew_plan_slot.plan_id, plan.pk)
        self.assertTrue(trucks.slots.filter(employee=self.driver, equipment=self.truck_1).exists())
        self.authenticate(self.client, self.driver_access)
        state = self.client.get(reverse('driver_start_assignment')).json()
        self.assertEqual((state['truck_id'], state['truck_number'], state['shift_type'], state['state']),
                         (self.truck_1.pk, '53', 'day', 'assigned'))
        shift.refresh_from_db()
        self.assertEqual((shift.closed_at, shift.equipment_id, shift.shift_type), (None, self.truck_1.pk, 'day'))
