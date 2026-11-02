from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("planning", "0009_trip_reference_order"),
    ]

    operations = [
        migrations.AddField(
            model_name="conditionversion",
            name="rest_node_codes",
            field=models.JSONField(blank=True, default=list, verbose_name="固定休息地点"),
        ),
    ]
