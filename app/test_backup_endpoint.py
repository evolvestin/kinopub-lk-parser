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
        next_allowed = self.client_redis.hget(self.key, 'next_allowed_at')
        self.assertEqual(self.client_redis.ttl(self.key), -1)
        endpoint.record_backup_duration(12.5)
        self.assertEqual(self.client_redis.hget(self.key, 'next_allowed_at'), next_allowed)
        self.assertEqual(self.client.get('/backup').json(), {'duration_seconds': 12.5})
        send_task.assert_called_once()
        self.client_redis.hset(self.key, 'next_allowed_at', 0)
        self.assertEqual(self.client.get('/backup').json(), {'duration_seconds': 12.5})
        self.assertEqual(send_task.call_count, 2)
        endpoint.record_backup_duration(15)
        self.assertEqual(self.client.get('/backup').json(), {'duration_seconds': 15})

    @patch('app.backup_endpoint.current_app.send_task')
    def test_migrates_expiring_hash(self, send_task):
        self.client_redis.hset(self.key, mapping={'duration_seconds': 9, 'reservation_id': 'old'})
        self.client_redis.expire(self.key, 60)
        self.assertEqual(self.client.get('/backup').json(), {'duration_seconds': 9})
        self.assertEqual(self.client_redis.ttl(self.key), -1)
        self.assertIsNotNone(self.client_redis.hget(self.key, 'next_allowed_at'))
        send_task.assert_not_called()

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
