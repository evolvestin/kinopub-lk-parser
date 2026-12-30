from django.db import migrations


class Migration(migrations.Migration):
    atomic = False
    dependencies = [('app', '0152_health_series_photo_groups')]
    operations = [
        migrations.RunSQL(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS health_show_tmdb_idx ON app_show(tmdb_id) WHERE tmdb_id IS NOT NULL",
            "DROP INDEX CONCURRENTLY IF EXISTS health_show_tmdb_idx",
        ),
    ]
