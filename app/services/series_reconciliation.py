"""Reconcile existing series when a source supplies a shared title ID."""

import re

from django.db import IntegrityError, transaction

from app.models import Show
from app.services.show_merge import ShowMergeConflictError, merge_show_records
from shared.constants import SERIES_TYPES


def reconcile_series_source_id(show, item):
    """Reuse the TMDB identity supplied by the current Poiskkino title response."""
    from app.management.commands.link_series_tmdb_ids import kp_title_id

    if (show.type not in SERIES_TYPES or not show.kinopub_id or show.is_3d
            or show.ignore_collision or not isinstance(item, dict)
            or kp_title_id(show.kinopoisk_url) != item.get('id') or not item.get('id')):
        return show
    external = item.get('externalId')
    if not isinstance(external, dict):
        return show
    try:
        tmdb_id = int(external.get('tmdb') or 0)
    except (TypeError, ValueError):
        return show
    if tmdb_id <= 0 or (show.tmdb_id and show.tmdb_id != tmdb_id):
        return show
    candidates = list(Show.objects.filter(
        tmdb_id=tmdb_id, type=show.type, kinopub_id__isnull=True,
        is_3d=False, ignore_collision=False,
    ).exclude(pk=show.pk)[:2])
    if len(candidates) != 1:
        return show
    other = candidates[0]
    if (show.year != other.year or not show.year
            or show.title.strip().casefold() != other.title.strip().casefold()
            or show.original_title.strip().casefold() != other.original_title.strip().casefold()
            or (show.imdb_id and other.imdb_id and show.imdb_id != other.imdb_id)):
        return show
    try:
        merge_show_records(show.pk, other.pk)
    except (ShowMergeConflictError, IntegrityError):
        return show
    return Show.objects.get(pk=show.pk)


def reconcile_series_content(show):
    """Match a fully described KinoPub series to one unambiguous TMDB row."""
    if (show.type not in SERIES_TYPES or not show.kinopub_id or not show.year
            or not all((show.title, show.original_title, show.plot))
            or show.is_3d or show.ignore_collision):
        return show
    candidates = list(Show.objects.filter(
        type=show.type, year=show.year, kinopub_id__isnull=True,
        tmdb_id__isnull=False, is_3d=False, ignore_collision=False,
        title__iexact=show.title.strip(), original_title__iexact=show.original_title.strip(),
    ).exclude(pk=show.pk)[:2])
    if len(candidates) != 1:
        return show
    other = candidates[0]
    normalize_plot = lambda value: ' '.join((value or '').split()).casefold()
    if (not normalize_plot(other.plot) or normalize_plot(other.plot) != normalize_plot(show.plot)
            or (show.imdb_id and other.imdb_id and show.imdb_id != other.imdb_id)
            or (show.tmdb_id and show.tmdb_id != other.tmdb_id)):
        return show
    from app.management.commands.link_series_tmdb_ids import kp_title_id
    a, b = kp_title_id(show.kinopoisk_url), kp_title_id(other.kinopoisk_url)
    if a and b and a != b:
        return show
    try:
        merge_show_records(show.pk, other.pk, allow_kinopub_alias=True)
    except (ShowMergeConflictError, IntegrityError):
        return show
    return Show.objects.get(pk=show.pk)


def imdb_title_id(value):
    match = re.search(r'(?:^|/)(tt\d{7,10})(?:$|[/?#])', value or '')
    return match.group(1) if match else None


def reconcile_series_imdb(show, observed_id=None):
    """Use a shared IMDb title ID, rejecting conflicting external identities."""
    if show.type not in SERIES_TYPES or show.pk is None:
        return show
    observed_id = imdb_title_id(observed_id) or imdb_title_id(show.imdb_url) or show.imdb_id
    if not observed_id or (show.imdb_id and show.imdb_id != observed_id):
        return show
    candidates = list(Show.objects.filter(type__in=SERIES_TYPES, imdb_id=observed_id).exclude(pk=show.pk)[:2])
    if len(candidates) > 1:
        return show
    if candidates:
        other = candidates[0]
        if other.imdb_id and other.imdb_id != observed_id:
            return show
        if show.tmdb_id and other.tmdb_id and show.tmdb_id != other.tmdb_id:
            return show
        from app.management.commands.link_series_tmdb_ids import kp_title_id
        a, b = kp_title_id(show.kinopoisk_url), kp_title_id(other.kinopoisk_url)
        if a and b and a != b:
            return show
        canonical, duplicate = sorted((show, other), key=lambda s: (not bool(s.kinopub_id), s.pk))
        try:
            merge_show_records(canonical.pk, duplicate.pk, allow_kinopub_alias=True)
        except (ShowMergeConflictError, IntegrityError):
            return show
        show = Show.objects.get(pk=canonical.pk)
    if not show.imdb_id:
        # A concurrent import may have claimed the ID after the candidate lookup.
        try:
            with transaction.atomic():
                Show.objects.select_for_update().get(pk=show.pk)
                if not Show.objects.filter(imdb_id=observed_id).exclude(pk=show.pk).exists():
                    Show.objects.filter(pk=show.pk).update(imdb_id=observed_id)
                    show.imdb_id = observed_id
        except IntegrityError:
            pass
    return show
