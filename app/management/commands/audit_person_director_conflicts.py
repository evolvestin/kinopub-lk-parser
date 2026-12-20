import json

from django.core.management.base import BaseCommand
from django.db.models import Count
from django.db.models.functions import Lower, Trim
from django.db.models import Q

from app.models import Person, ShowCrew
from shared.constants import DIRECTOR_ROLES


class Command(BaseCommand):
    help = 'List same-name director credits with different KP IDs for manual verification.'

    def add_arguments(self, parser):
        parser.add_argument('--name', default=None)
        parser.add_argument('--after', default='')
        parser.add_argument('--limit', type=int, default=100)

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
            .order_by('normalized_name')[:max(0, options['limit'])]
        )
        for row in names.iterator():
            persons = list(people.filter(normalized_name=row['normalized_name']).values(
                'id', 'kinopoisk_person_id', 'kp_photo_url'
            ))
            ids = [person['id'] for person in persons]
            kp_ids = {person['id']: person['kinopoisk_person_id'] for person in persons}
            credits = ShowCrew.objects.filter(person_id__in=ids).filter(
                Q(profession__in=DIRECTOR_ROLES) | Q(en_profession__in=DIRECTOR_ROLES)
            ).values('id', 'show_id', 'person_id', 'profession', 'en_profession')
            by_show = {}
            for credit in credits:
                by_show.setdefault(credit['show_id'], []).append(credit)
            for show_id, entries in by_show.items():
                if len({kp_ids[entry['person_id']] for entry in entries}) > 1:
                    self.stdout.write(json.dumps({
                        'name': row['normalized_name'],
                        'show_id': show_id,
                        'people': persons,
                        'credits': entries,
                    }, ensure_ascii=False))
