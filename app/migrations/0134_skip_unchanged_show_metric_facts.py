from django.db import migrations


OLD_FUNCTION = """
CREATE OR REPLACE FUNCTION app_mark_show_catalog_metric_summary_dirty()
RETURNS trigger AS $$
BEGIN
    IF TG_OP IN ('UPDATE', 'DELETE') THEN
        INSERT INTO app_showmetricsummarydirty (show_id)
        VALUES (OLD.id) ON CONFLICT DO NOTHING;
    END IF;
    IF TG_OP IN ('INSERT', 'UPDATE') THEN
        INSERT INTO app_showmetricsummarydirty (show_id)
        VALUES (NEW.id) ON CONFLICT DO NOTHING;
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;
"""

NEW_FUNCTION = """
CREATE OR REPLACE FUNCTION app_mark_show_catalog_metric_summary_dirty()
RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        -- Catalog metrics depend on the presence of an IMDb rating.
        -- Numeric changes alone do not change any catalog metric.
        IF ROW(OLD.id, OLD.type, OLD.kinopub_id, OLD.tmdb_id, OLD.status,
               OLD.year, OLD.plot, OLD.kinopoisk_url, OLD.kinopoisk_rating_available,
               OLD.poiskkino_updated_at, OLD.imdb_id, OLD.imdb_url,
               OLD.imdb_rating IS NULL, OLD.imdb_rating_available)
           IS NOT DISTINCT FROM
           ROW(NEW.id, NEW.type, NEW.kinopub_id, NEW.tmdb_id, NEW.status,
               NEW.year, NEW.plot, NEW.kinopoisk_url, NEW.kinopoisk_rating_available,
               NEW.poiskkino_updated_at, NEW.imdb_id, NEW.imdb_url,
               NEW.imdb_rating IS NULL, NEW.imdb_rating_available) THEN
            RETURN NULL;
        END IF;
        IF OLD.id IS DISTINCT FROM NEW.id THEN
            INSERT INTO app_showmetricsummarydirty (show_id)
            VALUES (OLD.id) ON CONFLICT DO NOTHING;
        END IF;
    ELSIF TG_OP = 'DELETE' THEN
        INSERT INTO app_showmetricsummarydirty (show_id)
        VALUES (OLD.id) ON CONFLICT DO NOTHING;
        RETURN NULL;
    END IF;
    INSERT INTO app_showmetricsummarydirty (show_id)
    VALUES (NEW.id) ON CONFLICT DO NOTHING;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;
"""


class Migration(migrations.Migration):
    dependencies = [('app', '0133_remove_superuser_bootstrap_settings')]
    operations = [migrations.RunSQL(NEW_FUNCTION, OLD_FUNCTION)]
