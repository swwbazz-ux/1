from unittest import TestCase

from .loading_source import missing_loading_fields, resolve_loading_point


class LoadingSourceTests(TestCase):
    def test_loose_rock_allows_missing_block_but_still_needs_horizon(self):
        for horizon, missing in [('135', []), ('', ['loading_horizon'])]:
            self.assertEqual(missing_loading_fields(horizon=horizon, block='', rock_name='Рыхлая порода'), missing)

    def test_ore_face_still_needs_block(self):
        self.assertEqual(missing_loading_fields(horizon='135', block='', rock_name='Руда'), ['loading_block'])

    def test_named_buffer_has_no_face_coordinates(self):
        self.assertEqual(missing_loading_fields(horizon='', block='', rock_name='Руда', loading_point='Буфер 2'), [])

    def test_legacy_client_cannot_silently_clear_buffer(self):
        self.assertEqual(resolve_loading_point({}, 'Буфер 2'), 'Буфер 2')
        self.assertEqual(resolve_loading_point({'loading_source': 'face'}, 'Буфер 2'), '')

    def test_named_point_requires_real_name(self):
        for name in ('', ' ', None, 'X' * 65):
            with self.assertRaises(ValueError):
                resolve_loading_point({'loading_source': 'point', 'loading_point': name})
        self.assertEqual(resolve_loading_point({'loading_source': 'point', 'loading_point': ' Буфер 2 '}), 'Буфер 2')
