from unittest.mock import patch
from uuid import uuid4

from django.test import SimpleTestCase

from app import backup_endpoint as endpoint


class BackupSignalTests(SimpleTestCase):
    def setUp(self):
        self.key = f'{endpoint.BACKUP_STATE_KEY}:test:{uuid4().hex}'
        key_patch = patch.object(endpoint, 'BACKUP_STATE_KEY', self.key)
        key_patch.start()
        self.addCleanup(key_patch.stop)
        self.client_redis = endpoint._redis()
        self.addCleanup(self.client_redis.close)
        self.addCleanup(self.client_redis.delete, self.key)

    @patch('app.backup_endpoint.current_app.send_task')
    def test_cooldown_and_duration(self, send_task):
        self.assertEqual(self.client.get('/backup').json(), {'duration_seconds': None})
        reservation = send_task.call_args.kwargs['args'][0]
        ttl = self.client_redis.ttl(self.key)
        self.assertGreater(ttl, endpoint.COOLDOWN_SECONDS - 10)
        endpoint.record_backup_duration(reservation, 12.5)
        self.assertLessEqual(self.client_redis.ttl(self.key), ttl)
        self.assertEqual(self.client.get('/backup').json(), {'duration_seconds': 12.5})
        send_task.assert_called_once()
        self.client_redis.delete(self.key)
        self.client.get('/backup')
        endpoint.record_backup_duration(reservation, 99)
        self.assertEqual(self.client.get('/backup').json(), {'duration_seconds': None})

    @patch('app.backup_endpoint.current_app.send_task', side_effect=RuntimeError('broker'))
    def test_broker_failure_keeps_cooldown(self, send_task):
        self.assertEqual(self.client.get('/backup').status_code, 200)
        self.assertEqual(self.client.get('/backup').json(), {'duration_seconds': None})
        send_task.assert_called_once()

    def test_redis_failure_returns_200(self):
        with patch('app.backup_endpoint._redis', side_effect=RuntimeError('redis')):
            response = self.client.get('/backup')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'duration_seconds': None})
