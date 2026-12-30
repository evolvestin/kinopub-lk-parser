import functools
import logging
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import timedelta

from celery import shared_task
from celery.exceptions import Retry, SoftTimeLimitExceeded
from django.conf import settings
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from redis import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import Timeout as RequestsTimeout

from app import history_parser
from app.telegram_backup_manager import BackupManager
from app.models import (
    Code,
    LogEntry,
    Show,
    SiteMetric,
    TaskRun,
    ViewHistory,
    ViewUser,
    WishlistItem,
    WebAppAnalyticsEvent,
    UserStatsAggregate,
)
from app.services.error_aggregator import ErrorAggregator
from app.services.metrics import (
    PERSON_DETAIL_WARM_KEYS,
    generate_global_metrics_snapshot,
    invalidate_duplicate_photo_urls_cache,
    metrics_statement_timeout,
    warm_duplicate_photo_urls_cache,
)
from app.services.person_metric_summary import (
    person_metric_summary_ready,
    rebuild_person_metric_summaries,
)
from app.services.person_photo_metric_summary import (
    person_photo_metric_summary_ready,
    rebuild_person_photo_metric_summaries,
)
from app.services.show_metric_summary import (
    rebuild_show_metric_summaries,
    show_metric_summary_ready,
)
from app.services.stats_calculator import (
    GLOBAL_STATS_REFRESH_COOLDOWN_KEY,
    GLOBAL_STATS_SNAPSHOT_KEY,
    generate_global_stats,
    generate_user_stats,
)
from app.services.tmdb_client import sync_show_from_tmdb
from app.telegram_bot import TelegramSender
from app.utils import enqueue_show_update
from shared.constants import (
    SERIES_TYPES,
    ParserSessionType,
    RedisLock,
    RedisQueue,
    TaskRunStatus,
    UserRole,
)
from shared.formatters import format_se

_RELEASE_LOCK_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""

_RENEW_LOCK_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('expire', KEYS[1], ARGV[2])
end
return 0
"""

METRICS_SNAPSHOT_REQUEST_LOCK = 'metrics:snapshot:request_lock'
METRICS_SNAPSHOT_REQUEST_TTL = 120
GLOBAL_SUMMARY_BOOTSTRAP_LOCK = 'metrics:global_summary_bootstrap:queue_lock'
GLOBAL_SUMMARY_BOOTSTRAP_TTL = 4 * 60 * 60


def queue_site_metrics_snapshot():
    """Coalesce snapshot requests from closely spaced catalog writers."""
    if not cache.add(
        METRICS_SNAPSHOT_REQUEST_LOCK,
        True,
        timeout=METRICS_SNAPSHOT_REQUEST_TTL,
    ):
        return False

    try:
        update_site_metrics_task.apply_async(queue='metrics', expires=600)
    except Exception:
        cache.delete(METRICS_SNAPSHOT_REQUEST_LOCK)
        raise
    return True


def queue_global_metric_summaries_bootstrap():
    """Coalesce first-run rollup initialization when a snapshot finds them absent."""
    if not cache.add(
        GLOBAL_SUMMARY_BOOTSTRAP_LOCK,
        True,
        timeout=GLOBAL_SUMMARY_BOOTSTRAP_TTL,
    ):
        return False
    try:
        initialize_global_metric_summaries_task.apply_async(
            queue='metrics', expires=GLOBAL_SUMMARY_BOOTSTRAP_TTL
        )
    except Exception:
        cache.delete(GLOBAL_SUMMARY_BOOTSTRAP_LOCK)
        raise
    return True


@shared_task(name='app.tasks.request_site_metrics_snapshot_task')
def request_site_metrics_snapshot_task():
    queue_site_metrics_snapshot()

# Periodic tasks must not occupy a worker while waiting for a long-running
# catalog writer. Celery Beat will enqueue them again on the next interval.
SHARED_LOCK_WAIT_SECONDS = 300
# _redis_lock renews an acquired lock periodically. Keep the lease short so
# a worker killed without running context-manager cleanup cannot block metrics
# for hours; a healthy long-running writer keeps renewing it.
CATALOG_LOCK_TTL_SECONDS = 900

# Queue items are removed with Redis SPOP before the browser call starts. Keep
# transient failures retryable, but do not hammer KinoPub forever when a title
# permanently has no playlist or details page.
QUEUE_ITEM_RETRY_LIMIT = 3
QUEUE_ITEM_RETRY_TTL_SECONDS = 7 * 24 * 60 * 60
METRICS_TIMEOUT_RETRY_LIMIT = 2


def _queue_item_retry_key(queue_name, show_id):
    return f'queue:retry:{queue_name}:{show_id}'


def _requeue_failed_item(redis_client, queue_name, show_id, reason):
    retry_key = _queue_item_retry_key(queue_name, show_id)
    attempts = int(redis_client.incr(retry_key))
    redis_client.expire(retry_key, QUEUE_ITEM_RETRY_TTL_SECONDS)
    if attempts <= QUEUE_ITEM_RETRY_LIMIT:
        redis_client.sadd(queue_name, show_id)
        logging.warning(
            'Re-queued show %s in %s after failed processing (%d/%d): %s',
            show_id,
            queue_name,
            attempts,
            QUEUE_ITEM_RETRY_LIMIT,
            reason,
        )
        return True

    logging.error(
        'Dropped show %s from %s after %d failed processing attempts: %s',
        show_id,
        queue_name,
        attempts,
        reason,
    )
    return False


def _clear_item_retry_state(redis_client, queue_name, show_id):
    redis_client.delete(_queue_item_retry_key(queue_name, show_id))


@contextmanager
def _redis_lock(lock_name, timeout, warn_on_busy=True):
    redis_client = Redis.from_url(settings.CELERY_BROKER_URL)
    lock_key = f'lock:{lock_name}'
    lock_token = uuid.uuid4().hex
    acquired = redis_client.set(lock_key, lock_token, ex=timeout, nx=True)

    if not acquired and warn_on_busy:
        try:
            ttl = redis_client.ttl(lock_key)
        except Exception:
            ttl = 'unknown'
        logging.warning(
            'Lock acquisition failed for "%s". Resource is busy (ttl=%s seconds).',
            lock_name,
            ttl,
        )

    heartbeat_stop = threading.Event()
    heartbeat_thread = None
    heartbeat_interval = max(1, min(timeout / 3, 30))

    if acquired:

        def renew_lock():
            while not heartbeat_stop.wait(heartbeat_interval):
                try:
                    renewed = redis_client.eval(
                        _RENEW_LOCK_SCRIPT,
                        1,
                        lock_key,
                        lock_token,
                        timeout,
                    )
                    if not renewed:
                        logging.error('Lost ownership of Redis lock "%s".', lock_name)
                        return
                except Exception as e:
                    logging.warning('Failed to renew Redis lock %s: %s', lock_name, e)

        heartbeat_thread = threading.Thread(
            target=renew_lock,
            name=f'redis-lock-{lock_name}',
            daemon=True,
        )
        heartbeat_thread.start()

    try:
        yield acquired
    finally:
        if heartbeat_thread is not None:
            heartbeat_stop.set()
            heartbeat_thread.join(timeout=min(heartbeat_interval + 1, 5))
        if acquired:
            try:
                redis_client.eval(_RELEASE_LOCK_SCRIPT, 1, lock_key, lock_token)
            except Exception as e:
                logging.warning(f'Failed to release lock {lock_name}: {e}')
        try:
            redis_client.close()
        except Exception:
            pass


@contextmanager
def _wait_for_redis_lock(lock_name, lock_timeout, wait_timeout, interval=15):
    """Wait for a shared resource lock without starting competing DB work."""
    deadline = time.monotonic() + wait_timeout
    announced = False

    while time.monotonic() < deadline:
        with _redis_lock(lock_name, lock_timeout, warn_on_busy=False) as acquired:
            if acquired:
                yield True
                return

        if not announced:
            logging.info('Waiting for shared resource lock "%s".', lock_name)
            announced = True
        time.sleep(interval)

    logging.error(
        'Could not acquire shared resource lock "%s" within %s seconds.',
        lock_name,
        wait_timeout,
    )
    yield False


def single_instance_task(lock_name, timeout):
    """Декоратор для задач, требующих блокировки для предотвращения параллельного запуска."""

    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            # Важно: TTL блокировки должен быть чуть больше лимита задачи
            with _redis_lock(lock_name, timeout + 60) as acquired:
                if not acquired:
                    return
                try:
                    return func(*args, **kwargs)
                except SoftTimeLimitExceeded:
                    logging.error(f'Task {func.__name__} hit SoftTimeLimit.')
                    raise
                except Retry:
                    raise
                except Exception as e:
                    logging.error(f'Celery task {func.__name__} failed: {e}', exc_info=True)

        return wrapper

    return decorator


def safe_execution(func):
    """Декоратор для безопасного выполнения задач с логированием ошибок."""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except SoftTimeLimitExceeded:
            logging.critical(
                f'CRITICAL: Task {func.__name__} timed out (Soft limit). Force exiting.'
            )
            # Мы не ловим исключение здесь, чтобы Celery пометил задачу как Failed,
            # но логируем факт падения.
            raise
        except Retry:
            # Celery uses Retry as control flow. Do not turn a scheduled retry
            # into a false ERROR or swallow it as a successful task.
            raise
        except Exception as e:
            logging.error(f'Celery task: {func.__name__} failed: {e}', exc_info=True)

    return wrapper


def _allow_kinopub_task(manual=False):
    """Allow KinoPub work in PROD or after an explicit manual DEV request."""
    if settings.ENVIRONMENT == 'PROD' or manual:
        return True

    logging.warning(
        'KinoPub task is disabled outside PROD; use an explicit manual=True '
        'invocation for a local run.'
    )
    return False


@shared_task
@single_instance_task(lock_name=RedisLock.KINOPUB_BROWSER, timeout=7200)
def run_history_parser_task(manual=False):
    if not _allow_kinopub_task(manual=manual):
        return
    logging.info('Starting periodic history parser task.')
    history_parser.run_parser_session()


@shared_task
@single_instance_task(lock_name=RedisLock.KINOPUB_BROWSER, timeout=14400)
@safe_execution
def run_full_scan_task(manual=False):
    if not _allow_kinopub_task(manual=manual):
        return
    logging.info('Starting quarterly full scan task.')
    call_command('runfullscan')


@shared_task
@safe_execution
def expire_codes_task():
    logging.debug('Running periodic check for expired codes...')
    expiration_threshold = timezone.now() - timedelta(minutes=settings.CODE_LIFETIME_MINUTES)

    expired_codes = list(
        Code.objects.filter(created_at__lt=expiration_threshold).exclude(telegram_message_id=-1)
    )

    if expired_codes:
        logging.info('Found %d expired codes to mark in Telegram.', len(expired_codes))

        telegram_ids = [c.telegram_message_id for c in expired_codes]
        sender = TelegramSender()
        for telegram_id in telegram_ids:
            sender.edit_message_to_expired(telegram_id)

        Code.objects.filter(id__in=[c.id for c in expired_codes]).update(telegram_message_id=-1)

        BackupManager().schedule_backup()


def _delete_logs_in_batches(queryset, batch_size=1000):
    """Bound the number of log rows locked by each delete."""
    last_created = None
    last_id = None
    while True:
        page = queryset
        if last_created is not None:
            page = page.filter(
                Q(created_at__gt=last_created) | Q(created_at=last_created, pk__gt=last_id)
            )
        rows = list(page.order_by('created_at', 'pk').values_list('created_at', 'pk')[:batch_size])
        if not rows:
            break
        last_created, last_id = rows[-1]
        queryset.filter(pk__in=[pk for _, pk in rows]).delete()


@shared_task
@safe_execution
def cleanup_old_data_task():
    logging.info('Running periodic cleanup of logs, metrics and codes...')
    now = timezone.now()

    # 1. Очистка логов по уровням
    # INFO и DEBUG: храним 1 месяц (30 дней)
    cutoff_info = now - timedelta(days=30)
    _delete_logs_in_batches(
        LogEntry.objects.filter(created_at__lt=cutoff_info, level__in=['INFO', 'DEBUG'])
        .exclude(message__contains='New Episodes Parser Finished')
        .exclude(message__contains='Gap scanner finished successfully up to ID')
    )

    # WARNING: храним 2 месяца (60 дней)
    cutoff_warning = now - timedelta(days=60)
    _delete_logs_in_batches(LogEntry.objects.filter(created_at__lt=cutoff_warning, level='WARNING'))

    # ERROR и CRITICAL: храним 3 месяца (90 дней)
    cutoff_error = now - timedelta(days=90)
    _delete_logs_in_batches(
        LogEntry.objects.filter(created_at__lt=cutoff_error, level__in=['ERROR', 'CRITICAL'])
    )

    # 2. Очистка кодов
    # Коды храним 3 месяца (90 дней)
    cutoff_codes = now - timedelta(days=90)
    deleted_codes, _ = Code.objects.filter(received_at__lt=cutoff_codes).delete()

    # WebApp navigation and interaction telemetry is retained for 90 days.
    deleted_webapp_events, _ = WebAppAnalyticsEvent.objects.filter(created_at__lt=cutoff_codes).delete()

    # 3. Очистка метрик
    cutoff_metrics = now - timedelta(days=7)
    deleted_metrics, _ = (
        SiteMetric.objects.filter(created_at__lt=cutoff_metrics)
        .exclude(key=GLOBAL_STATS_SNAPSHOT_KEY)
        .delete()
    )

    # 4. Очистка старых файлов heartbeat
    deleted_hb_files = 0
    try:
        heartbeat_dir = settings.HEARTBEAT_DIR
        for hb_file in heartbeat_dir.glob('heartbeat_*'):
            if time.time() - os.path.getmtime(hb_file) > 3600:
                hb_file.unlink(missing_ok=True)
                deleted_hb_files += 1
    except Exception as e:
        logging.error(f'Failed to cleanup heartbeat files: {e}')

    logging.info(
        'Cleanup completed. Deleted metrics: %d, old codes: %d, WebApp events: %d, hb files: %d',
        deleted_metrics,
        deleted_codes,
        deleted_webapp_events,
        deleted_hb_files,
    )

    if deleted_codes > 0 or deleted_metrics > 0:
        BackupManager().schedule_backup()


@shared_task
@single_instance_task(lock_name=RedisLock.BACKUP, timeout=9 * 3600)
def backup_database(reservation_id=None):
    # pg_dump uses a consistent MVCC snapshot.  It does not need to stop a
    # browser session, and the long lock leaves room for a low-priority dump.
    started_at = time.monotonic()
    backup = BackupManager().perform_backup()
    if backup is not None:
        from app.backup_endpoint import record_backup_duration

        try:
            record_backup_duration(round(time.monotonic() - started_at, 3))
        except Exception:
            logging.exception('Could not record backup duration')


def _execute_admin_command_process(celery_task_id, task_run):
    task_run.status = TaskRunStatus.RUNNING
    task_run.celery_task_id = celery_task_id
    task_run.save()

    cmd = [sys.executable, 'manage.py', task_run.command]
    if task_run.arguments:
        cmd.extend(shlex.split(task_run.arguments))

    with (
        tempfile.TemporaryFile(mode='w+') as stdout_f,
        tempfile.TemporaryFile(mode='w+') as stderr_f,
    ):
        process = subprocess.Popen(
            cmd, stdout=stdout_f, stderr=stderr_f, cwd=settings.BASE_DIR, text=True
        )

        try:
            while True:
                task_run.refresh_from_db()
                if task_run.status == TaskRunStatus.STOPPED:
                    process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()

                    stdout_f.seek(0)
                    stderr_f.seek(0)
                    output = stdout_f.read() + '\n' + stderr_f.read()
                    task_run.output = output + '\n\n[System] Process terminated by user request.'
                    task_run.save()
                    return

                retcode = process.poll()
                if retcode is not None:
                    stdout_f.seek(0)
                    stderr_f.seek(0)
                    out_text = stdout_f.read()
                    err_text = stderr_f.read()

                    task_run.output = (out_text + '\n' + err_text).strip()

                    if retcode == 0:
                        task_run.status = TaskRunStatus.SUCCESS
                    else:
                        task_run.status = TaskRunStatus.FAILURE
                        task_run.error_message = f'Exit code: {retcode}'

                        full_log = err_text.strip() or out_text.strip() or 'No output captured'

                        if len(full_log) > 10000:
                            log_msg = (
                                f'{full_log[:5000]}\n... [middle truncated] ...\n{full_log[-5000:]}'
                            )
                        else:
                            log_msg = full_log

                        logging.error(
                            f"Task '{task_run.command}' failed (code {retcode}): {log_msg}"
                        )

                    task_run.updated_at = timezone.now()
                    task_run.save()
                    return

                time.sleep(1)

        except Exception as e:
            if process.poll() is None:
                process.kill()
            logging.error(
                f'Internal error executing command {task_run.command}: {e}', exc_info=True
            )
            task_run.status = TaskRunStatus.FAILURE
            task_run.error_message = f'Worker exception: {str(e)}'
            task_run.save()


@shared_task(bind=True)
def run_admin_command(self, task_run_id):
    try:
        task_run = TaskRun.objects.get(id=task_run_id)
    except TaskRun.DoesNotExist:
        return

    if task_run.command == 'resetlocks':
        _execute_admin_command_process(self.request.id, task_run)
        return

    browser_commands = {
        'runfullscan',
        'rungapscanner',
        'runhistoryparser',
        'runnewepisodes',
        'rundailysync',
        'updatedetails',
        'updatedurations',
        'scanbyids',
    }
    catalog_commands = {
        'fetchpersonphotos',
        'importfromtmdb',
    }
    catalog_and_rating_commands = {
        'syncpoiskkinoratings',
        'enrichfromtmdb',
    }
    rating_commands = {
        'syncimdbdata',
    }

    if task_run.command in browser_commands:
        with _redis_lock(RedisLock.KINOPUB_BROWSER, timeout=14400) as acquired:
            if not acquired:
                task_run.status = TaskRunStatus.FAILURE
                task_run.output = (
                    '[System] Отменено: другая браузерная задача KinoPub уже выполняется.'
                )
                task_run.error_message = 'KinoPub browser lock is busy'
                task_run.save()
                return
            _execute_admin_command_process(self.request.id, task_run)
    elif task_run.command in catalog_and_rating_commands:
        with _wait_for_redis_lock(
            RedisLock.CATALOG_WRITES,
            lock_timeout=CATALOG_LOCK_TTL_SECONDS,
            wait_timeout=SHARED_LOCK_WAIT_SECONDS,
        ) as catalog_acquired:
            if not catalog_acquired:
                task_run.status = TaskRunStatus.FAILURE
                task_run.output = '[System] Отменено: каталог сейчас обновляется другой задачей.'
                task_run.error_message = 'Catalog writes lock is busy'
                task_run.save()
                return
            with _wait_for_redis_lock(
                RedisLock.EXTERNAL_RATING_WRITES,
                lock_timeout=14400,
                wait_timeout=SHARED_LOCK_WAIT_SECONDS,
            ) as rating_acquired:
                if rating_acquired:
                    _execute_admin_command_process(self.request.id, task_run)
                else:
                    task_run.status = TaskRunStatus.FAILURE
                    task_run.output = (
                        '[System] Отменено: рейтинги сейчас обновляются другой задачей.'
                    )
                    task_run.error_message = 'External rating writes lock is busy'
                    task_run.save()
    elif task_run.command in catalog_commands:
        with _wait_for_redis_lock(
            RedisLock.CATALOG_WRITES,
            lock_timeout=CATALOG_LOCK_TTL_SECONDS,
            wait_timeout=SHARED_LOCK_WAIT_SECONDS,
        ) as acquired:
            if acquired:
                _execute_admin_command_process(self.request.id, task_run)
            else:
                task_run.status = TaskRunStatus.FAILURE
                task_run.output = '[System] Отменено: каталог сейчас обновляется другой задачей.'
                task_run.error_message = 'Catalog writes lock is busy'
                task_run.save()
    elif task_run.command in rating_commands:
        with _wait_for_redis_lock(
            RedisLock.EXTERNAL_RATING_WRITES,
            lock_timeout=14400,
            wait_timeout=SHARED_LOCK_WAIT_SECONDS,
        ) as acquired:
            if acquired:
                _execute_admin_command_process(self.request.id, task_run)
            else:
                task_run.status = TaskRunStatus.FAILURE
                task_run.output = '[System] Отменено: рейтинги сейчас обновляются другой задачей.'
                task_run.error_message = 'External rating writes lock is busy'
                task_run.save()
    else:
        _execute_admin_command_process(self.request.id, task_run)


@shared_task
@single_instance_task(lock_name=RedisLock.KINOPUB_BROWSER, timeout=3600)
def run_new_episodes_task(manual=False):
    if not _allow_kinopub_task(manual=manual):
        return
    logging.info('Starting new episodes parser task.')
    call_command('runnewepisodes')


@shared_task
@single_instance_task(lock_name=RedisLock.KINOPUB_BROWSER, timeout=14400)
def run_daily_sync_task(manual=False):
    if not _allow_kinopub_task(manual=manual):
        return
    logging.info('Starting Daily Synchronization Task via Celery.')
    call_command('rundailysync')


def _process_batch_from_queue(queue_name, session_type, process_func, batch_size=50):
    redis_client = Redis.from_url(settings.CELERY_BROKER_URL)

    count = redis_client.scard(queue_name)
    if count == 0:
        return

    logging.info(f'Found {count} items in {queue_name}. Starting batch processing...')

    raw_ids = redis_client.spop(queue_name, count=batch_size)
    if not raw_ids:
        return

    show_ids = [int(id_bytes) for id_bytes in raw_ids]
    logging.info(f'Processing batch of {len(show_ids)} shows: {show_ids}')

    driver = history_parser.initialize_driver_session(headless=True, session_type=session_type)
    if not driver:
        logging.error('Failed to init driver. Returning items to queue.')
        redis_client.sadd(queue_name, *show_ids)
        return

    processed_count = 0
    try:
        for idx, show_id in enumerate(show_ids, start=1):
            if idx > 1 and idx % 15 == 0:
                logging.info('Recycling Chrome driver to release memory...')
                try:
                    driver.restart()
                except Exception:
                    logging.error(
                        'Failed to re-init driver during recycling. Re-queueing remaining items.'
                    )
                    redis_client.sadd(queue_name, *show_ids[idx - 1 :])
                    break

            try:
                _ = driver.current_url

                try:
                    show = Show.objects.get(id=show_id)
                except Show.DoesNotExist:
                    logging.warning(f'Show {show_id} not found in DB, skipping.')
                    continue

                if session_type == 'aux':
                    if not show.kinopub_id:
                        logging.warning(
                            f'Show {show_id} has no kinopub_id, skipping details update.'
                        )
                        continue
                    result = process_func(
                        driver, show.kinopub_id, force=True, session_type=session_type
                    )
                    if result is None:
                        _requeue_failed_item(
                            redis_client,
                            queue_name,
                            show_id,
                            'details update returned no result',
                        )
                        continue
                else:
                    result = process_func(driver, show, session_type=session_type)
                    if result is False:
                        _requeue_failed_item(
                            redis_client,
                            queue_name,
                            show_id,
                            'duration update saved no rows',
                        )
                        continue

                _clear_item_retry_state(redis_client, queue_name, show_id)
                processed_count += 1
            except Exception as e:
                logging.error(f'Error processing show {show_id} in batch: {e}')
                if isinstance(e, SoftTimeLimitExceeded):
                    # The soft limit can interrupt the current item and leave
                    # the rest of the SPOP'ed batch in local memory. Restore
                    # the whole unprocessed tail before stopping the batch.
                    redis_client.sadd(queue_name, *show_ids[idx - 1 :])
                    logging.warning(
                        'Soft time limit interrupted %s; re-queued current and remaining items.',
                        show_id,
                    )
                    break
                if history_parser.is_fatal_selenium_error(e):
                    logging.critical('Fatal driver error. Stopping batch.')
                    redis_client.sadd(queue_name, *show_ids[idx - 1 :])
                    break
                if history_parser.is_recovery_stale_element_error(e):
                    logging.warning(
                        'Browser recovery invalidated elements for show %s. '
                        'Re-queueing this and remaining shows.',
                        show_id,
                    )
                    redis_client.sadd(queue_name, *show_ids[idx - 1 :])
                    break
                _requeue_failed_item(redis_client, queue_name, show_id, str(e))

        if processed_count > 0:
            logging.info(f'Batch finished. Processed {processed_count}/{len(show_ids)} items.')
            BackupManager().schedule_backup()

    finally:
        history_parser.close_driver(driver)


@safe_execution
@shared_task(
    bind=True,
    time_limit=2400,  # Жесткий лимит 40 мин
    soft_time_limit=1100,  # Мягкий лимит
)
@single_instance_task(lock_name=RedisLock.PROCESS_QUEUES, timeout=1200)
def process_queues_task(self, manual=False):
    """
    Объединенная задача для последовательной обработки очередей Redis.
    Блокировка занимается ТОЛЬКО если в очередях есть задачи.
    """
    if not _allow_kinopub_task(manual=manual):
        return

    # 1. Предварительная проверка наличия задач без захвата блокировки
    try:
        redis_client = Redis.from_url(settings.CELERY_BROKER_URL)
        count_details = redis_client.scard(RedisQueue.UPDATE_DETAILS)
        count_durations = redis_client.scard(RedisQueue.UPDATE_DURATIONS)

        if count_details == 0 and count_durations == 0:
            return

    except Exception as e:
        logging.error(f'Error checking Redis queues: {e}')
        return

    # 2. Очереди используют только browser resource lock.  Они не должны
    # блокироваться метриками, backup или внешними рейтингами.
    logging.info(
        f'Found items in queues (Details: {count_details}, Durations: {count_durations}). '
        'Acquiring KinoPub browser lock...'
    )

    with _redis_lock(RedisLock.KINOPUB_BROWSER, timeout=3600) as acquired:
        if not acquired:
            logging.warning('Skipping process_queues_task: KinoPub browser lock is busy.')
            return

        # 3. Processing Details (Aux account)
        if count_details > 0:
            try:
                _process_batch_from_queue(
                    queue_name=RedisQueue.UPDATE_DETAILS,
                    session_type=ParserSessionType.AUX,
                    process_func=history_parser.update_show_details,
                )
            except Exception as e:
                logging.error(f'Error during details processing phase: {e}', exc_info=True)

        # Небольшая пауза между сессиями для очистки ресурсов
        if count_details > 0 and count_durations > 0:
            time.sleep(5)

        # 4. Processing Durations (Main account)
        if count_durations > 0:
            try:
                _process_batch_from_queue(
                    queue_name=RedisQueue.UPDATE_DURATIONS,
                    session_type=ParserSessionType.MAIN,
                    process_func=history_parser.process_show_durations,
                )
            except Exception as e:
                logging.error(f'Error during durations processing phase: {e}', exc_info=True)


@shared_task
@safe_execution
def process_errors_task():
    """
    Периодическая задача для отправки накопленных ошибок в Telegram.
    Срабатывает раз в N минут (настраивается в агрегаторе), но запускается
    планировщиком чаще для проверки готовности.
    """

    try:
        aggregator = ErrorAggregator()
        batch = aggregator.get_batch_to_send()
    except RedisConnectionError as exc:
        logging.warning('Error reporting is temporarily unavailable; will retry next tick: %s', exc)
        return

    if batch:
        logging.info(f'Sending batch of {len(batch)} errors to Telegram.')
        TelegramSender().send_batch_logs(batch)


@shared_task
@safe_execution
def precalculate_user_stats(user_id, year=None):
    try:
        user = ViewUser.objects.get(id=user_id)
        generate_user_stats(user, year=year)
    except ViewUser.DoesNotExist:
        pass


@shared_task(name='app.tasks.refresh_user_stats_aggregate_task', time_limit=900, soft_time_limit=840)
def refresh_user_stats_aggregate_task(user_id, scope, year=None):
    refresh_key = f'user_stats_aggregate_refresh:{user_id}:{scope}:{year or "all"}'
    started_at = time.monotonic()
    query_timing = {'count': 0, 'seconds': 0.0, 'slowest_seconds': 0.0}

    def time_query(execute, sql, params, many, context):
        query_started_at = time.monotonic()
        try:
            return execute(sql, params, many, context)
        finally:
            elapsed = time.monotonic() - query_started_at
            query_timing['count'] += 1
            query_timing['seconds'] += elapsed
            query_timing['slowest_seconds'] = max(query_timing['slowest_seconds'], elapsed)

    refresh_succeeded = False
    try:
        user = ViewUser.objects.get(id=user_id)
        with connection.execute_wrapper(time_query):
            if scope == 'group':
                from app.services.stats_calculator import generate_group_stats

                result = generate_group_stats(user, year=year, force=True)
            else:
                result = generate_user_stats(user, year=year, force=True)
        refresh_succeeded = result is not None
        logging.info(
            'User stats aggregate refreshed user=%s scope=%s year=%s in %.3fs; '
            'SQL queries=%s, SQL time=%.3fs, slowest SQL=%.3fs.',
            user_id,
            scope,
            year or 'all',
            time.monotonic() - started_at,
            query_timing['count'],
            query_timing['seconds'],
            query_timing['slowest_seconds'],
        )
    except ViewUser.DoesNotExist:
        return
    finally:
        cache.delete(refresh_key)
        if refresh_succeeded:
            aggregate = UserStatsAggregate.objects.filter(
                user_id=user_id, scope=scope, year=year, dirty=True
            ).exists()
            if aggregate:
                from app.services.stats_calculator import queue_user_stats_aggregate_refresh

                queue_user_stats_aggregate_refresh(user_id, scope, year)


@shared_task
@safe_execution
def precalculate_all_stats():
    current_year = timezone.now().year
    active_users = ViewUser.objects.filter(
        role__in=[UserRole.VIEWER, UserRole.ADMIN], is_bot_active=True
    )
    for user in active_users:
        precalculate_user_stats.delay(user.id, year=current_year)
        precalculate_user_stats.delay(user.id, year=None)


@shared_task(time_limit=3600, soft_time_limit=3300)
@single_instance_task(lock_name='global_stats_snapshot_refresh', timeout=3600)
def refresh_global_stats_task():
    """Rebuild and persist the dashboard snapshot outside the HTTP request."""
    logging.info('Starting global admin stats snapshot refresh.')
    try:
        stats = generate_global_stats(force=True)
        from app.services.person_episode_participation import global_episode_participation

        stats['episode_participation'] = global_episode_participation()
        snapshot, created = SiteMetric.objects.get_or_create(
            key=GLOBAL_STATS_SNAPSHOT_KEY,
            defaults={'data': stats},
        )
        if not created:
            snapshot.data = stats
            snapshot.save(update_fields=['data', 'updated_at'])
        logging.info('Global admin stats snapshot refreshed.')
    except Exception:
        # Let the next admin visit retry immediately instead of waiting for
        # the full cooldown after a failed refresh.
        cache.delete(GLOBAL_STATS_REFRESH_COOLDOWN_KEY)
        logging.exception('Global admin stats snapshot refresh failed.')
        raise


@shared_task(name='app.tasks.sync_series_participation_task', time_limit=1800, soft_time_limit=1700)
def sync_series_participation_task():
    from app.services.tmdb_series_participation import sync_tmdb_series_participation

    return sync_tmdb_series_participation(limit=100, workers=1)


@shared_task(time_limit=300, soft_time_limit=270)
@single_instance_task(lock_name='series_identity_lookup', timeout=300)
def link_series_person_identities_task():
    from app.management.commands.link_series_person_identities import link_kp_identity_batch
    from app.models import SiteMetric

    cursor = SiteMetric.objects.filter(key='series_kp_identity_cursor').first()
    after = (cursor.data or {}).get('after', 0) if cursor else 0
    checked, linked, after = link_kp_identity_batch(after, 500, True)
    if not checked:
        after = 0
    if cursor:
        cursor.data = {'after': after}
        cursor.save(update_fields=['data', 'updated_at'])
    else:
        SiteMetric.objects.create(key='series_kp_identity_cursor', data={'after': after})
    return {'checked': checked, 'linked': linked, 'after': after}


@shared_task(time_limit=300, soft_time_limit=270)
@single_instance_task(lock_name='series_tmdb_link_lookup', timeout=300)
def link_series_tmdb_ids_task():
    from app.management.commands.link_series_tmdb_ids import link_series_ids
    from app.models import SiteMetric

    cursor = SiteMetric.objects.filter(key='series_tmdb_link_cursor').first()
    after = (cursor.data or {}).get('after', 0) if cursor else 0
    checked, linked, after = link_series_ids(after, 100, True)
    if not checked:
        after = 0
    if cursor:
        cursor.data = {'after': after}
        cursor.save(update_fields=['data', 'updated_at'])
    else:
        SiteMetric.objects.create(key='series_tmdb_link_cursor', data={'after': after})
    return {'checked': checked, 'linked': linked, 'after': after}


@shared_task(time_limit=300, soft_time_limit=270)
@single_instance_task(lock_name='series_tmdb_title_verification', timeout=300)
def verify_series_tmdb_links_task():
    from app.management.commands.verify_series_tmdb_links import verify_batch

    verified, review, checked = verify_batch(100, 4)
    return {'verified': verified, 'review': review, 'checked': checked}


@shared_task(time_limit=1800, soft_time_limit=1700)
@single_instance_task(lock_name='merge_verified_series_duplicates', timeout=1800)
def merge_verified_series_duplicates_task():
    from io import StringIO
    from django.core.management import call_command

    output = StringIO()
    call_command('merge_verified_series_duplicates', apply=True, limit=100, stdout=output)
    return output.getvalue()[-1000:]


@shared_task
@single_instance_task(lock_name=RedisLock.KINOPUB_BROWSER, timeout=21600)
def run_gap_scanner_task(manual=False):
    if not _allow_kinopub_task(manual=manual):
        return
    logging.info('Starting monthly gap scanner task.')
    call_command('rungapscanner')


@shared_task(time_limit=3600, soft_time_limit=3300)
@single_instance_task(lock_name=RedisLock.FETCH_PERSON_PHOTOS, timeout=7200)
@safe_execution
def fetch_person_photos_task(limit=2000):
    # Person photo writes share Person rows with TMDB/Poiskkino catalog
    # writers, but do not use a KinoPub browser.
    with _redis_lock(RedisLock.CATALOG_WRITES, timeout=CATALOG_LOCK_TTL_SECONDS) as acquired:
        if acquired:
            call_command('fetchpersonphotos', limit=limit)

    if acquired:
        invalidate_duplicate_photo_urls_cache()
        queue_site_metrics_snapshot()


def get_kp_mapping():
    qs = Show.objects.exclude(kinopoisk_url__isnull=True).exclude(kinopoisk_url='')
    mapping = {}
    for sid, url in qs.values_list('id', 'kinopoisk_url'):
        m = re.search(r'/(?:film|series)/(\d+)', url)
        if m:
            kp_id = int(m.group(1))
            if kp_id > 0:
                mapping[kp_id] = sid
    return mapping


# Shared-lock contention is a deferral, not a failed rating sync. Keep retrying
# until the scheduled writer can acquire both shared resources.
@shared_task(bind=True, max_retries=None)
@single_instance_task(lock_name=RedisLock.SYNC_POISKKINO_RATINGS, timeout=7200)
def sync_poiskkino_ratings_task(self):
    with _redis_lock(
        RedisLock.CATALOG_WRITES,
        timeout=CATALOG_LOCK_TTL_SECONDS,
    ) as catalog_acquired:
        if not catalog_acquired:
            raise self.retry(countdown=900, max_retries=None)

        with _redis_lock(RedisLock.EXTERNAL_RATING_WRITES, timeout=14400) as rating_acquired:
            if not rating_acquired:
                raise self.retry(countdown=900, max_retries=None)

            call_command('syncpoiskkinoratings')

    # The catalog lock is released when both context managers above exit.
    # Queue the snapshot refresh only then, so the metrics worker does not
    # observe the writer lock and leave the dashboard on an old snapshot.
    queue_site_metrics_snapshot()


@shared_task(bind=True, max_retries=None)
@single_instance_task(lock_name=RedisLock.SYNC_IMDB_DATA, timeout=14400)
def sync_imdb_data_task(self):
    # IMDb datasets do not use the Kinopub browser. Keep this task out of the
    # browser resource so a daily ratings refresh does not block browser
    # sessions or queue processing. The task lock prevents duplicate IMDb
    # runs, while the ratings lock serializes writes with Poiskkino.
    with _redis_lock(RedisLock.EXTERNAL_RATING_WRITES, timeout=14400) as rating_acquired:
        if not rating_acquired:
            raise self.retry(countdown=900, max_retries=None)
        try:
            call_command('syncimdbdata')
        except (RequestsConnectionError, RequestsTimeout) as exc:
            attempt = self.request.retries + 1
            if self.request.retries < 2:
                logging.warning(
                    'IMDb dataset download failed (attempt %s/3); retrying in 20 minutes: %s',
                    attempt,
                    exc,
                )
                raise self.retry(exc=exc, countdown=20 * 60, max_retries=2)

            logging.error('IMDb dataset download failed after %s attempts: %s', attempt, exc)
            raise


@shared_task(
    bind=True,
    name='app.tasks.initialize_global_metric_summaries_task',
    max_retries=None,
    time_limit=GLOBAL_SUMMARY_BOOTSTRAP_TTL,
    soft_time_limit=GLOBAL_SUMMARY_BOOTSTRAP_TTL - 300,
)
def initialize_global_metric_summaries_task(self):
    """Build metric read models automatically after migrations on a fresh database."""
    try:
        with _redis_lock(
            RedisLock.METRICS_SNAPSHOT, timeout=GLOBAL_SUMMARY_BOOTSTRAP_TTL
        ) as snapshot_acquired:
            if not snapshot_acquired:
                raise self.retry(countdown=300, max_retries=None)
            with _redis_lock(
                'global_metric_summaries_bootstrap', timeout=GLOBAL_SUMMARY_BOOTSTRAP_TTL
            ) as bootstrap_acquired:
                if not bootstrap_acquired:
                    raise self.retry(countdown=300, max_retries=None)
                with _redis_lock(
                    RedisLock.CATALOG_WRITES,
                    timeout=GLOBAL_SUMMARY_BOOTSTRAP_TTL,
                ) as catalog_acquired:
                    if not catalog_acquired:
                        raise self.retry(countdown=300, max_retries=None)
                    with _redis_lock(
                        RedisLock.EXTERNAL_RATING_WRITES,
                        timeout=GLOBAL_SUMMARY_BOOTSTRAP_TTL,
                    ) as ratings_acquired:
                        if not ratings_acquired:
                            raise self.retry(countdown=300, max_retries=None)
                        if not person_metric_summary_ready():
                            rebuild_person_metric_summaries()
                        if not person_photo_metric_summary_ready():
                            rebuild_person_photo_metric_summaries()
                        if not show_metric_summary_ready():
                            rebuild_show_metric_summaries()
        logging.info('Global metric summary bootstrap completed.')
    except Retry:
        raise
    except Exception as exc:
        logging.exception('Global metric summary bootstrap failed; retrying.')
        delay = min(900, 60 * (2 ** min(self.request.retries, 4)))
        raise self.retry(exc=exc, countdown=delay, max_retries=None)
    finally:
        cache.delete(GLOBAL_SUMMARY_BOOTSTRAP_LOCK)


# Lock contention retries are unbounded; query timeouts are separately bounded
# by METRICS_TIMEOUT_RETRY_LIMIT so a broken snapshot cannot loop forever.
@shared_task(bind=True, max_retries=None, time_limit=3600, soft_time_limit=3300)
@single_instance_task(lock_name=RedisLock.METRICS_SNAPSHOT, timeout=900)
@safe_execution
def update_site_metrics_task(self, timeout_retries=0):
    snapshot_started_at = time.monotonic()
    query_timing = {'count': 0, 'seconds': 0.0, 'slowest_seconds': 0.0}

    def time_query(execute, sql, params, many, context):
        started_at = time.monotonic()
        try:
            return execute(sql, params, many, context)
        finally:
            elapsed = time.monotonic() - started_at
            query_timing['count'] += 1
            query_timing['seconds'] += elapsed
            query_timing['slowest_seconds'] = max(
                query_timing['slowest_seconds'], elapsed
            )

    # Do not run database-wide aggregates alongside catalog or external-rating
    # writes. IMDb sync uses EXTERNAL_RATING_WRITES without CATALOG_WRITES, so
    # both locks are required to keep the large scans off its write batches.
    try:
        with _redis_lock(
            RedisLock.CATALOG_WRITES,
            timeout=900,
            warn_on_busy=False,
        ) as catalog_acquired:
            if not catalog_acquired:
                logging.info('Skipping metrics snapshot because catalog writes are active.')
                raise self.retry(countdown=300)

            with _redis_lock(
                RedisLock.EXTERNAL_RATING_WRITES,
                timeout=14400,
                warn_on_busy=False,
            ) as rating_acquired:
                if not rating_acquired:
                    logging.info('Skipping metrics snapshot because rating writes are active.')
                    raise self.retry(countdown=300)

                summaries_ready = (
                    person_metric_summary_ready()
                    and person_photo_metric_summary_ready()
                    and show_metric_summary_ready()
                )
                if not summaries_ready:
                    queue_global_metric_summaries_bootstrap()
                    logging.warning(
                        'Deferring metrics snapshot until metric summaries are initialized.'
                    )
                    raise self.retry(countdown=300)

                with metrics_statement_timeout():
                    with connection.execute_wrapper(time_query):
                        data = generate_global_metrics_snapshot()
    except SoftTimeLimitExceeded:
        if timeout_retries >= METRICS_TIMEOUT_RETRY_LIMIT:
            logging.error(
                'Metrics snapshot timed out after %s retries.',
                timeout_retries,
            )
            raise

        logging.warning('Metrics snapshot timed out; retrying in 300 seconds.')
        retry_kwargs = dict(self.request.kwargs or {})
        retry_kwargs['timeout_retries'] = timeout_retries + 1
        raise self.retry(countdown=300, kwargs=retry_kwargs)
    SiteMetric.objects.create(key='global_snapshot', data=data)
    cache.set('metrics:person_detail:cache_version', int(time.time()), timeout=None)
    cache.delete('lock:queuing_global_snapshot')
    elapsed = time.monotonic() - snapshot_started_at
    logging.info(
        'Global site metrics snapshot updated successfully in %.3fs; '
        'SQL queries=%s, SQL time=%.3fs, slowest SQL=%.3fs.',
        elapsed,
        query_timing['count'],
        query_timing['seconds'],
        query_timing['slowest_seconds'],
    )
    # Keep person/duplicate detail queries lazy: warming them after every
    # snapshot can scan millions of Person rows even when nobody opens a page.


def _warm_person_metric_pages():
    """Warm person-detail pages from the latest immutable metrics snapshot."""
    from django.contrib.auth import get_user_model
    from django.test import RequestFactory

    from app.views import get_metric_details

    snapshot = SiteMetric.objects.filter(key='global_snapshot').order_by('-created_at').first()
    staff_user = get_user_model().objects.filter(is_staff=True).first()
    if not snapshot or not staff_user:
        return

    factory = RequestFactory()
    for key in PERSON_DETAIL_WARM_KEYS:
        entries = snapshot.data.get(key, [])
        if not isinstance(entries, list):
            continue
        for entry in entries:
            value = entry.get('name') or entry.get('type')
            if not value or not entry.get('value', entry.get('collisions', 0)):
                continue
            request = factory.get(
                f'/api/metrics/details/{key}/',
                {'type': value, 'offset': 0, 'limit': 50},
            )
            request.user = staff_user
            get_metric_details(request, key)


@shared_task
@single_instance_task(lock_name=RedisLock.METRICS_CACHE_WARMUP, timeout=3600)
@safe_execution
def warm_metrics_caches_task():
    """Warm all expensive metrics caches in one bounded background job."""
    warm_duplicate_photo_urls_cache()
    _warm_person_metric_pages()


@shared_task(name='app.tasks.warm_duplicate_photo_urls_task')
@safe_execution
def warm_duplicate_photo_urls_task():
    # Compatibility entrypoint for messages created by the previous release.
    warm_metrics_caches_task()


@shared_task(name='app.tasks.warm_person_metric_pages_task')
@safe_execution
def warm_person_metric_pages_task():
    # Compatibility entrypoint for messages created by the previous release.
    warm_metrics_caches_task()


@shared_task
@safe_execution
def send_view_confirmation_task(telegram_id, show_title, season=None, episode=None):
    sender = TelegramSender()

    se_text = ''
    if season and episode:
        se_text = f' ({format_se(season, episode)})'

    message = f'✅ Вы отметили просмотр: {show_title}{se_text}'
    sender.send_message_to_user(telegram_id, message)


def episode_recipients(show):
    # Independent joins multiply every user's history by their wishlist size.
    items = WishlistItem.objects.filter(show=show, is_active=True)
    return ViewUser.objects.filter(
        Exists(items.filter(user_id=OuterRef('pk')))
        | Exists(items.filter(folder__user_id=OuterRef('pk')))
        | Exists(ViewHistory.objects.filter(show=show, users=OuterRef('pk'))),
        is_bot_active=True,
    ).exclude(muted_notifications__show=show, muted_notifications__is_active=True)


@shared_task
@safe_execution
def notify_new_episode_task(show_id, season, episode):
    try:
        show = Show.objects.get(id=show_id)
    except Show.DoesNotExist:
        return

    users = episode_recipients(show)

    sender = TelegramSender()

    for user in users:
        if user.telegram_id:
            sender.send_new_episode_notification(user, show, season, episode)


@shared_task
@safe_execution
def auto_enqueue_missing_metadata_task():
    logging.info('Starting auto-enqueue task for shows with missing metadata.')

    metadata_cutoff = timezone.now() - timedelta(days=1)
    duration_cutoff = metadata_cutoff

    detail_ids = list(
        Show.objects.filter(
            Q(year__isnull=True)
            | Q(plot__isnull=True)
            | Q(plot='')
            | Q(genres__isnull=True)
            | Q(countries__isnull=True)
            | (Q(type__in=SERIES_TYPES) & (Q(status__isnull=True) | Q(status='')))
        )
        .filter(kinopub_id__isnull=False)
        .filter(updated_at__lt=metadata_cutoff)
        .values_list('id', flat=True)
        .distinct()
    )

    duration_ids = list(
        Show.objects.filter(showduration__isnull=True)
        .filter(kinopub_id__isnull=False)
        .filter(updated_at__lt=duration_cutoff)
        .values_list('id', flat=True)
        .distinct()
    )

    if detail_ids:
        logging.info(f'Enqueuing {len(detail_ids)} shows for details update.')
        enqueue_show_update(detail_ids, details=True, durations=False)

    if duration_ids:
        logging.info(f'Enqueuing {len(duration_ids)} shows for durations update.')
        enqueue_show_update(duration_ids, details=False, durations=True)

    logging.info('Auto-enqueue task completed.')


@shared_task
@safe_execution
def sync_tmdb_metadata_task(
    show_id: int = None, tmdb_id: int = None, imdb_id: str = None, media_type: str = 'movie'
):
    sync_show_from_tmdb(show_id=show_id, tmdb_id=tmdb_id, imdb_id=imdb_id, media_type=media_type)


@shared_task
@safe_execution
@single_instance_task(lock_name=RedisLock.TMDB_LIBRARY_IMPORT, timeout=14400)
def parse_tmdb_library_task(media_type: str = 'all', batch_size: int = 5000):
    with _wait_for_redis_lock(
        RedisLock.CATALOG_WRITES,
        lock_timeout=CATALOG_LOCK_TTL_SECONDS,
        wait_timeout=SHARED_LOCK_WAIT_SECONDS,
    ) as acquired:
        if acquired:
            logging.info(
                f'Starting TMDB dump import task (type={media_type}, batch_size={batch_size}).'
            )
            call_command('importfromtmdb', type=media_type, batch_size=batch_size)


@shared_task(time_limit=3600, soft_time_limit=3300)
@single_instance_task(lock_name=RedisLock.ENRICH_TMDB_SHOWS, timeout=7200)
@safe_execution
def enrich_tmdb_shows_task(limit: int = 9000):
    # This is scheduled periodically; do not hold a worker while another
    # catalog writer finishes.  The next production window will retry it.
    rating_acquired = False
    with _redis_lock(
        RedisLock.CATALOG_WRITES,
        timeout=CATALOG_LOCK_TTL_SECONDS,
    ) as catalog_acquired:
        if catalog_acquired:
            with _redis_lock(RedisLock.EXTERNAL_RATING_WRITES, timeout=14400) as rating_acquired:
                if rating_acquired:
                    logging.info(f'Starting scheduled TMDB shows enrichment task (limit={limit}).')
                    call_command('enrichfromtmdb', limit=limit)

    if catalog_acquired and rating_acquired:
        invalidate_duplicate_photo_urls_cache()
        queue_site_metrics_snapshot()


@shared_task(name='app.tasks.refresh_public_health_report_task', time_limit=7200, soft_time_limit=6900, ignore_result=True)
def refresh_public_health_report_task():
    """Refresh the public health report outside the web worker."""
    import uuid
    from django.core.cache import cache
    from app.health_api import (
        FAST_HEALTH_CACHE_KEY, FAST_HEALTH_CACHE_RETENTION_SECONDS,
        FAST_HEALTH_LOCK_KEY, FAST_HEALTH_REFRESH_LOCK_SECONDS,
        _collect_fast_health_report,
    )

    token = uuid.uuid4().hex
    if not cache.add(FAST_HEALTH_LOCK_KEY, token, timeout=FAST_HEALTH_REFRESH_LOCK_SECONDS):
        return
    try:
        from app.services.health_metric_aggregates import refresh_health_metric_aggregates
        if not refresh_health_metric_aggregates():
            return
        from app.services.health_remaining_groups import refresh_remaining_groups
        if not refresh_remaining_groups():
            return
        report = _collect_fast_health_report()
        cache.set(FAST_HEALTH_CACHE_KEY, report, timeout=FAST_HEALTH_CACHE_RETENTION_SECONDS)
    finally:
        if cache.get(FAST_HEALTH_LOCK_KEY) == token:
            cache.delete(FAST_HEALTH_LOCK_KEY)
