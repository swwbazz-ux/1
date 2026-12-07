from django.test import TestCase

from references.models import LoadingPoint

from .loading_source import missing_loading_fields, resolve_loading_point


class LoadingSourceTests(TestCase):
    def test_loose_rock_allows_missing_block_but_still_needs_horizon(self):
        for horizon, missing in [('135', []), ('', ['loading_horizon'])]:
            self.assertEqual(missing_loading_fields(horizon=horizon, block='', rock_name='Рыхлая порода'), missing)

    def test_ore_face_still_needs_block(self):
        self.assertEqual(missing_loading_fields(horizon='135', block='', rock_name='Руда'), ['loading_block'])

    def test_named_buffer_has_no_face_coordinates(self):
        self.assertEqual(missing_loading_fields(horizon='', block='', rock_name='Руда', loading_point='Буфер 2'), [])

    def test_unknown_and_inactive_points_cannot_be_chosen(self):
        inactive = LoadingPoint.objects.create(name='Старый буфер', is_active=False)
        for value in (None, '', '2.5', inactive.pk, 10**30):
            with self.assertRaises(ValueError):
                resolve_loading_point({'loading_source': 'point', 'loading_point_id': value})

    def test_active_point_uses_name_from_catalog(self):
        point = LoadingPoint.objects.create(name='Буфер 2')
        result = resolve_loading_point({
            'loading_source': 'point', 'loading_point_id': str(point.pk), 'loading_point': 'Другое название',
        })
        self.assertEqual(result, point)
        self.assertIsNone(resolve_loading_point({'loading_source': 'face'}))
