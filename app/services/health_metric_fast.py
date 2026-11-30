"""Exact health-report reads from incrementally maintained aggregate indexes."""

from django.db.models import Q, Sum
from django.utils import timezone

from app.models import (
    PersonMetricSummary,
    PersonMetricSummaryDirty,
    PersonMetricSummaryState,
    PersonPhotoGroup,
    PersonPhotoGroupDirty,
    ShowMetricAggregate,
    ShowMetricSummaryDirty,
)
from app.services.metrics import (
    UNRELEASED_IMDB_STATUSES,
    _aggregate_by_display_type,
    calculate_missing_country_meta_metric,
    calculate_unmapped_genres_metric,
)
from app.services.person_metric_summary import (
    person_metric_summary_ready,
    refresh_dirty_person_metric_summaries,
)
from app.services.person_photo_metric_summary import (
    person_photo_metric_summary_ready,
    refresh_dirty_person_photo_groups,
)
from app.services.show_metric_summary import (
    refresh_dirty_show_metric_summaries,
    show_metric_summary_ready,
)

MAX_PENDING_HEALTH_METRIC_ROWS = 5_000
MAX_REFRESH_ATTEMPTS = 2


class FastHealthMetricsUnavailable(RuntimeError):
    """Raised rather than returning stale counts when aggregates cannot catch up."""


def prepare_fast_health_metrics():
    """Drain a bounded dirty queue so subsequent independent reads are exact."""
    if not (
        show_metric_summary_ready()
        and person_metric_summary_ready()
        and person_photo_metric_summary_ready()
    ):
        raise FastHealthMetricsUnavailable('Exact health aggregates are not initialized.')

    dirty_models = (
        ShowMetricSummaryDirty,
        PersonMetricSummaryDirty,
        PersonPhotoGroupDirty,
    )
    for _attempt in range(MAX_REFRESH_ATTEMPTS):
        pending = sum(model.objects.count() for model in dirty_models)
        if pending > MAX_PENDING_HEALTH_METRIC_ROWS:
            raise FastHealthMetricsUnavailable(
                f'{pending} aggregate updates are pending; daily strict mode is required.'
            )
        if pending == 0:
            return

        refresh_dirty_show_metric_summaries()
        refresh_dirty_person_metric_summaries()
        refresh_dirty_person_photo_groups()

    if any(model.objects.exists() for model in dirty_models):
        raise FastHealthMetricsUnavailable(
            'Aggregate updates are still arriving; retry fast mode or run strict mode.'
        )


def _show_metric(metric_key, *, exclude_unreleased_imdb=False):
    rows = ShowMetricAggregate.objects.filter(metric_key=metric_key)
    if exclude_unreleased_imdb:
        current_year = timezone.localdate().year
        rows = rows.exclude(
            Q(status__in=UNRELEASED_IMDB_STATUSES)
            | Q(status__iexact='announced')
            | Q(show_year__gt=current_year)
        )

    grouped = rows.values('show_type').annotate(total=Sum('value'))
    return _aggregate_by_display_type(
        [{'type': row['show_type'], 'total': row['total'] or 0} for row in grouped]
    )


def calculate_missing_kp_metric_fast():
    return _show_metric('missing_kp')


def calculate_missing_imdb_metric_fast():
    return _show_metric('missing_imdb_candidate', exclude_unreleased_imdb=True)


def calculate_missing_year_metric_fast():
    return _show_metric('missing_year')


def calculate_missing_status_metric_fast():
    return _show_metric('missing_status')


def calculate_missing_durations_metric_fast():
    return _show_metric('missing_durations')


def calculate_no_genres_metric_fast():
    return _show_metric('no_genres')


def calculate_no_countries_metric_fast():
    return _show_metric('no_countries')


def calculate_duplicate_photo_urls_metric_fast():
    tmdb = PersonPhotoGroup.objects.filter(source='tmdb').count()
    kp = PersonPhotoGroup.objects.filter(source='kp').count()
    data = [
        {'name': 'TMDB дубликаты', 'value': tmdb},
        {'name': 'KP дубликаты', 'value': kp},
    ]
    return sorted(data, key=lambda item: item['value'], reverse=True)


def calculate_unused_persons_metric_fast():
    state = PersonMetricSummaryState.objects.filter(id=1).values(
        'root_person_count', 'used_person_count'
    ).get()
    # The summary table may contain an old alias row after a person merge.
    # Exclude those rows instead of clipping a negative difference to zero.
    non_root_used = PersonMetricSummary.objects.filter(
        canonical_person__master_person__isnull=False
    ).count()
    used_root = state['used_person_count'] - non_root_used
    if used_root < 0 or used_root > state['root_person_count']:
        raise FastHealthMetricsUnavailable('Person metric aggregate counters are inconsistent.')
    return [{'name': 'Без ролей', 'value': state['root_person_count'] - used_root}]


FAST_HEALTH_DATA_CHECKS = (
    ('Нет рейтинга KP', calculate_missing_kp_metric_fast, 'value'),
    ('Нет рейтинга IMDb', calculate_missing_imdb_metric_fast, 'value'),
    ('KinoPub без года', calculate_missing_year_metric_fast, 'value'),
    ('KinoPub без статуса', calculate_missing_status_metric_fast, 'value'),
    ('KinoPub без хронометража', calculate_missing_durations_metric_fast, 'value'),
    ('KinoPub без жанров', calculate_no_genres_metric_fast, 'value'),
    ('Нераспознанные жанры', calculate_unmapped_genres_metric, 'value'),
    ('KinoPub без стран', calculate_no_countries_metric_fast, 'value'),
    ('Страны без ISO', calculate_missing_country_meta_metric, 'value'),
    ('Одинаковые фото (дубли)', calculate_duplicate_photo_urls_metric_fast, 'value'),
    ('Персоны без ролей', calculate_unused_persons_metric_fast, 'value'),
)
