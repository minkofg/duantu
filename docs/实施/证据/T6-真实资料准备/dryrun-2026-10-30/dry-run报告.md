# 真实资料与路网准备（dry-run）

- 资料版本：`REAL-DS-CS/2026-10-30.1`（文件 `docs\实施\T6-准备阶段\真实景点资料-20261030.json`）
- 节点：21 个（有可用位置 14、缺位置 7）
- 有向点对：182 个（应有 182 个；无路 unknown 0 个）
- 本 dry-run **未写数据库**：只产出矩阵、编译快照与报告。

## 一、缺位置的条目（不补值）

- `CS-REAL-06` 长沙市大围山国家森林公园：本地 OSM 仅有「大围山镇」镇中心节点，不得当作公园入口；本轮未取得可回查的公园范围/入口开放数据
- `CS-REAL-07` 长沙市杨开慧纪念馆：本轮未取得可回查的开放数据对象；未用同名村镇或公交站冒充
- `CS-REAL-08` 长沙市靖港古镇景区：本地 OSM 仅有「靖港镇」镇中心节点，不得当作景区入口；未取得可回查的景区范围对象
- `CS-REAL-13` 长沙市宁乡紫龙湾旅游区：本轮未取得可回查的开放数据对象或公开地址级坐标依据
- `CS-REAL-16` 长沙市关山旅游区：本地 OSM 只有「关山」「关山村」等村镇对象，不得当作景区入口；未取得可回查的景区范围对象
- `CS-REAL-18` 长沙千龙湖生态旅游区：本轮未取得可回查的开放数据对象或公开地址级坐标依据
- `CS-REAL-19` 长沙市浏阳秋收起义纪念园：本轮未取得可回查的开放数据对象；未用同名村镇或公交站冒充

## 二、多来源位置比对（不自动覆盖）

| 节点 | 主来源 | 备选来源 | 距离(m) | 一致 | 说明 |
| --- | --- | --- | --- | --- | --- |
| CS-REAL-02 | osm_polygon_centroid | wikidata_entity_position | 18.0 | 是 | Wikidata 实体位置；与本地 OSM 边界中心一致，未覆盖本地几何 |
| CS-REAL-03 | osm_polygon_centroid | wikidata_entity_position | 1219.4 | **否** | 与本地 OSM 边界中心相差约 1.2km，**不采信**为同一位置；保留差异记录，不覆盖本地几何 |
| CS-REAL-04 | osm_polygon_centroid | wikidata_entity_position | 35.8 | 是 | 与本地 OSM 边界中心约 35m，身份与位置一致；未覆盖本地几何 |
| CS-REAL-05 | osm_named_object | wikidata_entity_position | 206.2 | 是 | 与本地 OSM 具名对象约 200m，同属馆区范围，一致；未覆盖本地对象 |
| CS-REAL-10 | osm_named_object | wikidata_entity_position | 1958.4 | **否** | 与本地 OSM 具名对象约 2km，方向不同；保留差异记录，本地对象优先 |
| CS-REAL-11 | osm_named_object | wikidata_entity_position | 1561.9 | **否** | 与本地 OSM 具名对象约 1.6km（园区范围大，两者可能同属园区不同位置）；保留差异记录 |
| CS-REAL-15 | osm_named_object | wikidata_entity_position | 360.2 | 是 | 与本地正门对象约 330m，同属公园范围；保留差异记录，本地对象优先 |
