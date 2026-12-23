from django.test import TestCase

from app.models import Show
from app.services.series_duplicate_health import calculate_series_duplicate_candidates


class SeriesDuplicateHealthTests(TestCase):
    def test_fresh_cross_source_candidates(self):
        Show.objects.create(title='Example', original_title='Example', type='Series', year=2020, kinopub_id=1)
        other = Show.objects.create(title='Example', original_title='Example', type='Series', year=2020, tmdb_id=2)
        self.assertEqual(calculate_series_duplicate_candidates()[0]['value'], 1)
        other.delete()
        self.assertEqual(calculate_series_duplicate_candidates()[0]['value'], 0)
