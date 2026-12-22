"""Helpers for matching imported people without creating avoidable aliases."""

from django.db.models import Func, Q, Value
from django.db.models.functions import Lower, Replace, Trim

from app.models import Person


def normalize_person_name(value):
    """Normalize a name for conservative matching (including Russian ё/е)."""
    if not value:
        return ''
    return (
        ' '.join(value.replace('\xa0', ' ').split())
        .strip()
        .lower()
        .replace('ё', 'е')
        .replace('э', 'е')
    )


def _normalized_field(field_name):
    expression = Lower(Trim(field_name))
    expression = Replace(Replace(expression, Value('ё'), Value('е')), Value('Ё'), Value('Е'))
    expression = Replace(Replace(expression, Value('э'), Value('е')), Value('Э'), Value('Е'))
    return Func(expression, Value(r'\s+'), Value(' '), Value('g'), function='REGEXP_REPLACE')


def _canonical_people_queryset(name, en_name=None):
    queryset = Person.objects.filter(master_person__isnull=True).annotate(
        normalized_name=_normalized_field('name'),
        normalized_en_name=_normalized_field('en_name'),
    )
    queryset = queryset.filter(normalized_name=normalize_person_name(name))
    if en_name:
        queryset = queryset.filter(normalized_en_name=normalize_person_name(en_name))
    return queryset


def _single_unambiguous_match(queryset):
    """Return one match only when it is unique, without counting every match."""
    matches = list(queryset[:2])
    return matches[0] if len(matches) == 1 else None


def find_person_for_tmdb(*, name, en_name=None, tmdb_id=None, show=None):
    """Find an existing canonical Person for a TMDB credit.

    A TMDB ID is authoritative. Name matching cannot establish that a
    Kinopoisk identity belongs to a new TMDB identity, even on a shared show.
    Only source-less local records may be reused by name.
    """
    if tmdb_id:
        person = Person.objects.filter(tmdb_id=tmdb_id).select_related('master_person').first()
        if person:
            # The TMDB row is the authoritative identity.  Returning its
            # canonical parent here can lose the ID when an older/partially
            # merged alias still owns it, and the caller would then try to
            # assign the same unique ID to the parent.
            return person

    candidates = _canonical_people_queryset(name, en_name).filter(
        tmdb_id__isnull=True, kinopoisk_person_id__isnull=True
    ).filter(Q(kp_photo_url__isnull=True) | Q(kp_photo_url=''))
    if show is not None:
        shared = candidates.filter(showcrew__show=show).distinct()
        match = _single_unambiguous_match(shared)
        if match:
            return match

    if tmdb_id:
        # A new external identity cannot be established by a global name match.
        return None
    return _single_unambiguous_match(candidates)


def find_person_for_kinopub(*, name, show=None):
    """Find a canonical Person for a KinoPub-only credit when unambiguous."""
    candidates = _canonical_people_queryset(name).filter(
        tmdb_id__isnull=True, kinopoisk_person_id__isnull=True
    ).filter(Q(kp_photo_url__isnull=True) | Q(kp_photo_url=''))
    if show is not None:
        shared = candidates.filter(showcrew__show=show).distinct()
        match = _single_unambiguous_match(shared)
        if match:
            return match
    return _single_unambiguous_match(candidates)
