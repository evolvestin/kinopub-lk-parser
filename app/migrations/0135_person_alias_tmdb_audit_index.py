from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("app", "0134_skip_unchanged_show_metric_facts")]
    operations = [
        AddIndexConcurrently(
            model_name="person",
            index=models.Index(
                fields=["id"],
                include=["name", "tmdb_id", "master_person"],
                condition=models.Q(tmdb_id__isnull=False) & models.Q(master_person__isnull=False),
                name="idx_person_alias_tmdb_audit",
            ),
        ),
    ]
