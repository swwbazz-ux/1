from datetime import date, timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.contrib.staticfiles import finders
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from core.production_time import production_day_bounds
from references.models import Equipment, EquipmentModel, EquipmentType
from shifts.models import EmployeeShift
from users.active_role import ACTIVE_ROLE_GENERATION_SESSION_KEY
from users.role_apps import ROLE_ICON_VERSION
from users.models import AdminActionLog, DeputySeat, Employee, EmployeeAccess, Role

from .crew_excel_import import CREW_EXPORT_HEADERS
from .crew_watch_swap import SWAP_ACTION
from .models import (AssignmentStatus, CrewOffEquipment, CrewPlan, CrewPlanSlot, CrewPlanStatus,
                     EquipmentAssignment, OffEquipmentStatus)
from .services import clear_active_equipment_assignment, set_active_equipment_assignment


class CrewViewerTests(TestCase):
    def setUp(self):
        self.home = reverse('crew_viewer')
        self.history = reverse('crew_viewer_history')
        self.day = date(2026, 12, 21)
        self.start, self.end = production_day_bounds(self.day)
        self.clock = self.enterContext(patch('assignments.crew_viewer_views.timezone'))
        self.clock.now.return_value = self.end - timedelta(minutes=5)
        self.role, _ = Role.objects.get_or_create(code='driver', defaults={'name': 'Водитель'})
        self.viewer, self.first, self.second, self.other = [
            Employee.objects.create(full_name=name, phone=f'+7900000004{i}', status=Employee.Status.ACTIVE)
            for i, name in enumerate(('Петров Иван Олегович', 'Иванов Пётр Сергеевич',
                                      'Панфилов Егор Николаевич', 'Орлов Антон Фёдорович'))
        ]
        self.access = EmployeeAccess.objects.create(employee=self.viewer, role=self.role, access_code='780201',
                                                    status=EmployeeAccess.Status.ACTIVATED, is_active=True)
        session = self.client.session
        session['employee_access_id'] = self.access.pk
        session.save()
        kind, _ = EquipmentType.objects.get_or_create(name='Самосвал')
        self.truck = Equipment.objects.create(equipment_type=kind, garage_number='43')

    def publish(self, person, *, at=None, revision=1, status=CrewPlanStatus.PUBLISHED, secondary=None):
        moment = at or self.start
        plan = CrewPlan.objects.create(
            work_date=(moment - timedelta(hours=7)).date(), role=self.role, revision=revision,
            status=status, published_at=moment if status != CrewPlanStatus.DRAFT else None,
        )
        CrewPlanSlot.objects.create(plan=plan, equipment=self.truck, shift_type='day',
                                    employee=person, secondary_employee=secondary)
        return plan

    def assign(self, employee, at, **kwargs):
        row = EquipmentAssignment.objects.create(
            employee=employee, role=self.role, equipment=self.truck, shift_type='day',
            status=AssignmentStatus.ACCEPTED, **kwargs,
        )
        EquipmentAssignment.objects.filter(pk=row.pk).update(assigned_at=at)

    def reserve_mark(self, person, at, *, day=None, until='', job='Слесарь', watch='a:0'):
        row, _ = CrewOffEquipment.objects.update_or_create(
            employee=person, work_date=day or self.day, defaults={'status': OffEquipmentStatus.RESERVE},
        )
        CrewOffEquipment.objects.filter(pk=row.pk).update(updated_at=at)
        row.refresh_from_db()
        receipt = AdminActionLog.objects.create(
            action='Резерв', action_code='crew_off_equipment_published', object_type='CrewOffEquipment',
            object_id=str(row.pk), new_value=OffEquipmentStatus.RESERVE.label,
            undo_payload={'reserve': {'employee': person.pk, 'watch': watch, 'profession': job, 'extension': False,
                                      'version': row.updated_at.isoformat(), 'until': until}},
        )
        AdminActionLog.objects.filter(pk=receipt.pk).update(created_at=at)
        return row

    def archive(self, **params):
        self.clock.now.return_value = self.end + timedelta(days=10)
        return self.client.get(self.history, {'date': self.day.isoformat(), **params})

    def test_reserve_without_equipment_uses_its_own_day_and_no_live_watch(self):
        row = CrewOffEquipment.objects.create(employee=self.first, work_date=self.day, status='reserve')
        CrewOffEquipment.objects.filter(pk=row.pk).update(updated_at=self.start + timedelta(minutes=5))
        self.reserve_mark(self.other, self.start - timedelta(hours=4), day=self.day - timedelta(days=1),
                          until=self.day.isoformat(), job='Электрослесарь')
        self.reserve_mark(self.second, self.end + timedelta(hours=1), day=self.day + timedelta(days=1))
        with patch('assignments.crew_reserve.current_watch', side_effect=AssertionError), CaptureQueriesContext(connection) as queries:
            page = self.archive()
        self.assertEqual(page.context['count'], 0)
        self.assertEqual(page.context['reserve_count'], 2)
        for value in ('Электрослесарь', 'Иванов П.С.', 'Орлов А.Ф.', 'data-print', 'data-search'):
            self.assertContains(page, value)
        for value in ('Панфилов', 'Нет данных', 'расстановки нет', 'data-machine=', 'data-layout'):
            self.assertNotContains(page, value)
        self.assertFalse(any(q['sql'].lstrip().startswith(('INSERT', 'UPDATE', 'DELETE')) for q in queries))
        next_day = self.archive(date=(self.day + timedelta(days=1)).isoformat())
        self.assertEqual(next_day.context['reserve_count'], 1)
        self.assertContains(next_day, 'Панфилов Е.Н.')

    def test_reserve_has_individual_rows_and_short_haul_driver_label_only_in_viewer(self):
        long_title = 'Водитель автомобиля, занятый на транспортировании горной массы в технологическом процессе'
        for person, job in ((self.first, long_title), (self.second, long_title),
                            (self.viewer, 'Водитель автосамосвала'), (self.other, 'Водитель автобуса')):
            self.reserve_mark(person, self.start + timedelta(minutes=10), job=job)
        page = self.archive()
        self.assertContains(page, 'data-reserve-person', count=4)
        self.assertContains(page, '<th scope="col">Должность</th>', html=True)
        self.assertContains(page, '<th scope="col">Сотрудник</th>', html=True)
        self.assertContains(page, '>Водитель а/с</th>', count=3)
        self.assertContains(page, 'title="' + long_title + '"', count=2)
        self.assertContains(page, '>Водитель автобуса</th>', count=1)
        for name in ('Иванов П.С.', 'Панфилов Е.Н.', 'Петров И.О.', 'Орлов А.Ф.'):
            self.assertContains(page, '<td>' + name + '</td>', count=1)
        self.assertIn(long_title, [group['profession'] for group in page.context['reserve']])

    def test_day_only_mark_does_not_invent_an_event_or_override_earlier_publication(self):
        self.publish(self.first)
        row = CrewOffEquipment.objects.create(employee=self.other, work_date=self.day, status='reserve')
        CrewOffEquipment.objects.filter(pk=row.pk).update(updated_at=self.end + timedelta(days=1))
        page = self.archive()
        self.assertEqual(page.context['reserve_count'], 1)
        self.assertNotContains(page, 'data-entry="reserve"')
        self.assertEqual(self.archive(at='published').context['reserve_count'], 0)
        self.assertEqual(self.archive(date=(self.day + timedelta(days=1)).isoformat()).context['reserve_count'], 0)

    def test_reserve_timeline_survives_reassignment_and_watch_change(self):
        DeputySeat.objects.update_or_create(code='a', defaults={'employee': self.first})
        first = self.start + timedelta(hours=2)
        self.reserve_mark(self.viewer, self.start + timedelta(minutes=10))
        with patch('django.utils.timezone.now', return_value=first + timedelta(milliseconds=100)):
            set_active_equipment_assignment(employee=self.viewer, equipment=self.truck, role=self.role,
                                            shift_type='day', assigned_by=self.first, now=first)
        clear_active_equipment_assignment(employee=self.viewer, assigned_by=self.first, now=first + timedelta(hours=1))
        self.reserve_mark(self.viewer, first + timedelta(hours=2))
        swap = AdminActionLog.objects.create(action='Смена вахты', action_code=SWAP_ACTION,
                                             object_type='HousingPreparation', new_value='Вторая вахта')
        AdminActionLog.objects.filter(pk=swap.pk).update(created_at=first + timedelta(hours=4))
        self.reserve_mark(self.second, first + timedelta(hours=5), watch=f'b:{swap.pk}')
        result = self.archive()
        self.assertEqual(result.context['reserve'], [{'profession': 'Слесарь', 'names': ['Панфилов Е.Н.']}])
        events = result.context['activity'].events
        changes = [e for e in events if e.get('category') == 'reserve']
        self.assertEqual([e['kind'] for e in changes], ['reserve', 'reserve_end', 'reserve', 'reserve'])
        self.assertEqual(changes[1]['moment'], first)
        for event, expected in zip(changes, [1, 0, 1, 1]):
            page = self.archive(at=event['key'])
            self.assertEqual(page.context['reserve_count'], expected)
        at_swap = self.archive(at=next(e['key'] for e in events if e['kind'] == 'handover'))
        self.assertEqual(at_swap.context['reserve'], [])
        self.assertEqual(self.archive(date=(self.day + timedelta(days=1)).isoformat()).context['reserve'],
                         result.context['reserve'])

    def test_reserve_at_publication_excludes_all_seats_and_later_edits(self):
        for worker in (self.first, self.viewer, self.second):
            self.reserve_mark(worker, self.start + timedelta(minutes=10))
        plan = self.publish(self.first, at=self.start + timedelta(hours=1), secondary=self.viewer)
        CrewPlanSlot.objects.create(plan=plan, equipment=self.truck, shift_type='night', reported_employee=self.second)
        self.reserve_mark(self.other, self.start + timedelta(hours=2))
        self.assertEqual(self.archive(at='published').context['reserve'], [])
        result = self.archive()
        self.assertEqual(result.context['reserve'], [{'profession': 'Слесарь', 'names': ['Орлов А.Ф.']}])
        self.assertEqual(result.context['count'], 1)

    def test_old_automatic_release_preserves_earlier_reserve_without_inventing_later_periods(self):
        row = self.reserve_mark(self.first, self.end - timedelta(hours=4))
        CrewOffEquipment.objects.filter(pk=row.pk).update(status='cleared', updated_at=self.end - timedelta(minutes=5))
        result = self.archive()
        self.assertEqual(result.context['reserve'], [])
        enter, leave = result.context['activity'].events
        self.assertEqual(leave['moment'], self.end - timedelta(minutes=5))
        self.assertEqual(self.archive(at=enter['key']).context['reserve_count'], 1)
        self.assertEqual(self.archive(at=leave['key']).context['reserve_count'], 0)

    def test_guest_can_install_without_reading_any_schedule(self):
        guest = Client()
        self.publish(self.first)
        with patch('assignments.crew_viewer_views.editions_for_day') as editions:
            response = guest.get(self.home)
            editions.assert_not_called()
        self.assertTemplateUsed(response, 'assignments/crew_viewer_install.html')
        self.assertContains(response, 'Установить приложение')
        self.assertContains(response, 'data-pc')
        self.assertContains(response, 'Chrome или Edge')
        self.assertContains(response, 'Войти в браузере')
        self.assertContains(response, f'rel="manifest" href="{reverse("crew_viewer_manifest")}"')
        self.assertContains(response, f'data-worker="{reverse("crew_viewer_worker")}"')
        self.assertEqual(urlsplit(response.context['login_url']).path, reverse('crew_viewer_login'))
        self.assertIn('no-store', response['Cache-Control'])
        for token in ('data-board', 'data-entry=', 'data-machine', 'Иванов', 'Петров', 'name="phone"'):
            self.assertNotContains(response, token)
        self.assertIsNone(guest.session.get('employee_access_id'))
        self.assertEqual(guest.post(self.home).status_code, 405)

    def test_installed_login_keeps_date_and_event_and_logout_hides_data(self):
        guest = Client()
        day = self.history + '?date=2026-12-20&at=published'
        entry = guest.get(day, follow=True)
        self.assertTemplateUsed(entry, 'assignments/crew_viewer_install.html')
        login = entry.context['login_url']
        self.assertEqual(urlsplit(login).path, reverse('crew_viewer_login'))
        self.assertEqual(parse_qs(urlsplit(login).query)['next'], [day])
        self.assertContains(guest.get(login), 'data-validated-login')
        number = guest.post(login, {'phone': self.viewer.phone, 'action': 'continue'})
        self.assertContains(number, 'Введите PIN')
        self.assertIn('no-store', number['Cache-Control'])
        wrong = guest.post(login, {'phone': self.viewer.phone, 'access_code': '987013'})
        self.assertNotContains(wrong, 'data-board')
        self.assertIsNone(guest.session.get('employee_access_id'))
        ok = guest.post(login, {
            'phone': self.viewer.phone, 'access_code': self.access.access_code, 'device_kind': 'personal',
        }, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(ok.json()['redirect_url'], day)
        self.assertEqual(guest.session['employee_access_id'], self.access.pk)
        self.assertContains(guest.get(self.home), 'data-board')
        self.assertRedirects(guest.get(reverse('crew_viewer_logout')), self.home)
        self.assertNotContains(guest.get(self.home), 'data-board')

    def test_crew_login_has_no_external_or_cross_app_return_url(self):
        guest = Client()
        for url in ('https://example.org/', '//example.org/crew/', '/home/', '/crew/login/', '/crew/logout/'):
            login = guest.get(self.home, {'next': url}).context['login_url']
            self.assertEqual(parse_qs(urlsplit(login).query)['next'], [self.home])
        self.assertEqual(guest.post(reverse('crew_viewer_login'), {
            'phone': self.viewer.phone, 'access_code': self.access.access_code, 'next': '//example.org/',
        }).url, self.home)
        self.assertEqual(Client(enforce_csrf_checks=True).post(reverse('crew_viewer_login')).status_code, 403)

    def test_first_activation_stays_in_crew_and_does_not_change_common_login(self):
        self.access.status = EmployeeAccess.Status.NOT_ACTIVATED
        self.access.primary_code_issued_at = timezone.now()
        self.access.save()
        data = {'phone': self.viewer.phone, 'access_code': self.access.access_code}
        self.assertEqual(Client().post(reverse('login'), data).url, reverse('activate_access'))
        guest = Client()
        login = guest.post(reverse('crew_viewer_login'), data, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(login.json()['redirect_url'], reverse('crew_viewer_activate'))
        activation = guest.get(reverse('crew_viewer_activate'))
        self.assertContains(activation, 'name="new_access_code"')
        self.assertContains(activation, 'href="/crew/app.webmanifest"')
        self.assertContains(activation, 'img/pwa/crew-192.png')
        done = guest.post(reverse('crew_viewer_activate'), {
            'new_access_code': '864286', 'confirm_access_code': '864286',
        })
        self.assertRedirects(done, self.home)
        self.assertEqual(guest.session['employee_access_id'], self.access.pk)

    def test_guest_login_returns_to_chosen_date_and_expired_access_stays_closed(self):
        self.publish(self.first)
        url = self.history + '?date=2026-12-21'
        response = Client().get(url)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(parse_qs(urlsplit(response.url).query)['next'], [url])
        self.assertIn('no-store', response['Cache-Control'])
        EmployeeAccess.objects.filter(pk=self.access.pk).update(last_login_at=self.start)
        session = self.client.session
        session[ACTIVE_ROLE_GENERATION_SESSION_KEY] = (self.start - timedelta(days=1)).isoformat()
        session.save()
        self.assertNotContains(self.client.get(self.home), 'Иванов', status_code=403)
        EmployeeAccess.objects.filter(pk=self.access.pk).update(status=EmployeeAccess.Status.BLOCKED)
        self.assertNotContains(self.client.get(url), 'Иванов', status_code=403)

    def test_personal_access_without_deputy_role_and_no_plan_mutations(self):
        self.publish(self.first, secondary=self.viewer)
        self.publish(self.other, revision=2, status=CrewPlanStatus.DRAFT)
        for code in ('driver', 'dispatcher', 'timekeeper'):
            role, _ = Role.objects.get_or_create(code=code, defaults={'name': code})
            EmployeeAccess.objects.filter(pk=self.access.pk).update(role=role)
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get(self.home)
            self.assertContains(response, 'Иванов П.С.')
            self.assertContains(response, 'Стажёр')
            self.assertContains(response, 'class="me">Вы')
            for hidden in ('Орлов', self.first.phone, self.first.full_name, 'Опубликовать', '/deputy-mining-manager/'):
                self.assertNotContains(response, hidden)
            self.assertIn('no-store', response['Cache-Control'])
            self.assertFalse(any('assignments_' in q['sql'] and q['sql'].lstrip().startswith(
                ('INSERT', 'UPDATE', 'DELETE')) for q in queries))
        self.assertEqual(self.client.post(self.home).status_code, 405)
        self.assertEqual(self.client.get(reverse('deputy_mining_manager_reports')).status_code, 302)

    def test_dispatcher_uses_the_same_read_only_sheet_and_history_in_the_installed_app(self):
        dispatcher, _ = Role.objects.get_or_create(code='dispatcher', defaults={'name': 'Диспетчер'})
        EmployeeAccess.objects.filter(pk=self.access.pk).update(role=dispatcher)
        self.publish(self.first)
        guest = Client()
        login = guest.post(reverse('crew_viewer_login'), {
            'phone': self.viewer.phone, 'access_code': self.access.access_code, 'device_kind': 'personal',
        })
        self.assertRedirects(login, self.home)
        current = guest.get(self.home)
        self.assertContains(current, 'data-fleet-code="driver"')
        self.assertContains(current, 'data-repairs')
        for page in [current, guest.get(self.history)]:
            self.assertContains(page, 'data-table-pane', count=1)
            self.assertContains(page, 'data-columns="1"', count=1)
            self.assertContains(page, 'data-columns="2"', count=1)
            self.assertContains(page, 'data-fullscreen', count=1)
            self.assertContains(page, 'data-machine="Самосвал № 43"', count=1)
            self.assertContains(page, 'data-print')
            self.assertNotContains(page, '/deputy-mining-manager/')
        self.assertEqual(self.viewer.accesses.count(), 1)
        self.assertEqual(guest.post(self.history).status_code, 405)

    def test_both_sheets_follow_deputy_columns_family_order_and_repair_rows(self):
        plan = self.publish(self.first, secondary=self.viewer)
        kind = self.truck.equipment_type
        self.truck.model = EquipmentModel.objects.create(name='БелАЗ 75131', equipment_type=kind)
        self.truck.save(update_fields=['model'])
        nhl = Equipment.objects.create(
            equipment_type=kind, garage_number='003',
            model=EquipmentModel.objects.create(name='NHL NTE', equipment_type=kind),
        )
        CrewPlanSlot.objects.create(plan=plan, equipment=nhl, shift_type='night', employee=self.second)
        repair = AdminActionLog.objects.create(
            object_type='Equipment', object_id=str(self.truck.pk), action='Техника · ремонт', new_value='В ремонте',
        )
        AdminActionLog.objects.filter(pk=repair.pk).update(created_at=self.start)
        headers = ''.join(f'<th scope="col">{column}</th>' for column in CREW_EXPORT_HEADERS)
        for route in (self.home, self.history):
            with self.subTest(route=route):
                result = self.client.get(route)
                self.assertContains(result, f'<thead><tr>{headers}</tr></thead>', html=True)
                self.assertContains(result, '<th scope="row">Самосвал БелАЗ <br><span class="repair-label">В РЕМОНТЕ</span></th>', html=True)
                self.assertContains(result, 'class="repair"', count=1)
                self.assertContains(result, '<span class="partner-role">Стажёр:</span> Петров И.О.')
                self.assertContains(result, '<td>003</td>', html=True)
                self.assertContains(result, '<td></td>', html=True, count=2)
                rows = result.context['groups'][0]['rows']
                self.assertEqual([row['kind'] for row in rows], ['Самосвал БелАЗ', 'Самосвал NHL'])
                self.assertEqual(rows[1]['seats'][1]['name'], 'Панфилов Е.Н.')

    def test_active_assignment_then_real_shift_do_not_rewrite_the_publication(self):
        self.publish(self.first, secondary=self.viewer)
        self.assign(self.other, self.start + timedelta(minutes=1))
        current = self.client.get(self.home)
        self.assertContains(current, 'Орлов А.Ф.')
        self.assertNotContains(current, 'Иванов')
        self.assertNotContains(current, 'Стажёр')
        EmployeeShift.objects.create(employee=self.second, equipment=self.truck, shift_type='day',
                                     opened_at=self.start + timedelta(hours=1), workplace_code='driver')
        current = self.client.get(self.home)
        self.assertContains(current, 'Панфилов Е.Н.')
        self.assertContains(current, 'Смена открыта')
        self.assertNotContains(current, 'Орлов А.Ф.')
        actual = self.client.get(self.history)
        self.assertContains(actual, 'Панфилов Е.Н.')
        self.assertContains(actual, 'Назначение')
        history = self.client.get(self.history, {'at': 'published'})
        self.assertContains(history, 'Иванов П.С.')
        self.assertNotContains(history, 'Панфилов')
        self.assertNotContains(history, 'Орлов')

    def test_night_belongs_to_previous_day_and_actual_shift_needs_no_plan(self):
        EmployeeShift.objects.create(employee=self.second, equipment=self.truck, shift_type='night',
                                     opened_at=self.end - timedelta(hours=3))
        response = self.client.get(self.home)
        self.assertEqual(response.context['day'], self.day)
        self.assertContains(response, 'Панфилов Е.Н.')
        self.assertContains(response, 'Ночная смена')
        self.clock.now.return_value = self.end
        self.assertNotContains(self.client.get(self.home), 'Панфилов')
        self.assertFalse(CrewPlan.objects.exists())

    def test_partner_opening_does_not_remove_primary_or_change_seat(self):
        self.publish(self.first, secondary=self.viewer)
        self.assign(self.first, self.start)
        EmployeeShift.objects.create(employee=self.viewer, equipment=self.truck, shift_type='day',
                                     opened_at=self.start + timedelta(minutes=5), workplace_code='driver')
        seat = self.client.get(self.home).context['groups'][0]['rows'][0]['seats'][0]
        self.assertEqual(seat['name'], 'Иванов П.С.')
        self.assertEqual(seat['secondary'], 'Петров И.О.')
        self.assertTrue(seat['secondary_mine'])
        self.assertEqual(seat['secondary_status'], 'Смена открыта')

    def test_move_does_not_duplicate_person_or_carry_over_former_trainee(self):
        self.publish(self.first, secondary=self.viewer)
        self.assign(self.first, self.start)
        next_truck = Equipment.objects.create(equipment_type=self.truck.equipment_type, garage_number='47')
        EmployeeShift.objects.create(employee=self.first, equipment=next_truck, shift_type='day',
                                     opened_at=self.start + timedelta(minutes=15))
        current = self.client.get(self.home)
        self.assertContains(current, 'Иванов П.С.', count=1)
        self.assertNotContains(current, 'Стажёр')
        rows = current.context['groups'][0]['rows']
        self.assertFalse(rows[0]['seats'][0]['name'])
        self.assertEqual(rows[1]['number'], '47')
        self.assertEqual(rows[1]['seats'][0]['state'], 'open')

    def test_closed_shift_does_not_hide_later_accepted_replacement(self):
        EmployeeShift.objects.create(employee=self.first, equipment=self.truck, shift_type='day',
                                     opened_at=self.start, closed_at=self.start + timedelta(hours=2))
        self.assertContains(self.client.get(self.home), 'Смена закрыта')
        self.assign(self.second, self.start + timedelta(hours=3))
        current = self.client.get(self.home)
        self.assertContains(current, 'Панфилов Е.Н.')
        self.assertNotContains(current, 'Иванов')

    def test_common_sign_in_preserves_history_link_and_does_not_issue_new_role(self):
        url = self.history + '?date=2026-12-20'
        guest = Client()
        response = guest.post(reverse('login'), {
            'phone': self.viewer.phone, 'access_code': self.access.access_code,
            'next': url, 'device_kind': 'personal',
        })
        self.assertRedirects(response, url)
        self.assertEqual(guest.session['employee_access_id'], self.access.pk)
        self.assertEqual(self.viewer.accesses.count(), 1)
        self.assertContains(guest.get(reverse('app_choose')), 'href="/crew/"')

    def test_published_fact_and_historical_versions_are_independent_of_live_changes(self):
        earlier = self.start - timedelta(days=60)
        self.publish(self.first, at=earlier, status=CrewPlanStatus.SUPERSEDED)
        plan = self.publish(None, at=earlier + timedelta(hours=4), revision=2)
        plan.slots.update(reported_employee=self.second)
        self.assertContains(self.client.get(self.home), 'По факту')
        day = earlier.date().isoformat()
        latest = self.client.get(self.history, {'date': day})
        self.assertContains(latest, 'Панфилов Е.Н.')
        self.assertNotContains(latest, 'Иванов')
        earlier_view = self.client.get(self.history, {'date': day, 'at': '0700'})
        self.assertContains(earlier_view, 'Иванов П.С.')
        self.assertNotContains(earlier_view, 'Панфилов')
        self.assertContains(self.client.get(self.history, {'date': '2015-01-03'}), 'расстановки нет')

    def test_watch_change_resets_carried_crew_even_before_next_publication(self):
        self.publish(self.first)
        self.assign(self.other, self.start)
        event = AdminActionLog.objects.create(action_code=SWAP_ACTION, object_type='HousingPreparation',
                                              action='Обмен расстановок вахт', new_value='Бригада 2')
        AdminActionLog.objects.filter(pk=event.pk).update(created_at=self.start + timedelta(hours=3))
        for result in (self.client.get(self.home), self.client.get(self.history, {'at': 'published'})):
            self.assertNotContains(result, 'Иванов')
            self.assertNotContains(result, 'Орлов')
            self.assertContains(result, 'Бригада 2')
        # A later handover does not erase the earlier work from the day journal.
        journal = self.client.get(self.history)
        self.assertContains(journal, 'Орлов А.Ф.')
        self.assertContains(journal, 'Смена вахты')

    def record(self, employee, truck, begin, end=None, shift='day', **kwargs):
        return EmployeeShift.objects.create(
            employee=employee, equipment=truck, shift_type=shift, workplace_code='driver',
            opened_at=self.start + timedelta(seconds=begin),
            closed_at=self.start + timedelta(seconds=end) if end is not None else None, **kwargs,
        )

    def test_return_and_replacement_preserve_each_stint_and_the_gap_without_a_plan(self):
        other = Equipment.objects.create(equipment_type=self.truck.equipment_type, garage_number='47')
        self.record(self.first, self.truck, 0, 3600)
        self.record(self.other, other, 30, 3600, is_service_closed=True)
        self.record(self.first, other, 3603, 3620)
        self.record(self.first, self.truck, 3625, 10700)
        self.record(self.second, other, 3640)
        response = self.client.get(self.history)
        activity = response.context['activity']
        self.assertEqual(activity.moves, 2)
        moves = [e for e in activity.events if e['kind'] == 'move']
        self.assertEqual(moves[0]['previous'], 'Самосвал № 43')
        self.assertEqual(moves[0]['machine'], 'Самосвал № 47')
        self.assertEqual(moves[0]['replaced'], 'Орлов А.Ф.')
        self.assertEqual(moves[1]['previous'], 'Самосвал № 47')
        self.assertNotEqual(moves[0]['key'], moves[1]['key'])
        self.assertContains(response, '08:00:03 – 08:00:20')
        rows = response.context['groups'][0]['rows']
        self.assertEqual([p['name'] for p in rows[0]['seats'][0]['periods']], ['Иванов П.С.'] * 2)
        self.assertEqual([p['name'] for p in rows[1]['seats'][0]['periods']],
                         ['Орлов А.Ф.', 'Иванов П.С.', 'Панфилов Е.Н.'])
        self.assertEqual(len([e for e in activity.events if e['kind'] == 'close']), 4)
        self.assertEqual(len([e for e in activity.events if e['kind'] == 'replacement']), 1)
        for event, expected in [(moves[0], ['', 'Иванов П.С.']), (moves[1], ['Иванов П.С.', ''])]:
            response = self.client.get(self.history, {'at': event['key']})
            self.assertContains(response, f'data-target="{event["machine"]}"')
            self.assertContains(response, f'data-machine="{event["machine"]}"', count=1)
            self.assertEqual([row['seats'][0]['name'] for row in response.context['groups'][0]['rows']], expected)
        gap = next(event for event in activity.events if event['time'] == '08:00:20')
        response = self.client.get(self.history, {'at': gap['key']})
        self.assertFalse(any(row['seats'][0]['name'] for row in response.context['groups'][0]['rows']))
        self.assertFalse(CrewPlan.objects.exists())

    def test_overview_distinguishes_shift_opening_from_day_boundary(self):
        self.assign(self.first, self.start - timedelta(days=1), accepted_at=self.start - timedelta(hours=4))
        other = Equipment.objects.create(equipment_type=self.truck.equipment_type, garage_number='47')
        self.record(self.other, other, 0)
        page = self.client.get(self.history)
        self.assertContains(page, 'data-times', count=1)
        rows = page.context['groups'][0]['rows']
        assignment, shift = [row['seats'][0]['periods'][0] for row in rows]
        self.assertEqual((assignment['started'], assignment['time']), ('', 'с 07:00'))
        self.assertEqual((shift['started'], shift['time']), ('07:00', 'с 07:00'))
        self.assertContains(page, 'Назначение · с 07:00')
        self.assertContains(page, 'class="period-note"', count=1)
        self.assertNotContains(self.client.get(self.home), 'data-times')

    def test_accepted_changes_use_acceptance_and_end_times_without_claiming_work(self):
        other = Equipment.objects.create(equipment_type=self.truck.equipment_type, garage_number='47')
        self.assign(self.first, self.start, accepted_at=self.start + timedelta(minutes=5),
                    ended_at=self.start + timedelta(hours=2))
        EquipmentAssignment.objects.create(
            employee=self.first, equipment=other, role=self.role, shift_type='day',
            status=AssignmentStatus.ACCEPTED, accepted_at=self.start + timedelta(hours=2),
        )
        self.assign(self.other, self.start, accepted_at=self.end + timedelta(hours=2))
        for status in (AssignmentStatus.CANCELLED, AssignmentStatus.PENDING):
            record = EquipmentAssignment.objects.create(
                employee=self.second, equipment=self.truck, role=self.role, shift_type='day', status=status,
            )
            EquipmentAssignment.objects.filter(pk=record.pk).update(assigned_at=self.start)
        result = self.client.get(self.history)
        self.assertContains(result, 'Назначение · 07:05 – 09:00')
        self.assertNotContains(result, 'Смена открыта')
        self.assertNotContains(result, 'Орлов')
        self.assertNotContains(result, 'Панфилов')
        self.assertEqual([e['kind'] for e in result.context['activity'].events],
                         ['assigned', 'released', 'reassigned'])
        self.assertEqual(result.context['activity'].moves, 0)

    def test_cross_midnight_uses_the_declared_shift_and_old_equipment(self):
        other = Equipment.objects.create(equipment_type=self.truck.equipment_type,
                                         garage_number='47', is_active=False)
        self.record(self.first, self.truck, 16 * 3600, 18 * 3600, 'night')
        self.record(self.first, other, 18 * 3600 + 1, 23 * 3600, 'night')
        self.clock.now.return_value = self.end + timedelta(hours=8)
        result = self.client.get(self.history, {'date': self.day.isoformat()})
        self.assertEqual(result.context['activity'].moves, 1)
        self.assertContains(result, '22.12 01:00:01')
        self.assertContains(result, '22.12 06:00')
        self.assertNotContains(self.client.get(self.history), 'Иванов')

    def test_prior_snapshot_hides_later_publication_and_repair(self):
        self.publish(self.first, status=CrewPlanStatus.SUPERSEDED)
        self.publish(self.other, at=self.start + timedelta(seconds=30), revision=2)
        self.record(self.second, self.truck, 10, 20)
        repair = AdminActionLog.objects.create(
            object_type='Equipment', object_id=str(self.truck.pk), action='Техника · ремонт', new_value='В ремонте',
        )
        AdminActionLog.objects.filter(pk=repair.pk).update(created_at=self.start + timedelta(seconds=45))
        result = self.client.get(self.history)
        self.assertContains(result, 'В РЕМОНТЕ')
        self.assertEqual(len(result.context['editions']), 2)
        actual = next(e for e in result.context['activity'].events if e['kind'] == 'open')
        before = self.client.get(self.history, {'at': actual['key']})
        self.assertNotContains(before, 'В РЕМОНТЕ')
        self.assertEqual(before.context['edition'].published, self.start)
        self.assertEqual(before.context['groups'][0]['rows'][0]['seats'][0]['name'], 'Панфилов Е.Н.')
        self.assertContains(self.client.get(self.history, {'at': '0700'}), 'Иванов П.С.')
        self.assertContains(self.client.get(self.history, {'at': 'published'}), 'Орлов А.Ф.')
        self.assertEqual(self.client.get(self.history, {'at': 'event-20301231120000000000'}).status_code, 409)

    def test_late_arrival_is_sorted_by_work_time_and_filtered_before_display(self):
        self.record(self.first, self.truck, 210, 390)
        other = Equipment.objects.create(equipment_type=self.truck.equipment_type, garage_number='48')
        self.record(self.first, other, 35, 205)
        for num, own in [('ТЕСТ1', True), ('765', False)]:
            machine = Equipment.objects.create(equipment_type=self.truck.equipment_type, garage_number=num, is_own=own)
            self.record(self.other, machine, 40, 120)
        self.record(self.second, self.truck, 400, 900)
        self.clock.now.return_value = self.start + timedelta(seconds=300)
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(self.history)
        self.assertEqual([e['kind'] for e in response.context['activity'].events], ['open', 'close', 'move'])
        self.assertNotContains(response, 'Орлов')
        self.assertNotContains(response, 'Панфилов')
        self.assertIn('no-store', response['Cache-Control'])
        self.assertFalse(any(q['sql'].lstrip().startswith(('INSERT', 'UPDATE', 'DELETE')) for q in queries))

    def test_manual_fact_moves_and_partner_changes_are_visible_even_within_one_minute(self):
        other = Equipment.objects.create(equipment_type=self.truck.equipment_type, garage_number='47')
        earlier = self.publish(None, secondary=self.viewer, status=CrewPlanStatus.SUPERSEDED)
        earlier.slots.update(reported_employee=self.first)
        later = self.publish(None, at=self.start + timedelta(seconds=29), revision=2)
        CrewPlanSlot.objects.create(plan=later, equipment=other, shift_type='day', reported_employee=self.first)
        self.publish(self.other, revision=3, status=CrewPlanStatus.DRAFT)
        history = self.client.get(self.history)
        events = history.context['activity'].events
        move = next(e for e in events if e['kind'] == 'move')
        self.assertEqual((move['time'], move['previous'], move['machine']),
                         ('07:00:29', 'Самосвал № 43', 'Самосвал № 47'))
        self.assertTrue(move['manual'])
        self.assertContains(history, 'время публикации')
        self.assertNotContains(history, 'Орлов')
        self.assertEqual(len([e for e in events if e['kind'] == 'partner']), 2)
        self.assertFalse(any(row['kind'] == 'open' for row in events))
        snapshot = self.client.get(self.history, {'at': move['key']})
        self.assertEqual(snapshot.context['groups'][0]['rows'][1]['seats'][0]['name'], 'Иванов П.С.')
        self.assertContains(self.client.get(self.history, {'at': '0700'}), 'Петров И.О.')

    def test_partner_history_keeps_primary_and_real_stint_on_different_lines(self):
        self.publish(self.first, secondary=self.viewer)
        self.assign(self.first, self.start)
        self.record(self.viewer, self.truck, 180, 600)
        result = self.client.get(self.history)
        seat = result.context['groups'][0]['rows'][0]['seats'][0]
        self.assertEqual(seat['planned_primary'], 'Иванов П.С.')
        self.assertEqual(seat['periods'][0]['role'], 'Стажёр')
        self.assertEqual(seat['periods'][0]['name'], 'Петров И.О.')
        self.assertEqual(seat['periods'][0]['time'], '07:03 – 07:10')
        self.assertFalse(seat['secondary'])

    def test_current_does_not_duplicate_a_closed_stint_when_person_has_moved(self):
        self.publish(self.first)
        self.assign(self.first, self.start)
        other = Equipment.objects.create(equipment_type=self.truck.equipment_type, garage_number='47')
        self.record(self.first, self.truck, 50, 180)
        self.record(self.first, other, 181)
        current = self.client.get(self.home)
        self.assertContains(current, 'Иванов П.С.', count=1)
        self.assertEqual(current.context['groups'][0]['rows'][1]['seats'][0]['name'], 'Иванов П.С.')
        actual = self.client.get(self.history)
        self.assertEqual(actual.context['activity'].moves, 1)
        self.assertEqual(len(actual.context['groups'][0]['rows'][0]['seats'][0]['periods']), 1)

    def test_backdated_record_and_simultaneous_replacement_have_a_single_consistent_snapshot(self):
        self.record(self.second, self.truck, 121, 901)
        self.record(self.first, self.truck, 10, 121)
        result = self.client.get(self.history)
        same_time = [e for e in result.context['activity'].events if e['time'] == '07:02:01']
        self.assertEqual(len(same_time), 2)
        self.assertEqual(same_time[0]['key'], same_time[1]['key'])
        snapshot = self.client.get(self.history, {'at': same_time[0]['key']})
        seats = snapshot.context['groups'][0]['rows'][0]['seats']
        self.assertEqual([p['name'] for p in seats[0]['periods']], ['Панфилов Е.Н.'])

    def test_real_assignment_service_keeps_ended_rows_after_reassignment_and_release(self):
        other = Equipment.objects.create(equipment_type=self.truck.equipment_type, garage_number='47')
        for offset, equipment in enumerate((self.truck, other)):
            set_active_equipment_assignment(
                employee=self.viewer, equipment=equipment, role=self.role, shift_type='day',
                assigned_by=self.first, now=self.start + timedelta(hours=offset),
            )
        clear_active_equipment_assignment(
            employee=self.viewer, assigned_by=self.first, now=self.start + timedelta(hours=2),
        )
        self.assertEqual(EquipmentAssignment.objects.filter(ended_at__isnull=False).count(), 2)
        self.clock.now.return_value = self.end + timedelta(days=30)
        result = self.client.get(self.history, {'date': self.day.isoformat()})
        journal = result.context['activity'].events
        self.assertEqual([e['kind'] for e in journal], ['assigned', 'released', 'reassigned', 'released'])
        self.assertContains(result, 'Назначение · 07:00 – 08:00')
        self.assertContains(result, 'Назначение · 08:00 – 09:00')
        self.assertFalse(CrewPlan.objects.exists())

    def test_auxiliary_shift_and_assignment_ending_at_seven_are_not_lost(self):
        kind = EquipmentType.objects.create(name='Бульдозер')
        machine = Equipment.objects.create(equipment_type=kind, garage_number='2')
        EmployeeShift.objects.create(employee=self.first, equipment=machine, shift_type='day',
                                     workplace_code='crew_dozer', opened_at=self.start, closed_at=self.end)
        self.assign(self.second, self.start, ended_at=self.end)
        self.clock.now.return_value = self.end + timedelta(hours=5)
        history = self.client.get(self.history, {'date': self.day.isoformat()})
        self.assertContains(history, 'Бульдозер')
        self.assertEqual([event['kind'] for event in history.context['activity'].events
                          if event['moment'] == self.end], ['released', 'close'])
        self.assertFalse(self.client.get(self.history).context['activity'].events)

    def test_dates_and_versions_fail_closed(self):
        for day in ('2026-12-22', '2026-02-29', '0001-01-01', '20261218', ''):
            self.assertEqual(self.client.get(self.history, {'date': day}).status_code, 400)
        self.assertEqual(self.client.get(self.history, {'at': 'bogus'}).status_code, 409)

    @override_settings(ALLOWED_HOSTS=['driverform.ru', 'www.driverform.ru'])
    def test_installation_avoids_driver_form_without_moving_an_active_session(self):
        guest = Client()
        bare = dict(HTTP_HOST='driverform.ru', secure=True)
        separate = dict(HTTP_HOST='www.driverform.ru', secure=True)
        home = 'https://www.driverform.ru/crew/'
        old = guest.get(self.home, {'next': '//example.org/', 'phone': '123'}, **bare)
        self.assertContains(old, f'data-install-url="{home}"')
        day = self.history + '?date=2026-12-20&at=published'
        history = guest.get(self.home, {'next': day + '&phone=123'}, **bare)
        target = urlsplit(history.context['crew_install_url'])
        self.assertEqual((target.scheme, target.netloc, target.path), ('https', 'www.driverform.ru', self.home))
        self.assertEqual(parse_qs(target.query), {'next': [day]})
        public = guest.get(self.home, {'next': day}, **separate)
        self.assertNotContains(public, 'data-install-url')
        self.assertContains(public, 'data-install-label')
        self.assertEqual(parse_qs(urlsplit(public.context['login_url']).query)['next'], [day])
        with patch('users.app_catalog.android_apk_for_role', return_value=None):
            self.assertContains(guest.get('/apps/', **bare), f'href="{home}"')
            self.assertContains(self.client.get('/apps/', **bare), 'href="/crew/"')
        board = self.client.get(self.home, **bare)
        self.assertContains(board, 'data-board')
        self.assertContains(board, f'href="{home}" target="_blank"')
        self.assertNotContains(board, 'data-install hidden')
        self.assertContains(self.client.get(self.home, **separate), 'data-install hidden')

    def test_crew_brand_from_sign_in_to_both_boards_is_scoped_to_crew(self):
        icon = f'/static/img/pwa/crew-192.png?v={ROLE_ICON_VERSION}'
        guest = Client()
        pages = [guest.get(self.home), guest.get(reverse('crew_viewer_login'), {'form': 1}),
                 self.client.get(self.home), self.client.get(self.history)]
        for page in pages:
            self.assertContains(page, 'href="/crew/app.webmanifest"', count=1)
            self.assertContains(page, f'href="{icon}"', count=1)
            self.assertContains(page, f'src="{icon}"')
            self.assertNotContains(page, '/static/favicon.ico')
        for page in pages[2:]:
            self.assertContains(page, '<img class="brand-mark"')
            self.assertNotContains(page, '<svg class="brand-mark"')
        other = guest.get(reverse('login'), {'form': 1})
        self.assertNotContains(other, 'crew-192.png')
        self.assertNotContains(other, '/crew/app.webmanifest')

    def test_installable_separate_scope_and_no_response_cache(self):
        manifest = Client().get(reverse('crew_viewer_manifest')).json()
        self.assertEqual(manifest['display'], 'standalone')
        self.assertEqual(manifest['name'], 'Расстановка')
        self.assertEqual(manifest['short_name'], 'Расстановка')
        for key in ('id', 'start_url', 'scope'):
            self.assertEqual(manifest[key], self.home)
        self.assertEqual(len(manifest['icons']), 4)
        self.assertEqual(manifest['icons'][-1]['purpose'], 'maskable')
        for icon in manifest['icons']:
            src = urlsplit(icon['src'])
            self.assertTrue(src.path.startswith('/static/img/pwa/crew-'))
            self.assertEqual(src.query, f'v={ROLE_ICON_VERSION}')
            self.assertTrue(finders.find(src.path.removeprefix('/static/')))
        worker = Client().get(reverse('crew_viewer_worker'))
        self.assertEqual(worker['Service-Worker-Allowed'], self.home)
        self.assertNotContains(worker, 'caches.open')
        self.assertContains(worker, 'no-store')
        with patch('users.app_catalog.android_apk_for_role', return_value=None):
            self.assertContains(self.client.get(reverse('app_catalog')), 'href="/crew/"')
