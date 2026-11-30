from django.db import migrations, models
from django.db.models import Q


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ('app', '0112_user_stats_dirty_index'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    sql=(
                        'CREATE INDEX CONCURRENTLY IF NOT EXISTS '
                        '"idx_show_imdb_missing_avail" ON "app_show" ("type", "id") '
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
                        '"idx_show_tmdb_enrich_queue" ON "app_show" '
                        '("updated_at", "id") INCLUDE ("tmdb_id", "type") '
                        'WHERE "tmdb_id" IS NOT NULL '
                        'AND "tmdb_enrichment_checked_at" IS NULL;'
                    ),
                    reverse_sql=(
                        'DROP INDEX CONCURRENTLY IF EXISTS "idx_show_tmdb_enrich_queue";'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'CREATE INDEX CONCURRENTLY IF NOT EXISTS '
                        '"idx_person_tmdb_dupe_unres" ON "app_person" '
                        '("tmdb_photo_url", "id") '
                        'WHERE "master_person_id" IS NULL AND "tmdb_id" IS NULL '
                        'AND "tmdb_photo_url" IS NOT NULL AND "tmdb_photo_url" <> \'\';'
                    ),
                    reverse_sql=(
                        'DROP INDEX CONCURRENTLY IF EXISTS '
                        '"idx_person_tmdb_dupe_unres";'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'CREATE INDEX CONCURRENTLY IF NOT EXISTS '
                        '"idx_person_kp_dupe_unres" ON "app_person" '
                        '("kp_photo_url", "id") '
                        'WHERE "master_person_id" IS NULL AND "tmdb_id" IS NULL '
                        'AND "kp_photo_url" IS NOT NULL AND "kp_photo_url" <> \'\';'
                    ),
                    reverse_sql=(
                        'DROP INDEX CONCURRENTLY IF EXISTS '
                        '"idx_person_kp_dupe_unres";'
                    ),
                ),
                migrations.RunSQL(
                    sql=(
                        'DROP INDEX CONCURRENTLY IF EXISTS '
                        '"app_show_tmdb_enrichment_checked_at_88e77450";'
                    ),
                    reverse_sql=(
                        'CREATE INDEX CONCURRENTLY IF NOT EXISTS '
                        '"app_show_tmdb_enrichment_checked_at_88e77450" '
                        'ON "app_show" ("tmdb_enrichment_checked_at");'
                    ),
                ),
                migrations.RunSQL(
                    sql='DROP INDEX CONCURRENTLY IF EXISTS "idx_show_missing_kp_v2";',
                    reverse_sql=(
                        'CREATE INDEX CONCURRENTLY IF NOT EXISTS '
                        '"idx_show_missing_kp_v2" ON "app_show" ("type", "id") '
                        'WHERE "kinopoisk_url" IS NOT NULL AND "kinopoisk_url" <> \'\' '
                        'AND "kinopoisk_rating_available";'
                    ),
                ),
            ],
            state_operations=[
                migrations.RemoveIndex(
                    model_name='show', name='idx_show_missing_kp_v2'
                ),
                migrations.AddIndex(
                    model_name='show',
                    index=models.Index(
                        fields=['type', 'id'],
                        name='idx_show_imdb_missing_avail',
                        condition=Q(imdb_url__isnull=False)
                        & ~Q(imdb_url='')
                        & Q(imdb_rating__isnull=True)
                        & Q(imdb_rating_available=True),
                    ),
                ),
                migrations.AlterField(
                    model_name='show',
                    name='tmdb_enrichment_checked_at',
                    field=models.DateTimeField(
                        blank=True,
                        null=True,
                        verbose_name='TMDB enrichment checked at',
                    ),
                ),
                migrations.AddIndex(
                    model_name='show',
                    index=models.Index(
                        fields=['updated_at', 'id'],
                        include=['tmdb_id', 'type'],
                        name='idx_show_tmdb_enrich_queue',
                        condition=Q(tmdb_id__isnull=False)
                        & Q(tmdb_enrichment_checked_at__isnull=True),
                    ),
                ),
                migrations.AddIndex(
                    model_name='person',
                    index=models.Index(
                        fields=['tmdb_photo_url', 'id'],
                        name='idx_person_tmdb_dupe_unres',
                        condition=Q(master_person__isnull=True)
                        & Q(tmdb_id__isnull=True)
                        & Q(tmdb_photo_url__isnull=False)
                        & ~Q(tmdb_photo_url=''),
                    ),
                ),
                migrations.AddIndex(
                    model_name='person',
                    index=models.Index(
                        fields=['kp_photo_url', 'id'],
                        name='idx_person_kp_dupe_unres',
                        condition=Q(master_person__isnull=True)
                        & Q(tmdb_id__isnull=True)
                        & Q(kp_photo_url__isnull=False)
                        & ~Q(kp_photo_url=''),
                    ),
                ),
            ],
        ),
    ]
