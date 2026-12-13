from django.db import migrations


FORWARD = """
CREATE OR REPLACE FUNCTION app_set_showcrew_canonical_person()
RETURNS trigger AS $$
BEGIN
    -- Bulk writers that already resolved the canonical ID can avoid a
    -- redundant per-row lookup. Keep the fallback for older/direct writers.
    IF TG_OP = 'INSERT' AND NEW.canonical_person_id IS NOT NULL THEN
        RETURN NEW;
    END IF;

    SELECT COALESCE(master_person_id, id)
      INTO NEW.canonical_person_id
      FROM app_person
     WHERE id = NEW.person_id;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
"""


REVERSE = """
CREATE OR REPLACE FUNCTION app_set_showcrew_canonical_person()
RETURNS trigger AS $$
BEGIN
    SELECT COALESCE(master_person_id, id)
      INTO NEW.canonical_person_id
      FROM app_person
     WHERE id = NEW.person_id;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
"""


class Migration(migrations.Migration):
    dependencies = [
        ('app', '0125_person_normalized_name_root_index'),
    ]

    operations = [
        migrations.RunSQL(FORWARD, REVERSE),
    ]
