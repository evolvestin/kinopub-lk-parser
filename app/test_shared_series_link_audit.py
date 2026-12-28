from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase

from app.models import SeriesTmdbLink, Show


class SharedSeriesLinkAuditTests(TestCase):
    @patch('app.management.commands.audit_shared_series_links.time.sleep')
    @patch('app.management.commands.audit_shared_series_links.TMDBClient')
    def test_only_disables_link_when_direct_show_matches_source(self, client, sleep):
        Show.objects.create(title='Correct', original_title='Correct', type='Series', tmdb_id=123)
        wrong = Show.objects.create(title='Other', original_title='Other', type='Series')
        link = SeriesTmdbLink.objects.create(show=wrong, tmdb_id=123, title_verified=True)
        client.return_value._get_catalog_json.return_value = {
            'id': 123, 'name': 'Correct', 'original_name': 'Correct',
        }
        call_command('audit_shared_series_links', '--apply')
        link.refresh_from_db()
        self.assertFalse(link.title_verified)

    @patch('app.management.commands.audit_shared_series_links.time.sleep')
    @patch('app.management.commands.audit_shared_series_links.TMDBClient')
    def test_corrects_direct_owner_only_with_matching_title_and_imdb(self, client, sleep):
        wrong = Show.objects.create(title='Wrong', original_title='Wrong', type='Series',
                                    tmdb_id=123, imdb_id='tt1111111')
        right = Show.objects.create(title='Correct', original_title='Correct', type='Series',
                                    imdb_id='tt2222222')
        SeriesTmdbLink.objects.create(show=right, tmdb_id=123, title_verified=True)
        client.return_value._get_catalog_json.return_value = {
            'id': 123, 'name': 'Correct', 'original_name': 'Correct',
            'external_ids': {'imdb_id': 'tt2222222'},
        }
        call_command('audit_shared_series_links', '--apply')
        wrong.refresh_from_db()
        right.refresh_from_db()
        self.assertIsNone(wrong.tmdb_id)
        self.assertEqual(right.tmdb_id, 123)

    @patch('app.management.commands.audit_shared_series_links.time.sleep')
    @patch('app.management.commands.audit_shared_series_links.TMDBClient')
    def test_merges_when_both_titles_match_source_alternatives(self, client, sleep):
        first = Show.objects.create(title='First', original_title='First', type='Series',
                                    tmdb_id=123, kinopub_id=456)
        second = Show.objects.create(title='Second', original_title='Second', type='Series')
        SeriesTmdbLink.objects.create(show=second, tmdb_id=123, title_verified=True)
        client.return_value._get_catalog_json.return_value = {
            'id': 123, 'name': 'First', 'original_name': 'Second',
        }
        call_command('audit_shared_series_links', '--apply')
        self.assertTrue(Show.objects.filter(pk=first.pk).exists())
        self.assertFalse(Show.objects.filter(pk=second.pk).exists())
