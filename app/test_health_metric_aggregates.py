from django.test import TransactionTestCase

from app.models import Person, Show, ShowCrew, SeriesParticipation
from app.services.health_metric_aggregates import read_health_metric, refresh_health_metric_aggregates
from app.services.person_link_health import (
    calculate_repeated_director_links_metric, calculate_same_name_director_candidates_metric,
    calculate_duplicate_kp_person_ids_metric,
)
from app.services.metrics import calculate_unused_persons_metric


class HealthMetricAggregateTests(TransactionTestCase):
    def assert_matches_source(self):
        self.assertTrue(refresh_health_metric_aggregates())
        checks = {
            'director_links': calculate_repeated_director_links_metric,
            'director_candidates': calculate_same_name_director_candidates_metric,
            'kp_person_ids': calculate_duplicate_kp_person_ids_metric,
            'unused_persons': calculate_unused_persons_metric,
        }
        for key, check in checks.items():
            expected = check()[0]
            actual = read_health_metric(key, key)[0]
            self.assertEqual(actual['value'], expected['value'], key)
            self.assertEqual(actual.get('excluded', 0), expected.get('excluded', 0), key)

    def test_incremental_changes_match_source(self):
        show = Show.objects.create(title='Test', type='Series', tmdb_id=1)
        a = Person.objects.create(name='Alex', kinopoisk_person_id=11)
        b = Person.objects.create(name='Alex', kinopoisk_person_id=11)
        credit = ShowCrew.objects.create(show=show, person=a, profession='Director')
        ShowCrew.objects.create(show=show, person=b, profession='Director')
        self.assert_matches_source()
        Person.objects.filter(pk=b.pk).update(kinopoisk_person_id=12, name='Bob')
        self.assert_matches_source()
        credit.delete()
        self.assert_matches_source()
        participation = SeriesParticipation.objects.create(show=show, person=a, role='director', source='tmdb')
        self.assert_matches_source()
        participation.delete()
        self.assert_matches_source()
