from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("sharing", "0001_initial")]

    operations = [
        migrations.AddField(
            model_name="publicroute",
            name="sample_key",
            field=models.CharField(editable=False, max_length=40, null=True, unique=True),
        ),
    ]
