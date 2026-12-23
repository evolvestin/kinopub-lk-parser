from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('app', '0137_index_person_canonical_updates')]

    operations = [
        migrations.AddField(
            model_name='show',
            name='tmdb_director_evidence',
            field=models.JSONField(blank=True, editable=False, null=True),
        ),
    ]
