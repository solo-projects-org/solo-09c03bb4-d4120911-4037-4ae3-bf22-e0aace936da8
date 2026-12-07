"""端到端自测：基于 httpx TestClient 覆盖全部业务规则。

运行： python -m unittest tests.test_api -v
每个用例使用独立临时 SQLite 文件。
"""
import json
import os
import tempfile
import unittest

from fastapi.testclient import TestClient


class ApiTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        os.environ["DB_PATH"] = self.tmp.name
        # 延迟导入，确保读到本用例的 DB_PATH
        from app.database import init_db
        from app.main import create_app
        init_db()
        self.client = TestClient(create_app(), raise_server_exceptions=False)

    def tearDown(self):
        self.client.close()
        os.environ.pop("DB_PATH", None)
        for suffix in ("", "-wal", "-shm"):
            path = self.tmp.name + suffix
            if os.path.exists(path):
                os.unlink(path)

    # ---- 工具 ------------------------------------------------------

    def submit(self, batch_no, shift_no, docs):
        return self.client.put(
            f"/api/v1/staging/batches/{batch_no}",
            json={"batch_no": batch_no, "shift_no": shift_no, "documents": docs},
        )

    @staticmethod
    def doc(no, direction, pieces):
        return {"handover_no": no, "direction": direction, "piece_count": pieces}

    # ---- 用例 ------------------------------------------------------

    def test_01_health_and_empty(self):
        r = self.client.get("/api/v1/health")
        self.assertEqual(r.status_code, 200, r.text)
        r = self.client.get("/api/v1/staging/batches")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["batches"], [])
        r = self.client.get("/api/v1/staging/batches/NOPE")
        self.assertEqual(r.status_code, 404)
        self.assertEqual(r.json()["error"]["code"], "BATCH_NOT_FOUND")

    def test_02_submit_and_min_group_two_batches(self):
        r = self.submit("B1", "S1", [self.doc("H1", "SEND", 10), self.doc("H2", "SEND", 5)])
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["version"], 1)
        self.assertFalse(body["replaced"])

        # 对侧单在另一个批次 -> 最小批次组自动闭包到 B2
        r = self.submit("B2", "S1", [self.doc("H1", "RECV", 10), self.doc("H2", "RECV", 5)])
        self.assertEqual(r.status_code, 200, r.text)

        r = self.client.get("/api/v1/staging/batches/B1/group")
        self.assertEqual(r.status_code, 200)
        group = r.json()
        self.assertTrue(group["ok"])
        self.assertEqual({b["batch_no"] for b in group["batches"]}, {"B1", "B2"})
        self.assertEqual(len(group["documents"]), 4)
        self.assertEqual(group["discrepancies"], [])

        # 从 B2 出发得到同一组
        r2 = self.client.get("/api/v1/staging/batches/B2/group").json()
        self.assertEqual({d["handover_no"] for d in r2["documents"]}, {"H1", "H2"})

    def test_03_missing_opposite_keeps_staging(self):
        self.submit("B1", "S1", [self.doc("H1", "SEND", 10)])
        group = self.client.get("/api/v1/staging/batches/B1/group").json()
        self.assertFalse(group["ok"])
        self.assertEqual(group["discrepancies"][0]["issue"], "MISSING_OPPOSITE")
        self.assertEqual(group["discrepancies"][0]["handover_no"], "H1")
        # 单据仍在暂存
        self.assertEqual(len(self.client.get("/api/v1/staging/batches/B1").json()["documents"]), 1)

        r = self.client.post("/api/v1/checks", json={"root_batch_no": "B1"})
        self.assertEqual(r.status_code, 201)
        check = r.json()
        self.assertFalse(check["ok"])
        r = self.client.post("/api/v1/entries/confirm",
                             json={"check_no": check["check_no"], "idempotency_key": "K1"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"]["code"], "CHECK_HAS_DISCREPANCIES")

        # 补报对侧单后重新核对 -> 通过
        self.submit("B2", "S1", [self.doc("H1", "RECV", 10)])
        check2 = self.client.post("/api/v1/checks", json={"root_batch_no": "B1"}).json()
        self.assertTrue(check2["ok"])
        r = self.client.post("/api/v1/entries/confirm",
                             json={"check_no": check2["check_no"], "idempotency_key": "K1"})
        self.assertEqual(r.status_code, 201, r.text)

    def test_04_piece_count_mismatch_listed(self):
        self.submit("B1", "S1", [self.doc("H1", "SEND", 10)])
        self.submit("B2", "S1", [self.doc("H1", "RECV", 9)])
        group = self.client.get("/api/v1/staging/batches/B1/group").json()
        self.assertFalse(group["ok"])
        d = group["discrepancies"][0]
        self.assertEqual(d["issue"], "PIECE_COUNT_MISMATCH")
        self.assertEqual(d["send"]["piece_count"], 10)
        self.assertEqual(d["recv"]["piece_count"], 9)

        # 换报 B2 修正件数 -> 核对通过
        r = self.submit("B2", "S1", [self.doc("H1", "RECV", 10)])
        self.assertEqual(r.json()["version"], 2)
        self.assertTrue(r.json()["replaced"])
        group = self.client.get("/api/v1/staging/batches/B1/group").json()
        self.assertTrue(group["ok"])

    def test_05_same_direction_same_no_conflict(self):
        self.submit("B1", "S1", [self.doc("H1", "SEND", 10)])
        # 另一个批次提交同方向同号 -> 409 拒收
        r = self.submit("B2", "S1", [self.doc("H1", "SEND", 10)])
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"]["code"], "DOC_CONFLICT")
        self.assertEqual(r.json()["error"]["details"][0]["location"], "STAGING")

        # 同批次内重复 -> 422
        r = self.submit("B3", "S1", [self.doc("H9", "SEND", 1), self.doc("H9", "SEND", 2)])
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["error"]["code"], "DUPLICATE_DOC_IN_PAYLOAD")

        # 对侧同号不同方向是允许的
        r = self.submit("B3", "S1", [self.doc("H1", "RECV", 10)])
        self.assertEqual(r.status_code, 200, r.text)

    def test_06_full_replace_bumps_version_and_recheck(self):
        self.submit("B1", "S1", [self.doc("H1", "SEND", 10)])
        self.submit("B2", "S1", [self.doc("H1", "RECV", 10)])
        check = self.client.post("/api/v1/checks", json={"root_batch_no": "B1"}).json()

        # 组内批次 B2 换报 -> 确认时要求重核
        self.submit("B2", "S1", [self.doc("H1", "RECV", 10), self.doc("H3", "RECV", 7)])
        r = self.client.post("/api/v1/entries/confirm",
                             json={"check_no": check["check_no"], "idempotency_key": "K1"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"]["code"], "RECHECK_REQUIRED")
        self.assertEqual(r.json()["error"]["details"][0]["batch_no"], "B2")
        # 尚未入仓
        self.assertEqual(self.client.get("/api/v1/entries").json()["entries"], [])

        # 重核：补上报 B2 新引入 H3 的对侧单，再核对确认
        self.submit("B3", "S2", [self.doc("H3", "SEND", 7)])
        check2 = self.client.post("/api/v1/checks", json={"root_batch_no": "B1"}).json()
        self.assertTrue(check2["ok"])
        self.assertEqual(set(check2["batch_versions"]), {"B1", "B2", "B3"})
        r = self.client.post("/api/v1/entries/confirm",
                             json={"check_no": check2["check_no"], "idempotency_key": "K1"})
        self.assertEqual(r.status_code, 201, r.text)
        self.assertFalse(r.json()["replayed"])

    def test_07_unrelated_supplement_does_not_block_confirm(self):
        self.submit("B1", "S1", [self.doc("H1", "SEND", 10)])
        self.submit("B2", "S1", [self.doc("H1", "RECV", 10)])
        check = self.client.post("/api/v1/checks", json={"root_batch_no": "B1"}).json()

        # 无关补报：新批次新交接号，不与组内任何单据配对
        self.submit("B9", "S2", [self.doc("H99", "SEND", 3)])
        r = self.client.post("/api/v1/entries/confirm",
                             json={"check_no": check["check_no"], "idempotency_key": "K1"})
        self.assertEqual(r.status_code, 201, r.text)
        entry = r.json()
        self.assertEqual({d["handover_no"] for d in entry["documents"]}, {"H1"})
        # 无关批次仍在暂存
        self.assertIsNotNone(self.client.get("/api/v1/staging/batches/B9").json())

    def test_08_idempotent_replay_returns_original_result(self):
        self.submit("B1", "S1", [self.doc("H1", "SEND", 10)])
        self.submit("B2", "S1", [self.doc("H1", "RECV", 10)])
        check = self.client.post("/api/v1/checks", json={"root_batch_no": "B1"}).json()
        # 先备好第二张核对单（入仓后 B1 将离开暂存）
        check2 = self.client.post("/api/v1/checks", json={"root_batch_no": "B1"}).json()
        body = {"check_no": check["check_no"], "idempotency_key": "IDEM-1"}

        first = self.client.post("/api/v1/entries/confirm", json=body)
        self.assertEqual(first.status_code, 201)
        first_json = first.json()
        self.assertFalse(first_json["replayed"])

        # 重传完全相同的请求 -> 同一入仓结果，标记 replayed，不新增记录
        second = self.client.post("/api/v1/entries/confirm", json=body)
        self.assertEqual(second.status_code, 201)
        second_json = second.json()
        self.assertTrue(second_json["replayed"])
        self.assertEqual(second_json["entry_id"], first_json["entry_id"])
        self.assertEqual(second_json["idempotency_key"], "IDEM-1")
        self.assertEqual(len(self.client.get("/api/v1/entries").json()["entries"]), 1)

        # 幂等键复用于其他核对单 -> 409
        r = self.client.post("/api/v1/entries/confirm",
                             json={"check_no": check2["check_no"], "idempotency_key": "IDEM-1"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"]["code"], "IDEMPOTENCY_KEY_CONFLICT")

    def test_09_write_failure_rolls_back_whole_group(self):
        self.submit("B1", "S1", [self.doc("H1", "SEND", 10)])
        self.submit("B2", "S1", [self.doc("H1", "RECV", 10)])
        check = self.client.post("/api/v1/checks", json={"root_batch_no": "B1"}).json()

        r = self.client.post(
            "/api/v1/entries/confirm",
            json={"check_no": check["check_no"], "idempotency_key": "K-FAIL"},
            headers={"X-Simulate-Write-Failure": "1"},
        )
        self.assertEqual(r.status_code, 500)
        self.assertEqual(r.json()["error"]["code"], "DATABASE_WRITE_FAILED")

        # 整组仍留在暂存、没有任何入仓记录
        self.assertEqual(len(self.client.get("/api/v1/staging/batches").json()["batches"]), 2)
        self.assertEqual(self.client.get("/api/v1/entries").json()["entries"], [])

        # 去掉模拟失败后，同一核对单仍可正常确认
        r = self.client.post("/api/v1/entries/confirm",
                             json={"check_no": check["check_no"], "idempotency_key": "K-FAIL"})
        self.assertEqual(r.status_code, 201, r.text)

    def test_10_downstream_query_and_warehoused_conflict(self):
        self.submit("B1", "S1", [self.doc("H1", "SEND", 10), self.doc("H2", "SEND", 4)])
        self.submit("B2", "S1", [self.doc("H1", "RECV", 10), self.doc("H2", "RECV", 4)])
        check = self.client.post("/api/v1/checks", json={"root_batch_no": "B1"}).json()
        self.client.post("/api/v1/entries/confirm",
                         json={"check_no": check["check_no"], "idempotency_key": "K1"})

        # 下游按交接号查询
        q = self.client.get("/api/v1/handovers/H1").json()
        self.assertEqual(q["handover_no"], "H1")
        self.assertEqual({d["direction"] for d in q["documents"]}, {"SEND", "RECV"})
        sources = {d["source_batch"] for d in q["documents"]}
        self.assertEqual(sources, {"B1", "B2"})

        # 未入仓交接号 -> 404
        r = self.client.get("/api/v1/handovers/NOPE")
        self.assertEqual(r.status_code, 404)
        self.assertEqual(r.json()["error"]["code"], "HANDOVER_NOT_WAREHOUSED")

        # 已入仓的同方向同号再次报送 -> 冲突位置标记 WAREHOUSED
        r = self.submit("B8", "S2", [self.doc("H1", "SEND", 10)])
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"]["details"][0]["location"], "WAREHOUSED")

    def test_11_transitive_closure_over_three_batches(self):
        # B1(H1 SEND) - B2(H1 RECV, H2 SEND) - B3(H2 RECV)
        self.submit("B1", "S1", [self.doc("H1", "SEND", 10)])
        self.submit("B2", "S1", [self.doc("H1", "RECV", 10), self.doc("H2", "SEND", 6)])
        self.submit("B3", "S1", [self.doc("H2", "RECV", 6)])
        group = self.client.get("/api/v1/staging/batches/B1/group").json()
        self.assertTrue(group["ok"])
        self.assertEqual({b["batch_no"] for b in group["batches"]}, {"B1", "B2", "B3"})
        self.assertEqual(len(group["documents"]), 4)

    def test_12_request_validation(self):
        # 件数必须为正整数
        r = self.submit("B1", "S1", [self.doc("H1", "SEND", 0)])
        self.assertEqual(r.status_code, 422)
        # 非法方向
        r = self.submit("B1", "S1", [self.doc("H1", "NORTH", 5)])
        self.assertEqual(r.status_code, 422)
        # 空单据列表
        r = self.client.put("/api/v1/staging/batches/B1",
                            json={"batch_no": "B1", "shift_no": "S1", "documents": []})
        self.assertEqual(r.status_code, 422)
        # 路径与请求体批号不一致
        r = self.client.put("/api/v1/staging/batches/B1",
                            json={"batch_no": "B2", "shift_no": "S1",
                                  "documents": [self.doc("H1", "SEND", 5)]})
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["error"]["code"], "BATCH_NO_MISMATCH")
        # 确认缺少幂等键
        r = self.client.post("/api/v1/entries/confirm", json={"check_no": "C1"})
        self.assertEqual(r.status_code, 422)


if __name__ == "__main__":
    unittest.main(verbosity=2)
