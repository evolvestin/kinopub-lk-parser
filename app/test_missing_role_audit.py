from django.test import TestCase

from app.management.commands.audit_missing_person_roles import (
    apply_credits, catalog_credits, matching_shows,
)
from app.models import Person, SeriesParticipation, Show, ShowCrew


class MissingRoleAuditTests(TestCase):
    def test_rejects_wrong_person_and_incomplete_response(self):
        for payload in ({'id': 2, 'cast': [], 'crew': []}, {'id': 1, 'cast': []}):
            with self.assertRaises(ValueError):
                catalog_credits(payload, 1)

    def test_exact_title_ids_and_series_card_boundary(self):
        person = Person.objects.create(name='Person', tmdb_id=1)
        movie = Show.objects.create(title='Movie', type='Movie', tmdb_id=10)
        series = Show.objects.create(title='Series', type='Series', tmdb_id=20)
        rows = catalog_credits({'id': 1, 'cast': [
            {'id': 10, 'media_type': 'movie', 'character': 'Role'},
            {'id': 20, 'media_type': 'tv', 'episode_count': 3},
            {'id': 99, 'media_type': 'movie'},
        ], 'crew': []}, 1)
        movies, shows = matching_shows(rows)
        self.assertEqual(apply_credits(person, rows, movies, shows), (2, False))
        self.assertTrue(ShowCrew.objects.filter(show=movie, person=person).exists())
        self.assertFalse(ShowCrew.objects.filter(show=series, person=person).exists())
        self.assertEqual(SeriesParticipation.objects.get(show=series, person=person).episode_count, 3)
        self.assertEqual(apply_credits(person, rows, movies, shows), (0, False))
