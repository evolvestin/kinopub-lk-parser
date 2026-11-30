from django.db import migrations, models
from django.db.models import Q


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ('app', '0113_optimize_health_metric_indexes'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    sql='DROP INDEX CONCURRENTLY IF EXISTS "idx_show_imdb_missing_avail";',
                    reverse_sql=(
                        'CREATE INDEX CONCURRENTLY IF NOT EXISTS '
                        '"idx_show_imdb_missing_avail" ON "app_show" ("type", "id") '
                        'WHERE "imdb_url" IS NOT NULL AND "imdb_url" <> \'\' '
                        'AND "imdb_rating" IS NULL AND "imdb_rating_available";'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'CREATE INDEX CONCURRENTLY IF NOT EXISTS '
                        '"idx_show_imdb_missing_avail" ON "app_show" ("type", "id") '
                        'INCLUDE ("status", "year") '
                        'WHERE "imdb_url" IS NOT NULL AND "imdb_url" <> \'\' '
                        'AND "imdb_rating" IS NULL AND "imdb_rating_available";'
                    ),
                    reverse_sql=(
                        'DROP INDEX CONCURRENTLY IF EXISTS '
                        '"idx_show_imdb_missing_avail";'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'CREATE INDEX CONCURRENTLY IF NOT EXISTS '
                        '"idx_person_root_id" ON "app_person" ("id") '
                        'WHERE "master_person_id" IS NULL;'
                    ),
                    reverse_sql=(
                        'DROP INDEX CONCURRENTLY IF EXISTS "idx_person_root_id";'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'CREATE INDEX CONCURRENTLY IF NOT EXISTS '
                        '"idx_ext_rating_kp" '
                        'ON "app_externalrating" ("show_id") WHERE "kp" IS NOT NULL;'
                    ),
                    reverse_sql=(
                        'DROP INDEX CONCURRENTLY IF EXISTS '
                        '"idx_ext_rating_kp";'
                    ),
                ),
            ],
            state_operations=[
                migrations.RemoveIndex(
                    model_name='show', name='idx_show_imdb_missing_avail'
                ),
                migrations.AddIndex(
                    model_name='show',
                    index=models.Index(
                        fields=['type', 'id'],
                        include=['status', 'year'],
                        name='idx_show_imdb_missing_avail',
                        condition=Q(imdb_url__isnull=False)
                        & ~Q(imdb_url='')
                        & Q(imdb_rating__isnull=True)
                        & Q(imdb_rating_available=True),
                    ),
                ),
                migrations.AddIndex(
                    model_name='person',
                    index=models.Index(
                        fields=['id'],
                        name='idx_person_root_id',
                        condition=Q(master_person__isnull=True),
                    ),
                ),
                migrations.AddIndex(
                    model_name='externalrating',
                    index=models.Index(
                        fields=['show'],
                        name='idx_ext_rating_kp',
                        condition=Q(kp__isnull=False),
                    ),
                ),
            ],
        ),
    ]
