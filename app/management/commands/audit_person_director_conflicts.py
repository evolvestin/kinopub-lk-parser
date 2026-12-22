import json

from django.core.management.base import BaseCommand, CommandError
from django.db import OperationalError, connection, transaction

from shared.constants import DIRECTOR_ROLES


QUERY = """
WITH names AS MATERIALIZED (
    SELECT lower(btrim(name)) AS n
    FROM app_person
    WHERE master_person_id IS NULL AND kinopoisk_person_id IS NOT NULL
      AND lower(btrim(name)) > %s
      AND (%s = '' OR lower(btrim(name)) = %s)
    GROUP BY lower(btrim(name))
    HAVING count(DISTINCT kinopoisk_person_id) > 1
    ORDER BY n
    LIMIT %s
), people AS MATERIALIZED (
    SELECT p.id, p.kinopoisk_person_id, names.n
    FROM app_person p
    JOIN names ON names.n = lower(btrim(p.name))
    WHERE p.master_person_id IS NULL AND p.kinopoisk_person_id IS NOT NULL
)
SELECT c.show_id, p.n,
       jsonb_agg(DISTINCT jsonb_build_object(
           'id', p.id, 'normalized_name', p.n,
           'kinopoisk_person_id', p.kinopoisk_person_id)),
       jsonb_agg(DISTINCT jsonb_build_object(
           'id', c.id, 'show_id', c.show_id, 'person_id', c.person_id,
           'profession', c.profession, 'en_profession', c.en_profession))
FROM people p JOIN app_showcrew c ON c.person_id = p.id
WHERE c.profession = ANY(%s) OR c.en_profession = ANY(%s)
GROUP BY c.show_id, p.n
HAVING count(DISTINCT p.kinopoisk_person_id) > 1
ORDER BY p.n, c.show_id
"""


class Command(BaseCommand):
    help = 'Export director credit conflicts for source verification as JSON Lines.'

    def add_arguments(self, parser):
        parser.add_argument('--name', default=None)
        parser.add_argument('--after', default='')
        parser.add_argument('--limit', type=int, default=0, help='Maximum name groups, 0 for all.')
        parser.add_argument('--timeout', type=int, default=120, help='Database timeout in seconds.')

    def handle(self, *args, **options):
        if options['limit'] < 0 or options['timeout'] < 1:
            raise CommandError('Limit must be nonnegative and timeout must be positive.')
        name = (options['name'] or '').strip().lower()
        count = 0
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SELECT set_config('jit', 'off', true)")
                    cursor.execute("SELECT set_config('statement_timeout', %s, true)",
                                   [f"{options['timeout']}s"])
                    cursor.execute(QUERY, [
                        options['after'], name, name, options['limit'] or None,
                        DIRECTOR_ROLES, DIRECTOR_ROLES,
                    ])
                    while rows := cursor.fetchmany(1000):
                        for show_id, normalized_name, people, credits in rows:
                            if isinstance(people, str):
                                people = json.loads(people)
                            if isinstance(credits, str):
                                credits = json.loads(credits)
                            self.stdout.write(json.dumps({
                                'name': normalized_name,
                                'show_id': show_id,
                                'people': sorted(people, key=lambda p: p['id']),
                                'credits': sorted(credits, key=lambda c: c['id']),
                                'status': 'requires_source_verification',
                            }, ensure_ascii=False))
                            count += 1
        except OperationalError as exc:
            raise CommandError(f'Director audit query failed: {exc}') from exc
        self.stderr.write(f'Show conflicts: {count}')
