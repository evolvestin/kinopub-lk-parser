from django.core.management.base import BaseCommand
from django.db import connection

from app.services.director_credit_dedup import deduplicate_director_credits


class Command(BaseCommand):
    help = 'Remove redundant canonical director links in resumable title batches.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')
        parser.add_argument('--after-show-id', type=int, default=0)
        parser.add_argument('--batch-size', type=int, default=200)

    def handle(self, *args, **options):
        last = options['after_show_id']
        size = max(1, min(options['batch_size'], 1000))
        total = 0
        while True:
            # The maintained index supplies candidates only. The service
            # rechecks the actual credits and identities before each change.
            with connection.cursor() as cursor:
                cursor.execute(
                    """SELECT DISTINCT show_id FROM app_director_health_group
                       WHERE kind = 1 AND members > 1 AND show_id > %s
                       ORDER BY show_id LIMIT %s""",
                    [last, size],
                )
                ids = [row[0] for row in cursor.fetchall()]
            if not ids:
                break
            total += deduplicate_director_credits(ids, apply=options['apply'])
            last = ids[-1]
            self.stdout.write(f'last_show_id={last} redundant_links={total}', ending='\n')
        self.stdout.write(f'completed redundant_links={total} applied={options["apply"]}')
