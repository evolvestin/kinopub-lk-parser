from unittest.mock import patch

from django.db import connection
from django.db.models import Value
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from app.models import (
    LogEntry, Person, Show, ShowCrew, ShowMetricAggregate, ShowMetricSummaryDirty,
    ShowMetricSummaryState, ViewHistory,
)
from app.public_site import _catalog_stats
from app.services.stats_calculator import _get_favorites
from app.tasks import _delete_logs_in_batches


class SlowQueryOptimizationTests(TestCase):
    def test_numeric_imdb_change_does_not_dirty_catalog_facts(self):
        show = Show.objects.create(title='Test', original_title='Test', imdb_rating=7.0)
        ShowMetricSummaryDirty.objects.filter(show_id=show.pk).delete()
        Show.objects.filter(pk=show.pk).update(imdb_rating=8.0, imdb_votes=42)
        self.assertFalse(ShowMetricSummaryDirty.objects.filter(show_id=show.pk).exists())
        Show.objects.filter(pk=show.pk).update(imdb_rating=None)
        self.assertTrue(ShowMetricSummaryDirty.objects.filter(show_id=show.pk).exists())

    def test_public_catalog_uses_ready_summary(self):
        ShowMetricSummaryState.objects.update_or_create(pk=1, defaults={'ready': True})
        ShowMetricAggregate.objects.update_or_create(
            metric_key='total_shows', show_type='', show_year=None, status='',
            defaults={'value': 123},
        )
        with (
            patch('app.public_site.cache.get_or_set', side_effect=lambda key, fn, timeout: fn()),
            CaptureQueriesContext(connection) as queries,
        ):
            self.assertEqual(_catalog_stats(), {'total': 123})
        self.assertFalse(any('COUNT(' in q['sql'].upper() for q in queries))

    def test_cleanup_preserves_excluded_logs_across_batches(self):
        LogEntry.objects.bulk_create([
            LogEntry(level='INFO', module='test', message=message)
            for message in ['remove', 'keep', 'remove', 'remove']
        ])
        _delete_logs_in_batches(LogEntry.objects.exclude(message='keep'), batch_size=1)
        self.assertEqual(list(LogEntry.objects.values_list('message', flat=True)), ['keep'])

    def test_actor_ranking_uses_joined_credit(self):
        show = Show.objects.create(title='Test', original_title='Test', type='Movie')
        actor = Person.objects.create(name='Actor')
        ShowCrew.objects.create(show=show, person=actor, profession='Actor')
        history = ViewHistory.objects.create(show=show)
        base = ViewHistory.objects.filter(pk=history.pk)
        with CaptureQueriesContext(connection) as queries:
            result = _get_favorites(base, base.annotate(final_duration=Value(0)))
        self.assertTrue(result['actors']['others'], str([q['sql'] for q in queries if 'CANONICAL_ID' in q['sql'].upper()]))
        self.assertEqual(result['actors']['others'][0]['id'], actor.pk)
        ranking_sql = [
            q['sql'] for q in queries
            if 'COUNT(DISTINCT' in q['sql'].upper() and 'CANONICAL_ID' in q['sql'].upper()
        ]
        self.assertTrue(ranking_sql)
        self.assertTrue(all('EXISTS(' not in sql.upper() for sql in ranking_sql))
