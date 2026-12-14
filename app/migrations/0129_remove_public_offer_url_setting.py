from django.db import migrations


def remove_public_offer_url_setting(apps, schema_editor):
    RuntimeSetting = apps.get_model('app', 'RuntimeSetting')
    RuntimeSetting.objects.using(schema_editor.connection.alias).filter(
        key='PUBLIC_OFFER_URL'
    ).delete()


class Migration(migrations.Migration):
    dependencies = [
        ('app', '0128_alter_runtimesetting_options_and_more'),
    ]

    operations = [
        migrations.RunPython(remove_public_offer_url_setting, migrations.RunPython.noop),
    ]
