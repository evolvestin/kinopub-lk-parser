import json
from collections import defaultdict

from django.core.management.base import BaseCommand
from django.db.models import Count, Q
from django.db.models.functions import Lower, Trim

from app.models import Person, ShowCrew
from shared.constants import DIRECTOR_ROLES


class Command(BaseCommand):
    help = 'Export director credit conflicts for source verification as JSON Lines.'

    def add_arguments(self, parser):
        parser.add_argument('--name', default=None)
        parser.add_argument('--after', default='')
        parser.add_argument('--limit', type=int, default=0, help='Maximum name groups, 0 for all.')

    def handle(self, *args, **options):
        people = Person.objects.filter(
            master_person__isnull=True, kinopoisk_person_id__isnull=False
        ).annotate(normalized_name=Lower(Trim('name')))
        names = people.filter(normalized_name__gt=options['after'])
        if options['name']:
            names = names.filter(normalized_name=options['name'].strip().lower())
        names = (
            names.values('normalized_name')
            .annotate(ids=Count('kinopoisk_person_id', distinct=True))
            .filter(ids__gt=1)
            .order_by('normalized_name')
            .values_list('normalized_name', flat=True)
        )
        if options['limit'] > 0:
            names = names[:options['limit']]
        names = list(names)
        selected_names = set(names)
        people_by_name = defaultdict(list)
        # Scan the indexed identity rows once. Filtering on LOWER(TRIM(name))
        # for every page otherwise rescans the entire person table repeatedly.
        for person in people.values('id', 'normalized_name', 'kinopoisk_person_id').iterator(
            chunk_size=10000
        ):
            if person['normalized_name'] in selected_names:
                people_by_name[person['normalized_name']].append(person)
        conflicts = 0
        for offset in range(0, len(names), 500):
            rows = (
                person for name in names[offset:offset + 500] for person in people_by_name[name]
            )
            persons = {row['id']: row for row in rows}
            credits = ShowCrew.objects.filter(person_id__in=persons).filter(
                Q(profession__in=DIRECTOR_ROLES) | Q(en_profession__in=DIRECTOR_ROLES)
            ).values('id', 'show_id', 'person_id', 'profession', 'en_profession')
            groups = defaultdict(list)
            for credit in credits.iterator(chunk_size=5000):
                name = persons[credit['person_id']]['normalized_name']
                groups[(name, credit['show_id'])].append(credit)
            for (name, show_id), entries in groups.items():
                ids = {persons[e['person_id']]['kinopoisk_person_id'] for e in entries}
                if len(ids) < 2:
                    continue
                conflicts += 1
                self.stdout.write(json.dumps({
                    'name': name,
                    'show_id': show_id,
                    'people': [persons[pid] for pid in sorted({e['person_id'] for e in entries})],
                    'credits': entries,
                    'status': 'requires_source_verification',
                }, ensure_ascii=False))
        self.stderr.write(f'Names examined: {len(names)}; show conflicts: {conflicts}')
