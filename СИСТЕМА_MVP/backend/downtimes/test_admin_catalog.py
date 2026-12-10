from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from downtimes.models import DowntimeEvent, DowntimeReason
from references.equipment_states import upsert_default_equipment_states
from references.models import Equipment, EquipmentState, EquipmentType
from users.models import Employee, EmployeeAccess, Role


class WorkingAdminDowntimeReasonTests(TestCase):
    def setUp(self):
        upsert_default_equipment_states()
        DowntimeReason.objects.get_or_create(name='Ожидание погрузки', defaults={'show_for_truck_driver': True})
        role, _ = Role.objects.get_or_create(code='admin', defaults={'name': 'Администратор'})
        employee = Employee.objects.create(full_name='Администратор QA', status=Employee.Status.ACTIVE)
        EmployeeAccess.objects.create(employee=employee, role=role, access_code='4300', status=EmployeeAccess.Status.ACTIVATED)
        self.client.post('/', {'access_code': '4300'}, HTTP_HOST='localhost')
        self.repair = EquipmentState.objects.get(code='repair')

    def test_scoped_create_and_shared_admin_lifecycle(self):
        for section, audience, flags in [
            ('truck-driver-downtimes', 'driver', (True, False, False)),
            ('excavator-operator-downtimes', 'excavator', (False, True, False)),
            ('mechanic-downtimes', 'mechanic', (False, False, True)),
            ('downtime-reasons', 'common', (True, True, False)),
        ]:
            with self.subTest(section=section):
                url = reverse('system_admin_reference_detail', args=[section])
                page = self.client.get(url, HTTP_HOST='localhost')
                self.assertEqual(page.context['form']['audience'].value(), audience)
                self.assertContains(page, 'downtime-state-picker')
                name = 'Проверка ' + audience
                data = {'name': name, 'audience': audience, 'equipment_state': self.repair.pk, 'sort_order': 100}
                response = self.client.post(url, data, HTTP_HOST='localhost')
                self.assertEqual(response.status_code, 302)
                row = DowntimeReason.objects.get(name=name)
                self.assertEqual((row.show_for_truck_driver, row.show_for_excavator_operator, row.show_for_mechanic), flags)
                self.assertEqual(row.effective_color_group, self.repair.color_group)
                data.update(record_id=row.pk, short_label='Испытание')
                self.assertEqual(self.client.post(url, data, HTTP_HOST='localhost').status_code, 302)
                for action, visible in [('disable', False), ('enable', True)]:
                    result = self.client.post(url, {'action': action, 'record_id': row.pk}, HTTP_HOST='localhost')
                    self.assertEqual(result.status_code, 302)
                    row.refresh_from_db()
                    self.assertEqual(row.is_active, visible)
                    self.assertEqual(row.short_label, 'Испытание')

    def test_protects_system_scope_and_history(self):
        url = reverse('system_admin_reference_detail', args=['downtime-reasons'])
        system = DowntimeReason.objects.get(name='Ожидание погрузки')
        self.client.post(url, {'action': 'disable', 'record_id': system.pk}, HTTP_HOST='localhost')
        system.refresh_from_db()
        self.assertTrue(system.is_active)
        truck_type, _ = EquipmentType.objects.get_or_create(name='Самосвал')
        reason = DowntimeReason.objects.create(name='Особая проверка', equipment_state=self.repair, show_for_truck_driver=True)
        equipment = Equipment.objects.create(equipment_type=truck_type, garage_number='QA-113')
        event = DowntimeEvent.objects.create(equipment=equipment, reason=reason, started_at=timezone.now())
        self.client.post(url, {'name': 'Подмена', 'short_label': 'Проверка', 'sort_order': 100, 'record_id': reason.pk,
                               'equipment_state': EquipmentState.objects.get(code='breakdown').pk,
                               'audience': 'driver', 'critical_policy': 'yes'}, HTTP_HOST='localhost')
        reason.refresh_from_db()
        self.assertEqual((reason.name, reason.equipment_state, reason.short_label, reason.is_critical),
                         ('Особая проверка', self.repair, 'Проверка', False))
        self.client.post(url, {'action': 'disable', 'record_id': reason.pk}, HTTP_HOST='localhost')
        self.assertEqual(DowntimeEvent.objects.get(pk=event.pk).reason_id, reason.pk)
        scoped = reverse('system_admin_reference_detail', args=['excavator-operator-downtimes'])
        self.assertEqual(self.client.post(scoped, {'action': 'enable', 'record_id': reason.pk},
                                          HTTP_HOST='localhost').status_code, 404)
        invalid = self.client.post(url, {'name': 'Противоречие', 'audience': 'common', 'equipment_type': truck_type.pk,
                                         'sort_order': 100, 'equipment_state': self.repair.pk}, HTTP_HOST='localhost')
        self.assertIn('equipment_type', invalid.context['form'].errors)


class TechnicalAdminDowntimeReasonTests(TestCase):
    def setUp(self):
        upsert_default_equipment_states()
        DowntimeReason.objects.get_or_create(name='Ремонт', defaults={'equipment_state': EquipmentState.objects.get(code='repair')})
        self.client.force_login(get_user_model().objects.create_superuser(username='admin-qa', password='qa-password'))

    def test_lifecycle_and_delete_protection(self):
        add_url = reverse('admin:downtimes_downtimereason_add')
        response = self.client.get(add_url)
        self.assertContains(response, 'downtime-state-picker')
        state = EquipmentState.objects.get(code='breakdown')
        data = {'audience': 'excavator', 'name': 'Новый отказ QA', 'sort_order': 90, 'equipment_state': state.pk}
        self.assertEqual(self.client.post(add_url, data).status_code, 302)
        row = DowntimeReason.objects.get(name=data['name'])
        self.assertTrue(row.is_critical)
        change_url = reverse('admin:downtimes_downtimereason_change', args=[row.pk])
        self.assertContains(self.client.get(change_url), 'Убрать из выбора')
        for action, active in [('remove', False), ('restore', True)]:
            self.assertEqual(self.client.post(change_url, {'_reason_visibility': action}).status_code, 302)
            row.refresh_from_db()
            self.assertEqual(row.is_active, active)
        delete_url = reverse('admin:downtimes_downtimereason_delete', args=[row.pk])
        self.assertEqual(self.client.post(delete_url, {'post': 'yes'}).status_code, 403)
        self.assertTrue(DowntimeReason.objects.filter(pk=row.pk).exists())

    def test_staff_without_change_permission_can_still_view(self):
        reader = get_user_model().objects.create_user(username='reader', is_staff=True)
        reader.user_permissions.add(Permission.objects.get(codename='view_downtimereason'))
        self.client.force_login(reader)
        reason = DowntimeReason.objects.get(name='Ремонт')
        url = reverse('admin:downtimes_downtimereason_change', args=[reason.pk])
        self.assertContains(self.client.get(url), 'Ремонт')
        self.assertEqual(self.client.post(url, {'_reason_visibility': 'remove'}).status_code, 403)
