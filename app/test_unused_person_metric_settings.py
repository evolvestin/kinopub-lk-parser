from unittest.mock import patch

from django.db import connection
from django.test import TestCase

from app.services.metrics import calculate_unused_persons_metric


class UnusedPersonMetricSettingsTests(TestCase):
    def settings(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT current_setting('max_parallel_workers_per_gather'), current_setting('jit'), current_setting('enable_parallel_hash')"
            )
            return cursor.fetchone()

    def test_fresh_count_disables_parallel_hash_and_restores_settings(self):
        before = self.settings()
        observed = []

        def count():
            observed.append(self.settings())
            return {'value': 7, 'excluded': 0}

        with patch('app.services.health_metric_reviews.unused_review_counts', side_effect=count) as check:
            self.assertEqual(calculate_unused_persons_metric()[0]['value'], 7)
            check.assert_called_once()
        self.assertEqual(observed, [('2', 'off', 'off')])
        self.assertEqual(self.settings(), before)
