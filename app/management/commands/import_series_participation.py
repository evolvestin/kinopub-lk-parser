import gzip
import io
import json
import sys

from django.core.management.base import BaseCommand, CommandError

from app.models import Person, SeriesParticipationScan, SeriesTmdbLink, Show
from app.services.series_participation import replace_series_participation
from app.management.commands.link_series_person_identities import save_pairs
from app.management.commands.link_series_tmdb_ids import kp_title_id
from app.management.commands.link_series_tmdb_by_title import title_imdb_id
from shared.constants import SERIES_TYPES


class Command(BaseCommand):
    help = 'Import an exported series participation archive. Dry run unless --apply is supplied.'

    def add_arguments(self, parser):
        parser.add_argument('--file', required=True, help='Gzip archive path, or - for stdin')
        mode = parser.add_mutually_exclusive_group(required=True)
        mode.add_argument('--dry-run', action='store_true', help='Validate only, without database writes')
        mode.add_argument('--apply', action='store_true', help='Write validated records')

    def handle(self, *args, **options):
        scans = skipped = links = 0
        identities = []

        def flush_identities():
            nonlocal links
            if not identities or not options['apply']:
                identities.clear()
                return
            people = dict(Person.objects.filter(
                tmdb_id__in=[tm for tm, _, _ in identities], series_identity__isnull=True
            ).values_list('tmdb_id', 'pk'))
            pairs = {}
            for tm, kp, evidence in identities:
                if tm in people and evidence.startswith('https://'):
                    pairs.setdefault(tm, set()).add((kp, evidence))
            links += save_pairs([(people[tm], tm) for tm in pairs], pairs, True)
            identities.clear()

        archive = (io.TextIOWrapper(gzip.GzipFile(fileobj=sys.stdin.buffer), encoding='utf-8')
                   if options['file'] == '-' else gzip.open(options['file'], 'rt', encoding='utf-8'))
        with archive as stream:
            for line in stream:
                row = json.loads(line)
                if 'identity' in row:
                    tmdb, kp, evidence = row['identity']
                    identities.append((tmdb, kp, evidence))
                    if len(identities) >= 500:
                        flush_identities()
                    continue
                matches = []
                if row.get('kinopub') and (row.get('tmdb_evidence') or '').startswith(
                    'https://www.wikidata.org/entity/Q'
                ):
                    matches = list(Show.objects.filter(
                        kinopub_id=row['kinopub'], type__in=SERIES_TYPES
                    )[:2])
                    matches = [show for show in matches if row.get('kp_id') and
                               kp_title_id(show.kinopoisk_url) == row['kp_id'] and
                               show.tmdb_id in (None, row['show'])]
                elif row.get('kinopub') and row.get('imdb_title_id') and row.get('tmdb_evidence') == (
                    f"https://www.themoviedb.org/tv/{row['show']}"
                ):
                    matches = list(Show.objects.filter(
                        kinopub_id=row['kinopub'], type__in=SERIES_TYPES
                    )[:2])
                    matches = [show for show in matches if title_imdb_id(show) == row['imdb_title_id']
                               and show.tmdb_id in (None, row['show'])]
                else:
                    matches = list(Show.objects.filter(tmdb_id=row['show'], type__in=SERIES_TYPES)[:2])
                if len(matches) != 1:
                    skipped += 1
                    continue
                credits = row['credits']
                if not isinstance(row['available'], bool) or any(
                    not isinstance(c, list) or len(c) != 4 or not isinstance(c[0], int)
                    or not isinstance(c[1], str) or not isinstance(c[2], str)
                    or (c[3] is not None and (not isinstance(c[3], int) or c[3] < 0))
                    for c in credits
                ):
                    raise CommandError('Invalid archive record')
                if not row['available'] and credits:
                    raise CommandError('Unavailable scan contains credits')
                if options['apply']:
                    show = matches[0]
                    if show.tmdb_id is None:
                        SeriesTmdbLink.objects.update_or_create(show=show, defaults={
                            'tmdb_id': row['show'], 'evidence_url': row['tmdb_evidence'],
                            'title_verified': True
                        })
                    if row['available']:
                        names = {pid: name for pid, name, _, _ in credits}
                        people = Person.objects.in_bulk(names, field_name='tmdb_id')
                        Person.objects.bulk_create([
                            Person(tmdb_id=pid, name=names[pid][:255]) for pid in names.keys() - people.keys()
                        ], ignore_conflicts=True)
                        people = Person.objects.in_bulk(names, field_name='tmdb_id')
                        entries = [(people[pid].pk, role, n) for pid, _, role, n in credits]
                        replace_series_participation(show, 'tmdb', entries)
                    else:
                        SeriesParticipationScan.objects.update_or_create(
                            show=show, source='tmdb', defaults={'available': False}
                        )
                scans += 1
                if scans % 500 == 0:
                    self.stdout.write(f'series={scans} skipped={skipped} applied={options["apply"]}')
                    self.stdout.flush()
        flush_identities()
        self.stdout.write(f'series={scans} skipped={skipped} new_links={links} applied={options["apply"]}')
