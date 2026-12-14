from django.db import migrations


TABLES = (
    'app_show',
    'app_person',
    'app_showcrew',
    'app_show_genres',
    'app_show_countries',
)


class Migration(migrations.Migration):
    dependencies = [
        ('app', '0130_fix_person_normalized_root_index'),
    ]

    operations = [
        migrations.RunSQL(
            sql='\n'.join(
                'ALTER TABLE "{}" SET ('
                'autovacuum_vacuum_threshold = 10000, '
                'autovacuum_vacuum_scale_factor = 0.02, '
                'autovacuum_analyze_threshold = 10000, '
                'autovacuum_analyze_scale_factor = 0.02);'.format(table)
                for table in TABLES
            ),
            reverse_sql='\n'.join(
                'ALTER TABLE "{}" RESET ('
                'autovacuum_vacuum_threshold, '
                'autovacuum_vacuum_scale_factor, '
                'autovacuum_analyze_threshold, '
                'autovacuum_analyze_scale_factor);'.format(table)
                for table in TABLES
            ),
        ),
    ]
