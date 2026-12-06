from unittest.mock import call, patch

from django.core.management import call_command
from django.test import TestCase

from app.models import Show


class EnrichFromTmdbTests(TestCase):
    @patch('app.management.commands.enrichfromtmdb.sync_show_from_tmdb', return_value=None)
    def test_enriches_imdb_only_show_by_imdb_id(self, sync_show_from_tmdb):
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
        )
        show.refresh_from_db()
        self.assertIsNotNone(show.tmdb_enrichment_checked_at)

    @patch('app.management.commands.enrichfromtmdb.sync_show_from_tmdb', return_value=None)
    def test_keeps_tmdb_id_only_shows_in_the_existing_enrichment_pass(self, sync_show_from_tmdb):
        show = Show.objects.create(
            tmdb_id=123,
            title='TMDB only',
            original_title='TMDB only',
            type='Movie',
        )

        call_command('enrichfromtmdb', limit=10)

        sync_show_from_tmdb.assert_has_calls(
            [
                call(
                    show_id=show.id,
                    tmdb_id=123,
                    imdb_id=None,
                    media_type='movie',
                )
            ]
        )
