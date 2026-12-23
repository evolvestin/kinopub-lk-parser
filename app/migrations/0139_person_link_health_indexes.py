from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


ROLES = ["Directing", "Director", "director", "\u0440\u0435\u0436\u0438\u0441\u0441\u0435\u0440", "\u0440\u0435\u0436\u0438\u0441\u0441\u0435\u0440\u044b", "\u0440\u0435\u0436\u0438\u0441\u0441\u0451\u0440", "\u0440\u0435\u0436\u0438\u0441\u0441\u0451\u0440\u044b"]


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("app", "0138_show_tmdb_director_evidence")]
    operations = [
        AddIndexConcurrently(
            model_name="person",
            index=models.Index(fields=["id"], include=["name", "master_person"], name="idx_person_link_lookup"),
        ),
        AddIndexConcurrently(
            model_name="person",
            index=models.Index(
                fields=["kinopoisk_person_id", "id"],
                condition=models.Q(master_person__isnull=True, kinopoisk_person_id__isnull=False),
                name="idx_person_root_kp_link",
            ),
        ),
        AddIndexConcurrently(
            model_name="showcrew",
            index=models.Index(
                fields=["show", "canonical_person", "person"],
                condition=models.Q(profession__in=ROLES) | models.Q(en_profession__in=ROLES),
                name="idx_crew_director_links",
            ),
        ),
    ]
