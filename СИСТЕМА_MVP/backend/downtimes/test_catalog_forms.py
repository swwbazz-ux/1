from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone

from references.equipment_states import upsert_default_equipment_states
from references.models import Equipment, EquipmentState, EquipmentType

from .catalog_forms import DowntimeReasonCatalogForm, set_downtime_reason_active, validate_downtime_scope
from .models import DowntimeEvent, DowntimeReason


class ReasonCatalogFormTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        upsert_default_equipment_states()
        cls.waiting = EquipmentState.objects.get(code='waiting')
        cls.breakdown = EquipmentState.objects.get(code='breakdown')
        cls.truck_type = EquipmentType.objects.create(name='Самосвал')
        cls.truck = Equipment.objects.create(equipment_type=cls.truck_type, garage_number='QA-01')

    def test_explicit_state_drives_color_and_criticality_after_rename(self):
        form = DowntimeReasonCatalogForm({'name': 'Ожидание СВХ', 'equipment_state': self.waiting.pk}, workplace='common')
        self.assertTrue(form.is_valid(), form.errors)
        reason = form.save()
        for workplace in ('truck_driver', 'excavator_operator'):
            self.assertIn(reason, DowntimeReason.for_workplace(workplace))
        edit = DowntimeReasonCatalogForm({'name': 'Поломка QA', 'equipment_state': self.waiting.pk}, instance=reason)
        self.assertTrue(edit.is_valid(), edit.errors)
        reason = edit.save()
        self.assertFalse(reason.is_critical)
        self.assertEqual(reason.effective_color_group, self.waiting.color_group)
        change_type = DowntimeReasonCatalogForm({'name': reason.name, 'equipment_state': self.breakdown.pk}, instance=reason)
        self.assertTrue(change_type.is_valid(), change_type.errors)
        self.assertTrue(change_type.save().is_critical)

    def test_new_reason_requires_current_downtime_state(self):
        for state in ('', EquipmentState.objects.get(code='inactive').pk):
            with self.subTest(state=state):
                form = DowntimeReasonCatalogForm({'name': 'Ожидание СВХ', 'equipment_state': state}, workplace='driver')
                self.assertFalse(form.is_valid())
                self.assertIn('equipment_state', form.errors)
        self.breakdown.is_active = False
        self.breakdown.save()
        form = DowntimeReasonCatalogForm({'name': 'Авария', 'equipment_state': self.breakdown.pk}, workplace='driver')
        self.assertFalse(form.is_valid())
        self.assertIn('Поломка', form.fields['equipment_state'].help_text)

    def test_driver_template_is_authoritative_even_with_extra_post_fields(self):
        form = DowntimeReasonCatalogForm({
            'name': 'Ожидание СВХ', 'equipment_state': self.waiting.pk,
            'show_for_excavator_operator': 'on', 'show_for_mechanic': 'on', 'is_critical': 'on',
        }, workplace='driver')
        self.assertTrue(form.is_valid(), form.errors)
        reason = form.save()
        self.assertTrue(reason.show_for_truck_driver)
        self.assertFalse(reason.show_for_excavator_operator)
        self.assertFalse(reason.show_for_mechanic)
        self.assertFalse(reason.is_critical)
        for system_name in ('ОЖИДАНИЕ   РАЗГРУЗКИ', 'чисТКА кузова'):
            form = DowntimeReasonCatalogForm({'name': system_name, 'equipment_state': self.waiting.pk}, instance=reason)
            self.assertFalse(form.is_valid())
            self.assertIn('используется системой', form.errors['name'][0])

    def test_used_reason_retains_name_state_and_critical_override(self):
        reason = DowntimeReason.objects.create(name='Техническое ожидание QA', equipment_state=self.waiting, is_critical=True)
        event = DowntimeEvent.objects.create(equipment=self.truck, reason=reason, started_at=timezone.now())
        form = DowntimeReasonCatalogForm({
            'name': 'Подмена', 'equipment_state': self.breakdown.pk, 'short_label': 'Ожидание',
        }, instance=reason)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        reason.refresh_from_db()
        self.assertEqual(reason.name, 'Техническое ожидание QA')
        self.assertEqual(reason.equipment_state_id, self.waiting.pk)
        self.assertTrue(reason.is_critical)
        self.assertEqual(reason.short_label, 'Ожидание')
        self.assertTrue(set_downtime_reason_active(reason, False))
        self.assertFalse(set_downtime_reason_active(reason, False))
        self.assertTrue(set_downtime_reason_active(reason, True))
        event.refresh_from_db()
        self.assertEqual(event.reason_id, reason.pk)
        self.assertIsNone(event.ended_at)

    def test_legacy_and_special_values_are_preserved(self):
        legacy = DowntimeReason.objects.create(name='Ожидание QA')
        form = DowntimeReasonCatalogForm({'name': legacy.name, 'short_label': 'Пауза'}, instance=legacy)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertIsNone(form.save().equipment_state_id)
        rename = DowntimeReasonCatalogForm({'name': 'Поломка QA'}, instance=legacy)
        self.assertFalse(rename.is_valid())
        self.assertIn('equipment_state', rename.errors)
        protected = DowntimeReason.objects.get(name='Ожидание погрузки')
        with self.assertRaises(ValidationError):
            set_downtime_reason_active(protected, False)
        with self.assertRaises(ValidationError):
            validate_downtime_scope(equipment_type=self.truck_type, driver=True, excavator=True)
