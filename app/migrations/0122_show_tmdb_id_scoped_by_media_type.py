from django.db import migrations, models
from django.db.models import Q


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ('app', '0121_person_tmdb_normalized_name_index'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    sql=(
                        'CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS '
                        '"uniq_show_tmdb_type" ON "app_show" '
                        '("tmdb_id", "type") WHERE "tmdb_id" IS NOT NULL'
                    ),
                    reverse_sql=(
                        'DROP INDEX CONCURRENTLY IF EXISTS "uniq_show_tmdb_type"'
                    ),
                ),
                migrations.RunSQL(
                    sql="SET lock_timeout = '3s'",
                    reverse_sql=migrations.RunSQL.noop,
                ),
                migrations.RunSQL(
                    sql=(
                        'ALTER TABLE "app_show" DROP CONSTRAINT IF EXISTS '
                        '"app_show_tmdb_id_key"'
                    ),
                    reverse_sql=(
                        'ALTER TABLE "app_show" ADD CONSTRAINT '
                        '"app_show_tmdb_id_key" UNIQUE ("tmdb_id")'
                    ),
                ),
                migrations.RunSQL(
                    sql='RESET lock_timeout',
                    reverse_sql=migrations.RunSQL.noop,
                ),
            ],
            state_operations=[
                migrations.AlterField(
                    model_name='show',
                    name='tmdb_id',
                    field=models.IntegerField(
                        blank=True,
                        null=True,
                        verbose_name='TMDB ID',
                    ),
                ),
                migrations.AddConstraint(
                    model_name='show',
                    constraint=models.UniqueConstraint(
                        condition=Q(tmdb_id__isnull=False),
                        fields=('tmdb_id', 'type'),
                        name='uniq_show_tmdb_type',
                    ),
                ),
            ],
        ),
    ]
