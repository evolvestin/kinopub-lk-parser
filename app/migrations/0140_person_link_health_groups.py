from django.db import migrations


SQL = """
-- Install and initialize under the same transaction so writes cannot escape the backfill.
LOCK TABLE app_person, app_showcrew IN SHARE ROW EXCLUSIVE MODE;

CREATE TABLE app_director_health_fact (
    credit_id bigint PRIMARY KEY,
    show_id bigint NOT NULL,
    person_id bigint NOT NULL,
    root_id bigint NOT NULL,
    name_root_id bigint NOT NULL,
    name_key text
);
CREATE TABLE app_director_health_member (
    kind smallint NOT NULL,
    show_id bigint NOT NULL,
    group_key text NOT NULL,
    member_id bigint NOT NULL,
    refs bigint NOT NULL,
    PRIMARY KEY (kind, show_id, group_key, member_id)
);
CREATE TABLE app_director_health_group (
    kind smallint NOT NULL,
    show_id bigint NOT NULL,
    group_key text NOT NULL,
    members bigint NOT NULL,
    PRIMARY KEY (kind, show_id, group_key)
);
CREATE INDEX idx_director_health_duplicates ON app_director_health_group(kind)
    WHERE members > 1;
CREATE TABLE app_kp_health_group (
    kp_id integer PRIMARY KEY,
    members bigint NOT NULL
);
CREATE INDEX idx_kp_health_duplicates ON app_kp_health_group(kp_id) WHERE members > 1;

CREATE FUNCTION app_director_health_add(k smallint, s bigint, g text, m bigint)
RETURNS void LANGUAGE plpgsql AS $$
DECLARE n bigint;
BEGIN
    INSERT INTO app_director_health_member VALUES (k,s,g,m,1)
    ON CONFLICT (kind,show_id,group_key,member_id)
    DO UPDATE SET refs = app_director_health_member.refs + 1
    RETURNING refs INTO n;
    IF n = 1 THEN
        INSERT INTO app_director_health_group VALUES (k,s,g,1)
        ON CONFLICT (kind,show_id,group_key)
        DO UPDATE SET members = app_director_health_group.members + 1;
    END IF;
END $$;
CREATE FUNCTION app_director_health_remove(k smallint, s bigint, g text, m bigint)
RETURNS void LANGUAGE plpgsql AS $$
DECLARE n bigint;
BEGIN
    UPDATE app_director_health_member SET refs = refs - 1
    WHERE kind=k AND show_id=s AND group_key=g AND member_id=m
    RETURNING refs INTO n;
    IF n IS NULL THEN RAISE EXCEPTION 'Missing director health member'; END IF;
    IF n = 0 THEN
        DELETE FROM app_director_health_member
        WHERE kind=k AND show_id=s AND group_key=g AND member_id=m;
        UPDATE app_director_health_group SET members=members-1
        WHERE kind=k AND show_id=s AND group_key=g;
        DELETE FROM app_director_health_group
        WHERE kind=k AND show_id=s AND group_key=g AND members=0;
    END IF;
END $$;
CREATE FUNCTION app_director_health_fact_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        PERFORM app_director_health_remove(1::smallint, OLD.show_id, OLD.root_id::text, OLD.person_id);
        IF OLD.name_key IS NOT NULL THEN
            PERFORM app_director_health_remove(2::smallint, OLD.show_id, OLD.name_key, OLD.name_root_id);
        END IF;
        RETURN OLD;
    END IF;
    PERFORM app_director_health_add(1::smallint, NEW.show_id, NEW.root_id::text, NEW.person_id);
    IF NEW.name_key IS NOT NULL THEN
        PERFORM app_director_health_add(2::smallint, NEW.show_id, NEW.name_key, NEW.name_root_id);
    END IF;
    RETURN NEW;
END $$;

INSERT INTO app_director_health_fact
SELECT c.id,c.show_id,c.person_id,coalesce(c.canonical_person_id,p.master_person_id,p.id),
       coalesce(p.master_person_id,p.id),nullif(lower(btrim(p.name)),'')
FROM app_showcrew c JOIN app_person p ON p.id=c.person_id
WHERE c.profession IN ('Directing','Director','director','режиссер','режиссеры','режиссёр','режиссёры')
   OR c.en_profession IN ('Directing','Director','director','режиссер','режиссеры','режиссёр','режиссёры');
INSERT INTO app_director_health_member
SELECT 1,show_id,root_id::text,person_id,count(*) FROM app_director_health_fact
GROUP BY show_id,root_id,person_id
UNION ALL
SELECT 2,show_id,name_key,name_root_id,count(*) FROM app_director_health_fact
WHERE name_key IS NOT NULL GROUP BY show_id,name_key,name_root_id;
INSERT INTO app_director_health_group
SELECT kind,show_id,group_key,count(*) FROM app_director_health_member GROUP BY kind,show_id,group_key;
INSERT INTO app_kp_health_group
SELECT kinopoisk_person_id,count(*) FROM app_person
WHERE master_person_id IS NULL AND kinopoisk_person_id IS NOT NULL GROUP BY kinopoisk_person_id;

CREATE TRIGGER app_director_health_fact_change
AFTER INSERT OR DELETE ON app_director_health_fact FOR EACH ROW
EXECUTE FUNCTION app_director_health_fact_change();

CREATE FUNCTION app_director_health_sync_credit(cid bigint) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM app_showcrew WHERE id=cid AND (
            profession IN ('Directing','Director','director','режиссер','режиссеры','режиссёр','режиссёры')
            OR en_profession IN ('Directing','Director','director','режиссер','режиссеры','режиссёр','режиссёры')
        )
    ) THEN
        DELETE FROM app_director_health_fact WHERE credit_id=cid;
        RETURN;
    END IF;
    -- Serialize the name/root read with concurrent person changes.
    PERFORM p.id FROM app_person p JOIN app_showcrew c ON c.person_id=p.id
    WHERE c.id=cid FOR SHARE OF p;
    DELETE FROM app_director_health_fact WHERE credit_id=cid;
    INSERT INTO app_director_health_fact
    SELECT c.id,c.show_id,c.person_id,coalesce(c.canonical_person_id,p.master_person_id,p.id),
           coalesce(p.master_person_id,p.id),nullif(lower(btrim(p.name)),'')
    FROM app_showcrew c JOIN app_person p ON p.id=c.person_id
    WHERE c.id=cid AND (
       c.profession IN ('Directing','Director','director','режиссер','режиссеры','режиссёр','режиссёры')
       OR c.en_profession IN ('Directing','Director','director','режиссер','режиссеры','режиссёр','режиссёры'));
END $$;
CREATE FUNCTION app_director_health_sync_crew() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP='DELETE' THEN
        DELETE FROM app_director_health_fact WHERE credit_id=OLD.id;
        RETURN OLD;
    END IF;
    IF TG_OP='UPDATE' AND
       (OLD.show_id,OLD.person_id,OLD.canonical_person_id,OLD.profession,OLD.en_profession)
       IS NOT DISTINCT FROM
       (NEW.show_id,NEW.person_id,NEW.canonical_person_id,NEW.profession,NEW.en_profession) THEN
        RETURN NEW;
    END IF;
    PERFORM app_director_health_sync_credit(NEW.id);
    RETURN NEW;
END $$;
CREATE TRIGGER app_director_health_sync_crew
AFTER INSERT OR DELETE OR UPDATE OF show_id,person_id,canonical_person_id,profession,en_profession
ON app_showcrew FOR EACH ROW EXECUTE FUNCTION app_director_health_sync_crew();

CREATE FUNCTION app_kp_health_remove(k integer) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    UPDATE app_kp_health_group SET members=members-1 WHERE kp_id=k;
    DELETE FROM app_kp_health_group WHERE kp_id=k AND members=0;
END $$;
CREATE FUNCTION app_kp_health_add(k integer) RETURNS void LANGUAGE sql AS $$
    INSERT INTO app_kp_health_group VALUES (k,1)
    ON CONFLICT (kp_id) DO UPDATE SET members=app_kp_health_group.members+1;
$$;
CREATE FUNCTION app_person_health_sync() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE cid bigint;
BEGIN
    IF TG_OP <> 'UPDATE' OR
       (OLD.master_person_id,OLD.kinopoisk_person_id) IS DISTINCT FROM
       (NEW.master_person_id,NEW.kinopoisk_person_id) THEN
        IF TG_OP <> 'INSERT' THEN
            IF OLD.master_person_id IS NULL AND OLD.kinopoisk_person_id IS NOT NULL THEN
                PERFORM app_kp_health_remove(OLD.kinopoisk_person_id);
            END IF;
        END IF;
        IF TG_OP <> 'DELETE' THEN
            IF NEW.master_person_id IS NULL AND NEW.kinopoisk_person_id IS NOT NULL THEN
                PERFORM app_kp_health_add(NEW.kinopoisk_person_id);
            END IF;
        END IF;
    END IF;
    IF TG_OP='UPDATE' AND
       (OLD.name IS DISTINCT FROM NEW.name OR OLD.master_person_id IS DISTINCT FROM NEW.master_person_id) THEN
        FOR cid IN SELECT id FROM app_showcrew WHERE person_id=NEW.id AND (
            profession IN ('Directing','Director','director','режиссер','режиссеры','режиссёр','режиссёры')
            OR en_profession IN ('Directing','Director','director','режиссер','режиссеры','режиссёр','режиссёры')
        ) LOOP
            PERFORM app_director_health_sync_credit(cid);
        END LOOP;
    END IF;
    RETURN NULL;
END $$;
CREATE TRIGGER app_person_health_sync
AFTER INSERT OR DELETE OR UPDATE OF name,master_person_id,kinopoisk_person_id
ON app_person FOR EACH ROW EXECUTE FUNCTION app_person_health_sync();
ANALYZE app_director_health_group;
ANALYZE app_kp_health_group;
"""

REVERSE = """
DROP TRIGGER app_person_health_sync ON app_person;
DROP TRIGGER app_director_health_sync_crew ON app_showcrew;
DROP FUNCTION app_person_health_sync();
DROP FUNCTION app_kp_health_add(integer);
DROP FUNCTION app_kp_health_remove(integer);
DROP FUNCTION app_director_health_sync_crew();
DROP FUNCTION app_director_health_sync_credit(bigint);
DROP TRIGGER app_director_health_fact_change ON app_director_health_fact;
DROP FUNCTION app_director_health_fact_change();
DROP FUNCTION app_director_health_add(smallint,bigint,text,bigint);
DROP FUNCTION app_director_health_remove(smallint,bigint,text,bigint);
DROP TABLE app_director_health_fact, app_director_health_member,
           app_director_health_group, app_kp_health_group;
"""


class Migration(migrations.Migration):
    dependencies = [('app', '0139_person_link_health_indexes')]
    operations = [migrations.RunSQL(SQL, REVERSE)]
