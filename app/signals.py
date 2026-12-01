import logging
from datetime import timedelta

from asgiref.sync import async_to_sync
from celery.signals import task_postrun, task_prerun
from channels.layers import get_channel_layer
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import F
from django.db.models.signals import m2m_changed, post_delete, post_save, pre_delete, pre_save
from django.dispatch import Signal, receiver
from django.utils import timezone

from app.models import (
    HealthUserActivity,
    HealthUserPopulationAggregate,
    HealthWebAppUser,
    Person,
    TaskRun,
    UserRating,
    ViewHistory,
    ViewUser,
    ViewUserGroup,
)
from app.services.health_user_population import adjust_bot_user_population
from app.services.metrics import invalidate_duplicate_photo_urls_cache
from app.services.stats_calculator import mark_user_stats_aggregates_dirty
from app.telegram_bot import TelegramSender
from shared.constants import DATETIME_FORMAT

view_history_created = Signal()


PERSON_DUPLICATE_CACHE_FIELDS = {
    'name',
    'en_name',
    'tmdb_id',
    'tmdb_photo_url',
    'kp_photo_url',
    'kinopoisk_person_id',
    'master_person',
}


def _queue_duplicate_photo_cache_invalidation():
    if transaction.get_autocommit():
        invalidate_duplicate_photo_urls_cache()
    else:
        transaction.on_commit(invalidate_duplicate_photo_urls_cache)


@receiver(post_save, sender=Person)
def invalidate_duplicate_photo_cache_on_person_save(sender, instance, update_fields, **kwargs):
    if update_fields is None or PERSON_DUPLICATE_CACHE_FIELDS.intersection(update_fields):
        _queue_duplicate_photo_cache_invalidation()


@receiver(post_delete, sender=Person)
def invalidate_duplicate_photo_cache_on_person_delete(sender, instance, **kwargs):
    _queue_duplicate_photo_cache_invalidation()


@receiver(post_delete, sender=ViewUser)
def delete_view_user_message(sender, instance, **kwargs):
    if instance.role_message_id:
        try:
            if settings.USER_MANAGEMENT_CHANNEL_ID:
                TelegramSender().delete_message(
                    settings.USER_MANAGEMENT_CHANNEL_ID, instance.role_message_id
                )
        except Exception:
            pass

@receiver(pre_save, sender=ViewUser)
def remember_health_user_population_before_save(sender, instance, **kwargs):
    instance._health_population_previous = (
        ViewUser.objects.filter(pk=instance.pk)
        .values('telegram_id', 'is_bot_active')
        .first()
        if instance.pk
        else None
    )


@receiver(post_save, sender=ViewUser)
def maintain_health_bot_user_population(sender, instance, **kwargs):
    previous = getattr(instance, '_health_population_previous', None)
    was_bot_user = bool(previous and previous['telegram_id'] is not None)
    is_bot_user = instance.telegram_id is not None
    was_active = was_bot_user and previous['is_bot_active']
    is_active = is_bot_user and instance.is_bot_active
    adjust_bot_user_population(
        total_delta=int(is_bot_user) - int(was_bot_user),
        active_delta=int(is_active) - int(was_active),
    )


@receiver(pre_delete, sender=ViewUser)
def remember_health_user_population_before_delete(sender, instance, **kwargs):
    instance._health_population_was_bot_user = instance.telegram_id is not None
    instance._health_population_was_active = (
        instance.telegram_id is not None and instance.is_bot_active
    )
    instance._health_population_was_webapp_user = HealthWebAppUser.objects.filter(
        user_id=instance.pk
    ).exists()
    instance._health_population_active_sources = list(
        HealthUserActivity.objects.filter(user_id=instance.pk, active_24h=True)
        .values_list('source', flat=True)
    )


@receiver(post_delete, sender=ViewUser)
def maintain_health_user_population_after_delete(sender, instance, **kwargs):
    total_delta = -int(getattr(instance, '_health_population_was_bot_user', False))
    active_delta = -int(getattr(instance, '_health_population_was_active', False))
    adjust_bot_user_population(total_delta=total_delta, active_delta=active_delta)
    if getattr(instance, '_health_population_was_webapp_user', False):
        HealthUserPopulationAggregate.objects.filter(pk=1).update(
            webapp_users_total=F('webapp_users_total') - 1,
            updated_at=timezone.now(),
        )
    for source in getattr(instance, '_health_population_active_sources', []):
        counter = {
            HealthUserActivity.SOURCE_TELEGRAM_BOT: 'bot_users_active_24h',
            HealthUserActivity.SOURCE_WEBAPP: 'webapp_users_active_24h',
        }.get(source)
        if counter:
            HealthUserPopulationAggregate.objects.filter(pk=1).update(
                **{counter: F(counter) - 1, 'updated_at': timezone.now()}
            )


@receiver(view_history_created)
def handle_new_view_history(sender, instance, **kwargs):
    try:
        if getattr(instance, '_skip_broadcast', False):
            return

        sender_service = TelegramSender()

        if not instance.users.exists():
            previous_view = (
                sender.objects.filter(show=instance.show)
                .exclude(id=instance.id)
                .prefetch_related('users')
                .order_by(
                    F('view_date').desc(nulls_last=True),
                    '-season_number',
                    '-episode_number',
                    '-id',
                )
                .first()
            )

            # An empty latest view is an explicit opt-out barrier. Do not skip
            # it and resurrect users from an older non-empty view.
            if previous_view and previous_view.users.exists():
                instance.users.set(previous_view.users.all())

        sender_service.send_history_notification(instance)

        for user in instance.users.all():
            if user.telegram_id:
                sender_service.send_private_history_notification(user.telegram_id, instance)

        if instance.view_date:
            six_months_ago = instance.view_date - timedelta(days=180)

            older_duplicates = sender.objects.filter(
                show=instance.show,
                season_number=instance.season_number,
                episode_number=instance.episode_number,
                view_date__lt=instance.view_date,
                view_date__gte=six_months_ago,
                is_checked=True,
            ).prefetch_related('users')

            current_users_set = set(instance.users.values_list('id', flat=True))

            for old_view in older_duplicates:
                old_users_set = {user.id for user in old_view.users.all()}

                if current_users_set == old_users_set:
                    old_view.is_checked = False
                    old_view.save(update_fields=['is_checked'])
                    sender_service.update_history_message(old_view)

    except Exception as e:
        logging.error(f'Failed to handle new view history signal: {e}')


@receiver(post_save, sender=TaskRun)
def task_run_update(sender, instance, created, **kwargs):
    channel_layer = get_channel_layer()
    if channel_layer:
        created_str = instance.created_at.strftime(DATETIME_FORMAT)

        async_to_sync(channel_layer.group_send)(
            'logs',
            {
                'type': 'task_update',
                'id': instance.id,
                'command': instance.command,
                'arguments': instance.arguments or '-',
                'status': instance.status,
                'status_display': instance.get_status_display(),
                'created_at': created_str,
            },
        )


@receiver(task_postrun)
def notify_schedule_update(sender, **kwargs):
    try:
        channel_layer = get_channel_layer()
        if channel_layer:
            async_to_sync(channel_layer.group_send)('logs', {'type': 'schedule_changed'})
    except Exception as e:
        logging.warning(f'Failed to send schedule update signal: {e}')


@receiver(task_prerun)
def record_task_start(sender, **kwargs):
    try:
        # Пытаемся получить имя задачи (с учетом разных способов вызова)
        task_name = getattr(sender, 'name', None)
        if not task_name and hasattr(sender, 'request'):
            task_name = sender.request.task

        if task_name:
            cache.set(f'last_run_{task_name}', timezone.now(), timeout=None)
            channel_layer = get_channel_layer()
            if channel_layer:
                async_to_sync(channel_layer.group_send)('logs', {'type': 'schedule_changed'})
    except Exception as e:
        logging.error(f'Error in task_prerun signal: {e}')


@receiver(m2m_changed, sender=ViewHistory.users.through)
def invalidate_stats_on_user_change(sender, instance, action, pk_set, **kwargs):
    try:
        if action == 'pre_clear':
            instance._stats_users_before_clear = set(
                instance.users.values_list('id', flat=True)
            )
            return
        if action in ('post_add', 'post_remove', 'post_clear'):
            year = instance.view_date.year if instance.view_date else None
            user_ids = set(pk_set) if pk_set else set()
            user_ids.update(instance.users.values_list('id', flat=True))
            user_ids.update(getattr(instance, '_stats_users_before_clear', set()))

            for uid in user_ids:
                mark_user_stats_aggregates_dirty(uid, year)
            if action == 'post_clear':
                instance._stats_users_before_clear = set()
    except Exception as e:
        logging.error(f'Error in invalidate_stats_on_user_change signal: {e}')


@receiver(m2m_changed, sender=ViewUserGroup.users.through)
def invalidate_stats_on_group_membership_change(sender, instance, action, pk_set, **kwargs):
    if action == 'pre_clear':
        instance._stats_members_before_clear = set(
            instance.users.values_list('id', flat=True)
        )
        return
    if action not in ('post_add', 'post_remove', 'post_clear'):
        return
    user_ids = set(pk_set or ())
    user_ids.update(instance.users.values_list('id', flat=True))
    user_ids.update(getattr(instance, '_stats_members_before_clear', set()))
    for user_id in user_ids:
        mark_user_stats_aggregates_dirty(user_id)
    if action == 'post_clear':
        instance._stats_members_before_clear = set()


@receiver(post_save, sender=ViewUserGroup)
def invalidate_stats_on_group_update(sender, instance, created, **kwargs):
    if created:
        return
    for user_id in instance.users.values_list('id', flat=True):
        mark_user_stats_aggregates_dirty(user_id)


@receiver(pre_save, sender=ViewHistory)
def capture_stats_before_history_change(sender, instance, **kwargs):
    if not instance.pk:
        instance._stats_previous_year = None
        instance._stats_previous_user_ids = set()
        return

    previous = sender.objects.filter(pk=instance.pk).values('view_date').first()
    if previous is None:
        instance._stats_previous_year = None
        instance._stats_previous_user_ids = set()
        return

    previous_date = previous['view_date']
    instance._stats_previous_year = previous_date.year if previous_date else None
    instance._stats_previous_user_ids = set(instance.users.values_list('id', flat=True))


@receiver(post_save, sender=ViewHistory)
def invalidate_stats_on_history_change(sender, instance, created, **kwargs):
    try:
        years = {instance.view_date.year if instance.view_date else None}
        if not created:
            years.add(getattr(instance, '_stats_previous_year', None))

        user_ids = set(instance.users.values_list('id', flat=True))
        user_ids.update(getattr(instance, '_stats_previous_user_ids', set()))
        for user_id in user_ids:
            for year in years:
                mark_user_stats_aggregates_dirty(user_id, year)
    except Exception as e:
        logging.error(f'Error in invalidate_stats_on_history_change signal: {e}')


@receiver(pre_delete, sender=ViewHistory)
def invalidate_stats_on_history_delete(sender, instance, **kwargs):
    try:
        year = instance.view_date.year if instance.view_date else None
        for user_id in instance.users.values_list('id', flat=True):
            mark_user_stats_aggregates_dirty(user_id, year)
    except Exception as e:
        logging.error(f'Error in invalidate_stats_on_history_delete signal: {e}')


@receiver(post_save, sender=UserRating)
def invalidate_stats_on_rating_save(sender, instance, created, **kwargs):
    _invalidate_rating_cache(instance)


@receiver(post_delete, sender=UserRating)
def invalidate_stats_on_rating_delete(sender, instance, **kwargs):
    _invalidate_rating_cache(instance)


def _invalidate_rating_cache(instance):
    try:
        user_id = instance.user_id
        show_id = instance.show_id

        years = set(
            ViewHistory.objects.filter(show_id=show_id, users__id=user_id)
            .exclude(view_date__isnull=True)
            .values_list('view_date__year', flat=True)
        )
        years.add(timezone.now().year)
        if instance.updated_at:
            years.add(instance.updated_at.year)

        for y in years:
            mark_user_stats_aggregates_dirty(user_id, y)
        mark_user_stats_aggregates_dirty(user_id)
    except Exception as e:
        logging.error(f'Error invalidating rating cache: {e}')
