from datetime import date, timedelta
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from core.production_time import production_shift_bounds
from downtimes.models import DowntimeEvent, DowntimeReason
from references.models import DumpPoint, Equipment, EquipmentType, RockType
from shifts.models import EmployeeShift, EquipmentShiftPlan, ShiftPlan
from trips.models import Trip, TripStatus
from users.models import Employee, EmployeeAccess, Role

from .hourly_max import build_hourly_max


class HourlyMaxTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.day = date(2026, 12, 14)
        cls.start, cls.night = production_shift_bounds(cls.day, 'day')
        cls.end = cls.night + timedelta(hours=12)
        cls.exc = Equipment.objects.create(
            equipment_type=EquipmentType.objects.create(name='Экскаватор'), garage_number='5',
        )
        cls.truck = Equipment.objects.create(
            equipment_type=EquipmentType.objects.create(name='Самосвал'), garage_number='30',
        )
        cls.rock = RockType.objects.create(name='Скальная порода', density='2.6', loosening_factor='1.5')
        cls.dump = DumpPoint.objects.create(name='ККД')

    def load(self, when, volume=51, status=TripStatus.COMPLETED, **kwargs):
        return Trip.objects.create(
            truck=self.truck, excavator=self.exc, dump_point=self.dump, rock_type=self.rock,
            loaded_at=when, status=status, volume_m3=volume, **kwargs,
        )

    def stop(self, reason, start, end):
        DowntimeEvent.objects.create(
            reason=DowntimeReason.objects.get_or_create(name=reason)[0], equipment=self.exc,
            started_at=self.start + timedelta(minutes=start),
            ended_at=self.start + timedelta(minutes=end) if end is not None else None,
            comment='Служебное примечание',
        )

    def report(self, cut='6', shift='day', now=None):
        return build_hourly_max(self.day, shift, cut, now=now or self.end)

    def test_load_time_including_in_transit_late_entry_and_actual_destination(self):
        at_ten = self.start + timedelta(hours=3)
        self.load(self.start - timedelta(seconds=1))
        self.load(self.start, 11, TripStatus.LOADED_WAITING_UNLOAD)
        self.load(self.start, 13, TripStatus.UNCONTROLLED)
        late = self.load(at_ten - timedelta(seconds=1), 17, completed_at=self.night,
                         actual_dump_point=DumpPoint.objects.create(name='Отвал'))
        Trip.objects.filter(pk=late.pk).update(created_at=self.night)
        self.load(self.start, status=TripStatus.CANCELLED)
        self.load(at_ten, 19)
        self.load(self.night, 21)
        legacy = self.load(None, 23)
        Trip.objects.filter(pk=legacy.pk).update(created_at=at_ten + timedelta(minutes=5))

        row = self.report('1')['rows'][0]
        self.assertEqual(row['amounts'], ['41', '', '', '', '', ''])
        self.assertEqual(row['points'], 'ККД, Отвал')
        self.assertEqual(self.report()['total']['amounts'], ['41', '42', '', '', '', ''])
        self.assertEqual(self.report(shift='night')['total']['actual'], '21')

    def test_night_midnight_and_last_hour_end_at_seven(self):
        for i, hour in enumerate((0, 3, 5, 7, 9, 11, 12), 1):
            self.load(self.night + timedelta(hours=hour), i)
        for i, label in enumerate(('22:00', '00:00', '02:00', '04:00', '06:00', '08:00'), 1):
            with self.subTest(label=label):
                report = self.report(str(i), 'night')
                self.assertEqual(report['choices'][i - 1][1], label)
                self.assertEqual(report['total']['actual'], str(sum(range(1, i + 1))))
                self.assertEqual(report['total']['amounts'][i:], [''] * (6 - i))
        self.assertEqual(report['as_of'], self.end)
        self.assertEqual(report['total']['times'], ['11,00', '', ''])

    def test_plan_and_deviation_once_per_excavator_when_operator_changes(self):
        for hour in (0, 4):
            EmployeeShift.objects.create(
                employee=Employee.objects.create(full_name=f'Машинист {hour}'), equipment=self.exc,
                shift_type='day', opened_at=self.start + timedelta(hours=hour),
                closed_at=self.start + timedelta(hours=hour + 4), plan_status='assigned',
                plan_calculation_mode='volume_m3', plan_value=Decimal('7000'),
            )
        EquipmentShiftPlan.objects.create(
            shift_plan=ShiftPlan.objects.create(date=self.day), equipment=self.exc, plan_volume_m3=6000,
        )
        self.load(self.start + timedelta(hours=2), 2040)
        report = self.report('5')
        self.assertEqual(report['total']['plan'], '7000')
        self.assertEqual(report['rows'][0]['deviation'], '-4324')
        self.assertEqual(report['total']['deviation'], '-4323,6')
        self.assertEqual(self.report()['total']['deviation'], '-4960,0')

    def test_real_lunch_repair_and_overlapping_stops_are_not_double_counted(self):
        self.load(self.start + timedelta(minutes=71))
        self.stop('БВР', 0, 90)
        self.stop('Ремонт', 80, 110)
        self.stop('ОБЕД', 120, 150)
        self.stop('Остановка ККД', 170, None)
        row = self.report('1')['rows'][0]
        self.assertEqual(row['times'], ['0,50', '0,50', '0,50'])
        self.assertEqual([x['kind'] for x in row['notes']], ['bvr', 'repair', 'lunch', 'stop'])
        self.assertIn('08:00–08:20', row['notes'][0]['text'])
        self.assertNotIn('Служебное', str(row))

    def test_only_real_data_and_no_future_hours(self):
        self.assertFalse(self.report()['has_data'])
        self.assertEqual(self.report()['total']['times'], ['', '', ''])
        self.stop('Ремонт', -30, None)
        report = self.report('5', now=self.start + timedelta(hours=2, minutes=30))
        self.assertTrue(report['partial'])
        self.assertTrue(report['has_data'])
        self.assertEqual(report['rows'][0]['style'], 'repair')
        self.assertEqual(report['total']['times'], ['', '1,50', ''])
        self.assertEqual(self.report()['total']['times'], ['', '11,00', ''])

    def test_fragment_has_the_whole_form_and_is_limited_to_dispatcher(self):
        access = EmployeeAccess.objects.create(
            employee=Employee.objects.create(full_name='Диспетчер', status=Employee.Status.ACTIVE),
            role=Role.objects.create(code='dispatcher', name='Диспетчер'),
            access_code='571284', status=EmployeeAccess.Status.ACTIVATED,
        )
        session = self.client.session
        session['employee_access_id'] = access.id
        session.save()
        self.load(self.start, None)
        url = reverse('dispatcher_shift_hourly_max')
        params = {'date': self.day, 'shift_type': 'day', 'cut': '1', '_operational_fragment': 'dispatcher-shift-report'}
        response = self.client.get(url, params, HTTP_HOST='localhost')
        html = response.json()['html']
        self.assertIn('Погрузок без объёма', html)
        self.assertIn('Экс№5', html)
        self.assertIn('ИТОГО', html)
        self.assertNotIn('id="max-note"', html)
        self.assertNotIn('data-max-copy', html)
        access.role = Role.objects.create(code='manager', name='Руководитель')
        access.save(update_fields=['role'])
        self.assertEqual(self.client.get(url, params, HTTP_HOST='localhost').status_code, 403)
