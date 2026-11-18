from django.db import migrations


def seed_home_slides(apps, schema_editor):
    slide = apps.get_model("management", "HomeSlide")
    slide.objects.using(schema_editor.connection.alias).bulk_create([
        slide(builtin="changsha", name="长沙夜景", position=10, enabled=True),
        slide(builtin="academy", name="书院", position=20, enabled=True),
        slide(builtin="museum", name="博物馆", position=30, enabled=True),
    ])


class Migration(migrations.Migration):
    dependencies = [("management", "0001_initial")]
    operations = [migrations.RunPython(seed_home_slides, migrations.RunPython.noop)]
