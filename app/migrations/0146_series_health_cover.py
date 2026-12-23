from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    atomic = False
    dependencies = [('app', '0145_series_duplicate_health_index')]
    operations = [
        AddIndexConcurrently(
            model_name='show',
            index=models.Index(
                fields=['id'],
                include=['title', 'original_title', 'type', 'year', 'kinopub_id', 'tmdb_id'],
                condition=models.Q(type__in=['Series', 'Documentary Series', 'TV Show'],
                                   ignore_collision=False, is_3d=False, year__isnull=False)
                & (models.Q(kinopub_id__isnull=False) | models.Q(tmdb_id__isnull=False)),
                name='idx_series_health_cover',
            ),
        ),
    ]
