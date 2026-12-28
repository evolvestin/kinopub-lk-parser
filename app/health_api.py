"""Public, cached endpoint for the fast service health report."""

import json
import time
import uuid
from datetime import datetime
from io import StringIO

from django.core.cache import cache
from django.core.management import call_command
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_GET


FAST_HEALTH_CACHE_KEY = 'public_fast_health_report_v1'
FAST_HEALTH_LOCK_KEY = f'{FAST_HEALTH_CACHE_KEY}:refresh_lock'
FAST_HEALTH_CACHE_TTL_SECONDS = 20 * 60
FAST_HEALTH_CACHE_RETENTION_SECONDS = 24 * 60 * 60
# A fresh report can take longer than ten minutes on the production catalogue.
# Keep concurrent requests from starting another full database scan.
FAST_HEALTH_REFRESH_LOCK_SECONDS = 3 * 60 * 60
FAST_HEALTH_REFRESH_WAIT_SECONDS = 6


def _collect_fast_health_report():
    output = StringIO()
    call_command('sendhealthreport', mode='fast', stdout=output)
    report = json.loads(output.getvalue())

    # Keep the public response useful while avoiding exposure of raw exception
    # messages (which may contain database details, URLs, or infrastructure data).
    safe_report = {
        key: report[key]
        for key in (
            'mode',
            'status',
            'checked_at',
            'duration_seconds',
            'metrics',
            'errors_24h_count',
            'site_activity_24h',
            'user_counts',
            'service_checks',
            'last_actions',
        )
        if key in report
    }
    safe_report['service_checks'] = {
        name: {key: value for key, value in details.items() if key != 'error'}
        for name, details in report.get('service_checks', {}).items()
    }
    from app.services.health_metric_fast import FAST_HEALTH_DATA_CHECKS
    metric_names = tuple(label for label, _, _ in FAST_HEALTH_DATA_CHECKS)
    safe_report['metrics'] = {name: value for name, value in report.get('metrics', {}).items() if value > 0}
    safe_report['metric_errors'] = [
        next(
            (name for name in metric_names if error.startswith(f'{name}:')),
            'fast_metric_aggregate',
        )
        for error in report.get('metric_errors', [])
    ]
    safe_report['cached_at'] = timezone.now().isoformat()
    return safe_report


def _get_report_age(report, now):
    cached_at = datetime.fromisoformat(report['cached_at'])
    if timezone.is_naive(cached_at):
        cached_at = timezone.make_aware(cached_at, timezone.get_current_timezone())
    return max(0, round((now - cached_at).total_seconds()))


def _response(report, *, stale=False):
    now = timezone.now()
    age_seconds = _get_report_age(report, now)
    payload = {key: value for key, value in report.items() if key != 'cached_at'}
    payload['metrics'] = {name: value for name, value in payload.get('metrics', {}).items() if value > 0}
    payload.pop('metric_exclusions', None)
    payload.update(
        {
            'last_request_at': report['cached_at'],
            'seconds_since_last_request': age_seconds,
            'cache': {
                'ttl_seconds': FAST_HEALTH_CACHE_TTL_SECONDS,
                'age_seconds': age_seconds,
                'refresh_in_seconds': max(0, FAST_HEALTH_CACHE_TTL_SECONDS - age_seconds),
                'stale': stale or age_seconds >= FAST_HEALTH_CACHE_TTL_SECONDS,
            },
        }
    )
    response = JsonResponse(
        payload,
        json_dumps_params={'ensure_ascii': False},
        content_type='application/json; charset=utf-8',
    )
    response['Cache-Control'] = 'no-store'
    response['X-Robots-Tag'] = 'noindex, nofollow, noarchive'
    return response


@require_GET
def public_fast_health(request):
    """Return the fast health report, refreshing it at most every 20 minutes."""
    now = timezone.now()
    report = cache.get(FAST_HEALTH_CACHE_KEY)
    if report is not None:
        age_seconds = _get_report_age(report, now)
        if age_seconds < FAST_HEALTH_CACHE_TTL_SECONDS:
            return _response(report)

    lock_token = uuid.uuid4().hex
    owns_lock = cache.add(
        FAST_HEALTH_LOCK_KEY,
        lock_token,
        timeout=FAST_HEALTH_REFRESH_LOCK_SECONDS,
    )
    if owns_lock:
        try:
            report = _collect_fast_health_report()
            cache.set(
                FAST_HEALTH_CACHE_KEY,
                report,
                timeout=FAST_HEALTH_CACHE_RETENTION_SECONDS,
            )
            return _response(report)
        except Exception:
            if report is None:
                report = cache.get(FAST_HEALTH_CACHE_KEY)
            if report is not None:
                return _response(report, stale=True)
            return JsonResponse(
                {'status': 'error', 'detail': 'Health report is temporarily unavailable.'},
                status=503,
            )
        finally:
            if cache.get(FAST_HEALTH_LOCK_KEY) == lock_token:
                cache.delete(FAST_HEALTH_LOCK_KEY)

    deadline = time.monotonic() + FAST_HEALTH_REFRESH_WAIT_SECONDS
    while time.monotonic() < deadline:
        time.sleep(0.1)
        report = cache.get(FAST_HEALTH_CACHE_KEY)
        if report is not None:
            age_seconds = _get_report_age(report, timezone.now())
            if age_seconds < FAST_HEALTH_CACHE_TTL_SECONDS:
                return _response(report)

    report = cache.get(FAST_HEALTH_CACHE_KEY)
    if report is not None:
        return _response(report, stale=True)
    return JsonResponse(
        {'status': 'error', 'detail': 'Health report refresh is already in progress.'},
        status=503,
    )
