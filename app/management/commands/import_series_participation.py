import gzip
import io
import json
import sys
from collections import defaultdict
from itertools import islice

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from app.models import Person, SeriesParticipation, SeriesParticipationScan, SeriesTmdbLink, Show
from app.management.commands.link_series_person_identities import save_pairs
from app.management.commands.link_series_tmdb_ids import kp_title_id
from app.management.commands.link_series_tmdb_by_title import title_imdb_id
from shared.constants import SERIES_TYPES


def validate(row):
    credits = row.get('credits')
    if not isinstance(row.get('available'), bool) or not isinstance(credits, list) or any(
        not isinstance(c, list) or len(c) != 4 or not isinstance(c[0], int)
        or not isinstance(c[1], str) or not isinstance(c[2], str) or len(c[2]) > 100
        or (c[3] is not None and (not isinstance(c[3], int) or c[3] < 0))
        for c in credits
    ):
        raise CommandError('Invalid archive record')
    if not row['available'] and credits:
        raise CommandError('Unavailable scan contains credits')


def match_batch(rows):
    direct, kinopub = defaultdict(list), defaultdict(list)
    shows = Show.objects.filter(type__in=SERIES_TYPES)
    for show in shows.filter(tmdb_id__in={r['show'] for r in rows}):
        direct[show.tmdb_id].append(show)
    for show in shows.filter(kinopub_id__in={r['kinopub'] for r in rows if r.get('kinopub')}):
        kinopub[show.kinopub_id].append(show)
    matches, used = [], set()
    for row in rows:
        evidence = row.get('tmdb_evidence') or ''
        if row.get('kinopub') and evidence.startswith('https://www.wikidata.org/entity/Q'):
            candidates = [s for s in kinopub[row['kinopub']]
                          if row.get('kp_id') and kp_title_id(s.kinopoisk_url) == row['kp_id']
                          and s.tmdb_id in (None, row['show'])]
        elif row.get('kinopub') and row.get('imdb_title_id') and evidence == (
            f"https://www.themoviedb.org/tv/{row['show']}"
        ):
            candidates = [s for s in kinopub[row['kinopub']]
                          if title_imdb_id(s) == row['imdb_title_id'] and s.tmdb_id in (None, row['show'])]
        else:
            candidates = direct[row['show']]
        if len(candidates) != 1 or candidates[0].pk in used:
            continue
        show = candidates[0]
        used.add(show.pk)
        matches.append((show, row))
    return matches


@transaction.atomic
def write_batch(matches, source='tmdb'):
    ids = [show.pk for show, _ in matches]
    list(Show.objects.select_for_update().filter(pk__in=ids).order_by('pk').values_list('pk', flat=True))
    names = {pid: name[:255] for _, row in matches for pid, name, _, _ in row['credits']}
    def lookup(ids):
        ids = sorted(ids)
        result = {}
        for start in range(0, len(ids), 1000):
            result.update(Person.objects.filter(tmdb_id__in=ids[start:start + 1000])
                          .values_list('tmdb_id', 'pk'))
        return result

    people = lookup(names)
    missing = names.keys() - people.keys()
    Person.objects.bulk_create([
        Person(tmdb_id=pid, name=names[pid]) for pid in sorted(missing)
    ], ignore_conflicts=True, batch_size=1000)
    people.update(lookup(missing))
    available_ids = [show.pk for show, row in matches if row['available']]
    if source == 'tmdb':
        SeriesParticipation.objects.filter(show_id__in=available_ids, source='tmdb_episode').delete()
        SeriesParticipationScan.objects.filter(show_id__in=available_ids, source='tmdb_episode').delete()
    replace_ids = available_ids if source == 'tmdb' else ids
    SeriesParticipation.objects.filter(show_id__in=replace_ids, source=source).delete()
    SeriesParticipation.objects.bulk_create([
        SeriesParticipation(show_id=show.pk, source=source, person_id=people[pid],
                            role=role, episode_count=count)
        for show, row in matches for pid, _, role, count in row['credits']
    ], batch_size=1000)
    SeriesParticipationScan.objects.bulk_create([
        SeriesParticipationScan(show_id=show.pk, source=source, available=row['available'])
        for show, row in matches
    ], update_conflicts=True, update_fields=['available', 'fetched_at', 'fingerprint', 'episode_data'],
       unique_fields=['show', 'source'], batch_size=1000)
    SeriesTmdbLink.objects.bulk_create([
        SeriesTmdbLink(show_id=show.pk, tmdb_id=row['show'], evidence_url=row['tmdb_evidence'],
                       title_verified=True)
        for show, row in matches if show.tmdb_id is None
    ], update_conflicts=True, update_fields=['tmdb_id', 'evidence_url', 'title_verified'],
       unique_fields=['show'], batch_size=1000)


class Command(BaseCommand):
    help = 'Import an exported series participation archive in batches.'

    def add_arguments(self, parser):
        parser.add_argument('--file', required=True, help='Gzip archive path, or - for stdin')
        parser.add_argument('--source', choices=('tmdb', 'tmdb_episode'), default='tmdb')
        parser.add_argument('--batch', type=int, default=200)
        parser.add_argument('--resume', action='store_true', help='Keep previously imported scans')
        mode = parser.add_mutually_exclusive_group(required=True)
        mode.add_argument('--dry-run', action='store_true')
        mode.add_argument('--apply', action='store_true')

    def handle(self, *args, **options):
        if options['batch'] < 1:
            raise CommandError('Batch must be positive')
        scans = skipped = links = 0
        archive = (io.TextIOWrapper(gzip.GzipFile(fileobj=sys.stdin.buffer), encoding='utf-8')
                   if options['file'] == '-' else gzip.open(options['file'], 'rt', encoding='utf-8'))
        with archive as stream:
            records = (json.loads(line) for line in stream)
            next_report = 500
            while batch := list(islice(records, options['batch'])):
                rows = []
                identities = []
                for row in batch:
                    if 'identity' in row:
                        if options['source'] != 'tmdb':
                            raise CommandError('Unexpected identity record')
                        identities.append(row['identity'])
                    else:
                        if row.get('source', 'tmdb') != options['source']:
                            raise CommandError('Archive source does not match --source')
                        validate(row)
                        rows.append(row)
                matches = match_batch(rows) if rows else []
                skipped += len(rows) - len(matches)
                if options['resume'] and matches:
                    done = set(SeriesParticipationScan.objects.filter(
                        source=options['source'], show_id__in=[show.pk for show, _ in matches]
                    ).values_list('show_id', flat=True))
                    pending = [(show, row) for show, row in matches if show.pk not in done]
                else:
                    pending = matches
                if options['apply'] and pending:
                    write_batch(pending, options['source'])
                scans += len(matches)
                if options['apply'] and identities:
                    people = dict(Person.objects.filter(
                        tmdb_id__in=[tm for tm, _, _ in identities], series_identity__isnull=True
                    ).values_list('tmdb_id', 'pk'))
                    pairs = defaultdict(set)
                    for tm, kp, evidence in identities:
                        if tm in people and evidence.startswith('https://'):
                            pairs[tm].add((kp, evidence))
                    links += save_pairs([(people[tm], tm) for tm in pairs], pairs, True)
                if scans >= next_report:
                    self.stdout.write(f'series={scans} skipped={skipped} applied={options["apply"]}')
                    self.stdout.flush()
                    next_report = (scans // 500 + 1) * 500
        self.stdout.write(f'series={scans} skipped={skipped} new_links={links} applied={options["apply"]}')
