from django.db import migrations

# Replace the join-filter plan before building indexes on the live catalogue.
FIX_DIRECTOR_TRIGGER = "CREATE OR REPLACE FUNCTION app_mark_health_director_dirty() RETURNS trigger LANGUAGE plpgsql AS $$\nBEGIN\n IF TG_TABLE_NAME = 'app_showcrew' THEN\n   IF TG_OP='UPDATE' AND ROW(OLD.show_id,OLD.person_id,OLD.canonical_person_id,OLD.profession,OLD.en_profession)\n      IS NOT DISTINCT FROM ROW(NEW.show_id,NEW.person_id,NEW.canonical_person_id,NEW.profession,NEW.en_profession)\n   THEN RETURN NULL; END IF;\n   IF TG_OP <> 'INSERT' THEN\n     INSERT INTO app_health_director_dirty(transaction_id,show_id) VALUES(txid_current(),OLD.show_id)\n     ON CONFLICT DO NOTHING;\n   END IF;\n   IF TG_OP <> 'DELETE' THEN\n     INSERT INTO app_health_director_dirty(transaction_id,show_id) VALUES(txid_current(),NEW.show_id)\n     ON CONFLICT DO NOTHING;\n   END IF;\n ELSIF TG_TABLE_NAME = 'app_person' THEN\n   IF TG_OP = 'UPDATE' AND\n      ROW(OLD.name,OLD.master_person_id,OLD.tmdb_id,OLD.kinopoisk_person_id,OLD.kp_photo_url,OLD.tmdb_photo_url)\n      IS NOT DISTINCT FROM\n      ROW(NEW.name,NEW.master_person_id,NEW.tmdb_id,NEW.kinopoisk_person_id,NEW.kp_photo_url,NEW.tmdb_photo_url)\n   THEN RETURN NULL; END IF;\n   IF TG_OP <> 'INSERT' THEN\n     INSERT INTO app_health_director_dirty(transaction_id,show_id)\n     SELECT txid_current(),c.show_id FROM app_showcrew c\n     WHERE c.person_id IN (\n       SELECT id FROM app_person WHERE id=OLD.id\n       UNION ALL SELECT id FROM app_person WHERE master_person_id=OLD.id\n     ) ON CONFLICT DO NOTHING;\n   END IF;\n   IF TG_OP <> 'DELETE' THEN\n     INSERT INTO app_health_director_dirty(transaction_id,show_id)\n     SELECT txid_current(),c.show_id FROM app_showcrew c\n     WHERE c.person_id IN (\n       SELECT id FROM app_person WHERE id=NEW.id\n       UNION ALL SELECT id FROM app_person WHERE master_person_id=NEW.id\n     ) ON CONFLICT DO NOTHING;\n   END IF;\n ELSE\n   IF (TG_OP<>'INSERT' AND OLD.kind='director') OR (TG_OP<>'DELETE' AND NEW.kind='director') THEN\n     INSERT INTO app_health_director_dirty(transaction_id,show_id) VALUES(txid_current(),0)\n     ON CONFLICT DO NOTHING;\n   END IF;\n END IF;\n RETURN NULL;\nEND $$;\n"

class Migration(migrations.Migration):
    atomic = False
    dependencies = [('app', '0150_health_metric_aggregates')]
    operations = [
        migrations.RunSQL(FIX_DIRECTOR_TRIGGER, migrations.RunSQL.noop),
        migrations.RunSQL(
            "DROP INDEX CONCURRENTLY IF EXISTS health_person_expiry_idx",
            migrations.RunSQL.noop,
        ),
        migrations.RunSQL(
            "CREATE INDEX CONCURRENTLY health_person_expiry_idx ON app_person(created_at) WHERE master_person_id IS NULL",
            "DROP INDEX CONCURRENTLY IF EXISTS health_person_expiry_idx",
        ),
        migrations.RunSQL(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS health_review_expiry_idx ON app_healthmetricreview(reviewed_at) WHERE kind='unused_person' AND reason='tmdb_no_eligible_catalog_credit'",
            "DROP INDEX CONCURRENTLY IF EXISTS health_review_expiry_idx",
        ),
    ]
