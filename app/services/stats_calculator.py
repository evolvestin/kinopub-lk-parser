import calendar
import logging
from collections import defaultdict
from datetime import date, timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import (
    Avg,
    Case,
    Count,
    F,
    Max,
    Min,
    OuterRef,
    Q,
    Subquery,
    Sum,
    When,
)
from django.db.models.functions import (
    Coalesce,
    ExtractMonth,
    ExtractWeekDay,
    ExtractYear,
    TruncMonth,
)
from django.utils import timezone

from app.models import (
    CasinoSpin,
    Person,
    Show,
    ShowDuration,
    UserRating,
    ViewHistory,
    ViewUser,
    ViewUserGroup,
    WishlistItem,
    UserStatsAggregate,
)
from shared.constants import (
    ACTOR_ROLES,
    DIRECTOR_ROLES,
    PROFESSIONS_MAPPING_EN,
    PROFESSIONS_MAPPING_RU,
    RAW_TO_NORMALIZED_COUNTRY,
    RAW_TO_NORMALIZED_GENRE,
    SERIES_TYPES,
    WRITER_ROLES,
    UserRole,
)
from shared.formatters import format_duration, format_precision_date
from shared.media import build_poster_url

logger = logging.getLogger(__name__)


def _has_legacy_series_ranking(payload):
    return any(
        item.get('count_unit') != 'episodes'
        for category in ('actors', 'directors', 'writers')
        for item in (payload.get(category) or {}).get('series', [])
    )


def _stats_aggregate_identity(user, scope, year):
    return {'user': user, 'scope': scope, 'year': year}


def _split_user_stats_materialization(scope, payload):
    """Keep computed aggregates separate from the detailed history projection."""
    details = {}
    aggregates = dict(payload)
    for key in ('history_movies', 'history_episodes', 'wishlist_watched_items'):
        if key in aggregates:
            details[key] = aggregates.pop(key)
    ratings = aggregates.get('ratings')
    if ratings:
        ratings = dict(ratings)
        details['ratings_history'] = ratings.pop('history', [])
        aggregates['ratings'] = ratings
    if scope == UserStatsAggregate.SCOPE_GROUP:
        for key in ('history_movies', 'history_episodes'):
            if key in aggregates:
                details[key] = aggregates.pop(key)
    return aggregates, details


def _join_user_stats_materialization(aggregates, details):
    result = dict(aggregates)
    result.update(details)
    ratings_history = result.pop('ratings_history', [])
    if 'ratings' in result:
        result['ratings'] = dict(result['ratings'])
        result['ratings']['history'] = ratings_history
    return result


def queue_user_stats_aggregate_refresh(user_id, scope, year):
    refresh_key = f'user_stats_aggregate_refresh:{user_id}:{scope}:{year or "all"}'
    if not cache.add(refresh_key, True, timeout=900):
        return False
    try:
        from celery import current_app

        current_app.send_task(
            'app.tasks.refresh_user_stats_aggregate_task',
            kwargs={'user_id': user_id, 'scope': scope, 'year': year},
            queue='metrics',
            expires=600,
        )
    except Exception:
        cache.delete(refresh_key)
        logger.exception('Could not queue user stats aggregate refresh for user %s', user_id)
        return False
    return True


def load_user_stats_aggregate_periods(user, periods):
    """Load requested ready periods in one indexed query, queue missing rows."""
    normalized = []
    for period in periods:
        if period in (None, 'all', '0', 0):
            value = None
        else:
            try:
                value = int(str(period).split('-')[0])
            except (TypeError, ValueError):
                continue
        if value not in normalized:
            normalized.append(value)

    query = UserStatsAggregate.objects.filter(
        user=user, scope=UserStatsAggregate.SCOPE_PERSONAL
    )
    year_values = [value for value in normalized if value is not None]
    period_filter = Q(year__in=year_values)
    if None in normalized:
        period_filter |= Q(year__isnull=True)
    rows = list(
        query.filter(period_filter).values('year', 'ready', 'dirty', 'aggregates', 'details')
    )
    rows_by_year = {row['year']: row for row in rows}
    pending = []
    result = {}
    for year in normalized:
        row = rows_by_year.get(year)
        key = 'all' if year is None else str(year)
        if row is None or not row['ready'] or row['dirty']:
            queue_user_stats_aggregate_refresh(
                user.id, UserStatsAggregate.SCOPE_PERSONAL, year
            )
            pending.append(key)
            continue
        aggregates = _upgrade_series_rankings(row['aggregates'], user, UserStatsAggregate.SCOPE_PERSONAL, year)
        result[key] = _join_user_stats_materialization(aggregates, row['details'])
    return result, pending


def mark_user_stats_aggregates_dirty(user_id, year=None):
    aggregates = UserStatsAggregate.objects.filter(user_id=user_id)
    if year is not None:
        aggregates = aggregates.filter(Q(year=year) | Q(year__isnull=True))
    existing_periods = set(aggregates.values_list('scope', 'year'))
    affected_years = {period_year for _, period_year in existing_periods}
    if year is not None:
        affected_years.update((year, None))
    else:
        affected_years.add(None)

    scopes = {scope for scope, _ in existing_periods}
    scopes.add(UserStatsAggregate.SCOPE_PERSONAL)
    if ViewUserGroup.objects.filter(users__id=user_id).exists():
        scopes.add(UserStatsAggregate.SCOPE_GROUP)

    for scope in scopes:
        for period_year in affected_years:
            identity = {'user_id': user_id, 'scope': scope, 'year': period_year}
            aggregate, created = UserStatsAggregate.objects.get_or_create(
                **identity,
                defaults={'ready': False, 'dirty': True, 'dirty_version': 1},
            )
            if not created:
                UserStatsAggregate.objects.filter(pk=aggregate.pk).update(
                    dirty=True, dirty_version=F('dirty_version') + 1
                )
            transaction.on_commit(
                lambda user_id=user_id, scope=scope, period_year=period_year: (
                    queue_user_stats_aggregate_refresh(user_id, scope, period_year)
                )
            )


def _get_stats_aggregate_response(user, scope, year, force=False):
    query = UserStatsAggregate.objects.filter(**_stats_aggregate_identity(user, scope, year))
    if force:
        query = query.only('id', 'ready', 'dirty', 'dirty_version')
    snapshot = query.first()
    if snapshot is None:
        return None, 0, False
    if not snapshot.ready:
        if not force:
            queue_user_stats_aggregate_refresh(user.id, scope, year)
        return None, snapshot.dirty_version, False
    if snapshot.dirty and not force:
        queue_user_stats_aggregate_refresh(user.id, scope, year)
    if force:
        return None, snapshot.dirty_version, True
    aggregates = _upgrade_series_rankings(snapshot.aggregates, user, scope, year)
    if aggregates is not snapshot.aggregates:
        UserStatsAggregate.objects.filter(
            pk=snapshot.pk, dirty_version=snapshot.dirty_version, generated_at=snapshot.generated_at
        ).update(aggregates=aggregates)
    return (
        _join_user_stats_materialization(aggregates, snapshot.details),
        snapshot.dirty_version,
        True,
    )


def _save_stats_aggregate(user, scope, year, payload, dirty_version):
    identity = _stats_aggregate_identity(user, scope, year)
    aggregate_data, detail_data = _split_user_stats_materialization(scope, payload)
    snapshot = UserStatsAggregate.objects.filter(**identity).first()
    if snapshot is None:
        UserStatsAggregate.objects.create(
            **identity,
            aggregates=aggregate_data,
            details=detail_data,
            ready=True,
        )
        return
    snapshot.aggregates = aggregate_data
    snapshot.details = detail_data
    snapshot.generated_at = timezone.now()
    snapshot.dirty = snapshot.dirty_version != dirty_version
    snapshot.ready = True
    snapshot.save(update_fields=['aggregates', 'details', 'generated_at', 'ready', 'dirty'])


def _get_yearly_summary(base_qs, dur_qs, year=None):
    counts = base_qs.aggregate(
        total_views=Count('id'),
        total_episodes=Count('id', filter=Q(season_number__gt=0)),
        total_movies=Count('id', filter=Q(season_number=0) | Q(season_number__isnull=True)),
        unique_shows=Count('show_id', distinct=True),
        unique_series=Count('show_id', distinct=True, filter=Q(season_number__gt=0)),
        unique_movies=Count(
            'show_id', distinct=True, filter=Q(season_number=0) | Q(season_number__isnull=True)
        ),
        first_view=Min('view_date'),
        last_view=Max('view_date'),
        active_days=Count('view_date', distinct=True),
    )

    durs = dur_qs.aggregate(
        total_seconds=Sum('final_duration'),
        series_seconds=Sum('final_duration', filter=Q(season_number__gt=0)),
        movies_seconds=Sum(
            'final_duration', filter=Q(season_number=0) | Q(season_number__isnull=True)
        ),
    )

    total_seconds = durs['total_seconds'] or 0
    total_minutes = total_seconds // 60

    if year and str(year).isdigit():
        try:
            year_val = int(year)
            total_days_in_period = 366 if calendar.isleap(year_val) else 365
            if year_val == timezone.now().year:
                total_days_in_period = timezone.now().timetuple().tm_yday
        except (ValueError, TypeError):
            total_days_in_period = 1
    else:
        if counts['first_view'] and counts['last_view']:
            total_days_in_period = (counts['last_view'] - counts['first_view']).days + 1
        else:
            total_days_in_period = 1

    active_days = counts['active_days'] or 0
    activity_percent = (
        round((active_days / total_days_in_period) * 100, 1) if total_days_in_period else 0
    )
    daily_avg = round(total_minutes / total_days_in_period, 1) if total_days_in_period else 0

    monthly_stats = (
        base_qs.filter(date_precision__in=['exact', 'month'])
        .annotate(m=TruncMonth('view_date'))
        .values('m')
        .annotate(cnt=Count('id'))
        .order_by('-cnt')
        .first()
    )

    peak_month_data = None
    if monthly_stats and monthly_stats['m']:
        peak_month_date = monthly_stats['m']
        peak_dur = dur_qs.filter(
            view_date__year=peak_month_date.year,
            view_date__month=peak_month_date.month,
        ).aggregate(mins=Sum('final_duration') / 60)

        peak_month_data = {
            'month': peak_month_date.strftime('%Y-%m-%d'),
            'month_name': peak_month_date.strftime('%B'),
            'views_count': monthly_stats['cnt'],
            'total_minutes': int(peak_dur['mins'] or 0),
        }

    return {
        'total_seconds_watched': total_seconds,
        'total_minutes_watched': total_minutes,
        'duration_display': format_duration(total_seconds),
        'series_duration': format_duration(durs['series_seconds'] or 0),
        'movies_duration': format_duration(durs['movies_seconds'] or 0),
        'continuous_days': round(total_seconds / 86400, 1),
        'total_views': counts['total_views'] or 0,
        'total_episodes': counts['total_episodes'] or 0,
        'total_movies': counts['total_movies'] or 0,
        'unique_shows': counts['unique_shows'] or 0,
        'unique_series': counts['unique_series'] or 0,
        'unique_movies': counts['unique_movies'] or 0,
        'activity_percent': activity_percent,
        'daily_average_min': daily_avg,
        'period_label': str(year) if year and str(year).isdigit() else 'Все время',
        'first_view_date': counts['first_view'].strftime('%Y-%m-%d')
        if counts['first_view']
        else None,
        'last_view_date': counts['last_view'].strftime('%Y-%m-%d') if counts['last_view'] else None,
        'most_active_month': peak_month_data,
    }


def _poster_url(show, size='small'):
    """Build a poster URL from an already-loaded show row.

    Stats serialisation touches hundreds of history/rating rows. Calling the
    generic get_poster_url(show_id) there performs one extra SELECT per row.
    All callers in this module use querysets with select_related('show'), so
    the two fields needed to build the URL are already in memory.
    """
    return build_poster_url(show.kinopub_id, show.tmdb_poster_path, size)


def _series_rankings(base_qs):
    from app.services.person_episode_participation import global_episode_participation

    tops = global_episode_participation(history=base_qs, roles=('actor', 'director', 'writer'))
    ids = {sid for people in tops.values() for person in people for sid in person['show_ids']}
    titles = {sid: original or title for sid, title, original in Show.objects.filter(pk__in=ids)
              .values_list('pk', 'title', 'original_title')}
    result = {}
    for role, people in tops.items():
        result[role] = []
        for person in people:
            names = ', '.join(sorted({titles[sid] for sid in person['show_ids'] if sid in titles}))
            result[role].append({**person, 'count': person['episodes'], 'count_unit': 'episodes',
                                 'sub': names[:80] + ('...' if len(names) > 80 else '')})
    return result


def _upgrade_series_rankings(payload, user, scope, year):
    if not _has_legacy_series_ranking(payload):
        return payload
    if scope == UserStatsAggregate.SCOPE_GROUP:
        group = ViewUserGroup.objects.filter(users=user).first()
        history = ViewHistory.objects.filter(users__in=group.users.all(), is_checked=True) if group else None
    else:
        history = ViewHistory.objects.filter(users=user, is_checked=True)
    if year and history is not None:
        history = history.filter(view_date__year=year)
    rankings = _series_rankings(history) if history is not None else {}
    result = dict(payload)
    for category, role in (('actors', 'actor'), ('directors', 'director'), ('writers', 'writer')):
        result[category] = {**(result.get(category) or {}), 'series': rankings.get(role, [])}
    return result


def _get_favorites(base_qs, dur_qs):
    genres_raw = base_qs.filter(show__genres__isnull=False).values('show__genres__name', 'show_id')

    genre_shows = defaultdict(set)
    for g in genres_raw:
        raw_name = g['show__genres__name']
        norm = RAW_TO_NORMALIZED_GENRE.get(raw_name, raw_name)
        genre_shows[norm].add(g['show_id'])

    genre_durs_raw = (
        dur_qs.filter(show__genres__isnull=False)
        .values('show__genres__name')
        .annotate(m=Sum('final_duration'))
    )
    genre_mins_map = defaultdict(int)
    for gd in genre_durs_raw:
        raw_name = gd['show__genres__name']
        norm = RAW_TO_NORMALIZED_GENRE.get(raw_name, raw_name)
        genre_mins_map[norm] += int((gd['m'] or 0) / 60)

    genres = []
    total_mentions = sum(len(shows) for shows in genre_shows.values())
    sorted_genres = sorted(genre_shows.items(), key=lambda x: len(x[1]), reverse=True)[:20]

    for norm_name, show_ids in sorted_genres:
        genres.append(
            {
                'name': norm_name,
                'count': len(show_ids),
                'minutes': genre_mins_map[norm_name],
                'percentage': round((len(show_ids) / total_mentions * 100), 1)
                if total_mentions
                else 0,
                'show_ids': list(show_ids),
            }
        )

    series_tops = _series_rankings(base_qs)

    def get_person_top(professions, limit=5, mode='series'):
        if mode == 'series':
            role = {tuple(ACTOR_ROLES): 'actor', tuple(DIRECTOR_ROLES): 'director',
                    tuple(WRITER_ROLES): 'writer'}[tuple(professions)]
            return series_tops.get(role, [])[:limit]
        role_cond = Q(show__showcrew__profession__in=professions) | Q(
            show__showcrew__en_profession__in=professions
        )

        filtered_qs = base_qs
        if mode == 'series':
            filtered_qs = filtered_qs.filter(show__type__in=SERIES_TYPES)
        else:
            filtered_qs = filtered_qs.exclude(show__type__in=SERIES_TYPES)

        if professions == ACTOR_ROLES:
            dub_ru = PROFESSIONS_MAPPING_RU.get('Актёр дубляжа', [])
            dub_en = PROFESSIONS_MAPPING_EN.get('Dubbing actor', [])
            # Refer to the joined credit directly. Negating a reverse relation
            # otherwise generates correlated EXISTS subqueries for each row.
            filtered_qs = filtered_qs.alias(
                credit_profession=F('show__showcrew__profession'),
                credit_en_profession=F('show__showcrew__en_profession'),
            )
            role_cond = (
                (Q(credit_profession__in=professions) | Q(credit_en_profession__in=professions))
                & (Q(credit_profession__isnull=True) | ~Q(credit_profession__in=dub_ru))
                & (Q(credit_en_profession__isnull=True) | ~Q(credit_en_profession__in=dub_en))
            )

        canonical_qs = list(
            filtered_qs.filter(role_cond)
            .annotate(
                canonical_id=Coalesce(
                    'show__showcrew__person__master_person_id', 'show__showcrew__person__id'
                )
            )
            .values('canonical_id')
            .filter(canonical_id__isnull=False)
            .annotate(views=Count('id', distinct=True), shows_count=Count('show_id', distinct=True))
            .order_by('-views')[:limit]
        )

        if not canonical_qs:
            return []

        cids = [p['canonical_id'] for p in canonical_qs]
        persons_map = Person.objects.filter(id__in=cids).select_related('master_person').in_bulk()

        aliases_qs = Person.objects.filter(master_person_id__in=cids).values(
            'id', 'master_person_id'
        )
        aliases_by_master = defaultdict(list)
        for row in aliases_qs:
            aliases_by_master[row['master_person_id']].append(row['id'])

        all_target_ids = []
        person_target_ids_map = {}
        for p in canonical_qs:
            cid = p['canonical_id']
            t_ids = [cid] + aliases_by_master[cid]
            person_target_ids_map[cid] = t_ids
            all_target_ids.extend(t_ids)

        shows_data_qs = (
            filtered_qs.filter(
                Q(show__showcrew__person__id__in=all_target_ids)
                & (
                    Q(show__showcrew__profession__in=professions)
                    | Q(show__showcrew__en_profession__in=professions)
                )
            )
            .values('show__showcrew__person__id', 'show_id', 'show__title', 'show__original_title')
            .distinct()
        )

        shows_by_person = defaultdict(list)
        for row in shows_data_qs:
            pid = row['show__showcrew__person__id']
            for cid, t_ids in person_target_ids_map.items():
                if pid in t_ids:
                    shows_by_person[cid].append(row)
                    break

        result = []
        for p in canonical_qs:
            cid = p['canonical_id']
            person = persons_map.get(cid)
            if not person:
                continue

            person_shows_data = shows_by_person.get(cid, [])
            show_ids = sorted({row['show_id'] for row in person_shows_data})
            titles_set = {
                row['show__original_title'] or row['show__title'] for row in person_shows_data
            }

            show_titles = sorted(list(titles_set))
            sub_text = ', '.join(show_titles)
            if len(sub_text) > 80:
                sub_text = sub_text[:80] + '...'

            result.append(
                {
                    'id': person.id,
                    'name': person.name,
                    'photo_url': person.photo_url,
                    'fallback_photo_url': person.canonical.kp_photo_url
                    if person.canonical.tmdb_photo_url
                    else None,
                    'shows': p['shows_count'],
                    'views': p['views'],
                    'count': p['views'],
                    'show_ids': show_ids,
                    'sub': sub_text,
                }
            )
        return result

    def get_split_top(professions):
        return {
            'series': get_person_top(professions, mode='series'),
            'others': get_person_top(professions, mode='others'),
        }

    raw_countries_qs = base_qs.values(
        'show_id',
        tid=F('show__countries__id'),
        name=F('show__countries__name'),
        emoji=F('show__countries__emoji_flag'),
    ).filter(tid__isnull=False)

    country_groups = defaultdict(lambda: {'show_ids': set(), 'emoji': '', 'id': None})

    for row in raw_countries_qs:
        raw_name = row['name']
        norm_name = RAW_TO_NORMALIZED_COUNTRY.get(raw_name, raw_name)
        group = country_groups[norm_name]
        group['show_ids'].add(row['show_id'])
        if row['emoji'] and not group['emoji']:
            group['emoji'] = row['emoji']
        if not group['id'] or raw_name == norm_name:
            group['id'] = row['tid']

    countries = []
    for name, group in sorted(
        country_groups.items(), key=lambda x: len(x[1]['show_ids']), reverse=True
    )[:5]:
        countries.append(
            {
                'name': name,
                'emoji': group['emoji'] or '',
                'count': len(group['show_ids']),
                'show_ids': list(group['show_ids']),
            }
        )

    return {
        'genres': genres,
        'actors': get_split_top(ACTOR_ROLES),
        'directors': get_split_top(DIRECTOR_ROLES),
        'writers': get_split_top(WRITER_ROLES),
        'countries': countries,
    }


def _get_binge_records(base_qs):
    binge_qs = (
        base_qs.filter(season_number__gt=0, date_precision='exact')
        .values(
            'show_id',
            'show__title',
            'show__original_title',
            'show__kinopub_id',
            'show__tmdb_poster_path',
            'view_date',
        )
        .annotate(episodes_count=Count('id'))
        .filter(episodes_count__gte=3)
        .order_by('-episodes_count')[:5]
    )

    result = []
    for b in binge_qs:
        cnt = b['episodes_count']
        tier = 'engaged'
        if cnt >= 8:
            tier = 'marathon'
        elif cnt >= 5:
            tier = 'binge'

        title = b['show__title'] or b['show__original_title'] or f'Show {b["show_id"]}'

        result.append(
            {
                'show_title': title,
                'show_id': b['show_id'],
                'date': b['view_date'].strftime('%Y-%m-%d'),
                'episodes_count': cnt,
                'count': cnt,
                'tier': tier,
                'poster_url': build_poster_url(
                    b['show__kinopub_id'], b['show__tmdb_poster_path']
                ),
            }
        )
    return result


def _get_heatmap(dur_qs, year, all_years):
    if not all_years:
        return []

    if year and str(year).isdigit():
        years_to_process = [int(year)]
    else:
        years_to_process = [int(y) for y in all_years if str(y).isdigit()]

    result = []

    data = {
        d['view_date']: d['mins']
        for d in dur_qs.filter(date_precision='exact')
        .values('view_date')
        .annotate(mins=Sum('final_duration') / 60)
        if d['view_date']
    }

    for y in sorted(years_to_process, reverse=True):
        start = date(y, 1, 1)
        end = date(y, 12, 31)
        res = []
        curr = start
        while curr <= end:
            m = data.get(curr, 0)
            val = 0
            if m > 0:
                if m < 45:
                    val = 1
                elif m < 90:
                    val = 2
                elif m < 180:
                    val = 3
                else:
                    val = 4
            res.append(val)
            curr += timedelta(days=1)
        result.append({'year': y, 'data': res})

    return result


def _get_monthly_chart(base_qs, dur_qs, year=None):
    month_names = [
        '',
        'Янв',
        'Фев',
        'Мар',
        'Апр',
        'Май',
        'Июн',
        'Июл',
        'Авг',
        'Сен',
        'Окт',
        'Ноя',
        'Дек',
    ]
    now = timezone.now()

    labels = []
    views_data = []
    hours_data = []
    episodes_data = []
    movies_data = []

    if year:
        year_val = int(year)
        limit_month = now.month if year_val == now.year else 12

        monthly_counts = (
            base_qs.filter(date_precision__in=['exact', 'month'])
            .annotate(m_num=ExtractMonth('view_date'))
            .values('m_num')
            .annotate(
                views=Count('id'),
                episodes=Count('id', filter=Q(season_number__gt=0)),
                movies=Count('id', filter=Q(season_number=0)),
            )
        )
        count_map = {mc['m_num']: mc for mc in monthly_counts if mc['m_num']}

        monthly_hours = (
            dur_qs.filter(date_precision__in=['exact', 'month'])
            .annotate(m_num=ExtractMonth('view_date'))
            .values('m_num')
            .annotate(hours=Sum('final_duration') / 3600.0)
        )
        hours_map = {mh['m_num']: mh['hours'] for mh in monthly_hours if mh['m_num']}

        for i in range(1, limit_month + 1):
            labels.append(month_names[i])
            entry = count_map.get(i, {})
            views_data.append(entry.get('views', 0))
            hours_data.append(round(float(hours_map.get(i, 0) or 0), 1))
            episodes_data.append(entry.get('episodes', 0))
            movies_data.append(entry.get('movies', 0))
    else:
        timeline_counts = (
            base_qs.filter(date_precision__in=['exact', 'month'])
            .annotate(m_trunc=TruncMonth('view_date'))
            .values('m_trunc')
            .annotate(
                views=Count('id'),
                episodes=Count('id', filter=Q(season_number__gt=0)),
                movies=Count('id', filter=Q(season_number=0)),
            )
            .order_by('m_trunc')
        )

        if not timeline_counts.exists():
            return {
                'labels': [],
                'views': [],
                'hours': [],
                'episodes': [],
                'movies': [],
            }

        first_m = timeline_counts.first()['m_trunc']
        last_m = timeline_counts.last()['m_trunc']

        count_map = {item['m_trunc']: item for item in timeline_counts}

        timeline_hours = (
            dur_qs.filter(date_precision__in=['exact', 'month'])
            .annotate(m_trunc=TruncMonth('view_date'))
            .values('m_trunc')
            .annotate(hours=Sum('final_duration') / 3600.0)
        )
        hours_map = {item['m_trunc']: item['hours'] for item in timeline_hours}

        curr = first_m
        while curr <= last_m:
            label = f'{month_names[curr.month]} {str(curr.year)[2:]}'
            labels.append(label)

            entry = count_map.get(curr, {})
            views_data.append(entry.get('views', 0))
            hours_data.append(round(float(hours_map.get(curr, 0) or 0), 1))
            episodes_data.append(entry.get('episodes', 0))
            movies_data.append(entry.get('movies', 0))

            if curr.month == 12:
                curr = curr.replace(year=curr.year + 1, month=1)
            else:
                curr = curr.replace(month=curr.month + 1)

    return {
        'labels': labels,
        'views': views_data,
        'hours': hours_data,
        'episodes': episodes_data,
        'movies': movies_data,
    }


def _get_weekday_chart(base_qs):
    wd_stats = (
        base_qs.filter(date_precision='exact')
        .annotate(wd=ExtractWeekDay('view_date'))
        .values('wd')
        .annotate(cnt=Count('id'))
    )

    day_map = {2: 0, 3: 1, 4: 2, 5: 3, 6: 4, 7: 5, 1: 6}
    data = [0] * 7
    for s in wd_stats:
        if s['wd'] is not None:
            idx = day_map.get(s['wd'], 0)
            data[idx] = s['cnt']

    return {'labels': ['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс'], 'data': data}


def generate_user_stats(user, year=None, force=False, allow_pending=False):
    snapshot_payload, snapshot_version, has_snapshot = _get_stats_aggregate_response(
        user, UserStatsAggregate.SCOPE_PERSONAL, year, force=force
    )
    if snapshot_payload is not None:
        return snapshot_payload

    cache_key = f'user_stats_v8:{user.id}:{year or "all"}'
    cached = cache.get(cache_key)
    if cached and not force:
        return cached
    if not has_snapshot and not force and allow_pending:
        queue_user_stats_aggregate_refresh(
            user.id, UserStatsAggregate.SCOPE_PERSONAL, year
        )
        return {'pending': True}
    current_yr = timezone.now().year
    is_guest = user.role == UserRole.GUEST

    # Предварительно получаем ID всех сокомандников для фильтрации имен в истории
    visible_user_ids = {user.id}
    if not is_guest:
        mate_ids = ViewUser.objects.filter(groups__users=user).values_list('id', flat=True)
        visible_user_ids.update(mate_ids)
        has_group = bool(visible_user_ids - {user.id})
    else:
        has_group = ViewUserGroup.objects.filter(users=user).exists()

    history_years = (
        ViewHistory.objects.filter(users=user)
        .annotate(y=ExtractYear('view_date'))
        .values_list('y', flat=True)
        .distinct()
    )

    rating_years = (
        UserRating.objects.filter(user=user)
        .annotate(y=ExtractYear('updated_at'))
        .values_list('y', flat=True)
        .distinct()
    )

    wishlist_years = (
        WishlistItem.objects.filter(Q(user=user) | Q(folder__user=user, user__isnull=True))
        .annotate(y=ExtractYear('created_at'))
        .values_list('y', flat=True)
        .distinct()
    )

    all_years = sorted(
        list(set(history_years) | set(rating_years) | set(wishlist_years)), reverse=True
    )

    is_redundant = len(all_years) == 1 and all_years[0] == current_yr
    if is_redundant:
        all_years = []

    ratings_qs = UserRating.objects.filter(user=user)
    if year:
        ratings_qs = ratings_qs.filter(updated_at__year=year)

    total_ratings = ratings_qs.count()
    avg_rating = ratings_qs.aggregate(avg=Avg('rating'))['avg'] or 0.0

    dist_data = {str(i): 0 for i in range(1, 11)}
    for r in ratings_qs.values('rating').annotate(cnt=Count('id')):
        bucket = str(int(r['rating'])) if r['rating'] >= 1 else '1'
        dist_data[bucket] += r['cnt']

    dist_list = [dist_data[str(i)] for i in range(1, 11)]

    ratings_history = []
    for r in ratings_qs.select_related('show').order_by('-updated_at'):
        ratings_history.append(
            {
                'show_id': r.show_id,
                'title': r.show.title,
                'original_title': r.show.original_title,
                'year': r.show.year,
                'season': r.season_number,
                'episode': r.episode_number,
                'rating': r.rating,
                'date': r.updated_at.strftime('%Y-%m-%d'),
                'poster_url': _poster_url(r.show),
            }
        )

    history_ids = ViewHistory.objects.filter(users=user, is_checked=True)
    if year:
        history_ids = history_ids.filter(view_date__year=year)

    base_qs = (
        ViewHistory.objects.filter(id__in=Subquery(history_ids.values('id')))
        .select_related('show')
        .prefetch_related('users')
    )

    episode_dur = ShowDuration.objects.filter(
        show_id=OuterRef('show_id'),
        season_number=OuterRef('season_number'),
        episode_number=OuterRef('episode_number'),
    )
    movie_dur = ShowDuration.objects.filter(
        show_id=OuterRef('show_id'),
        season_number__isnull=True,
        episode_number__isnull=True,
    )

    dur_qs = base_qs.annotate(
        duration=Case(
            When(season_number=0, then=Subquery(movie_dur.values('duration_seconds')[:1])),
            default=Subquery(episode_dur.values('duration_seconds')[:1]),
        )
    ).annotate(final_duration=Coalesce('duration', 0))

    summary = _get_yearly_summary(base_qs, dur_qs, year)
    summary['has_casino_history'] = CasinoSpin.objects.filter(user=user, is_deleted=False).exists()

    user_wl_items = WishlistItem.objects.filter(
        Q(user=user) | Q(folder__user=user, user__isnull=True), include_in_stats=True
    )

    added_qs = user_wl_items
    watched_qs = user_wl_items.filter(
        show__viewhistory__users=user, show__viewhistory__is_checked=True
    )

    if year:
        added_qs = added_qs.filter(created_at__year=year)
        watched_qs = watched_qs.filter(show__viewhistory__view_date__year=year)

    summary['wishlist_added'] = added_qs.count()

    watched_items_qs = watched_qs.distinct().select_related('show')
    wishlist_watched_items = []
    for wl_item in watched_items_qs:
        wishlist_watched_items.append(
            {
                'wl_item_id': wl_item.id,
                'show_id': wl_item.show.id,
                'show__title': wl_item.show.title,
                'show__original_title': wl_item.show.original_title,
                'show__year': wl_item.show.year,
                'poster_url': _poster_url(wl_item.show),
                'view_date': timezone.localtime(wl_item.created_at).strftime('%Y-%m-%d'),
                'user_names': [],
                'user_photos': [],
            }
        )

    summary['wishlist_watched'] = len(wishlist_watched_items)

    # Добавляем получение оценок для просмотренных элементов вишлиста
    watched_show_ids = [item['show_id'] for item in wishlist_watched_items]
    wl_user_ratings = {
        r.show_id: r.rating
        for r in UserRating.objects.filter(
            user=user, show_id__in=watched_show_ids, season_number__isnull=True
        )
    }

    for item in wishlist_watched_items:
        item['user_rating'] = wl_user_ratings.get(item['show_id'])

    if is_redundant and str(year) == str(current_yr):
        summary['period_label'] = 'Все время'

    user_role = str(user.role).lower() if user.role else 'guest'

    cache_timeout = 60 if settings.DEBUG else 3600

    if summary['total_views'] == 0:
        result = {
            'meta': {
                'id': user.id,
                'name': user.name or user.username,
                'username': user.username,
                'year': year,
                'years': all_years,
                'role': user_role,
                'photo_url': user.photo_url,
                'has_group': has_group,
            },
            'summary': summary,
            'heatmap': [],
            'genres': [],
            'actors': [],
            'countries': [],
            'binges': [],
            'monthly_chart': {'labels': [], 'views': [], 'hours': [], 'episodes': [], 'movies': []},
            'weekday_chart': {'labels': [], 'data': []},
            'history_movies': [],
            'history_episodes': [],
            'wishlist_watched_items': wishlist_watched_items,
            'ratings': {
                'total': total_ratings,
                'avg': round(avg_rating, 1),
                'distribution': dist_list,
                'history': ratings_history,
            },
        }
        cache.set(cache_key, result, timeout=cache_timeout)
        _save_stats_aggregate(
            user, UserStatsAggregate.SCOPE_PERSONAL, year, result, snapshot_version
        )
        return result

    favs = _get_favorites(base_qs, dur_qs)
    binge = _get_binge_records(base_qs)

    user_movie_rating = UserRating.objects.filter(
        user=user, show_id=OuterRef('show_id'), season_number__isnull=True
    ).values('rating')[:1]

    movies_history = []
    for h in (
        base_qs.filter(season_number=0)
        .annotate(user_rating=Subquery(user_movie_rating))
        .order_by(F('view_date').desc(nulls_last=True), '-id')
    ):
        # Ограничиваем список участников только видимыми
        allowed_users = [u for u in h.users.all() if u.id in visible_user_ids]
        movies_history.append(
            {
                'id': h.id,
                'show_id': h.show_id,
                'show__title': h.show.title,
                'show__original_title': h.show.original_title,
                'show__year': h.show.year,
                'view_date': format_precision_date(h.view_date, h.date_precision),
                'raw_date': h.view_date.strftime('%Y-%m-%d') if h.view_date else None,
                'date_precision': h.date_precision,
                'user_rating': h.user_rating,
                'poster_url': _poster_url(h.show),
                'user_ids': [u.id for u in allowed_users],
                'user_names': [u.name or u.username or str(u.telegram_id) for u in allowed_users],
                'user_photos': [] if is_guest else [u.photo_url for u in allowed_users],
            }
        )

    user_ep_rating = UserRating.objects.filter(
        user=user,
        show_id=OuterRef('show_id'),
        season_number=OuterRef('season_number'),
        episode_number=OuterRef('episode_number'),
    ).values('rating')[:1]

    user_show_rating = UserRating.objects.filter(
        user=user, show_id=OuterRef('show_id'), season_number__isnull=True
    ).values('rating')[:1]

    episodes_history = []
    for h in (
        base_qs.filter(season_number__gt=0)
        .annotate(user_rating=Subquery(user_ep_rating), user_show_rating=Subquery(user_show_rating))
        .order_by(F('view_date').desc(nulls_last=True), '-id')
    ):
        allowed_users = [u for u in h.users.all() if u.id in visible_user_ids]
        episodes_history.append(
            {
                'id': h.id,
                'show_id': h.show_id,
                'show__title': h.show.title,
                'show__original_title': h.show.original_title,
                'show__year': h.show.year,
                'season_number': h.season_number,
                'episode_number': h.episode_number,
                'view_date': format_precision_date(h.view_date, h.date_precision),
                'raw_date': h.view_date.strftime('%Y-%m-%d') if h.view_date else None,
                'date_precision': h.date_precision,
                'user_rating': h.user_rating,
                'user_show_rating': h.user_show_rating,
                'poster_url': _poster_url(h.show),
                'user_ids': [u.id for u in allowed_users],
                'user_names': [u.name or u.username or str(u.telegram_id) for u in allowed_users],
                'user_photos': [] if is_guest else [u.photo_url for u in allowed_users],
            }
        )

    result = {
        'meta': {
            'id': user.id,
            'name': user.name or user.username,
            'username': user.username,
            'year': year,
            'years': all_years,
            'role': user_role,
            'photo_url': user.photo_url,
            'is_anonymous': user.is_anonymous,
            'privacy_choice_made': user.privacy_choice_made,
            'has_group': has_group,
        },
        'summary': summary,
        'heatmap': _get_heatmap(dur_qs, year, all_years),
        'genres': favs['genres'],
        'actors': favs['actors'],
        'directors': favs['directors'],
        'writers': favs['writers'],
        'countries': favs['countries'],
        'binges': binge,
        'monthly_chart': _get_monthly_chart(base_qs, dur_qs, year),
        'weekday_chart': _get_weekday_chart(base_qs),
        'history_movies': movies_history,
        'history_episodes': episodes_history,
        'wishlist_watched_items': wishlist_watched_items,
        'ratings': {
            'total': total_ratings,
            'avg': round(avg_rating, 1),
            'distribution': dist_list,
            'history': ratings_history,
        },
    }
    cache.set(cache_key, result, timeout=cache_timeout)
    _save_stats_aggregate(
        user, UserStatsAggregate.SCOPE_PERSONAL, year, result, snapshot_version
    )
    return result


def generate_group_stats(user, year=None, force=False, allow_pending=False):
    snapshot_payload, snapshot_version, has_snapshot = _get_stats_aggregate_response(
        user, UserStatsAggregate.SCOPE_GROUP, year, force=force
    )
    if snapshot_payload is not None:
        return snapshot_payload

    cache_key = f'group_stats_v8:{user.id}:{year or "all"}'
    cached = cache.get(cache_key)
    if cached and not force:
        return cached
    if not has_snapshot and not force and allow_pending:
        queue_user_stats_aggregate_refresh(user.id, UserStatsAggregate.SCOPE_GROUP, year)
        return {'pending': True}
    groups = ViewUserGroup.objects.filter(users=user)
    if not groups.exists():
        return None

    group = groups.first()
    group_users = list(group.users.all())
    group_user_ids = set(u.id for u in group_users)

    history_filter = Q(users__in=group_users, is_checked=True)
    if year:
        history_filter &= Q(view_date__year=year)

    history_ids = ViewHistory.objects.filter(history_filter).values('id').distinct()

    base_qs = (
        ViewHistory.objects.filter(id__in=Subquery(history_ids))
        .select_related('show')
        .prefetch_related('users')
    )

    episode_dur = ShowDuration.objects.filter(
        show_id=OuterRef('show_id'),
        season_number=OuterRef('season_number'),
        episode_number=OuterRef('episode_number'),
    )
    movie_dur = ShowDuration.objects.filter(
        show_id=OuterRef('show_id'),
        season_number__isnull=True,
        episode_number__isnull=True,
    )
    dur_qs = base_qs.annotate(
        duration=Case(
            When(season_number=0, then=Subquery(movie_dur.values('duration_seconds')[:1])),
            default=Subquery(episode_dur.values('duration_seconds')[:1]),
        )
    ).annotate(final_duration=Coalesce('duration', 0))

    counts = base_qs.aggregate(
        total_views=Count('id'),
        total_episodes=Count('id', filter=Q(season_number__gt=0)),
        total_movies=Count('id', filter=Q(season_number=0) | Q(season_number__isnull=True)),
        unique_shows=Count('show_id', distinct=True),
        active_days=Count('view_date', distinct=True),
    )
    durs = dur_qs.aggregate(total_seconds=Sum('final_duration'))

    total_seconds = durs['total_seconds'] or 0
    total_minutes = total_seconds // 60

    favs = _get_favorites(base_qs, dur_qs)

    member_history_qs = ViewHistory.objects.filter(users__in=group_user_ids, is_checked=True)
    if year:
        member_history_qs = member_history_qs.filter(view_date__year=year)
    member_views = dict(
        member_history_qs.values('users').annotate(views=Count('id')).values_list('users', 'views')
    )

    members = []
    for u in group_users:
        members.append(
            {
                'id': u.id,
                'name': u.name or u.username or str(u.telegram_id),
                'views': member_views.get(u.id, 0),
                'photo_url': u.photo_url,
            }
        )
    members.sort(key=lambda x: x['views'], reverse=True)

    history_movies = []
    history_episodes = []

    for h in base_qs.order_by(F('view_date').desc(nulls_last=True), '-id'):
        # В групповой статистике показываем только тех, кто в ЭТОЙ группе
        allowed_users = [u for u in h.users.all() if u.id in group_user_ids]

        entry = {
            'id': h.id,
            'show_id': h.show_id,
            'show__title': h.show.title,
            'show__original_title': h.show.original_title,
            'show__year': h.show.year,
            'view_date': format_precision_date(h.view_date, h.date_precision),
            'poster_url': _poster_url(h.show),
            'user_ids': [u.id for u in allowed_users],
            'user_names': [u.name or u.username or str(u.telegram_id) for u in allowed_users],
            'user_photos': [u.photo_url for u in allowed_users],
        }
        if h.season_number > 0:
            entry.update(
                {
                    'season_number': h.season_number,
                    'episode_number': h.episode_number,
                }
            )
            history_episodes.append(entry)
        else:
            history_movies.append(entry)

    result = {
        'group_name': group.name,
        'members_count': len(group_users),
        'members': members,
        'total_views': counts['total_views'],
        'total_episodes': counts['total_episodes'],
        'total_movies': counts['total_movies'],
        'unique_shows': counts['unique_shows'],
        'total_minutes_watched': total_minutes,
        'duration_display': format_duration(total_seconds),
        'active_days': counts['active_days'],
        'genres': favs['genres'],
        'monthly_chart': _get_monthly_chart(base_qs, dur_qs, year),
        'history_movies': history_movies,
        'history_episodes': history_episodes,
    }

    cache_timeout = 60 if settings.DEBUG else 3600
    cache.set(cache_key, result, timeout=cache_timeout)
    _save_stats_aggregate(user, UserStatsAggregate.SCOPE_GROUP, year, result, snapshot_version)
    return result


GLOBAL_STATS_SNAPSHOT_KEY = 'admin_global_stats_snapshot_v2'
GLOBAL_STATS_REFRESH_COOLDOWN_KEY = 'admin_global_stats_refresh_cooldown_v1'


def generate_global_stats(year=None, force=False):
    cache_key = f'global_stats_v3:{year or "all"}'
    if not force:
        cached = cache.get(cache_key)
        if cached:
            return cached

    history_filter = Q(is_checked=True)
    if year:
        history_filter &= Q(view_date__year=year)

    base_qs = (
        ViewHistory.objects.filter(history_filter).select_related('show').prefetch_related('users')
    )

    episode_dur = ShowDuration.objects.filter(
        show_id=OuterRef('show_id'),
        season_number=OuterRef('season_number'),
        episode_number=OuterRef('episode_number'),
    )
    movie_dur = ShowDuration.objects.filter(
        show_id=OuterRef('show_id'),
        season_number__isnull=True,
        episode_number__isnull=True,
    )

    dur_qs = base_qs.annotate(
        duration=Case(
            When(season_number=0, then=Subquery(movie_dur.values('duration_seconds')[:1])),
            default=Subquery(episode_dur.values('duration_seconds')[:1]),
        )
    ).annotate(final_duration=Coalesce('duration', 0))

    all_years_qs = (
        ViewHistory.objects.filter(is_checked=True)
        .annotate(y=ExtractYear('view_date'))
        .values_list('y', flat=True)
        .distinct()
    )
    all_years = sorted(list(set(all_years_qs)), reverse=True)

    summary = _get_yearly_summary(base_qs, dur_qs, year)
    favs = _get_favorites(base_qs, dur_qs)
    monthly_chart = _get_monthly_chart(base_qs, dur_qs, year)
    weekday_chart = _get_weekday_chart(base_qs)
    heatmap = _get_heatmap(dur_qs, year, all_years)
    binge = _get_binge_records(base_qs)

    ratings_qs = UserRating.objects.all()
    if year:
        ratings_qs = ratings_qs.filter(updated_at__year=year)

    total_ratings = ratings_qs.count()
    avg_rating = ratings_qs.aggregate(avg=Avg('rating'))['avg'] or 0.0

    dist_data = {str(i): 0 for i in range(1, 11)}
    for r in ratings_qs.values('rating').annotate(cnt=Count('id')):
        bucket = str(int(r['rating'])) if r['rating'] >= 1 else '1'
        dist_data[bucket] += r['cnt']

    dist_list = [dist_data[str(i)] for i in range(1, 11)]

    result = {
        'meta': {
            'years': all_years,
        },
        'summary': summary,
        'genres': favs['genres'],
        'actors': favs['actors'],
        'directors': favs['directors'],
        'writers': favs['writers'],
        'countries': favs['countries'],
        'binges': binge,
        'monthly_chart': monthly_chart,
        'weekday_chart': weekday_chart,
        'heatmap': heatmap,
        'ratings': {
            'total': total_ratings,
            'avg': round(avg_rating, 1),
            'distribution': dist_list,
            'history': [],
        },
    }

    cache_timeout = 60 if settings.DEBUG else 3600
    cache.set(cache_key, result, timeout=cache_timeout)
    return result
