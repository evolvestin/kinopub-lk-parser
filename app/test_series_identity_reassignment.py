from types import SimpleNamespace

from django.test import SimpleTestCase

from app.management.commands.audit_shared_series_links import (
    can_reassign_identity, confirmed_link_winner, has_distinct_source_year,
)


class SeriesIdentityReassignmentTests(SimpleTestCase):
    def test_distinct_year_can_corroborate_wrong_direct_identity(self):
        owner = SimpleNamespace(year=1916, imdb_id=None)
        linked = SimpleNamespace(imdb_id=None)
        self.assertTrue(can_reassign_identity(owner, linked, {'first_air_date': '1983-01-10'}))

    def test_conflicting_external_identity_blocks_reassignment(self):
        owner = SimpleNamespace(year=1916, imdb_id=None)
        linked = SimpleNamespace(imdb_id='tt123')
        self.assertFalse(can_reassign_identity(owner, linked, {
            'first_air_date': '1983-01-10', 'external_ids': {'imdb_id': 'tt456'},
        }))

    def test_nearby_year_without_identity_evidence_is_insufficient(self):
        owner = SimpleNamespace(year=1983, imdb_id=None)
        linked = SimpleNamespace(imdb_id=None)
        self.assertFalse(can_reassign_identity(owner, linked, {'first_air_date': '1983-01-10'}))
        self.assertFalse(has_distinct_source_year(owner, {'first_air_date': '1983-01-10'}))

    def test_wrong_owner_can_be_cleared_without_overwriting_conflicting_identity(self):
        owner = SimpleNamespace(year=1916, imdb_id=None)
        linked = SimpleNamespace(imdb_id='tt123')
        details = {'first_air_date': '1983-01-10', 'external_ids': {'imdb_id': 'tt456'}}
        self.assertFalse(can_reassign_identity(owner, linked, details))
        self.assertTrue(has_distinct_source_year(owner, details))

    def test_only_unique_source_confirmed_link_wins(self):
        details = {'name': 'Example', 'first_air_date': '2012-01-01', 'external_ids': {'imdb_id': 'tt123'}}
        show = SimpleNamespace(title='Example', original_title='', year=2012, imdb_id='tt123')
        winner = SimpleNamespace(show=show)
        other = SimpleNamespace(show=SimpleNamespace(title='Example', original_title='', year=2013, imdb_id=None))
        self.assertIs(confirmed_link_winner([winner, other], details), winner)
        self.assertIsNone(confirmed_link_winner([winner, winner], details))
