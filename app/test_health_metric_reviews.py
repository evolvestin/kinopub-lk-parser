from django.db import connection
from django.test import TestCase
from datetime import timedelta
from django.utils import timezone

from app.models import HealthMetricReview, Person, Show, ShowCrew, SeriesParticipation, SeriesPersonIdentity
from app.services.health_metric_reviews import (
    director_groups, person_fingerprint, reviewed_group_counts, series_groups, staged_director_counts,
)
from app.services.metrics import _unused_persons_queryset, calculate_unused_persons_metric
from app.services.person_link_health import calculate_same_name_director_candidates_metric
from app.services.series_duplicate_health import calculate_series_duplicate_candidates


class HealthMetricReviewTests(TestCase):
    def review_group(self, kind, query):
        sql, params = query
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            row = cursor.fetchone()
        subject, fingerprint = row[-2:]
        HealthMetricReview.objects.create(kind=kind, subject=subject, fingerprint=fingerprint,
                                          reason='reviewed_unresolved')

    def test_unused_review_reopens_on_identity_change(self):
        person = Person.objects.create(name='Unknown')
        fp = Person.objects.filter(pk=person.pk).annotate(fp=person_fingerprint()).values_list('fp', flat=True).get()
        HealthMetricReview.objects.create(kind='unused_person', subject=str(person.pk), fingerprint=fp,
                                          reason='reviewed_no_role_evidence')
        self.assertEqual(calculate_unused_persons_metric()[0]['value'], 0)
        Person.objects.filter(pk=person.pk).update(tmdb_id=123)
        self.assertEqual(calculate_unused_persons_metric()[0]['value'], 1)

    def test_director_review_reopens_on_new_identity(self):
        show = Show.objects.create(title='Test', type='Movie')
        a = Person.objects.create(name='Alex')
        b = Person.objects.create(name='Alex')
        ShowCrew.objects.create(show=show, person=a, profession='Director')
        ShowCrew.objects.create(show=show, person=b, profession='Director')
        self.review_group('director', director_groups([show.pk]))
        result = calculate_same_name_director_candidates_metric()[0]
        self.assertEqual((result['value'], result['excluded']), (0, 1))
        sql, params = director_groups()
        self.assertEqual(staged_director_counts(), reviewed_group_counts('director', sql, params))
        self.assertEqual(staged_director_counts(), {'value': 0, 'excluded': 1})
        Person.objects.filter(pk=b.pk).update(kinopoisk_person_id=42)
        self.assertEqual(calculate_same_name_director_candidates_metric()[0]['value'], 1)

    def test_series_review_reopens_on_title_change(self):
        Show.objects.create(title='Series', original_title='Series', type='Series', year=2020, kinopub_id=1)
        other = Show.objects.create(title='Series', original_title='Series', type='Series', year=2020, tmdb_id=2)
        self.review_group('series', series_groups())
        result = calculate_series_duplicate_candidates()[0]
        self.assertEqual((result['value'], result['excluded']), (0, 1))
        Show.objects.filter(pk=other.pk).update(tmdb_id=3)
        self.assertEqual(calculate_series_duplicate_candidates()[0]['value'], 1)

    def test_old_unidentifiable_person_is_deferred_until_identity_arrives(self):
        person = Person.objects.create(name='Unknown')
        Person.objects.filter(pk=person.pk).update(created_at=timezone.now()-timedelta(days=31))
        result = calculate_unused_persons_metric()[0]
        self.assertEqual((result['value'], result['excluded']), (0, 1))
        Person.objects.filter(pk=person.pk).update(kinopoisk_person_id=123)
        self.assertEqual(calculate_unused_persons_metric()[0]['value'], 1)

    def test_distinct_tmdb_ids_are_deferred_but_shared_kp_photo_reopens(self):
        show = Show.objects.create(title='Test', type='Movie')
        a = Person.objects.create(name='Alex', tmdb_id=1, kp_photo_url='https://example.org/a')
        b = Person.objects.create(name='Alex', tmdb_id=2, kp_photo_url='https://example.org/b')
        ShowCrew.objects.create(show=show, person=a, profession='Director')
        ShowCrew.objects.create(show=show, person=b, profession='Director')
        result = calculate_same_name_director_candidates_metric()[0]
        self.assertEqual((result['value'], result['excluded']), (0, 1))
        Person.objects.filter(pk=b.pk).update(kp_photo_url=a.kp_photo_url)
        self.assertEqual(calculate_same_name_director_candidates_metric()[0]['value'], 1)

    def test_distinct_kp_ids_without_photos_are_distinct_source_identities(self):
        show = Show.objects.create(title='Test', type='Movie')
        a = Person.objects.create(name='Alex', kinopoisk_person_id=1)
        b = Person.objects.create(name='Alex', kinopoisk_person_id=2)
        ShowCrew.objects.create(show=show, person=a, profession='Director')
        ShowCrew.objects.create(show=show, person=b, profession='Director')
        result = calculate_same_name_director_candidates_metric()[0]
        self.assertEqual((result['value'], result['excluded']), (0, 1))
        Person.objects.filter(pk=b.pk).update(kinopoisk_person_id=1)
        self.assertEqual(calculate_same_name_director_candidates_metric()[0]['value'], 1)

    def test_unused_count_matches_source_relationships(self):
        show = Show.objects.create(title='Series', type='Series', tmdb_id=10)
        crew = Person.objects.create(name='Crew')
        alias = Person.objects.create(name='Alias', master_person=crew)
        credit = ShowCrew.objects.create(show=show, person=alias, profession='Director')
        ShowCrew.objects.filter(pk=credit.pk).update(canonical_person_id=None)
        episode = Person.objects.create(name='Episode')
        linked = Person.objects.create(name='Linked')
        SeriesParticipation.objects.create(show=show, person=episode, role='director', source='tmdb')
        SeriesPersonIdentity.objects.create(tmdb_person=episode, local_person=linked, evidence_url='https://example.org')
        Person.objects.create(name='Unused')
        self.assertEqual(calculate_unused_persons_metric()[0]['value'], _unused_persons_queryset().count())
