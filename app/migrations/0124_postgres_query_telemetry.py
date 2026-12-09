from django.contrib.postgres.operations import CreateExtension
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('app', '0123_alter_show_imdb_rating_updated_at_and_more'),
    ]

    operations = [
        CreateExtension('pg_stat_statements'),
        migrations.CreateModel(
            name='PostgresQueryStatState',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('database_oid', models.BigIntegerField()),
                ('user_oid', models.BigIntegerField()),
                ('query_id', models.BigIntegerField()),
                ('is_toplevel', models.BooleanField(default=True)),
                ('query', models.TextField()),
                ('counters', models.JSONField(default=dict)),
                ('observed_at', models.DateTimeField(db_index=True)),
            ],
            options={
                'constraints': [
                    models.UniqueConstraint(
                        fields=('database_oid', 'user_oid', 'query_id', 'is_toplevel'),
                        name='uniq_pg_query_stat_identity',
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name='PostgresQuerySample',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('sampled_at', models.DateTimeField(db_index=True)),
                ('database_name', models.CharField(max_length=128)),
                ('user_name', models.CharField(max_length=128)),
                ('query_id', models.BigIntegerField()),
                ('is_toplevel', models.BooleanField(default=True)),
                ('query', models.TextField()),
                ('calls', models.BigIntegerField(default=0)),
                ('execution_time_ms', models.FloatField(default=0)),
                ('rows', models.BigIntegerField(default=0)),
                ('shared_blks_hit', models.BigIntegerField(default=0)),
                ('shared_blks_read', models.BigIntegerField(default=0)),
                ('temp_blks_read', models.BigIntegerField(default=0)),
                ('temp_blks_written', models.BigIntegerField(default=0)),
                ('wal_bytes', models.BigIntegerField(default=0)),
            ],
            options={
                'ordering': ('-sampled_at',),
                'indexes': [
                    models.Index(fields=['query_id', '-sampled_at'], name='idx_pg_query_sample_query'),
                ],
            },
        ),
        migrations.CreateModel(
            name='PostgresLoadSample',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('sampled_at', models.DateTimeField(db_index=True)),
                ('metrics', models.JSONField(default=dict)),
            ],
            options={'ordering': ('-sampled_at',)},
        ),
    ]
