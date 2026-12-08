import gzip
import tempfile
from datetime import datetime, timezone
from io import StringIO
from unittest import skipUnless
from unittest.mock import patch

from django.db import connection
from django.test import SimpleTestCase, TestCase

from app.management.commands.syncimdbdata import Command
from app.models import ExternalRating, Show, ShowMetricSummaryDirty


class ImdbSyncHelperTests(SimpleTestCase):
    def test_postgres_copy_progress_uses_stdout_not_database_logger(self):
        command = Command()
        command.stdout = StringIO()

        with patch('app.management.commands.syncimdbdata.logger.info') as log_info, patch(
            'app.management.commands.syncimdbdata.time.monotonic', return_value=5.0
        ):
            command._write_postgres_copy_progress(250000, 0.0)

        self.assertIn('250000 rating rows received', command.stdout.getvalue())
        self.assertIn('(50000.0 rows/s)', command.stdout.getvalue())
        log_info.assert_not_called()

    def test_extract_imdb_id_from_http_url(self):
        self.assertEqual(
            Command._extract_imdb_id('http://www.imdb.com/title/tt0077806'),
            'tt0077806',
        )

    def test_extract_imdb_id_from_https_url_with_trailing_slash(self):
        self.assertEqual(
            Command._extract_imdb_id('https://www.imdb.com/title/tt5463162/'),
            'tt5463162',
        )

    def test_extract_imdb_id_returns_none_for_missing_url(self):
        self.assertIsNone(Command._extract_imdb_id(None))


class ImdbBasicsImportTests(TestCase):
    def test_unrated_series_is_imported_without_episodes(self):
        with tempfile.NamedTemporaryFile(suffix='.tsv.gz') as file:
            with gzip.open(file.name, 'wt', encoding='utf-8') as dataset:
                dataset.write('tconst\ttitleType\tprimaryTitle\toriginalTitle\tstartYear\n')
                dataset.write('tt13918446\ttvSeries\tHarry Potter\tHarry Potter\t2026\n')
            Command()._process_basics(file.name, {'tvSeries': 'Series'}, set(), True, 100)
        self.assertTrue(Show.objects.filter(imdb_id='tt13918446', type='Series').exists())

    def test_existing_url_only_title_is_not_imported_twice(self):
        Show.objects.create(title='Существующий сериал', imdb_url='https://www.imdb.com/title/tt13918446/')
        cmd = Command()
        with patch.object(cmd, '_download_dataset', return_value='/nonexistent'), \
             patch.object(cmd, '_process_basics', return_value={'processed': 0, 'created': 0}) as basics, \
             patch.object(cmd, '_process_ratings', return_value={'updated': 0, 'url_fallback': 0, 'ids_backfilled': 0, 'external_updated': 0}), \
             patch.object(cmd, '_mark_stale_imdb_rating_availability', return_value=0):
            cmd.handle(types='tvSeries', add_missing=True, batch_size=100)
        self.assertIn('tt13918446', basics.call_args.args[2])


class ImdbUrlFallbackMapTests(TestCase):
    def test_map_keeps_only_urls_that_differ_from_direct_imdb_id(self):
        direct_match = Show.objects.create(
            title='Direct IMDb match',
            imdb_id='tt1000001',
            imdb_url='https://www.imdb.com/title/tt1000001/',
        )
        url_only = Show.objects.create(
            title='IMDb URL only',
            imdb_url='https://www.imdb.com/title/tt1000002/',
        )
        mismatched = Show.objects.create(
            title='IMDb URL alias',
            imdb_id='tt1000003',
            imdb_url='https://www.imdb.com/title/tt1000004/',
        )

        url_map = Command._build_imdb_url_map()

        self.assertNotIn('tt1000001', url_map)
        self.assertEqual(url_map['tt1000002'], [url_only.id])
        self.assertEqual(url_map['tt1000004'], [mismatched.id])
        self.assertNotIn(direct_match.id, url_map.get('tt1000001', []))


class ImdbPostgresBulkRatingImportTests(TestCase):
    @skipUnless(connection.vendor == 'postgresql', 'PostgreSQL COPY importer only runs on PostgreSQL')
    def test_copy_import_updates_direct_and_url_fallback_ratings(self):
        direct = Show.objects.create(
            title='Direct IMDb title', imdb_id='tt1000001', imdb_url='https://www.imdb.com/title/tt1000001/'
        )
        fallback = Show.objects.create(
            title='URL-only IMDb title', imdb_url='https://www.imdb.com/title/tt1000002/'
        )
        direct_external = ExternalRating.objects.create(show=direct)
        fallback_external = ExternalRating.objects.create(show=fallback)

        with tempfile.NamedTemporaryFile(suffix='.tsv.gz') as file:
            with gzip.open(file.name, 'wt', encoding='utf-8') as dataset:
                dataset.write('tconst\taverageRating\tnumVotes\n')
                dataset.write('tt1000001\t8.2\t125\n')
                dataset.write('tt1000002\t7.4\t75\n')
            result = Command()._process_ratings_postgres(
                file.name,
                {'tt1000002': [fallback.id]},
                datetime(2026, 12, 7, tzinfo=timezone.utc),
            )
            ShowMetricSummaryDirty.objects.filter(
                show_id__in=[direct.id, fallback.id]
            ).delete()
            repeat_result = Command()._process_ratings_postgres(
                file.name,
                {'tt1000002': [fallback.id]},
                datetime(2026, 12, 8, tzinfo=timezone.utc),
            )

        direct.refresh_from_db()
        fallback.refresh_from_db()
        direct_external.refresh_from_db()
        fallback_external.refresh_from_db()
        self.assertEqual((direct.imdb_rating, direct.imdb_votes, direct.imdb_rating_available), (8.2, 125, True))
        self.assertEqual((fallback.imdb_rating, fallback.imdb_votes, fallback.imdb_rating_available), (7.4, 75, True))
        self.assertEqual((direct_external.imdb, fallback_external.imdb), (8.2, 7.4))
        self.assertEqual(result['updated'], 2)
        self.assertEqual(result['url_fallback'], 1)
        self.assertEqual(repeat_result['updated'], 2)
        self.assertFalse(
            ShowMetricSummaryDirty.objects.filter(
                show_id__in=[direct.id, fallback.id]
            ).exists()
        )
