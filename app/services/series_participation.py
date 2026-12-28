"""Source-reported series participation, counted independently of viewing history."""

from collections import defaultdict
import hashlib
import json
from django.db import transaction
from django.utils import timezone

from app.models import Person, SeriesParticipation, SeriesParticipationScan
from app.services.credit_roles import credit_role


def tmdb_credit_fingerprint(payload):
    """Ignore ordering and presentation fields in TMDB credit responses."""
    if not isinstance(payload, dict) or not all(isinstance(payload.get(k), list) for k in ('cast', 'crew')):
        return ''
    rows = []
    for kind in ('cast', 'crew'):
        for person in payload[kind]:
            if not isinstance(person, dict):
                return ''
            jobs = person.get('jobs', []) if kind == 'crew' else []
            if not isinstance(jobs, list) or any(not isinstance(job, dict) for job in jobs):
                return ''
            rows.append((kind, person.get('id'), person.get('total_episode_count'),
                         sorted((json.dumps([j.get('job'), j.get('episode_count')], sort_keys=True)
                                 for j in jobs))))
    return hashlib.sha256(json.dumps(sorted(json.dumps(row, sort_keys=True) for row in rows)).encode()).hexdigest()


def resolve_job_count(values, total):
    if len(values) == 1:
        return values[0]
    if type(total) is int and total >= 0 and total in values:
        return total
    return None


@transaction.atomic
def replace_series_participation(show, source, entries):
    type(show).objects.select_for_update().only('pk').get(pk=show.pk)
    if source == 'tmdb':
        SeriesParticipation.objects.filter(show=show, source='tmdb_episode').delete()
        SeriesParticipationScan.objects.filter(show=show, source='tmdb_episode').delete()
    SeriesParticipation.objects.filter(show=show, source=source).delete()
    SeriesParticipation.objects.bulk_create([
        SeriesParticipation(show=show, source=source, person_id=pid, role=role, episode_count=count)
        for pid, role, count in entries
    ])
    SeriesParticipationScan.objects.update_or_create(show=show, source=source, defaults={'available': True})


@transaction.atomic
def store_tmdb_series_participation(show, payload):
    """Store TMDB aggregate counts. Overlapping jobs cannot safely be added."""
    if not isinstance(payload, dict) or not all(isinstance(payload.get(k), list) for k in ('cast', 'crew')):
        return False
    raw = []
    for kind in ('cast', 'crew'):
        for person in payload[kind]:
            if not isinstance(person, dict) or not person.get('id') or not person.get('name'):
                return False
            tid, name = int(person['id']), person['name']
            total = person.get('total_episode_count')
            total = total if isinstance(total, int) and total >= 0 else None
            if kind == 'cast':
                raw.append((tid, name, 'actor', total))
                continue
            jobs = person.get('jobs')
            if not isinstance(jobs, list):
                return False
            counts = defaultdict(list)
            for job in jobs:
                if not isinstance(job, dict) or not job.get('job'):
                    return False
                role = credit_role(job['job'])
                n = job.get('episode_count')
                counts[role].append(n if isinstance(n, int) and n >= 0 else None)
            for role, values in counts.items():
                count = resolve_job_count(values, total)
                raw.append((tid, name, role, count))
    ids = {row[0] for row in raw}
    people = Person.objects.in_bulk(ids, field_name='tmdb_id')
    if ids - people.keys():
        names = {tid: name for tid, name, _, _ in raw}
        Person.objects.bulk_create(
            [Person(tmdb_id=tid, name=names[tid]) for tid in ids - people.keys()],
            ignore_conflicts=True,
        )
        people = Person.objects.in_bulk(ids, field_name='tmdb_id')
    grouped = defaultdict(list)
    for tid, _, role, count in raw:
        grouped[(people[tid].pk, role)].append(count)
    entries = [
        (pid, role, values[0] if len(set(values)) == 1 else None)
        for (pid, role), values in grouped.items()
    ]
    fingerprint = tmdb_credit_fingerprint(payload)
    with transaction.atomic():
        type(show).objects.select_for_update().only('pk').get(pk=show.pk)
        scan = SeriesParticipationScan.objects.filter(show=show, source='tmdb').first()
        if fingerprint and scan and scan.fingerprint == fingerprint and scan.available:
            SeriesParticipationScan.objects.filter(pk=scan.pk).update(fetched_at=timezone.now())
            return True
        if fingerprint and scan and not scan.fingerprint and scan.available:
            previous = set(SeriesParticipation.objects.filter(show=show, source='tmdb')
                           .values_list('person_id', 'role', 'episode_count'))
            if previous == set(entries):
                SeriesParticipationScan.objects.filter(pk=scan.pk).update(
                    fingerprint=fingerprint, fetched_at=timezone.now())
                return True
        replace_series_participation(show, 'tmdb', entries)
        SeriesParticipationScan.objects.filter(show=show, source='tmdb').update(fingerprint=fingerprint)
    return True
