from django.db import migrations

SQL = """
CREATE TABLE app_health_series_summary (
 subject text PRIMARY KEY, title text NOT NULL, original text NOT NULL,
 type text NOT NULL, year integer NOT NULL, value bigint NOT NULL, excluded bigint NOT NULL
);
CREATE TABLE app_health_series_dirty (
 id bigserial PRIMARY KEY, xid bigint NOT NULL, subject text NOT NULL,
 title text, original text, type text, year integer, UNIQUE(xid,subject)
);
CREATE TABLE app_health_kp_photo_group (url text PRIMARY KEY);
CREATE TABLE app_health_kp_photo_dirty (
 id bigserial PRIMARY KEY, xid bigint NOT NULL, url text NOT NULL, UNIQUE(xid,url)
);
CREATE TABLE app_health_series_tmdb_group (tmdb_id bigint PRIMARY KEY);
CREATE TABLE app_health_series_tmdb_dirty (
 id bigserial PRIMARY KEY, xid bigint NOT NULL, tmdb_id bigint NOT NULL, UNIQUE(xid,tmdb_id)
);
CREATE FUNCTION app_health_series_tmdb_source() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF TG_TABLE_NAME='app_show' THEN
   IF TG_OP='UPDATE' AND ROW(OLD.tmdb_id,OLD.type) IS NOT DISTINCT FROM ROW(NEW.tmdb_id,NEW.type) THEN RETURN NULL; END IF;
   IF TG_OP<>'INSERT' AND OLD.type IN ('Series','Documentary Series','TV Show') THEN
     INSERT INTO app_health_series_tmdb_dirty(xid,tmdb_id)
       SELECT txid_current(),id FROM (
         SELECT OLD.tmdb_id AS id UNION SELECT tmdb_id FROM app_seriestmdblink WHERE show_id=OLD.id
       ) ids WHERE id IS NOT NULL ON CONFLICT DO NOTHING;
   END IF;
   IF TG_OP<>'DELETE' AND NEW.type IN ('Series','Documentary Series','TV Show') THEN
     INSERT INTO app_health_series_tmdb_dirty(xid,tmdb_id)
       SELECT txid_current(),id FROM (
         SELECT NEW.tmdb_id AS id UNION SELECT tmdb_id FROM app_seriestmdblink WHERE show_id=NEW.id
       ) ids WHERE id IS NOT NULL ON CONFLICT DO NOTHING;
   END IF;
 ELSE
   IF TG_OP='UPDATE' AND ROW(OLD.show_id,OLD.tmdb_id,OLD.title_verified) IS NOT DISTINCT FROM ROW(NEW.show_id,NEW.tmdb_id,NEW.title_verified) THEN RETURN NULL; END IF;
   IF TG_OP<>'INSERT' THEN
     INSERT INTO app_health_series_tmdb_dirty(xid,tmdb_id) VALUES(txid_current(),OLD.tmdb_id) ON CONFLICT DO NOTHING;
   END IF;
   IF TG_OP<>'DELETE' THEN
     INSERT INTO app_health_series_tmdb_dirty(xid,tmdb_id) VALUES(txid_current(),NEW.tmdb_id) ON CONFLICT DO NOTHING;
   END IF;
 END IF;
 RETURN NULL;
END $$;
CREATE TRIGGER health_series_tmdb_show AFTER INSERT OR UPDATE OR DELETE ON app_show FOR EACH ROW EXECUTE FUNCTION app_health_series_tmdb_source();
CREATE TRIGGER health_series_tmdb_link AFTER INSERT OR UPDATE OR DELETE ON app_seriestmdblink FOR EACH ROW EXECUTE FUNCTION app_health_series_tmdb_source();
INSERT INTO app_health_series_tmdb_dirty(xid,tmdb_id) VALUES(txid_current(),0);
CREATE FUNCTION app_health_mark_series(s text, t text, o text, ty text, y integer)
RETURNS void LANGUAGE sql AS $$
 INSERT INTO app_health_series_dirty(xid,subject,title,original,type,year)
 VALUES(txid_current(),s,t,o,ty,y) ON CONFLICT DO NOTHING
$$;
CREATE FUNCTION app_health_series_source() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF TG_TABLE_NAME='app_show' THEN
   IF TG_OP='UPDATE' AND ROW(OLD.title,OLD.original_title,OLD.type,OLD.year,OLD.kinopub_id,OLD.tmdb_id,OLD.imdb_id,OLD.ignore_collision,OLD.is_3d)
     IS NOT DISTINCT FROM ROW(NEW.title,NEW.original_title,NEW.type,NEW.year,NEW.kinopub_id,NEW.tmdb_id,NEW.imdb_id,NEW.ignore_collision,NEW.is_3d) THEN RETURN NULL; END IF;
   IF TG_OP<>'INSERT' AND OLD.type IN ('Series','Documentary Series','TV Show') AND OLD.year IS NOT NULL AND OLD.title IS NOT NULL AND OLD.original_title IS NOT NULL THEN
     PERFORM app_health_mark_series(md5(jsonb_build_array(lower(trim(OLD.title)),lower(trim(OLD.original_title)),OLD.type,OLD.year)::text),
       lower(trim(OLD.title)),lower(trim(OLD.original_title)),OLD.type,OLD.year);
   END IF;
   IF TG_OP<>'DELETE' AND NEW.type IN ('Series','Documentary Series','TV Show') AND NEW.year IS NOT NULL AND NEW.title IS NOT NULL AND NEW.original_title IS NOT NULL THEN
     PERFORM app_health_mark_series(md5(jsonb_build_array(lower(trim(NEW.title)),lower(trim(NEW.original_title)),NEW.type,NEW.year)::text),
       lower(trim(NEW.title)),lower(trim(NEW.original_title)),NEW.type,NEW.year);
   END IF;
 ELSE
   IF TG_OP<>'INSERT' AND OLD.kind='series' THEN
     INSERT INTO app_health_series_dirty(xid,subject) VALUES(txid_current(),OLD.subject) ON CONFLICT DO NOTHING;
   END IF;
   IF TG_OP<>'DELETE' AND NEW.kind='series' THEN
     INSERT INTO app_health_series_dirty(xid,subject) VALUES(txid_current(),NEW.subject) ON CONFLICT DO NOTHING;
   END IF;
 END IF;
 RETURN NULL;
END $$;
CREATE FUNCTION app_health_kp_photo_source() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF TG_OP='UPDATE' AND ROW(OLD.kp_photo_url,OLD.master_person_id) IS NOT DISTINCT FROM ROW(NEW.kp_photo_url,NEW.master_person_id) THEN RETURN NULL; END IF;
 IF TG_OP<>'INSERT' AND OLD.kp_photo_url IS NOT NULL AND OLD.kp_photo_url<>'' THEN
   INSERT INTO app_health_kp_photo_dirty(xid,url) VALUES(txid_current(),OLD.kp_photo_url) ON CONFLICT DO NOTHING;
 END IF;
 IF TG_OP<>'DELETE' AND NEW.kp_photo_url IS NOT NULL AND NEW.kp_photo_url<>'' THEN
   INSERT INTO app_health_kp_photo_dirty(xid,url) VALUES(txid_current(),NEW.kp_photo_url) ON CONFLICT DO NOTHING;
 END IF;
 RETURN NULL;
END $$;
CREATE TRIGGER health_series_show AFTER INSERT OR UPDATE OR DELETE ON app_show FOR EACH ROW EXECUTE FUNCTION app_health_series_source();
CREATE TRIGGER health_series_review AFTER INSERT OR UPDATE OR DELETE ON app_healthmetricreview FOR EACH ROW EXECUTE FUNCTION app_health_series_source();
CREATE TRIGGER health_kp_photo AFTER INSERT OR UPDATE OR DELETE ON app_person FOR EACH ROW EXECUTE FUNCTION app_health_kp_photo_source();
CREATE FUNCTION app_health_remaining_truncated() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 INSERT INTO app_health_series_dirty(xid,subject) VALUES(txid_current(),'') ON CONFLICT DO NOTHING;
 INSERT INTO app_health_kp_photo_dirty(xid,url) VALUES(txid_current(),'') ON CONFLICT DO NOTHING;
 INSERT INTO app_health_series_tmdb_dirty(xid,tmdb_id) VALUES(txid_current(),0) ON CONFLICT DO NOTHING;
 RETURN NULL;
END $$;
CREATE TRIGGER health_remaining_truncate AFTER TRUNCATE ON app_seriestmdblink FOR EACH STATEMENT EXECUTE FUNCTION app_health_remaining_truncated();
CREATE TRIGGER health_remaining_truncate AFTER TRUNCATE ON app_show FOR EACH STATEMENT EXECUTE FUNCTION app_health_remaining_truncated();
CREATE TRIGGER health_remaining_truncate AFTER TRUNCATE ON app_person FOR EACH STATEMENT EXECUTE FUNCTION app_health_remaining_truncated();
CREATE TRIGGER health_remaining_truncate AFTER TRUNCATE ON app_healthmetricreview FOR EACH STATEMENT EXECUTE FUNCTION app_health_remaining_truncated();
INSERT INTO app_health_series_dirty(xid,subject) VALUES(txid_current(),'');
INSERT INTO app_health_kp_photo_dirty(xid,url) VALUES(txid_current(),'');
"""
REVERSE = """
DROP TRIGGER health_series_tmdb_show ON app_show;
DROP TRIGGER health_series_tmdb_link ON app_seriestmdblink;
DROP FUNCTION app_health_series_tmdb_source();
DROP TRIGGER health_remaining_truncate ON app_seriestmdblink;
DROP TRIGGER health_remaining_truncate ON app_show;
DROP TRIGGER health_remaining_truncate ON app_person;
DROP TRIGGER health_remaining_truncate ON app_healthmetricreview;
DROP FUNCTION app_health_remaining_truncated();
DROP TRIGGER health_series_show ON app_show;
DROP TRIGGER health_series_review ON app_healthmetricreview;
DROP TRIGGER health_kp_photo ON app_person;
DROP FUNCTION app_health_series_source();
DROP FUNCTION app_health_mark_series(text,text,text,text,integer);
DROP FUNCTION app_health_kp_photo_source();
DROP TABLE app_health_series_summary,app_health_series_dirty,app_health_kp_photo_group,app_health_kp_photo_dirty,app_health_series_tmdb_group,app_health_series_tmdb_dirty;
"""

class Migration(migrations.Migration):
    dependencies = [('app', '0151_health_expiry_indexes')]
    operations = [migrations.RunSQL(SQL, REVERSE)]
