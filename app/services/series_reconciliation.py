"""Reconcile existing series when a source supplies a shared title ID."""

import re

from django.db import IntegrityError, transaction

from app.models import Show
from app.services.show_merge import ShowMergeConflictError, merge_show_records
from shared.constants import SERIES_TYPES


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
