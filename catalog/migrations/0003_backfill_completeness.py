"""回填资料完备性字段：合成数据集身份、核实状态、时长来源类型与规则核实状态。

已有的合成闭环是**明确编写**的夹具，因此：
- 景点版本的两个规则核实状态标为 `known`（作者显式给出，不是猜的默认值）；
- 起点版本的预约/休息标为 `not_applicable`（起点不需要预约，也不需要安排休息）；
- 游览时长来源标为 `engineering_parameter`（人工工程参数，**不冒称官方实测**）；
- 闭馆规则留空（未登记就是未登记，不补“每天开放”）。

真实名录的 20 条由 `import_real_catalog` 单独导入为「待核实/不可规划」，不在这里猜数据。
"""

from __future__ import annotations

from django.db import migrations

SYNTHETIC_DATASET_KEY = "SYN-DS-T0/1.0.0"


def backfill(apps, schema_editor):
    CatalogDataset = apps.get_model("catalog", "CatalogDataset")
    CatalogState = apps.get_model("catalog", "CatalogState")
    Place = apps.get_model("catalog", "Place")
    PlaceVersion = apps.get_model("catalog", "PlaceVersion")

    dataset, _created = CatalogDataset.objects.get_or_create(
        key=SYNTHETIC_DATASET_KEY,
        defaults={
            "title": "T0 合成测试数据集",
            "scope": "本地合成夹具：6 个节点、30 条有向路段；仅用于毕业设计演示与回归。",
            "source_url": "",
            "source_date": None,
            "checked_at": None,
            "license_reference": "内部合成夹具，无外部许可要求",
            "is_synthetic": True,
            "planning_ready": True,
        },
    )

    Place.objects.filter(dataset__isnull=True).update(
        dataset=dataset,
        verification_status="synthetic_fixture",
        planning_allowed=True,
    )
    # 未登记的坐标保持 unknown，不补值
    Place.objects.filter(coordinate_status__isnull=True).update(coordinate_status="unknown")

    PlaceVersion.objects.all().update(
        duration_source_kind="engineering_parameter",
        closure_rules={},
    )
    PlaceVersion.objects.filter(place__kind="origin").update(
        requires_reservation_status="not_applicable",
        rest_allowed_status="not_applicable",
    )
    PlaceVersion.objects.exclude(place__kind="origin").update(
        requires_reservation_status="known",
        rest_allowed_status="known",
    )
    # 迁移里的历史模型没有自定义方法，这里显式推进一次资料修订号
    state = CatalogState.objects.filter(pk=1).first()
    if state is None:
        CatalogState.objects.create(pk=1, revision=1)
    else:
        CatalogState.objects.filter(pk=1).update(revision=(state.revision or 0) + 1)


def unbackfill(apps, schema_editor):
    """回滚只清掉回填值，不删除任何资料行。"""

    Place = apps.get_model("catalog", "Place")
    Place.objects.update(dataset=None)
    Place.objects.update(coordinate_status="unknown")


class Migration(migrations.Migration):
    dependencies = [("catalog", "0002_catalogdataset_place_coordinate_source_date_and_more")]
    operations = [migrations.RunPython(backfill, unbackfill)]
