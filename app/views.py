import functools
import hashlib
import json
import logging
import random
import re
import secrets
import urllib.parse
import uuid
from collections import defaultdict
from datetime import datetime, timedelta

import requests
from django.conf import settings
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth.models import Permission, User
from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.db.models import Avg, Case, F, IntegerField, Max, Prefetch, Q, Sum, Value, When
from django.db.models.query import QuerySet
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods
from redis import Redis
from requests.adapters import HTTPAdapter

from app.admin_site import admin_site
from app.models import (
    CasinoSpin,
    Code,
    Country,
    ExternalRating,
    Genre,
    LogEntry,
    MutedShowNotification,
    Person,
    RejectedPersonPhoto,
    SharedStat,
    Show,
    ShowCrew,
    ShowDuration,
    TelegramBackup,
    TelegramLog,
    WebAppAnalyticsEvent,
    UserRating,
    ViewHistory,
    ViewUser,
    ViewUserGroup,
    WishlistFolder,
    WishlistItem,
)
from app.services.imdb_sync import get_latest_imdb_sync_at
from app.services.metrics import (
    DUPLICATE_PHOTO_MEMBER_PAGE_SIZE,
    PERSON_DETAIL_CACHE_TIMEOUT,
    SYSTEM_STATUS_SNAPSHOT_KEY,
    get_active_countries_list,
    get_duplicate_photo_urls_page,
    get_duplicate_photo_url_group_members,
    get_global_metrics_history,
    get_has_rating_list,
    get_imdb_unrated_list,
    get_kp_unrated_list,
    get_missing_country_meta_list,
    get_missing_durations_list,
    get_missing_imdb_id_list,
    get_missing_imdb_list,
    get_missing_kp_list,
    get_missing_plot_list,
    get_missing_status_list,
    get_missing_tmdb_id_list,
    get_missing_year_list,
    get_no_countries_list,
    get_no_genres_list,
    get_persons_avatar_list,
    get_profession_persons_list,
    get_tmdb_missing_durations_list,
    get_tmdb_missing_plot_list,
    get_tmdb_missing_status_list,
    get_tmdb_missing_year_list,
    get_tmdb_no_countries_list,
    get_tmdb_no_genres_list,
    get_tmdb_no_kp_list,
    get_tmdb_only_shows_list,
    get_total_genres_list,
    get_total_persons_list,
    get_total_shows_list,
    get_unmapped_genres_list,
    get_unused_countries_list,
    get_unused_persons_list,
    invalidate_duplicate_photo_urls_cache,
    person_detail_cache_key,
)
from app.services.stats_calculator import (
    generate_global_stats,
    generate_group_stats,
    generate_user_stats,
    mark_user_stats_aggregates_dirty,
    load_user_stats_aggregate_periods,
)
from app.services.show_identity import normalize_show_type
from app.services.health_user_population import (
    record_telegram_bot_activity,
    record_webapp_user,
)
from app.services.telegram_auth import validate_telegram_init_data
from app.tasks import send_view_confirmation_task
from app.telegram_bot import TelegramSender
from app.utils import format_user_for_rating, get_original_image_url, normalize_imdb_id
from shared.constants import (
    GENRES_MAPPING,
    PERMANENT_ADMIN_IDS,
    PROFESSIONS_PLURAL_MAP_RU,
    RAW_TO_NORMALIZED_COUNTRY,
    RAW_TO_NORMALIZED_GENRE,
    SERIES_TYPES,
    SHOW_STATUS_DISPLAY_RU,
    SHOW_TYPE_MAPPING,
    SHOW_TYPE_DISPLAY_RU,
    DatePrecision,
    RedisQueue,
    UserRole,
)
from shared.formatters import format_country_display_names, format_precision_date, format_se
from shared.media import build_poster_url, build_show_poster_options, get_poster_url

logger = logging.getLogger('app')


def _api_show_type(value):
    """Expose the canonical show type even for legacy compact DB values."""
    normalized, _ = normalize_show_type(value)
    return normalized or value

ALLOWED_PROXY_DOMAINS = (
    'image.tmdb.org',
    'kinopoisk.ru',
    'avatars.mds.yandex.net',
    'st.kp.yandex.net',
    'hd.kinopoisk.ru',
    'telegram.org',
    't.me',
    'kinopub.me',
    'kinopub.net',
    'kinopub.org',
    'kinopub.cc',
    'google.com',
)


def _get_normalized_countries_strings(countries_iterable, country_dict=None):
    if country_dict is None:
        country_dict = dict(Country.objects.values_list('name', 'emoji_flag'))
    return format_country_display_names(countries_iterable, country_dict)


def redirect_index(request):
    return render(request, 'redirect.html', {'site_url': settings.SITE_AUX_URL})


def metrics(request):
    metrics_history = get_global_metrics_history()
    system_status = (
        metrics_history.get(SYSTEM_STATUS_SNAPSHOT_KEY, {})
        .get('now', {})
        .get('data', {})
    )
    last_actions = system_status.get('last_actions', {})
    errors_24h_count = system_status.get('errors_24h_count', 0)
    bot_users_active = system_status.get('bot_users_active', 0)
    bot_users_total = system_status.get('bot_users_total', 0)

    context = {
        'last_actions': last_actions,
        'errors_24h_count': errors_24h_count,
        'bot_users_active': bot_users_active,
        'bot_users_total': bot_users_total,
        'metrics_json': json.dumps(metrics_history),
    }
    if request.user.is_staff:
        from django.db.models import Avg, Count, Sum
        from app.models import PublicVisit
        recent_visits = PublicVisit.objects.filter(started_at__gte=timezone.now() - timedelta(days=1))
        stats = recent_visits.aggregate(sessions=Count('id'), pageviews=Sum('pageviews'), duration=Avg('active_seconds'))
        visits = list(recent_visits.order_by('-last_seen_at').values(
            'ip_address', 'visitor_fingerprint', 'started_at', 'last_seen_at', 'active_seconds', 'pageviews',
            'pages', 'referrer_host', 'browser', 'operating_system', 'device_type',
        )[:50])
        for visit in visits:
            visit['started_at'] = visit['started_at'].isoformat()
            visit['last_seen_at'] = visit['last_seen_at'].isoformat()
        context['public_visit_stats'] = json.dumps({
            'sessions': stats['sessions'], 'pageviews': stats['pageviews'] or 0,
            'duration': round(stats['duration'] or 0),
            'unique_ips': recent_visits.filter(ip_address__isnull=False).exclude(ip_address='').values('ip_address').distinct().count(),
            'visits': visits,
        })
    return render(request, 'index.html', context)


def robots_txt(request):
    lines = [
        'User-agent: *',
        'Disallow: /admin/',
        'Allow: /api/image_proxy/',
        'Disallow: /api/',
        'Disallow: /webapp/',
        'Disallow: /webapp-preview/',
        'Disallow: /webapp-preview-app/',
        f'Sitemap: {request.build_absolute_uri("/sitemap.xml")}',
    ]
    return HttpResponse('\n'.join(lines), content_type='text/plain')


def _toggle_user_in_view(user, view_id):
    """Вспомогательная функция для переключения участия пользователя в просмотре."""
    view_history = ViewHistory.objects.get(id=view_id)

    if user in view_history.users.all():
        view_history.users.remove(user)
        action = 'removed'
    else:
        view_history.users.add(user)
        action = 'added'

    TelegramSender().update_history_message(view_history)
    return action


def _get_user_ratings_for_shows(user, show_ids):
    """Возвращает маппинг {show_id: rating} для оценок пользователя (среднее по всем оценкам)."""
    if not user or not show_ids:
        return {}

    ratings = (
        UserRating.objects.filter(user=user, show_id__in=show_ids)
        .values('show_id')
        .annotate(avg_rating=Avg('rating'))
    )

    return {r['show_id']: round(r['avg_rating'], 1) for r in ratings}


def _serialize_show_details(show, user=None):
    """Собирает словарь с данными о шоу и рейтингами."""
    internal_rating, user_ratings = show.get_internal_rating_data(current_user=user)
    personal_rating = None
    personal_episodes_count = 0

    # Определяем ID пользователей, которых текущий пользователь имеет право видеть
    visible_ids = set()
    viewer_groups = []
    if user:
        visible_ids.add(user.id)
        if user.role != UserRole.GUEST:
            # Получаем ID всех сокомандников (участников тех же групп)
            viewer_groups = list(user.groups.prefetch_related('users').all())
            mate_ids = ViewUser.objects.filter(groups__users=user).values_list('id', flat=True)
            visible_ids.update(mate_ids)

        personal_rating = UserRating.objects.filter(user=user, show=show).aggregate(
            avg=Avg('rating')
        )['avg']

        if personal_rating is not None:
            personal_rating = round(personal_rating, 1)

        personal_episodes_count = UserRating.objects.filter(
            user=user, show=show, season_number__isnull=False
        ).count()

    history_qs = (
        ViewHistory.objects.filter(show=show)
        .prefetch_related('users')
        .order_by(F('view_date').desc(nulls_last=True), '-id')
    )

    view_history_list = []
    last_message_id = None

    for h in history_qs:
        if not last_message_id and h.telegram_message_id:
            last_message_id = h.telegram_message_id

        # Фильтруем пользователей в записи истории согласно области видимости
        # Если запрашивает аноним (нет user), он не видит никого (или можно оставить базовую логику)
        if user:
            h_users = [u for u in h.users.all() if u.id in visible_ids]
        else:
            h_users = []

        if not h_users:
            continue

        history_user_ids = {u.id for u in h_users}
        added_group_ids = [
            group.id
            for group in viewer_groups
            if any(member.id in history_user_ids for member in group.users.all())
        ]

        view_history_list.append(
            {
                'id': h.id,
                'date': format_precision_date(h.view_date, h.date_precision),
                'season': h.season_number,
                'episode': h.episode_number,
                'users': [
                    f'@{u.username}' if u.username else u.name or str(u.telegram_id)
                    for u in h_users
                ],
                'message_id': h.telegram_message_id,
                'is_viewer': user.id in history_user_ids if user else False,
                'added_group_ids': added_group_ids,
            }
        )

    normalized_countries = _get_normalized_countries_strings(show.countries.all())

    return {
        'id': show.id,
        'title': show.title,
        'original_title': show.original_title,
        'type': _api_show_type(show.type),
        'is_3d': show.is_3d,
        'year': show.year,
        'status': show.status,
        'kinopoisk_rating': show.kinopoisk_rating,
        'imdb_rating': show.imdb_rating,
        'countries': normalized_countries,
        'genres': show.display_genres,
        'kinopoisk_url': show.kinopoisk_url,
        'imdb_url': show.imdb_url,
        'internal_rating': internal_rating,
        'user_ratings': user_ratings,
        'personal_rating': personal_rating,
        'personal_episodes_count': personal_episodes_count,
        'channel_message_id': last_message_id,
        'view_history': view_history_list,
    }


def _check_token(request):
    """Проверяет наличие и корректность X-Bot-Token в заголовках."""
    expected_token = settings.BOT_TOKEN
    if not expected_token:
        return False
    return request.headers.get('X-Bot-Token') == expected_token


@csrf_exempt
@require_http_methods(['GET'])
def internal_kinopub_code(request):
    """Return the newest unexpired KinoPub OTP to an internal caller.

    The endpoint is intentionally separate from the bot API token. It never
    returns expired codes and does not expose the code in logs or response
    headers. A dedicated token keeps this operational helper independent from
    public bot integrations.
    """
    configured_token = settings.KINOPUB_CODE_API_TOKEN
    if not configured_token:
        return JsonResponse({'error': 'KinoPub code endpoint is not configured'}, status=503)

    supplied_token = request.headers.get('X-Kinopub-Code-Token', '')
    if not secrets.compare_digest(supplied_token, configured_token):
        return JsonResponse({'error': 'Unauthorized'}, status=401)

    received_after = timezone.now() - timedelta(minutes=settings.CODE_LIFETIME_MINUTES)
    code_query = Code.objects.filter(created_at__gte=received_after)
    after_value = request.GET.get('after')
    if after_value:
        try:
            after_dt = datetime.fromisoformat(after_value.replace('Z', '+00:00'))
            if timezone.is_naive(after_dt):
                after_dt = timezone.make_aware(after_dt, timezone.get_current_timezone())
        except ValueError:
            return JsonResponse({'error': 'Invalid after timestamp'}, status=400)
        code_query = code_query.filter(created_at__gte=after_dt)

    code_obj = code_query.order_by('-created_at').first()
    if not code_obj:
        response = JsonResponse({'error': 'No unexpired KinoPub code'}, status=404)
    else:
        expires_at = code_obj.created_at + timedelta(minutes=settings.CODE_LIFETIME_MINUTES)
        response = JsonResponse(
            {
                'code': code_obj.code,
                'received_at': code_obj.received_at.isoformat(),
                'created_at': code_obj.created_at.isoformat(),
                'expires_at': expires_at.isoformat(),
            }
        )
    response['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    response['Pragma'] = 'no-cache'
    return response


def protected_bot_api(func):
    """Декоратор для проверки токена и стандартной обработки ошибок."""

    @functools.wraps(func)
    def wrapper(request, *args, **kwargs):
        if not _check_token(request):
            return JsonResponse({'error': 'Unauthorized'}, status=403)
        try:
            return func(request, *args, **kwargs)
        except ObjectDoesNotExist:
            return JsonResponse({'error': 'Not found'}, status=404)
        except Exception as e:
            logging.error(f'API Error in {func.__name__}: {e}')
            return JsonResponse({'error': str(e)}, status=400)

    return wrapper


@csrf_exempt
@protected_bot_api
@require_http_methods(['POST'])
def bot_widget_query(request):
    from app.services.widget_queries import widget_query

    try:
        payload = json.loads(request.body)
        telegram_id = int(payload['telegram_id'])
        command = payload['command']
    except (ValueError, TypeError, KeyError, json.JSONDecodeError):
        return JsonResponse({'error': 'Некорректный запрос'}, status=400)
    result = widget_query(telegram_id, command)
    if 'error' not in result and command != 't':
        result['theme'] = (
            ViewUser.objects.filter(telegram_id=telegram_id)
            .values_list('webapp_theme', flat=True)
            .first()
            or 'dark'
        )
        max_response_bytes = 2048 if command.endswith(':full') else 1024
        while len(
            json.dumps(result, ensure_ascii=False, separators=(',', ':')).encode()
        ) > max_response_bytes:
            if result.get('items'):
                result['items'].pop()
                result['more'] = True
                result['next'] = result.get('offset', 0) + len(result['items'])
            elif result.get('plot'):
                result['plot'] = result['plot'][:-20]
                result['plot_truncated'] = True
            elif result.get('details'):
                result['details'].pop()
            else:
                result = {'error': 'Ответ слишком большой'}
                break
    return JsonResponse(result, json_dumps_params={'ensure_ascii': False, 'separators': (',', ':')})


@csrf_exempt
@protected_bot_api
@require_http_methods(['GET'])
def check_bot_user(request, telegram_id):
    if telegram_id in PERMANENT_ADMIN_IDS:
        return JsonResponse(
            {
                'exists': True,
                'role': UserRole.ADMIN,
                'is_anonymous': False,
                'privacy_choice_made': True,
            }
        )
    try:
        user = ViewUser.objects.get(telegram_id=telegram_id)
        return JsonResponse(
            {
                'exists': True,
                'role': user.role,
                'is_anonymous': user.is_anonymous,
                'privacy_choice_made': user.privacy_choice_made,
            }
        )
    except ViewUser.DoesNotExist:
        return JsonResponse({'exists': False, 'role': UserRole.GUEST.value})


@csrf_exempt
@protected_bot_api
@require_http_methods(['GET'])
def bot_latest_backup(request):
    try:
        telegram_id = int(request.GET.get('telegram_id', ''))
    except (TypeError, ValueError):
        return JsonResponse({'error': 'Invalid telegram_id'}, status=400)

    if telegram_id not in PERMANENT_ADMIN_IDS and not ViewUser.objects.filter(
        telegram_id=telegram_id, role=UserRole.ADMIN
    ).exists():
        return JsonResponse({'error': 'Forbidden'}, status=403)

    backup = TelegramBackup.objects.filter(status=TelegramBackup.Status.UPLOADED).first()
    if backup is None:
        return JsonResponse({'backup': None})

    return JsonResponse(
        {
            'backup': {
                'id': str(backup.id),
                'manifest_file_id': backup.manifest_file_id,
                'source_filename': backup.source_filename,
                'size_bytes': backup.size_bytes,
                'part_count': backup.part_count,
                'sha256': backup.sha256,
                'created_at': backup.created_at.isoformat(),
            }
        }
    )


@csrf_exempt
@protected_bot_api
@require_http_methods(['GET'])
def bot_runtime_config(request):
    from app.models import RuntimeSetting
    from app.runtime_config import BOT_PUBLIC_RUNTIME_KEYS

    rows = RuntimeSetting.objects.filter(key__in=BOT_PUBLIC_RUNTIME_KEYS, is_secret=False)
    return JsonResponse(
        {
            'environment': settings.ENVIRONMENT,
            'values': {row.key: row.typed_value(settings.ENVIRONMENT) for row in rows},
        }
    )


@csrf_exempt
@protected_bot_api
@require_http_methods(['POST'])
def bot_toggle_claim(request):
    """
    Переключает участие пользователя в просмотре (добавляет или удаляет).
    """
    try:
        data = json.loads(request.body)
        telegram_id = data.get('telegram_id')
        view_id = data.get('view_id')

        user = ViewUser.objects.get(telegram_id=telegram_id)
        action = _toggle_user_in_view(user, view_id)

        return JsonResponse({'status': 'ok', 'action': action})
    except (ViewUser.DoesNotExist, ViewHistory.DoesNotExist):
        return JsonResponse({'error': 'Not found'}, status=404)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=400)


@csrf_exempt
@require_http_methods(['POST'])
@protected_bot_api
def register_bot_user(request):
    data = json.loads(request.body)
    telegram_id = data.get('telegram_id')
    username = data.get('username')
    first_name = data.get('first_name', '')
    start_payload = str(data.get('start_payload') or '').strip()
    registration_source = ''
    if start_payload == 'site':
        registration_source = 'site'
    elif re.fullmatch(r'site_show_\d+', start_payload):
        registration_source = start_payload
    login_username = username if username else str(telegram_id)

    host = 'localhost'
    for origin in getattr(settings, 'CSRF_TRUSTED_ORIGINS', []):
        if 'localhost' not in origin and '127.0.0.1' not in origin:
            host = origin.replace('https://', '').replace('http://', '').split('/')[0]
            break
    email = f'{login_username}@{host}'

    view_user, created = ViewUser.objects.get_or_create(
        telegram_id=telegram_id,
        defaults={
            'username': username,
            'name': first_name,
            'language': data.get('language_code', 'ru'),
            'role': UserRole.ADMIN if telegram_id in PERMANENT_ADMIN_IDS else UserRole.GUEST,
            'is_bot_active': True,
            'registration_source': registration_source,
        },
    )

    # Используем метод модели для обновления данных (DRY) и запоминаем изменения
    updated_fields = []
    if not created:
        updated_fields = view_user.update_personal_details(
            username=username,
            name=first_name,
            language=data.get('language_code', 'ru'),
            is_active=True,
        )
    if telegram_id in PERMANENT_ADMIN_IDS and view_user.role != UserRole.ADMIN:
        view_user.role = UserRole.ADMIN
        view_user.save(update_fields=['role'])

    django_user, user_created = User.objects.get_or_create(
        username=login_username,
        defaults={
            'email': email,
            'is_staff': False,
            'is_superuser': False,
            'first_name': first_name[:30],
        },
    )
    if user_created:
        django_user.set_password(str(uuid.uuid4()))
        django_user.save()

    if view_user.django_user != django_user:
        view_user.django_user = django_user
        view_user.save()

    sync_user_permissions(django_user, view_user.role)
    record_telegram_bot_activity(view_user)

    try:
        if created or not view_user.role_message_id:
            TelegramSender().send_user_role_message(view_user)
        elif updated_fields and ('username' in updated_fields or 'name' in updated_fields):
            TelegramSender().update_user_role_message(view_user)
    except Exception as e:
        logging.error(f'Role msg error for {telegram_id}: {e}')

    return JsonResponse(
        {'status': 'ok', 'created': created, 'role': view_user.role, 'user_id': view_user.id}
    )


@csrf_exempt
@protected_bot_api
@require_http_methods(['POST'])
def set_bot_user_role(request):
    try:
        data = json.loads(request.body)
        telegram_id = data.get('telegram_id')
        new_role = data.get('role')
        message_id = data.get('message_id')

        view_user = ViewUser.objects.get(telegram_id=telegram_id)

        # Проверка актуальности сообщения (защита от нажатий на старые кнопки)
        if view_user.role_message_id and message_id:
            if int(view_user.role_message_id) != int(message_id):
                return JsonResponse(
                    {'status': 'error', 'message': 'Message outdated. Please refresh or resend.'},
                    status=409,
                )

        if new_role not in [r.value for r in UserRole]:
            return JsonResponse({'error': 'Invalid role'}, status=400)

        view_user.role = new_role
        view_user.save()

        if view_user.django_user:
            sync_user_permissions(view_user.django_user, new_role)

        try:
            TelegramSender().update_user_role_message(view_user)
        except Exception:
            pass

        if new_role != UserRole.GUEST:
            try:
                TelegramSender().send_role_upgrade_notification(view_user.telegram_id, new_role)
            except Exception as e:
                logging.error(f'Failed to send upgrade notification to {telegram_id}: {e}')

        return JsonResponse({'status': 'ok', 'new_role': new_role})
    except ViewUser.DoesNotExist:
        return JsonResponse({'error': 'User not found'}, status=404)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=400)


def sync_user_permissions(user, role):
    """Назначает права Django пользователю на основе роли ViewUser."""
    # Очищаем группы и индивидуальные права перед назначением новых
    user.groups.clear()
    user.user_permissions.clear()

    if role == UserRole.ADMIN:
        user.is_staff = True
        user.is_superuser = True
    elif role == UserRole.VIEWER:
        user.is_staff = True
        user.is_superuser = False

        # Получаем права на просмотр (view_) для всех моделей приложения app
        permissions = Permission.objects.filter(
            content_type__app_label='app', codename__startswith='view_'
        )
        # Назначаем права напрямую, чтобы они отображались в окне "User permissions"
        user.user_permissions.set(permissions)
    else:
        # GUEST
        user.is_staff = False
        user.is_superuser = False

    user.save()


@csrf_exempt
@protected_bot_api
@require_http_methods(['POST'])
def update_bot_user(request):
    """
    Обновляет персональные данные пользователя (имя, username, язык) и статус активности.
    Вызывается при любом взаимодействии с ботом.
    """
    try:
        data = json.loads(request.body)
        telegram_id = data.get('telegram_id')

        try:
            view_user = ViewUser.objects.get(telegram_id=telegram_id)
        except ViewUser.DoesNotExist:
            return JsonResponse({'status': 'skipped', 'reason': 'user_not_found'})

        # Используем метод модели для обновления данных (DRY)
        updated_fields = view_user.update_personal_details(
            username=data.get('username'),
            name=data.get('first_name', ''),
            language=data.get('language_code', 'en'),
            is_active=data.get('is_active'),
        )

        # Если изменилось имя/юзернейм, обновляем сообщение в админ-канале
        if updated_fields and ('username' in updated_fields or 'name' in updated_fields):
            try:
                TelegramSender().update_user_role_message(view_user)
            except Exception:
                pass

        return JsonResponse({'status': 'ok', 'updated': updated_fields})

    except Exception as e:
        logging.error(f'Update user error: {e}')
        return JsonResponse({'error': str(e)}, status=400)


@csrf_exempt
@protected_bot_api
@require_http_methods(['GET'])
def bot_search_shows(request):
    query = request.GET.get('q', '').strip()
    if not query:
        return JsonResponse({'results': []})

    search_filter = Q(title__icontains=query) | Q(original_title__icontains=query)
    if normalized_imdb_id := normalize_imdb_id(query):
        search_filter |= Q(imdb_id=normalized_imdb_id)

    shows = (
        Show.objects.filter(search_filter)
        .select_related('ext_rating')
        .prefetch_related('countries', 'genres', 'ratings__user')
        .distinct()[:20]
    )

    user = None
    if telegram_id := request.GET.get('telegram_id'):
        user = ViewUser.objects.filter(telegram_id=telegram_id).first()

    show_ids = [s.id for s in shows]
    user_ratings = _get_user_ratings_for_shows(user, show_ids)

    country_dict = dict(Country.objects.values_list('name', 'emoji_flag'))

    results = []
    for show in shows:
        poster_url = build_poster_url(show.kinopub_id, show.tmdb_poster_path)
        if poster_url:
            parsed_poster_url = urllib.parse.urlsplit(poster_url)
            if not parsed_poster_url.scheme:
                public_base = (
                    getattr(settings, 'PUBLIC_SITE_URL', '')
                    or getattr(settings, 'WEBAPP_PUBLIC_URL', '')
                ).rstrip('/')
                poster_url = (
                    urllib.parse.urljoin(f'{public_base}/', poster_url.lstrip('/'))
                    if public_base
                    else None
                )
            elif parsed_poster_url.scheme not in {'http', 'https'} or not parsed_poster_url.netloc:
                poster_url = None
        internal_rating, user_ratings_list = show.get_internal_rating_data(current_user=user)

        results.append(
            {
                'id': show.id,
                'title': show.title,
                'original_title': show.original_title,
                'year': show.year,
                'type': _api_show_type(show.type),
                'status': show.status,
                'poster_url': poster_url,
                'imdb_rating': show.imdb_rating,
                'kinopoisk_rating': getattr(getattr(show, 'ext_rating', None), 'kp', None),
                'imdb_url': show.imdb_url,
                'kinopoisk_url': show.kinopoisk_url,
                'countries': _get_normalized_countries_strings(show.countries.all(), country_dict)[
                    :3
                ],
                'genres': show.display_genres[:3],
                'internal_rating': internal_rating,
                'user_ratings': user_ratings_list,
                'user_rating': user_ratings.get(show.id),
            }
        )

    return JsonResponse({'results': results})


@csrf_exempt
@protected_bot_api
@require_http_methods(['GET'])
def bot_get_show_details(request, show_id):
    try:
        show = Show.objects.prefetch_related('countries', 'genres').get(id=show_id)
        user = None
        if telegram_id := request.GET.get('telegram_id'):
            try:
                user = ViewUser.objects.get(telegram_id=telegram_id)
            except ViewUser.DoesNotExist:
                pass

        data = _serialize_show_details(show, user)
        return JsonResponse(data)
    except Show.DoesNotExist:
        return JsonResponse({'error': 'Not found'}, status=404)


@csrf_exempt
@protected_bot_api
@require_http_methods(['GET'])
def bot_get_by_imdb(request, imdb_id):
    try:
        normalized_imdb_id = normalize_imdb_id(imdb_id)
        show = (
            Show.objects.filter(imdb_id=normalized_imdb_id)
            .prefetch_related('countries', 'genres')
            .first()
            if normalized_imdb_id
            else None
        )

        if not show:
            return JsonResponse({'error': 'Not found'}, status=404)

        user = None
        if telegram_id := request.GET.get('telegram_id'):
            try:
                user = ViewUser.objects.get(telegram_id=telegram_id)
            except ViewUser.DoesNotExist:
                pass

        data = _serialize_show_details(show, user)
        return JsonResponse(data)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=400)


def _manage_view_assignment(request, action):
    try:
        data = json.loads(request.body)
        telegram_id = data.get('telegram_id')
        view_id = data.get('view_id')

        user = ViewUser.objects.get(telegram_id=telegram_id)
        view_history = ViewHistory.objects.get(id=view_id)

        if action == 'add':
            view_history.users.add(user)
            TelegramSender().update_history_message(view_history)

            show_title = view_history.show.title or view_history.show.original_title
            info = show_title
            if view_history.season_number:
                info += f' ({format_se(view_history.season_number, view_history.episode_number)})'
            logger.info(
                'View assignment action=add telegram_id=%s view_id=%s remaining_user_ids=%s',
                telegram_id,
                view_id,
                list(view_history.users.values_list('telegram_id', flat=True)),
            )
            return JsonResponse({'status': 'ok', 'info': info})
        elif action == 'remove':
            before_user_ids = list(view_history.users.values_list('telegram_id', flat=True))
            view_history.users.remove(user)
            TelegramSender().update_history_message(view_history)
            remaining_user_ids = list(view_history.users.values_list('telegram_id', flat=True))
            logger.info(
                'View assignment action=remove telegram_id=%s view_id=%s '
                'before_user_ids=%s remaining_user_ids=%s',
                telegram_id,
                view_id,
                before_user_ids,
                remaining_user_ids,
            )

            return JsonResponse({'status': 'ok', 'remaining_user_ids': remaining_user_ids})

    except (ViewUser.DoesNotExist, ViewHistory.DoesNotExist):
        return JsonResponse({'error': 'Not found'}, status=404)
    except Exception as e:
        logging.error(f'Error in _manage_view_assignment ({action}): {e}', exc_info=True)
        return JsonResponse({'error': str(e)}, status=400)


@csrf_exempt
@protected_bot_api
@require_http_methods(['POST'])
def bot_assign_view(request):
    return _manage_view_assignment(request, 'add')


@csrf_exempt
@protected_bot_api
@require_http_methods(['POST'])
def bot_unassign_view(request):
    return _manage_view_assignment(request, 'remove')


@csrf_exempt
@protected_bot_api
@require_http_methods(['POST'])
def bot_toggle_view_check(request):
    try:
        data = json.loads(request.body)
        view_id = data.get('view_id')
        telegram_id = data.get('telegram_id')

        view = ViewHistory.objects.get(id=view_id)

        if telegram_id:
            try:
                user = ViewUser.objects.get(telegram_id=telegram_id)
                if user.role == UserRole.VIEWER:
                    if not view.users.filter(id=user.id).exists():
                        return JsonResponse(
                            {
                                'status': 'error',
                                'error': 'Вы должны быть в списке зрителей, чтобы менять статус.',
                            }
                        )
                elif user.role != UserRole.ADMIN:
                    return JsonResponse({'status': 'error', 'error': 'Недостаточно прав.'})
            except ViewUser.DoesNotExist:
                return JsonResponse({'status': 'error', 'error': 'Пользователь не найден.'})

        view.is_checked = not view.is_checked
        view.save(update_fields=['is_checked'])

        TelegramSender().update_history_message(view)

        status_text = 'учтен' if view.is_checked else 'не учтен'
        message = f'Просмотр теперь {status_text}.'

        if not view.is_checked:
            current_user_ids = set(view.users.values_list('id', flat=True))

            candidates = (
                ViewHistory.objects.filter(
                    show=view.show,
                    season_number=view.season_number,
                    episode_number=view.episode_number,
                    is_checked=False,
                )
                .exclude(id=view.id)
                .order_by(F('view_date').desc(nulls_last=True), '-id')
            )

            for candidate in candidates:
                candidate_user_ids = set(candidate.users.values_list('id', flat=True))
                if candidate_user_ids == current_user_ids:
                    candidate.is_checked = True
                    candidate.save(update_fields=['is_checked'])
                    TelegramSender().update_history_message(candidate)
                    message += ' Восстановлен статус просмотра.'
                    break

        return JsonResponse({'status': 'ok', 'message': message, 'is_checked': view.is_checked})

    except ViewHistory.DoesNotExist:
        return JsonResponse({'error': 'Not found'}, status=404)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=400)


@csrf_exempt
@protected_bot_api
@require_http_methods(['POST'])
def bot_toggle_view_user(request):
    try:
        data = json.loads(request.body)
        telegram_id = data.get('telegram_id')
        view_id = data.get('view_id')

        user, _ = ViewUser.objects.get_or_create(
            telegram_id=telegram_id,
            defaults={
                'name': str(telegram_id),
                'role': UserRole.GUEST,
                'is_bot_active': True,
            },
        )

        action = _toggle_user_in_view(user, view_id)

        return JsonResponse({'status': 'ok', 'action': action})
    except ViewHistory.DoesNotExist:
        return JsonResponse({'error': 'Not found'}, status=404)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=400)


@csrf_exempt
@protected_bot_api
@require_http_methods(['POST'])
def bot_rate_show(request):
    try:
        data = json.loads(request.body)
        telegram_id = data.get('telegram_id')
        show_id = data.get('show_id')
        rating = float(data.get('rating'))
        season = data.get('season')
        episode = data.get('episode')

        user = ViewUser.objects.get(telegram_id=telegram_id)
        show = Show.objects.get(id=show_id)

        UserRating.objects.update_or_create(
            user=user,
            show=show,
            season_number=season,
            episode_number=episode,
            defaults={'rating': rating},
        )

        history_qs = ViewHistory.objects.filter(
            show=show,
            season_number=season or 0,
            episode_number=episode or 0,
            users=user,
            telegram_message_id__isnull=False,
        )

        sender = TelegramSender()
        for history_item in history_qs:
            sender.update_history_message(history_item)

        return JsonResponse({'status': 'ok', 'rating': rating})

    except (ViewUser.DoesNotExist, Show.DoesNotExist):
        return JsonResponse({'error': 'Not found'}, status=404)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=400)


@csrf_exempt
@protected_bot_api
@require_http_methods(['GET'])
def bot_get_show_episodes(request, show_id):
    try:
        telegram_id = request.GET.get('telegram_id')
        user_ratings_map = {}

        if telegram_id:
            try:
                user = ViewUser.objects.get(telegram_id=telegram_id)
                ratings = UserRating.objects.filter(user=user, show_id=show_id)
                for rating_entry in ratings:
                    season_number = rating_entry.season_number
                    episode_number = rating_entry.episode_number
                    if season_number and episode_number:
                        user_ratings_map[(season_number, episode_number)] = rating_entry.rating
            except ViewUser.DoesNotExist:
                pass

        durations = (
            ShowDuration.objects.filter(
                show_id=show_id,
                season_number__isnull=False,
                season_number__gt=0,
                episode_number__isnull=False,
                episode_number__gt=0,
            )
            .values('season_number', 'episode_number')
            .order_by('season_number', 'episode_number')
        )

        result = []
        for duration_data in durations:
            season_number = duration_data['season_number']
            episode_number = duration_data['episode_number']
            item = {'season_number': season_number, 'episode_number': episode_number}

            if (season_number, episode_number) in user_ratings_map:
                item['rating'] = user_ratings_map[(season_number, episode_number)]
            result.append(item)

        return JsonResponse({'episodes': result})
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=400)


@csrf_exempt
@protected_bot_api
@require_http_methods(['GET'])
def bot_get_show_ratings_details(request, show_id):
    try:
        user = None
        if telegram_id := request.GET.get('telegram_id'):
            try:
                user = ViewUser.objects.get(telegram_id=telegram_id)
            except ViewUser.DoesNotExist:
                pass

        ratings = (
            UserRating.objects.filter(show_id=show_id)
            .select_related('user')
            .order_by('user__name', 'season_number', 'episode_number')
        )

        if not ratings.exists():
            return JsonResponse({'ratings': []})

        grouped_data = {}

        for r in ratings:
            uid = r.user.id
            if uid not in grouped_data:
                fmt = format_user_for_rating(r.user, user)
                grouped_data[uid] = {
                    'user': fmt['user'],
                    'show_rating': None,
                    'episodes': [],
                    'is_anonymous': fmt['is_anonymous'],
                }

            if r.season_number is None and r.episode_number is None:
                grouped_data[uid]['show_rating'] = r.rating
            else:
                grouped_data[uid]['episodes'].append(
                    {
                        'season': r.season_number,
                        'episode': r.episode_number,
                        'rating': r.rating,
                    }
                )

        result = list(grouped_data.values())
        result.sort(key=lambda x: (x['is_anonymous'], x['user']))
        return JsonResponse({'ratings': result})

    except Exception as e:
        return JsonResponse({'error': str(e)}, status=400)


@csrf_exempt
@protected_bot_api
@require_http_methods(['POST'])
def bot_log_message(request):
    try:
        data = json.loads(request.body)
        # Сохраняем весь пришедший JSON (включая direction, chat_id, message_id) в поле raw_data
        TelegramLog.objects.create(raw_data=data)
        return JsonResponse({'status': 'ok'})
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=400)


@csrf_exempt
@protected_bot_api
@require_http_methods(['POST'])
def bot_create_log_entry(request):
    try:
        data = json.loads(request.body)
        level = data.get('level', 'INFO')
        module = data.get('module', 'bot')
        message = data.get('message', '')

        traceback_str = data.get('traceback', None)
        notify = bool(data.get('notify'))

        if not module.startswith('bot.'):
            module = f'bot.{module}'

        LogEntry.objects.create(
            level=level[:10],
            module=module[:100],
            message=message,
            traceback=traceback_str,
            created_at=timezone.now(),
            updated_at=timezone.now(),
        )

        if level in ('ERROR', 'CRITICAL') or notify:
            TelegramSender().send_dev_log(level, module, message, traceback_str)

        return JsonResponse({'status': 'ok'})
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=400)


@csrf_exempt
@protected_bot_api
@require_http_methods(['GET'])
def bot_get_user_groups(request):
    telegram_id = request.GET.get('telegram_id')
    try:
        user = ViewUser.objects.get(telegram_id=telegram_id)
        groups = user.groups.all()
        results = [{'id': g.id, 'name': g.name} for g in groups]
        return JsonResponse({'groups': results})
    except ViewUser.DoesNotExist:
        return JsonResponse({'groups': []})
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=400)


@csrf_exempt
@protected_bot_api
@require_http_methods(['POST'])
def bot_assign_group_view(request):
    try:
        data = json.loads(request.body)
        telegram_id = data.get('telegram_id')
        view_id = data.get('view_id')
        group_id = data.get('group_id')

        # Проверяем права пользователя (должен быть в группе)
        user = ViewUser.objects.get(telegram_id=telegram_id)
        group = ViewUserGroup.objects.get(id=group_id)

        group_user_ids = set(group.users.values_list('id', flat=True))
        if user.id not in group_user_ids:
            return JsonResponse({'status': 'error', 'error': 'User not in group'}, status=403)

        view_history = ViewHistory.objects.get(id=view_id)

        existing_user_ids = set(
            view_history.users.filter(id__in=group_user_ids).values_list('id', flat=True)
        )
        ids_to_add = group_user_ids - existing_user_ids
        if ids_to_add:
            view_history.users.add(*ids_to_add)
        added_count = len(ids_to_add)

        if added_count > 0:
            TelegramSender().update_history_message(view_history)

        return JsonResponse({'status': 'ok', 'added_count': added_count, 'group_name': group.name})

    except (ViewUser.DoesNotExist, ViewUserGroup.DoesNotExist, ViewHistory.DoesNotExist):
        return JsonResponse({'error': 'Not found'}, status=404)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=400)


@csrf_exempt
@protected_bot_api
@require_http_methods(['POST'])
def bot_unassign_group_view(request):
    try:
        data = json.loads(request.body)
        telegram_id = data.get('telegram_id')
        view_id = data.get('view_id')
        group_id = data.get('group_id')

        user = ViewUser.objects.get(telegram_id=telegram_id)
        group = ViewUserGroup.objects.get(id=group_id)
        if not group.users.filter(id=user.id).exists():
            return JsonResponse({'status': 'error', 'error': 'User not in group'}, status=403)

        view_history = ViewHistory.objects.get(id=view_id)
        group_user_ids = set(group.users.values_list('id', flat=True))
        assigned_user_ids = set(
            view_history.users.filter(id__in=group_user_ids).values_list('id', flat=True)
        )
        before_user_ids = list(view_history.users.values_list('telegram_id', flat=True))
        if assigned_user_ids:
            view_history.users.remove(*assigned_user_ids)
            TelegramSender().update_history_message(view_history)

        remaining_user_ids = list(view_history.users.values_list('telegram_id', flat=True))
        removed_telegram_ids = list(
            ViewUser.objects.filter(id__in=assigned_user_ids).values_list('telegram_id', flat=True)
        )
        logger.info(
            'View group assignment action=remove telegram_id=%s view_id=%s group_id=%s '
            'group_user_ids=%s before_user_ids=%s removed_telegram_ids=%s '
            'remaining_user_ids=%s',
            telegram_id,
            view_id,
            group_id,
            sorted(group_user_ids),
            before_user_ids,
            removed_telegram_ids,
            remaining_user_ids,
        )

        return JsonResponse(
            {
                'status': 'ok',
                'removed_count': len(assigned_user_ids),
                'group_name': group.name,
                'remaining_user_ids': remaining_user_ids,
            }
        )
    except (ViewUser.DoesNotExist, ViewUserGroup.DoesNotExist, ViewHistory.DoesNotExist):
        return JsonResponse({'error': 'Not found'}, status=404)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=400)


def webapp_index(request, preview_user=None):
    view_user = preview_user or get_webapp_user(request)
    user_role = view_user.role if view_user else UserRole.GUEST.value
    context = {
        'is_debug': settings.ENVIRONMENT == 'DEV',
        'user_role': user_role,
    }
    return render(request, 'webapp/stats.html', context)


def webapp_preview_telegram_id(request):
    """Return the impersonated user id for an authenticated staff preview only."""
    raw_id = request.headers.get('X-WebApp-Preview-Telegram-ID', '')
    if not raw_id or not request.user.is_active or not request.user.is_staff:
        return None
    try:
        return int(raw_id)
    except (TypeError, ValueError):
        return None


@staff_member_required
def webapp_preview(request, telegram_id):
    """Render an administrator shell with the selected user's saved viewport."""
    user = get_object_or_404(ViewUser, telegram_id=telegram_id)
    viewport = None
    if user.screen_width and user.screen_height:
        viewport = {'width': user.screen_width, 'height': user.screen_height}
    return render(request, 'webapp/user_preview.html', {'user': user, 'viewport': viewport})


@staff_member_required
@xframe_options_sameorigin
def webapp_preview_app(request, telegram_id):
    """Serve the WebApp inside an authenticated staff preview iframe."""
    user = get_object_or_404(ViewUser, telegram_id=telegram_id)
    return webapp_index(request, preview_user=user)


def get_webapp_user(request) -> ViewUser | None:
    preview_telegram_id = webapp_preview_telegram_id(request)
    if preview_telegram_id is not None:
        return ViewUser.objects.filter(telegram_id=preview_telegram_id).first()

    init_data = None
    if request.method == 'POST':
        try:
            body = json.loads(request.body)
            init_data = body.get('init_data')
        except Exception:
            pass
    if not init_data:
        init_data = request.GET.get('init_data')

    auth_header = request.headers.get('Authorization')
    if auth_header and auth_header.startswith('Bearer '):
        token = auth_header.split(' ')[1]
        if token and token != 'null' and token != 'undefined':
            init_data = token

    if init_data:
        tg_user = validate_telegram_init_data(init_data)
        if tg_user:
            user, _ = ViewUser.objects.get_or_create(
                telegram_id=tg_user.get('id'),
                defaults={
                    'username': tg_user.get('username'),
                    'name': tg_user.get('first_name', ''),
                    'language': tg_user.get('language_code', 'ru'),
                    'role': UserRole.GUEST,
                },
            )
            return user

    if settings.DEBUG:
        mock_user = ViewUser.objects.filter(role=UserRole.ADMIN).first()
        if not mock_user:
            mock_user = ViewUser.objects.create(
                telegram_id=999999,
                username='dev_admin',
                name='Dev Admin',
                role=UserRole.ADMIN,
            )
        return mock_user

    return None


@csrf_exempt
@require_http_methods(['POST'])
def webapp_analytics(request):
    """Persist bounded WebApp telemetry without recording user-entered text."""
    if len(request.body) > 65536:
        return JsonResponse({'error': 'Analytics batch too large'}, status=413)
    try:
        payload = json.loads(request.body)
        session_id = uuid.UUID(str(payload.get('session_id', '')))
        events = payload.get('events')
    except (ValueError, TypeError, json.JSONDecodeError):
        return JsonResponse({'error': 'Invalid analytics payload'}, status=400)
    if not isinstance(events, list) or not 1 <= len(events) <= 50:
        return JsonResponse({'error': 'Invalid event batch'}, status=400)

    user = get_webapp_user(request)
    if user is None:
        return JsonResponse({'error': 'Valid WebApp identity required'}, status=401)
    allowed_types = {'app_open', 'screen_view', 'click', 'api_request', 'ui_open', 'ui_close', 'session_end'}
    allowed_metadata = {'duration_ms', 'method', 'status', 'ok', 'endpoint'}
    rows = []
    for event in events:
        if not isinstance(event, dict) or event.get('type') not in allowed_types:
            continue
        metadata = event.get('metadata')
        if not isinstance(metadata, dict):
            metadata = {}
        metadata = {key: value for key, value in metadata.items() if key in allowed_metadata}
        for key, value in list(metadata.items()):
            if key == 'endpoint':
                metadata[key] = str(value)[:160]
            elif key == 'method':
                metadata[key] = str(value)[:8]
            elif key in {'duration_ms', 'status'}:
                try:
                    metadata[key] = max(0, min(int(value), 600000))
                except (TypeError, ValueError):
                    metadata.pop(key)
            elif key == 'ok':
                metadata[key] = bool(value)
        try:
            duration_ms = event.get('duration_ms')
            duration_ms = None if duration_ms is None else max(0, min(int(duration_ms), 600000))
        except (TypeError, ValueError):
            duration_ms = None
        rows.append(WebAppAnalyticsEvent(
            user=user,
            session_id=session_id,
            event_type=event['type'],
            route=str(event.get('route', ''))[:255],
            target=str(event.get('target', ''))[:100],
            duration_ms=duration_ms,
            metadata=metadata,
        ))
    if rows:
        WebAppAnalyticsEvent.objects.bulk_create(rows)
        record_webapp_user(user)
    return JsonResponse({'stored': len(rows)})


@csrf_exempt
@require_http_methods(['POST'])
def webapp_save_theme(request):
    user = get_webapp_user(request)
    if not user:
        return JsonResponse({'error': 'Unauthorized'}, status=403)
    try:
        theme = json.loads(request.body).get('theme')
    except (ValueError, TypeError):
        return JsonResponse({'error': 'Invalid request'}, status=400)
    if theme not in ('dark', 'light'):
        return JsonResponse({'error': 'Invalid theme'}, status=400)
    ViewUser.objects.filter(pk=user.pk).exclude(webapp_theme=theme).update(webapp_theme=theme)
    return JsonResponse({'theme': theme})


@csrf_exempt
@require_http_methods(['POST'])
def webapp_get_detailed_stats(request):
    try:
        view_user = get_webapp_user(request)
        if not view_user:
            return JsonResponse({'error': 'Unauthorized'}, status=403)

        body = json.loads(request.body)
        period_value = body.get('period_value') or body.get('year')

        if period_value in (0, '0', 'all', None):
            year = None
        else:
            year = str(period_value).split('-')[0]

        view_user.update_personal_details(
            username=view_user.username,
            name=view_user.name,
            language=view_user.language,
            photo_url=view_user.photo_url,
            screen_width=body.get('screen_width'),
            screen_height=body.get('screen_height'),
        )

        include_group = body.get('include_group', True)
        allow_pending = body.get('allow_background_build', False)
        stats = generate_user_stats(view_user, year=year, allow_pending=allow_pending)
        if stats.get('pending'):
            return JsonResponse({'pending': True}, status=202)

        # Group history is large and is only needed after the user switches to
        # the group tab. Keep the cheap capability flag in the small personal
        # response and avoid serialising/recomputing the group payload on the
        # common personal-stats path.
        has_group = stats.setdefault('meta', {}).get('has_group')
        if has_group is None:
            has_group = ViewUserGroup.objects.filter(users=view_user).exists()
        if include_group and has_group:
            group_stats = generate_group_stats(
                view_user, year=year, allow_pending=allow_pending
            )
            if group_stats and group_stats.get('pending'):
                return JsonResponse({'pending': True}, status=202)
            if group_stats:
                stats['group'] = group_stats
            stats['meta']['has_group'] = bool(group_stats)
        else:
            stats['meta']['has_group'] = bool(has_group)

        return JsonResponse(stats)

    except Exception as e:
        logger.error(f'WebApp Stats Error: {e}', exc_info=True)
        return JsonResponse({'error': 'Server error'}, status=500)


@csrf_exempt
@require_http_methods(['POST'])
def webapp_get_stats_periods(request):
    try:
        user = get_webapp_user(request)
        if not user:
            return JsonResponse({'error': 'Unauthorized'}, status=403)
        body = json.loads(request.body)
        periods = body.get('periods') or []
        if not isinstance(periods, list) or len(periods) > 50:
            return JsonResponse({'error': 'Invalid periods'}, status=400)

        result, pending = load_user_stats_aggregate_periods(user, periods)
        if pending:
            return JsonResponse(
                {'pending': True, 'pending_periods': pending, 'periods': result},
                status=202,
            )
        return JsonResponse({'periods': result})
    except Exception as e:
        logger.error('WebApp Stats Periods Error: %s', e, exc_info=True)
        return JsonResponse({'error': 'Server error'}, status=500)


@csrf_exempt
@require_http_methods(['POST'])
def webapp_bake_stats(request):
    try:
        view_user = get_webapp_user(request)
        if not view_user:
            return JsonResponse({'error': 'Unauthorized'}, status=403)

        body = json.loads(request.body)
        config = body.get('config', {})
        years = config.get('years', [])
        anon_user = config.get('anon_user', False)
        include_group = config.get('include_group', True)
        anon_group = config.get('anon_group', False)

        if not years:
            years = ['all']

        baked_data = {}
        for yr in years:
            year_val = None if yr == 'all' else yr
            stat = generate_user_stats(view_user, year=year_val)
            stat = json.loads(json.dumps(stat))

            user_info_map = {}
            group_exists = False

            if include_group:
                group_stats = generate_group_stats(view_user, year=year_val)
                if group_stats:
                    group_exists = True
                    group_stats = json.loads(json.dumps(group_stats))

                    if anon_group:
                        group_stats['group_name'] = 'Группа'

                    for idx, member in enumerate(group_stats['members'], 1):
                        mid = member.get('id')
                        is_me = mid == view_user.id

                        should_hide = False
                        if is_me and anon_user:
                            should_hide = True
                        elif not is_me and anon_group:
                            should_hide = True

                        display_name = f'Участник {idx}' if should_hide else member['name']
                        display_photo = None if should_hide else member.get('photo_url')

                        user_info_map[mid] = {
                            'id': idx,
                            'name': display_name,
                            'photo': display_photo,
                        }
                        member['id'] = idx
                        member['name'] = display_name
                        member['photo_url'] = display_photo

                    stat['group'] = group_stats

            if view_user.id not in user_info_map:
                if anon_user:
                    name = 'Аноним'
                    uid = 1 if group_exists else 0
                else:
                    name = view_user.name or view_user.username
                    uid = 1 if group_exists else 0

                user_info_map[view_user.id] = {
                    'id': uid,
                    'name': name,
                    'photo': None if anon_user else view_user.photo_url,
                }

            history_pools = [stat]
            if 'group' in stat:
                history_pools.append(stat['group'])

            for pool in history_pools:
                for h_type in ['history_movies', 'history_episodes']:
                    if h_type not in pool:
                        continue
                    for item in pool[h_type]:
                        mapped_users = []
                        for uid in item.get('user_ids', []):
                            info = user_info_map.get(uid)
                            if info:
                                mapped_users.append(info)
                            elif include_group:
                                mapped_users.append({'id': 0, 'name': 'Участник', 'photo': None})
                        mapped_users.sort(key=lambda x: x['id'])
                        item['user_ids'] = [u['id'] for u in mapped_users]
                        item['user_names'] = [u['name'] for u in mapped_users]
                        item['user_photos'] = [u['photo'] for u in mapped_users]

            if anon_user:
                stat['meta']['name'] = 'Аноним'
                stat['meta']['is_anonymous'] = True
                stat['meta']['photo_url'] = None
                stat['meta']['id'] = 1 if group_exists else 0
                stat['meta']['username'] = None
            else:
                stat['meta']['is_anonymous'] = False
                stat['meta']['id'] = user_info_map[view_user.id]['id']
                if view_user.photo_url:
                    stat['meta']['photo_url'] = view_user.photo_url

            baked_data[str(yr)] = stat

        final_payload = {
            'metadata': {'years': years, 'user_id': view_user.id, 'anon_user': anon_user},
            'data': baked_data,
        }
        content_hash = hashlib.sha256(
            json.dumps(final_payload, sort_keys=True).encode()
        ).hexdigest()
        stat_id = content_hash[:16]
        SharedStat.objects.get_or_create(id=stat_id, defaults={'data': final_payload})
        return JsonResponse({'id': stat_id})

    except Exception as e:
        logger.error(f'WebApp Bake Stats Error: {e}', exc_info=True)
        return JsonResponse({'error': 'Server error'}, status=500)


@csrf_exempt
@require_http_methods(['GET'])
def webapp_get_shared_stats(request, stat_id):
    try:
        shared_stat = SharedStat.objects.get(id=stat_id)
        return JsonResponse(shared_stat.data)
    except SharedStat.DoesNotExist:
        return JsonResponse({'error': 'Not found'}, status=404)
    except Exception as e:
        logging.error(f'WebApp Shared Stats Error: {e}', exc_info=True)
        return JsonResponse({'error': 'Server error'}, status=500)


@csrf_exempt
@require_http_methods(['POST', 'GET'])
def webapp_get_show_ratings_paginated(request, show_id):
    try:
        view_user = get_webapp_user(request)

        offset = 0
        limit = 20
        shared_id = None

        if request.method == 'POST':
            try:
                body = json.loads(request.body)
                offset = int(body.get('offset', 0))
                limit = int(body.get('limit', 20))
                shared_id = body.get('shared_id')
            except Exception:
                pass
        else:
            offset = int(request.GET.get('offset', 0))
            limit = int(request.GET.get('limit', 20))
            shared_id = request.GET.get('shared_id')

        override_public_user_id = None
        if shared_id:
            try:
                shared_stat = SharedStat.objects.get(id=shared_id)
                meta = shared_stat.data.get('metadata', {})
                user_id = meta.get('user_id')
                is_anon_in_share = meta.get('anon_user', True)
                if user_id and not is_anon_in_share:
                    override_public_user_id = user_id
            except Exception:
                pass

        target_user = view_user
        if not target_user:
            return JsonResponse({'error': 'Unauthorized'}, status=403)

        try:
            show = Show.objects.get(id=show_id)
        except Show.DoesNotExist:
            return JsonResponse({'error': 'Show not found'}, status=404)

        users_query = (
            UserRating.objects.filter(show=show)
            .values('user_id', 'user__is_anonymous')
            .annotate(last_update=Max('updated_at'))
            .order_by('user__is_anonymous', '-last_update')
        )
        total_count = users_query.count()
        sliced_users = users_query[offset : offset + limit]
        user_ids = [u['user_id'] for u in sliced_users]

        ratings_qs = UserRating.objects.filter(show=show, user_id__in=user_ids).select_related(
            'user'
        )

        grouped_ratings = {}
        for r in ratings_qs:
            uid = r.user.id
            if uid not in grouped_ratings:
                fmt = format_user_for_rating(r.user, target_user, override_public_user_id)
                grouped_ratings[uid] = {
                    'user': fmt['user'],
                    'user_name': fmt['user_name'],
                    'user_username': fmt['user_username'],
                    'show_rating': None,
                    'episodes': [],
                }
            if r.season_number is None and r.episode_number is None:
                grouped_ratings[uid]['show_rating'] = r.rating
            else:
                grouped_ratings[uid]['episodes'].append(
                    {
                        'season': r.season_number,
                        'episode': r.episode_number,
                        'rating': r.rating,
                    }
                )

        for uid in grouped_ratings:
            grouped_ratings[uid]['episodes'].sort(
                key=lambda x: (x['season'] or 0, x['episode'] or 0)
            )

        ordered_ratings = []
        for uid in user_ids:
            if uid in grouped_ratings:
                ordered_ratings.append(grouped_ratings[uid])

        has_more = (offset + limit) < total_count

        return JsonResponse(
            {'ratings': ordered_ratings, 'has_more': has_more, 'total_count': total_count}
        )
    except Exception as e:
        logger.error(f'Error in webapp_get_show_ratings_paginated: {e}', exc_info=True)
        return JsonResponse({'error': str(e)}, status=500)


@csrf_exempt
@require_http_methods(['POST', 'GET'])
def webapp_get_show_full(request, show_id):
    try:
        show = (
            Show.objects.select_related('ext_rating')
            .prefetch_related(
                'countries',
                'genres',
                'posters',
                'showcrew_set__person__master_person',
            )
            .get(id=show_id)
        )

        view_user = get_webapp_user(request)

        shared_id = request.GET.get('shared_id')
        if not shared_id and request.method == 'POST':
            try:
                body = json.loads(request.body)
                shared_id = body.get('shared_id')
            except Exception:
                pass

        override_public_user_id = None
        if shared_id:
            try:
                shared_stat = SharedStat.objects.get(id=shared_id)
                meta = shared_stat.data.get('metadata', {})
                user_id = meta.get('user_id')
                is_anon_in_share = meta.get('anon_user', True)
                if user_id and not is_anon_in_share:
                    override_public_user_id = user_id
            except Exception:
                pass

        target_user = view_user

        internal_rating, user_ratings = show.get_internal_rating_data(
            current_user=target_user, override_public_user_id=override_public_user_id
        )

        duration_qs = ShowDuration.objects.filter(show=show).aggregate(
            total=Sum('duration_seconds')
        )
        total_duration = duration_qs['total'] or 0

        personal_rating = None
        personal_episodes_count = 0

        visible_ids = set()
        is_guest = True
        has_any_muted = False
        if target_user:
            is_guest = target_user.role == UserRole.GUEST
            visible_ids.add(target_user.id)
            if not is_guest:
                mate_ids = ViewUser.objects.filter(groups__users=target_user).values_list(
                    'id', flat=True
                )
                visible_ids.update(mate_ids)

            rating_obj = UserRating.objects.filter(
                user=target_user, show=show, season_number__isnull=True
            ).first()
            if rating_obj:
                personal_rating = rating_obj.rating

            personal_episodes_count = UserRating.objects.filter(
                user=target_user, show=show, season_number__isnull=False
            ).count()

            has_any_muted = MutedShowNotification.objects.filter(
                user=target_user, is_active=True
            ).exists()

        if override_public_user_id:
            visible_ids.add(override_public_user_id)

        is_muted = False
        if target_user:
            is_muted = MutedShowNotification.objects.filter(
                user=target_user, show=show, is_active=True
            ).exists()

        last_view = None
        user_show_history = []
        if target_user:
            history_qs = (
                ViewHistory.objects.filter(show=show)
                .prefetch_related('users')
                .order_by(F('view_date').desc(nulls_last=True), '-id')
            )

            for h in history_qs:
                allowed_users = [u for u in h.users.all() if u.id in visible_ids]
                if not allowed_users:
                    continue

                item = {
                    'id': h.id,
                    'show_id': show.id,
                    'show__title': show.title,
                    'show__original_title': show.original_title,
                    'show__year': show.year,
                    'view_date': format_precision_date(h.view_date, h.date_precision),
                    'season_number': h.season_number,
                    'episode_number': h.episode_number,
                    'poster_url': build_poster_url(show.kinopub_id, show.tmdb_poster_path),
                    'user_names': [
                        u.name or u.username or str(u.telegram_id) for u in allowed_users
                    ],
                    'user_photos': [] if is_guest else [u.photo_url for u in allowed_users],
                    'user_ids': [u.id for u in allowed_users],
                }
                user_show_history.append(item)

            if user_show_history:
                my_last = next(
                    (x for x in user_show_history if target_user.id in x['user_ids']), None
                )
                if my_last:
                    se_suffix = (
                        f' ({format_se(my_last["season_number"], my_last["episode_number"])})'
                        if my_last['season_number'] > 0
                        else ''
                    )
                    last_view = {'display': f'{my_last["view_date"]}{se_suffix}'}

        crew_grouped = defaultdict(list)
        seen_canonical_by_prof = defaultdict(set)
        from app.services.person_episode_participation import show_episode_participation

        episode_counts = show_episode_participation(show.id) if show.type in SERIES_TYPES else {}

        for crew_member in show.showcrew_set.all():
            person = crew_member.person.canonical
            norm_ru = crew_member.normalized_profession
            if not norm_ru or norm_ru == '-':
                norm_ru = 'Другое'

            if person.id in seen_canonical_by_prof[norm_ru]:
                continue
            seen_canonical_by_prof[norm_ru].add(person.id)

            crew_grouped[norm_ru].append(
                {
                    'id': person.id,
                    'name': person.name,
                    'photo_url': person.photo_url,
                    'fallback_photo_url': person.kp_photo_url if person.tmdb_photo_url else None,
                    'confirmed_episode_count': episode_counts.get((norm_ru, person.id)),
                }
            )

        extra_people = Person.objects.in_bulk({pid for _, pid in episode_counts})
        for (role, pid), count in episode_counts.items():
            if pid in seen_canonical_by_prof[role] or pid not in extra_people:
                continue
            person = extra_people[pid]
            seen_canonical_by_prof[role].add(pid)
            crew_grouped[role].append({
                'id': pid, 'name': person.name, 'photo_url': person.photo_url,
                'fallback_photo_url': person.kp_photo_url if person.tmdb_photo_url else None,
                'confirmed_episode_count': count,
            })

        preferred_order = [
            'Актёр',
            'Актёр дубляжа',
            'Режиссёр',
            'Сценарист',
            'Продюссер',
            'Оператор',
            'Композитор',
            'Художник',
            'Монтажёр',
        ]

        ordered_crew = []
        for prof in preferred_order:
            if prof in crew_grouped and crew_grouped[prof]:
                persons = crew_grouped[prof]
                label = PROFESSIONS_PLURAL_MAP_RU.get(prof, prof) if len(persons) > 1 else prof
                ordered_crew.append({'profession': label, 'persons': persons})

        for prof, persons in crew_grouped.items():
            if prof not in preferred_order:
                label = PROFESSIONS_PLURAL_MAP_RU.get(prof, prof) if len(persons) > 1 else prof
                ordered_crew.append({'profession': label, 'persons': persons})

        genre_map = {}
        for g in show.genres.all():
            norm_name = RAW_TO_NORMALIZED_GENRE.get(g.name, g.name)
            if norm_name not in genre_map:
                genre_map[norm_name] = g.id

        genres_list = [{'id': gid, 'name': name} for name, gid in sorted(genre_map.items())]

        # Resolve normalized country aliases in one query.  The previous
        # implementation queried Country once for every aliased country in
        # the show details response.
        normalized_country_names = {
            RAW_TO_NORMALIZED_COUNTRY.get(c.name, c.name)
            for c in show.countries.all()
            if RAW_TO_NORMALIZED_COUNTRY.get(c.name, c.name) != c.name
        }
        normalized_countries = {
            country.name: country
            for country in Country.objects.filter(name__in=normalized_country_names)
        }

        countries_data = []
        seen_names = set()
        for c in show.countries.all():
            norm_name = RAW_TO_NORMALIZED_COUNTRY.get(c.name, c.name)
            if norm_name in seen_names:
                continue
            seen_names.add(norm_name)
            if norm_name != c.name:
                target = normalized_countries.get(norm_name)
                if target:
                    countries_data.append(
                        {'id': target.id, 'name': target.name, 'emoji': target.emoji_flag}
                    )
                    continue
                else:
                    countries_data.append({'id': c.id, 'name': norm_name, 'emoji': None})
                    continue
            countries_data.append({'id': c.id, 'name': c.name, 'emoji': c.emoji_flag})

        ext_rating_data = None
        try:
            if hasattr(show, 'ext_rating') and show.ext_rating:
                ext_rating_data = {
                    'kp': show.ext_rating.kp,
                    'imdb': show.imdb_rating,
                    'tmdb': show.ext_rating.tmdb,
                    'film_critics': show.ext_rating.film_critics,
                    'russian_film_critics': show.ext_rating.russian_film_critics,
                    'await_rating': show.ext_rating.await_rating,
                    'updated_at': show.ext_rating.updated_at.strftime('%Y-%m-%d %H:%M:%S')
                    if show.ext_rating.updated_at
                    else None,
                }
        except Exception:
            pass

        recent_users_query = (
            UserRating.objects.filter(show=show)
            .values('user_id', 'user__role', 'user__is_anonymous')
            .annotate(last_update=Max('updated_at'))
            .annotate(
                role_priority=Case(
                    When(user__role=UserRole.ADMIN, then=Value(1)),
                    When(user__role=UserRole.VIEWER, then=Value(2)),
                    When(user__role=UserRole.GUEST, then=Value(3)),
                    default=Value(4),
                    output_field=IntegerField(),
                )
            )
            .order_by('user__is_anonymous', 'role_priority', '-last_update')[:1]
        )
        recent_user_ids = [u['user_id'] for u in recent_users_query]

        ratings_qs = UserRating.objects.filter(
            show=show, user_id__in=recent_user_ids
        ).select_related('user')
        total_ratings_count = UserRating.objects.filter(show=show).count()
        total_voters_count = (
            UserRating.objects.filter(show=show).values('user_id').distinct().count()
        )

        grouped_ratings = {}
        for r in ratings_qs:
            uid = r.user.id
            if uid not in grouped_ratings:
                fmt = format_user_for_rating(r.user, target_user, override_public_user_id)
                grouped_ratings[uid] = {
                    'user': fmt['user'],
                    'user_name': fmt['user_name'],
                    'user_username': fmt['user_username'],
                    'show_rating': None,
                    'episodes': [],
                }
            if r.season_number is None and r.episode_number is None:
                grouped_ratings[uid]['show_rating'] = r.rating
            else:
                grouped_ratings[uid]['episodes'].append(
                    {
                        'season': r.season_number,
                        'episode': r.episode_number,
                        'rating': r.rating,
                    }
                )

        for uid in grouped_ratings:
            grouped_ratings[uid]['episodes'].sort(key=lambda x: (x['season'], x['episode']))

        user_ratings_details = []
        for uid in recent_user_ids:
            if uid in grouped_ratings:
                user_ratings_details.append(grouped_ratings[uid])

        latest_imdb_sync_at = get_latest_imdb_sync_at()
        data = {
            'id': show.id,
            'title': show.title,
            'original_title': show.original_title,
            'type': _api_show_type(show.type),
            'is_3d': show.is_3d,
            'year': show.year,
            'status': show.status,
            'plot': show.plot,
            'poster_large': build_poster_url(show.kinopub_id, show.tmdb_poster_path, 'big'),
            'poster_medium': build_poster_url(show.kinopub_id, show.tmdb_poster_path, 'medium'),
            'poster_options': build_show_poster_options(show, 'big'),
            'kinopoisk_rating': show.kinopoisk_rating,
            'kinopoisk_votes': show.kinopoisk_votes,
            'kinopoisk_url': show.kinopoisk_url,
            'imdb_rating': show.imdb_rating,
            'imdb_votes': show.imdb_votes,
            'imdb_url': show.imdb_url,
            'poiskkino_updated_at': show.poiskkino_updated_at.strftime('%Y-%m-%d %H:%M:%S')
            if show.poiskkino_updated_at
            else None,
            'imdb_rating_updated_at': latest_imdb_sync_at.strftime('%Y-%m-%d %H:%M:%S')
            if latest_imdb_sync_at
            else None,
            'imdb_rating_changed_at': show.imdb_rating_updated_at.strftime('%Y-%m-%d %H:%M:%S')
            if show.imdb_rating_updated_at
            else None,
            'internal_rating': internal_rating,
            'user_ratings': user_ratings,
            'total_duration': total_duration,
            'user_ratings_details': user_ratings_details,
            'total_ratings_count': total_ratings_count,
            'total_voters_count': total_voters_count,
            'personal_rating': personal_rating,
            'personal_episodes_count': personal_episodes_count,
            'last_view': last_view,
            'view_history': user_show_history,
            'countries': countries_data,
            'genres': genres_list,
            'crew': ordered_crew,
            'ext_rating': ext_rating_data,
            'is_muted': is_muted,
            'has_any_muted': has_any_muted,
            'updated_at': show.updated_at.strftime('%Y-%m-%d %H:%M:%S')
            if show.updated_at
            else None,
        }
        return JsonResponse(data)
    except Show.DoesNotExist:
        return JsonResponse({'error': 'Show not found'}, status=404)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)


@csrf_exempt
@require_http_methods(['POST', 'GET'])
def webapp_get_collection(request, collection_type, item_id):
    try:
        offset = 0
        limit = 50
        if request.method == 'POST':
            try:
                body = json.loads(request.body)
                offset = int(body.get('offset', 0))
                limit = int(body.get('limit', 50))
            except Exception:
                pass
        else:
            offset = int(request.GET.get('offset', 0))
            limit = int(request.GET.get('limit', 50))

        shows = Show.objects.all()
        title = 'Коллекция'
        person_info = None

        if collection_type == 'person':
            base_person = Person.objects.get(id=int(item_id))
            if hasattr(base_person, 'series_identity'):
                base_person = base_person.series_identity.local_person
            person = base_person.canonical

            target_ids = [person.id] + list(person.aliases.values_list('id', flat=True))
            from app.models import SeriesPersonIdentity

            target_ids += list(SeriesPersonIdentity.objects.filter(
                local_person_id__in=target_ids
            ).values_list('tmdb_person_id', flat=True))
            shows = shows.filter(
                Q(showcrew__person__id__in=target_ids) | Q(seriesparticipation__person_id__in=target_ids)
            )
            title = person.name

            crew_qs = ShowCrew.objects.filter(person_id__in=target_ids)
            norm_profs = sorted(
                list(
                    {
                        sc.normalized_profession
                        for sc in crew_qs
                        if sc.normalized_profession and sc.normalized_profession != '-'
                    }
                )
            )

            person_info = {
                'photo_url': person.photo_url,
                'fallback_photo_url': person.kp_photo_url if person.tmdb_photo_url else None,
                'professions': norm_profs,
            }
        elif collection_type == 'genre':
            genre = Genre.objects.get(id=int(item_id))
            norm_name = RAW_TO_NORMALIZED_GENRE.get(genre.name, genre.name)
            search_list = GENRES_MAPPING.get(norm_name, [genre.name])
            shows = shows.filter(genres__name__in=search_list)
            title = f'Жанр: {norm_name}'
        elif collection_type == 'country':
            country = Country.objects.get(id=int(item_id))
            shows = shows.filter(countries=country)
            title = country.name
            if country.emoji_flag:
                title = f'{country.emoji_flag} {title}'
        elif collection_type == 'show_type':
            normalized_type = _api_show_type(item_id)
            stored_type_values = {item_id, normalized_type}
            stored_type_values.update(
                source_type.value
                for source_type, canonical_type in SHOW_TYPE_MAPPING.items()
                if canonical_type == normalized_type
            )
            shows = shows.filter(type__in=stored_type_values)
            title = f'Тип: {SHOW_TYPE_DISPLAY_RU.get(normalized_type, normalized_type)}'
        elif collection_type == 'year':
            shows = shows.filter(year=int(item_id))
            title = f'Год: {item_id}'
        elif collection_type == 'status':
            shows = shows.filter(status=item_id)
            title = f'Статус: {SHOW_STATUS_DISPLAY_RU.get(item_id, item_id)}'
        else:
            return JsonResponse({'error': 'Invalid collection type'}, status=400)

        shows = shows.order_by('-year', '-id').distinct()

        sliced_shows = list(shows[offset : offset + limit + 1])
        has_more = len(sliced_shows) > limit
        shows_to_return = sliced_shows[:limit]

        view_user = get_webapp_user(request)
        user_ratings = _get_user_ratings_for_shows(view_user, [s.id for s in shows_to_return])
        participation = {}
        if collection_type == 'person':
            from app.services.person_episode_participation import person_episode_participation

            participation = person_episode_participation(target_ids, [s.id for s in shows_to_return])
            person_info['episode_counts_by_role'] = participation['by_role']

        results = []
        for show in shows_to_return:
            results.append(
                {
                    'id': show.id,
                    'title': show.title,
                    'original_title': show.original_title,
                    'year': show.year,
                    'type': _api_show_type(show.type),
                    'poster_url': build_poster_url(
                        show.kinopub_id, show.tmdb_poster_path, 'medium'
                    ),
                    'user_rating': user_ratings.get(show.id),
                    **({'episode_counts_by_role': participation['by_show'].get(show.id, {}),
                        'is_series': show.type in SERIES_TYPES}
                       if collection_type == 'person' else {}),
                }
            )

        return JsonResponse(
            {'title': title, 'items': results, 'person_info': person_info, 'has_more': has_more}
        )
    except (Person.DoesNotExist, Genre.DoesNotExist, Country.DoesNotExist, ValueError):
        return JsonResponse({'error': 'Item not found'}, status=404)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)


@csrf_exempt
@require_http_methods(['POST'])
def webapp_search(request):
    try:
        view_user = get_webapp_user(request)
        if not view_user:
            return JsonResponse({'error': 'Unauthorized'}, status=403)

        body = json.loads(request.body)
        query = body.get('query', '').strip()
        offset = int(body.get('offset', 0))
        limit = int(body.get('limit', 30))

        if len(query) < 2:
            return JsonResponse({'shows': [], 'persons': []})

        search_filter = Q(title__icontains=query) | Q(original_title__icontains=query)
        if normalized_imdb_id := normalize_imdb_id(query):
            search_filter |= Q(imdb_id=normalized_imdb_id)

        shows_qs = Show.objects.filter(search_filter).order_by('-year', '-id')

        shows = shows_qs[offset : offset + limit]
        user_ratings = _get_user_ratings_for_shows(view_user, [s.id for s in shows])

        persons = []
        if offset == 0:
            persons = (
                Person.objects.filter(Q(name__icontains=query) | Q(en_name__icontains=query))
                .select_related('master_person')
                .order_by('-updated_at')[:20]
            )

        show_results = []
        for s in shows:
            show_results.append(
                {
                    'id': s.id,
                    'title': s.title,
                    'original_title': s.original_title,
                    'year': s.year,
                    'type': _api_show_type(s.type),
                    'poster_url': build_poster_url(s.kinopub_id, s.tmdb_poster_path, 'medium'),
                    'user_rating': user_ratings.get(s.id),
                }
            )

        person_results = []
        seen_canonical_ids = set()
        for p in persons:
            canonical = p.canonical
            if canonical.id in seen_canonical_ids:
                continue
            seen_canonical_ids.add(canonical.id)
            person_results.append(
                {
                    'id': canonical.id,
                    'name': canonical.name,
                    'en_name': canonical.en_name,
                    'photo_url': canonical.photo_url,
                    'fallback_photo_url': canonical.kp_photo_url
                    if canonical.tmdb_photo_url
                    else None,
                }
            )
            if len(person_results) >= 10:
                break

        return JsonResponse(
            {
                'shows': show_results,
                'persons': person_results,
                'has_more': len(show_results) == limit,
            }
        )
    except Exception as e:
        logger.error(f'WebApp Search Error: {e}', exc_info=True)
        return JsonResponse({'error': 'Server error'}, status=500)


@csrf_exempt
@staff_member_required
@require_http_methods(['GET'])
def get_metric_details(request, key):
    if not request.user.is_staff:
        return JsonResponse({'is_authenticated': False, 'error': 'Forbidden'}, status=403)

    show_type = request.GET.get('type')
    try:
        offset = max(0, int(request.GET.get('offset', 0)))
        limit = min(100, max(1, int(request.GET.get('limit', 50))))
    except (TypeError, ValueError):
        return JsonResponse({'error': 'Invalid pagination parameters'}, status=400)

    group_url = request.GET.get('group_url')
    if key == 'duplicate_photo_urls' and group_url:
        try:
            after_id = request.GET.get('after_id')
            after_id = max(0, int(after_id)) if after_id not in (None, '') else None
        except (TypeError, ValueError):
            return JsonResponse({'error': 'Invalid group pagination parameters'}, status=400)
        group_page = get_duplicate_photo_url_group_members(
            show_type or 'KP',
            group_url,
            after_id=after_id,
            limit=min(limit, DUPLICATE_PHOTO_MEMBER_PAGE_SIZE),
        )
        if group_page is None:
            return JsonResponse({'error': 'Duplicate photo group not found'}, status=404)
        return JsonResponse(group_page)

    is_person_metric = any(
        x in key for x in ['person', 'avatar', 'professions', 'duplicate_photo', 'unused_persons']
    )
    is_country_metric = key in {'missing_country_meta', 'total_countries'}
    is_genre_metric = 'genre' in key and key != 'tmdb_no_genres'

    if is_person_metric:
        admin_base_url = reverse('admin:app_person_changelist')
    elif is_country_metric:
        admin_base_url = reverse('admin:app_country_changelist')
    elif is_genre_metric:
        admin_base_url = reverse('admin:app_genre_changelist')
    else:
        admin_base_url = reverse('admin:app_show_changelist')

    query_params = {}
    is_genre = False
    items, is_summary, is_country, is_person, target_task = [], False, False, False, 'details'
    has_more = False
    source_type = None

    inverse_map = {v: k for k, v in SHOW_TYPE_DISPLAY_RU.items()}
    db_show_type = inverse_map.get(show_type, show_type)

    person_page_cache_key = None
    if key in {
        'total_persons_by_show_type',
        'persons_avatar_stats',
        'professions_stats',
        'en_professions_stats',
        'unused_persons',
    }:
        person_page_cache_key = person_detail_cache_key(key, show_type or '', offset, limit)
        cached_payload = cache.get(person_page_cache_key)
        if cached_payload is not None:
            return JsonResponse(cached_payload)

    if key == 'missing_kp':
        items = get_missing_kp_list(db_show_type)
        query_params.update(
            {
                'type': db_show_type,
                'kinopoisk_url__isnull': 'False',
                'ext_rating__kp__isnull': 'True',
                'kinopoisk_rating_available': 'True',
            }
        )
        target_task = 'priority_sync'
    elif key == 'kp_unrated':
        items = get_kp_unrated_list(db_show_type)
        query_params.update(
            {
                'type': db_show_type,
                'kinopoisk_url__isnull': 'False',
                'ext_rating__kp__isnull': 'True',
                'kinopoisk_rating_available': 'False',
            }
        )
    elif key == 'missing_imdb':
        items = get_missing_imdb_list(db_show_type)
        query_params.update(
            {
                'type': db_show_type,
                'imdb_url__isnull': 'False',
                'imdb_rating__isnull': 'True',
                'imdb_rating_available': 'True',
            }
        )
        target_task = 'priority_sync'
    elif key == 'imdb_unrated':
        items = get_imdb_unrated_list(db_show_type)
        query_params.update(
            {
                'type': db_show_type,
                'imdb_url__isnull': 'False',
                'imdb_rating__isnull': 'True',
                'imdb_rating_available': 'False',
            }
        )
    elif key == 'missing_imdb_id':
        items = get_missing_imdb_id_list(db_show_type)
        query_params.update(
            {'type': db_show_type, 'kinopub_id__isnull': 'False', 'imdb_id__isnull': 'True'}
        )
    elif key == 'tmdb_only_shows':
        items = get_tmdb_only_shows_list(db_show_type)
        query_params.update(
            {'type': db_show_type, 'tmdb_id__isnull': 'False', 'kinopub_id__isnull': 'True'}
        )
    elif key == 'missing_tmdb_id':
        items = get_missing_tmdb_id_list(db_show_type)
        query_params.update(
            {'type': db_show_type, 'kinopub_id__isnull': 'False', 'tmdb_id__isnull': 'True'}
        )
    elif key == 'tmdb_no_kp':
        items = get_tmdb_no_kp_list(db_show_type)
        query_params.update(
            {'type': db_show_type, 'tmdb_id__isnull': 'False', 'kinopoisk_url__isnull': 'True'}
        )
    elif key == 'missing_year':
        items = get_missing_year_list(db_show_type)
        query_params.update(
            {'type': db_show_type, 'kinopub_id__isnull': 'False', 'year__isnull': 'True'}
        )
    elif key == 'tmdb_missing_year':
        items = get_tmdb_missing_year_list(db_show_type)
        query_params.update(
            {
                'type': db_show_type,
                'kinopub_id__isnull': 'True',
                'tmdb_id__isnull': 'False',
                'year__isnull': 'True',
            }
        )
    elif key == 'missing_status':
        items = get_missing_status_list(db_show_type)
        query_params.update(
            {'type': db_show_type, 'kinopub_id__isnull': 'False', 'status__isnull': 'True'}
        )
    elif key == 'tmdb_missing_status':
        items = get_tmdb_missing_status_list(db_show_type)
        query_params.update(
            {
                'type': db_show_type,
                'kinopub_id__isnull': 'True',
                'tmdb_id__isnull': 'False',
                'status__isnull': 'True',
            }
        )
    elif key == 'missing_plot':
        items = get_missing_plot_list(db_show_type)
        query_params.update(
            {'type': db_show_type, 'kinopub_id__isnull': 'False', 'plot__isnull': 'True'}
        )
    elif key == 'tmdb_missing_plot':
        items = get_tmdb_missing_plot_list(db_show_type)
        query_params.update(
            {
                'type': db_show_type,
                'kinopub_id__isnull': 'True',
                'tmdb_id__isnull': 'False',
                'plot__isnull': 'True',
            }
        )
    elif key == 'missing_durations':
        items = get_missing_durations_list(db_show_type)
        query_params.update(
            {'type': db_show_type, 'kinopub_id__isnull': 'False', 'showduration__isnull': 'True'}
        )
        target_task = 'durations'
    elif key == 'tmdb_missing_durations':
        items = get_tmdb_missing_durations_list(db_show_type)
        query_params.update(
            {
                'type': db_show_type,
                'kinopub_id__isnull': 'True',
                'tmdb_id__isnull': 'False',
                'showduration__isnull': 'True',
            }
        )
        target_task = 'durations'
    elif key == 'no_genres':
        items = get_no_genres_list(db_show_type)
        query_params.update(
            {'type': db_show_type, 'kinopub_id__isnull': 'False', 'genres__isnull': 'True'}
        )
    elif key == 'tmdb_no_genres':
        items = get_tmdb_no_genres_list(db_show_type)
        query_params.update(
            {
                'type': db_show_type,
                'kinopub_id__isnull': 'True',
                'tmdb_id__isnull': 'False',
                'genres__isnull': 'True',
            }
        )
    elif key == 'total_genres':
        is_genre, items = True, list(get_total_genres_list(db_show_type))
    elif key == 'unmapped_genres':
        is_genre, items = True, list(get_unmapped_genres_list())
    elif key == 'no_countries':
        items = get_no_countries_list(db_show_type)
        query_params.update(
            {'type': db_show_type, 'kinopub_id__isnull': 'False', 'countries__isnull': 'True'}
        )
    elif key == 'tmdb_no_countries':
        items = get_tmdb_no_countries_list(db_show_type)
        query_params.update(
            {
                'type': db_show_type,
                'kinopub_id__isnull': 'True',
                'tmdb_id__isnull': 'False',
                'countries__isnull': 'True',
            }
        )
    elif key == 'has_kp':
        items = get_has_rating_list(db_show_type, 'kp')
        query_params['type'] = db_show_type
    elif key == 'has_imdb':
        items = get_has_rating_list(db_show_type, 'imdb')
        query_params['type'] = db_show_type
    elif key == 'total_shows':
        items = get_total_shows_list(db_show_type)
        query_params['type'] = db_show_type
    elif key == 'missing_country_meta':
        is_country, items = True, list(get_missing_country_meta_list())
    elif key == 'total_countries':
        is_country = True
        if show_type == 'Неиспользуемые':
            items = get_unused_countries_list()
        else:
            items = get_active_countries_list()
    elif key == 'total_persons_by_show_type':
        is_person = True
        items = get_total_persons_list(db_show_type, max_items=offset + limit + 1)
        query_params['value'] = db_show_type
    elif key == 'persons_avatar_stats':
        mapping = {
            'Есть фото (TMDB)': 'has_tmdb',
            'Есть фото (KP)': 'kp',
            'TMDB не найдено': 'tmdb_none',
            'KP не найдено': 'kp_none',
            'В ожидании TMDB': 'tmdb_wait',
            'В ожидании KP': 'kp_wait',
            'Не найдено вообще': 'all_none',
        }
        is_person = True
        source_type = mapping.get(show_type)
        items = get_persons_avatar_list(source_type) if source_type else []
        query_params['value'] = source_type or ''
    elif key == 'professions_stats':
        is_person = True
        items = get_profession_persons_list(show_type, 'ru', max_items=offset + limit + 1)
        query_params['value'] = show_type
    elif key == 'en_professions_stats':
        is_person = True
        items = get_profession_persons_list(show_type, 'en', max_items=offset + limit + 1)
        query_params['value'] = show_type
    elif key == 'duplicate_photo_urls':
        is_person = True
        query_params['q'] = show_type
    elif key == 'unused_persons':
        is_person = True
        items = get_unused_persons_list()
    else:
        return JsonResponse({'error': 'Invalid key'}, status=400)

    # Only expose filters explicitly implemented by the target ModelAdmin.
    # Copying the detail queryset's ORM predicates here makes Django admin
    # reject the link as a disallowed lookup.
    if key == 'duplicate_photo_urls':
        query_params = {'metric': key, 'source': show_type}
    elif is_genre or is_country:
        query_params = {'metric': key}
        if key in {'total_genres', 'unmapped_genres', 'total_countries'}:
            query_params['value'] = show_type
    elif is_person:
        query_params = {'metric': key}
        if key in {'total_persons_by_show_type', 'professions_stats', 'en_professions_stats'}:
            query_params['value'] = (
                db_show_type if key == 'total_persons_by_show_type' else show_type
            )
        elif key == 'persons_avatar_stats':
            query_params['value'] = source_type or ''
    else:
        query_params = {'metric': key}
        if db_show_type:
            query_params['type'] = db_show_type

    if is_summary:
        query_string = urllib.parse.urlencode(query_params)
        admin_url = f'{admin_base_url}?{query_string}' if query_string else admin_base_url
        return JsonResponse({'is_summary': True, 'admin_url': admin_url, 'items': []})

    if key == 'duplicate_photo_urls':
        items, has_more = get_duplicate_photo_urls_page(show_type, offset=offset, limit=limit)
    elif isinstance(items, QuerySet):
        page_qs = items if items.query.order_by else items.order_by('id')
        page_items = list(page_qs[offset : offset + limit + 1])
        has_more = len(page_items) > limit
        items = page_items[:limit]
    else:
        page_items = items[offset : offset + limit + 1]
        has_more = len(page_items) > limit
        items = page_items[:limit]

    query_string = urllib.parse.urlencode(query_params)
    admin_url = f'{admin_base_url}?{query_string}' if query_string else admin_base_url

    all_queued = set()
    show_posters = {}
    if items and not is_person and not is_country and not is_genre:
        try:
            r = Redis.from_url(settings.CELERY_BROKER_URL)
            queue_name = {
                'priority_sync': RedisQueue.PRIORITY_RATINGS_SYNC,
                'durations': RedisQueue.UPDATE_DURATIONS,
            }.get(target_task, RedisQueue.UPDATE_DETAILS)
            all_queued = {
                int(x)
                for x in r.smembers(queue_name)
            }
        except Exception:
            pass

        show_ids = [item['id'] for item in items if item.get('id')]
        show_meta = {
            row['id']: row
            for row in Show.objects.filter(id__in=show_ids).values(
                'id',
                'kinopub_id',
                'tmdb_poster_path',
                'kinopoisk_url',
                'imdb_id',
                'imdb_url',
            )
        }
        for item in items:
            meta = show_meta.get(item.get('id'))
            if meta:
                item.update(
                    {
                        'kinopub_id': meta['kinopub_id'],
                        'kinopoisk_url': meta['kinopoisk_url'],
                        'imdb_id': meta['imdb_id'],
                        'imdb_url': meta['imdb_url'],
                    }
                )
        show_posters = {
            show_id: build_poster_url(row['kinopub_id'], row['tmdb_poster_path'])
            for show_id, row in show_meta.items()
        }

    for item in items:
        if is_genre:
            item['is_genre'] = True
            if not item.get('is_duplicate_group'):
                item['admin_url'] = (
                    f'{reverse("admin:app_genre_changelist")}?q='
                    f'{urllib.parse.quote(item.get("name", item.get("title", "")))}'
                )
        elif is_person:
            if 'persons' in item:
                item.update(
                    {
                        'is_person': True,
                        'is_duplicate_group': True,
                        'poster_url': item.get('tmdb_photo_url') or item.get('kp_photo_url') or '',
                    }
                )
            else:
                item.update(
                    {
                        'is_person': True,
                        'title': item.get('name', item.get('title')),
                        'original_title': item.get('en_name'),
                        'poster_url': item.get('tmdb_photo_url') or item.get('kp_photo_url') or '',
                        'admin_url': (
                            f'{reverse("admin:app_person_changelist")}'
                            f'?q={urllib.parse.quote(item.get("name", item.get("title", "")))}'
                        ),
                    }
                )
        elif is_country:
            item.update(
                {
                    'is_country': True,
                    'admin_url': reverse('admin:app_country_change', args=[item['id']]),
                }
            )
        else:
            kinopub_id = item.get('kinopub_id')
            imdb_id = item.get('imdb_id')
            if imdb_id and not str(imdb_id).startswith('tt'):
                imdb_id = f'tt{imdb_id}'
            item.update(
                {
                    'in_queue': item['id'] in all_queued,
                    'poster_url': show_posters.get(item['id']),
                    'kinopub_url': f'{settings.SITE_AUX_URL.rstrip("/")}/item/view/{kinopub_id}'
                    if kinopub_id and settings.SITE_AUX_URL
                    else None,
                    'imdb_url': item.get('imdb_url')
                    or (f'https://www.imdb.com/title/{imdb_id}/' if imdb_id else None),
                    'admin_url': reverse('admin:app_show_change', args=[item['id']]),
                }
            )

    payload = {
        'items': items,
        'has_more': has_more,
        'next_offset': offset + len(items),
        'admin_url': admin_url,
        'target_task': target_task,
        'is_country': is_country,
        'is_person': is_person,
        'is_genre': is_genre,
        'is_authenticated': True,
    }
    if person_page_cache_key:
        cache.set(person_page_cache_key, payload, timeout=PERSON_DETAIL_CACHE_TIMEOUT)
    return JsonResponse(payload)


@csrf_exempt
@require_http_methods(['POST'])
def queue_update_details(request):
    if not request.user.is_staff:
        return JsonResponse({'error': 'Unauthorized'}, status=403)
    try:
        data = json.loads(request.body)
        ids = data.get('ids', [])
        target = data.get('target', 'details')

        if not ids:
            return JsonResponse({'status': 'ok', 'added': 0})

        if target == 'priority_sync':
            redis_key = RedisQueue.PRIORITY_RATINGS_SYNC
        elif target == 'durations':
            redis_key = RedisQueue.UPDATE_DURATIONS
        else:
            redis_key = RedisQueue.UPDATE_DETAILS

        r = Redis.from_url(settings.CELERY_BROKER_URL)
        added = r.sadd(redis_key, *ids)
        return JsonResponse({'status': 'ok', 'added': added})
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)


@csrf_exempt
@require_http_methods(['POST'])
def webapp_wishlist_data(request):
    try:
        view_user = get_webapp_user(request)
        if not view_user:
            return JsonResponse({'error': 'Unauthorized'}, status=403)

        body = json.loads(request.body)
        action = body.get('action')

        if action == 'get':
            if not WishlistFolder.objects.filter(user=view_user, is_deleted=False).exists():
                WishlistFolder.objects.create(
                    user=view_user, name='Избранное', icon='bookmark', color='#f1c40f', sort_order=1
                )

            active_items_qs = WishlistItem.objects.filter(is_active=True).select_related('show')
            folders = WishlistFolder.objects.filter(
                user=view_user, is_deleted=False
            ).prefetch_related(Prefetch('items', queryset=active_items_qs))

            all_show_ids = []
            for f in folders:
                all_show_ids.extend([item.show_id for item in f.items.all()])

            user_ratings = _get_user_ratings_for_shows(view_user, list(set(all_show_ids)))

            data = []
            for folder in folders:
                items = []
                for item in folder.items.all():
                    items.append(
                        {
                            'id': item.id,
                            'show_id': item.show.id,
                            'title': item.show.title,
                            'original_title': item.show.original_title,
                            'year': item.show.year,
                            'type': _api_show_type(item.show.type),
                            'poster_url': build_poster_url(
                                item.show.kinopub_id, item.show.tmdb_poster_path, 'small'
                            ),
                            'added_at': item.created_at.strftime('%Y-%m-%d'),
                            'user_rating': user_ratings.get(item.show_id),
                        }
                    )
                data.append(
                    {
                        'id': folder.id,
                        'name': folder.name,
                        'icon': folder.icon,
                        'color': folder.color,
                        'sort_order': folder.sort_order,
                        'items': items,
                    }
                )
            return JsonResponse({'folders': data})

        elif action == 'create_folder':
            if WishlistFolder.objects.filter(user=view_user, is_deleted=False).count() >= 12:
                return JsonResponse({'error': 'Достигнут лимит в 12 папок'}, status=400)

            name = body.get('name', '').strip()
            if len(name) > 100:
                return JsonResponse(
                    {'error': 'Название папки не должно превышать 100 символов'}, status=400
                )

            icon = body.get('icon', 'folder')
            color = body.get('color', '#60a5fa')
            max_order = (
                WishlistFolder.objects.filter(user=view_user, is_deleted=False).aggregate(
                    m=Max('sort_order')
                )['m']
                or 0
            )
            folder = WishlistFolder.objects.create(
                user=view_user, name=name, icon=icon, color=color, sort_order=max_order + 1
            )
            return JsonResponse({'status': 'ok', 'id': folder.id})

        elif action == 'delete_folder':
            folder_id = body.get('folder_id')

            WishlistItem.objects.filter(folder_id=folder_id, folder__user=view_user).update(
                is_active=False
            )
            WishlistFolder.objects.filter(id=folder_id, user=view_user).update(is_deleted=True)
            mark_user_stats_aggregates_dirty(view_user.id)

            if not WishlistFolder.objects.filter(user=view_user, is_deleted=False).exists():
                WishlistFolder.objects.create(
                    user=view_user, name='Избранное', icon='bookmark', color='#f1c40f', sort_order=1
                )

            return JsonResponse({'status': 'ok'})

        elif action == 'edit_folder':
            folder_id = body.get('folder_id')
            name = body.get('name', '').strip()
            if len(name) > 100:
                return JsonResponse(
                    {'error': 'Название папки не должно превышать 100 символов'}, status=400
                )

            icon = body.get('icon')
            color = body.get('color')
            WishlistFolder.objects.filter(id=folder_id, user=view_user, is_deleted=False).update(
                name=name, icon=icon, color=color
            )
            return JsonResponse({'status': 'ok'})

        elif action == 'add_item':
            folder_id = body.get('folder_id')
            show_id = body.get('show_id')
            folder = WishlistFolder.objects.filter(
                id=folder_id, user=view_user, is_deleted=False
            ).first()
            if not folder:
                return JsonResponse({'error': 'Folder not found'}, status=404)
            show = Show.objects.filter(id=show_id).first()
            if not show:
                return JsonResponse({'error': 'Show not found'}, status=404)

            already_in_stats = (
                WishlistItem.objects.filter(
                    user=view_user, show=show, is_active=True, include_in_stats=True
                )
                .exclude(folder=folder)
                .exists()
            )

            should_include = not already_in_stats

            item = WishlistItem.objects.filter(folder=folder, show=show).first()
            if item:
                item.is_active = True
                item.include_in_stats = should_include
                item.user = view_user
                item.created_at = timezone.now()
                item.save(update_fields=['is_active', 'include_in_stats', 'user', 'created_at'])
            else:
                max_order = (
                    WishlistItem.objects.filter(folder=folder).aggregate(m=Max('sort_order'))['m']
                    or 0
                )
                WishlistItem.objects.create(
                    user=view_user,
                    folder=folder,
                    show=show,
                    sort_order=max_order + 1,
                    include_in_stats=should_include,
                )
            mark_user_stats_aggregates_dirty(view_user.id)
            return JsonResponse({'status': 'ok'})

        elif action == 'remove_item':
            item_id = body.get('item_id')
            keep_stats = body.get('keep_stats', True)
            is_stat_removal = body.get('is_stat_removal', False)

            queryset = WishlistItem.objects.filter(
                Q(id=item_id) & (Q(user=view_user) | Q(folder__user=view_user))
            )

            if is_stat_removal:
                queryset.update(include_in_stats=False)
            else:
                queryset.update(is_active=False, include_in_stats=keep_stats)
            mark_user_stats_aggregates_dirty(view_user.id)

            return JsonResponse({'status': 'ok'})

        elif action == 'reorder_folders':
            order_ids = body.get('order', [])
            for idx, fid in enumerate(order_ids):
                WishlistFolder.objects.filter(id=fid, user=view_user, is_deleted=False).update(
                    sort_order=idx
                )
            return JsonResponse({'status': 'ok'})

        elif action == 'reorder_items':
            folder_id = body.get('folder_id')
            order_ids = body.get('order', [])
            folder = WishlistFolder.objects.filter(
                id=folder_id, user=view_user, is_deleted=False
            ).first()
            if folder:
                total = len(order_ids)
                for idx, item_id in enumerate(order_ids):
                    WishlistItem.objects.filter(id=item_id, folder=folder).update(
                        sort_order=total - idx
                    )
            return JsonResponse({'status': 'ok'})

        return JsonResponse({'error': 'Invalid action'}, status=400)

    except Exception as e:
        logging.error(f'WebApp Wishlist Error: {e}', exc_info=True)
        return JsonResponse({'error': 'Server error'}, status=500)


@csrf_exempt
@require_http_methods(['POST'])
def webapp_casino(request):
    try:
        view_user = get_webapp_user(request)
        if not view_user:
            return JsonResponse({'error': 'Unauthorized'}, status=403)

        body = json.loads(request.body)
        action = body.get('action')

        if action == 'status':
            has_history = CasinoSpin.objects.filter(user=view_user, is_deleted=False).exists()
            latest_spin = CasinoSpin.objects.filter(user=view_user).order_by('-created_at').first()
            if latest_spin:
                time_passed = (timezone.now() - latest_spin.created_at).total_seconds()
                if time_passed < 86400:
                    show = latest_spin.show
                    expires_ms = int(
                        (latest_spin.created_at + timedelta(hours=24)).timestamp() * 1000
                    )

                    user_rating = UserRating.objects.filter(
                        user=view_user, show=show, season_number__isnull=True
                    ).first()

                    return JsonResponse(
                        {
                            'active_spin': {
                                'show': {
                                    'show_id': show.id,
                                    'title': show.title,
                                    'original_title': show.original_title,
                                    'year': show.year,
                                    'type': _api_show_type(show.type),
                                    'poster_url': build_poster_url(
                                        show.kinopub_id, show.tmdb_poster_path, 'small'
                                    ),
                                    'user_rating': user_rating.rating if user_rating else None,
                                },
                                'expires': expires_ms,
                            },
                            'has_history': has_history,
                        }
                    )
            return JsonResponse({'active_spin': None, 'has_history': has_history})

        elif action == 'spin':
            latest_spin = CasinoSpin.objects.filter(user=view_user).order_by('-created_at').first()
            if latest_spin:
                time_passed = (timezone.now() - latest_spin.created_at).total_seconds()
                if time_passed < 86400:
                    return JsonResponse({'error': 'Cooldown active'}, status=400)

            folder_id = body.get('folder_id')
            if folder_id == 'all':
                items = WishlistItem.objects.filter(
                    folder__user=view_user,
                    folder__is_deleted=False,
                    is_active=True,
                ).select_related('show')
            else:
                items = WishlistItem.objects.filter(
                    folder__user=view_user,
                    folder__id=folder_id,
                    folder__is_deleted=False,
                    is_active=True,
                ).select_related('show')

            if not items.exists():
                return JsonResponse({'error': 'Empty folder'}, status=400)

            winner_item = random.choice(list(items))
            winner_show = winner_item.show

            new_spin = CasinoSpin.objects.create(user=view_user, show=winner_show)
            mark_user_stats_aggregates_dirty(view_user.id)
            if new_spin.created_at:
                mark_user_stats_aggregates_dirty(view_user.id, new_spin.created_at.year)
            expires_ms = int((new_spin.created_at + timedelta(hours=24)).timestamp() * 1000)

            user_rating = UserRating.objects.filter(
                user=view_user, show=winner_show, season_number__isnull=True
            ).first()

            return JsonResponse(
                {
                    'show': {
                        'show_id': winner_show.id,
                        'title': winner_show.title,
                        'original_title': winner_show.original_title,
                        'year': winner_show.year,
                        'type': _api_show_type(winner_show.type),
                        'poster_url': build_poster_url(
                            winner_show.kinopub_id, winner_show.tmdb_poster_path, 'small'
                        ),
                        'user_rating': user_rating.rating if user_rating else None,
                    },
                    'expires': expires_ms,
                }
            )

        elif action == 'history':
            spins = (
                CasinoSpin.objects.filter(user=view_user, is_deleted=False)
                .order_by('-created_at')
                .select_related('show')
            )
            history = []
            for s in spins:
                history.append(
                    {
                        'id': s.id,
                        'show_id': s.show.id,
                        'show__title': s.show.title,
                        'show__original_title': s.show.original_title,
                        'show__year': s.show.year,
                        'poster_url': build_poster_url(
                            s.show.kinopub_id, s.show.tmdb_poster_path, 'small'
                        ),
                        'view_date': timezone.localtime(s.created_at).strftime('%Y-%m-%d %H:%M'),
                        'season_number': 0,
                        'episode_number': 0,
                        'user_names': [],
                    }
                )
            return JsonResponse({'history': history})

        elif action == 'delete_spin':
            spin_id = body.get('spin_id')
            spin = CasinoSpin.objects.filter(id=spin_id, user=view_user).first()
            CasinoSpin.objects.filter(id=spin_id, user=view_user).update(is_deleted=True)
            mark_user_stats_aggregates_dirty(
                view_user.id, spin.created_at.year if spin and spin.created_at else None
            )
            return JsonResponse({'status': 'ok'})

        elif action == 'reset':
            now = timezone.now()
            day_ago = now - timedelta(hours=24)
            target_time = now - timedelta(hours=25)

            CasinoSpin.objects.filter(user=view_user, created_at__gte=day_ago).update(
                created_at=target_time
            )

            return JsonResponse({'status': 'ok'})

        return JsonResponse({'error': 'Invalid action'}, status=400)

    except Exception as e:
        logging.error(f'Casino API Error: {e}', exc_info=True)
        return JsonResponse({'error': 'Server error'}, status=500)


@staff_member_required
@require_http_methods(['GET'])
def admin_get_folder_content(request, folder_id):
    """API для админки: получение содержимого папки без TG-авторизации."""
    try:
        folder = WishlistFolder.objects.get(id=folder_id)
        items_qs = (
            WishlistItem.objects.filter(folder=folder, is_active=True)
            .select_related('show')
            .order_by('-sort_order', '-id')
        )

        show_ids = [item.show_id for item in items_qs]
        user_ratings = _get_user_ratings_for_shows(folder.user, show_ids)

        items_data = []
        for item in items_qs:
            items_data.append(
                {
                    'id': item.id,
                    'show_id': item.show.id,
                    'title': item.show.title,
                    'original_title': item.show.original_title,
                    'year': item.show.year,
                    'type': _api_show_type(item.show.type),
                        'poster_url': build_poster_url(
                            item.show.kinopub_id, item.show.tmdb_poster_path, 'small'
                        ),
                    'added_at': item.created_at.strftime('%Y-%m-%d'),
                    'user_rating': user_ratings.get(item.show_id),
                }
            )

        return JsonResponse(
            {
                'id': folder.id,
                'name': folder.name,
                'icon': folder.icon,
                'color': folder.color,
                'items': items_data,
            }
        )
    except WishlistFolder.DoesNotExist:
        return JsonResponse({'error': 'Folder not found'}, status=404)


def _parse_date_by_mode(date_mode: str, date_val: str | None):
    if not date_val:
        return None
    if date_mode == DatePrecision.EXACT:
        return datetime.strptime(str(date_val), '%Y-%m-%d').date()
    elif date_mode == DatePrecision.MONTH:
        return datetime.strptime(str(date_val), '%Y-%m').date()
    elif date_mode == DatePrecision.YEAR:
        return datetime.strptime(str(date_val), '%Y').date()
    return None


@csrf_exempt
@require_http_methods(['POST'])
def webapp_add_view(request):
    try:
        view_user = get_webapp_user(request)
        if not view_user:
            return JsonResponse({'error': 'Unauthorized'}, status=403)

        body = json.loads(request.body)
        show_id = body.get('show_id')
        season = int(body.get('season') or 0)
        episode = int(body.get('episode') or 0)
        date_mode = body.get('date_mode', DatePrecision.EXACT)
        date_val = body.get('date_val')
        target_me = body.get('target_me', True)
        target_group = body.get('target_group', True)

        view_date = _parse_date_by_mode(date_mode, date_val)

        vh = ViewHistory.objects.filter(
            show_id=show_id,
            season_number=season,
            episode_number=episode,
            view_date=view_date,
            date_precision=date_mode,
        ).first()

        if not vh:
            vh = ViewHistory(
                show_id=show_id,
                view_date=view_date,
                season_number=season,
                episode_number=episode,
                date_precision=date_mode,
                is_checked=True,
                source=ViewHistory.SOURCE_MANUAL,
            )
            vh._skip_broadcast = True
            vh.save()
        else:
            vh._skip_broadcast = True

        users_to_add = set()
        if target_me:
            users_to_add.add(view_user)

        if target_group:
            # Start from ViewUser so the filter finds groups containing the
            # current user while the selected rows remain all members of
            # those groups. Filtering ViewUserGroup.users and selecting
            # users__id on the same M2M join only returns the current user.
            group_member_ids = ViewUser.objects.filter(groups__users=view_user).values_list(
                'id', flat=True
            ).distinct()
            users_to_add.update(group_member_ids)

        users_to_add_ids = {
            user_id if isinstance(user_id, int) else user_id.id for user_id in users_to_add
        }
        existing_ids = set(vh.users.filter(id__in=users_to_add_ids).values_list('id', flat=True))
        ids_to_add = users_to_add_ids - existing_ids
        if ids_to_add:
            vh.users.add(*ids_to_add)

        show_title = vh.show.title or vh.show.original_title
        send_view_confirmation_task.delay(
            view_user.telegram_id,
            show_title,
            season if season > 0 else None,
            episode if episode > 0 else None,
        )

        return JsonResponse({'status': 'ok'})

    except Exception as e:
        logging.error(f'WebApp Add View Error: {e}', exc_info=True)
        return JsonResponse({'error': 'Server error'}, status=500)


@csrf_exempt
@require_http_methods(['POST'])
def webapp_remove_view(request):
    try:
        view_user = get_webapp_user(request)
        if not view_user:
            return JsonResponse({'error': 'Unauthorized'}, status=403)

        body = json.loads(request.body)
        history_id = body.get('view_history_id')
        if not history_id:
            show_id = body.get('show_id')
            season = int(body.get('season') or 0)
            episode = int(body.get('episode') or 0)
            date_mode = body.get('date_mode', DatePrecision.EXACT)
            date_val = body.get('date_val')

            view_date = _parse_date_by_mode(date_mode, date_val)

            vh = ViewHistory.objects.filter(
                show_id=show_id,
                season_number=season,
                episode_number=episode,
                view_date=view_date,
                date_precision=date_mode,
            ).first()
        else:
            vh = ViewHistory.objects.filter(id=history_id).first()

        if vh:
            vh.users.remove(view_user)
            if vh.source == ViewHistory.SOURCE_KINOPUB and vh.telegram_message_id:
                TelegramSender().update_history_message(vh)

            return JsonResponse({'status': 'ok'})

        return JsonResponse({'error': 'View record not found in database'}, status=404)

    except Exception as e:
        logging.error(f'WebApp Remove View Error: {e}', exc_info=True)
        return JsonResponse({'error': 'Internal server error'}, status=500)


@csrf_exempt
@require_http_methods(['POST'])
def webapp_get_episodes(request):
    try:
        view_user = get_webapp_user(request)

        body = json.loads(request.body)
        show_id = body.get('show_id')

        shared_id = body.get('shared_id')
        owner_user = None
        if shared_id:
            try:
                shared_stat = SharedStat.objects.get(id=shared_id)
                user_id = shared_stat.data.get('metadata', {}).get('user_id')
                if user_id:
                    owner_user = ViewUser.objects.get(id=user_id)
            except Exception:
                pass

        target_user = owner_user or view_user
        if not target_user:
            return JsonResponse({'error': 'Unauthorized'}, status=403)

        durations = ShowDuration.objects.filter(
            show_id=show_id, season_number__isnull=False, episode_number__isnull=False
        ).order_by('season_number', 'episode_number')

        ratings = UserRating.objects.filter(
            user=target_user, show_id=show_id, season_number__isnull=False
        ).values('season_number', 'episode_number', 'rating')

        ratings_map = {(r['season_number'], r['episode_number']): r['rating'] for r in ratings}

        views = ViewHistory.objects.filter(
            show_id=show_id, users=target_user, season_number__gt=0, episode_number__gt=0
        ).values('id', 'season_number', 'episode_number')

        views_map = {(v['season_number'], v['episode_number']): v['id'] for v in views}

        seasons_dict = defaultdict(list)
        for d in durations:
            seasons_dict[d.season_number].append(
                {
                    'episode_number': d.episode_number,
                    'rating': ratings_map.get((d.season_number, d.episode_number)),
                    'watched': (d.season_number, d.episode_number) in views_map,
                    'view_history_id': views_map.get((d.season_number, d.episode_number)),
                    'duration': d.duration_seconds,
                }
            )

        result = [
            {'season_number': s, 'episodes': episodes}
            for s, episodes in sorted(seasons_dict.items())
        ]

        return JsonResponse({'seasons': result})
    except Exception as e:
        logging.error(f'WebApp Get Episodes Error: {e}', exc_info=True)
        return JsonResponse({'error': str(e)}, status=500)


@csrf_exempt
@require_http_methods(['POST'])
def webapp_rate_show(request):
    try:
        view_user = get_webapp_user(request)
        if not view_user:
            return JsonResponse({'error': 'Unauthorized'}, status=403)

        body = json.loads(request.body)
        show_id = body.get('show_id')
        rating = float(body.get('rating'))

        season = body.get('season')
        episode = body.get('episode')

        if season == 0 or season == '0':
            season = None
        if episode == 0 or episode == '0':
            episode = None

        show = Show.objects.get(id=show_id)

        UserRating.objects.update_or_create(
            user=view_user,
            show=show,
            season_number=season,
            episode_number=episode,
            defaults={'rating': rating},
        )

        history_qs = ViewHistory.objects.filter(
            show=show,
            users=view_user,
            telegram_message_id__isnull=False,
        )

        if season is not None and episode is not None:
            history_qs = history_qs.filter(season_number=season, episode_number=episode)
        else:
            history_qs = history_qs.filter(season_number=0)

        sender = TelegramSender()
        for history_item in history_qs:
            sender.update_history_message(history_item)

        years = set(
            ViewHistory.objects.filter(show_id=show_id, users=view_user)
            .exclude(view_date__isnull=True)
            .values_list('view_date__year', flat=True)
        )
        years.add(timezone.now().year)
        for y in years:
            mark_user_stats_aggregates_dirty(view_user.id, y)
        mark_user_stats_aggregates_dirty(view_user.id)

        return JsonResponse({'status': 'ok'})

    except Exception as e:
        logging.error(f'WebApp Rate Show Error: {e}', exc_info=True)
        return JsonResponse({'error': 'Server error'}, status=500)


@csrf_exempt
@require_http_methods(['POST'])
def webapp_delete_rating(request):
    try:
        view_user = get_webapp_user(request)
        if not view_user:
            return JsonResponse({'error': 'Unauthorized'}, status=403)

        body = json.loads(request.body)
        show_id = body.get('show_id')

        season = body.get('season')
        episode = body.get('episode')

        if season == 0 or season == '0':
            season = None
        if episode == 0 or episode == '0':
            episode = None

        UserRating.objects.filter(
            user=view_user,
            show_id=show_id,
            season_number=season,
            episode_number=episode,
        ).delete()

        history_qs = ViewHistory.objects.filter(
            show_id=show_id,
            users=view_user,
            telegram_message_id__isnull=False,
        )

        if season is not None and episode is not None:
            history_qs = history_qs.filter(season_number=season, episode_number=episode)
        else:
            history_qs = history_qs.filter(season_number=0)

        sender = TelegramSender()
        for history_item in history_qs:
            sender.update_history_message(history_item)

        years = set(
            ViewHistory.objects.filter(show_id=show_id, users=view_user)
            .exclude(view_date__isnull=True)
            .values_list('view_date__year', flat=True)
        )
        years.add(timezone.now().year)
        for y in years:
            mark_user_stats_aggregates_dirty(view_user.id, y)
        mark_user_stats_aggregates_dirty(view_user.id)

        return JsonResponse({'status': 'ok'})

    except Exception as e:
        logging.error(f'WebApp Delete Rating Error: {e}', exc_info=True)
        return JsonResponse({'error': 'Server error'}, status=500)


@csrf_exempt
@staff_member_required
@require_http_methods(['POST'])
def merge_persons_api(request):
    try:
        data = json.loads(request.body)
        master_id = data.get('master_id')
        alias_ids = data.get('alias_ids', [])

        if not master_id or not alias_ids:
            return JsonResponse({'error': 'Master ID and Aliases are required'}, status=400)

        from app.services.verified_person_merge import merge_person_aliases

        count, master = merge_person_aliases(master_id, alias_ids)
        return JsonResponse({'status': 'ok', 'merged_count': count, 'master_name': master.name})
    except ValueError as e:
        return JsonResponse({'error': str(e)}, status=400)
    except Person.DoesNotExist:
        return JsonResponse({'error': 'Master person not found'}, status=404)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)


_vite_session = None
_image_proxy_session = None


def _get_vite_session():
    global _vite_session
    if _vite_session is None:
        _vite_session = requests.Session()
        adapter = HTTPAdapter(pool_connections=100, pool_maxsize=100, max_retries=2)
        _vite_session.mount('http://', adapter)
        _vite_session.mount('https://', adapter)
    return _vite_session


def _get_image_proxy_session():
    """Reuse remote image connections across concurrent lazy image requests."""
    global _image_proxy_session
    if _image_proxy_session is None:
        _image_proxy_session = requests.Session()
        adapter = HTTPAdapter(pool_connections=100, pool_maxsize=100, max_retries=1)
        _image_proxy_session.mount('http://', adapter)
        _image_proxy_session.mount('https://', adapter)
    return _image_proxy_session


@csrf_exempt
def vite_proxy_view(request, path=''):
    query_string = request.META.get('QUERY_STRING', '')
    upstream_url = f'http://frontend:5173/__vite__/{path}'

    if query_string:
        upstream_url += f'?{query_string}'

    try:
        headers = {k: v for k, v in request.headers.items() if k.lower() != 'host'}
        session = _get_vite_session()

        proxy_response = session.get(
            upstream_url, headers=headers, stream=False, timeout=(5.0, 30.0)
        )

        response = HttpResponse(
            proxy_response.content,
            status=proxy_response.status_code,
            content_type=proxy_response.headers.get('Content-Type'),
        )

        excluded_headers = {
            'content-encoding',
            'transfer-encoding',
            'content-length',
            'connection',
            'keep-alive',
            'proxy-authenticate',
            'proxy-authorization',
        }

        for key, value in proxy_response.headers.items():
            if key.lower() not in excluded_headers:
                response[key] = value

        response['Access-Control-Allow-Origin'] = '*'
        return response

    except Exception as e:
        logger.error(f'[ViteProxy] FAILED {upstream_url}: {str(e)}')
        return HttpResponse(status=504)


@csrf_exempt
@staff_member_required
@require_http_methods(['GET'])
def admin_get_global_stats(request):
    year = request.GET.get('year')
    if year == 'all' or not year:
        year = None
    stats = generate_global_stats(year=year)
    return JsonResponse(stats)


@csrf_exempt
@require_http_methods(['POST', 'GET'])
def webapp_show_notification_status(request, show_id):
    try:
        view_user = get_webapp_user(request)
        if not view_user:
            return JsonResponse({'error': 'Unauthorized'}, status=403)

        show = Show.objects.get(id=show_id)

        in_wishlist = WishlistItem.objects.filter(
            Q(user=view_user) | Q(folder__user=view_user), show=show, is_active=True
        ).exists()

        in_history = ViewHistory.objects.filter(
            show=show, users=view_user, is_checked=True
        ).exists()

        is_muted = MutedShowNotification.objects.filter(
            user=view_user, show=show, is_active=True
        ).exists()
        has_any_muted = MutedShowNotification.objects.filter(
            user=view_user, is_active=True
        ).exists()

        reasons = []
        if in_history:
            reasons.append('history')
        if in_wishlist:
            reasons.append('wishlist')

        if not reasons:
            reasons.append('general')

        return JsonResponse(
            {
                'show_id': show.id,
                'title': show.title,
                'original_title': show.original_title,
                'plot': show.plot,
                'poster_medium': build_poster_url(show.kinopub_id, show.tmdb_poster_path, 'medium'),
                'poster_large': build_poster_url(show.kinopub_id, show.tmdb_poster_path, 'big'),
                'reasons': reasons,
                'is_muted': is_muted,
                'has_any_muted': has_any_muted,
            }
        )

    except Show.DoesNotExist:
        return JsonResponse({'error': 'Show not found'}, status=404)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)


@csrf_exempt
@require_http_methods(['POST'])
def webapp_toggle_mute_notification(request):
    try:
        view_user = get_webapp_user(request)
        if not view_user:
            return JsonResponse({'error': 'Unauthorized'}, status=403)

        body = json.loads(request.body)
        show_id = body.get('show_id')
        mute = body.get('mute', True)

        show = Show.objects.get(id=show_id)

        MutedShowNotification.objects.update_or_create(
            user=view_user, show=show, defaults={'is_active': mute}
        )
        msg = 'Уведомления отключены' if mute else 'Уведомления включены'

        has_any_muted = MutedShowNotification.objects.filter(
            user=view_user, is_active=True
        ).exists()

        return JsonResponse(
            {'status': 'ok', 'is_muted': mute, 'has_any_muted': has_any_muted, 'message': msg}
        )

    except Show.DoesNotExist:
        return JsonResponse({'error': 'Show not found'}, status=404)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)


@csrf_exempt
@require_http_methods(['POST'])
def webapp_set_privacy(request):
    try:
        view_user = get_webapp_user(request)
        if not view_user:
            return JsonResponse({'error': 'Unauthorized'}, status=403)

        body = json.loads(request.body)
        is_anonymous = body.get('is_anonymous', True)

        view_user.is_anonymous = is_anonymous
        view_user.privacy_choice_made = True
        view_user.save(update_fields=['is_anonymous', 'privacy_choice_made'])

        return JsonResponse({'status': 'ok'})
    except Exception as e:
        logger.error(f'WebApp Set Privacy Error: {e}', exc_info=True)
        return JsonResponse({'error': 'Server error'}, status=500)


@csrf_exempt
@protected_bot_api
@require_http_methods(['POST'])
def bot_set_privacy(request):
    try:
        data = json.loads(request.body)
        user = ViewUser.objects.get(telegram_id=data['telegram_id'])
        user.is_anonymous = data.get('is_anonymous', True)
        user.privacy_choice_made = True
        user.save(update_fields=['is_anonymous', 'privacy_choice_made'])
        return JsonResponse({'status': 'ok'})
    except ViewUser.DoesNotExist:
        return JsonResponse({'error': 'Not found'}, status=404)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=400)


@csrf_exempt
@staff_member_required
@require_http_methods(['POST'])
def reject_person_photo_api(request):
    try:
        data = json.loads(request.body)
        person_id = data.get('person_id')
        photo_url = get_original_image_url(data.get('photo_url'))

        if not person_id or not photo_url:
            return JsonResponse({'error': 'Person ID and Photo URL are required'}, status=400)

        with transaction.atomic():
            person = Person.objects.get(id=person_id)
            RejectedPersonPhoto.objects.get_or_create(person=person, photo_url=photo_url)

            if person.tmdb_photo_url == photo_url:
                person.tmdb_photo_url = None
                person.is_photo_fetched = False
                person.save(update_fields=['tmdb_photo_url', 'is_photo_fetched'])

            cache.delete(f'user_stats:person:{person_id}')

        invalidate_duplicate_photo_urls_cache()
        return JsonResponse({'status': 'ok'})
    except Person.DoesNotExist:
        return JsonResponse({'error': 'Person not found'}, status=404)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)


@csrf_exempt
@require_http_methods(['GET'])
def proxy_image_view(request):
    image_url = request.GET.get('url')
    if not image_url:
        return HttpResponse(status=204)

    parsed = urllib.parse.urlparse(image_url)
    allowed_domains = ALLOWED_PROXY_DOMAINS
    if settings.POSTER_BASE_URL:
        poster_hostname = urllib.parse.urlparse(settings.POSTER_BASE_URL).hostname
        if poster_hostname and poster_hostname not in allowed_domains:
            allowed_domains = allowed_domains + (poster_hostname,)

    hostname = parsed.hostname or ''
    if parsed.scheme not in ('http', 'https') or parsed.username or parsed.password or not any(
        hostname == domain or hostname.endswith('.' + domain) for domain in allowed_domains
    ):
        return HttpResponse(status=204)

    cache_key = f'img_proxy:{hashlib.md5(image_url.encode()).hexdigest()}'
    cached_data = cache.get(cache_key)
    if cached_data:
        content, content_type = cached_data
        response = HttpResponse(content, content_type=content_type)
        response['Cache-Control'] = 'public, max-age=604800'
        return response

    try:
        session = _get_image_proxy_session()
        request_proxies = None
        if 'tmdb.org' in parsed.netloc and settings.TMDB_PROXY:
            request_proxies = {
                'http': settings.TMDB_PROXY,
                'https': settings.TMDB_PROXY,
            }

        res = session.get(image_url, timeout=(2.0, 3.5), proxies=request_proxies)
        if res.status_code == 200:
            content_type = res.headers.get('Content-Type', 'image/jpeg')
            content = res.content
            cache.set(cache_key, (content, content_type), timeout=86400 * 7)
            response = HttpResponse(content, content_type=content_type)
            response['Cache-Control'] = 'public, max-age=604800'
            return response
        return HttpResponse(status=204)
    except Exception as e:
        if settings.ENVIRONMENT == 'DEV' or settings.DEBUG or settings.LOCAL_RUN:
            logger.warning(f'Image proxy error for {image_url}: {e}')
        else:
            logger.error(f'Image proxy error for {image_url}: {e}')
        return HttpResponse(status=204)
