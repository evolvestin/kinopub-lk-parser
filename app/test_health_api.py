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
