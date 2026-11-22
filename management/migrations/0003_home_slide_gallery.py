from django.db import migrations, models

import management.gallery


def check_builtin_slides(apps, schema_editor):
    slides = apps.get_model("management", "HomeSlide").objects.using(schema_editor.connection.alias)
    if slides.exclude(builtin__in=("changsha", "academy", "museum"), image="").exists():
        raise RuntimeError("旧轮播含图库外图片，请先将对应轮播项移出再执行迁移。")


class Migration(migrations.Migration):
    dependencies = [("management", "0002_seed_home_slides")]

    operations = [
        migrations.RunPython(check_builtin_slides),
        migrations.RenameField(model_name="homeslide", old_name="builtin", new_name="image_key"),
        migrations.AlterField(
            model_name="homeslide",
            name="image_key",
            field=models.CharField("图库图片", max_length=16, choices=management.gallery.gallery_choices),
        ),
        migrations.RemoveField(model_name="homeslide", name="image"),
    ]
