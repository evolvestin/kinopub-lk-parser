from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ('app', '0131_tune_catalog_autovacuum'),
    ]

    operations = [
        AddIndexConcurrently(
            model_name='person',
            index=models.Index(
                fields=['-updated_at', '-id'],
                name='idx_person_admin_order',
            ),
        ),
    ]
