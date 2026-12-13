from threading import get_ident
from unittest.mock import ANY, patch

import requests

from django.core.management import call_command
from django.test import TestCase

from app.management.commands.enrichfromtmdb import Command
from app.models import Country, Genre, Person, Show, ShowCrew


class EnrichFromTmdbTests(TestCase):
    @patch('app.management.commands.enrichfromtmdb.sync_show_from_tmdb', return_value=None)
    @patch.object(Command, '_fetch_imdb_lookup', return_value=(None, None))
    def test_enriches_imdb_only_show_by_imdb_id(self, _fetch_imdb_lookup, sync_show_from_tmdb):
        show = Show.objects.create(
            imdb_id='tt1234567',
            imdb_url='https://www.imdb.com/title/tt1234567/',
            title='IMDb only',
            original_title='IMDb only',
            type='Movie',
        )

        call_command('enrichfromtmdb', limit=10)

        sync_show_from_tmdb.assert_called_once_with(
            show_id=show.id,
            tmdb_id=None,
            imdb_id='tt1234567',
            media_type='movie',
            imdb_lookup_result=(None, None),
            imdb_lookup_performed=True,
        )
        show.refresh_from_db()
        self.assertIsNotNone(show.tmdb_enrichment_checked_at)

    @patch('app.management.commands.enrichfromtmdb.sync_show_from_tmdb', return_value=None)
    @patch.object(Command, '_fetch_tmdb_details', return_value={'id': 321})
    @patch.object(Command, '_fetch_imdb_lookup', return_value=({'id': 321}, 'movie'))
    def test_prefetches_details_and_passes_them_to_serial_catalog_sync(
        self, lookup, details, sync_show_from_tmdb
    ):
        show = Show.objects.create(imdb_id='tt1234567', title='IMDb only', type='Movie')

        call_command('enrichfromtmdb', limit=1)

        lookup.assert_called_once()
        details.assert_called_once()
        self.assertEqual(details.call_args.args[:2], (321, 'movie'))
        sync_show_from_tmdb.assert_called_once_with(
            show_id=show.id,
            tmdb_id=None,
            imdb_id='tt1234567',
            media_type='movie',
            imdb_lookup_result=({'id': 321}, 'movie'),
            imdb_lookup_performed=True,
            tmdb_details={'id': 321},
            tmdb_details_performed=True,
        )

    @patch('app.management.commands.enrichfromtmdb.sync_show_from_tmdb')
    @patch.object(Command, '_fetch_imdb_lookup', return_value=(None, None))
    def test_catalog_sync_remains_serial_after_parallel_lookups(
        self, lookup, sync_show_from_tmdb
    ):
        shows = [
            Show.objects.create(imdb_id=f'tt123456{i}', title=f'IMDb only {i}', type='Movie')
            for i in range(2)
        ]
        main_thread = get_ident()
        sync_threads = []

        def sync_serially(**kwargs):
            sync_threads.append(get_ident())
            self.assertEqual(lookup.call_count, 2)
            return None

        sync_show_from_tmdb.side_effect = sync_serially

        call_command('enrichfromtmdb', limit=10)

        self.assertEqual(sync_threads, [main_thread, main_thread])
        self.assertEqual(lookup.call_count, 2)
        for show in shows:
            show.refresh_from_db()
            self.assertIsNotNone(show.tmdb_enrichment_checked_at)

    @patch('app.management.commands.enrichfromtmdb.sync_show_from_tmdb')
    @patch.object(Command, '_fetch_imdb_lookup', side_effect=requests.Timeout('lookup timed out'))
    def test_lookup_timeout_is_logged_and_left_retryable(self, _lookup, sync_show_from_tmdb):
        show = Show.objects.create(imdb_id='tt1234567', title='IMDb only', type='Movie')

        call_command('enrichfromtmdb', limit=10)

        sync_show_from_tmdb.assert_not_called()
        show.refresh_from_db()
        self.assertIsNone(show.tmdb_enrichment_checked_at)

    @patch('app.management.commands.enrichfromtmdb.sync_show_from_tmdb', return_value=None)
    @patch.object(Command, '_fetch_tmdb_details', return_value=None)
    def test_keeps_tmdb_id_only_shows_in_the_existing_enrichment_pass(
        self, _fetch_details, sync_show_from_tmdb
    ):
        show = Show.objects.create(
            tmdb_id=123,
            title='TMDB only',
            original_title='TMDB only',
            type='Movie',
        )

        call_command('enrichfromtmdb', limit=10)

        sync_show_from_tmdb.assert_called_once()
        kwargs = sync_show_from_tmdb.call_args.kwargs
        self.assertEqual(
            {key: kwargs[key] for key in ('show_id', 'tmdb_id', 'imdb_id', 'media_type')},
            {'show_id': show.id, 'tmdb_id': 123, 'imdb_id': None, 'media_type': 'movie'},
        )
        self.assertIsNone(kwargs['tmdb_details'])
        self.assertTrue(kwargs['tmdb_details_performed'])

    @patch('app.management.commands.enrichfromtmdb.sync_show_from_tmdb', return_value=None)
    @patch.object(Command, '_fetch_tmdb_details', return_value={'id': 321})
    def test_prioritizes_posterless_tmdb_show_over_older_imdb_only_backlog(
        self, _fetch_details, sync_show_from_tmdb
    ):
        imdb_only = Show.objects.create(
            imdb_id='tt1234567',
            title='Older IMDb only',
            original_title='Older IMDb only',
            type='Movie',
        )
        tmdb_show = Show.objects.create(
            tmdb_id=321,
            title='Posterless',
            original_title='Posterless',
            type='Movie',
            year=2020,
            plot='Complete metadata except poster',
        )
        genre = Genre.objects.create(name='Drama')
        country = Country.objects.create(name='France')
        person = Person.objects.create(name='Director')
        tmdb_show.genres.add(genre)
        tmdb_show.countries.add(country)
        ShowCrew.objects.create(show=tmdb_show, person=person, profession='Director')
        call_command('enrichfromtmdb', limit=1)

        sync_show_from_tmdb.assert_called_once()
        self.assertEqual(sync_show_from_tmdb.call_args.kwargs['show_id'], tmdb_show.id)
        imdb_only.refresh_from_db()
        self.assertIsNone(imdb_only.tmdb_enrichment_checked_at)

    @patch('app.management.commands.enrichfromtmdb.sync_show_from_tmdb', return_value=None)
    @patch.object(Command, '_fetch_imdb_lookup', return_value=(None, None))
    def test_advances_past_complete_tmdb_rows_without_external_requests(
        self, _fetch_imdb_lookup, sync_show_from_tmdb
    ):
        complete = Show.objects.create(
            tmdb_id=321,
            title='Already complete',
            original_title='Already complete',
            type='Movie',
            year=2020,
            plot='Plot',
            tmdb_poster_path='/poster.jpg',
        )
        complete.genres.add(Genre.objects.create(name='Drama'))
        complete.countries.add(Country.objects.create(name='France'))
        person = Person.objects.create(name='Director')
        ShowCrew.objects.create(show=complete, person=person, profession='Director')
        imdb_only = Show.objects.create(
            imdb_id='tt7654321',
            title='IMDb only',
            original_title='IMDb only',
            type='Movie',
        )

        call_command('enrichfromtmdb', limit=1)

        sync_show_from_tmdb.assert_called_once()
        self.assertEqual(sync_show_from_tmdb.call_args.kwargs['show_id'], imdb_only.id)
        _fetch_imdb_lookup.assert_called_once_with('tt7654321', ANY)
        complete.refresh_from_db()
        self.assertIsNotNone(complete.tmdb_enrichment_checked_at)
        imdb_only.refresh_from_db()
        self.assertIsNotNone(imdb_only.tmdb_enrichment_checked_at)
