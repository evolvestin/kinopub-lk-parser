import json
import logging
import re
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import requests
from django.conf import settings
from django.core.management.base import CommandError
from django.db import connection
from django.utils import timezone
from redis import Redis

from app.management.base import LoggableBaseCommand
from app.models import (
    HealthUserPopulationAggregate,
    LogEntry,
    Person,
    PublicVisit,
    Show,
    ShowDuration,
    TelegramLog,
    WebAppAnalyticsEvent,
    ViewHistory,
)
from app.services.imdb_sync import get_latest_imdb_sync_at
from app.services.person_link_health import PERSON_LINK_HEALTH_CHECKS, run_fast_person_link_check
from app.services.series_duplicate_health import calculate_series_duplicate_candidates
from app.services.metrics import (
    calculate_duplicate_photo_urls_metric,
    calculate_missing_country_meta_metric,
    calculate_missing_durations_metric,
    calculate_missing_imdb_metric,
    calculate_missing_kp_metric,
    calculate_missing_status_metric,
    calculate_missing_year_metric,
    calculate_no_countries_metric,
    calculate_no_genres_metric,
    calculate_unmapped_genres_metric,
    calculate_unused_persons_metric,
    metrics_statement_timeout,
)
from app.services.health_metric_fast import (
    FAST_HEALTH_DATA_CHECKS,
    FastHealthMetricsUnavailable,
    prepare_fast_health_metrics,
)
from kinopub_parser import celery_app
from shared.constants import RedisQueue
from shared.html_helper import html_secure

logger = logging.getLogger(__name__)

HEARTBEAT_STALE_SECONDS = 600
HEARTBEAT_GHOST_SECONDS = 3600


def collect_heartbeat_status(heartbeat_dir, expected_services=(), now=None):
    """Return heartbeat status while ignoring files from replaced containers."""
    now = time.time() if now is None else now
    expected_services = tuple(dict.fromkeys(expected_services))
    expected_files = {f'heartbeat_{service}': service for service in expected_services}
    seen_files = set()
    stale_services = []
    active_count = 0
    deleted_count = 0

    for hb_file in heartbeat_dir.glob('heartbeat_*'):
        try:
            age = now - hb_file.stat().st_mtime
        except FileNotFoundError:
            continue

        if age > HEARTBEAT_GHOST_SECONDS:
            try:
                hb_file.unlink(missing_ok=True)
                deleted_count += 1
            except OSError:
                pass
            continue

        # Once services use stable names, a hostname-based file belongs to a
        # replaced container and must not make the current service stale.
        if expected_files and hb_file.name not in expected_files:
            continue

        seen_files.add(hb_file.name)
        if age > HEARTBEAT_STALE_SECONDS:
            stale_services.append(expected_files.get(hb_file.name, hb_file.name))
        else:
            active_count += 1

    for file_name, service in expected_files.items():
        if file_name not in seen_files:
            stale_services.append(f'{service} missing')

    return active_count, sorted(stale_services), deleted_count


def _send_telegram_report(bot_token: str, chat_id: str, message_text: str) -> bool:
    url = f'https://api.telegram.org/bot{bot_token}/sendMessage'
    max_retries = 5

    for attempt in range(1, max_retries + 1):
        try:
            response = requests.post(
                url,
                json={'chat_id': chat_id, 'text': message_text, 'parse_mode': 'HTML'},
                timeout=15,
            )
            if response.status_code == 200 and response.json().get('ok') is True:
                return True

            if response.status_code == 400 and 'parse' in response.text.lower():
                plain_text = re.sub(r'<[^>]*>', '', message_text)
                fallback_resp = requests.post(
                    url,
                    json={'chat_id': chat_id, 'text': plain_text},
                    timeout=15,
                )
                if fallback_resp.status_code == 200 and fallback_resp.json().get('ok') is True:
                    return True

            logger.warning(
                f'Attempt {attempt}/{max_retries} to send report failed. '
                f'Status: {response.status_code}, Response: {response.text}'
            )
        except Exception as e:
            logger.warning(f'Attempt {attempt}/{max_retries} network error sending report: {e}')

        if attempt < max_retries:
            time.sleep(2 * attempt)

    return False


class Command(LoggableBaseCommand):
    help = 'Collects health metrics; fast prints JSON and strict sends the daily Telegram report.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--mode',
            choices=('fast', 'strict'),
            default='fast',
            help='fast uses exact maintained aggregates; strict queries source tables directly.',
        )

    def handle(self, *args, **options):
        command_started = time.monotonic()
        mode = options['mode']
        bot_token = settings.BOT_TOKEN
        chat_id = settings.DEV_CHANNEL_ID

        if mode == 'strict' and (not bot_token or not chat_id):
            raise CommandError('BOT_TOKEN or DEV_CHANNEL_ID is not configured.')

        now = timezone.now()
        is_critical = False
        has_warnings = False
        metrics_lines = []
        fast_metric_values = {}
        fast_metric_exclusions = {}
        fast_metric_errors = []
        last_actions = {}
        errors_24h_count = None
        site_activity_24h = None
        user_counts = None

        def _get_latest_dt(qs, field):
            try:
                res = qs.order_by(f'-{field}').values_list(field, flat=True).first()
                if res:
                    if isinstance(res, datetime):
                        return res
                    return timezone.make_aware(datetime.combine(res, datetime.min.time()))
            except Exception as e:
                logger.error(f'Error getting latest date for {field}: {e}')
            return None

        def _check_delay(dt, limit_hours, label, critical=True):
            nonlocal is_critical, has_warnings
            safe_label = html_secure(label)
            last_actions[label] = dt.isoformat() if dt else None
            if not dt:
                if critical:
                    is_critical = True
                    metrics_lines.append(f'🔴 {safe_label}: <b>Нет данных</b>')
                else:
                    has_warnings = True
                    metrics_lines.append(f'🟡 {safe_label}: <b>Нет данных</b>')
                return

            diff = now - dt
            if diff > timedelta(hours=limit_hours):
                dt_str = timezone.localtime(dt).strftime('%d.%m.%Y %H:%M')
                if critical:
                    is_critical = True
                    metrics_lines.append(f'🔴 {safe_label}: <b>{dt_str}</b>')
                else:
                    has_warnings = True
                    metrics_lines.append(f'🟡 {safe_label}: <b>{dt_str}</b>')

        _check_delay(
            _get_latest_dt(ViewHistory.objects.all(), 'view_date'), 168, 'Последний просмотр'
        )

        try:
            parser_log = (
                LogEntry.objects.filter(message__contains='Parser session finished')
                .order_by('-created_at')
                .first()
            )
            last_actions['Завершение парсера'] = (
                parser_log.created_at.isoformat() if parser_log else None
            )
            _check_delay(parser_log.created_at if parser_log else None, 10, 'Запуск парсера')
        except Exception as e:
            last_actions['Завершение парсера'] = None
            metrics_lines.append(f'⚠️ Ошибка получения логов парсера: {html_secure(e)}')

        _check_delay(_get_latest_dt(Show.objects.all(), 'created_at'), 168, 'Новые релизы')
        _check_delay(
            _get_latest_dt(
                Show.objects.filter(poiskkino_updated_at__isnull=False), 'poiskkino_updated_at'
            ),
            72,
            'Рейтинги KP',
            False,
        )
        _check_delay(get_latest_imdb_sync_at(), 48, 'Рейтинги IMDb')
        _check_delay(
            _get_latest_dt(ShowDuration.objects.all(), 'updated_at'), 24, 'Хронометраж', False
        )
        _check_delay(
            _get_latest_dt(Person.objects.filter(is_photo_fetched=True), 'updated_at'),
            24,
            'Фото персон',
            False,
        )
        _check_delay(
            _get_latest_dt(TelegramLog.objects.all(), 'created_at'),
            24,
            'Активность Telegram-бота',
            False,
        )
        _check_delay(
            _get_latest_dt(WebAppAnalyticsEvent.objects.all(), 'created_at'),
            24,
            'Активность WebApp',
            False,
        )

        try:
            err_24 = LogEntry.objects.filter(
                created_at__gte=now - timedelta(days=1), level__in=['ERROR', 'CRITICAL']
            ).count()
            errors_24h_count = err_24
            if err_24 > 0:
                has_warnings = True
                metrics_lines.append(f'• Ошибки (24ч): <b>{err_24}</b>')
        except Exception as e:
            has_warnings = True
            metrics_lines.append(f'⚠️ Ошибка подсчета ошибок: {html_secure(e)}')

        strict_data_checks = [
            *PERSON_LINK_HEALTH_CHECKS,
            ('Возможные дубли сериалов', calculate_series_duplicate_candidates, 'value'),
            ('Нет рейтинга KP', calculate_missing_kp_metric, 'value'),
            ('Нет рейтинга IMDb', calculate_missing_imdb_metric, 'value'),
            ('KinoPub без года', calculate_missing_year_metric, 'value'),
            ('KinoPub без статуса', calculate_missing_status_metric, 'value'),
            ('KinoPub без хронометража', calculate_missing_durations_metric, 'value'),
            ('KinoPub без жанров', calculate_no_genres_metric, 'value'),
            ('Нераспознанные жанры', calculate_unmapped_genres_metric, 'value'),
            ('KinoPub без стран', calculate_no_countries_metric, 'value'),
            ('Страны без ISO', calculate_missing_country_meta_metric, 'value'),
            ('Одинаковые фото (дубли)', calculate_duplicate_photo_urls_metric, 'value'),
            ('Персоны без ролей', calculate_unused_persons_metric, 'value'),
        ]
        data_checks = strict_data_checks

        if mode == 'fast':
            try:
                with metrics_statement_timeout():
                    prepare_fast_health_metrics()
                data_checks = FAST_HEALTH_DATA_CHECKS
            except FastHealthMetricsUnavailable as e:
                logger.warning('Fast health metrics unavailable: %s', e)
                metrics_lines.append(
                    f'⚠️ Быстрые метрики временно недоступны: {html_secure(e)}'
                )
                fast_metric_errors.append(str(e))
                has_warnings = True
                data_checks = PERSON_LINK_HEALTH_CHECKS
            except Exception as e:
                logger.exception('Could not synchronize fast health metric aggregates.')
                metrics_lines.append(
                    f'⚠️ Не удалось обновить быстрые агрегаты: {html_secure(e)}'
                )
                fast_metric_errors.append(str(e))
                has_warnings = True
                data_checks = PERSON_LINK_HEALTH_CHECKS

        try:
            with metrics_statement_timeout():
                for label, func, sum_key in data_checks:
                    started_at = time.monotonic()
                    total = None
                    try:
                        if mode == 'fast' and (label, func, sum_key) in PERSON_LINK_HEALTH_CHECKS:
                            items = run_fast_person_link_check(func)
                        else:
                            items = func()
                        total = sum(item.get(sum_key, 0) for item in items)
                        if mode == 'fast':
                            fast_metric_values[label] = total
                            excluded = sum(item.get('excluded', 0) for item in items)
                            if excluded:
                                fast_metric_exclusions[label] = excluded
                        if total > 0:
                            metrics_lines.append(f'• {html_secure(label)}: <b>{total}</b>')
                            has_warnings = True
                        excluded = sum(item.get('excluded', 0) for item in items)
                        if excluded:
                            metrics_lines.append(
                                f'• {html_secure(label)} — исключения: <b>{excluded}</b>'
                            )
                    except Exception as e:
                        has_warnings = True
                        if mode == 'fast':
                            fast_metric_errors.append(f'{label}: {e}')
                        metrics_lines.append(
                            f'⚠️ Ошибка метрики {html_secure(label)}: {html_secure(e)}'
                        )
                    finally:
                        log_metric_time = logger.info if mode == 'strict' else logger.debug
                        log_metric_time(
                            'Health metric mode=%s name=%s seconds=%.3f value=%s',
                            mode,
                            label,
                            time.monotonic() - started_at,
                            total,
                        )
        except Exception:
            logger.exception('Could not execute the health metric query group.')
            has_warnings = True
            metrics_lines.append('⚠️ Метрики базы данных недоступны')

        try:
            from app.services.health_user_population import expire_inactive_health_users

            expire_inactive_health_users(now=now)
            population = HealthUserPopulationAggregate.objects.filter(pk=1).values(
                'bot_users_total',
                'bot_users_active',
                'webapp_users_total',
                'bot_users_active_24h',
                'webapp_users_active_24h',
            ).first()
            if population is None:
                raise RuntimeError('User population aggregate is not initialized.')
            user_counts = {
                'telegram_bot': {
                    'total': population['bot_users_total'],
                    'active': population['bot_users_active'],
                    'active_24h': population['bot_users_active_24h'],
                },
                'webapp': {
                    'total': population['webapp_users_total'],
                    'active_24h': population['webapp_users_active_24h'],
                },
            }
        except Exception:
            logger.exception('Could not read health user population aggregate.')
            has_warnings = True
            metrics_lines.append('⚠️ Счётчики пользователей: недоступны')

        components_lines = ['\n<b>Статусы:</b>']
        service_checks = {}

        def _probe_http_service(name, url, expect_bot_api=False):
            started_at = time.monotonic()
            checked_at = timezone.now().isoformat()
            try:
                response = requests.get(url, timeout=5)
                response.raise_for_status()
                if expect_bot_api and response.json().get('ok') is not True:
                    raise RuntimeError('Bot API returned ok=false')
                elapsed_ms = round((time.monotonic() - started_at) * 1000)
                return (
                    name,
                    {'status': 'ok', 'checked_at': checked_at, 'response_ms': elapsed_ms},
                    f'✅ {html_secure(name)}: <b>OK</b> ({elapsed_ms} ms)',
                    False,
                )
            except Exception as e:
                return (
                    name,
                    {'status': 'error', 'checked_at': checked_at, 'error': str(e)[:120]},
                    f'❌ {html_secure(name)}: <b>Unavailable</b> '
                    f'({html_secure(str(e)[:30])})',
                    True,
                )

        def _probe_database_service():
            checked_at = timezone.now().isoformat()
            try:
                with connection.cursor() as cursor:
                    cursor.execute(
                        'SELECT pg_size_pretty(pg_database_size(current_database())), '
                        '(SELECT count(*) FROM pg_stat_activity);'
                    )
                    db_size, conn_count = cursor.fetchone()
                return (
                    'database',
                    {'status': 'ok', 'checked_at': checked_at, 'connections': conn_count},
                    f'✅ Database: <b>OK</b> ({html_secure(db_size)}, {conn_count} conn)',
                    False,
                )
            except Exception as e:
                return (
                    'database',
                    {'status': 'error', 'checked_at': checked_at, 'error': str(e)[:120]},
                    f'❌ Database: <b>Error</b> ({html_secure(str(e)[:30])})',
                    True,
                )

        def _probe_redis_service():
            checked_at = timezone.now().isoformat()
            try:
                redis_client = Redis.from_url(settings.CELERY_BROKER_URL, socket_timeout=3)
                q_det = redis_client.scard(RedisQueue.UPDATE_DETAILS)
                q_dur = redis_client.scard(RedisQueue.UPDATE_DURATIONS)
                q_def = redis_client.llen('celery')
                return (
                    'redis',
                    {
                        'status': 'ok',
                        'checked_at': checked_at,
                        'queues': {
                            'update_details': q_det,
                            'update_durations': q_dur,
                            'celery': q_def,
                        },
                    },
                    f'✅ Redis/Queue: <b>OK</b> (Q: {q_det}/{q_dur}/{q_def})',
                    False,
                )
            except Exception as e:
                return (
                    'redis',
                    {'status': 'error', 'checked_at': checked_at, 'error': str(e)[:120]},
                    f'❌ Redis/Queue: <b>Error</b> ({html_secure(str(e)[:30])})',
                    True,
                )

        def _probe_celery_service():
            checked_at = timezone.now().isoformat()
            try:
                inspect_timeout = 0.3 if mode == 'fast' else 5
                ping = celery_app.control.inspect(timeout=inspect_timeout).ping()
                worker_count = len(ping) if ping else 0
                if worker_count:
                    return (
                        'celery_workers',
                        {'status': 'ok', 'checked_at': checked_at, 'workers': sorted(ping)},
                        f'✅ Celery: <b>OK</b> ({worker_count} active)',
                        False,
                    )
                return (
                    'celery_workers',
                    {'status': 'error', 'checked_at': checked_at, 'workers': []},
                    '❌ Celery: <b>No workers</b>',
                    True,
                )
            except Exception:
                return (
                    'celery_workers',
                    {'status': 'error', 'checked_at': checked_at},
                    '❌ Celery: <b>Inaccessible</b>',
                    True,
                )

        service_probe_functions = [
            lambda: _probe_http_service('WebApp/backend', 'http://web:8000/webapp/'),
            lambda: _probe_http_service('ASGI', 'http://asgi:8001/'),
            lambda: _probe_http_service(
                'Telegram bot + Telegram API',
                f'http://{settings.BOT_API_HOST}:{settings.BOT_API_PORT}/api/get_me',
                expect_bot_api=True,
            ),
            _probe_database_service,
            _probe_redis_service,
            _probe_celery_service,
        ]
        with ThreadPoolExecutor(max_workers=len(service_probe_functions)) as executor:
            service_probe_results = list(executor.map(lambda fn: fn(), service_probe_functions))
        for name, result, component_line, critical in service_probe_results:
            service_checks[name] = result
            components_lines.append(component_line)
            is_critical = is_critical or critical

        beat_schedule_file = settings.HEARTBEAT_DIR / 'celerybeat-schedule'
        try:
            beat_schedule_stat = beat_schedule_file.stat()
            beat_last_action = datetime.fromtimestamp(
                beat_schedule_stat.st_mtime,
                tz=timezone.get_current_timezone(),
            )
            beat_age_seconds = time.time() - beat_schedule_stat.st_mtime
            beat_status = 'ok' if beat_age_seconds <= HEARTBEAT_STALE_SECONDS else 'stale'
            service_checks['celery_beat'] = {
                'status': beat_status,
                'checked_at': timezone.now().isoformat(),
                'last_action_at': beat_last_action.isoformat(),
                'age_seconds': round(beat_age_seconds),
            }
            last_actions['Celery Beat: последняя запись расписания'] = (
                beat_last_action.isoformat()
            )
            if beat_status == 'ok':
                components_lines.append(
                    f'✅ Celery Beat: <b>OK</b> '
                    f'(schedule {timezone.localtime(beat_last_action).strftime("%d.%m %H:%M:%S")})'
                )
            else:
                has_warnings = True
                components_lines.append(
                    f'⚠️ Celery Beat: <b>schedule stale</b> '
                    f'({round(beat_age_seconds)}s ago)'
                )
        except OSError as e:
            has_warnings = True
            service_checks['celery_beat'] = {
                'status': 'missing',
                'checked_at': timezone.now().isoformat(),
            }
            last_actions['Celery Beat: последняя запись расписания'] = None
            components_lines.append(
                f'⚠️ Celery Beat: <b>schedule state unavailable</b> '
                f'({html_secure(str(e)[:30])})'
            )

        try:
            heartbeat_dir = settings.HEARTBEAT_DIR
            hb_files = list(heartbeat_dir.glob('heartbeat_*'))
            expected_services = getattr(settings, 'HEARTBEAT_SERVICES', ())

            if not hb_files and not expected_services:
                has_warnings = True
                components_lines.append('⚠️ Heartbeat: <b>No services detected</b>')
            else:
                active_count, stale_services, deleted_count = collect_heartbeat_status(
                    heartbeat_dir, expected_services
                )
                heartbeat_checked_at = timezone.now().isoformat()
                heartbeat_status = 'warning' if stale_services else 'ok'
                heartbeat_service_details = {}
                for service in expected_services:
                    heartbeat_file = heartbeat_dir / f'heartbeat_{service}'
                    try:
                        heartbeat_time = datetime.fromtimestamp(
                            heartbeat_file.stat().st_mtime,
                            tz=timezone.get_current_timezone(),
                        )
                        heartbeat_service_details[service] = {
                            'status': (
                                'stale'
                                if time.time() - heartbeat_file.stat().st_mtime
                                > HEARTBEAT_STALE_SECONDS
                                else 'ok'
                            ),
                            'last_action_at': heartbeat_time.isoformat(),
                        }
                        last_actions[f'{service} heartbeat'] = heartbeat_time.isoformat()
                    except OSError:
                        heartbeat_service_details[service] = {
                            'status': 'missing',
                            'last_action_at': None,
                        }
                        last_actions[f'{service} heartbeat'] = None
                service_checks['heartbeats'] = {
                    'status': heartbeat_status,
                    'checked_at': heartbeat_checked_at,
                    'active_count': active_count,
                    'stale_services': stale_services,
                    'services': heartbeat_service_details,
                }

                if stale_services:
                    has_warnings = True
                    list_str = ', '.join(stale_services)
                    components_lines.append(
                        f'⚠️ Heartbeat: <b>{active_count} OK, '
                        f'{len(stale_services)} STALE</b> ({html_secure(list_str)})'
                    )
                else:
                    msg = f'✅ Heartbeat: <b>OK</b> ({active_count} services active)'
                    if deleted_count > 0:
                        msg += f' <small>(cleaned {deleted_count} ghost files)</small>'
                    components_lines.append(msg)
        except Exception as e:
            service_checks['heartbeats'] = {
                'status': 'error',
                'checked_at': timezone.now().isoformat(),
                'error': str(e)[:120],
            }
            components_lines.append(
                f'⚠️ Heartbeat: <b>Error scanning dir</b> ({html_secure(str(e)[:20])})'
            )

        try:
            total, used, free = shutil.disk_usage('/data')
            percent = (used / total) * 100
            service_checks['storage'] = {
                'status': 'ok',
                'checked_at': timezone.now().isoformat(),
                'free_gib': free // (2**30),
            }
            components_lines.append(
                f'✅ Storage: <b>OK</b> ({free // (2**30)}GB free, {percent:.1f}% used)'
            )
        except Exception:
            is_critical = True
            service_checks['storage'] = {
                'status': 'error',
                'checked_at': timezone.now().isoformat(),
            }
            components_lines.append('❌ Storage: <b>Access Error</b>')

        if is_critical:
            main_status = '🔴'
        elif has_warnings:
            main_status = '🟡'
        else:
            main_status = '🟢'

        report_parts = []
        if metrics_lines:
            report_parts.append(f'{main_status} <b>Метрики:</b>')
            report_parts.extend(metrics_lines)
        else:
            report_parts.append('✨ Все показатели в норме')

        try:
            from django.db.models import Avg, Count, Sum
            visits = PublicVisit.objects.filter(
                started_at__gte=now - timedelta(days=1)
            ).aggregate(
                sessions=Count('id'),
                pageviews=Sum('pageviews'),
                duration=Avg('active_seconds'),
            )
            site_activity_24h = {
                'sessions': visits['sessions'],
                'pageviews': visits['pageviews'] or 0,
                'average_active_seconds': round(visits['duration'] or 0),
            }
            report_parts.append(f'🌐 Сайт за 24 ч: <b>{visits["sessions"]}</b> сессий, <b>{visits["pageviews"] or 0}</b> просмотров, среднее активное время <b>{round(visits["duration"] or 0)} сек.</b>')
            last_actions['Последнее посещение сайта'] = _get_latest_dt(
                PublicVisit.objects.all(), 'started_at'
            )
            if last_actions['Последнее посещение сайта']:
                last_actions['Последнее посещение сайта'] = last_actions[
                    'Последнее посещение сайта'
                ].isoformat()
        except Exception:
            has_warnings = True
            logger.exception('Could not collect public site visits')
            report_parts.append('⚠️ Посещаемость сайта: недоступна')
            last_actions['Последнее посещение сайта'] = None
        if user_counts is not None:
            report_parts.append(
                '👥 Всего: Telegram — '
                f'{user_counts["telegram_bot"]["total"]} пользователей; WebApp — '
                f'{user_counts["webapp"]["total"]} пользователей с событиями (за всё время)'
            )
            report_parts.append(
                '👤 Бот не заблокирован у '
                f'{user_counts["telegram_bot"]["active"]} из '
                f'{user_counts["telegram_bot"]["total"]}; активность за последние 24 ч: бот '
                f'{user_counts["telegram_bot"]["active_24h"]}, WebApp '
                f'{user_counts["webapp"]["active_24h"]}'
            )
        report_parts.extend(components_lines)
        message_text = '\n'.join(report_parts)

        if mode == 'fast':
            status = 'critical' if is_critical else 'warning' if has_warnings else 'ok'
            self.stdout.write(
                json.dumps(
                    {
                        'mode': 'fast',
                        'status': status,
                        'checked_at': timezone.localtime(now).isoformat(),
                        'duration_seconds': round(time.monotonic() - command_started, 3),
                        'metrics': fast_metric_values,
                        'metric_exclusions': fast_metric_exclusions,
                        'errors_24h_count': errors_24h_count,
                        'site_activity_24h': site_activity_24h,
                        'user_counts': user_counts,
                        'metric_errors': fast_metric_errors,
                        'service_checks': service_checks,
                        'last_actions': last_actions,
                        'components': components_lines[1:],
                    },
                    ensure_ascii=False,
                )
            )
            return

        success = _send_telegram_report(bot_token, chat_id, message_text)
        if success:
            logging.info('Health report sent successfully.')
        else:
            raise CommandError('Failed to send health report after retries.')
