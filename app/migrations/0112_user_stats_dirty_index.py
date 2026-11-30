from django.db import migrations, models
from django.db.models import Q


class Migration(migrations.Migration):
    dependencies = [
        ('app', '0111_user_stats_aggregate'),
    ]

    operations = [
        migrations.AddIndex(
            model_name='userstatsaggregate',
            index=models.Index(
                fields=['id'],
                name='user_stats_dirty_id_idx',
                condition=Q(dirty=True),
            ),
        ),
    ]
