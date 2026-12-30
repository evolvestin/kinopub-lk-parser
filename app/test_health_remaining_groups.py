from django.test import TransactionTestCase

from app.models import Person, Show
from app.services.health_remaining_groups import refresh_remaining_groups, series_candidates
from app.services.series_duplicate_health import calculate_series_duplicate_candidates
from app.services.metrics import calculate_duplicate_photo_urls_metric
from app.services.health_metric_aggregates import read_health_metric


class RemainingHealthGroupsTests(TransactionTestCase):
    def test_series_and_kp_groups_follow_source_changes(self):
        a = Show.objects.create(title='Series', original_title='Series', type='Series', year=2020, kinopub_id=10)
        b = Show.objects.create(title='Series', original_title='Series', type='Series', year=2020, tmdb_id=20)
        p = Person.objects.create(name='A', kp_photo_url='https://example.org/p', tmdb_id=1)
        q = Person.objects.create(name='B', kp_photo_url='https://example.org/p', tmdb_id=2)
        from app.services.person_photo_metric_summary import refresh_dirty_person_photo_groups
        refresh_dirty_person_photo_groups(force=True)
        self.assertTrue(refresh_remaining_groups())
        self.assertEqual(series_candidates()[0]['value'], calculate_series_duplicate_candidates()[0]['value'])
        def kp_count():
            return next(row['value'] for row in calculate_duplicate_photo_urls_metric() if row['name']=='KP дубликаты')
        self.assertEqual(read_health_metric('kp_photo_groups','kp')[0]['value'], kp_count())
        Show.objects.filter(pk=b.pk).update(title='Other')
        Person.objects.filter(pk=q.pk).update(kp_photo_url='https://example.org/q')
        refresh_dirty_person_photo_groups(force=True)
        self.assertTrue(refresh_remaining_groups())
        self.assertEqual(series_candidates()[0]['value'], calculate_series_duplicate_candidates()[0]['value'])
        self.assertEqual(read_health_metric('kp_photo_groups','kp')[0]['value'], kp_count())


    def test_shared_tmdb_direct_and_verified_links(self):
        from app.models import SeriesTmdbLink
        from app.services.series_duplicate_health import calculate_shared_series_tmdb_ids
        from app.services.health_remaining_groups import shared_series_tmdb_ids
        from app.services.person_photo_metric_summary import refresh_dirty_person_photo_groups
        a = Show.objects.create(title='A', original_title='A', type='Series', year=2020, tmdb_id=42)
        b = Show.objects.create(title='B', original_title='B', type='Series', year=2020)
        link = SeriesTmdbLink.objects.create(show=b, tmdb_id=42, title_verified=True)
        def check():
            refresh_dirty_person_photo_groups(force=True)
            self.assertTrue(refresh_remaining_groups())
            self.assertEqual(shared_series_tmdb_ids()[0]['value'], calculate_shared_series_tmdb_ids()[0]['value'])
        check()
        self.assertEqual(shared_series_tmdb_ids()[0]['value'], 1)
        link.title_verified = False
        link.save()
        check()
        self.assertEqual(shared_series_tmdb_ids()[0]['value'], 0)
        link.title_verified = True
        link.save()
        check()
        Show.objects.filter(pk=a.pk).update(type='Movie')
        check()
        self.assertEqual(shared_series_tmdb_ids()[0]['value'], 0)
