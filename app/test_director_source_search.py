from types import SimpleNamespace
from unittest.mock import Mock

from django.test import SimpleTestCase

from app.management.commands.audit_director_candidates import find_confirmed_movie_details


class DirectorSourceSearchTests(SimpleTestCase):
    def test_search_requires_exact_year_title_and_director(self):
        client = Mock()
        client._get_catalog_json.return_value = {'results': [
            {'id': 123, 'original_title': 'Ebenezer', 'release_date': '2026-12-01'},
        ]}
        client.get_details.return_value = {'id': 123, 'credits': {'crew': [
            {'id': 42, 'job': 'Director'},
        ]}}
        show = SimpleNamespace(original_title='Ebenezer', year=2026)
        self.assertIsNotNone(find_confirmed_movie_details(client, show, [SimpleNamespace(tmdb_id=42)]))
        self.assertIsNone(find_confirmed_movie_details(client, show, [SimpleNamespace(tmdb_id=43)]))
