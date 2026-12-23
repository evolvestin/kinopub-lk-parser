import re
from collections import defaultdict
from time import sleep
from urllib.parse import urlparse

import requests
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Exists, OuterRef

from app.models import SeriesTmdbLink, Show, ShowCrew
from app.services.wikidata import wikidata_query
from shared.constants import SERIES_TYPES


def kp_title_id(url):
    parsed = urlparse(url or '')
    if parsed.hostname not in ('kinopoisk.ru', 'www.kinopoisk.ru'):
        return None
    match = re.fullmatch(r'/(?:film|series)/([1-9]\d*)/?', parsed.path)
    return int(match.group(1)) if match else None


def link_series_ids(after=0, size=100, apply=False):
    shows = list(Show.objects.filter(tmdb_id__isnull=True, series_tmdb_link__isnull=True,
                                    type__in=SERIES_TYPES, pk__gt=after)
                 .filter(Exists(ShowCrew.objects.filter(show_id=OuterRef('pk'))))
                 .exclude(kinopoisk_url__isnull=True).exclude(kinopoisk_url='')
                 .order_by('pk').only('id', 'kinopoisk_url')[:size])
    if not shows:
        return 0, 0, after
    ids = {kp_title_id(show.kinopoisk_url) for show in shows} - {None}
    matches = defaultdict(set)
    if ids:
        values = ' '.join(f'"{value}"' for value in ids)
        query = ('SELECT ?item ?kp ?tm WHERE { VALUES ?kp { ' + values +
                 ' } ?item wdt:P2603 ?kp; wdt:P4983 ?tm. }')
        for row in wikidata_query(query):
            kp, tm, item = (row[key]['value'] for key in ('kp', 'tm', 'item'))
            if kp.isdigit() and tm.isdigit() and item.startswith('http://www.wikidata.org/entity/Q'):
                matches[int(kp)].add((int(tm), item.replace('http://', 'https://')))
    updates = []
    for show in shows:
        result = matches.get(kp_title_id(show.kinopoisk_url), set())
        if len(result) == 1:
            tm, evidence = next(iter(result))
            updates.append(SeriesTmdbLink(show=show, tmdb_id=tm, evidence_url=evidence))
    if apply:
        SeriesTmdbLink.objects.bulk_create(updates, ignore_conflicts=True)
    return len(shows), len(updates), shows[-1].pk


class Command(BaseCommand):
    help = 'Find missing series TMDB identifiers using explicit Wikidata title identifiers.'

    def add_arguments(self, parser):
        parser.add_argument('--after', type=int, default=0)
        parser.add_argument('--all', action='store_true')
        parser.add_argument('--apply', action='store_true')

    def handle(self, *args, **options):
        after, checked, linked = options['after'], 0, 0
        while True:
            try:
                n, count, after = link_series_ids(after, 100, options['apply'])
            except requests.RequestException as exc:
                raise CommandError(f'Wikidata request failed after show {after}: {type(exc).__name__}') from None
            checked += n
            linked += count
            self.stdout.write(f'checked={checked} matches={linked} next_after={after}')
            self.stdout.flush()
            if not options['all'] or not n:
                break
            sleep(1)
