"""撤回（按入仓号整组退回暂存）端到端自测。

运行： python -m unittest tests.test_withdraw -v
每个用例使用独立临时 SQLite 文件；覆盖：
- 按入仓号撤回、来源批映射恢复（沿用原批号 / 改批号 / 改班次）
- 映射缺漏、多余、目标批号重复、目标批被占用 -> 整组拒绝且无副作用
- 写入失败原子回滚（原数据照常查询、暂存不增）
- 撤回单据退出现行交接号查询与已入仓同号检查
- 旧核对单失效（即使沿用原批号），新核对单可再次入仓；无关核对单仍可确认
- 原确认请求重传返回原入仓号/原单据并标记 withdrawn
- 撤回请求同映射重传返回原退回结果，换映射 409
- 旧版 SQLite 库自动迁移、历史入仓单可撤回
- 兼容数字 entry_id 路径、别名请求体与 /entries/withdraw body 入口
"""
import os
import sqlite3
import tempfile
import unittest

from fastapi.testclient import TestClient


class WithdrawTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        os.environ["DB_PATH"] = self.tmp.name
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

    def doc(self, no, direction, pieces):
        return {"handover_no": no, "direction": direction, "piece_count": pieces}

    def submit(self, batch_no, shift_no, docs):
        return self.client.put(
            f"/api/v1/staging/batches/{batch_no}",
            json={"batch_no": batch_no, "shift_no": shift_no, "documents": docs},
        )

    def confirm_group(self, root, key, check_no=None):
        if check_no is None:
            r = self.client.post("/api/v1/checks", json={"root_batch_no": root})
            self.assertEqual(r.status_code, 201, r.text)
            check_no = r.json()["check_no"]
        r = self.client.post("/api/v1/entries/confirm",
                             json={"check_no": check_no, "idempotency_key": key})
        self.assertEqual(r.status_code, 201, r.text)
        return r.json(), check_no

    def withdraw(self, ref, mappings, path=True, headers=None):
        if path:
            url = f"/api/v1/entries/{ref}/withdraw"
        else:
            url = "/api/v1/entries/withdraw"
        body = {"mappings": mappings} if path else {"entry_id": ref, "mappings": mappings}
        return self.client.post(url, json=body, headers=headers or {})

    def pair_group(self, prefix="H", batches=("B1", "B2"), shift="S1", pieces=10):
        """报送一对收发批并整组入仓，返回 (entry_json, check_no, handover_no)。"""
        h = f"{prefix}{self._uniq()}"
        self.assertEqual(self.submit(batches[0], shift, [self.doc(h, "SEND", pieces)]).status_code, 200)
        self.assertEqual(self.submit(batches[1], shift, [self.doc(h, "RECV", pieces)]).status_code, 200)
        entry, check_no = self.confirm_group(batches[0], f"key-{h}")
        return entry, check_no, h

    @staticmethod
    def _uniq():
        import uuid
        return uuid.uuid4().hex[:8]

    # ---- 核心 happy path -------------------------------------------

    def test_01_withdraw_reuses_original_batch_numbers(self):
        entry, check_no, h = self.pair_group()
        entry_no = entry["entry_no"]
        self.assertTrue(entry_no.startswith("ENT-"))
        self.assertEqual(entry["withdrawn"], False)

        # 撤回前下游可查
        q = self.client.get(f"/api/v1/handovers/{h}")
        self.assertEqual(q.status_code, 200, q.text)
        self.assertEqual({d["source_batch"] for d in q.json()["documents"]}, {"B1", "B2"})

        r = self.withdraw(entry_no, [
            {"source_batch_no": "B1", "target_batch_no": "B1", "shift_no": "S9"},
            {"source_batch_no": "B2", "target_batch_no": "B2", "shift_no": "S9"},
        ])
        self.assertEqual(r.status_code, 200, r.text)
        w = r.json()
        self.assertEqual(w["result"], "WITHDRAWN")
        self.assertTrue(w["withdraw_no"].startswith("WD-"))
        self.assertEqual(w["entry_no"], entry_no)
        self.assertFalse(w["replayed"])
        self.assertEqual({b["source_batch_no"] for b in w["restored_batches"]}, {"B1", "B2"})
        self.assertEqual({b["batch_no"] for b in w["restored_batches"]}, {"B1", "B2"})
        self.assertTrue(all(b["shift_no"] == "S9" for b in w["restored_batches"]))
        self.assertEqual(sum(b["document_count"] for b in w["restored_batches"]), 2)
        # 原单据按入仓来源分批带回
        self.assertEqual({(d["handover_no"], d["direction"], d["source_batch"])
                         for d in w["documents"]},
                         {(h, "SEND", "B1"), (h, "RECV", "B2")})
        # 用于入仓的旧核对单被标记失效
        self.assertIn(check_no, w["invalidated_checks"])

        # 撤回的单据退出现行交接号查询
        r = self.client.get(f"/api/v1/handovers/{h}")
        self.assertEqual(r.status_code, 404)
        self.assertEqual(r.json()["error"]["code"], "HANDOVER_NOT_WAREHOUSED")

        # 恢复批回到暂存，班次为映射指定值，单据完整
        b1 = self.client.get("/api/v1/staging/batches/B1").json()
        self.assertEqual(b1["shift_no"], "S9")
        self.assertEqual(b1["version"], 1)
        self.assertEqual([(d["handover_no"], d["direction"], d["piece_count"])
                          for d in b1["documents"]], [(h, "SEND", 10)])
        b2 = self.client.get("/api/v1/staging/batches/B2").json()
        self.assertEqual(b2["shift_no"], "S9")
        self.assertEqual([d["direction"] for d in b2["documents"]], ["RECV"])

        # 已入仓同号检查不再命中 WAREHOUSED；新批报同方向同号 -> STAGING 冲突（恢复批持有）
        r = self.submit("B9", "S2", [self.doc(h, "SEND", 10)])
        self.assertEqual(r.status_code, 409)
        err = r.json()["error"]
        self.assertEqual(err["code"], "DOC_CONFLICT")
        self.assertEqual(err["details"][0]["location"], "STAGING")
        self.assertEqual(err["details"][0]["held_by"], "B1")

        # 入仓列表中该 entry 标记 withdrawn
        entries = self.client.get("/api/v1/entries").json()["entries"]
        mine = [e for e in entries if e["entry_no"] == entry_no][0]
        self.assertTrue(mine["withdrawn"])
        self.assertIsNotNone(mine["withdrawn_at"])

        # GET /entries/{entry_no} 返回归档原单与映射
        g = self.client.get(f"/api/v1/entries/{entry_no}")
        self.assertEqual(g.status_code, 200)
        gj = g.json()
        self.assertTrue(gj["withdrawn"])
        self.assertEqual(len(gj["documents"]), 2)
        self.assertEqual(len(gj["mapping"]), 2)

    def test_02_withdraw_rename_target_batches_and_recheck_reconfirm(self):
        entry, old_check, h = self.pair_group(prefix="R")
        entry_no = entry["entry_no"]

        r = self.withdraw(entry_no, [
            {"source_batch_no": "B1", "target_batch_no": "RB1", "shift_no": "S3"},
            {"source_batch_no": "B2", "target_batch_no": "RB2", "shift_no": "S3"},
        ])
        self.assertEqual(r.status_code, 200, r.text)

        # 旧核对单（快照键是原批号 B1/B2）不能确认恢复批
        r = self.client.post("/api/v1/entries/confirm",
                             json={"check_no": old_check, "idempotency_key": "old-after-wd"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"]["code"], "CHECK_INVALIDATED")

        # 从新目标批发起核对：对侧配对跨改名批次仍闭包成组、核对通过
        g = self.client.get("/api/v1/staging/batches/RB1/group")
        self.assertEqual(g.status_code, 200, g.text)
        self.assertTrue(g.json()["ok"], g.json())
        self.assertEqual({b["batch_no"] for b in g.json()["batches"]}, {"RB1", "RB2"})

        new_check = self.client.post("/api/v1/checks", json={"root_batch_no": "RB1"}).json()
        self.assertTrue(new_check["ok"])
        r = self.client.post("/api/v1/entries/confirm",
                             json={"check_no": new_check["check_no"], "idempotency_key": "redo-key"})
        self.assertEqual(r.status_code, 201, r.text)
        new_entry = r.json()
        self.assertNotEqual(new_entry["entry_no"], entry_no)
        self.assertFalse(new_entry["withdrawn"])
        self.assertEqual({d["source_batch"] for d in new_entry["documents"]}, {"RB1", "RB2"})

        # 下游查询恢复供数，指向新入仓号/新来源批
        q = self.client.get(f"/api/v1/handovers/{h}").json()
        self.assertEqual({d["entry_no"] for d in q["documents"]}, {new_entry["entry_no"]})
        self.assertEqual({d["source_batch"] for d in q["documents"]}, {"RB1", "RB2"})

        # 恢复批入仓后暂存清空
        self.assertEqual(self.client.get("/api/v1/staging/batches/RB1").status_code, 404)
        self.assertEqual(self.client.get("/api/v1/staging/batches/RB2").status_code, 404)

    def test_03_old_check_blocked_even_when_reusing_original_numbers(self):
        entry, old_check, h = self.pair_group(prefix="K")
        self.assertEqual(self.withdraw(entry["entry_no"], [
            {"source_batch_no": "B1", "target_batch_no": "B1", "shift_no": "S1"},
            {"source_batch_no": "B2", "target_batch_no": "B2", "shift_no": "S1"},
        ]).status_code, 200)

        # 恢复批 version 重置为 1，与旧快照版本可能相同，但失效标记优先拦截
        b1 = self.client.get("/api/v1/staging/batches/B1").json()
        self.assertEqual(b1["version"], 1)
        r = self.client.post("/api/v1/entries/confirm",
                             json={"check_no": old_check, "idempotency_key": "K-OLD-REUSE"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"]["code"], "CHECK_INVALIDATED")

        # 同批号换报（承运人换报流程）后用新核对单仍可入仓
        r = self.submit("B1", "S1", [self.doc(h, "SEND", 10), self.doc(h + "X", "SEND", 2)])
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["version"], 2)
        self.submit("B2", "S1", [self.doc(h, "RECV", 10), self.doc(h + "X", "RECV", 2)])
        chk = self.client.post("/api/v1/checks", json={"root_batch_no": "B1"}).json()
        self.assertTrue(chk["ok"], chk)
        r = self.client.post("/api/v1/entries/confirm",
                             json={"check_no": chk["check_no"], "idempotency_key": "K-NEW-REUSE"})
        self.assertEqual(r.status_code, 201, r.text)

    def test_04_mapping_missing_and_extra_reject_whole_group(self):
        entry, _, h = self.pair_group(prefix="M")
        ref = entry["entry_no"]

        # 缺漏 B2
        r = self.withdraw(ref, [
            {"source_batch_no": "B1", "target_batch_no": "T1", "shift_no": "S1"},
        ])
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["error"]["code"], "WITHDRAW_MAPPING_MISMATCH")
        issues = {d["issue"] for d in r.json()["error"]["details"]}
        self.assertIn("MISSING_SOURCE_MAPPING", issues)

        # 多余来源批
        r = self.withdraw(ref, [
            {"source_batch_no": "B1", "target_batch_no": "T1", "shift_no": "S1"},
            {"source_batch_no": "B2", "target_batch_no": "T2", "shift_no": "S1"},
            {"source_batch_no": "B9X", "target_batch_no": "T3", "shift_no": "S1"},
        ])
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["error"]["code"], "WITHDRAW_MAPPING_MISMATCH")
        self.assertIn("EXTRA_SOURCE_MAPPING",
                      {d["issue"] for d in r.json()["error"]["details"]})

        # 拒绝后原数据照常供数、暂存不增、入仓未标记撤回
        q = self.client.get(f"/api/v1/handovers/{h}")
        self.assertEqual(q.status_code, 200)
        self.assertEqual(len(q.json()["documents"]), 2)
        self.assertEqual([b["batch_no"] for b in self.client.get("/api/v1/staging/batches").json()["batches"]], [])
        g = self.client.get(f"/api/v1/entries/{ref}").json()
        self.assertFalse(g["withdrawn"])

    def test_05_duplicate_target_batch_rejected(self):
        entry, _, _ = self.pair_group(prefix="D")
        r = self.withdraw(entry["entry_no"], [
            {"source_batch_no": "B1", "target_batch_no": "DUP", "shift_no": "S1"},
            {"source_batch_no": "B2", "target_batch_no": "DUP", "shift_no": "S1"},
        ])
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["error"]["code"], "DUPLICATE_TARGET_BATCH_IN_PAYLOAD")
        self.assertEqual(r.json()["error"]["details"][0]["target_batch_no"], "DUP")
        # 无任何恢复批
        self.assertEqual(self.client.get("/api/v1/staging/batches").json()["batches"], [])

    def test_06_occupied_target_batch_rejected(self):
        entry, _, h = self.pair_group(prefix="O")
        # 预先占用目标批号 OCC（一张无关单）
        self.assertEqual(self.submit("OCC", "S2", [self.doc("H-OCC-1", "SEND", 1)]).status_code, 200)

        r = self.withdraw(entry["entry_no"], [
            {"source_batch_no": "B1", "target_batch_no": "OCC", "shift_no": "S1"},
            {"source_batch_no": "B2", "target_batch_no": "B2", "shift_no": "S1"},
        ])
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"]["code"], "TARGET_BATCH_OCCUPIED")
        self.assertEqual(r.json()["error"]["details"][0]["target_batch_no"], "OCC")

        # 整组未撤回：原交接号仍可查；OCC 暂存批原样；B1/B2 未恢复
        self.assertEqual(self.client.get(f"/api/v1/handovers/{h}").status_code, 200)
        batches = {b["batch_no"] for b in self.client.get("/api/v1/staging/batches").json()["batches"]}
        self.assertEqual(batches, {"OCC"})
        self.assertEqual(self.client.get("/api/v1/staging/batches/B1").status_code, 404)

    def test_07_unknown_entry_ref_404(self):
        r = self.withdraw("ENT-NOPE000000", [
            {"source_batch_no": "B1", "target_batch_no": "T1", "shift_no": "S1"},
        ])
        self.assertEqual(r.status_code, 404)
        self.assertEqual(r.json()["error"]["code"], "ENTRY_NOT_FOUND")

        # 数字 entry_id 也可定位
        entry, _, _ = self.pair_group(prefix="N")
        r = self.withdraw(str(entry["entry_id"]), [
            {"source_batch_no": "B1", "target_batch_no": "B1", "shift_no": "S1"},
            {"source_batch_no": "B2", "target_batch_no": "B2", "shift_no": "S1"},
        ])
        self.assertEqual(r.status_code, 200, r.text)

    def test_08_write_failure_rolls_back_atomically(self):
        entry, _, h = self.pair_group(prefix="F")
        ref = entry["entry_no"]

        r = self.withdraw(ref, [
            {"source_batch_no": "B1", "target_batch_no": "B1", "shift_no": "S1"},
            {"source_batch_no": "B2", "target_batch_no": "B2", "shift_no": "S1"},
        ], headers={"X-Simulate-Write-Failure": "1"})
        self.assertEqual(r.status_code, 500)
        self.assertEqual(r.json()["error"]["code"], "DATABASE_WRITE_FAILED")

        # 原数据照常供数
        q = self.client.get(f"/api/v1/handovers/{h}")
        self.assertEqual(q.status_code, 200)
        self.assertEqual(len(q.json()["documents"]), 2)
        # 暂存不增、入仓未撤回
        self.assertEqual(self.client.get("/api/v1/staging/batches").json()["batches"], [])
        g = self.client.get(f"/api/v1/entries/{ref}").json()
        self.assertFalse(g["withdrawn"])

        # 去掉模拟头后同一映射撤回成功
        r = self.withdraw(ref, [
            {"source_batch_no": "B1", "target_batch_no": "B1", "shift_no": "S1"},
            {"source_batch_no": "B2", "target_batch_no": "B2", "shift_no": "S1"},
        ])
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["withdraw_no"])

    def test_09_replay_same_mapping_returns_original_result_other_mapping_rejected(self):
        entry, _, _ = self.pair_group(prefix="P")
        mapping = [
            {"source_batch_no": "B1", "target_batch_no": "B1", "shift_no": "S1"},
            {"source_batch_no": "B2", "target_batch_no": "B2", "shift_no": "S1"},
        ]
        first = self.withdraw(entry["entry_no"], mapping).json()
        wd_no = first["withdraw_no"]

        # 同映射重传 -> 原退回结果，replayed=true，同一撤回单号，不重复恢复
        second = self.withdraw(entry["entry_no"], mapping)
        self.assertEqual(second.status_code, 200, second.text)
        sj = second.json()
        self.assertTrue(sj["replayed"])
        self.assertEqual(sj["withdraw_no"], wd_no)
        self.assertEqual(sj["entry_no"], first["entry_no"])
        self.assertEqual(sj["restored_batches"], first["restored_batches"])
        self.assertEqual(sj["replay_count"], 1)
        # 暂存批仍是恢复的两个，单据数不变
        batches = self.client.get("/api/v1/staging/batches").json()["batches"]
        self.assertEqual({b["batch_no"] for b in batches}, {"B1", "B2"})
        self.assertEqual(len(self.client.get("/api/v1/staging/batches/B1").json()["documents"]), 1)

        # 换映射 -> 409，状态保持原映射
        changed = [
            {"source_batch_no": "B1", "target_batch_no": "OTHER1", "shift_no": "S8"},
            {"source_batch_no": "B2", "target_batch_no": "OTHER2", "shift_no": "S8"},
        ]
        r = self.withdraw(entry["entry_no"], changed)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"]["code"], "WITHDRAW_MAPPING_CONFLICT")
        # 原恢复批仍在，新目标批未出现
        self.assertEqual(self.client.get("/api/v1/staging/batches/OTHER1").status_code, 404)
        self.assertEqual(self.client.get("/api/v1/staging/batches/B1").status_code, 200)

        # 再按原映射重传仍成功
        r = self.withdraw(entry["entry_no"], mapping)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["replayed"])
        self.assertEqual(r.json()["replay_count"], 2)

    def test_10_original_confirm_replay_after_withdraw_marks_withdrawn(self):
        # 完整序列：报送 Q1/Q2 -> 核对 -> 用固定幂等键入仓 -> 撤回 -> 原确认请求重传
        h = "O" + self._uniq()
        self.assertEqual(self.submit("Q1", "S1", [self.doc(h, "SEND", 1)]).status_code, 200)
        self.assertEqual(self.submit("Q2", "S1", [self.doc(h, "RECV", 1)]).status_code, 200)
        chk = self.client.post("/api/v1/checks", json={"root_batch_no": "Q1"}).json()["check_no"]
        idem = f"idem-orig-{self._uniq()}"
        first = self.client.post("/api/v1/entries/confirm",
                                 json={"check_no": chk, "idempotency_key": idem})
        self.assertEqual(first.status_code, 201, first.text)
        original = first.json()

        self.assertEqual(self.withdraw(original["entry_no"], [
            {"source_batch_no": "Q1", "target_batch_no": "Q1", "shift_no": "S1"},
            {"source_batch_no": "Q2", "target_batch_no": "Q2", "shift_no": "S1"},
        ]).status_code, 200)

        # 原确认请求（同 check_no + 同 idempotency_key）重传
        r = self.client.post("/api/v1/entries/confirm",
                             json={"check_no": chk, "idempotency_key": idem})
        self.assertEqual(r.status_code, 201, r.text)
        replay = r.json()
        self.assertTrue(replay["replayed"])
        self.assertTrue(replay["withdrawn"])
        self.assertEqual(replay["entry_id"], original["entry_id"])
        self.assertEqual(replay["entry_no"], original["entry_no"])
        self.assertTrue(replay["withdraw_no"].startswith("WD-"))
        # 原单据完整返回（从撤回归档）
        self.assertEqual({(d["handover_no"], d["direction"]) for d in replay["documents"]},
                         {(h, "SEND"), (h, "RECV")})
        self.assertEqual({d["source_batch"] for d in replay["documents"]}, {"Q1", "Q2"})

    def test_11_unrelated_group_query_and_check_remain_usable(self):
        # A 组入仓后撤回；B 组全程独立且已入仓；U 组在撤回 A 之前已建好核对单但未确认
        entry_a, _, ha = self.pair_group(prefix="A", batches=("A1", "A2"))
        entry_b, _, hb = self.pair_group(prefix="B", batches=("C1", "C2"))

        hu = "HU" + self._uniq()
        self.assertEqual(self.submit("U1", "S2", [self.doc(hu, "SEND", 7)]).status_code, 200)
        self.assertEqual(self.submit("U2", "S2", [self.doc(hu, "RECV", 7)]).status_code, 200)
        check_u = self.client.post("/api/v1/checks", json={"root_batch_no": "U1"})
        self.assertEqual(check_u.status_code, 201)
        check_u_no = check_u.json()["check_no"]
        self.assertTrue(check_u.json()["ok"])

        self.assertEqual(self.client.get(f"/api/v1/handovers/{hb}").status_code, 200)

        self.assertEqual(self.withdraw(entry_a["entry_no"], [
            {"source_batch_no": "A1", "target_batch_no": "A1", "shift_no": "S1"},
            {"source_batch_no": "A2", "target_batch_no": "A2", "shift_no": "S1"},
        ]).status_code, 200)

        # 撤回期间其他入仓组照常查询
        qb = self.client.get(f"/api/v1/handovers/{hb}")
        self.assertEqual(qb.status_code, 200)
        self.assertEqual({d["entry_no"] for d in qb.json()["documents"]}, {entry_b["entry_no"]})
        # A 已退出
        self.assertEqual(self.client.get(f"/api/v1/handovers/{ha}").status_code, 404)
        # 入仓列表各组状态正确
        entries = {e["entry_no"]: e for e in self.client.get("/api/v1/entries").json()["entries"]}
        self.assertTrue(entries[entry_a["entry_no"]]["withdrawn"])
        self.assertFalse(entries[entry_b["entry_no"]]["withdrawn"])

        # 无关核对单（撤回前创建、快照不含 A 组批次）仍可确认入仓
        r = self.client.post("/api/v1/entries/confirm",
                             json={"check_no": check_u_no, "idempotency_key": "key-U"})
        self.assertEqual(r.status_code, 201, r.text)
        self.assertEqual(self.client.get(f"/api/v1/handovers/{hu}").status_code, 200)
        # 该无关核对单未被标记失效
        chk_u = self.client.get(f"/api/v1/checks/{check_u_no}").json()
        self.assertFalse(chk_u["invalidated"])

    def test_12_alias_body_route_and_alternative_field_names(self):
        entry, _, h = self.pair_group(prefix="L")
        # POST /entries/withdraw，body 用数字 entry_id + 别名字段
        body = {
            "entry_id": entry["entry_id"],
            "source_batches": [
                {"source_batch": "B1", "target": "ALIAS-B1", "shift": "S7"},
                {"source": "B2", "to_batch_no": "ALIAS-B2", "shift_no": "S7"},
            ],
        }
        r = self.client.post("/api/v1/entries/withdraw", json=body)
        self.assertEqual(r.status_code, 200, r.text)
        w = r.json()
        self.assertEqual({b["batch_no"] for b in w["restored_batches"]}, {"ALIAS-B1", "ALIAS-B2"})
        self.assertTrue(all(b["shift_no"] == "S7" for b in w["restored_batches"]))
        self.assertEqual(self.client.get("/api/v1/staging/batches/ALIAS-B1").status_code, 200)
        self.assertEqual(self.client.get(f"/api/v1/handovers/{h}").status_code, 404)

        # 字典形式映射 + 内联 "目标:班次" 简写
        entry2, _, h2 = self.pair_group(prefix="M2", batches=("P1", "P2"))
        r = self.client.post(f"/api/v1/entries/{entry2['entry_no']}/withdraw", json={
            "batch_mapping": {
                "P1": {"target_batch_no": "DICT-P1", "shift_no": "S8"},
                "P2": "DICT-P2:S8",
            },
        })
        self.assertEqual(r.status_code, 200, r.text)
        w2 = r.json()
        self.assertEqual({b["batch_no"] for b in w2["restored_batches"]}, {"DICT-P1", "DICT-P2"})
        self.assertEqual(self.client.get(f"/api/v1/staging/batches/DICT-P2").json()["shift_no"], "S8")
        self.assertEqual(self.client.get(f"/api/v1/handovers/{h2}").status_code, 404)

    def test_13_withdraw_requires_mapping(self):
        entry, _, _ = self.pair_group(prefix="E")
        r = self.client.post(f"/api/v1/entries/{entry['entry_no']}/withdraw", json={})
        # 空映射由业务层统一信封拒绝（422）
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["error"]["code"], "WITHDRAW_MAPPING_REQUIRED")

        # body 入口缺少入仓标识
        r = self.client.post("/api/v1/entries/withdraw", json={"mappings": []})
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["error"]["code"], "ENTRY_REF_REQUIRED")

    def test_14_legacy_database_migration_allows_withdraw(self):
        """模拟旧版本（无 entry_no/withdrawn/withdrawals 列与表）的 SQLite 库。"""
        legacy = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        legacy.close()
        try:
            conn = sqlite3.connect(legacy.name)
            conn.executescript(
                """
                CREATE TABLE staging_batches (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    batch_no TEXT NOT NULL UNIQUE, shift_no TEXT NOT NULL,
                    version INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE staging_docs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    batch_id INTEGER NOT NULL REFERENCES staging_batches(id) ON DELETE CASCADE,
                    handover_no TEXT NOT NULL, direction TEXT NOT NULL,
                    piece_count INTEGER NOT NULL, updated_at TEXT NOT NULL,
                    UNIQUE (direction, handover_no));
                CREATE TABLE checks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    check_no TEXT NOT NULL UNIQUE, root_batch_no TEXT NOT NULL,
                    batch_versions TEXT NOT NULL, handover_nos TEXT NOT NULL,
                    discrepancies TEXT NOT NULL, ok INTEGER NOT NULL, created_at TEXT NOT NULL);
                CREATE TABLE entries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    check_no TEXT NOT NULL, root_batch_no TEXT NOT NULL,
                    replayed INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
                CREATE TABLE entry_docs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    entry_id INTEGER NOT NULL REFERENCES entries(id),
                    handover_no TEXT NOT NULL, direction TEXT NOT NULL,
                    piece_count INTEGER NOT NULL, source_batch TEXT NOT NULL,
                    UNIQUE (direction, handover_no));
                """
            )
            # 模拟旧版本“已确认入仓”后的库状态：暂存批/单已在入仓事务中清除，
            # 仅保留 checks / entries / entry_docs（以及历史数据文件本身）。
            conn.execute(
                "INSERT INTO checks(check_no,root_batch_no,batch_versions,handover_nos,discrepancies,ok,created_at) "
                "VALUES ('CHK-LEG','OLD1','{\"OLD1\": 1, \"OLD2\": 1}','[\"HLEG\"]','[]',1,'t')")
            conn.execute(
                "INSERT INTO entries(idempotency_key,check_no,root_batch_no,replayed,created_at) "
                "VALUES ('LEG-KEY','CHK-LEG','OLD1',0,'t')")
            conn.execute("INSERT INTO entry_docs(entry_id,handover_no,direction,piece_count,source_batch) "
                         "VALUES (1,'HLEG','SEND',11,'OLD1')")
            conn.execute("INSERT INTO entry_docs(entry_id,handover_no,direction,piece_count,source_batch) "
                         "VALUES (1,'HLEG','RECV',11,'OLD2')")
            conn.commit()
            conn.close()

            os.environ["DB_PATH"] = legacy.name
            from app.database import init_db
            from app.main import create_app
            init_db()  # 触发增量迁移与历史 entry_no 回填
            client = TestClient(create_app(), raise_server_exceptions=False)

            # 历史入仓号已回填为 ENT-000000000001（按主键）
            g = client.get("/api/v1/entries/1")
            self.assertEqual(g.status_code, 200, g.text)
            self.assertEqual(g.json()["entry_no"], "ENT-000000000001")
            q = client.get("/api/v1/handovers/HLEG")
            self.assertEqual(q.status_code, 200)

            r = client.post("/api/v1/entries/ENT-000000000001/withdraw", json={"mappings": [
                {"source_batch_no": "OLD1", "target_batch_no": "OLD1", "shift_no": "S-NEW"},
                {"source_batch_no": "OLD2", "target_batch_no": "OLD2", "shift_no": "S-NEW"},
            ]})
            self.assertEqual(r.status_code, 200, r.text)
            w = r.json()
            self.assertEqual({b["batch_no"] for b in w["restored_batches"]}, {"OLD1", "OLD2"})
            self.assertIn("CHK-LEG", w["invalidated_checks"])
            self.assertEqual(client.get("/api/v1/handovers/HLEG").status_code, 404)
            b = client.get("/api/v1/staging/batches/OLD1").json()
            self.assertEqual(b["shift_no"], "S-NEW")
            self.assertEqual(b["documents"][0]["piece_count"], 11)
            client.close()
        finally:
            os.environ["DB_PATH"] = self.tmp.name
            for suffix in ("", "-wal", "-shm"):
                p = legacy.name + suffix
                if os.path.exists(p):
                    os.unlink(p)


if __name__ == "__main__":
    unittest.main(verbosity=2)
