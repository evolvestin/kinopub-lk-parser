from contextlib import contextmanager
from unittest.mock import Mock, patch

from celery.exceptions import Retry, SoftTimeLimitExceeded
from django.conf import settings
from django.test import SimpleTestCase, TestCase

from app import tasks
from app.models import Show
from shared.constants import ParserSessionType, RedisLock, RedisQueue


class FakeQueueRedis:
    def __init__(self, show_id):
        self.show_id = show_id
        self.requeued = []
        self.retry_attempts = 0
        self.cleared_keys = []

    def scard(self, _queue_name):
        return 1

    def spop(self, _queue_name, count):
        assert count == 50
        return [str(self.show_id).encode()]

    def sadd(self, _queue_name, *show_ids):
        self.requeued.extend(show_ids)

    def incr(self, _retry_key):
        self.retry_attempts += 1
        return self.retry_attempts

    def expire(self, _retry_key, _ttl):
        return True

    def delete(self, retry_key):
        self.cleared_keys.append(retry_key)


class MetricTaskRoutingTests(SimpleTestCase):
    def test_celery_child_startup_timeout_allows_slow_initialization(self):
        from kinopub_parser.celery import celery_app

        self.assertEqual(celery_app.conf.worker_proc_alive_timeout, 30.0)

    def test_cache_warmup_uses_single_metrics_queue(self):
        for task_name in (
            'app.tasks.warm_metrics_caches_task',
            'app.tasks.warm_duplicate_photo_urls_task',
            'app.tasks.warm_person_metric_pages_task',
        ):
            with self.subTest(task_name=task_name):
                self.assertEqual(settings.CELERY_TASK_ROUTES[task_name], {'queue': 'metrics'})

    def test_user_stats_refresh_uses_metrics_queue(self):
        self.assertEqual(
            settings.CELERY_TASK_ROUTES['app.tasks.refresh_user_stats_aggregate_task'],
            {'queue': 'metrics'},
        )


class MetricsSnapshotRequestCoalescingTests(SimpleTestCase):
    def test_only_the_first_snapshot_request_is_enqueued(self):
        with (
            patch('app.tasks.cache.add', side_effect=[True, False]),
            patch.object(tasks.update_site_metrics_task, 'apply_async') as enqueue,
        ):
            self.assertTrue(tasks.queue_site_metrics_snapshot())
            self.assertFalse(tasks.queue_site_metrics_snapshot())

        enqueue.assert_called_once_with(queue='metrics', expires=600)


class QueueRetryTests(TestCase):
    def test_missing_details_result_is_put_back_into_queue(self):
        show = Show.objects.create(
            kinopub_id=12345,
            title='Queued show',
            original_title='Queued show',
            type='Series',
        )
        redis_client = FakeQueueRedis(show.id)
        driver = Mock()
        process_func = Mock(return_value=None)

        with (
            patch('app.tasks.Redis.from_url', return_value=redis_client),
            patch('app.tasks.history_parser.initialize_driver_session', return_value=driver),
            patch('app.tasks.history_parser.close_driver'),
        ):
            tasks._process_batch_from_queue(
                RedisQueue.UPDATE_DETAILS,
                ParserSessionType.AUX,
                process_func,
            )

        process_func.assert_called_once_with(
            driver,
            show.kinopub_id,
            force=True,
            session_type=ParserSessionType.AUX,
        )
        self.assertEqual(redis_client.requeued, [show.id])
        self.assertEqual(redis_client.retry_attempts, 1)

    def test_successful_duration_result_clears_retry_state(self):
        show = Show.objects.create(
            kinopub_id=12346,
            title='Queued movie',
            original_title='Queued movie',
            type='Movie',
        )
        redis_client = FakeQueueRedis(show.id)
        driver = Mock()
        process_func = Mock(return_value=True)

        with (
            patch('app.tasks.Redis.from_url', return_value=redis_client),
            patch('app.tasks.history_parser.initialize_driver_session', return_value=driver),
            patch('app.tasks.history_parser.close_driver'),
            patch('app.tasks.BackupManager.schedule_backup'),
        ):
            tasks._process_batch_from_queue(
                RedisQueue.UPDATE_DURATIONS,
                ParserSessionType.MAIN,
                process_func,
            )

        self.assertEqual(redis_client.requeued, [])
        self.assertEqual(redis_client.cleared_keys, [
            tasks._queue_item_retry_key(RedisQueue.UPDATE_DURATIONS, show.id),
        ])


class MetricsSnapshotCoordinationTests(SimpleTestCase):
    def test_snapshot_retries_when_rating_writer_holds_shared_lock(self):
        acquired_locks = []

        @contextmanager
        def fake_lock(lock_name, _timeout=None, **_kwargs):
            acquired_locks.append(lock_name)
            yield lock_name != RedisLock.EXTERNAL_RATING_WRITES

        with (
            patch('app.tasks._redis_lock', side_effect=fake_lock),
            patch('app.tasks.generate_global_metrics_snapshot') as generate_snapshot,
            patch.object(tasks.update_site_metrics_task, 'retry', side_effect=Retry()),
        ):
            with self.assertRaises(Retry):
                tasks.update_site_metrics_task.run()

        self.assertEqual(
            acquired_locks,
            [
                RedisLock.METRICS_SNAPSHOT,
                RedisLock.CATALOG_WRITES,
                RedisLock.EXTERNAL_RATING_WRITES,
            ],
        )
        generate_snapshot.assert_not_called()
        self.assertIsNone(tasks.update_site_metrics_task.max_retries)

    def test_snapshot_timeout_retry_count_is_separate_from_lock_retries(self):
        @contextmanager
        def acquired_lock(_lock_name, _timeout=None, **_kwargs):
            yield True

        with (
            patch('app.tasks._redis_lock', side_effect=acquired_lock),
            patch('app.tasks.person_metric_summary_ready', return_value=True),
            patch('app.tasks.person_photo_metric_summary_ready', return_value=True),
            patch('app.tasks.show_metric_summary_ready', return_value=True),
            patch('app.tasks.metrics_statement_timeout'),
            patch(
                'app.tasks.generate_global_metrics_snapshot',
                side_effect=SoftTimeLimitExceeded(),
            ),
            patch.object(tasks.update_site_metrics_task, 'retry', side_effect=Retry()) as retry,
        ):
            with self.assertRaises(Retry):
                tasks.update_site_metrics_task.run(timeout_retries=1)

        self.assertEqual(retry.call_args.kwargs['kwargs'], {'timeout_retries': 2})

    def test_snapshot_timeout_limit_raises_original_timeout(self):
        @contextmanager
        def acquired_lock(_lock_name, _timeout=None, **_kwargs):
            yield True

        with (
            patch('app.tasks._redis_lock', side_effect=acquired_lock),
            patch('app.tasks.person_metric_summary_ready', return_value=True),
            patch('app.tasks.person_photo_metric_summary_ready', return_value=True),
            patch('app.tasks.show_metric_summary_ready', return_value=True),
            patch('app.tasks.metrics_statement_timeout'),
            patch(
                'app.tasks.generate_global_metrics_snapshot',
                side_effect=SoftTimeLimitExceeded(),
            ),
            patch.object(tasks.update_site_metrics_task, 'retry') as retry,
        ):
            with self.assertRaises(SoftTimeLimitExceeded):
                tasks.update_site_metrics_task.run(timeout_retries=2)

        retry.assert_not_called()

    def test_snapshot_waits_for_person_metric_summary_backfill(self):
        @contextmanager
        def acquired_lock(_lock_name, _timeout=None, **_kwargs):
            yield True

        with (
            patch('app.tasks._redis_lock', side_effect=acquired_lock),
            patch('app.tasks.person_metric_summary_ready', return_value=False),
            patch('app.tasks.generate_global_metrics_snapshot') as generate_snapshot,
            patch.object(tasks.update_site_metrics_task, 'retry', side_effect=Retry()) as retry,
        ):
            with self.assertRaises(Retry):
                tasks.update_site_metrics_task.run()

        retry.assert_called_once_with(countdown=300)
        generate_snapshot.assert_not_called()


class MetricsSnapshotPersistenceTests(TestCase):
    def test_snapshot_does_not_schedule_expensive_detail_cache_warmup(self):
        @contextmanager
        def acquired_lock(_lock_name, _timeout=None, **_kwargs):
            yield True

        with (
            patch('app.tasks._redis_lock', side_effect=acquired_lock),
            patch('app.tasks.person_metric_summary_ready', return_value=True),
            patch('app.tasks.person_photo_metric_summary_ready', return_value=True),
            patch('app.tasks.show_metric_summary_ready', return_value=True),
            patch('app.tasks.metrics_statement_timeout'),
            patch('app.tasks.generate_global_metrics_snapshot', return_value={'metric': 1}),
            patch('app.tasks.warm_metrics_caches_task.delay') as warmup,
        ):
            tasks.update_site_metrics_task.run()

        self.assertEqual(
            tasks.SiteMetric.objects.get(key='global_snapshot').data,
            {'metric': 1},
        )
        warmup.assert_not_called()


class RatingWriterLockRetryTests(SimpleTestCase):
    def _assert_unbounded_retry(self, task, expected_locks):
        acquired = iter([True] + [True] * (len(expected_locks) - 2) + [False])
        seen_locks = []

        @contextmanager
        def fake_lock(lock_name, _timeout=None, **_kwargs):
            seen_locks.append(lock_name)
            yield next(acquired)

        retry = patch.object(task, 'retry', side_effect=Retry())
        with (
            patch('app.tasks._redis_lock', side_effect=fake_lock),
            retry as retry_mock,
        ):
            with self.assertRaises(Retry):
                task.run()

        self.assertEqual(seen_locks, expected_locks)
        retry_mock.assert_called_once_with(countdown=900, max_retries=None)

    def test_poiskkino_catalog_lock_contention_does_not_exhaust_retries(self):
        self._assert_unbounded_retry(
            tasks.sync_poiskkino_ratings_task,
            [RedisLock.SYNC_POISKKINO_RATINGS, RedisLock.CATALOG_WRITES],
        )

    def test_poiskkino_rating_lock_contention_does_not_exhaust_retries(self):
        self._assert_unbounded_retry(
            tasks.sync_poiskkino_ratings_task,
            [
                RedisLock.SYNC_POISKKINO_RATINGS,
                RedisLock.CATALOG_WRITES,
                RedisLock.EXTERNAL_RATING_WRITES,
            ],
        )

    def test_imdb_rating_lock_contention_does_not_exhaust_retries(self):
        self._assert_unbounded_retry(
            tasks.sync_imdb_data_task,
            [RedisLock.SYNC_IMDB_DATA, RedisLock.EXTERNAL_RATING_WRITES],
        )
