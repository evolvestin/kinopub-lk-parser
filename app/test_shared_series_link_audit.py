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
        client.return_value.get_series_title_evidence.return_value = {
            'id': 123, 'name': 'Correct', 'original_name': 'Correct',
        }
        call_command('audit_shared_series_links', '--apply')
        link.refresh_from_db()
        self.assertFalse(link.title_verified)
