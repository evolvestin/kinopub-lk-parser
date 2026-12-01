"""Incrementally maintained user population and daily activity counters."""

from datetime import timedelta

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from app.models import HealthUserActivity, HealthUserPopulationAggregate, HealthWebAppUser


ACTIVITY_WINDOW = timedelta(hours=24)


def adjust_bot_user_population(*, total_delta=0, active_delta=0):
    if not total_delta and not active_delta:
        return

    HealthUserPopulationAggregate.objects.filter(pk=1).update(
        bot_users_total=F('bot_users_total') + total_delta,
        bot_users_active=F('bot_users_active') + active_delta,
        updated_at=timezone.now(),
    )


def _adjust_active_user_counter(source, delta, *, now=None):
    field = {
        HealthUserActivity.SOURCE_TELEGRAM_BOT: 'bot_users_active_24h',
        HealthUserActivity.SOURCE_WEBAPP: 'webapp_users_active_24h',
    }.get(source)
    if field:
        HealthUserPopulationAggregate.objects.filter(pk=1).update(
            **{field: F(field) + delta, 'updated_at': now or timezone.now()}
        )


@transaction.atomic
def record_user_activity(user, source, *, now=None):
    if not user or not user.pk:
        return False

    now = now or timezone.now()
    activity, created = HealthUserActivity.objects.select_for_update().get_or_create(
        user_id=user.pk,
        source=source,
        defaults={'last_seen_at': now, 'active_24h': True},
    )
    if created:
        _adjust_active_user_counter(source, 1, now=now)
        return True

    if not activity.active_24h:
        activity.active_24h = True
        _adjust_active_user_counter(source, 1, now=now)
    if activity.last_seen_at < now:
        activity.last_seen_at = now
    activity.save(update_fields=['active_24h', 'last_seen_at'])
    return False


@transaction.atomic
def expire_inactive_health_users(*, now=None):
    now = now or timezone.now()
    cutoff = now - ACTIVITY_WINDOW
    expired = {}
    for source, counter_field in (
        (HealthUserActivity.SOURCE_TELEGRAM_BOT, 'bot_users_active_24h'),
        (HealthUserActivity.SOURCE_WEBAPP, 'webapp_users_active_24h'),
    ):
        count, _ = HealthUserActivity.objects.filter(
            source=source,
            active_24h=True,
            last_seen_at__lt=cutoff,
        ).update(active_24h=False)
        if count:
            HealthUserPopulationAggregate.objects.filter(pk=1).update(
                **{counter_field: F(counter_field) - count, 'updated_at': now}
            )
        expired[source] = count
    return expired


@transaction.atomic
def record_webapp_user(user):
    if not user or not user.telegram_id:
        return False

    _, created = HealthWebAppUser.objects.get_or_create(user_id=user.pk)
    if created:
        HealthUserPopulationAggregate.objects.filter(pk=1).update(
            webapp_users_total=F('webapp_users_total') + 1,
            updated_at=timezone.now(),
        )
    record_user_activity(user, HealthUserActivity.SOURCE_WEBAPP)
    return created


def record_telegram_bot_activity(user):
    return record_user_activity(user, HealthUserActivity.SOURCE_TELEGRAM_BOT)
