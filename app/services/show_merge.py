from dataclasses import dataclass

from django.db import transaction

from app.models import (
    CasinoSpin,
    ExternalRating,
    MutedShowNotification,
    Show,
    ShowCrew,
    ShowDuration,
    ShowPoster,
    SeriesParticipation,
    SeriesParticipationScan,
    SeriesTmdbLink,
    UserRating,
    ViewHistory,
    WishlistItem,
)
from shared.media import build_poster_url
from shared.constants import SERIES_TYPES


class ShowMergeConflictError(Exception):
    """Raised when two shows contain incompatible identity values."""


@dataclass
class ShowMergeStats:
    canonical_id: int
    duplicate_id: int
    crew_moved: int = 0
    crew_deduplicated: int = 0
    durations_moved: int = 0
    durations_deduplicated: int = 0
    histories_moved: int = 0
    histories_deduplicated: int = 0
    ratings_moved: int = 0
    ratings_deduplicated: int = 0
    external_ratings_moved: int = 0
    external_ratings_deduplicated: int = 0
    wishlist_items_moved: int = 0
    casino_spins_moved: int = 0
    muted_notifications_moved: int = 0
    muted_notifications_deduplicated: int = 0
    posters_moved: int = 0
    posters_deduplicated: int = 0


def _same_or_fill(canonical, duplicate, field_name):
    canonical_value = getattr(canonical, field_name)
    duplicate_value = getattr(duplicate, field_name)
    if canonical_value in (None, '') and duplicate_value not in (None, ''):
        setattr(canonical, field_name, duplicate_value)
        return True
    if (
        canonical_value not in (None, '')
        and duplicate_value not in (None, '')
        and canonical_value != duplicate_value
        and field_name in {'kinopub_id', 'tmdb_id', 'imdb_id'}
    ):
        raise ShowMergeConflictError(
            f'Conflicting {field_name}: {canonical.id}={canonical_value}, '
            f'{duplicate.id}={duplicate_value}'
        )
    return False


def _merge_show_fields(canonical, duplicate, allow_tmdb_conflict=False, preferred_imdb_id=None):
    identity_fields = ('kinopub_id', 'tmdb_id', 'imdb_id')
    identity_to_transfer = {}
    for field_name in identity_fields:
        canonical_value = getattr(canonical, field_name)
        duplicate_value = getattr(duplicate, field_name)
        if (
            canonical_value not in (None, '')
            and duplicate_value not in (None, '')
            and canonical_value != duplicate_value
        ):
            if field_name == 'tmdb_id' and allow_tmdb_conflict:
                # The TMDB details response can prove that two TMDB rows
                # represent the same IMDb title. Keep the canonical record's
                # established TMDB identity and discard the duplicate's one.
                Show.objects.filter(pk=duplicate.id, tmdb_id=duplicate_value).update(tmdb_id=None)
                duplicate.tmdb_id = None
                continue
            if field_name == 'imdb_id' and preferred_imdb_id:
                if preferred_imdb_id == canonical_value:
                    # The IMDb ID confirmed by the TMDB response is already
                    # on the canonical row; discard the stale duplicate ID.
                    Show.objects.filter(pk=duplicate.id, imdb_id=duplicate_value).update(
                        imdb_id=None
                    )
                    duplicate.imdb_id = None
                    continue
                if preferred_imdb_id == duplicate_value:
                    # Preserve the canonical row (which may contain the
                    # KinoPub identity), but transfer the TMDB-confirmed IMDb
                    # ID from the duplicate to it.
                    identity_to_transfer[field_name] = duplicate_value
                    continue
            raise ShowMergeConflictError(
                f'Conflicting {field_name}: {canonical.id}={canonical_value}, '
                f'{duplicate.id}={duplicate_value}'
            )
        if canonical_value in (None, '') and duplicate_value not in (None, ''):
            identity_to_transfer[field_name] = duplicate_value

    # These fields are unique. Free them on the duplicate before assigning
    # them to the canonical row; PostgreSQL checks the unique index per UPDATE.
    if identity_to_transfer:
        Show.objects.filter(pk=duplicate.id).update(
            **{field_name: None for field_name in identity_to_transfer}
        )
        for field_name, value in identity_to_transfer.items():
            setattr(duplicate, field_name, None)
            setattr(canonical, field_name, value)

    fill_fields = (
        'title',
        'original_title',
        'year',
        'status',
        'kinopub_id',
        'kinopoisk_url',
        'kinopoisk_rating',
        'kinopoisk_votes',
        'imdb_url',
        'imdb_rating',
        'imdb_votes',
        'imdb_rating_updated_at',
        'tmdb_poster_path',
        'plot',
        'tmdb_enrichment_checked_at',
        'poiskkino_updated_at',
    )
    changed_fields = set(identity_fields)
    for field_name in fill_fields:
        if _same_or_fill(canonical, duplicate, field_name):
            changed_fields.add(field_name)

    if canonical.type in (None, '', 'Unknown') and duplicate.type not in (None, '', 'Unknown'):
        canonical.type = duplicate.type
        changed_fields.add('type')

    for field_name in ('imdb_rating_available', 'kinopoisk_rating_available', 'ignore_collision'):
        value = getattr(canonical, field_name) or getattr(duplicate, field_name)
        if value != getattr(canonical, field_name):
            setattr(canonical, field_name, value)
            changed_fields.add(field_name)

    if duplicate.is_3d and not canonical.is_3d:
        canonical.is_3d = True
        changed_fields.add('is_3d')

    if changed_fields:
        changed_fields.add('updated_at')
        canonical.save(update_fields=changed_fields)


def _ensure_kinopub_poster(show):
    if not show.kinopub_id:
        return
    variant = '3d' if show.is_3d else 'main'
    ShowPoster.objects.get_or_create(
        source=ShowPoster.SOURCE_KINOPUB,
        external_id=show.kinopub_id,
        defaults={
            'show_id': show.id,
            'variant': variant,
            'url': build_poster_url(show.kinopub_id, None, 'big') or '',
        },
    )


def _merge_posters(canonical_id, duplicate_id, stats):
    rows = list(ShowPoster.objects.filter(show_id=duplicate_id).order_by('id'))
    existing_by_key = {
        (row.source, row.variant): row
        for row in ShowPoster.objects.filter(show_id=canonical_id)
    }
    for row in rows:
        existing = existing_by_key.get((row.source, row.variant))
        if existing:
            if row.external_id and existing.external_id and row.external_id != existing.external_id:
                variant = f'alt-{row.external_id}'[:20]
                if (row.source, variant) not in existing_by_key:
                    ShowPoster.objects.filter(pk=row.pk).update(show_id=canonical_id, variant=variant)
                    existing_by_key[(row.source, variant)] = row
                    stats.posters_moved += 1
                    continue
            changed_fields = []
            if not existing.url and row.url:
                existing.url = row.url
                changed_fields.append('url')
            if existing.external_id is None and row.external_id is not None:
                existing.external_id = row.external_id
                changed_fields.append('external_id')
            if changed_fields:
                existing.save(update_fields=changed_fields + ['updated_at'])
            row.delete()
            stats.posters_deduplicated += 1
        else:
            ShowPoster.objects.filter(pk=row.pk).update(show_id=canonical_id)
            existing_by_key[(row.source, row.variant)] = row
            stats.posters_moved += 1

def _merge_crew(canonical_id, duplicate_id, stats):
    rows = list(ShowCrew.objects.filter(show_id=duplicate_id).order_by('id'))
    keys = {(row.person_id, row.profession) for row in rows}
    existing_by_key = {
        (row.person_id, row.profession): row
        for row in ShowCrew.objects.filter(
            show_id=canonical_id, person_id__in={key[0] for key in keys}
        )
        if (row.person_id, row.profession) in keys
    }

    for row in rows:
        existing = existing_by_key.get((row.person_id, row.profession))
        if existing:
            changed_fields = []
            if not existing.en_profession and row.en_profession:
                existing.en_profession = row.en_profession
                changed_fields.append('en_profession')
            if not existing.canonical_person_id and row.canonical_person_id:
                existing.canonical_person_id = row.canonical_person_id
                changed_fields.append('canonical_person')
            if changed_fields:
                existing.save(update_fields=changed_fields)
            row.delete()
            stats.crew_deduplicated += 1
        else:
            ShowCrew.objects.filter(pk=row.pk).update(show_id=canonical_id)
            stats.crew_moved += 1


def _merge_series_participation(canonical_id, duplicate_id):
    for row in SeriesParticipation.objects.filter(show_id=duplicate_id).iterator():
        existing, created = SeriesParticipation.objects.get_or_create(
            show_id=canonical_id, person_id=row.person_id, role=row.role, source=row.source,
            defaults={'episode_count': row.episode_count},
        )
        if not created and existing.episode_count is None and row.episode_count is not None:
            existing.episode_count = row.episode_count
            existing.save(update_fields=['episode_count'])
    SeriesParticipation.objects.filter(show_id=duplicate_id).delete()
    for row in SeriesParticipationScan.objects.filter(show_id=duplicate_id).iterator():
        SeriesParticipationScan.objects.get_or_create(
            show_id=canonical_id, source=row.source, defaults={'available': row.available}
        )
    SeriesParticipationScan.objects.filter(show_id=duplicate_id).delete()


def _merge_series_tmdb_links(canonical, duplicate):
    links = list(SeriesTmdbLink.objects.filter(show_id__in=[canonical.pk, duplicate.pk]))
    if not links:
        return
    ids = {link.tmdb_id for link in links} | {
        show.tmdb_id for show in (canonical, duplicate) if show.tmdb_id is not None
    }
    if len(ids) > 1:
        raise ShowMergeConflictError('Conflicting series TMDB links')
    if canonical.tmdb_id or duplicate.tmdb_id:
        SeriesTmdbLink.objects.filter(pk__in=[link.pk for link in links]).delete()
    else:
        keep = next((link for link in links if link.show_id == canonical.pk), links[0])
        SeriesTmdbLink.objects.filter(pk=keep.pk).update(show_id=canonical.pk)
        SeriesTmdbLink.objects.filter(pk__in=[link.pk for link in links if link.pk != keep.pk]).delete()


def _merge_durations(canonical_id, duplicate_id, stats):
    rows = list(ShowDuration.objects.filter(show_id=duplicate_id).order_by('id'))
    keys = {(row.season_number, row.episode_number) for row in rows}
    existing_by_key = {
        (row.season_number, row.episode_number): row
        for row in ShowDuration.objects.filter(show_id=canonical_id)
        if (row.season_number, row.episode_number) in keys
    }

    for row in rows:
        existing = existing_by_key.get((row.season_number, row.episode_number))
        if existing:
            if existing.is_estimated and not row.is_estimated:
                existing.duration_seconds = row.duration_seconds
                existing.is_estimated = False
                existing.save(update_fields=['duration_seconds', 'is_estimated', 'updated_at'])
            row.delete()
            stats.durations_deduplicated += 1
        else:
            ShowDuration.objects.filter(pk=row.pk).update(show_id=canonical_id)
            stats.durations_moved += 1


def _merge_histories(canonical_id, duplicate_id, stats):
    rows = ViewHistory.objects.filter(show_id=duplicate_id).prefetch_related('users').order_by('id')
    rows = list(rows)
    keys = {(row.view_date, row.season_number, row.episode_number) for row in rows}
    existing_by_key = {
        (row.view_date, row.season_number, row.episode_number): row
        for row in ViewHistory.objects.filter(show_id=canonical_id).prefetch_related('users')
        if (row.view_date, row.season_number, row.episode_number) in keys
    }

    for row in rows:
        existing = existing_by_key.get((row.view_date, row.season_number, row.episode_number))
        if existing:
            existing.users.add(*row.users.all())
            changed_fields = []
            if not row.is_checked and existing.is_checked:
                existing.is_checked = False
                changed_fields.append('is_checked')
            if not existing.telegram_message_id and row.telegram_message_id:
                existing.telegram_message_id = row.telegram_message_id
                changed_fields.append('telegram_message_id')
            if (
                existing.source == ViewHistory.SOURCE_MANUAL
                and row.source == ViewHistory.SOURCE_KINOPUB
            ):
                existing.source = row.source
                changed_fields.append('source')
            if changed_fields:
                existing.save(update_fields=changed_fields)
            row.delete()
            stats.histories_deduplicated += 1
        else:
            ViewHistory.objects.filter(pk=row.pk).update(show_id=canonical_id)
            stats.histories_moved += 1


def _merge_ratings(canonical_id, duplicate_id, stats):
    rows = list(UserRating.objects.filter(show_id=duplicate_id).order_by('id'))
    keys = {(row.user_id, row.season_number, row.episode_number) for row in rows}
    existing_by_key = {
        (row.user_id, row.season_number, row.episode_number): row
        for row in UserRating.objects.filter(show_id=canonical_id)
        if (row.user_id, row.season_number, row.episode_number) in keys
    }

    for row in rows:
        existing = existing_by_key.get((row.user_id, row.season_number, row.episode_number))
        if existing:
            if row.updated_at > existing.updated_at:
                existing.rating = row.rating
                existing.save(update_fields=['rating', 'updated_at'])
            row.delete()
            stats.ratings_deduplicated += 1
        else:
            UserRating.objects.filter(pk=row.pk).update(show_id=canonical_id)
            stats.ratings_moved += 1


def _merge_external_ratings(canonical_id, duplicate_id, stats):
    duplicate_rating = ExternalRating.objects.filter(show_id=duplicate_id).first()
    if not duplicate_rating:
        return

    canonical_rating = ExternalRating.objects.filter(show_id=canonical_id).first()
    if not canonical_rating:
        ExternalRating.objects.filter(pk=duplicate_rating.pk).update(show_id=canonical_id)
        stats.external_ratings_moved += 1
        return

    changed_fields = []
    for field_name in (
        'kp',
        'imdb',
        'tmdb',
        'film_critics',
        'russian_film_critics',
        'await_rating',
    ):
        if (
            getattr(canonical_rating, field_name) is None
            and getattr(duplicate_rating, field_name) is not None
        ):
            setattr(canonical_rating, field_name, getattr(duplicate_rating, field_name))
            changed_fields.append(field_name)
    if changed_fields:
        canonical_rating.save(update_fields=changed_fields + ['updated_at'])
    duplicate_rating.delete()
    stats.external_ratings_deduplicated += 1


def _merge_simple_relations(canonical_id, duplicate_id, stats):
    stats.wishlist_items_moved = WishlistItem.objects.filter(show_id=duplicate_id).update(
        show_id=canonical_id
    )
    stats.casino_spins_moved = CasinoSpin.objects.filter(show_id=duplicate_id).update(
        show_id=canonical_id
    )

    rows = list(MutedShowNotification.objects.filter(show_id=duplicate_id).order_by('id'))
    user_ids = {row.user_id for row in rows}
    existing_by_user = {
        row.user_id: row
        for row in MutedShowNotification.objects.filter(
            show_id=canonical_id, user_id__in=user_ids
        )
    }

    for row in rows:
        existing = existing_by_user.get(row.user_id)
        if existing:
            if row.is_active and not existing.is_active:
                existing.is_active = True
                existing.save(update_fields=['is_active', 'updated_at'])
            row.delete()
            stats.muted_notifications_deduplicated += 1
        else:
            MutedShowNotification.objects.filter(pk=row.pk).update(show_id=canonical_id)
            stats.muted_notifications_moved += 1


@transaction.atomic
def merge_show_records(
    canonical_id: int,
    duplicate_id: int,
    allow_tmdb_conflict=False,
    preferred_imdb_id=None,
    allow_kinopub_alias=False,
) -> ShowMergeStats:
    if canonical_id == duplicate_id:
        raise ShowMergeConflictError('Cannot merge a show into itself')

    locked = list(
        Show.objects.select_for_update().filter(id__in=[canonical_id, duplicate_id]).order_by('id')
    )
    shows = {show.id: show for show in locked}
    if set(shows) != {canonical_id, duplicate_id}:
        raise ShowMergeConflictError(f'Missing show for merge: {canonical_id} <- {duplicate_id}')

    canonical = shows[canonical_id]
    duplicate = shows[duplicate_id]
    stats = ShowMergeStats(canonical_id=canonical_id, duplicate_id=duplicate_id)
    _merge_series_tmdb_links(canonical, duplicate)

    # A 3D KinoPub page is a second source item, not a second movie. Retain
    # its source ID/poster before deleting the duplicate row. This also makes
    # subsequent parser visits resolve back to the canonical show.
    _ensure_kinopub_poster(canonical)
    _ensure_kinopub_poster(duplicate)
    if (
        allow_kinopub_alias and canonical.kinopub_id and duplicate.kinopub_id
        and canonical.kinopub_id != duplicate.kinopub_id
    ):
        if canonical.type not in SERIES_TYPES or duplicate.type not in SERIES_TYPES:
            raise ShowMergeConflictError('KinoPub aliases are only enabled for verified series')
        Show.objects.filter(pk=duplicate.pk).update(kinopub_id=None)
        duplicate.kinopub_id = None
    if (
        canonical.kinopub_id
        and duplicate.kinopub_id
        and canonical.kinopub_id != duplicate.kinopub_id
        and canonical.type == 'Movie'
        and duplicate.type == 'Movie'
        and (canonical.is_3d or duplicate.is_3d)
    ):
        Show.objects.filter(pk=duplicate.id).update(kinopub_id=None)
        duplicate.kinopub_id = None

    _merge_show_fields(
        canonical,
        duplicate,
        allow_tmdb_conflict=allow_tmdb_conflict,
        preferred_imdb_id=preferred_imdb_id,
    )
    canonical.countries.add(*duplicate.countries.all())
    canonical.genres.add(*duplicate.genres.all())
    _merge_posters(canonical_id, duplicate_id, stats)
    _merge_crew(canonical_id, duplicate_id, stats)
    from app.services.director_credit_dedup import deduplicate_director_credits
    stats.crew_deduplicated += deduplicate_director_credits([canonical_id])
    _merge_series_participation(canonical_id, duplicate_id)
    _merge_durations(canonical_id, duplicate_id, stats)
    _merge_histories(canonical_id, duplicate_id, stats)
    _merge_ratings(canonical_id, duplicate_id, stats)
    _merge_external_ratings(canonical_id, duplicate_id, stats)
    _merge_simple_relations(canonical_id, duplicate_id, stats)

    duplicate.delete()
    return stats
