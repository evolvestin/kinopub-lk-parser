"""Reconcile duplicate director links using an existing complete Poiskkino response."""

from collections import defaultdict

from django.db import transaction
from django.db.models import F, Q

from app.models import Person, ShowCrew, UserStatsAggregate, ViewHistory, ViewUserGroup
from app.services.person_matching import normalize_person_name

DIRECTOR_NAMES = {'режиссер', 'режиссёр', 'режиссеры', 'режиссёры', 'director', 'Directing', 'Director'}


def _source_id(value):
    try:
        value = int(value)
        return value if value > 0 else None
    except (TypeError, ValueError):
        return None


def find_source_director_conflicts(data_map):
    """Identify links for review using an existing source response.

    The caller supplies the movie responses it already fetched. No network
    requests are made here. Missing or ambiguous evidence leaves links intact.
    """
    evidence = {}
    for show_id, item in data_map.items():
        persons = item.get('persons')
        if not isinstance(persons, list) or not persons or any(
            not isinstance(p, dict) or not _source_id(p.get('id')) for p in persons
        ):
            continue
        director_ids = {
            _source_id(p['id']) for p in persons
            if (p.get('profession') in DIRECTOR_NAMES or p.get('enProfession') in DIRECTOR_NAMES
                or not (p.get('profession') or p.get('enProfession')))
        }
        directors = defaultdict(set)
        for p in persons:
            if p.get('profession') in DIRECTOR_NAMES or p.get('enProfession') in DIRECTOR_NAMES:
                for name in (p.get('name'), p.get('enName')):
                    normalized = normalize_person_name(name)
                    if normalized:
                        directors[normalized].add((_source_id(p['id']), p.get('photo') or None))
        evidence[show_id] = (director_ids, directors)

    if not evidence:
        return []

    roles = Q(profession__in=DIRECTOR_NAMES) | Q(en_profession__in=DIRECTOR_NAMES)
    credits = ShowCrew.objects.filter(show_id__in=evidence).filter(roles).select_related('person')
    by_show = defaultdict(list)
    for credit in credits:
        by_show[credit.show_id].append(credit)

    conflicts = []
    for show_id, entries in by_show.items():
        director_ids, source_directors = evidence[show_id]
        confirmed = defaultdict(dict)
        for e in entries:
            p = e.person
            if p.kinopoisk_person_id and not p.master_person_id:
                confirmed[p.kinopoisk_person_id][p.id] = e
        for entry in entries:
            person = entry.person
            if (not person.kinopoisk_person_id or person.kinopoisk_person_id in director_ids
                    or not person.kp_photo_url or person.master_person_id):
                continue
            names = {normalize_person_name(n) for n in (person.name, person.en_name)} - {''}
            if any(len(source_directors.get(n, ())) > 1 for n in names):
                continue
            matches = {next(iter(source_directors[n])) for n in names if len(source_directors.get(n, ())) == 1}
            if len(matches) != 1:
                continue
            source_id, photo = next(iter(matches))
            candidates = list(confirmed.get(source_id, {}).values())
            if len(candidates) != 1:
                continue
            correct = candidates[0]
            correct_photo = correct.person.kp_photo_url
            # A source ID remains authoritative when the source omits its photo.
            # A supplied photo must still agree with the local record.
            if photo and correct_photo != photo:
                continue
            if correct_photo and person.kp_photo_url != correct_photo and correct.person_id != person.id:
                conflicts.append({
                    'show_id': show_id, 'wrong_credit_id': entry.id,
                    'correct_credit_id': correct.id,
                    'wrong_kp_id': person.kinopoisk_person_id, 'correct_kp_id': source_id,
                })
    return conflicts


def mark_director_stats_dirty(show_ids):
    """Invalidate personal and group statistics affected by changed credits."""
    users = set(ViewHistory.objects.filter(show_id__in=show_ids).values_list(
        'users__id', flat=True
    )) - {None}
    group_users = set(ViewUserGroup.objects.filter(users__id__in=users).values_list(
        'users__id', flat=True
    ))
    UserStatsAggregate.objects.filter(user_id__in=users | group_users).update(
        dirty=True, dirty_version=F('dirty_version') + 1
    )


@transaction.atomic
def reconcile_source_director_conflicts(data_map):
    """Remove stale KP-only links contradicted by the existing source response."""
    conflicts = find_source_director_conflicts(data_map)
    ids = [c['wrong_credit_id'] for c in conflicts]
    # A second provider may independently support the credit. Preserve it.
    # Aliases can carry independent provider identities. Keep the credit until
    # the entire person group has been reviewed.
    roots_with_aliases = Person.objects.filter(
        master_person_id__in=ShowCrew.objects.filter(id__in=ids).values('person_id')
    ).values('master_person_id')
    credits = list(ShowCrew.objects.select_for_update().filter(
        id__in=ids, person__tmdb_id__isnull=True,
    ).exclude(person_id__in=roots_with_aliases).values_list('id', 'show_id'))
    if not credits:
        return []
    removed = {credit_id for credit_id, _ in credits}
    ShowCrew.objects.filter(id__in=removed).delete()
    mark_director_stats_dirty({show_id for _, show_id in credits})
    return [c for c in conflicts if c['wrong_credit_id'] in removed]
