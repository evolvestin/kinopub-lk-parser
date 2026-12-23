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


def record_tmdb_director_evidence(show, media_type, crew, *, linked_tmdb_id=None, kp_movie_id=None):
    """Store the complete director list from the title response already fetched."""
    title_id = show.tmdb_id or _source_id(linked_tmdb_id)
    if media_type not in {'movie', 'tv'} or not title_id or (not show.tmdb_id and not _source_id(kp_movie_id)):
        return
    target = Show.objects.filter(pk=show.pk, tmdb_id=show.tmdb_id, type=show.type)
    if not isinstance(crew, list) or any(not isinstance(row, dict) for row in crew):
        target.update(tmdb_director_evidence=None)
        return
    directors = [row for row in crew if row.get('job') == 'Director']
    if not directors or any(not _source_id(row.get('id')) for row in directors):
        target.update(tmdb_director_evidence=None)
        return
    evidence = {
        'show_id': title_id, 'show_type': show.type, 'media_type': media_type,
        'kp_movie_id': _source_id(kp_movie_id) if not show.tmdb_id else None,
        'director_ids': sorted({_source_id(row['id']) for row in directors}),
        'fetched_at': timezone.now().isoformat(),
    }
    target.update(tmdb_director_evidence=evidence)


def _fresh_tmdb_directors(show, source_item):
    evidence = show.tmdb_director_evidence
    if not isinstance(evidence, dict) or evidence.get('show_type') != show.type:
        return None
    if show.tmdb_id:
        if evidence.get('show_id') != show.tmdb_id:
            return None
    else:
        external = source_item.get('externalId') or {}
        if (not isinstance(external, dict) or not _source_id(source_item.get('id'))
                or evidence.get('kp_movie_id') != _source_id(source_item.get('id'))
                or not _source_id(external.get('tmdb'))
                or evidence.get('show_id') != _source_id(external.get('tmdb'))):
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


def refresh_linked_tmdb_director_evidence(data_map):
    """Fetch TMDB titles only for existing director conflicts lacking fresh evidence.

    The Poiskkino movie response supplies the cross-reference. No additional
    Poiskkino requests are made.
    """
    from concurrent.futures import ThreadPoolExecutor
    from threading import local
    from app.services.tmdb_client import TMDBClient, create_tmdb_session, SafeTMDBRequestError

    conflicts = find_source_director_conflicts(data_map)
    if not conflicts:
        return
    roots = set(ShowCrew.objects.filter(
        id__in=[c['wrong_credit_id'] for c in conflicts]
    ).values_list('person_id', flat=True))
    with_tmdb = set(Person.objects.filter(
        Q(id__in=roots) | Q(master_person_id__in=roots), tmdb_id__isnull=False,
    ).values_list('id', 'master_person_id'))
    tm_roots = {master or pid for pid, master in with_tmdb}
    show_ids = set(ShowCrew.objects.filter(
        id__in=[c['wrong_credit_id'] for c in conflicts], person_id__in=tm_roots,
    ).values_list('show_id', flat=True))
    jobs = []
    for show in Show.objects.filter(id__in=show_ids):
        item = data_map[show.id]
        external = item.get('externalId') or {}
        linked = _source_id(external.get('tmdb')) if isinstance(external, dict) else None
        if show.tmdb_id and linked and show.tmdb_id != linked:
            continue
        title_id = show.tmdb_id or linked
        if not title_id or _fresh_tmdb_directors(show, item) is not None:
            continue
        media = 'tv' if 'series' in show.type.lower() or show.type == 'TV Show' else 'movie'
        jobs.append((show, media, title_id, item.get('id')))
    if not jobs:
        return
    thread = local()

    def fetch(job):
        show, media, title_id, kp_id = job
        if not hasattr(thread, 'client'):
            thread.client = TMDBClient(session=create_tmdb_session())
        try:
            detail = thread.client.get_details(title_id, media)
            if detail and detail.get('id') == title_id and isinstance(detail.get('credits'), dict):
                return job, detail['credits'].get('crew')
        except SafeTMDBRequestError:
            pass
        return job, None

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(fetch, jobs))
    for (show, media, title_id, kp_id), crew in results:
        record_tmdb_director_evidence(show, media, crew, linked_tmdb_id=title_id, kp_movie_id=kp_id)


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
            source_less = not (person.kinopoisk_person_id or person.tmdb_id or person.kp_photo_url)
            tmdb_only = bool(person.tmdb_id and not person.kinopoisk_person_id and not person.kp_photo_url)
            if (person.master_person_id or (not source_less and not tmdb_only and (
                    not person.kinopoisk_person_id or person.kinopoisk_person_id in director_ids
                    or not person.kp_photo_url))):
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
            if (source_less or tmdb_only or person.kp_photo_url != correct_photo) and correct.person_id != person.id:
                conflicts.append({
                    'show_id': show_id, 'wrong_credit_id': entry.id,
                    'correct_credit_id': correct.id,
                    'wrong_kp_id': person.kinopoisk_person_id, 'correct_kp_id': source_id,
                    'tmdb_only': tmdb_only,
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
    conflict_by_credit = {c['wrong_credit_id']: c for c in conflicts}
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
            tm_directors = _fresh_tmdb_directors(shows[show_id], data_map[show_id])
            conflict = conflict_by_credit[credit_id]
            # Both title sources identify one director under the same name.
            # Remove the duplicate credit only. Preserve both identity rows.
            if conflict.get('tmdb_only') and len(group) == 1 and tm_directors is not None and tm_ids <= tm_directors:
                credits.append((credit_id, show_id))
                continue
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
