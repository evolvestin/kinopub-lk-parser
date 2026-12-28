import json

from django import forms
from django.conf import settings
from django.contrib import admin
from django.contrib.auth.admin import GroupAdmin, UserAdmin
from django.contrib.auth.models import Group, User
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import (
    Avg,
    Case,
    CharField,
    Count,
    Exists,
    F,
    FloatField,
    IntegerField,
    Min,
    OuterRef,
    Q,
    Subquery,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Cast, Coalesce
from django.http import HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404
from django.template.loader import render_to_string
from django.urls import path, reverse
from django.utils.html import format_html, format_html_join
from django.utils.safestring import mark_safe
from redis import Redis

from app.admin_site import admin_site
from app.models import (
    HealthMetricReview,
    CasinoSpin,
    Code,
    Country,
    ExternalRating,
    Genre,
    LogEntry,
    MutedShowNotification,
    Person,
    PostgresLoadSample,
    PostgresQuerySample,
    RejectedPersonPhoto,
    RuntimeSetting,
    SharedStat,
    Show,
    ShowCrew,
    ShowDuration,
    ShowPoster,
    SiteMetric,
    TaskRun,
    TelegramBackup,
    TelegramBackupPart,
    TelegramLog,
    UserRating,
    ViewHistory,
    ViewUser,
    WebAppAnalyticsEvent,
    ViewUserGroup,
    WishlistFolder,
    WishlistItem,
)
from app.services.metrics import (
    _canonical_person_id_expression,
    _exclude_unreleased_imdb_titles,
    get_missing_country_meta_list,
    get_profession_persons_list,
    invalidate_duplicate_photo_urls_cache,
)
from app.services.person_photo_quarantine import quarantine_tmdb_photo_conflicts
from app.services.person_service import fetch_person_photo_from_tmdb
from app.telegram_bot import TelegramSender
from app.utils import get_proxied_image_url, normalize_imdb_id
from app.views import sync_user_permissions
from shared.constants import (
    ACTOR_ROLES,
    GENRES_MAPPING,
    PROFESSION_TRANS_MAP,
    PROFESSIONS_MAPPING_EN,
    PROFESSIONS_MAPPING_RU,
    RAW_TO_NORMALIZED_EN,
    RAW_TO_NORMALIZED_GENRE,
    RAW_TO_NORMALIZED_RU,
    SERIES_TYPES,
    SHOW_STATUS_DISPLAY_RU,
    SHOW_TYPE_DISPLAY_RU,
    RedisQueue,
    UserRole,
)


def _format_object_list_html(queryset, url_name, count_attr='show_count'):
    """Универсальная функция для форматирования списка ссылок на объекты в админке."""
    if not queryset:
        return 'No items found.'

    html = '<ul>'
    for item in queryset:
        link = reverse(url_name, args=[item.id])
        count = getattr(item, count_attr, 0)
        html += f'<li><a href="{link}">{item.name}</a> ({count} shows)</li>'
    html += '</ul>'
    return format_html(html)


def _get_user_stats_html(queryset_filter_q):
    """Генерирует ограниченный список самых активных зрителей."""
    stats = (
        ViewUser.objects.filter(queryset_filter_q)
        .distinct()
        .annotate(shows_count=Count('history__show', distinct=True, filter=queryset_filter_q))
        .order_by('-shows_count', 'id')[:100]
    )

    if not stats:
        return 'No views yet.'

    html = '<ul>'
    for user in stats:
        user_label = user.name or user.username or str(user.telegram_id)
        html += f'<li><strong>{user_label}</strong>: {user.shows_count} shows</li>'
    if len(stats) == 100:
        html += '<li><em>Показаны первые 100 пользователей.</em></li>'
    html += '</ul>'
    return format_html(html)


def _get_related_items_html(model, query_filter, url_name, relation_field='show'):
    """Генерирует HTML список связанных объектов (актеров, жанров, стран)."""
    items = (
        model.objects.filter(query_filter)
        .distinct()
        .annotate(show_count=Count(relation_field, filter=query_filter))
        .order_by('-show_count')[:20]
    )
    return _format_object_list_html(items, url_name, count_attr='show_count')


admin_site.register(Group, GroupAdmin)


class CustomUserAdmin(UserAdmin):
    list_display = (
        'username',
        'email',
        'first_name',
        'last_name',
        'is_staff',
        'is_superuser',
        'get_view_user_link',
    )
    readonly_fields = (
        'last_login',
        'date_joined',
        'is_staff',
        'is_superuser',
        'get_groups_display',
        'get_permissions_display',
    )
    fieldsets = (
        (None, {'fields': ('username', 'password')}),
        ('Personal info', {'fields': ('first_name', 'last_name', 'email')}),
        (
            'Permissions (Managed via ViewUser Role)',
            {
                'fields': (
                    'is_active',
                    'is_staff',
                    'is_superuser',
                    'get_groups_display',
                    'get_permissions_display',
                ),
            },
        ),
        ('Important dates', {'fields': ('last_login', 'date_joined')}),
    )

    @admin.display(description='Groups')
    def get_groups_display(self, user_instance):
        groups = user_instance.groups.all()
        if not groups:
            return '-'
        return format_html(
            '<ul>{}</ul>', format_html_join('', '<li>{}</li>', ((group.name,) for group in groups))
        )

    @admin.display(description='User permissions')
    def get_permissions_display(self, user_instance):
        permissions = user_instance.user_permissions.all()
        if not permissions:
            return '-'
        return format_html(
            '<div style="max-height: 400px; overflow-y: auto;"><ul>{}</ul></div>',
            format_html_join('', '<li>{}</li>', ((permission,) for permission in permissions)),
        )

    @admin.display(description='ViewUser Profile')
    def get_view_user_link(self, obj):
        if hasattr(obj, 'view_user') and obj.view_user:
            url = reverse('admin:app_viewuser_change', args=[obj.view_user.id])
            return format_html('<a href="{}">{}</a>', url, obj.view_user)
        return '-'


admin_site.register(User, CustomUserAdmin)


@admin.register(Code, site=admin_site)
class CodeAdmin(admin.ModelAdmin):
    list_display = (
        'code',
        'source_uid',
        'telegram_message_id',
        'received_at',
        'created_at',
        'updated_at',
    )
    list_filter = ('received_at',)
    search_fields = ('code',)
    readonly_fields = (
        'code',
        'source_uid',
        'telegram_message_id',
        'received_at',
        'created_at',
        'updated_at',
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class SeasonEpisodeDisplayMixin:
    """Миксин для отображения номера сезона и эпизода в админке."""

    @admin.display(description='Season', ordering='season_number')
    def get_season(self, obj):
        return obj.season_number if obj.season_number and obj.season_number > 0 else '-'

    @admin.display(description='Episode', ordering='episode_number')
    def get_episode(self, obj):
        return obj.episode_number if obj.episode_number and obj.episode_number > 0 else '-'


class ShowDurationInline(SeasonEpisodeDisplayMixin, admin.TabularInline):
    model = ShowDuration
    extra = 0
    readonly_fields = (
        'get_season',
        'get_episode',
        'duration_seconds',
        'created_at',
        'updated_at',
    )
    can_delete = False


class ViewHistoryInline(SeasonEpisodeDisplayMixin, admin.TabularInline):
    model = ViewHistory
    extra = 0
    readonly_fields = (
        'view_date',
        'get_season',
        'get_episode',
        'created_at',
        'updated_at',
    )
    can_delete = False


class UserRatingInline(admin.TabularInline):
    model = UserRating
    extra = 1
    autocomplete_fields = ('user',)


class AverageRatingFilter(admin.SimpleListFilter):
    title = 'Average Rating'
    parameter_name = 'avg_rating'

    def lookups(self, request, model_admin):
        return [(f'{i}', f'{i}.0 - {i + 1}.0') for i in range(1, 10)] + [('10', '10.0')]

    def queryset(self, request, queryset):
        if self.value():
            try:
                value = int(self.value())
                if '_avg_rating' not in queryset.query.annotations:
                    queryset = queryset.annotate(_avg_rating=Avg('ratings__rating'))

                if value == 10:
                    return queryset.filter(_avg_rating__gte=10)
                return queryset.filter(_avg_rating__gte=value, _avg_rating__lt=value + 1)
            except ValueError:
                pass
        return queryset


class ExternalRatingInline(admin.StackedInline):
    model = ExternalRating
    can_delete = False
    readonly_fields = ('updated_at', 'created_at')


class ShowCrewInline(admin.TabularInline):
    model = ShowCrew
    extra = 0
    autocomplete_fields = ('person',)
    fields = (
        'person',
        'profession',
        'get_norm_ru',
        'en_profession',
        'get_norm_en',
    )
    readonly_fields = ('get_norm_ru', 'get_norm_en', 'created_at', 'updated_at')

    @admin.display(description='Отображение (RU)')
    def get_norm_ru(self, obj):
        return obj.normalized_profession if obj.id else '-'

    @admin.display(description='Отображение (EN)')
    def get_norm_en(self, obj):
        return obj.normalized_en_profession if obj.id else '-'


class ShowTypeFilter(admin.SimpleListFilter):
    title = 'Type'
    parameter_name = 'type'

    def lookups(self, request, model_admin):
        qs = model_admin.get_queryset(request)
        types = qs.values_list('type', flat=True).distinct()
        return [(t, SHOW_TYPE_DISPLAY_RU.get(t, t)) for t in types if t]

    def queryset(self, request, queryset):
        if self.value():
            return queryset.filter(type=self.value())
        return queryset


class MetricParamFilter(admin.SimpleListFilter):
    title = 'Metric'
    parameter_name = 'metric'

    def lookups(self, request, model_admin):
        return ()

    def queryset(self, request, queryset):
        return queryset


class MetricValueParamFilter(admin.SimpleListFilter):
    title = 'Metric value'
    parameter_name = 'value'

    def lookups(self, request, model_admin):
        return ()

    def queryset(self, request, queryset):
        return queryset


class MetricSourceParamFilter(admin.SimpleListFilter):
    title = 'Metric source'
    parameter_name = 'source'

    def lookups(self, request, model_admin):
        return ()

    def queryset(self, request, queryset):
        return queryset


class ShowStatusFilter(admin.SimpleListFilter):
    title = 'Status'
    parameter_name = 'status'

    def lookups(self, request, model_admin):
        qs = model_admin.get_queryset(request)
        statuses = qs.values_list('status', flat=True).distinct()
        return [(s, SHOW_STATUS_DISPLAY_RU.get(s, s)) for s in statuses if s]

    def queryset(self, request, queryset):
        if self.value():
            return queryset.filter(status=self.value())
        return queryset


@admin.register(Show, site=admin_site)
class ShowAdmin(admin.ModelAdmin):
    # Avoid a redundant full-catalog count on each changelist. The paginator
    # still counts its result set for page navigation.
    show_full_result_count = False

    list_display = (
        'id',
        'kinopub_id',
        'title',
        'original_title',
        'get_type_display_ru',
        'get_status_display_ru',
        'year',
        'get_ext_kp_rating',
        'get_ext_imdb_rating',
        'ignore_collision',
        'view_count',
        'total_duration_hours',
        'get_avg_rating',
        'created_at',
        'updated_at',
    )
    list_editable = ('ignore_collision',)
    list_filter = (
        MetricParamFilter,
        ShowTypeFilter,
        ShowStatusFilter,
        AverageRatingFilter,
        'year',
        'ignore_collision',
    )
    search_fields = (
        'id',
        'kinopub_id',
        'title',
        'original_title',
        'plot',
    )
    inlines = [
        ExternalRatingInline,
        ShowDurationInline,
        ViewHistoryInline,
        UserRatingInline,
        ShowCrewInline,
    ]
    readonly_fields = (
        'get_id_display',
        'get_kinopub_id_display',
        'get_tmdb_id_display',
        'get_imdb_id_display',
        'admin_actions',
        'title',
        'original_title',
        'plot',
        'get_type_display_ru',
        'get_status_display_ru',
        'year',
        'kinopoisk_url',
        'kinopoisk_rating',
        'get_ext_kp_rating',
        'kinopoisk_votes',
        'imdb_url',
        'imdb_rating',
        'get_ext_imdb_rating',
        'imdb_votes',
        'tmdb_poster_path',
        'created_at',
        'updated_at',
    )
    fieldsets = (
        (
            'Идентификаторы и действия',
            {
                'fields': (
                    'get_id_display',
                    'get_kinopub_id_display',
                    'get_tmdb_id_display',
                    'get_imdb_id_display',
                    'admin_actions',
                ),
            },
        ),
        (
            'Основная информация',
            {
                'fields': (
                    'title',
                    'original_title',
                    'get_type_display_ru',
                    'get_status_display_ru',
                    'year',
                    'plot',
                    'ignore_collision',
                ),
            },
        ),
        (
            'Внешние платформы и рейтинги',
            {
                'fields': (
                    'kinopoisk_url',
                    'kinopoisk_rating',
                    'get_ext_kp_rating',
                    'kinopoisk_votes',
                    'imdb_url',
                    'imdb_rating',
                    'get_ext_imdb_rating',
                    'imdb_votes',
                    'tmdb_poster_path',
                ),
            },
        ),
        (
            'Категории',
            {
                'fields': (
                    'countries',
                    'genres',
                ),
            },
        ),
        (
            'Даты',
            {
                'fields': (
                    'created_at',
                    'updated_at',
                ),
                'classes': ('collapse',),
            },
        ),
    )
    filter_horizontal = ('countries', 'genres')
    actions = ['action_update_details', 'action_update_durations']

    def get_search_results(self, request, queryset, search_term):
        """Use the existing exact IMDb index for ID/URL searches."""
        if normalized_imdb_id := normalize_imdb_id(search_term):
            return queryset.filter(imdb_id=normalized_imdb_id), False
        return super().get_search_results(request, queryset, search_term)

    def _format_copyable_id_with_link(self, value, link_url=None, link_label=None, title='ID'):
        if not value:
            return '-'

        html = (
            '<div style="display: flex; align-items: center; gap: 10px;">'
            '<div style="display: flex; align-items: center; gap: 6px;">'
            '<span style="font-family: ui-monospace, monospace; font-weight: 700; '
            'color: var(--body-fg); '
            'background: var(--darkened-bg); padding: 2px 6px; border-radius: 4px; '
            'border: 1px solid var(--border-color); font-size: 11px; '
            'letter-spacing: 0.5px;">{0}</span>'
            '<a href="javascript:void(0)" title="Копировать {2}" '
            'style="display: inline-flex; align-items: center; justify-content: center; '
            'width: 26px; height: 26px; '
            'background: var(--secondary); border: 1px solid var(--border-color); '
            'border-radius: 4px; '
            'color: var(--link-fg); transition: all 0.2s ease;" '
            "onclick=\"navigator.clipboard.writeText('{0}'); "
            "const icon = this.querySelector('.material-icons'); "
            "icon.innerText = 'check'; this.style.borderColor = 'var(--accent)'; "
            "this.style.color = 'var(--accent)'; "
            "setTimeout(() => {{ icon.innerText = 'content_copy'; "
            "this.style.borderColor = ''; this.style.color = ''; }}, 1500); "
            'return false;">'
            '<span class="material-icons" style="font-size: 16px;">content_copy</span>'
            '</a>'
            '</div>'
        )

        if link_url and link_label:
            html += (
                '<a class="button" href="{1}" target="_blank" style="background-color: #3498db; '
                'color: white; display: inline-flex; align-items: center; '
                'gap: 4px; padding: 3px 8px;">'
                '<span class="material-icons" style="font-size: 14px;">open_in_new</span> {3}'
                '</a>'
            )
            return format_html(html + '</div>', value, link_url, title, link_label)

        return format_html(html + '</div>', value, None, title)

    @admin.display(description='ID')
    def get_id_display(self, obj):
        if not obj or not obj.id:
            return '-'
        return self._format_copyable_id_with_link(obj.id, title='ID')

    @admin.display(description='KinoPub ID')
    def get_kinopub_id_display(self, obj):
        if not obj or not obj.kinopub_id:
            return '-'
        url = f'{settings.SITE_AUX_URL.rstrip("/")}/item/view/{obj.kinopub_id}'
        return self._format_copyable_id_with_link(
            obj.kinopub_id, link_url=url, link_label='Открыть на KinoPub', title='KinoPub ID'
        )

    @admin.display(description='TMDB ID')
    def get_tmdb_id_display(self, obj):
        if not obj or not obj.tmdb_id:
            return '-'
        media_type = 'tv' if obj.type in SERIES_TYPES else 'movie'
        url = f'https://www.themoviedb.org/{media_type}/{obj.tmdb_id}'
        return self._format_copyable_id_with_link(
            obj.tmdb_id, link_url=url, link_label='Открыть на TMDB', title='TMDB ID'
        )

    @admin.display(description='IMDb ID')
    def get_imdb_id_display(self, obj):
        if not obj or not obj.imdb_id:
            return '-'
        url = obj.imdb_url or f'https://www.imdb.com/title/{obj.imdb_id}/'
        return self._format_copyable_id_with_link(
            obj.imdb_id, link_url=url, link_label='Открыть на IMDb', title='IMDb ID'
        )

    def get_queryset(self, request):
        queryset = super().get_queryset(request).select_related('ext_rating')

        duration_subquery = (
            ShowDuration.objects.filter(show=OuterRef('pk'))
            .values('show')
            .annotate(total=Sum('duration_seconds'))
            .values('total')
        )
        view_count_subquery = (
            ViewHistory.objects.filter(show_id=OuterRef('pk'))
            .values('show_id')
            .annotate(total=Count('id'))
            .values('total')
        )
        average_rating_subquery = (
            UserRating.objects.filter(show_id=OuterRef('pk'))
            .values('show_id')
            .annotate(average=Avg('rating'))
            .values('average')
        )

        queryset = queryset.annotate(
            _view_count=Coalesce(
                Subquery(view_count_subquery, output_field=IntegerField()),
                Value(0),
                output_field=IntegerField(),
            ),
            _total_duration=Subquery(duration_subquery),
            _avg_rating=Subquery(average_rating_subquery, output_field=FloatField()),
        )

        metric = request.GET.get('metric')
        if metric:
            queryset = self._apply_metric_filter(queryset, metric, request)
        return queryset

    def lookup_allowed(self, lookup, value, request):
        if lookup in {'metric', 'value', 'source'}:
            return True
        return super().lookup_allowed(lookup, value, request)

    def _apply_metric_filter(self, queryset, metric, request):
        if metric == 'missing_kp':
            return queryset.filter(
                kinopoisk_url__gt='',
                ext_rating__kp__isnull=True,
                kinopoisk_rating_available=True,
            ).exclude(kinopoisk_url__endswith='/film/0')
        if metric == 'kp_unrated':
            return queryset.filter(
                kinopoisk_url__gt='',
                ext_rating__kp__isnull=True,
                kinopoisk_rating_available=False,
                poiskkino_updated_at__isnull=False,
            ).exclude(kinopoisk_url__endswith='/film/0')
        if metric == 'missing_imdb':
            return _exclude_unreleased_imdb_titles(
                queryset.filter(imdb_url__isnull=False, imdb_rating__isnull=True)
                .exclude(imdb_url='')
                .filter(imdb_rating_available=True)
            )
        if metric == 'imdb_unrated':
            return _exclude_unreleased_imdb_titles(
                queryset.filter(
                    imdb_url__isnull=False,
                    imdb_rating__isnull=True,
                    imdb_rating_available=False,
                ).exclude(imdb_url='')
            )
        if metric == 'missing_imdb_id':
            return queryset.filter(kinopub_id__isnull=False).filter(
                Q(imdb_id__isnull=True) | Q(imdb_id='')
            )
        if metric == 'tmdb_only_shows':
            return queryset.filter(tmdb_id__isnull=False, kinopub_id__isnull=True)
        if metric == 'missing_tmdb_id':
            return queryset.filter(kinopub_id__isnull=False, tmdb_id__isnull=True)
        if metric == 'tmdb_no_kp':
            return queryset.filter(tmdb_id__isnull=False).filter(
                Q(kinopoisk_url__isnull=True) | Q(kinopoisk_url='')
            )
        if metric == 'missing_year':
            return queryset.filter(kinopub_id__isnull=False, year__isnull=True)
        if metric == 'tmdb_missing_year':
            return queryset.filter(
                tmdb_id__isnull=False, kinopub_id__isnull=True, year__isnull=True
            )
        if metric == 'missing_status':
            return queryset.filter(kinopub_id__isnull=False, type__in=SERIES_TYPES).filter(
                Q(status__isnull=True) | Q(status='')
            )
        if metric == 'tmdb_missing_status':
            return queryset.filter(tmdb_id__isnull=False, kinopub_id__isnull=True).filter(
                Q(status__isnull=True) | Q(status='')
            )
        if metric == 'missing_plot':
            return queryset.filter(kinopub_id__isnull=False).filter(
                Q(plot__isnull=True) | Q(plot='')
            )
        if metric == 'tmdb_missing_plot':
            return queryset.filter(tmdb_id__isnull=False, kinopub_id__isnull=True).filter(
                Q(plot__isnull=True) | Q(plot='')
            )
        if metric in {'missing_durations', 'tmdb_missing_durations'}:
            source_filter = (
                Q(kinopub_id__isnull=False)
                if metric == 'missing_durations'
                else Q(tmdb_id__isnull=False, kinopub_id__isnull=True)
            )
            duration_exists = ShowDuration.objects.filter(show_id=OuterRef('pk'))
            return queryset.filter(source_filter).filter(~Exists(duration_exists))
        if metric in {'no_genres', 'tmdb_no_genres'}:
            source_filter = (
                Q(kinopub_id__isnull=False)
                if metric == 'no_genres'
                else Q(tmdb_id__isnull=False, kinopub_id__isnull=True)
            )
            genre_exists = Show.genres.through.objects.filter(show_id=OuterRef('pk'))
            return queryset.filter(source_filter).filter(~Exists(genre_exists))
        if metric in {'no_countries', 'tmdb_no_countries'}:
            source_filter = (
                Q(kinopub_id__isnull=False)
                if metric == 'no_countries'
                else Q(tmdb_id__isnull=False, kinopub_id__isnull=True)
            )
            country_exists = Show.countries.through.objects.filter(show_id=OuterRef('pk'))
            return queryset.filter(source_filter).filter(~Exists(country_exists))
        if metric == 'has_kp':
            return queryset.filter(ext_rating__kp__isnull=False)
        if metric == 'has_imdb':
            return queryset.filter(imdb_rating__isnull=False)
        if metric == 'total_shows':
            return queryset
        return queryset

    @admin.display(description='Type', ordering='type')
    def get_type_display_ru(self, obj):
        return SHOW_TYPE_DISPLAY_RU.get(obj.type, obj.type)

    @admin.display(description='Status', ordering='status')
    def get_status_display_ru(self, obj):
        return SHOW_STATUS_DISPLAY_RU.get(obj.status, obj.status)

    @admin.display(description='KP', ordering='ext_rating__kp')
    def get_ext_kp_rating(self, obj):
        if hasattr(obj, 'ext_rating') and obj.ext_rating.kp is not None:
            url = reverse('admin:app_externalrating_change', args=[obj.ext_rating.id])
            return format_html('<a href="{}"><b>{}</b></a>', url, obj.ext_rating.kp)
        return '-'

    @admin.display(description='IMDb', ordering='imdb_rating')
    def get_ext_imdb_rating(self, obj):
        if obj.imdb_rating is not None:
            url = reverse('admin:app_show_change', args=[obj.id])
            return format_html('<a href="{}"><b>{}</b></a>', url, obj.imdb_rating)
        return '-'

    @admin.display(description='Views', ordering='_view_count')
    def view_count(self, obj):
        return obj._view_count

    @admin.display(description='Duration', ordering='_total_duration')
    def total_duration_hours(self, obj):
        if obj and obj._total_duration:
            total_minutes = int(obj._total_duration // 60)
            hours = total_minutes // 60
            minutes = total_minutes % 60

            if hours > 0:
                return f'{hours}ч {minutes}м'
            return f'{minutes}м'
        return '-'

    @admin.display(description='Avg Rating', ordering='_avg_rating')
    def get_avg_rating(self, obj):
        if obj._avg_rating is None:
            return '-'
        return round(obj._avg_rating, 2)

    @admin.display(description='Actions')
    def admin_actions(self, obj):
        if not obj.id:
            return '-'

        url_details = reverse('admin:show_update_details', args=[obj.id])
        url_durations = reverse('admin:show_update_durations', args=[obj.id])

        return format_html(
            '<div style="display: flex; gap: 10px;">'
            '<a class="button" style="background-color: #3498db; color: white;" href="{}">'
            'Queue Update Details'
            '</a>'
            '<a class="button" style="background-color: #9b59b6; color: white;" href="{}">'
            'Queue Update Durations'
            '</a>'
            '</div>',
            url_details,
            url_durations,
        )

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                '<int:object_id>/update-details/',
                self.admin_site.admin_view(self.process_update_details),
                name='show_update_details',
            ),
            path(
                '<int:object_id>/update-durations/',
                self.admin_site.admin_view(self.process_update_durations),
                name='show_update_durations',
            ),
        ]
        return custom_urls + urls

    def _add_to_redis_queue(self, queue_name, object_id):
        try:
            r = Redis.from_url(settings.CELERY_BROKER_URL)
            r.sadd(queue_name, object_id)
            return True
        except Exception:
            return False

    def process_update_details(self, request, object_id):
        if self._add_to_redis_queue(RedisQueue.UPDATE_DETAILS, object_id):
            self.message_user(request, f'Show {object_id} added to "Update Details" queue.')
        else:
            self.message_user(request, 'Error connecting to Redis.', level='ERROR')
        return HttpResponseRedirect(reverse('admin:app_show_change', args=[object_id]))

    def process_update_durations(self, request, object_id):
        if self._add_to_redis_queue(RedisQueue.UPDATE_DURATIONS, object_id):
            self.message_user(request, f'Show {object_id} added to "Update Durations" queue.')
        else:
            self.message_user(request, 'Error connecting to Redis.', level='ERROR')
        return HttpResponseRedirect(reverse('admin:app_show_change', args=[object_id]))

    @admin.action(description='Queue Update Details for selected shows')
    def action_update_details(self, request, queryset):
        count = 0
        for show in queryset:
            if self._add_to_redis_queue(RedisQueue.UPDATE_DETAILS, show.id):
                count += 1
        self.message_user(request, f'{count} shows added to "Update Details" queue.')

    @admin.action(description='Queue Update Durations for selected shows')
    def action_update_durations(self, request, queryset):
        count = 0
        for show in queryset:
            if self._add_to_redis_queue(RedisQueue.UPDATE_DURATIONS, show.id):
                count += 1
        self.message_user(request, f'{count} shows added to "Update Durations" queue.')


@admin.register(ViewUser, site=admin_site)
class ViewUserAdmin(admin.ModelAdmin):
    list_display = (
        'telegram_id',
        'get_colored_name',
        'get_colored_username',
        'webapp_preview_link',
        'language',
        'get_role_sortable',
        'is_bot_active',
        'get_django_user_link',
        'created_at',
        'updated_at',
    )
    search_fields = ('name', 'username', 'telegram_id')
    list_filter = ('role', 'is_bot_active', 'language')
    readonly_fields = (
        'django_user',
        'role_message_id',
        'telegram_actions',
        'webapp_preview_link',
        'get_avatar_preview',
        'created_at',
        'updated_at',
    )
    fieldsets = (
        (None, {'fields': ('telegram_id', 'role', 'language', 'is_bot_active')}),
        (
            'Персональные данные',
            {'fields': ('name', 'username', 'get_avatar_preview', 'photo_url')},
        ),
        ('Конфиденциальность', {'fields': ('is_anonymous', 'privacy_choice_made')}),
        (
            'Технические характеристики',
            {'fields': ('screen_width', 'screen_height', 'webapp_preview_link')},
        ),
        (
            'Системные данные',
            {
                'fields': (
                    'django_user',
                    'role_message_id',
                    'telegram_actions',
                    'created_at',
                    'updated_at',
                )
            },
        ),
    )
    actions = ['resend_role_message']

    def get_queryset(self, request):
        qs = super().get_queryset(request).select_related('django_user')
        return qs.annotate(
            _role_rank=Case(
                When(role=UserRole.GUEST, then=Value(1)),
                When(role=UserRole.VIEWER, then=Value(2)),
                When(role=UserRole.ADMIN, then=Value(3)),
                default=Value(0),
                output_field=IntegerField(),
            )
        )

    def _get_role_color(self, role):
        if role == UserRole.ADMIN:
            return '#e74c3c'  # Red/Orange
        elif role == UserRole.VIEWER:
            return '#2ecc71'  # Green
        return None

    @admin.display(description='Name', ordering='name')
    def get_colored_name(self, obj):
        color = self._get_role_color(obj.role)
        name = obj.name or '-'
        if color:
            return format_html('<span style="color: {}; font-weight: bold;">{}</span>', color, name)
        return name

    @admin.display(description='Username', ordering='username')
    def get_colored_username(self, obj):
        color = self._get_role_color(obj.role)
        username = obj.username or '-'
        if color:
            return format_html(
                '<span style="color: {}; font-weight: bold;">{}</span>', color, username
            )
        return username

    @admin.display(description='Role', ordering='_role_rank')
    def get_role_sortable(self, obj):
        return obj.get_role_display()

    @admin.display(description='Bot Active', boolean=True)
    def is_bot_active(self, obj):
        return obj.is_bot_active

    @admin.display(description='Telegram Actions')
    def telegram_actions(self, obj):
        if not obj.id:
            return '-'
        return format_html(
            '<a class="button" style="padding:4px 10px; background:#2ecc71; color:white; '
            'text-decoration:none; border-radius:4px;" href="?_resend_telegram=1">'
            'Отправить новое сообщение о роли</a>'
        )

    @admin.display(description='Предпросмотр WebApp')
    def webapp_preview_link(self, obj):
        if not obj.telegram_id:
            return '—'
        url = reverse('webapp-preview', args=(obj.telegram_id,))
        return format_html(
            '<a class="button" href="{}" target="_blank" rel="noopener">Открыть iframe</a>',
            url,
        )

    @admin.display(description='Django User', ordering='django_user')
    def get_django_user_link(self, obj):
        if obj.django_user:
            url = reverse('admin:auth_user_change', args=[obj.django_user.id])
            return format_html('<a href="{}">{}</a>', url, obj.django_user)
        return '-'

    @admin.display(description='Avatar Preview')
    def get_avatar_preview(self, obj):
        if obj.photo_url:
            proxied_url = get_proxied_image_url(obj.photo_url)
            return format_html(
                '<img src="{}" style="width: 50px; height: 50px; '
                'border-radius: 50%; object-fit: cover;" />',
                proxied_url,
            )
        return '-'

    def change_view(self, request, object_id, form_url='', extra_context=None):
        if '_resend_telegram' in request.GET and object_id:
            try:
                obj = self.get_object(request, object_id)
                if obj:
                    TelegramSender().send_user_role_message(obj)
                    self.message_user(request, f'Сообщение для {obj} успешно отправлено в канал.')
            except Exception as e:
                self.message_user(request, f'Ошибка отправки: {e}', level='ERROR')

            return HttpResponseRedirect(request.path)

        return super().change_view(request, object_id, form_url, extra_context)

    @admin.action(description='Resend Role Management Message to Telegram')
    def resend_role_message(self, request, queryset):
        sender = TelegramSender()
        count = 0
        for user in queryset:
            try:
                sender.send_user_role_message(user)
                count += 1
            except Exception as e:
                self.message_user(request, f'Error sending for {user}: {e}', level='ERROR')

        self.message_user(request, f'Messages resent for {count} users.')

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if obj.django_user:
            sync_user_permissions(obj.django_user, obj.role)


@admin.register(ViewUserGroup, site=admin_site)
class ViewUserGroupAdmin(admin.ModelAdmin):
    list_display = ('name', 'created_at', 'updated_at')
    search_fields = ('name',)
    filter_horizontal = ('users',)


@admin.register(ViewHistory, site=admin_site)
class ViewHistoryAdmin(SeasonEpisodeDisplayMixin, admin.ModelAdmin):
    list_display = (
        'show',
        'view_date',
        'date_precision',
        'get_season',
        'get_episode',
        'get_users',
        'get_source_display_styled',
        'get_is_checked_display',
        'telegram_message_id',
        'created_at',
    )
    list_filter = ('source', 'is_checked', 'date_precision', 'view_date')
    search_fields = (
        'show__title',
        'show__original_title',
        'users__name',
        'users__username',
        'users__telegram_id',
        'telegram_message_id',
    )
    autocomplete_fields = ('show',)
    filter_horizontal = ('users',)
    readonly_fields = (
        'view_date',
        'date_precision',
        'telegram_message_id',
        'created_at',
        'updated_at',
    )

    def get_queryset(self, request):
        qs = super().get_queryset(request).select_related('show').prefetch_related('users')
        qs = qs.annotate(_first_user_id=Min('users__id'))
        return qs.order_by(
            F('view_date').desc(nulls_last=True), '-season_number', '-episode_number'
        )

    @admin.display(description='Источник', ordering='source')
    def get_source_display_styled(self, obj):
        if obj.source == ViewHistory.SOURCE_KINOPUB:
            return format_html('<span style="color: #3498db; font-weight: bold;">☁️ KinoPub</span>')
        return format_html('<span style="color: #2ecc71; font-weight: bold;">👤 Manual</span>')

    @admin.display(description='Users', ordering='_first_user_id')
    def get_users(self, obj):
        return ', '.join([u.name or u.username or str(u.telegram_id) for u in obj.users.all()])

    @admin.display(description='Учтено', boolean=True, ordering='is_checked')
    def get_is_checked_display(self, obj):
        return obj.is_checked


@admin.register(ShowPoster, site=admin_site)
class ShowPosterAdmin(admin.ModelAdmin):
    list_display = ('show', 'source', 'variant', 'external_id', 'url')
    list_filter = ('source', 'variant')
    search_fields = ('show__title', 'show__original_title', 'external_id', 'url')


@admin.register(ShowDuration, site=admin_site)
class ShowDurationAdmin(SeasonEpisodeDisplayMixin, admin.ModelAdmin):
    list_display = (
        'show',
        'get_season',
        'get_episode',
        'duration_seconds',
        'created_at',
        'updated_at',
    )
    search_fields = ('show__title', 'show__original_title')
    autocomplete_fields = ('show',)
    readonly_fields = (
        'show',
        'season_number',
        'episode_number',
        'duration_seconds',
        'created_at',
        'updated_at',
    )

    def get_queryset(self, request):
        qs = super().get_queryset(request).select_related('show')
        return qs.order_by('-updated_at', '-season_number', '-episode_number')


@admin.register(LogEntry, site=admin_site)
class LogEntryAdmin(admin.ModelAdmin):
    list_display = ('colored_level', 'module', 'message', 'created_at', 'updated_at')
    list_filter = ('level', 'module', 'created_at')
    search_fields = ('module', 'message', 'traceback')
    readonly_fields = ('level', 'module', 'message', 'traceback', 'created_at', 'updated_at')

    @admin.display(description='Level', ordering='level')
    def colored_level(self, obj):
        colors = {
            'DEBUG': 'grey',
            'INFO': 'green',
            'WARNING': 'orange',
            'ERROR': 'red',
            'CRITICAL': 'darkred',
        }
        color = colors.get(obj.level, 'black')
        return format_html(
            '<span style="color: {}; font_weight: bold;">{}</span>', color, obj.level
        )

    def get_readonly_fields(self, request, obj=None):
        if request.user.is_superuser:
            return ('created_at', 'updated_at')
        return self.readonly_fields

    def has_add_permission(self, request):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return True


class BaseReadonlyInline(admin.TabularInline):
    extra = 0
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


class ShowCountryInline(BaseReadonlyInline):
    model = Show.countries.through
    verbose_name = 'Show'
    verbose_name_plural = 'Shows from this country'
    autocomplete_fields = ('show',)


class ShowGenreInline(BaseReadonlyInline):
    model = Show.genres.through
    verbose_name = 'Show'
    verbose_name_plural = 'Shows in this genre'
    autocomplete_fields = ('show',)


class BaseNameAdmin(admin.ModelAdmin):
    list_display = ('name', 'created_at', 'updated_at')
    search_fields = ('name',)
    readonly_fields = ('created_at', 'updated_at')
    list_filter = (MetricParamFilter, MetricValueParamFilter, MetricSourceParamFilter)

    def lookup_allowed(self, lookup, value, request):
        if lookup in {'metric', 'value', 'source'}:
            return True
        return super().lookup_allowed(lookup, value, request)


@admin.register(Country, site=admin_site)
class CountryAdmin(BaseNameAdmin):
    inlines = [ShowCountryInline]
    list_display = ('name', 'iso_code', 'emoji_flag', 'created_at', 'updated_at')
    readonly_fields = BaseNameAdmin.readonly_fields + ('related_actors', 'user_stats')

    fieldsets = (
        (None, {'fields': ('name',)}),
        (
            'ISO & Flag',
            {
                'fields': ('iso_code', 'emoji_flag'),
                'classes': (),
            },
        ),
        (
            'Statistics',
            {
                'fields': ('user_stats', 'related_actors'),
                'classes': (),
            },
        ),
        (
            'Dates',
            {
                'fields': ('created_at', 'updated_at'),
                'classes': ('collapse',),
            },
        ),
    )

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        metric = request.GET.get('metric')
        value = request.GET.get('value')
        if metric == 'missing_country_meta':
            valid_ids = [item['id'] for item in get_missing_country_meta_list()]
            return queryset.filter(id__in=valid_ids)
        if metric == 'total_countries' and value == 'Неиспользуемые':
            return queryset.filter(show__isnull=True)
        if metric == 'total_countries' and value == 'Активные':
            return queryset.filter(show__isnull=False).distinct()
        return queryset

    @admin.display(description='User Stats (Shows watched)')
    def user_stats(self, obj):
        return _get_user_stats_html(Q(history__show__countries=obj))

    @admin.display(description='Actors')
    def related_actors(self, obj):
        return _get_related_items_html(
            Person,
            Q(shows_as_crew__countries=obj)
            & (
                Q(showcrew__profession__in=ACTOR_ROLES) | Q(showcrew__en_profession__in=ACTOR_ROLES)
            ),
            'admin:app_person_change',
            relation_field='shows_as_crew',
        )


@admin.register(Genre, site=admin_site)
class GenreAdmin(BaseNameAdmin):
    inlines = [ShowGenreInline]
    readonly_fields = BaseNameAdmin.readonly_fields + ('related_actors', 'user_stats')

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        metric = request.GET.get('metric')
        value = request.GET.get('value')
        if metric == 'unmapped_genres':
            return queryset.exclude(name__in=RAW_TO_NORMALIZED_GENRE.keys())
        if metric == 'total_genres' and value == 'Основные жанры':
            return queryset.filter(name__in=GENRES_MAPPING.keys())
        if metric == 'total_genres':
            return queryset.exclude(name__in=GENRES_MAPPING.keys())
        return queryset

    fieldsets = (
        (None, {'fields': ('name',)}),
        (
            'Statistics',
            {
                'fields': ('user_stats', 'related_actors'),
                'classes': ('collapse',),
            },
        ),
        (
            'Timestamps',
            {
                'fields': ('created_at', 'updated_at'),
                'classes': ('collapse',),
            },
        ),
    )

    @admin.display(description='User Stats (Shows watched)')
    def user_stats(self, obj):
        return _get_user_stats_html(Q(history__show__genres=obj))

    @admin.display(description='Actors')
    def related_actors(self, obj):
        return _get_related_items_html(
            Person,
            Q(shows_as_crew__genres=obj)
            & (
                Q(showcrew__profession__in=ACTOR_ROLES) | Q(showcrew__en_profession__in=ACTOR_ROLES)
            ),
            'admin:app_person_change',
            relation_field='shows_as_crew',
        )


class PhotoSourceFilter(admin.SimpleListFilter):
    title = 'Источник фото'
    parameter_name = 'photo_source'

    def lookups(self, request, model_admin):
        return (
            ('tmdb', 'Только TMDB'),
            ('kp', 'Только Кинопоиск'),
            ('both', 'Оба источника'),
            ('none', 'Нет фотографий'),
            ('has_tmdb', 'Есть TMDB (любое)'),
            ('has_kp', 'Есть KP (любое)'),
            ('tmdb_none', 'TMDB не найдено'),
            ('kp_none', 'KP не найдено'),
            ('tmdb_wait', 'В ожидании TMDB'),
            ('kp_wait', 'В ожидании KP'),
            ('all_none', 'Не найдено нигде'),
        )

    def queryset(self, request, queryset):
        has_tmdb = Q(tmdb_photo_url__isnull=False) & ~Q(tmdb_photo_url='')
        has_kp = Q(kp_photo_url__isnull=False) & ~Q(kp_photo_url='')
        tmdb_done = Q(is_photo_fetched=True)

        invalid_url = Q(showcrew__show__kinopoisk_url__endswith='/film/0')
        kp_waiting = (
            Q(showcrew__show__kinopoisk_url__isnull=False)
            & ~Q(showcrew__show__kinopoisk_url='')
            & ~invalid_url
            & Q(showcrew__show__ext_rating__isnull=True)
        )

        val = self.value()
        if val == 'tmdb':
            return queryset.filter(has_tmdb).exclude(has_kp)
        if val == 'kp':
            return queryset.filter(has_kp).exclude(has_tmdb)
        if val == 'both':
            return queryset.filter(has_tmdb, has_kp)
        if val == 'none':
            return queryset.exclude(has_tmdb | has_kp)
        if val == 'has_tmdb':
            return queryset.filter(has_tmdb)
        if val == 'has_kp':
            return queryset.filter(has_kp)
        if val == 'tmdb_none':
            return queryset.filter(tmdb_done).exclude(has_tmdb)
        if val == 'kp_none':
            return queryset.exclude(has_kp).exclude(kp_waiting).distinct()
        if val == 'tmdb_wait':
            return queryset.exclude(tmdb_done | has_tmdb)
        if val == 'kp_wait':
            return queryset.filter(kp_waiting).exclude(has_kp).distinct()
        if val == 'all_none':
            return (
                queryset.filter(tmdb_done).exclude(has_tmdb | has_kp).exclude(kp_waiting).distinct()
            )
        return queryset


class PersonShowCrewInline(BaseReadonlyInline):
    model = ShowCrew
    fk_name = 'person'
    verbose_name = 'Acted / Directed In Show'
    verbose_name_plural = 'Shows Roles'
    autocomplete_fields = ('show',)
    fields = (
        'show',
        'profession',
        'get_norm_ru',
        'en_profession',
        'get_norm_en',
    )
    readonly_fields = ('get_norm_ru', 'get_norm_en')

    @admin.display(description='Отображение (RU)')
    def get_norm_ru(self, obj):
        return obj.normalized_profession

    @admin.display(description='Отображение (EN)')
    def get_norm_en(self, obj):
        return obj.normalized_en_profession


def _apply_person_metric_filter(queryset, metric, request):
    value = request.GET.get('value', '')
    if metric == 'total_persons_by_show_type':
        canonical_ids = (
            ShowCrew.objects.filter(show__type=value)
            .annotate(canonical_id=_canonical_person_id_expression())
            .values('canonical_id')
            .distinct()
        )
        return queryset.filter(id__in=canonical_ids)

    if metric == 'unused_persons':
        return queryset.filter(master_person__isnull=True, showcrew__isnull=True)

    if metric == 'duplicate_photo_urls':
        field = 'tmdb_photo_url' if 'TMDB' in request.GET.get('source', '') else 'kp_photo_url'
        duplicate_values = (
            Person.objects.filter(master_person__isnull=True, **{f'{field}__gt': ''})
            .values(field)
            .annotate(cnt=Count('*'), tmdb_id_count=Count('tmdb_id'))
            .filter(cnt__gt=1, tmdb_id_count__lt=F('cnt'))
            .values(field)
        )
        return (
            queryset.filter(master_person__isnull=True, **{f'{field}__in': duplicate_values})
            .order_by(field, 'id')
            .distinct(field)
        )

    if metric == 'persons_avatar_stats':
        has_tmdb = Q(tmdb_photo_url__isnull=False) & ~Q(tmdb_photo_url='')
        has_kp = Q(kp_photo_url__isnull=False) & ~Q(kp_photo_url='')
        tmdb_done = Q(is_photo_fetched=True)
        waiting_shows = (
            Show.objects.filter(kinopoisk_url__isnull=False, ext_rating__isnull=True)
            .exclude(kinopoisk_url='')
            .exclude(kinopoisk_url__endswith='/film/0')
        )
        kp_waiting = Q(id__in=ShowCrew.objects.filter(show__in=waiting_shows).values('person_id'))
        photo_filters = {
            'has_tmdb': has_tmdb,
            'kp': has_kp & ~has_tmdb,
            'tmdb_none': tmdb_done & ~has_tmdb,
            'kp_none': ~has_kp & ~kp_waiting,
            'tmdb_wait': ~(tmdb_done | has_tmdb),
            'kp_wait': kp_waiting & ~has_kp,
            'all_none': tmdb_done & ~(has_tmdb | has_kp) & ~kp_waiting,
        }
        return queryset.filter(photo_filters.get(value, Q(pk__in=[])))

    if metric in {'professions_stats', 'en_professions_stats'}:
        language = 'en' if metric == 'en_professions_stats' else 'ru'
        person_ids = get_profession_persons_list(value, language).values('id')
        return queryset.filter(id__in=person_ids)

    return queryset


class MetricCountPaginator(Paginator):
    def __init__(self, object_list, per_page, expected_count, **kwargs):
        super().__init__(object_list, per_page, **kwargs)
        self.expected_count = expected_count

    @property
    def count(self):
        return self.expected_count


class PersonProfessionFilter(admin.SimpleListFilter):
    title = 'Profession (RU)'
    parameter_name = 'profession_norm'

    def lookups(self, request, model_admin):
        return [(k, k) for k in PROFESSIONS_MAPPING_RU.keys()] + [('Неизвестно', 'Неизвестно')]

    def queryset(self, request, queryset):
        val = self.value()
        if val == 'Неизвестно':
            # Исключаем людей, у которых есть хоть одна распознанная роль в любом из полей
            return queryset.exclude(
                Q(showcrew__profession__in=RAW_TO_NORMALIZED_RU.keys())
                | Q(showcrew__en_profession__in=RAW_TO_NORMALIZED_EN.keys())
            ).distinct()

        if val:
            # Находим эквивалентную EN роль для RU фильтра
            en_val = PROFESSION_TRANS_MAP.get(val)
            q_filter = Q(showcrew__profession__in=PROFESSIONS_MAPPING_RU.get(val, [val]))
            if en_val:
                q_filter |= Q(
                    showcrew__en_profession__in=PROFESSIONS_MAPPING_EN.get(en_val, [en_val])
                )

            return queryset.filter(q_filter).distinct()
        return queryset


class PersonEnProfessionFilter(admin.SimpleListFilter):
    title = 'Profession (EN)'
    parameter_name = 'en_profession_norm'

    def lookups(self, request, model_admin):
        return [(k, k) for k in PROFESSIONS_MAPPING_EN.keys()] + [('Неизвестно', 'Неизвестно')]

    def queryset(self, request, queryset):
        val = self.value()
        if val == 'Неизвестно':
            return queryset.exclude(
                Q(showcrew__profession__in=RAW_TO_NORMALIZED_RU.keys())
                | Q(showcrew__en_profession__in=RAW_TO_NORMALIZED_EN.keys())
            ).distinct()

        if val:
            # Находим эквивалентную RU роль для EN фильтра
            ru_val = next((k for k, v in PROFESSION_TRANS_MAP.items() if v == val), None)
            q_filter = Q(showcrew__en_profession__in=PROFESSIONS_MAPPING_EN.get(val, [val]))
            if ru_val:
                q_filter |= Q(showcrew__profession__in=PROFESSIONS_MAPPING_RU.get(ru_val, [ru_val]))

            return queryset.filter(q_filter).distinct()
        return queryset


class MasterPersonFilter(admin.SimpleListFilter):
    title = 'Тип записи'
    parameter_name = 'is_master'

    def lookups(self, request, model_admin):
        return (
            ('yes', 'Основа'),
            ('no', 'Алиас'),
        )

    def queryset(self, request, queryset):
        if self.value() == 'yes':
            return queryset.filter(master_person__isnull=True)
        if self.value() == 'no':
            return queryset.filter(master_person__isnull=False)
        return queryset


class PersonAdminForm(forms.ModelForm):
    clear_tmdb_photo = forms.BooleanField(required=False, label='Очистить ссылку TMDB')
    clear_kp_photo = forms.BooleanField(required=False, label='Очистить ссылку Кинопоиск')

    def clean(self):
        cleaned = super().clean()
        master = cleaned.get('master_person')
        if not master:
            return cleaned
        from copy import copy
        from app.services.verified_person_merge import validate_person_merge

        if self.instance.pk and self.instance.master_person_id == master.pk:
            return cleaned
        if master.pk == self.instance.pk or master.master_person_id:
            self.add_error('master_person', 'Выберите основную запись без родителя.')
            return cleaned
        if self.instance.pk and Person.objects.filter(master_person_id=self.instance.pk).exists():
            self.add_error('master_person', 'Для записи с дочерними связями используйте действие объединения.')
            return cleaned
        candidate = copy(self.instance)
        for field in ('kinopoisk_person_id', 'kp_photo_url', 'tmdb_id'):
            if field in cleaned:
                setattr(candidate, field, cleaned[field])
        try:
            validate_person_merge(master, candidate)
            if candidate.tmdb_id and Person.objects.filter(master_person_id=master.pk, tmdb_id__isnull=False).exclude(
                pk=candidate.pk
            ).exclude(tmdb_id=candidate.tmdb_id).exists():
                raise ValueError('В группе обнаружены разные TMDB ID.')
        except ValueError as exc:
            self.add_error('master_person', str(exc))
        return cleaned

    class Meta:
        model = Person
        fields = '__all__'


class RejectedPersonPhotoInline(admin.TabularInline):
    model = RejectedPersonPhoto
    extra = 0
    readonly_fields = ('created_at', 'updated_at')


@admin.register(Person, site=admin_site)
class PersonAdmin(BaseNameAdmin):
    form = PersonAdminForm
    inlines = [PersonShowCrewInline, RejectedPersonPhotoInline]
    list_display = (
        'name',
        'get_photo_display',
        'en_name',
        'get_master_link',
        'get_id_copyable',
        'get_ru_profession',
        'get_en_profession',
        'get_is_photo_fetched',
        'created_at',
        'updated_at',
    )
    list_display_links = ('name',)
    list_filter = (
        MetricParamFilter,
        MetricValueParamFilter,
        MetricSourceParamFilter,
        MasterPersonFilter,
        PhotoSourceFilter,
        'is_photo_fetched',
        PersonEnProfessionFilter,
        PersonProfessionFilter,
        'showcrew__show__type',
    )
    search_fields = ('name', 'en_name', 'tmdb_photo_url', 'kp_photo_url')
    readonly_fields = BaseNameAdmin.readonly_fields + (
        'get_photo_display',
        'get_master_link',
        'refetch_photo_button',
        'related_genres',
        'related_countries',
        'user_stats',
        'get_aliases',
    )
    raw_id_fields = ('master_person',)
    ordering = ('-updated_at',)
    actions = ['action_merge_persons']

    def get_ordering(self, request):
        if request.GET.get('metric') == 'duplicate_photo_urls':
            field = 'tmdb_photo_url' if 'TMDB' in request.GET.get('source', '') else 'kp_photo_url'
            return (field, 'id')
        return super().get_ordering(request)

    fieldsets = (
        (None, {'fields': ('name', 'en_name', 'master_person')}),
        (
            'Metadata & Photos',
            {
                'fields': (
                    'get_photo_display',
                    'tmdb_id',
                    'kinopoisk_person_id',
                    'tmdb_photo_url',
                    'clear_tmdb_photo',
                    'kp_photo_url',
                    'clear_kp_photo',
                    'is_photo_fetched',
                    'refetch_photo_button',
                ),
            },
        ),
        (
            'Statistics & Relations',
            {
                'fields': (
                    'get_aliases',
                    'user_stats',
                    'related_genres',
                    'related_countries',
                ),
            },
        ),
        (
            'Dates',
            {
                'fields': ('created_at', 'updated_at'),
                'classes': ('collapse',),
            },
        ),
    )

    @admin.display(description='ID', ordering='id')
    def get_id_copyable(self, obj):
        return format_html(
            '<div style="display: flex; align-items: center; gap: 6px;">'
            '<span style="font-family: ui-monospace, monospace; font-weight: 700; '
            'color: var(--body-fg); '
            'background: var(--darkened-bg); padding: 2px 6px; border-radius: 4px; '
            'border: 1px solid var(--border-color); font-size: 11px; '
            'letter-spacing: 0.5px;">{0}</span>'
            '<a href="javascript:void(0)" title="Копировать ID" '
            'style="display: inline-flex; align-items: center; justify-content: center; '
            'width: 26px; height: 26px; '
            'background: var(--secondary); border: 1px solid var(--border-color); '
            'border-radius: 4px; '
            'color: var(--link-fg); transition: all 0.2s ease;" '
            "onclick=\"navigator.clipboard.writeText('{0}'); "
            "const icon = this.querySelector('.material-icons'); "
            "icon.innerText = 'check'; this.style.borderColor = 'var(--accent)'; "
            "this.style.color = 'var(--accent)'; "
            "setTimeout(() => {{ icon.innerText = 'content_copy'; "
            "this.style.borderColor = ''; this.style.color = ''; }}, 1500); "
            'return false;">'
            '<span class="material-icons" style="font-size: 16px;">content_copy</span>'
            '</a>'
            '</div>',
            obj.id,
        )

    def get_paginator(self, request, queryset, per_page, orphans=0, allow_empty_first_page=True):
        metric = request.GET.get('metric')
        if metric in {
            'duplicate_photo_urls',
            'total_persons_by_show_type',
            'persons_avatar_stats',
            'professions_stats',
            'en_professions_stats',
            'unused_persons',
        }:
            expected_count = self._metric_expected_count(request, metric)
            if expected_count is not None:
                return MetricCountPaginator(
                    queryset,
                    per_page,
                    expected_count,
                    orphans=orphans,
                    allow_empty_first_page=allow_empty_first_page,
                )
        return super().get_paginator(
            request,
            queryset,
            per_page,
            orphans=orphans,
            allow_empty_first_page=allow_empty_first_page,
        )

    @staticmethod
    def _metric_expected_count(request, metric):
        snapshot = SiteMetric.objects.filter(key='global_snapshot').order_by('-created_at').first()
        if not snapshot:
            return None

        value = request.GET.get('value', '')
        if metric == 'total_persons_by_show_type':
            value = SHOW_TYPE_DISPLAY_RU.get(value, value)
        elif metric == 'duplicate_photo_urls':
            value = 'TMDB дубликаты' if 'TMDB' in request.GET.get('source', '') else 'KP дубликаты'
        elif metric == 'persons_avatar_stats':
            value = {
                'has_tmdb': 'Есть фото (TMDB)',
                'kp': 'Есть фото (KP)',
                'tmdb_none': 'TMDB не найдено',
                'kp_none': 'KP не найдено',
                'tmdb_wait': 'В ожидании TMDB',
                'kp_wait': 'В ожидании KP',
                'all_none': 'Не найдено вообще',
            }.get(value, value)
        for entry in snapshot.data.get(metric, []):
            if (entry.get('name') or entry.get('type')) == value:
                return entry.get('collisions', entry.get('value'))
        if metric == 'unused_persons' and not request.GET.get('value'):
            entry = next(iter(snapshot.data.get(metric, [])), None)
            if entry:
                return entry.get('collisions', entry.get('value'))
        return None

    def save_model(self, request, obj, form, change):
        if obj.master_person_id == obj.id:
            obj.master_person = None

        if form.cleaned_data.get('clear_tmdb_photo'):
            obj.tmdb_photo_url = None

        if form.cleaned_data.get('clear_kp_photo'):
            obj.kp_photo_url = None

        if not obj.tmdb_photo_url:
            obj.tmdb_photo_url = None

        if not obj.kp_photo_url:
            obj.kp_photo_url = None

        if not obj.tmdb_photo_url and not obj.kp_photo_url:
            obj.is_photo_fetched = False

        super().save_model(request, obj, form, change)
        if {'master_person', 'tmdb_photo_url', 'kp_photo_url'} & set(form.changed_data):
            invalidate_duplicate_photo_urls_cache()
        if {'master_person', 'tmdb_id', 'tmdb_photo_url'} & set(form.changed_data):
            transaction.on_commit(
                lambda person_id=obj.pk: quarantine_tmdb_photo_conflicts(person_id)
            )

    def get_queryset(self, request):
        qs = super().get_queryset(request).select_related('master_person')

        # Упрощенные подзапросы без Case и сложной сортировки для повышения производительности
        sc_ru = (
            ShowCrew.objects.filter(person=OuterRef('pk'))
            .exclude(profession__isnull=True)
            .exclude(profession='')
            .order_by('id')
        )

        sc_en = (
            ShowCrew.objects.filter(person=OuterRef('pk'))
            .exclude(en_profession__isnull=True)
            .exclude(en_profession='')
            .order_by('id')
        )

        qs = qs.annotate(
            _primary_ru_prof=Subquery(sc_ru.values('profession')[:1]),
            _primary_en_prof=Subquery(sc_en.values('en_profession')[:1]),
        )
        metric = request.GET.get('metric')
        if metric:
            qs = _apply_person_metric_filter(qs, metric, request)
        return qs

    @admin.display(description='Тип / Мастер', ordering='master_person')
    def get_master_link(self, obj):
        if not obj.master_person_id or obj.master_person_id == obj.id:
            return format_html('<span style="color: #3498db; font-weight: bold;">⭐ Основа</span>')

        url = reverse('admin:app_person_change', args=[obj.master_person_id])
        return format_html(
            '<span style="opacity: 0.5;">Алиас ➜</span> <a href="{}"><b>{}</b></a>',
            url,
            obj.master_person.name,
        )

    @admin.action(description='Объединить выбранных (первый станет основным)')
    def action_merge_persons(self, request, queryset):
        persons = list(queryset.order_by('id'))
        if len(persons) < 2:
            self.message_user(
                request, 'Для объединения необходимо выбрать минимум 2 записи.', level='WARNING'
            )
            return

        master = persons[0]
        if master.master_person_id:
            master = master.master_person

        from app.services.verified_person_merge import merge_person_aliases

        try:
            count, master = merge_person_aliases(master.id, [p.id for p in persons])
        except ValueError as exc:
            self.message_user(request, str(exc), level='WARNING')
            return
        self.message_user(request, f'Успешно объединено {count} записей в мастера "{master.name}".')
    @admin.display(description='Алиасы (дубликаты)')
    def get_aliases(self, obj):
        aliases = obj.aliases.exclude(id=obj.id).all()
        if not aliases:
            return '-'
        html = '<ul>'
        for alias in aliases:
            url = reverse('admin:app_person_change', args=[alias.id])
            html += f'<li><a href="{url}">{alias.name}</a></li>'
        html += '</ul>'
        return format_html(html)

    def lookup_allowed(self, lookup, value, request):
        if lookup in {'metric', 'value', 'source'}:
            return True
        allowed_related = [
            'master_person__isnull',
            'showcrew__isnull',
            'showcrew__profession',
            'showcrew__en_profession',
            'showcrew__profession__exact',
            'showcrew__en_profession__exact',
            'showcrew__show__type',
            'showcrew__show__type__exact',
        ]
        if lookup in allowed_related:
            return True
        return super().lookup_allowed(lookup, value, request)

    @admin.display(description='Основная роль (RU)', ordering='_primary_ru_prof')
    def get_ru_profession(self, obj):
        val = obj._primary_ru_prof
        if not val:
            return '-'
        normalized = RAW_TO_NORMALIZED_RU.get(val, val)
        if normalized != val:
            return format_html('<b>{}</b> <small style="opacity:0.5">({})</small>', normalized, val)
        return normalized

    @admin.display(description='Основная роль (EN)', ordering='_primary_en_prof')
    def get_en_profession(self, obj):
        val = obj._primary_en_prof
        if not val:
            return '-'
        normalized = RAW_TO_NORMALIZED_EN.get(val, val)
        if normalized != val:
            return format_html('<b>{}</b> <small style="opacity:0.5">({})</small>', normalized, val)
        return normalized

    @admin.display(description='Sources', ordering='is_photo_fetched')
    def get_is_photo_fetched(self, obj):
        sources = []
        if obj.tmdb_photo_url:
            sources.append('<span style="color: #2ecc71;">TMDB</span>')
        if obj.kp_photo_url:
            sources.append('<span style="color: #d9db14;">KP</span>')

        if not sources:
            if obj.is_photo_fetched:
                return format_html('<span style="color: #e74c3c;">Не найдено</span>')
            return format_html('<span style="color: #95a5a6;">В ожидании</span>')

        return format_html(', '.join(sources))

    @admin.display(description='Photos (TMDB / KP)', ordering='tmdb_photo_url')
    def get_photo_display(self, obj):
        def _render_photo(url, label):
            if not url:
                return ''
            proxied_url = get_proxied_image_url(url)
            return format_html(
                '<div style="text-align: center; margin-right: 15px;">'
                '<img src="{}" style="width: 60px; height: 60px; border-radius: 50%; '
                'object-fit: cover; border: 2px solid var(--border-color, #ccc);" />'
                '<div style="font-size: 9px; font-weight: bold; margin-top: 3px; '
                'color: var(--body-fg, #666); text-transform: uppercase;">{}</div>'
                '</div>',
                proxied_url,
                label,
            )

        tmdb_block = _render_photo(obj.tmdb_photo_url, 'TMDB')
        kp_block = _render_photo(obj.kp_photo_url, 'KP')

        if not tmdb_block and not kp_block:
            return format_html(
                '<div style="width: 60px; height: 60px; border-radius: 50%; '
                'background: var(--secondary, #eee); display: flex; align-items: center; '
                'justify-content: center; text-align: center; color: var(--body-fg, #999); '
                'font-size: 10px; font-weight: bold; line-height: 1;">'
                'NO<br>PHOTO'
                '</div>'
            )

        return format_html(
            '<div style="display: flex; align-items: flex-start; padding: 5px 0;">{}{}</div>',
            tmdb_block,
            kp_block,
        )

    @admin.display(description='Actions')
    def refetch_photo_button(self, obj):
        if not obj.id:
            return '-'
        url = reverse('admin:person_refetch_photo', args=[obj.id])
        return format_html(
            '<a class="button" style="background-color: #3498db; color: white;" href="{}">'
            'Обновить из TMDB'
            '</a>',
            url,
        )

    @admin.display(description='User Stats (Shows watched)')
    def user_stats(self, obj):
        target_ids = [obj.id] + list(obj.aliases.values_list('id', flat=True))
        return _get_user_stats_html(Q(history__show__crew__id__in=target_ids))

    @admin.display(description='Genres')
    def related_genres(self, obj):
        target_ids = [obj.id] + list(obj.aliases.values_list('id', flat=True))
        return _get_related_items_html(
            Genre, Q(show__crew__id__in=target_ids), 'admin:app_genre_change'
        )

    @admin.display(description='Countries')
    def related_countries(self, obj):
        target_ids = [obj.id] + list(obj.aliases.values_list('id', flat=True))
        return _get_related_items_html(
            Country, Q(show__crew__id__in=target_ids), 'admin:app_country_change'
        )

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                '<int:object_id>/refetch-photo/',
                self.admin_site.admin_view(self.process_refetch_photo),
                name='person_refetch_photo',
            ),
        ]
        return custom_urls + urls

    def process_refetch_photo(self, request, object_id):
        obj = self.get_object(request, object_id)
        if obj:
            if fetch_person_photo_from_tmdb(obj):
                self.message_user(request, f'Фото для {obj.name} успешно обновлено.')
            else:
                self.message_user(request, 'Ошибка при обращении к API TMDB.', level='ERROR')
        return HttpResponseRedirect(reverse('admin:app_person_change', args=[object_id]))


class TelegramLogDirectionFilter(admin.SimpleListFilter):
    title = 'Direction'
    parameter_name = 'direction'

    def lookups(self, request, model_admin):
        return [('IN', 'Incoming'), ('OUT', 'Outgoing')]

    def queryset(self, request, queryset):
        if self.value() == 'IN':
            # Входящие события (Update) всегда имеют update_id
            return queryset.filter(raw_data__has_key='update_id')
        if self.value() == 'OUT':
            # Исходящие (Message) не имеют update_id
            return queryset.filter(raw_data__message_id__isnull=False).exclude(
                raw_data__has_key='update_id'
            )
        return queryset


class TelegramLogChatIdFilter(admin.SimpleListFilter):
    title = 'Chat ID'
    parameter_name = 'chat_id'

    def lookups(self, request, model_admin):
        qs = model_admin.get_queryset(request)

        chat_ids = (
            qs.exclude(_chat_id_sort__isnull=True)
            .values_list('_chat_id_sort', flat=True)
            .distinct()
            .order_by('_chat_id_sort')
        )

        known_channels = {}
        for setting_name, label in [
            ('HISTORY_CHANNEL_ID', 'Kinopub Views'),
            ('USER_MANAGEMENT_CHANNEL_ID', 'Kinopub Viewers'),
            ('CODES_CHANNEL_ID', 'Kinopub Codes'),
            ('DEV_CHANNEL_ID', 'Kinopub Dev Logs'),
        ]:
            val = getattr(settings, setting_name, None)
            if val is not None:
                known_channels[str(val)] = label

        int_chat_ids = []
        for cid in chat_ids:
            try:
                int_chat_ids.append(int(cid))
            except (ValueError, TypeError):
                pass

        view_users = {
            str(u.telegram_id): u for u in ViewUser.objects.filter(telegram_id__in=int_chat_ids)
        }

        unresolved = [
            str(cid)
            for cid in chat_ids
            if str(cid) not in known_channels and str(cid) not in view_users
        ]

        incoming_logs = {}
        if unresolved:
            inc_qs = qs.filter(
                _chat_id_sort__in=unresolved, raw_data__has_key='update_id'
            ).order_by('created_at')
            for log in inc_qs:
                cid_str = str(log._chat_id_sort)
                if cid_str not in incoming_logs:
                    incoming_logs[cid_str] = log

        result = []

        for chat_id in chat_ids:
            cid_str = str(chat_id)
            display_name = None

            if cid_str in known_channels:
                display_name = known_channels[cid_str]

            elif cid_str in view_users:
                user_obj = view_users[cid_str]
                if user_obj.username:
                    display_name = f'@{user_obj.username}'
                elif user_obj.name:
                    display_name = user_obj.name

            if not display_name and cid_str in incoming_logs:
                log = incoming_logs[cid_str]
                user = model_admin._get_from_user(log)
                if user:
                    if user.get('username'):
                        display_name = f'@{user["username"]}'
                    elif user.get('first_name'):
                        display_name = user['first_name']
                    elif user.get('title'):
                        display_name = user['title']

            if not display_name:
                log = qs.filter(_chat_id_sort=chat_id).first()
                if log:
                    user = model_admin._get_from_user(log)
                    if user:
                        if user.get('username'):
                            display_name = f'@{user["username"]}'
                        elif user.get('first_name'):
                            display_name = user['first_name']
                        elif user.get('title'):
                            display_name = user['title']

            if not display_name:
                display_name = '-'

            result.append((cid_str, f'{display_name} ({cid_str})'))

        return result

    def queryset(self, request, queryset):
        if self.value():
            return queryset.filter(_chat_id_sort=self.value())
        return queryset


@admin.register(TelegramLog, site=admin_site)
class TelegramLogAdmin(admin.ModelAdmin):
    list_display = (
        'id',
        'get_direction',
        'get_username',
        'get_chat_id',
        'get_message_id',
        'get_content_info',
        'is_alive',
        'created_at',
    )
    list_filter = ('created_at', 'is_alive', TelegramLogDirectionFilter, TelegramLogChatIdFilter)

    search_fields = (
        'id',
        'raw_data__message__chat__id',
        'raw_data__callback_query__message__chat__id',
        'raw_data__my_chat_member__chat__id',
        'raw_data__chat__id',
        'raw_data__message__text',
        'raw_data__text',
        'raw_data__callback_query__data',
        'raw_data__message__message_id',
        'raw_data__message_id',
        'raw_data__message__from__username',
        'raw_data__callback_query__from__username',
    )

    fields = (
        'message_history',
        'formatted_raw_data',
        'is_alive',
        'delete_message_button',
        'created_at',
        'updated_at',
    )
    readonly_fields = (
        'message_history',
        'created_at',
        'updated_at',
        'formatted_raw_data',
        'is_alive',
        'delete_message_button',
    )

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        return qs.annotate(
            _direction_sort=Case(
                When(raw_data__has_key='update_id', then=Value(1)),
                default=Value(2),
                output_field=CharField(),
            ),
            _chat_id_sort=Coalesce(
                Cast(F('raw_data__message__chat__id'), CharField()),
                Cast(F('raw_data__callback_query__message__chat__id'), CharField()),
                Cast(F('raw_data__my_chat_member__chat__id'), CharField()),
                Cast(F('raw_data__chat__id'), CharField()),
                output_field=CharField(),
            ),
            _message_id_sort=Coalesce(
                Cast(F('raw_data__message__message_id'), CharField()),
                Cast(F('raw_data__callback_query__message__message_id'), CharField()),
                Cast(F('raw_data__message_id'), CharField()),
                output_field=CharField(),
            ),
        )

    def _get_raw_ids(self, obj):
        """Извлекает чистые ID чата и сообщения из raw_data."""
        data = obj.raw_data
        chat_id = None
        message_id = None

        if 'message' in data:
            chat_id = data['message'].get('chat', {}).get('id')
            message_id = data['message'].get('message_id')
        elif 'edited_message' in data:
            chat_id = data['edited_message'].get('chat', {}).get('id')
            message_id = data['edited_message'].get('message_id')
        elif 'callback_query' in data and 'message' in data['callback_query']:
            chat_id = data['callback_query']['message'].get('chat', {}).get('id')
            message_id = data['callback_query']['message'].get('message_id')
        elif 'chat_id' in data and 'message_id' in data:
            chat_id = data.get('chat_id')
            message_id = data.get('message_id')
        # Для исходящих запросов часто chat_id и message_id лежат в корне или payload
        elif (
            'chat' in data and 'id' in data['chat']
        ):  # Структура может отличаться в зависимости от API call
            chat_id = data['chat']['id']
            message_id = data.get('message_id')

        return chat_id, message_id

    @admin.display(description='Message History (Thread)')
    def message_history(self, obj):
        """Отображает хронологию событий, связанных с этим сообщением."""
        chat_id, message_id = self._get_raw_ids(obj)

        if not chat_id or not message_id:
            return 'Could not determine Chat ID or Message ID for grouping.'

        # Ищем все логи, связанные с этой парой chat_id + message_id
        # Учитываем различные варианты расположения ID в JSON
        related_logs = TelegramLog.objects.filter(
            Q(raw_data__message__chat__id=chat_id, raw_data__message__message_id=message_id)
            | Q(
                raw_data__edited_message__chat__id=chat_id,
                raw_data__edited_message__message_id=message_id,
            )
            | Q(
                raw_data__callback_query__message__chat__id=chat_id,
                raw_data__callback_query__message__message_id=message_id,
            )
            | Q(raw_data__chat_id=chat_id, raw_data__message_id=message_id)
        ).order_by('created_at')

        if not related_logs.exists():
            return 'No related history found.'

        html = """
        <table style="width: 100%; border-collapse: collapse; margin-bottom: 20px;">
            <thead>
                <tr style="background-color: #f5f5f5; text-align: left;">
                    <th style="padding: 8px; border: 1px solid #ddd;">Time</th>
                    <th style="padding: 8px; border: 1px solid #ddd;">Type</th>
                    <th style="padding: 8px; border: 1px solid #ddd;">User</th>
                    <th style="padding: 8px; border: 1px solid #ddd;">Content</th>
                    <th style="padding: 8px; border: 1px solid #ddd;">Link</th>
                </tr>
            </thead>
            <tbody>
        """

        for log in related_logs:
            data = log.raw_data
            event_type = 'Unknown'
            if 'message' in data:
                event_type = 'Message'
            elif 'edited_message' in data:
                event_type = 'Edit'
            elif 'callback_query' in data:
                event_type = 'Callback'
            elif 'deleted_business_messages' in data:
                event_type = 'Delete'
            elif 'chat_id' in data:
                event_type = 'Outgoing'  # Предположение для исходящих

            bg_style = 'background-color: #e8f5e9;' if log.id == obj.id else ''

            link = reverse('admin:app_telegramlog_change', args=[log.id])
            content_info = self.get_content_info(log)
            username = self.get_username(log)

            html += f"""
                <tr style="{bg_style}">
                    <td style="padding: 8px; border: 1px solid #ddd;">
                        {log.created_at.strftime('%Y-%m-%d %H:%M:%S')}
                    </td>
                    <td style="padding: 8px; border: 1px solid #ddd;">{event_type}</td>
                    <td style="padding: 8px; border: 1px solid #ddd;">{username}</td>
                    <td style="padding: 8px; border: 1px solid #ddd;">{content_info}</td>
                    <td style="padding: 8px; border: 1px solid #ddd;">
                        <a href="{link}">View Log #{log.id}</a>
                    </td>
                </tr>
            """

        html += '</tbody></table>'
        return format_html(html)

    def _get_from_user(self, obj):
        data = obj.raw_data
        if 'from_user' in data:
            return data['from_user']
        if 'message' in data:
            return data['message'].get('from_user')
        if 'edited_message' in data:
            return data['edited_message'].get('from_user')
        if 'callback_query' in data:
            return data['callback_query'].get('from_user')
        if 'my_chat_member' in data:
            return data['my_chat_member'].get('from_user')
        if 'chat' in data:
            return data['chat']
        return None

    @admin.display(description='Sender Username')
    def get_username(self, obj):
        user = self._get_from_user(obj)
        if not user:
            return '-'
        username = user.get('username')
        if not username:
            return '-'
        return f'@{username}'

    @admin.display(description='Direction', ordering='_direction_sort')
    def get_direction(self, obj):
        if obj.raw_data.get('update_id'):
            return format_html('<span style="color: green;">IN</span>')
        return format_html('<span style="color: grey;">OUT</span>')

    @admin.display(description='Chat ID', ordering='_chat_id_sort')
    def get_chat_id(self, obj):
        chat_id, _ = self._get_raw_ids(obj)
        return chat_id if chat_id else '-'

    @admin.display(description='Message ID', ordering='_message_id_sort')
    def get_message_id(self, obj):
        _, message_id = self._get_raw_ids(obj)
        return message_id if message_id else '-'

    @admin.display(description='Content')
    def get_content_info(self, obj):
        data = obj.raw_data
        text = ''
        prefix = ''

        if 'message' in data:
            msg = data['message']
            text = msg.get('text') or msg.get('caption') or ''
        elif 'edited_message' in data:
            prefix = '[EDIT] '
            msg = data['edited_message']
            text = msg.get('text') or msg.get('caption') or ''
        elif 'deleted_business_messages' in data:
            prefix = '[DEL] '
            ids = data['deleted_business_messages'].get('message_ids', [])
            text = f'IDs: {ids}'
        elif 'callback_query' in data:
            prefix = '[CB] '
            text = data['callback_query'].get('data', '')
        elif 'my_chat_member' in data:
            prefix = '[Status] '
            text = data['my_chat_member'].get('new_chat_member', {}).get('status', '')
        elif 'text' in data:
            text = data['text']

        if not text:
            content = '-'
        else:
            if len(text) > 50:
                text = text[:50] + '...'
            content = f'{prefix}{text}'

        if not obj.is_alive:
            return format_html(
                '<span style="opacity: 0.5; text-decoration: line-through;">{}</span>', content
            )
        return content

    @admin.display(description='Delete')
    def delete_message_button(self, obj):
        if not obj.is_alive:
            return '-'

        url = reverse('admin:app_telegramlog_change', args=[obj.id]) + '?_delete_api=1'
        return format_html(
            '<a class="button" style="background-color: #c0392b; color: white; '
            'padding: 4px 8px; border-radius: 4px;" href="{}">Delete</a>',
            url,
        )

    def change_view(self, request, object_id, form_url='', extra_context=None):
        if '_delete_api' in request.GET and object_id:
            try:
                obj = self.get_object(request, object_id)
                if obj and obj.is_alive:
                    chat_id, message_id = self._get_raw_ids(obj)

                    if chat_id and message_id:
                        TelegramSender().delete_message(chat_id, message_id)
                        obj.is_alive = False
                        obj.save(update_fields=['is_alive'])
                        self.message_user(request, 'Сообщение успешно удалено в Telegram.')
                    else:
                        self.message_user(
                            request, 'Не удалось определить Chat ID или Message ID.', level='ERROR'
                        )
                else:
                    self.message_user(
                        request, 'Сообщение уже удалено или не найдено.', level='WARNING'
                    )
            except Exception as e:
                self.message_user(request, f'Ошибка удаления: {e}', level='ERROR')

            return HttpResponseRedirect(request.path.split('?')[0])

        return super().change_view(request, object_id, form_url, extra_context)

    @admin.display(description='Data')
    def formatted_raw_data(self, obj):
        return format_html('<pre>{}</pre>', json.dumps(obj.raw_data, indent=2, ensure_ascii=False))

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return True


@admin.register(WebAppAnalyticsEvent, site=admin_site)
class WebAppAnalyticsEventAdmin(admin.ModelAdmin):
    list_display = ('created_at', 'user', 'event_type', 'route', 'target', 'duration_ms', 'session_id')
    list_filter = ('event_type', 'created_at')
    search_fields = ('route', 'target', 'session_id', 'user__telegram_id', 'user__username')
    readonly_fields = tuple(field.name for field in WebAppAnalyticsEvent._meta.fields)
    list_select_related = ('user',)
    date_hierarchy = 'created_at'
    list_per_page = 100

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(SharedStat, site=admin_site)
class SharedStatAdmin(admin.ModelAdmin):
    list_display = ('id', 'created_at')
    readonly_fields = ('id', 'created_at', 'updated_at', 'formatted_data')

    @admin.display(description='Data')
    def formatted_data(self, obj):
        return format_html('<pre>{}</pre>', json.dumps(obj.data, indent=2, ensure_ascii=False))


@admin.register(TaskRun, site=admin_site)
class TaskRunAdmin(admin.ModelAdmin):
    list_display = ('command', 'status', 'created_at', 'updated_at')
    list_filter = ('status', 'command', 'created_at')
    search_fields = ('command', 'arguments', 'output', 'error_message')
    readonly_fields = (
        'command',
        'arguments',
        'status',
        'output',
        'error_message',
        'celery_task_id',
        'created_at',
        'updated_at',
    )

    def has_add_permission(self, request):
        return False


@admin.register(UserRating, site=admin_site)
class UserRatingAdmin(admin.ModelAdmin):
    list_display = ('user', 'show', 'season_number', 'episode_number', 'rating', 'updated_at')
    list_filter = ('rating', 'updated_at')
    search_fields = ('user__name', 'user__username', 'show__title', 'show__original_title')
    autocomplete_fields = ('user', 'show')
    readonly_fields = ('created_at', 'updated_at')

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('user', 'show')


@admin.register(ExternalRating, site=admin_site)
class ExternalRatingAdmin(admin.ModelAdmin):
    list_display = ('show', 'kp', 'imdb', 'tmdb', 'updated_at')
    search_fields = ('show__title', 'show__original_title')
    autocomplete_fields = ('show',)
    readonly_fields = ('created_at', 'updated_at')

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('show')


class ShowCrewProfessionFilter(admin.SimpleListFilter):
    title = 'Profession (RU)'
    parameter_name = 'profession_norm'

    def lookups(self, request, model_admin):
        return [(k, k) for k in PROFESSIONS_MAPPING_RU.keys()]

    def queryset(self, request, queryset):
        val = self.value()
        if val:
            return queryset.filter(profession__in=PROFESSIONS_MAPPING_RU.get(val, [val]))
        return queryset


class ShowCrewEnProfessionFilter(admin.SimpleListFilter):
    title = 'Profession (EN)'
    parameter_name = 'en_profession_norm'

    def lookups(self, request, model_admin):
        return [(k, k) for k in PROFESSIONS_MAPPING_EN.keys()]

    def queryset(self, request, queryset):
        val = self.value()
        if val:
            return queryset.filter(en_profession__in=PROFESSIONS_MAPPING_EN.get(val, [val]))
        return queryset


@admin.register(ShowCrew, site=admin_site)
class ShowCrewAdmin(admin.ModelAdmin):
    list_display = (
        'show',
        'person',
        'get_profession',
        'profession',
        'get_en_profession',
        'en_profession',
        'created_at',
    )
    search_fields = (
        'show__title',
        'show__original_title',
        'person__name',
        'profession',
        'en_profession',
    )
    list_filter = (ShowCrewProfessionFilter, ShowCrewEnProfessionFilter)
    autocomplete_fields = ('show', 'person')
    readonly_fields = ('get_norm_ru', 'get_norm_en', 'created_at', 'updated_at')

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        return qs.select_related('show', 'person')

    @admin.display(description='Роль (RU)', ordering='profession')
    def get_profession(self, obj):
        return obj.normalized_profession

    @admin.display(description='Роль (EN)', ordering='en_profession')
    def get_en_profession(self, obj):
        return obj.normalized_en_profession

    @admin.display(description='Итоговое отображение (RU)')
    def get_norm_ru(self, obj):
        return obj.normalized_profession

    @admin.display(description='Итоговое отображение (EN)')
    def get_norm_en(self, obj):
        return obj.normalized_en_profession


@admin.register(HealthMetricReview, site=admin_site)
class HealthMetricReviewAdmin(admin.ModelAdmin):
    list_display = ('kind', 'subject', 'reason', 'reviewed_at')
    list_filter = ('kind', 'reason')
    search_fields = ('subject', 'reason')
    readonly_fields = ('kind', 'subject', 'fingerprint', 'reviewed_at')

    def has_add_permission(self, request):
        return False


@admin.register(SiteMetric, site=admin_site)
class SiteMetricAdmin(admin.ModelAdmin):
    list_display = ('key', 'created_at')
    list_filter = ('key', 'created_at')
    readonly_fields = ('key', 'data', 'created_at', 'updated_at')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(PostgresQuerySample, site=admin_site)
class PostgresQuerySampleAdmin(admin.ModelAdmin):
    list_display = (
        'sampled_at',
        'database_name',
        'user_name',
        'query_id',
        'calls',
        'execution_time_ms',
        'shared_blks_read',
        'temp_blks_written',
    )
    list_filter = ('database_name', 'user_name', 'is_toplevel', 'sampled_at')
    search_fields = ('query', 'query_id')
    readonly_fields = tuple(field.name for field in PostgresQuerySample._meta.fields)
    ordering = ('-sampled_at',)
    show_full_result_count = False

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(PostgresLoadSample, site=admin_site)
class PostgresLoadSampleAdmin(admin.ModelAdmin):
    list_display = ('sampled_at',)
    readonly_fields = ('sampled_at', 'metrics')
    ordering = ('-sampled_at',)
    show_full_result_count = False

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


class WishlistItemInline(admin.TabularInline):
    model = WishlistItem
    extra = 0
    autocomplete_fields = ('show',)


@admin.register(WishlistFolder, site=admin_site)
class WishlistFolderAdmin(admin.ModelAdmin):
    list_display = ('name', 'user', 'get_items_count', 'sort_order', 'get_is_active', 'created_at')
    list_filter = ('is_deleted',)
    search_fields = ('name', 'user__username', 'user__name')
    autocomplete_fields = ('user',)
    inlines = [WishlistItemInline]
    ordering = ('user', 'sort_order')
    readonly_fields = ('created_at', 'updated_at', 'folder_preview')
    change_form_template = 'admin/wishlistfolder_change_form.html'

    fieldsets = (
        (None, {'fields': ('user', 'name', 'is_deleted')}),
        ('Оформление', {'fields': ('icon', 'color', 'sort_order')}),
        (
            'Содержимое папки',
            {
                'fields': ('folder_preview',),
                'description': 'Интерактивный предпросмотр содержимого из WebApp',
            },
        ),
        ('Даты', {'fields': ('created_at', 'updated_at'), 'classes': ('collapse',)}),
    )

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related('user')
            .annotate(items_count=Count('items', filter=Q(items__is_active=True)))
        )

    @admin.display(description='Items', ordering='items_count')
    def get_items_count(self, obj):
        return obj.items_count

    @admin.display(description='Активна', boolean=True, ordering='is_deleted')
    def get_is_active(self, obj):
        return not obj.is_deleted

    @admin.display(description='Предпросмотр')
    def folder_preview(self, obj):
        if not obj.id:
            return 'Сохраните папку, чтобы увидеть содержимое.'

        width = obj.user.screen_width or 500
        height = obj.user.screen_height or 844
        is_default = obj.user.screen_width is None

        context = {'obj': obj, 'width': width, 'height': height, 'is_default': is_default}
        return mark_safe(render_to_string('admin/wishlistfolder_preview.html', context))


@admin.register(CasinoSpin, site=admin_site)
class CasinoSpinAdmin(admin.ModelAdmin):
    list_display = ('user', 'show', 'get_is_active', 'created_at')
    list_filter = ('created_at',)
    search_fields = ('user__username', 'user__name', 'show__title', 'show__original_title')
    autocomplete_fields = ('user', 'show')
    readonly_fields = ('created_at', 'updated_at')

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('user', 'show')

    @admin.display(description='Активна', boolean=True, ordering='is_deleted')
    def get_is_active(self, obj):
        return not obj.is_deleted


@admin.register(WishlistItem, site=admin_site)
class WishlistItemAdmin(admin.ModelAdmin):
    list_display = (
        'show',
        'folder',
        'user',
        'is_active',
        'include_in_stats',
        'sort_order',
        'created_at',
    )
    list_filter = ('is_active', 'include_in_stats')
    search_fields = (
        'show__title',
        'show__original_title',
        'user__username',
        'user__name',
        'folder__name',
    )
    autocomplete_fields = ('user', 'folder', 'show')
    readonly_fields = ('created_at', 'updated_at')

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('show', 'folder', 'user')


@admin.register(MutedShowNotification, site=admin_site)
class MutedShowNotificationAdmin(admin.ModelAdmin):
    list_display = ('user', 'show', 'is_active', 'created_at', 'updated_at')
    list_filter = ('is_active',)
    search_fields = ('user__username', 'user__name', 'show__title', 'show__original_title')
    autocomplete_fields = ('user', 'show')
    readonly_fields = ('created_at', 'updated_at')

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('user', 'show')


@admin.register(RejectedPersonPhoto, site=admin_site)
class RejectedPersonPhotoAdmin(admin.ModelAdmin):
    list_display = ('person', 'photo_url_link', 'created_at', 'updated_at')
    autocomplete_fields = ('person',)
    search_fields = ('person__name', 'photo_url')
    readonly_fields = ('created_at', 'updated_at')

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('person')

    @admin.display(description='Photo URL')
    def photo_url_link(self, obj):
        return format_html('<a href="{0}" target="_blank">{0}</a>', obj.photo_url)


@admin.register(TelegramBackup, site=admin_site)
class TelegramBackupAdmin(admin.ModelAdmin):
    list_display = ('source_filename', 'created_at', 'size_bytes', 'part_count', 'status')
    list_filter = ('status', 'created_at')
    search_fields = ('source_filename', 'id')
    readonly_fields = ('id', 'created_at', 'updated_at')


class RuntimeSettingVisibilityFilter(admin.SimpleListFilter):
    title = 'value visibility'
    parameter_name = 'is_secret'

    def lookups(self, request, model_admin):
        return (
            ('1', 'Secret values'),
            ('0', 'Non-secret values'),
        )

    def queryset(self, request, queryset):
        if self.value() == '1':
            return queryset.filter(is_secret=True)
        if self.value() == '0':
            return queryset.filter(is_secret=False)
        return queryset


@admin.register(RuntimeSetting, site=admin_site)
class RuntimeSettingAdmin(admin.ModelAdmin):
    change_list_template = 'admin/runtime_setting_change_list.html'
    list_display = ('key', 'value_type', 'is_secret', 'updated_at')
    list_filter = ('value_type', RuntimeSettingVisibilityFilter)
    search_fields = ('key', 'description')
    ordering = ('key',)
    list_per_page = 200
    readonly_fields = ('updated_at',)
    fieldsets = (
        (
            'Setting',
            {
                'fields': (
                    'key',
                    'production_value',
                    'development_value',
                    'value_type',
                    'is_secret',
                )
            },
        ),
        ('Metadata', {'fields': ('description', 'updated_at')}),
    )

    def get_urls(self):
        custom_urls = [
            path(
                'reveal/<int:object_id>/',
                self.admin_site.admin_view(self.reveal_value),
                name='reveal_value',
            )
        ]
        return custom_urls + super().get_urls()

    def changelist_view(self, request, extra_context=None):
        response = super().changelist_view(request, extra_context=extra_context)
        context = getattr(response, 'context_data', None)
        if context is None:
            return response

        changelist = context.get('cl')
        groups = {}
        if changelist is not None:
            for setting in changelist.queryset.order_by('key'):
                edit_url = reverse('admin:app_runtimesetting_change', args=(setting.pk,))
                group = {
                    'key': setting.key,
                    'description': setting.description,
                    'value_type': setting.get_value_type_display(),
                    'is_secret': setting.is_secret,
                    'edit_url': edit_url,
                }
                values = {
                    environment: setting.value_for_environment(environment)
                    for environment in ('PROD', 'DEV')
                }
                group['values_match'] = values['PROD'] == values['DEV']
                for label, environment in (('local', 'DEV'), ('production', 'PROD')):
                    value = values[environment]
                    group[label] = {
                        'value': '' if setting.is_secret else value,
                        'is_secret': setting.is_secret,
                        'has_value': bool(value),
                        'reveal_url': (
                            reverse('admin:reveal_value', args=(setting.pk,))
                            + f'?environment={environment}'
                        ),
                    }
                groups[setting.key] = group

        context['runtime_setting_groups'] = list(groups.values())
        return response

    def reveal_value(self, request, object_id):
        if request.method != 'GET':
            return JsonResponse({'error': 'Method not allowed'}, status=405)
        if not request.user.is_superuser:
            return JsonResponse({'error': 'Permission denied'}, status=403)

        setting = get_object_or_404(RuntimeSetting, pk=object_id)
        if not setting.is_secret:
            return JsonResponse({'error': 'This setting is not secret'}, status=400)

        environment = request.GET.get('environment', 'PROD')
        if environment not in {'DEV', 'PROD'}:
            return JsonResponse({'error': 'Invalid environment'}, status=400)
        response = JsonResponse({'value': setting.value_for_environment(environment)})
        response['Cache-Control'] = 'private, no-store'
        return response

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        from app.runtime_bootstrap import export_runtime_bootstrap_files

        export_runtime_bootstrap_files(settings.ENVIRONMENT)

    def delete_model(self, request, obj):
        super().delete_model(request, obj)
        from app.runtime_bootstrap import export_runtime_bootstrap_files

        export_runtime_bootstrap_files(settings.ENVIRONMENT)

    def delete_queryset(self, request, queryset):
        super().delete_queryset(request, queryset)
        from app.runtime_bootstrap import export_runtime_bootstrap_files

        export_runtime_bootstrap_files(settings.ENVIRONMENT)

    def has_add_permission(self, request):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser


@admin.register(TelegramBackupPart, site=admin_site)
class TelegramBackupPartAdmin(admin.ModelAdmin):
    list_display = ('backup', 'part_number', 'size_bytes', 'message_id')
    list_filter = ('backup',)
    search_fields = ('filename', 'file_id')
    readonly_fields = ('backup', 'part_number', 'filename', 'size_bytes', 'sha256', 'message_id', 'file_id', 'file_unique_id')
