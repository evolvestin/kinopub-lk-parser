from django.db import migrations

FORWARD = """
CREATE OR REPLACE FUNCTION app_sync_showcrew_canonical_person()
RETURNS trigger AS $$
DECLARE
    child_id bigint;
    target_id bigint;
BEGIN
    IF OLD.master_person_id IS DISTINCT FROM NEW.master_person_id THEN
        target_id := COALESCE(NEW.master_person_id, NEW.id);
        UPDATE app_showcrew
           SET canonical_person_id = target_id
         WHERE person_id = NEW.id
           AND canonical_person_id IS DISTINCT FROM target_id;
        FOR child_id IN
            SELECT id FROM app_person WHERE master_person_id = NEW.id
        LOOP
            UPDATE app_showcrew
               SET canonical_person_id = target_id
             WHERE person_id = child_id
               AND canonical_person_id IS DISTINCT FROM target_id;
        END LOOP;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
"""


class Migration(migrations.Migration):
    dependencies = [("app", "0136_scope_person_canonical_trigger")]
    operations = [migrations.RunSQL(FORWARD, migrations.RunSQL.noop)]
