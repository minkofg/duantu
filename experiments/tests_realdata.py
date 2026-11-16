"""真实资料准备 + 本地 OSRM 适配的行为测试（第 43 轮）。

覆盖派发要求的真实适配风险：

- 已知 5 场馆 20 个有向点对与既有证据吻合（离线重放，不依赖服务在线）；
- 有向结果**不被对称化**；
- 服务不可用 / 单点无路 / 缺字段 → 正确 unknown 或错误，**不补值**；
- 取整不低估行车秒数；
- 完整数据时点对数 = n×(n-1)；
- dry-run 只写证据文件、**不写数据库**。

本地假服务用标准库 `http.server`（127.0.0.1），不发真实网络请求、不读 Key。
"""

from __future__ import annotations

import json
import socket
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from django.test import TestCase

from catalog.models import Place, TransportLeg
from experiments import realdata as rd

ROOT = Path(__file__).resolve().parent.parent
FIVE_POINT_DIR = ROOT / "docs" / "实施" / "证据" / "T6-OSRM五点验证"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _StubHandler(BaseHTTPRequestHandler):
    """把预设响应按路径前缀返回；不写日志。"""

    routes: dict = {}
    seen: list = []

    def do_GET(self):  # noqa: N802 - http.server 约定
        type(self).seen.append(self.path)
        key = "table" if self.path.startswith("/table/") else (
            "nearest" if self.path.startswith("/nearest/") else "route"
        )
        body = type(self).routes.get(key)
        if body is None:
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b"{}")
            return
        payload = json.dumps(body).encode("utf8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args, **kwargs):  # 静音
        return


class _StubServer:
    def __init__(self, routes: dict) -> None:
        self.routes = routes
        self.seen: list[str] = []
        handler = type("_H", (_StubHandler,), {"routes": routes, "seen": self.seen})
        self.httpd = HTTPServer(("127.0.0.1", 0), handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def _node(code: str, lon: float, lat: float, *, source_kind: str = "osm_named_object") -> dict:
    return {
        "code": code,
        "name": code,
        "kind": "attraction",
        "position": {"status": "known", "source_kind": source_kind, "lon": lon, "lat": lat},
    }


def _anchors(nodes: list[dict]) -> dict:
    return {
        node["code"]: {
            "lon": node["position"]["lon"],
            "lat": node["position"]["lat"],
            "snap_distance_m": 0.0,
            "road_name": "",
            "source_kind": "osrm_nearest_driving_road",
            "note": "测试落点",
        }
        for node in nodes
    }


class RoundingTests(unittest.TestCase):
    def test_seconds_never_underestimate(self):
        cases = [(96.0, 96), (96.0001, 97), (0.4, 1), (1246.3, 1247), (0.0, 0), (1.0000001, 2)]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(rd.seconds_from_duration(raw), expected)
                self.assertGreaterEqual(rd.seconds_from_duration(raw), int(raw))

    def test_meters_never_underestimate(self):
        self.assertEqual(rd.meters_int(993.4), 994)
        self.assertEqual(rd.meters_int(993.0), 993)

    def test_negative_duration_is_rejected(self):
        with self.assertRaises(rd.OsrmBadResponse):
            rd.seconds_from_duration(-1.0)


class KnownFiveVenueTests(unittest.TestCase):
    """已知 5 场馆结果与新客户端吻合（离线重放既有证据）。"""

    def _recorded(self) -> tuple[dict, list[dict], dict]:
        table = json.loads((FIVE_POINT_DIR / "Table原始结果.json").read_text(encoding="utf8"))
        samples = json.loads((FIVE_POINT_DIR / "五场馆样点.json").read_text(encoding="utf8"))
        rows = (FIVE_POINT_DIR / "五点有向交通.csv").read_text(encoding="utf8").splitlines()
        csv_rows = {}
        for line in rows[1:]:
            from_, to, distance, duration, known, *_rest = line.split(",")
            csv_rows[(from_, to)] = (float(distance), float(duration), known == "True")
        return table, samples, csv_rows

    def test_recorded_matrix_replays_to_same_values(self):
        table, samples, csv_rows = self._recorded()
        # 既有证据是 5×5 Table 响应；用记录值构造客户端替身
        stub = type("_C", (), {"table": lambda self, coords, annotations="duration,distance": table})()
        nodes = [
            _node(item["code"], *item["matrix_source_road_position"]) for item in samples
        ]
        anchors = {
            item["code"]: {
                "lon": item["matrix_source_road_position"][0],
                "lat": item["matrix_source_road_position"][1],
                "snap_distance_m": 0.0,
                "road_name": "",
                "source_kind": "osrm_nearest_driving_road",
                "note": "既有证据落点",
            }
            for item in samples
        }
        matrix = rd.build_matrix(nodes, anchors, client=stub)
        self.assertEqual(len(matrix["pairs"]), 20, "5 个节点应有 20 个非自身有向点对")
        self.assertEqual(matrix["unknown_pairs"], [])
        by_pair = {(row["from"], row["to"]): row for row in matrix["pairs"]}
        self.assertEqual(set(by_pair), set(csv_rows), "点对集合必须与既有证据一致")
        for key, (distance, duration, known) in csv_rows.items():
            row = by_pair[key]
            self.assertTrue(known)
            self.assertAlmostEqual(row["distance_m_raw"], distance, places=1)
            self.assertAlmostEqual(row["duration_s_raw"], duration, places=1)
            self.assertEqual(row["seconds_int"], rd.seconds_from_duration(duration))
            self.assertGreaterEqual(row["seconds_int"], int(duration))

    def test_direction_is_not_symmetrized(self):
        table, samples, csv_rows = self._recorded()
        stub = type("_C", (), {"table": lambda self, coords, annotations="duration,distance": table})()
        nodes = [_node(item["code"], *item["matrix_source_road_position"]) for item in samples]
        matrix = rd.build_matrix(nodes, _anchors(nodes), client=stub)
        by_pair = {(row["from"], row["to"]): row for row in matrix["pairs"]}
        asymmetric = 0
        for (from_, to), row in by_pair.items():
            reverse = by_pair[(to, from_)]
            if row["seconds_int"] != reverse["seconds_int"] or row["distance_m_raw"] != reverse["distance_m_raw"]:
                asymmetric += 1
        self.assertGreater(asymmetric, 0, "正反方向必须分别保留，不能被对称化")
        # 具体抽查一对已知不对称的点对
        pair = ("CS-REAL-01", "CS-REAL-03")
        self.assertNotEqual(by_pair[pair]["duration_s_raw"], by_pair[pair[::-1]]["duration_s_raw"])


class StubServiceTests(TestCase):
    """用本地假服务验证失败与未知路径。"""

    def test_service_unavailable_raises(self):
        port = _free_port()
        client = rd.OsrmClient(base_url=f"http://127.0.0.1:{port}", timeout=2.0)
        with self.assertRaises(rd.OsrmUnavailable):
            client.table([(112.98, 28.21), (112.97, 28.18)])

    def test_no_route_pair_stays_unknown_without_fallback(self):
        server = _StubServer(
            {
                "table": {
                    "code": "Ok",
                    "durations": [[0, 100.0], [None, 0]],
                    "distances": [[0, 1500.0], [None, 0]],
                }
            }
        )
        self.addCleanup(server.close)
        client = rd.OsrmClient(base_url=server.base_url)
        nodes = [_node("A", 112.98, 28.21), _node("B", 112.97, 28.18)]
        matrix = rd.build_matrix(nodes, _anchors(nodes), client=client)
        self.assertEqual(len(matrix["pairs"]), 1, "只有有路的方向进入 pairs")
        self.assertEqual(len(matrix["unknown_pairs"]), 1, "无路方向必须保持 unknown")
        self.assertEqual(matrix["unknown_pairs"][0]["to"], "A")
        self.assertIn("无路", matrix["unknown_pairs"][0]["reason"])

    def test_missing_fields_are_rejected_not_zero_filled(self):
        server = _StubServer({"table": {"code": "Ok"}})
        self.addCleanup(server.close)
        client = rd.OsrmClient(base_url=server.base_url)
        with self.assertRaises(rd.OsrmBadResponse):
            client.table([(112.98, 28.21), (112.97, 28.18)])

    def test_error_code_is_rejected(self):
        server = _StubServer({"table": {"code": "NoTable", "durations": [[0, 1], [1, 0]]}})
        self.addCleanup(server.close)
        client = rd.OsrmClient(base_url=server.base_url)
        with self.assertRaises(rd.OsrmBadResponse):
            client.table([(112.98, 28.21), (112.97, 28.18)])

    def test_nearest_uses_position_and_records_snap(self):
        server = _StubServer(
            {
                "nearest": {
                    "code": "Ok",
                    "waypoints": [
                        {"location": [112.9801, 28.2101], "distance": 261.1454, "name": "德雅路"}
                    ],
                }
            }
        )
        self.addCleanup(server.close)
        client = rd.OsrmClient(base_url=server.base_url)
        nodes = [_node("A", 112.98, 28.21)]
        anchors, failures = rd.road_anchors(nodes, client=client)
        self.assertEqual(failures, [])
        self.assertEqual(anchors["A"]["lon"], 112.9801)
        self.assertAlmostEqual(anchors["A"]["snap_distance_m"], 261.145, places=3)
        self.assertIn("/nearest/v1/driving/112.980000,28.210000", server.seen[0])


class MatrixShapeTests(TestCase):
    def test_complete_dataset_yields_n_times_n_minus_one_pairs(self):
        size = 21
        codes = [f"N{i:02d}" for i in range(size)]
        durations = [[0.0 if i == j else 100.0 + i + j for j in range(size)] for i in range(size)]
        distances = [[0.0 if i == j else 1000.0 + 10 * (i + j) for j in range(size)] for i in range(size)]
        server = _StubServer({"table": {"code": "Ok", "durations": durations, "distances": distances}})
        self.addCleanup(server.close)
        client = rd.OsrmClient(base_url=server.base_url)
        nodes = [_node(code, 112.9 + i * 0.001, 28.1 + i * 0.001) for i, code in enumerate(codes)]
        matrix = rd.build_matrix(nodes, _anchors(nodes), client=client)
        self.assertEqual(len(matrix["pairs"]), size * (size - 1))
        self.assertEqual(len(matrix["pairs"]), 420)
        self.assertEqual(matrix["unknown_pairs"], [])
        self.assertEqual({row["from"] for row in matrix["pairs"]}, set(codes))

    def test_matrix_uses_road_anchors_not_raw_positions(self):
        server = _StubServer(
            {
                "table": {
                    "code": "Ok",
                    "durations": [[0, 10.0], [20.0, 0]],
                    "distances": [[0, 100.0], [200.0, 0]],
                }
            }
        )
        self.addCleanup(server.close)
        client = rd.OsrmClient(base_url=server.base_url)
        nodes = [_node("A", 112.98, 28.21), _node("B", 112.97, 28.18)]
        anchors = {
            "A": {"lon": 113.111111, "lat": 28.222222, "snap_distance_m": 5.0, "road_name": "", "source_kind": "osrm_nearest_driving_road", "note": ""},
            "B": {"lon": 113.333333, "lat": 28.444444, "snap_distance_m": 7.0, "road_name": "", "source_kind": "osrm_nearest_driving_road", "note": ""},
        }
        rd.build_matrix(nodes, anchors, client=client)
        self.assertIn("113.111111,28.222222;113.333333,28.444444", server.seen[0])
        self.assertNotIn("112.980000", server.seen[0])


class PositionRuleTests(unittest.TestCase):
    def test_forbidden_sources_are_not_matrix_ready(self):
        for kind in ("同名公交站", "镇中心", "researcher_preset_reference"):
            node = _node("X", 112.9, 28.2, source_kind=kind)
            if kind == "researcher_preset_reference":
                node["kind"] = rd.START_NODE_KIND
                self.assertTrue(rd.position_ready(node), "研究预设起点本身是允许的位置来源")
                continue
            self.assertFalse(rd.position_ready(node), f"{kind} 不得作为矩阵位置来源")

    def test_unknown_position_is_not_ready(self):
        node = {"code": "X", "name": "X", "kind": "attraction", "position": {"status": "unknown", "unknown_reason": "缺来源"}}
        self.assertFalse(rd.position_ready(node))

    def test_position_comparison_flags_disagreement(self):
        node = {
            "code": "CS-REAL-03",
            "position": {"status": "known", "source_kind": "osm_polygon_centroid", "lon": 112.9758067, "lat": 28.1871260},
            "alternative_positions": [
                {"source_kind": "wikidata_entity_position", "source_object": "Q10939614", "lon": 112.987988, "lat": 28.189358, "note": "Wikidata 实体位置"}
            ],
        }
        rows = rd.compare_positions(node)
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0]["agree"], "约 1.2km 差异必须被标为不一致")
        self.assertGreater(rows[0]["distance_m"], 500)

    def test_position_comparison_accepts_close_match(self):
        node = {
            "code": "CS-REAL-04",
            "position": {"status": "known", "source_kind": "osm_polygon_centroid", "lon": 112.9881964, "lat": 28.2153290},
            "alternative_positions": [
                {"source_kind": "wikidata_entity_position", "source_object": "Q5942029", "lon": 112.98784, "lat": 28.21526, "note": ""}
            ],
        }
        rows = rd.compare_positions(node)
        self.assertTrue(rows[0]["agree"])


class DryRunTests(TestCase):
    """dry-run 必须只读文件 + 只写证据目录，不写数据库。"""

    def test_dry_run_writes_files_and_no_database_rows(self):
        import tempfile

        root = Path(tempfile.mkdtemp(prefix="t6_realdata_", dir=str(ROOT)))
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        resources = {
            "version": "TEST-DS/1",
            "nodes": [
                _node("A", 112.98, 28.21),
                _node("B", 112.97, 28.18),
                {
                    "code": rd.START_NODE_CODE,
                    "name": "研究预设起点",
                    "kind": rd.START_NODE_KIND,
                    "position": {
                        "status": "known",
                        "source_kind": "researcher_preset_reference",
                        "lon": 112.9798,
                        "lat": 28.1952,
                    },
                },
                {"code": "C", "name": "缺位置", "kind": "attraction", "position": {"status": "unknown", "unknown_reason": "缺可回查坐标来源"}},
            ],
        }
        path = root / "资源.json"
        path.write_text(json.dumps(resources, ensure_ascii=False), encoding="utf8")

        places_before = Place.objects.count()
        legs_before = TransportLeg.objects.count()

        server = _StubServer(
            {
                "nearest": {"code": "Ok", "waypoints": [{"location": [112.9801, 28.2101], "distance": 5.0, "name": "路"}]},
                "table": {
                    "code": "Ok",
                    "durations": [[0, 10.0, 20.0], [11.0, 0, 21.0], [12.0, 22.0, 0]],
                    "distances": [[0, 100.0, 200.0], [110.0, 0, 210.0], [120.0, 220.0, 0]],
                },
            }
        )
        self.addCleanup(server.close)
        result = rd.dry_run(
            resources_path=path,
            out_dir=root / "out",
            client=rd.OsrmClient(base_url=server.base_url),
        )
        self.assertEqual(result["nodes_total"], 4)
        self.assertEqual(result["nodes_with_position"], 3)
        self.assertEqual(result["nodes_missing_position"], 1)
        self.assertEqual(result["pairs"], 6, "3 个可用节点 → 3×2 有向点对")
        self.assertEqual(result["expected_pairs"], 6)
        self.assertTrue(Path(result["files"]["json"]).exists())
        self.assertTrue(Path(result["files"]["csv"]).exists())
        self.assertTrue((root / "out" / "编译快照.json").exists())
        snapshot = json.loads((root / "out" / "编译快照.json").read_text(encoding="utf8"))
        self.assertFalse(snapshot["dataset"]["planning_ready"], "编译快照不得标为可规划")
        self.assertTrue(all(not node["enabled"] for node in snapshot["nodes"]), "本轮不得启用节点")
        self.assertEqual(len(snapshot["transport"]), 6)
        self.assertEqual(snapshot["missing_positions"][0]["code"], "C")
        # 没有写数据库
        self.assertEqual(Place.objects.count(), places_before)
        self.assertEqual(TransportLeg.objects.count(), legs_before)

    def test_report_lists_missing_and_comparisons(self):
        result = {
            "version": "V",
            "resources": "r.json",
            "nodes_total": 2,
            "nodes_with_position": 1,
            "nodes_missing_position": 1,
            "anchor_failures": [],
            "pairs": 0,
            "unknown_pairs": 0,
            "expected_pairs": 0,
            "position_comparisons": [
                {"code": "X", "primary_source": "osm_polygon_centroid", "alternative_source": "wikidata_entity_position", "distance_m": 1200.0, "agree": False, "note": "n"}
            ],
            "snapshot": {"missing_positions": [{"code": "Y", "name": "Y", "reason": "缺来源"}]},
            "files": {},
        }
        text = rd.render_report(result)
        self.assertIn("缺来源", text)
        self.assertIn("**否**", text)


if __name__ == "__main__":
    unittest.main()
