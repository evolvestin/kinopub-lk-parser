from django.db import migrations

FORWARD = """
CREATE TABLE app_health_metric_aggregate (
 metric text PRIMARY KEY, value bigint NOT NULL, excluded bigint NOT NULL DEFAULT 0,
 updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE app_health_metric_dirty (
 id bigserial PRIMARY KEY, transaction_id bigint NOT NULL UNIQUE
);
CREATE TABLE app_health_unused_summary (
 person_id bigint PRIMARY KEY, value bigint NOT NULL, excluded bigint NOT NULL
);
CREATE TABLE app_health_person_dirty (
 id bigserial PRIMARY KEY, transaction_id bigint NOT NULL, person_id bigint NOT NULL,
 UNIQUE(transaction_id,person_id)
);
CREATE TABLE app_health_director_summary (
 show_id bigint PRIMARY KEY, links bigint NOT NULL, candidates bigint NOT NULL, excluded bigint NOT NULL
);
CREATE TABLE app_health_director_dirty (
 id bigserial PRIMARY KEY, transaction_id bigint NOT NULL, show_id bigint NOT NULL,
 UNIQUE(transaction_id, show_id)
);
CREATE FUNCTION app_mark_health_metrics_dirty() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 INSERT INTO app_health_metric_dirty(transaction_id) VALUES(txid_current()) ON CONFLICT DO NOTHING;
 RETURN NULL;
END $$;
CREATE FUNCTION app_mark_health_director_dirty() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF TG_TABLE_NAME = 'app_showcrew' THEN
   IF TG_OP='UPDATE' AND ROW(OLD.show_id,OLD.person_id,OLD.canonical_person_id,OLD.profession,OLD.en_profession)
      IS NOT DISTINCT FROM ROW(NEW.show_id,NEW.person_id,NEW.canonical_person_id,NEW.profession,NEW.en_profession)
   THEN RETURN NULL; END IF;
   IF TG_OP <> 'INSERT' THEN
     INSERT INTO app_health_director_dirty(transaction_id,show_id) VALUES(txid_current(),OLD.show_id)
     ON CONFLICT DO NOTHING;
   END IF;
   IF TG_OP <> 'DELETE' THEN
     INSERT INTO app_health_director_dirty(transaction_id,show_id) VALUES(txid_current(),NEW.show_id)
     ON CONFLICT DO NOTHING;
   END IF;
 ELSIF TG_TABLE_NAME = 'app_person' THEN
   IF TG_OP = 'UPDATE' AND
      ROW(OLD.name,OLD.master_person_id,OLD.tmdb_id,OLD.kinopoisk_person_id,OLD.kp_photo_url,OLD.tmdb_photo_url)
      IS NOT DISTINCT FROM
      ROW(NEW.name,NEW.master_person_id,NEW.tmdb_id,NEW.kinopoisk_person_id,NEW.kp_photo_url,NEW.tmdb_photo_url)
   THEN RETURN NULL; END IF;
   IF TG_OP <> 'INSERT' THEN
     INSERT INTO app_health_director_dirty(transaction_id,show_id)
     SELECT txid_current(),c.show_id FROM app_showcrew c JOIN app_person p ON p.id=c.person_id
     WHERE c.person_id=OLD.id OR p.master_person_id=OLD.id ON CONFLICT DO NOTHING;
   END IF;
   IF TG_OP <> 'DELETE' THEN
     INSERT INTO app_health_director_dirty(transaction_id,show_id)
     SELECT txid_current(),c.show_id FROM app_showcrew c JOIN app_person p ON p.id=c.person_id
     WHERE c.person_id=NEW.id OR p.master_person_id=NEW.id ON CONFLICT DO NOTHING;
   END IF;
 ELSE
   IF (TG_OP<>'INSERT' AND OLD.kind='director') OR (TG_OP<>'DELETE' AND NEW.kind='director') THEN
     INSERT INTO app_health_director_dirty(transaction_id,show_id) VALUES(txid_current(),0)
     ON CONFLICT DO NOTHING;
   END IF;
 END IF;
 RETURN NULL;
END $$;
CREATE FUNCTION app_mark_health_person_dirty() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE root bigint;
BEGIN
 IF TG_TABLE_NAME='app_person' THEN
   IF TG_OP='UPDATE' AND ROW(OLD.name,OLD.en_name,OLD.master_person_id,OLD.tmdb_id,OLD.kinopoisk_person_id,OLD.kp_photo_url,OLD.tmdb_photo_url,OLD.created_at)
      IS NOT DISTINCT FROM ROW(NEW.name,NEW.en_name,NEW.master_person_id,NEW.tmdb_id,NEW.kinopoisk_person_id,NEW.kp_photo_url,NEW.tmdb_photo_url,NEW.created_at)
   THEN RETURN NULL; END IF;
   IF TG_OP<>'INSERT' THEN
     INSERT INTO app_health_person_dirty(transaction_id,person_id) VALUES(txid_current(),coalesce(OLD.master_person_id,OLD.id)) ON CONFLICT DO NOTHING;
   END IF;
   IF TG_OP<>'DELETE' THEN
     INSERT INTO app_health_person_dirty(transaction_id,person_id) VALUES(txid_current(),coalesce(NEW.master_person_id,NEW.id)) ON CONFLICT DO NOTHING;
   END IF;
 ELSE
   IF TG_OP='UPDATE' AND ROW(OLD.person_id,OLD.canonical_person_id)
      IS NOT DISTINCT FROM ROW(NEW.person_id,NEW.canonical_person_id) THEN RETURN NULL; END IF;
   IF TG_OP<>'INSERT' THEN
     SELECT coalesce(master_person_id,id) INTO root FROM app_person WHERE id=OLD.person_id;
     INSERT INTO app_health_person_dirty(transaction_id,person_id) VALUES(txid_current(),coalesce(root,OLD.person_id)) ON CONFLICT DO NOTHING;
   END IF;
   IF TG_OP<>'DELETE' THEN
     SELECT coalesce(master_person_id,id) INTO root FROM app_person WHERE id=NEW.person_id;
     INSERT INTO app_health_person_dirty(transaction_id,person_id) VALUES(txid_current(),coalesce(root,NEW.person_id)) ON CONFLICT DO NOTHING;
   END IF;
 END IF;
 RETURN NULL;
END $$;
CREATE TRIGGER health_person_source AFTER INSERT OR UPDATE OR DELETE ON app_person
 FOR EACH ROW EXECUTE FUNCTION app_mark_health_person_dirty();
CREATE TRIGGER health_person_crew AFTER INSERT OR UPDATE OR DELETE ON app_showcrew
 FOR EACH ROW EXECUTE FUNCTION app_mark_health_person_dirty();
CREATE TABLE app_health_kp_duplicates (kp_id bigint PRIMARY KEY);
CREATE TABLE app_health_kp_dirty (
 id bigserial PRIMARY KEY, transaction_id bigint NOT NULL, kp_id bigint NOT NULL,
 UNIQUE(transaction_id,kp_id)
);
CREATE FUNCTION app_health_mark_person(pid bigint) RETURNS void LANGUAGE sql AS $$
 INSERT INTO app_health_person_dirty(transaction_id,person_id)
 SELECT txid_current(),coalesce((SELECT coalesce(master_person_id,id) FROM app_person WHERE id=pid),pid)
 WHERE pid IS NOT NULL ON CONFLICT DO NOTHING
$$;
CREATE FUNCTION app_health_mark_episode(pid bigint) RETURNS void LANGUAGE plpgsql AS $$
DECLARE item bigint;
BEGIN
 PERFORM app_health_mark_person(pid);
 FOR item IN SELECT local_person_id FROM app_seriespersonidentity WHERE tmdb_person_id=pid LOOP
   PERFORM app_health_mark_person(item);
 END LOOP;
END $$;
CREATE FUNCTION app_health_source_dirty() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE item bigint;
BEGIN
 IF TG_TABLE_NAME='app_person' THEN
   IF TG_OP='UPDATE' AND ROW(OLD.kinopoisk_person_id,OLD.master_person_id)
      IS NOT DISTINCT FROM ROW(NEW.kinopoisk_person_id,NEW.master_person_id) THEN RETURN NULL; END IF;
   IF TG_OP<>'INSERT' AND OLD.kinopoisk_person_id IS NOT NULL THEN
     INSERT INTO app_health_kp_dirty(transaction_id,kp_id) VALUES(txid_current(),OLD.kinopoisk_person_id) ON CONFLICT DO NOTHING;
   END IF;
   IF TG_OP<>'DELETE' AND NEW.kinopoisk_person_id IS NOT NULL THEN
     INSERT INTO app_health_kp_dirty(transaction_id,kp_id) VALUES(txid_current(),NEW.kinopoisk_person_id) ON CONFLICT DO NOTHING;
   END IF;
 ELSIF TG_TABLE_NAME='app_seriesparticipation' THEN
   IF TG_OP='UPDATE' AND ROW(OLD.person_id,OLD.show_id,OLD.role,OLD.source)
      IS NOT DISTINCT FROM ROW(NEW.person_id,NEW.show_id,NEW.role,NEW.source) THEN RETURN NULL; END IF;
   IF TG_OP<>'INSERT' THEN PERFORM app_health_mark_episode(OLD.person_id); END IF;
   IF TG_OP<>'DELETE' THEN PERFORM app_health_mark_episode(NEW.person_id); END IF;
 ELSIF TG_TABLE_NAME='app_seriespersonidentity' THEN
   IF TG_OP='UPDATE' AND OLD.local_person_id=NEW.local_person_id AND OLD.tmdb_person_id=NEW.tmdb_person_id THEN RETURN NULL; END IF;
   IF TG_OP<>'INSERT' THEN PERFORM app_health_mark_person(OLD.local_person_id); END IF;
   IF TG_OP<>'DELETE' THEN PERFORM app_health_mark_person(NEW.local_person_id); END IF;
 ELSIF TG_TABLE_NAME='app_show' THEN
   IF TG_OP='UPDATE' AND OLD.tmdb_id IS NOT DISTINCT FROM NEW.tmdb_id THEN RETURN NULL; END IF;
   IF TG_OP='DELETE' THEN
     FOR item IN SELECT person_id FROM app_seriesparticipation WHERE show_id=OLD.id LOOP
       PERFORM app_health_mark_episode(item);
     END LOOP;
   ELSIF TG_OP='UPDATE' THEN
     FOR item IN SELECT person_id FROM app_seriesparticipation WHERE show_id=NEW.id LOOP
       PERFORM app_health_mark_episode(item);
     END LOOP;
   END IF;
 ELSIF TG_TABLE_NAME='app_seriestmdblink' THEN
   IF TG_OP='UPDATE' AND ROW(OLD.show_id,OLD.title_verified) IS NOT DISTINCT FROM ROW(NEW.show_id,NEW.title_verified) THEN RETURN NULL; END IF;
   IF TG_OP<>'INSERT' THEN
     FOR item IN SELECT person_id FROM app_seriesparticipation WHERE show_id=OLD.show_id LOOP
       PERFORM app_health_mark_episode(item);
     END LOOP;
   END IF;
   IF TG_OP<>'DELETE' THEN
     FOR item IN SELECT person_id FROM app_seriesparticipation WHERE show_id=NEW.show_id LOOP
       PERFORM app_health_mark_episode(item);
     END LOOP;
   END IF;
 ELSE
   IF TG_OP<>'INSERT' AND OLD.kind='unused_person' AND OLD.subject ~ '^[0-9]+$' THEN
     PERFORM app_health_mark_person(OLD.subject::bigint);
   END IF;
   IF TG_OP<>'DELETE' AND NEW.kind='unused_person' AND NEW.subject ~ '^[0-9]+$' THEN
     PERFORM app_health_mark_person(NEW.subject::bigint);
   END IF;
 END IF;
 RETURN NULL;
END $$;
CREATE TRIGGER health_kp_source AFTER INSERT OR UPDATE OR DELETE ON app_person
 FOR EACH ROW EXECUTE FUNCTION app_health_source_dirty();
CREATE TRIGGER health_director_crew AFTER INSERT OR UPDATE OR DELETE ON app_showcrew
 FOR EACH ROW EXECUTE FUNCTION app_mark_health_director_dirty();
CREATE TRIGGER health_director_person AFTER INSERT OR UPDATE OR DELETE ON app_person
 FOR EACH ROW EXECUTE FUNCTION app_mark_health_director_dirty();
CREATE TRIGGER health_director_review AFTER INSERT OR UPDATE OR DELETE ON app_healthmetricreview
 FOR EACH ROW EXECUTE FUNCTION app_mark_health_director_dirty();
INSERT INTO app_health_director_dirty(transaction_id,show_id) VALUES(txid_current(),0);
INSERT INTO app_health_metric_dirty(transaction_id) VALUES(txid_current());
"""
for table in ('app_show','app_seriesparticipation','app_seriespersonidentity','app_seriestmdblink','app_healthmetricreview'):
    FORWARD += f"CREATE TRIGGER health_source_dirty AFTER INSERT OR UPDATE OR DELETE ON {table} FOR EACH ROW EXECUTE FUNCTION app_health_source_dirty();\n"
for table in ('app_person','app_show','app_showcrew','app_seriesparticipation','app_seriespersonidentity','app_seriestmdblink','app_healthmetricreview'):
    FORWARD += f"CREATE TRIGGER health_truncate_dirty AFTER TRUNCATE ON {table} FOR EACH STATEMENT EXECUTE FUNCTION app_mark_health_metrics_dirty();\n"
REVERSE = """
DROP TRIGGER health_person_source ON app_person;
DROP TRIGGER health_person_crew ON app_showcrew;
DROP TRIGGER health_director_crew ON app_showcrew;
DROP TRIGGER health_director_person ON app_person;
DROP TRIGGER health_director_review ON app_healthmetricreview;
"""
for table in ('app_show','app_seriesparticipation','app_seriespersonidentity','app_seriestmdblink','app_healthmetricreview'):
    REVERSE += f"DROP TRIGGER health_source_dirty ON {table};\n"
for table in ('app_person','app_show','app_showcrew','app_seriesparticipation','app_seriespersonidentity','app_seriestmdblink','app_healthmetricreview'):
    REVERSE += f"DROP TRIGGER health_truncate_dirty ON {table};\n"
REVERSE += "DROP TRIGGER health_kp_source ON app_person;"
REVERSE += """DROP FUNCTION app_health_source_dirty();
DROP FUNCTION app_health_mark_episode(bigint);
DROP FUNCTION app_health_mark_person(bigint);
DROP FUNCTION app_mark_health_person_dirty();
DROP FUNCTION app_mark_health_director_dirty();
DROP FUNCTION app_mark_health_metrics_dirty();
DROP TABLE app_health_kp_dirty, app_health_kp_duplicates, app_health_person_dirty, app_health_unused_summary, app_health_director_summary, app_health_director_dirty, app_health_metric_dirty, app_health_metric_aggregate;"""

class Migration(migrations.Migration):
    dependencies = [('app', '0149_queue_indexes')]
    operations = [migrations.RunSQL(FORWARD, REVERSE)]
