from django.core.management.base import BaseCommand
from django.db import connection, transaction
from django.db.models import Q

from app.models import Person, ShowCrew
from app.services.verified_person_merge import merge_person_aliases, usable_kp_photo


class Command(BaseCommand):
    help = 'Link unused roots to a unique used KP identity. Dry-run by default.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')
        parser.add_argument('--after-id', type=int, default=0)

    def handle(self, *args, **options):
        last = options['after_id']
        linked = skipped = 0
        while True:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    WITH pairs AS (
                        SELECT p.id AS alias_id, q.id AS root_id, 1 AS priority
                        FROM app_person p JOIN app_person q
                          ON q.kinopoisk_person_id=p.kinopoisk_person_id
                        WHERE p.id>%s AND p.master_person_id IS NULL
                          AND q.master_person_id IS NULL AND p.id<>q.id
                          AND p.kinopoisk_person_id IS NOT NULL
                        UNION ALL
                        SELECT p.id, q.id, 2
                        FROM app_person p JOIN app_person q ON q.kp_photo_url=p.kp_photo_url
                        WHERE p.id>%s AND p.master_person_id IS NULL
                          AND q.master_person_id IS NULL AND p.id<>q.id
                          AND p.kp_photo_url>''
                          AND lower(p.kp_photo_url) NOT LIKE ALL(
                              ARRAY['%%iphone360_0.jpeg%%','%%no-poster%%','%%no-photo%%','%%avatar_empty%%']
                          )
                    ), eligible AS (
                        SELECT DISTINCT alias_id, root_id, priority FROM pairs x
                        WHERE EXISTS (SELECT 1 FROM app_showcrew c WHERE c.canonical_person_id=x.root_id)
                          AND NOT EXISTS (SELECT 1 FROM app_showcrew c WHERE c.person_id=x.alias_id)
                          AND NOT EXISTS (SELECT 1 FROM app_showcrew c WHERE c.canonical_person_id=x.alias_id)
                    ), ranked AS (
                        SELECT *, min(priority) OVER (PARTITION BY alias_id) AS best FROM eligible
                    )
                    SELECT alias_id, array_agg(DISTINCT root_id)
                    FROM ranked WHERE priority=best
                    GROUP BY alias_id ORDER BY alias_id LIMIT 500
                    """,
                    [last, last],
                )
                rows = cursor.fetchall()
            if not rows:
                break
            for alias_id, roots in rows:
                last = alias_id
                if len(roots) != 1:
                    skipped += 1
                    continue
                root_id = roots[0]
                with transaction.atomic():
                    people = Person.objects.select_for_update().in_bulk([root_id, alias_id])
                    root, alias = people.get(root_id), people.get(alias_id)
                    if not root or not alias or root.master_person_id or alias.master_person_id:
                        skipped += 1
                        continue
                    same_id = bool(alias.kinopoisk_person_id and
                                   alias.kinopoisk_person_id == root.kinopoisk_person_id)
                    same_photo = bool(usable_kp_photo(alias.kp_photo_url) and
                                      alias.kp_photo_url == root.kp_photo_url)
                    if not (same_id or same_photo) or ShowCrew.objects.filter(
                        Q(person_id=alias_id) | Q(canonical_person_id=alias_id)
                    ).exists():
                        skipped += 1
                        continue
                    if options['apply']:
                        try:
                            merge_person_aliases(root_id, [alias_id])
                        except ValueError:
                            skipped += 1
                            continue
                    linked += 1
            self.stdout.write(f'last_id={last} linked={linked} skipped={skipped}')
        self.stdout.write(f'completed linked={linked} skipped={skipped} applied={options["apply"]}')
