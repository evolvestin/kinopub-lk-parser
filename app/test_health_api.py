import json
from datetime import timedelta
from unittest.mock import patch

from django.test import SimpleTestCase
from django.utils import timezone

from app.health_api import _collect_fast_health_report, _response


class HealthReportResponseTests(SimpleTestCase):
    def test_only_problem_metrics_are_returned_even_for_old_reports(self):
        report = {
            'cached_at': (timezone.now() - timedelta(minutes=1)).isoformat(),
            'metrics': {'ok': 0, 'problem': 4},
            'metric_exclusions': {'problem': 295},
        }
        payload = json.loads(_response(report).content)
        self.assertEqual(payload['metrics'], {'problem': 4})
        self.assertNotIn('metric_exclusions', payload)

    @patch('app.health_api.call_command')
    def test_collect_removes_zero_metrics_and_sanitizes_errors(self, command):
        def write_report(*args, **kwargs):
            kwargs['stdout'].write(json.dumps({
                'metrics': {'ok': 0, 'problem': 2},
                'metric_errors': ['private database error'],
            }))

        command.side_effect = write_report
        report = _collect_fast_health_report()
        self.assertEqual(report['metrics'], {'problem': 2})
        self.assertEqual(report['metric_errors'], ['fast_metric_aggregate'])


class PublicHealthBackgroundTests(SimpleTestCase):
    @patch('app.health_api.cache')
    def test_missing_report_returns_503_without_computing(self, cache):
        from django.test import RequestFactory
        from app.health_api import public_fast_health
        cache.get.return_value = None
        with patch('app.health_api._collect_fast_health_report') as collect:
            response = public_fast_health(RequestFactory().get('/health/'))
        self.assertEqual(response.status_code, 503)
        collect.assert_not_called()

    @patch('app.health_api.cache')
    def test_stale_report_is_served_without_computing(self, cache):
        from django.test import RequestFactory
        from app.health_api import public_fast_health
        cache.get.return_value = {
            'cached_at': (timezone.now() - timedelta(minutes=25)).isoformat(),
            'metrics': {},
        }
        with patch('app.health_api._collect_fast_health_report') as collect:
            response = public_fast_health(RequestFactory().get('/health/'))
        self.assertTrue(json.loads(response.content)['cache']['stale'])
        collect.assert_not_called()

    @patch('app.health_api._collect_fast_health_report')
    @patch('django.core.cache.cache')
    def test_task_skips_when_locked(self, cache, collect):
        from app.tasks import refresh_public_health_report_task
        cache.add.return_value = False
        refresh_public_health_report_task.run()
        collect.assert_not_called()
