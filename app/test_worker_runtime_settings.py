from unittest.mock import patch

from django.test import SimpleTestCase

from kinopub_parser.celery import load_worker_runtime_settings


class WorkerRuntimeSettingsTests(SimpleTestCase):
    def test_retries_interrupted_generator_once(self):
        error = RuntimeError('generator raised StopIteration')
        error.__cause__ = StopIteration()
        with patch('app.runtime_config.load_runtime_settings', side_effect=[error, 44]) as load:
            load_worker_runtime_settings()
        self.assertEqual(load.call_count, 2)

    def test_other_runtime_errors_are_not_hidden(self):
        with patch('app.runtime_config.load_runtime_settings', side_effect=RuntimeError('failure')):
            with self.assertRaises(RuntimeError):
                load_worker_runtime_settings()
