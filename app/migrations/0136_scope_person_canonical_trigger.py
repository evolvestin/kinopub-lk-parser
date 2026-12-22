from django.db import migrations

FORWARD = """
CREATE OR REPLACE FUNCTION app_sync_showcrew_canonical_person()
RETURNS trigger AS $$
BEGIN
    IF OLD.master_person_id IS DISTINCT FROM NEW.master_person_id THEN
        UPDATE app_showcrew AS sc
           SET canonical_person_id = COALESCE(NEW.master_person_id, NEW.id)
         WHERE sc.person_id = NEW.id
            OR sc.person_id IN (
                SELECT id FROM app_person WHERE master_person_id = NEW.id
            );
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
"""

REVERSE = """
CREATE OR REPLACE FUNCTION app_sync_showcrew_canonical_person()
RETURNS trigger AS $$
BEGIN
    IF OLD.master_person_id IS DISTINCT FROM NEW.master_person_id THEN
        UPDATE app_showcrew
           SET canonical_person_id = COALESCE(NEW.master_person_id, NEW.id)
         WHERE person_id = NEW.id OR canonical_person_id = OLD.id;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
"""


class Migration(migrations.Migration):
    dependencies = [("app", "0135_person_alias_tmdb_audit_index")]
    operations = [migrations.RunSQL(FORWARD, REVERSE)]
