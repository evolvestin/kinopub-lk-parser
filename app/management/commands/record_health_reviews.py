"""Record scoped review decisions from an explicitly supplied audit."""

import json
import sys

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

from app.models import HealthMetricReview, Person
from app.services.health_metric_reviews import director_groups, person_fingerprint, series_groups


class Command(BaseCommand):
    help = 'Read audited people, director groups and series groups as JSON from stdin.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')

    def handle(self, *args, **options):
        try:
            data = json.load(sys.stdin)
            people = {int(p) for p in data.get('people', [])}
            directors = {(int(g['show_id']), g['name']): sorted(g['people'])
                         for g in data.get('directors', [])}
            series = {tuple(sorted(g)) for g in data.get('series', [])}
        except (ValueError, TypeError, KeyError) as exc:
            raise CommandError('Invalid audit JSON') from exc
        reviews = []
        for pk, fp in Person.objects.filter(pk__in=people, master_person__isnull=True).annotate(
                fp=person_fingerprint()).values_list('pk', 'fp'):
            reviews.append(HealthMetricReview(kind='unused_person', subject=str(pk), fingerprint=fp,
                                              reason='reviewed_no_role_evidence'))
        with connection.cursor() as cursor:
            if directors:
                sql, params = director_groups({key[0] for key in directors})
                cursor.execute(sql, params)
                for sid, name, ids, auto, subject, fp in cursor.fetchall():
                    if directors.get((sid, name)) == sorted(ids):
                        reviews.append(HealthMetricReview(kind='director', subject=subject,
                            fingerprint=fp, reason='reviewed_identity_unresolved'))
            if series:
                sql, params = series_groups({sid for group in series for sid in group})
                cursor.execute(sql, params)
                for ids, auto, subject, fp in cursor.fetchall():
                    if tuple(sorted(ids)) in series:
                        reviews.append(HealthMetricReview(kind='series', subject=subject,
                            fingerprint=fp, reason='reviewed_title_identity_unresolved'))
        if options['apply']:
            with transaction.atomic():
                HealthMetricReview.objects.bulk_create(reviews, update_conflicts=True,
                    unique_fields=['kind', 'subject'],
                    update_fields=['fingerprint', 'reason', 'reviewed_at'])
        self.stdout.write(f'reviews={len(reviews)} applied={options["apply"]}')
