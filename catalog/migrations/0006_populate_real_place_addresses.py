"""为库内 20 处已启用的真实长沙景点填入公开地址。

仅通过历史模型批量更新 `address` 字段，不触发 `Place.save()`，不虚增 `CatalogState.revision`，
也不调用任何外部在线地图 API。
"""

from __future__ import annotations

from django.db import migrations

REAL_PLACE_ADDRESSES: dict[str, str] = {
    "CS-REAL-01": "湖南省长沙市开福区三一大道485号",
    "CS-REAL-04": "湖南省长沙市开福区东风路50号",
    "CS-REAL-05": "湖南省长沙市望城区雷锋街道正兴路42号",
    "CS-REAL-07": "湖南省长沙市长沙县开慧镇开慧村178号",
    "CS-REAL-08": "湖南省长沙市望城区靖港镇靖港古镇",
    "CS-REAL-10": "湖南省长沙市天心区芙蓉南路四段729号",
    "CS-REAL-14": "湖南省长沙市宁乡市沩山乡毗卢峰下",
    "CS-REAL-16": "湖南省长沙市宁乡市金洲镇关山旅游社区",
    "CS-REAL-18": "湖南省长沙市望城区靖港镇格塘村千龙湖",
    "CS-REAL-20": "湖南省长沙市望城区铜官窑大道1号",
    "CS-REAL-21": "湖南省长沙市开福区新河三角洲滨江文化园内",
    "CS-REAL-22": "湖南省长沙市天心区杉木冲西路49号",
    "CS-REAL-23": "湖南省长沙市芙蓉区人民东路391号",
    "CS-REAL-24": "湖南省长沙市岳麓区麓山路273号",
    "CS-REAL-25": "湖南省长沙市天心区白沙路92号",
    "CS-REAL-26": "湖南省长沙市岳麓区靳江路2号",
    "CS-REAL-27": "湖南省长沙市岳麓区潇湘南路一段385号",
    "CS-REAL-28": "湖南省长沙市岳麓区潇湘南路一段387号",
    "CS-REAL-30": "湖南省长沙市岳麓区登高路58号",
    "CS-REAL-32": "湖南省长沙市开福区东风路22号",
}


def populate_addresses(apps, schema_editor):
    Place = apps.get_model("catalog", "Place")
    for code, address in REAL_PLACE_ADDRESSES.items():
        Place.objects.filter(
            code=code,
            kind="attraction",
            is_enabled=True,
            planning_allowed=True,
            is_synthetic=False,
        ).update(address=address)


def clear_addresses(apps, schema_editor):
    Place = apps.get_model("catalog", "Place")
    Place.objects.filter(
        code__in=list(REAL_PLACE_ADDRESSES),
        kind="attraction",
        is_synthetic=False,
    ).update(address="")


class Migration(migrations.Migration):

    dependencies = [
        ("catalog", "0005_place_address"),
    ]

    operations = [
        migrations.RunPython(populate_addresses, clear_addresses),
    ]
