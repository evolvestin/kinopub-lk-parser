"""Resolve series-credit identities using explicit external identifiers."""
from collections import defaultdict
from time import sleep

import requests
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Exists, OuterRef

from app.models import Person, SeriesParticipation, SeriesPersonIdentity, ShowCrew
from app.services.wikidata import wikidata_query


def wikidata_pairs(ids):
    values = ' '.join(f'"{int(value)}"' for value in ids)
    query = (
        'SELECT ?item ?tm ?kp WHERE { VALUES ?tm { ' + values +
        ' } ?item wdt:P4985 ?tm; wdt:P2604 ?kp. }'
    )
    pairs = defaultdict(set)
    for row in wikidata_query(query):
        tm, kp, item = (row[k]['value'] for k in ('tm', 'kp', 'item'))
        if tm.isdigit() and kp.isdigit() and item.startswith('http://www.wikidata.org/entity/Q'):
            pairs[int(tm)].add((int(kp), item.replace('http://', 'https://')))
    return pairs


def save_identity(tmdb_id, kp_id, evidence):
    with transaction.atomic():
        source = Person.objects.select_for_update().filter(tmdb_id=tmdb_id).first()
        candidates = list(Person.objects.filter(kinopoisk_person_id=kp_id).select_related('master_person'))
        roots = {p.master_person_id or p.pk for p in candidates}
        if not source or len(roots) != 1:
            return False
        root = roots.pop()
        if source.pk == root or source.master_person_id == root:
            return False
        if source.master_person_id or source.aliases.exists():
            return False
        if Person.objects.filter(pk=root, tmdb_id__isnull=False).exclude(pk=source.pk).exists() or (
            Person.objects.filter(master_person_id=root, tmdb_id__isnull=False).exclude(pk=source.pk).exists()
        ):
            return False
        if SeriesPersonIdentity.objects.filter(local_person_id=root).exclude(tmdb_person=source).exists():
            return False
        _, created = SeriesPersonIdentity.objects.get_or_create(
            tmdb_person=source, defaults={'local_person_id': root, 'evidence_url': evidence}
        )
        return created


def save_pairs(batch, pairs, apply):
    kp_ids = {kp for matches in pairs.values() for kp, _ in matches}
    roots = defaultdict(set)
    for kp, pid, master in Person.objects.filter(kinopoisk_person_id__in=kp_ids).values_list(
        'kinopoisk_person_id', 'id', 'master_person_id'
    ):
        roots[kp].add(master or pid)
    occupied = set(SeriesPersonIdentity.objects.filter(
        local_person_id__in={root for group in roots.values() for root in group}
    ).values_list('local_person_id', flat=True))
    root_ids = {root for group in roots.values() for root in group}
    occupied.update(Person.objects.filter(pk__in=root_ids, tmdb_id__isnull=False).values_list('pk', flat=True))
    occupied.update(Person.objects.filter(master_person_id__in=root_ids, tmdb_id__isnull=False)
                    .values_list('master_person_id', flat=True))
    safe_sources = set(Person.objects.filter(pk__in=[pid for pid, _ in batch], master_person__isnull=True)
                       .exclude(aliases__isnull=False).values_list('pk', flat=True))
    proposed = defaultdict(list)
    for pid, tm in batch:
        matches = pairs.get(tm, set())
        if len(matches) == 1:
            kp, evidence = next(iter(matches))
            if len(roots[kp]) == 1:
                root = next(iter(roots[kp]))
                if pid in safe_sources and root != pid and root not in occupied:
                    proposed[root].append((pid, evidence))
    rows = [
        SeriesPersonIdentity(tmdb_person_id=items[0][0], local_person_id=root, evidence_url=items[0][1])
        for root, items in proposed.items() if len(items) == 1
    ]
    if apply:
        SeriesPersonIdentity.objects.bulk_create(rows, ignore_conflicts=True)
    return len(rows)


def link_identity_batch(after, size, apply):
    batch = list(Person.objects.filter(
        pk__gt=after, tmdb_id__isnull=False, series_identity__isnull=True,
        kinopoisk_person_id__isnull=True,
        pk__in=SeriesParticipation.objects.values('person_id'),
    ).order_by('pk').values_list('pk', 'tmdb_id')[:size])
    if not batch:
        return 0, 0, after
    pairs = wikidata_pairs([tm for _, tm in batch])
    return len(batch), save_pairs(batch, pairs, apply), batch[-1][0]


def link_kp_identity_batch(after, size, apply):
    crew = ShowCrew.objects.filter(person_id=OuterRef('pk'), show__seriesparticipationscan__source='tmdb')
    batch = list(Person.objects.filter(pk__gt=after, kinopoisk_person_id__isnull=False)
                 .filter(Exists(crew)).order_by('pk').values_list('pk', 'kinopoisk_person_id')[:size])
    if not batch:
        return 0, 0, after
    ids = {kp for _, kp in batch}
    values = ' '.join(f'"{kp}"' for kp in ids)
    query = ('SELECT ?item ?kp ?tm WHERE { VALUES ?kp { ' + values +
             ' } ?item wdt:P2604 ?kp; wdt:P4985 ?tm. }')
    matches = defaultdict(set)
    for row in wikidata_query(query):
        kp, tm, item = (row[k]['value'] for k in ('kp', 'tm', 'item'))
        if kp.isdigit() and tm.isdigit() and item.startswith('http://www.wikidata.org/entity/Q'):
            matches[int(kp)].add((int(tm), item.replace('http://', 'https://')))
    tm_ids = {tm for group in matches.values() for tm, _ in group}
    people = dict(Person.objects.filter(tmdb_id__in=tm_ids, series_identity__isnull=True,
                                         pk__in=SeriesParticipation.objects.values('person_id'))
                  .values_list('tmdb_id', 'pk'))
    pairs = defaultdict(set)
    for kp, group in matches.items():
        if len(group) == 1:
            tm, evidence = next(iter(group))
            if tm in people:
                pairs[tm].add((kp, evidence))
    sources = [(people[tm], tm) for tm in pairs]
    return len(batch), save_pairs(sources, pairs, apply), batch[-1][0]


class Command(BaseCommand):
    help = 'Resolve series-credit TMDB/Kinopoisk identities using Wikidata or a reviewed pair.'

    def add_arguments(self, parser):
        parser.add_argument('--after', type=int, default=0)
        parser.add_argument('--limit', type=int, default=2000)
        parser.add_argument('--batch', type=int, default=500)
        parser.add_argument('--all', action='store_true')
        parser.add_argument('--by-kp', action='store_true')
        parser.add_argument('--apply', action='store_true')
        parser.add_argument('--tmdb-id', type=int)
        parser.add_argument('--kp-id', type=int)
        parser.add_argument('--evidence')

    def handle(self, *args, **options):
        if options['tmdb_id']:
            if not options['kp_id'] or not (options['evidence'] or '').startswith('https://'):
                raise CommandError('Provide --kp-id and an HTTPS --evidence URL')
            if options['apply']:
                self.stdout.write(f"linked={save_identity(options['tmdb_id'], options['kp_id'], options['evidence'])}")
            return
        if options['limit'] < 1 or not 1 <= options['batch'] <= 2000:
            raise CommandError('Use a positive limit and a batch between 1 and 2000')
        after, checked, linked = options['after'], 0, 0
        while options['all'] or checked < options['limit']:
            size = options['batch'] if options['all'] else min(options['batch'], options['limit'] - checked)
            try:
                lookup = link_kp_identity_batch if options['by_kp'] else link_identity_batch
                n, matches, after = lookup(after, size, options['apply'])
            except requests.RequestException as exc:
                raise CommandError(f'Wikidata request failed after person {after}: {type(exc).__name__}') from None
            if not n:
                break
            linked += matches
            checked += n
            self.stdout.write(f'checked={checked} matches={linked} next_after={after}')
            self.stdout.flush()
            sleep(1)
