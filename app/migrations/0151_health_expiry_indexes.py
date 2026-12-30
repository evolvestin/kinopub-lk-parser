from django.db import migrations


class Migration(migrations.Migration):
    atomic = False
    dependencies = [('app', '0150_health_metric_aggregates')]
    operations = [migrations.RunSQL(
        """
        CREATE INDEX CONCURRENTLY IF NOT EXISTS health_person_expiry_idx
        ON app_person(created_at) WHERE master_person_id IS NULL;
        """,
        "DROP INDEX CONCURRENTLY IF EXISTS health_person_expiry_idx",
    ), migrations.RunSQL(
        """
        CREATE INDEX CONCURRENTLY IF NOT EXISTS health_review_expiry_idx
        ON app_healthmetricreview(reviewed_at)
        WHERE kind='unused_person' AND reason='tmdb_no_eligible_catalog_credit';
        """,
        "DROP INDEX CONCURRENTLY IF EXISTS health_review_expiry_idx",
    )]
