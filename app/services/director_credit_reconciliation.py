"""Reconcile duplicate director links using an existing complete Poiskkino response."""

from collections import defaultdict
from datetime import timedelta

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from app.models import Person, Show, ShowCrew, UserStatsAggregate, ViewHistory, ViewUserGroup
from app.services.person_matching import normalize_person_name

DIRECTOR_NAMES = {'режиссер', 'режиссёр', 'режиссеры', 'режиссёры', 'director', 'Directing', 'Director'}
TMDB_EVIDENCE_MAX_AGE = timedelta(days=30)


def record_tmdb_director_evidence(show, media_type, crew):
    """Store the complete director list from the title response already fetched."""
    if media_type not in {'movie', 'tv'} or not show.tmdb_id:
        return
    target = Show.objects.filter(pk=show.pk, tmdb_id=show.tmdb_id)
    if not isinstance(crew, list) or any(not isinstance(row, dict) for row in crew):
        target.update(tmdb_director_evidence=None)
        return
    directors = [row for row in crew if row.get('job') == 'Director']
    if not directors or any(not _source_id(row.get('id')) for row in directors):
        target.update(tmdb_director_evidence=None)
        return
    evidence = {
        'show_id': show.tmdb_id, 'show_type': show.type, 'media_type': media_type,
        'director_ids': sorted({_source_id(row['id']) for row in directors}),
        'fetched_at': timezone.now().isoformat(),
    }
    target.update(tmdb_director_evidence=evidence)


def _fresh_tmdb_directors(show):
    evidence = show.tmdb_director_evidence
    if (not isinstance(evidence, dict) or not show.tmdb_id
            or evidence.get('show_id') != show.tmdb_id or evidence.get('show_type') != show.type):
        return None
    stamp = evidence.get('fetched_at')
    try:
        fetched = parse_datetime(stamp) if isinstance(stamp, str) else None
    except ValueError:
        return None
    if not fetched or timezone.is_naive(fetched) or not timedelta(0) <= timezone.now() - fetched <= TMDB_EVIDENCE_MAX_AGE:
        return None
    ids = evidence.get('director_ids')
    if evidence.get('media_type') not in {'movie', 'tv'} or not isinstance(ids, list) or not ids:
        return None
    if any(not _source_id(i) for i in ids):
        return None
    return {_source_id(i) for i in ids}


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
            if person.kp_photo_url != correct_photo and correct.person_id != person.id:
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
    """Remove links contradicted by the available authoritative source evidence."""
    conflicts = find_source_director_conflicts(data_map)
    ids = [c['wrong_credit_id'] for c in conflicts]
    if not ids:
        return []
    locked = list(ShowCrew.objects.select_for_update().filter(id__in=ids).values_list('id', 'show_id', 'person_id'))
    roots = {person_id for _, _, person_id in locked}
    groups = defaultdict(list)
    for person in Person.objects.select_for_update().filter(Q(id__in=roots) | Q(master_person_id__in=roots)):
        groups[person.master_person_id or person.id].append(person)
    shows = Show.objects.in_bulk({show_id for _, show_id, _ in locked})
    credits = []
    for credit_id, show_id, person_id in locked:
        group = groups[person_id]
        source_ids = {
            _source_id(p.get('id')) for p in data_map[show_id]['persons']
            if p.get('profession') in DIRECTOR_NAMES or p.get('enProfession') in DIRECTOR_NAMES
            or not (p.get('profession') or p.get('enProfession'))
        }
        if any(p.kinopoisk_person_id in source_ids for p in group if p.kinopoisk_person_id):
            continue
        tm_ids = {p.tmdb_id for p in group if p.tmdb_id}
        if tm_ids:
            tm_directors = _fresh_tmdb_directors(shows[show_id])
            if tm_directors is None or tm_ids & tm_directors:
                continue
        elif len(group) > 1:
            # An alias with no independent identity still requires review.
            continue
        credits.append((credit_id, show_id))
    if not credits:
        return []
    removed = {credit_id for credit_id, _ in credits}
    ShowCrew.objects.filter(id__in=removed).delete()
    mark_director_stats_dirty({show_id for _, show_id in credits})
    return [c for c in conflicts if c['wrong_credit_id'] in removed]
