from django.test import TestCase

from app.models import Show, SeriesTmdbLink
from app.services.series_duplicate_health import calculate_series_duplicate_candidates, calculate_shared_series_tmdb_ids


class SeriesDuplicateHealthTests(TestCase):
    def test_verified_link_to_link_duplicates_are_counted_fresh(self):
        shows = [Show.objects.create(title='Example', type='Series') for _ in range(2)]
        for show in shows:
            SeriesTmdbLink.objects.create(show=show, tmdb_id=42, title_verified=True,
                                         evidence_url='https://www.wikidata.org/entity/Q1')
        self.assertEqual(calculate_shared_series_tmdb_ids()[0]['value'], 1)
        shows[1].delete()
        self.assertEqual(calculate_shared_series_tmdb_ids()[0]['value'], 0)

    def test_fresh_cross_source_candidates(self):
        Show.objects.create(title='Example', original_title='Example', type='Series', year=2020, kinopub_id=1)
        other = Show.objects.create(title='Example', original_title='Example', type='Series', year=2020, tmdb_id=2)
        self.assertEqual(calculate_series_duplicate_candidates()[0]['value'], 1)
        other.delete()
        self.assertEqual(calculate_series_duplicate_candidates()[0]['value'], 0)
