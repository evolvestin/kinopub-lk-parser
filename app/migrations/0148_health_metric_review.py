from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('app', '0147_series_credit_evidence')]
    operations = [
        migrations.CreateModel(
            name='HealthMetricReview',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('kind', models.CharField(max_length=32)),
                ('subject', models.CharField(max_length=64)),
                ('fingerprint', models.CharField(max_length=64)),
                ('reason', models.CharField(max_length=100)),
                ('reviewed_at', models.DateTimeField(auto_now=True)),
            ],
            options={'constraints': [models.UniqueConstraint(
                fields=('kind', 'subject'), name='uniq_health_review_subject')]},
        ),
    ]
