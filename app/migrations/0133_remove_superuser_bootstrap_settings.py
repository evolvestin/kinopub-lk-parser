from django.db import migrations


def remove_superuser_bootstrap_settings(apps, schema_editor):
    RuntimeSetting = apps.get_model('app', 'RuntimeSetting')
    RuntimeSetting.objects.using(schema_editor.connection.alias).filter(
        key__in=(
            'DJANGO_SUPERUSER_EMAIL',
            'DJANGO_SUPERUSER_PASSWORD',
            'DJANGO_SUPERUSER_USERNAME',
        )
    ).delete()


class Migration(migrations.Migration):
    dependencies = [('app', '0132_person_admin_order_index')]

    operations = [
        migrations.RunPython(remove_superuser_bootstrap_settings, migrations.RunPython.noop),
    ]
