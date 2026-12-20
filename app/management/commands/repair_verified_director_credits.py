import json
from urllib.parse import urlparse

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import F

from app.models import ShowCrew, UserStatsAggregate, ViewHistory, ViewUserGroup
from shared.constants import DIRECTOR_ROLES


class Command(BaseCommand):
    help = 'Remove reviewed incorrect director credits when the correct credit already exists.'

    def add_arguments(self, parser):
        parser.add_argument('review_file', help='JSON array of individually reviewed corrections.')
        parser.add_argument('--apply', action='store_true')

    def handle(self, *args, **options):
        try:
            with open(options['review_file'], encoding='utf-8') as source:
                records = json.load(source)
        except (OSError, ValueError) as exc:
            raise CommandError('Cannot read review file') from exc
        if not isinstance(records, list):
            raise CommandError('Expected a JSON array')

        seen = set()
        shows = set()
        with transaction.atomic():
            for record in records:
                try:
                    wrong_id = int(record['wrong_credit_id'])
                    right_id = int(record['correct_credit_id'])
                    wrong_kp = int(record['wrong_kp_id'])
                    right_kp = int(record['correct_kp_id'])
                    url = urlparse(record['source_url'])
                except (KeyError, TypeError, ValueError) as exc:
                    raise CommandError('Invalid review record') from exc
                if url.scheme != 'https' or not url.hostname or wrong_id in seen:
                    raise CommandError('Expected a source URL and unique incorrect credit')
                seen.add(wrong_id)
                credits = {
                    credit.id: credit for credit in ShowCrew.objects.select_for_update()
                    .select_related('person').filter(id__in=[wrong_id, right_id])
                }
                wrong, right = credits.get(wrong_id), credits.get(right_id)
                def is_director(credit):
                    return credit.profession in DIRECTOR_ROLES or credit.en_profession in DIRECTOR_ROLES

                if (
                    not wrong or not right or wrong.show_id != right.show_id
                    or wrong_kp == right_kp
                    or wrong.person.kinopoisk_person_id != wrong_kp
                    or right.person.kinopoisk_person_id != right_kp
                    or not is_director(wrong) or not is_director(right)
                ):
                    raise CommandError(f'Credit evidence changed for {wrong_id}')
                shows.add(wrong.show_id)
                self.stdout.write(json.dumps({
                    'wrong_credit_id': wrong_id, 'correct_credit_id': right_id,
                    'show_id': wrong.show_id, 'source_url': record['source_url'],
                    'applied': options['apply'],
                }))
                if options['apply']:
                    wrong.delete()
            if options['apply'] and shows:
                users = set(ViewHistory.objects.filter(show_id__in=shows).values_list(
                    'users__id', flat=True
                )) - {None}
                group_users = set(ViewUserGroup.objects.filter(users__id__in=users).values_list(
                    'users__id', flat=True
                ))
                UserStatsAggregate.objects.filter(user_id__in=users | group_users).update(
                    dirty=True, dirty_version=F('dirty_version') + 1
                )
