"""Reconcile duplicate director links using an existing complete Poiskkino response."""

from collections import defaultdict

from django.db import transaction
from django.db.models import F, Q

from app.models import ShowCrew, UserStatsAggregate, ViewHistory, ViewUserGroup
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
        all_ids = {_source_id(p['id']) for p in persons}
        directors = defaultdict(set)
        for p in persons:
            if p.get('profession') in DIRECTOR_NAMES or p.get('enProfession') in DIRECTOR_NAMES:
                if p.get('name') and p.get('photo'):
                    directors[normalize_person_name(p['name'])].add((_source_id(p['id']), p['photo']))
        evidence[show_id] = (all_ids, directors)

    if not evidence:
        return []

    roles = Q(profession__in=DIRECTOR_NAMES) | Q(en_profession__in=DIRECTOR_NAMES)
    credits = ShowCrew.objects.filter(show_id__in=evidence).filter(roles).select_related('person')
    by_show_name = defaultdict(list)
    for credit in credits:
        by_show_name[(credit.show_id, normalize_person_name(credit.person.name))].append(credit)

    conflicts = []
    for (show_id, name), entries in by_show_name.items():
        all_ids, source_directors = evidence[show_id]
        matches = source_directors.get(name, set())
        if len(matches) != 1:
            continue
        source_id, photo = next(iter(matches))
        if not any(
            e.person.kinopoisk_person_id == source_id and e.person.kp_photo_url == photo
            for e in entries
        ):
            continue
        for entry in entries:
            person = entry.person
            if (
                person.kinopoisk_person_id and person.kinopoisk_person_id not in all_ids
                and person.kp_photo_url and person.kp_photo_url != photo
                and not person.master_person_id
            ):
                correct = next(
                    e for e in entries
                    if e.person.kinopoisk_person_id == source_id and e.person.kp_photo_url == photo
                )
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
    credits = list(ShowCrew.objects.select_for_update().filter(
        id__in=ids, person__tmdb_id__isnull=True,
    ).values_list('id', 'show_id'))
    if not credits:
        return []
    removed = {credit_id for credit_id, _ in credits}
    ShowCrew.objects.filter(id__in=removed).delete()
    mark_director_stats_dirty({show_id for _, show_id in credits})
    return [c for c in conflicts if c['wrong_credit_id'] in removed]
