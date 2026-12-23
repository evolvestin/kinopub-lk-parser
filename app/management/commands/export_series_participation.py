import gzip
import json
from itertools import groupby
from types import SimpleNamespace

from django.core.management.base import BaseCommand
from django.db.models import Q

from app.models import SeriesParticipation, SeriesParticipationScan, SeriesPersonIdentity
from app.management.commands.link_series_tmdb_ids import kp_title_id
from app.management.commands.link_series_tmdb_by_title import title_imdb_id


class Command(BaseCommand):
    help = 'Export source-reported TMDB series participation as portable gzip JSONL.'

    def add_arguments(self, parser):
        parser.add_argument('--file', required=True)
        parser.add_argument('--source', choices=('tmdb', 'tmdb_episode'), default='tmdb')

    def handle(self, *args, **options):
        source = options['source']
        rows = SeriesParticipation.objects.filter(source=source).order_by('show_id').values_list(
            'show_id', 'person__tmdb_id', 'person__name', 'role', 'episode_count'
        ).iterator(chunk_size=5000)
        groups = iter(groupby(rows, key=lambda row: row[0]))
        current = next(groups, None)
        scans = SeriesParticipationScan.objects.filter(source=source).filter(
            Q(show__tmdb_id__isnull=False) | Q(show__series_tmdb_link__title_verified=True)
        ).order_by(
            'show_id'
        ).values_list('show_id', 'show__tmdb_id', 'available', 'show__kinopub_id',
                      'show__series_tmdb_link__tmdb_id', 'show__series_tmdb_link__evidence_url',
                      'show__kinopoisk_url', 'show__imdb_id', 'show__imdb_url').iterator(chunk_size=2000)
        count = 0
        with gzip.open(options['file'], 'wt', encoding='utf-8') as out:
            for sid, tmdb, available, kinopub, linked_tmdb, evidence, kp_url, imdb_id, imdb_url in scans:
                while current and current[0] < sid:
                    current = next(groups, None)
                credits = []
                if current and current[0] == sid:
                    credits = [[pid, name, role, n] for _, pid, name, role, n in current[1] if pid]
                    current = next(groups, None)
                out.write(json.dumps({**({'source': source} if source != 'tmdb' else {}),
                                      'show': tmdb or linked_tmdb, 'kinopub': kinopub, 'tmdb_evidence': evidence,
                                      'kp_id': kp_title_id(kp_url),
                                      'imdb_title_id': title_imdb_id(SimpleNamespace(
                                          imdb_id=imdb_id, imdb_url=imdb_url
                                      )) if linked_tmdb else None,
                                      'available': available, 'credits': credits},
                                     ensure_ascii=False) + '\n')
                count += 1
            if source == 'tmdb':
                links = SeriesPersonIdentity.objects.order_by('tmdb_person_id').values_list(
                    'tmdb_person__tmdb_id', 'local_person__kinopoisk_person_id', 'evidence_url'
                )
                for tmdb, kp, evidence in links.iterator(chunk_size=2000):
                    if tmdb and kp:
                        out.write(json.dumps({'identity': [tmdb, kp, evidence]}) + '\n')
        self.stdout.write(f'Exported {count} series scans')
