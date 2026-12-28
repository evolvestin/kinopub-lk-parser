from unittest.mock import patch

from django.db import connection
from django.test import TestCase

from app.services.metrics import calculate_unused_persons_metric


class UnusedPersonMetricSettingsTests(TestCase):
    def settings(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT current_setting('max_parallel_workers_per_gather'), current_setting('jit')"
            )
            return cursor.fetchone()

    def test_fresh_count_disables_parallel_workers_and_restores_settings(self):
        before = self.settings()
        observed = []

        def count(**kwargs):
            observed.append(self.settings())
            return {'total': 7, 'reviewed': 0}

        with patch('app.services.metrics._unused_persons_queryset') as queryset, patch(
            'app.services.health_metric_reviews.person_review_query'
        ) as review:
            review.return_value = (queryset.return_value, None)
            queryset.return_value.aggregate.side_effect = count
            self.assertEqual(calculate_unused_persons_metric()[0]['value'], 7)
            queryset.assert_called_once()
        self.assertEqual(observed, [('0', 'off')])
        self.assertEqual(self.settings(), before)
