"""Durable, retryable daily strict health report delivery state."""

import json
import logging
import os
from datetime import datetime, timedelta

import requests
from django.conf import settings
from django.core.management import call_command
from django.utils import timezone

logger = logging.getLogger(__name__)

STRICT_HEALTH_REPORT_HOUR_UTC = 15
STRICT_HEALTH_RETRY_SECONDS = 300
STRICT_HEALTH_STALE_LOCK_SECONDS = 90 * 60
STRICT_HEALTH_SLOW_ALERT_SECONDS = 15 * 60
STRICT_HEALTH_STATE_PATH = settings.HEARTBEAT_DIR / 'strict-health-report-state.json'
STRICT_HEALTH_LOCK_PATH = settings.HEARTBEAT_DIR / 'strict-health-report.lock'


def _read_state():
    try:
        with STRICT_HEALTH_STATE_PATH.open(encoding='utf-8') as state_file:
            state = json.load(state_file)
            return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_state(state):
    STRICT_HEALTH_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp_path = STRICT_HEALTH_STATE_PATH.with_name(
        f'{STRICT_HEALTH_STATE_PATH.name}.{os.getpid()}.tmp'
    )
    with temp_path.open('w', encoding='utf-8') as state_file:
        json.dump(state, state_file, ensure_ascii=False)
        state_file.flush()
        os.fsync(state_file.fileno())
    os.replace(temp_path, STRICT_HEALTH_STATE_PATH)


def _send_direct_telegram_notice(message):
    token = settings.BOT_TOKEN
    chat_id = settings.DEV_CHANNEL_ID
    if not token or not chat_id:
        logger.error('Cannot send strict health notice: Telegram credentials are missing.')
        return False

    try:
        response = requests.post(
            f'https://api.telegram.org/bot{token}/sendMessage',
            json={'chat_id': chat_id, 'text': message},
            timeout=10,
        )
        return response.status_code == 200 and response.json().get('ok') is True
    except Exception:
        logger.exception('Could not send strict health notice directly to Telegram.')
        return False


def _try_claim_lock(now):
    STRICT_HEALTH_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(
                STRICT_HEALTH_LOCK_PATH,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                0o600,
            )
        except FileExistsError:
            try:
                lock_age = now.timestamp() - STRICT_HEALTH_LOCK_PATH.stat().st_mtime
                if lock_age <= STRICT_HEALTH_STALE_LOCK_SECONDS:
                    return None
                STRICT_HEALTH_LOCK_PATH.unlink(missing_ok=True)
            except FileNotFoundError:
                continue
        else:
            with os.fdopen(fd, 'w', encoding='ascii') as lock_file:
                lock_file.write(now.isoformat())
                lock_file.flush()
                os.fsync(lock_file.fileno())
            return STRICT_HEALTH_LOCK_PATH
    return None


def run_strict_health_report_if_due(*, now=None, source='health-monitor', force=False):
    """Attempt today's strict report once, then retry failures after a cooldown."""
    now = now or timezone.now()
    report_date = now.date().isoformat()
    state = _read_state()
    if state.get('last_success_date') == report_date and not force:
        return 'already_sent'
    if not force and now.hour < STRICT_HEALTH_REPORT_HOUR_UTC:
        yesterday = (now.date() - timedelta(days=1)).isoformat()
        last_success_date = state.get('last_success_date')
        last_attempt_at = state.get('last_attempt_at')
        attempted_yesterday = False
        if last_attempt_at:
            try:
                attempted_yesterday = datetime.fromisoformat(last_attempt_at).date().isoformat() < report_date
            except (TypeError, ValueError):
                pass
        if last_success_date == yesterday or (
            last_success_date is None and not attempted_yesterday
        ):
            return 'not_due'
        if last_success_date is not None and last_success_date >= yesterday:
            return 'not_due'
    previous_attempt = state.get('last_attempt_at')
    if previous_attempt:
        try:
            previous_attempt_at = datetime.fromisoformat(previous_attempt)
            if timezone.is_naive(previous_attempt_at):
                previous_attempt_at = timezone.make_aware(
                    previous_attempt_at, timezone.get_current_timezone()
                )
            if (
                previous_attempt_at.date().isoformat() == report_date
                and (now - previous_attempt_at).total_seconds() < STRICT_HEALTH_RETRY_SECONDS
            ):
                return 'retry_cooldown'
        except (TypeError, ValueError):
            pass

    try:
        lock_path = _try_claim_lock(now)
    except Exception:
        logger.exception('Could not acquire strict health report delivery lock.')
        return 'lock_error'
    if lock_path is None:
        return 'in_progress'

    try:
        state = _read_state()
        if state.get('last_success_date') == report_date and not force:
            return 'already_sent'
        state.update(
            {
                'last_attempt_at': now.isoformat(),
                'last_attempt_source': source,
                'last_attempt_status': 'running',
            }
        )
        _write_state(state)
        logger.info(
            'Starting strict health report attempt (date=%s source=%s).',
            report_date,
            source,
        )

        try:
            call_command('sendhealthreport', mode='strict')
        except Exception as exc:
            state.update(
                {
                    'last_attempt_status': 'failed',
                    'last_failure_at': timezone.now().isoformat(),
                    'last_failure_type': type(exc).__name__,
                }
            )
            try:
                _write_state(state)
            except Exception:
                logger.exception('Could not persist strict health report failure state.')
            logger.exception('Strict health report delivery failed (source=%s).', source)
            _send_direct_telegram_notice(
                '🚨 Strict health report failed '
                f'({type(exc).__name__}); automatic retry is scheduled in five minutes.'
            )
            return 'failed'

        state.update(
            {
                'last_success_date': report_date,
                'last_success_at': timezone.now().isoformat(),
                'last_attempt_status': 'sent',
                'last_failure_at': None,
                'last_failure_type': None,
            }
        )
        _write_state(state)
        logger.info('Strict health report delivered for %s (source=%s).', report_date, source)
        return 'sent'
    except Exception:
        logger.exception('Strict health report scheduler failed (source=%s).', source)
        return 'scheduler_error'
    finally:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            logger.exception('Could not release strict health report lock.')


def strict_health_report_state():
    return _read_state()


def alert_if_strict_health_report_is_stuck(now=None):
    """Have the existing health monitor alert if its report thread stops progressing."""
    now = now or timezone.now()
    state = _read_state()
    if state.get('last_attempt_status') != 'running':
        return False

    attempt_at = state.get('last_attempt_at')
    if not attempt_at:
        return False
    try:
        attempt_at = datetime.fromisoformat(attempt_at)
        if timezone.is_naive(attempt_at):
            attempt_at = timezone.make_aware(attempt_at, timezone.get_current_timezone())
    except (TypeError, ValueError):
        return False

    if (now - attempt_at).total_seconds() < STRICT_HEALTH_SLOW_ALERT_SECONDS:
        return False
    if state.get('last_slow_alerted_attempt_at') == state.get('last_attempt_at'):
        return False

    previous_alert_attempt = state.get('last_slow_alert_attempt_at')
    if previous_alert_attempt:
        try:
            previous_alert_attempt = datetime.fromisoformat(previous_alert_attempt)
            if timezone.is_naive(previous_alert_attempt):
                previous_alert_attempt = timezone.make_aware(
                    previous_alert_attempt, timezone.get_current_timezone()
                )
            if (now - previous_alert_attempt).total_seconds() < STRICT_HEALTH_RETRY_SECONDS:
                return False
        except (TypeError, ValueError):
            pass

    state['last_slow_alert_attempt_at'] = now.isoformat()
    _write_state(state)
    if _send_direct_telegram_notice(
        '⚠️ Strict health report has been running for over 15 minutes; '
        'the health monitor is checking it.'
    ):
        state['last_slow_alerted_attempt_at'] = state.get('last_attempt_at')
        _write_state(state)
        return True
    return False
