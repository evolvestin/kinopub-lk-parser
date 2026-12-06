from django.db import migrations, models
from django.db.models import Q


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ('app', '0119_healthuserpopulationaggregate_bot_users_active_24h_and_more'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    sql=(
                        'CREATE INDEX CONCURRENTLY IF NOT EXISTS '
                        '"idx_show_imdb_enrich_q" ON "app_show" '
                        '("updated_at", "id") INCLUDE ("imdb_id", "type") '
                        'WHERE "tmdb_id" IS NULL '
                        'AND "imdb_id" IS NOT NULL '
                        'AND "kinopub_id" IS NULL '
                        'AND "tmdb_enrichment_checked_at" IS NULL;'
                    ),
                    reverse_sql=(
                        'DROP INDEX CONCURRENTLY IF EXISTS "idx_show_imdb_enrich_q";'
                    ),
                ),
            ],
            state_operations=[
                migrations.AddIndex(
                    model_name='show',
                    index=models.Index(
                        fields=['updated_at', 'id'],
                        include=['imdb_id', 'type'],
                        name='idx_show_imdb_enrich_q',
                        condition=Q(tmdb_id__isnull=True)
                        & Q(imdb_id__isnull=False)
                        & Q(kinopub_id__isnull=True)
                        & Q(tmdb_enrichment_checked_at__isnull=True),
                    ),
                ),
            ],
        ),
    ]
