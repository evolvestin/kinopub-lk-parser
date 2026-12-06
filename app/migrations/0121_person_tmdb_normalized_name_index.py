from django.db import migrations, models
from django.db.models import Func, Q, Value
from django.db.models.functions import Lower, Replace, Trim


def normalized_name(field_name):
    expression = Lower(Trim(field_name))
    expression = Replace(Replace(expression, Value('ё'), Value('е')), Value('Ё'), Value('Е'))
    expression = Replace(Replace(expression, Value('э'), Value('е')), Value('Э'), Value('Е'))
    return Func(
        expression,
        Value(r'\s+'),
        Value(' '),
        Value('g'),
        function='REGEXP_REPLACE',
    )


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ('app', '0120_show_imdb_enrichment_queue_index'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    sql=r'''
                        CREATE INDEX CONCURRENTLY IF NOT EXISTS "idx_person_tmdb_norm_names"
                        ON "app_person" (
                            (REGEXP_REPLACE(
                                REPLACE(REPLACE(REPLACE(REPLACE(LOWER(TRIM(BOTH FROM "name")), 'ё', 'е'), 'Ё', 'Е'), 'э', 'е'), 'Э', 'Е'),
                                '\s+', ' ', 'g'
                            )),
                            (REGEXP_REPLACE(
                                REPLACE(REPLACE(REPLACE(REPLACE(LOWER(TRIM(BOTH FROM "en_name")), 'ё', 'е'), 'Ё', 'Е'), 'э', 'е'), 'Э', 'Е'),
                                '\s+', ' ', 'g'
                            ))
                        )
                        WHERE "master_person_id" IS NULL AND "tmdb_id" IS NULL;
                    ''',
                    reverse_sql=(
                        'DROP INDEX CONCURRENTLY IF EXISTS "idx_person_tmdb_norm_names";'
                    ),
                ),
            ],
            state_operations=[
                migrations.AddIndex(
                    model_name='person',
                    index=models.Index(
                        normalized_name('name'),
                        normalized_name('en_name'),
                        name='idx_person_tmdb_norm_names',
                        condition=Q(master_person__isnull=True) & Q(tmdb_id__isnull=True),
                    ),
                ),
            ],
        ),
    ]
