from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    atomic = False
    dependencies = [('app', '0148_health_metric_review')]
    operations = [
        AddIndexConcurrently(
            model_name='person',
            index=models.Index(fields=['id'], condition=models.Q(is_photo_fetched=False), name='idx_person_photo_pending'),
        ),
        AddIndexConcurrently(
            model_name='show',
            index=models.Index(
                fields=['id'], include=['tmdb_id', 'status'],
                condition=models.Q(type__in=['Series', 'Documentary Series', 'TV Show']), name='idx_series_scan_queue',
            ),
        ),
        AddIndexConcurrently(
            model_name='show',
            index=models.Index(
                fields=['id'],
                condition=models.Q(type__in=['Series', 'Documentary Series', 'TV Show'], tmdb_id__isnull=True, kinopoisk_url__isnull=False)
                & ~models.Q(kinopoisk_url=''),
                name='idx_series_link_queue',
            ),
        ),
    ]
