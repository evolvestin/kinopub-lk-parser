from django.core.management import call_command
from django.test import TestCase

from app.models import SeriesTmdbLink, Show


class VerifiedSeriesMergeTests(TestCase):
    def test_merges_two_verified_links_without_direct_tmdb_id(self):
        a = Show.objects.create(title='BBC: Wild China', original_title='Wild China',
                                type='Documentary Series', year=2008, kinopub_id=1,
                                kinopoisk_url='https://www.kinopoisk.ru/film/420177')
        b = Show.objects.create(title='Wild China', original_title='Wild China',
                                type='Documentary Series', year=2008, kinopub_id=2,
                                kinopoisk_url='https://www.kinopoisk.ru/film/420177')
        for show in (a, b):
            SeriesTmdbLink.objects.create(show=show, tmdb_id=20574, title_verified=True,
                                         evidence_url='https://www.wikidata.org/entity/Q1')
        call_command('merge_verified_series_duplicates', apply=True, verbosity=0)
        self.assertTrue(Show.objects.filter(pk=a.pk).exists())
        self.assertFalse(Show.objects.filter(pk=b.pk).exists())
        self.assertEqual(SeriesTmdbLink.objects.get(show=a).tmdb_id, 20574)

    def test_conflicting_titles_are_not_merged_from_tmdb_alone(self):
        for n, title in enumerate(('Slayers', 'Slayers Next'), start=1):
            show = Show.objects.create(title=title, original_title=title, type='Series',
                                       year=1994+n, kinopub_id=n)
            SeriesTmdbLink.objects.create(show=show, tmdb_id=26318, title_verified=True,
                                         evidence_url='https://www.wikidata.org/entity/Q1')
        call_command('merge_verified_series_duplicates', apply=True, verbosity=0)
        self.assertEqual(Show.objects.count(), 2)
