from django.test import TestCase

from app.models import Show
from app.services.series_reconciliation import (
    reconcile_series_content, reconcile_series_imdb, reconcile_series_source_id,
)


class SeriesReconciliationTests(TestCase):
    def test_current_poiskkino_tmdb_id_merges_only_matching_title(self):
        fields = dict(title='Series', original_title='Series', type='Series', year=2020)
        other = Show.objects.create(**fields, tmdb_id=42)
        show = Show.objects.create(**fields, kinopub_id=10,
                                   kinopoisk_url='https://www.kinopoisk.ru/series/123/')
        self.assertEqual(reconcile_series_source_id(show, {'id': 999, 'externalId': {'tmdb': 42}}).pk, show.pk)
        self.assertTrue(Show.objects.filter(pk=other.pk).exists())
        result = reconcile_series_source_id(show, {'id': 123, 'externalId': {'tmdb': 42}})
        self.assertEqual(result.tmdb_id, 42)
        self.assertFalse(Show.objects.filter(pk=other.pk).exists())

    def test_source_id_does_not_override_conflicting_imdb(self):
        fields = dict(title='Series', original_title='Series', type='Series', year=2020)
        other = Show.objects.create(**fields, tmdb_id=42, imdb_id='tt1234567')
        show = Show.objects.create(**fields, kinopub_id=10, imdb_id='tt7654321',
                                   kinopoisk_url='https://www.kinopoisk.ru/series/123/')
        reconcile_series_source_id(show, {'id': 123, 'externalId': {'tmdb': 42}})
        self.assertTrue(Show.objects.filter(pk=other.pk).exists())

    def test_exact_content_match_merges_only_without_identity_conflicts(self):
        fields = dict(title='Series', original_title='Series', type='Series', year=2020, plot='Story')
        tmdb = Show.objects.create(**fields, tmdb_id=42, imdb_id='tt1234567')
        kino = Show.objects.create(**fields, kinopub_id=10, imdb_id='tt7654321')
        self.assertEqual(reconcile_series_content(kino).pk, kino.pk)
        self.assertTrue(Show.objects.filter(pk=tmdb.pk).exists())
        kino.imdb_id = None
        kino.save()
        self.assertEqual(reconcile_series_content(kino).tmdb_id, 42)
        self.assertFalse(Show.objects.filter(pk=tmdb.pk).exists())

    def test_late_imdb_merges_existing_series(self):
        tmdb = Show.objects.create(title='Harry Potter', type='Series', tmdb_id=224377,
                                   imdb_id='tt13918446')
        kino = Show.objects.create(title='Harry Potter', type='Series', kinopub_id=130261,
                                  imdb_url='https://www.imdb.com/title/tt13918446/')
        result = reconcile_series_imdb(kino)
        self.assertEqual(result.pk, kino.pk)
        self.assertEqual((result.tmdb_id, result.imdb_id), (224377, 'tt13918446'))
        self.assertFalse(Show.objects.filter(pk=tmdb.pk).exists())

    def test_conflicting_tmdb_ids_are_not_merged(self):
        Show.objects.create(title='Series', type='Series', tmdb_id=1, imdb_id='tt1234567')
        kino = Show.objects.create(title='Series', type='Series', tmdb_id=2, kinopub_id=5)
        reconcile_series_imdb(kino, 'tt1234567')
        self.assertEqual(Show.objects.count(), 2)

    def test_missing_id_does_not_merge_by_title(self):
        Show.objects.create(title='Same', type='Series', tmdb_id=1)
        kino = Show.objects.create(title='Same', type='Series', kinopub_id=5)
        self.assertEqual(reconcile_series_imdb(kino).pk, kino.pk)
        self.assertEqual(Show.objects.count(), 2)
