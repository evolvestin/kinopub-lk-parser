from django.test import TestCase
from django.db import connection
from django.test.utils import CaptureQueriesContext

from app.models import Person, Show, ShowCrew
from app.services.person_link_health import (
    PERSON_LINK_HEALTH_CHECKS,
    calculate_duplicate_kp_person_ids_metric,
    calculate_repeated_director_links_metric,
    calculate_same_name_director_candidates_metric,
)
from app.services.health_metric_fast import FAST_HEALTH_DATA_CHECKS


class PersonLinkHealthTests(TestCase):
    def setUp(self):
        self.show = Show.objects.create(title='Test', type='Movie')

    def credit(self, person, profession='Director'):
        return ShowCrew.objects.create(show=self.show, person=person, profession=profession)

    def value(self, metric):
        with CaptureQueriesContext(connection) as queries:
            result = metric()[0]['value']
        self.assertTrue(any('app_showcrew' in q['sql'] or 'app_person' in q['sql'] for q in queries))
        return result

    def test_repeated_links_and_namesakes_are_separate_fresh_checks(self):
        root = Person.objects.create(name='Alex', kinopoisk_person_id=12)
        alias = Person.objects.create(name='Alex', master_person=root)
        other = Person.objects.create(name='Alex', kinopoisk_person_id=12)
        actor = Person.objects.create(name='Alex')
        self.credit(root)
        self.credit(alias)
        self.credit(other)
        self.credit(actor, 'Actor')
        self.assertEqual(self.value(calculate_repeated_director_links_metric), 1)
        self.assertEqual(self.value(calculate_same_name_director_candidates_metric), 1)
        self.assertEqual(self.value(calculate_duplicate_kp_person_ids_metric), 1)

        ShowCrew.objects.filter(person=alias).delete()
        ShowCrew.objects.filter(person=other).delete()
        Person.objects.filter(pk=other.pk).update(master_person=root)
        self.assertEqual(self.value(calculate_repeated_director_links_metric), 0)
        self.assertEqual(self.value(calculate_same_name_director_candidates_metric), 0)
        self.assertEqual(self.value(calculate_duplicate_kp_person_ids_metric), 0)

    def test_daily_checks_are_included_in_endpoint_report(self):
        for check in PERSON_LINK_HEALTH_CHECKS:
            self.assertIn(check, FAST_HEALTH_DATA_CHECKS)

    def test_candidates_include_credits_without_canonical_id(self):
        first = Person.objects.create(name='Alex')
        second = Person.objects.create(name='Alex')
        self.credit(first)
        credit = self.credit(second)
        ShowCrew.objects.filter(pk=credit.pk).update(canonical_person_id=None)
        self.assertEqual(self.value(calculate_same_name_director_candidates_metric), 1)

    def test_groups_follow_renames_roles_ids_and_deletions(self):
        first = Person.objects.create(name='Alex', kinopoisk_person_id=33)
        second = Person.objects.create(name=' alex ', kinopoisk_person_id=33)
        alias = Person.objects.create(name='Alex', master_person=first)
        self.credit(first)
        other = self.credit(second)
        duplicate = self.credit(alias)
        self.assertEqual(self.value(calculate_duplicate_kp_person_ids_metric), 1)
        self.assertEqual(self.value(calculate_same_name_director_candidates_metric), 1)
        self.assertEqual(self.value(calculate_repeated_director_links_metric), 1)

        Person.objects.filter(pk=second.pk).update(name='Other', kinopoisk_person_id=34)
        self.assertEqual(self.value(calculate_duplicate_kp_person_ids_metric), 0)
        self.assertEqual(self.value(calculate_same_name_director_candidates_metric), 0)
        ShowCrew.objects.filter(pk=duplicate.pk).update(profession='Actor')
        self.assertEqual(self.value(calculate_repeated_director_links_metric), 0)
        ShowCrew.objects.filter(pk=other.pk).update(profession='Actor', en_profession='Director')
        Person.objects.filter(pk=second.pk).update(name='Alex', master_person=first)
        self.assertEqual(self.value(calculate_repeated_director_links_metric), 1)
        self.assertEqual(self.value(calculate_same_name_director_candidates_metric), 0)
        other.delete()
        self.assertEqual(self.value(calculate_repeated_director_links_metric), 0)
