from django.db import migrations, models


PRICE_FIELDS = (
    'input_micros_per_million',
    'cached_input_micros_per_million',
    'output_micros_per_million',
)


def invalidate_ambiguous_zero_prices(apps, schema_editor):
    # 旧字段默认 0，历史全零表无法证明价格曾被显式填写，须重新确认。
    budget = apps.get_model('planning', 'AiBudget')
    budget.objects.using(schema_editor.connection.alias).filter(
        **dict.fromkeys(PRICE_FIELDS, 0),
    ).update(**dict.fromkeys(PRICE_FIELDS, None))


def restore_nonnullable_prices(apps, schema_editor):
    budget = apps.get_model('planning', 'AiBudget')
    for name in PRICE_FIELDS:
        budget.objects.using(schema_editor.connection.alias).filter(
            **{f'{name}__isnull': True},
        ).update(**{name: 0})


class Migration(migrations.Migration):
    dependencies = [('planning', '0011_trip_day_destination_multidayplan_trip_multiday')]

    operations = [
        migrations.AlterField(
            model_name='aibudget', name=name, field=models.BigIntegerField(default=None, null=True),
        ) for name in PRICE_FIELDS
    ] + [migrations.RunPython(invalidate_ambiguous_zero_prices, restore_nonnullable_prices)]
