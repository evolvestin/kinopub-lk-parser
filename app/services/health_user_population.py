"""Incrementally maintained user population counters for health reports."""

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from app.models import HealthUserPopulationAggregate, HealthWebAppUser


def adjust_bot_user_population(*, total_delta=0, active_delta=0):
    if not total_delta and not active_delta:
        return

    HealthUserPopulationAggregate.objects.filter(pk=1).update(
        bot_users_total=F('bot_users_total') + total_delta,
        bot_users_active=F('bot_users_active') + active_delta,
        updated_at=timezone.now(),
    )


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
    return created
