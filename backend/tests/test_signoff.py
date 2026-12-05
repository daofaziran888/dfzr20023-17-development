"""收购签认清单（码头签收凭据）链路测试。

覆盖任务场景的全部关键不变量：
- 按出塘批次 + 收购商导出可回填凭据，每行带导出行号/收购商/批次/委托重量/约定规格；
- 重复导出与下载副本不新增委托、不释放已装车重量；
- 清单与收购商绑定，其他买家不能持单签掉批次；
- 同一份纸单重复回填（中断重试）只产生一次签收，回查可见原表规格与首次签认时间；
- 改约只转移未实装部分，已装车重量锁定；改约后的 200kg 不能被两辆车各签一次；
- 改约与回填并发到达后，对账给出实际可确认重量、可用余量与剩余问题负责人；
- 回填同步合同签收台账并按导出行号核销销售合同份额。
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path

from fastapi.testclient import TestClient


class SignOffScenarioTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tempdir = tempfile.TemporaryDirectory()
        cls.db_path = str(Path(cls.tempdir.name) / "signoff.sqlite3")
        cls._original_env_db = os.environ.get("WORKBENCH_DB")
        os.environ["WORKBENCH_DB"] = cls.db_path

        from app.store import store
        from app.seed import SEED_ROWS

        cls._original_db_path = store.path
        # 若本进程已被其他测试模块以各自的临时库初始化过单例，这里把单例切到
        # 本测试类独占的新库并补齐种子，保证用例之间、与其他测试文件之间隔离。
        if Path(store.path).resolve() != Path(cls.db_path).resolve():
            store.path = Path(cls.db_path)
            with closing(store.connect()) as db, db:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS modules "
                    "(name TEXT PRIMARY KEY, records TEXT NOT NULL)"
                )
                db.executemany(
                    "INSERT OR IGNORE INTO modules VALUES (?,?)",
                    [
                        (name, json.dumps(rows, ensure_ascii=False))
                        for name, rows in SEED_ROWS.items()
                    ],
                )

        from app.main import app

        cls.app = app
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls) -> None:
        from app.store import store
        from app.seed import SEED_ROWS

        # 把全局单例恢复到一个可用的默认种子库，避免同进程后续测试模块
        # 继承到已随 TemporaryDirectory 删除的路径。
        default_path = Path("runtime/workbench.sqlite3")
        default_path.parent.mkdir(parents=True, exist_ok=True)
        store.path = default_path
        with closing(store.connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS modules "
                "(name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [
                    (name, json.dumps(rows, ensure_ascii=False))
                    for name, rows in SEED_ROWS.items()
                ],
            )
        if cls._original_env_db is None:
            os.environ.pop("WORKBENCH_DB", None)
        else:
            os.environ["WORKBENCH_DB"] = cls._original_env_db
        cls.tempdir.cleanup()

    # ------------------------------------------------------------------
    # 基础导出契约
    # ------------------------------------------------------------------

    def test_01_new_endpoints_and_generic_module(self) -> None:
        resp = self.client.get("/api/signoff/batches")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["ok"])

        resp = self.client.get("/api/sign_sheet")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("items", resp.json())

        resp = self.client.get("/api/sign_sheet/export")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/csv", resp.headers["content-type"])

    def test_02_export_csv_marks_each_row_with_buyer_batch_weight_spec(self) -> None:
        resp = self.client.get(
            "/api/signoff/export",
            params={
                "paper_no": "T-CSV", "batch": "T-CSV", "total_weight_kg": 1200,
                "buyer": "厦门水产集团", "weight": 1200,
                "约定规格": "520g/尾", "质量等级": "特级", "operator": "合同员小陈",
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/csv", resp.headers["content-type"])
        disposition = resp.headers["content-disposition"]
        self.assertIn("sign-sheet-T-CSV.csv", disposition)
        # 中文文件名以 RFC 5987 方式编码下发。
        self.assertIn("filename*=UTF-8''", disposition)
        text = resp.content.decode("utf-8-sig")
        header = text.splitlines()[0]
        for column in ("导出行号", "行代码", "收购商", "出塘批次", "约定规格",
                       "委托重量(kg)", "实装重量(kg)", "签认时间", "码头签收签字"):
            self.assertIn(column, header)
        row = text.splitlines()[1]
        for expected in ("1", "T-CSV-1", "厦门水产集团", "T-CSV", "520g/尾", "1200"):
            self.assertIn(expected, row)

        detail = self.client.get("/api/signoff/paper/T-CSV").json()
        self.assertTrue(detail["ok"])
        line = detail["sheet"]["明细"][0]
        self.assertEqual(line["行代码"], "T-CSV-1")
        self.assertEqual(line["收购商"], "厦门水产集团")
        self.assertEqual(line["出塘批次"], "T-CSV")
        self.assertEqual(line["委托重量kg"], 1200)
        self.assertEqual(line["约定规格"], "520g/尾")
        self.assertEqual(line["状态"], "待签认")

    def test_03_duplicate_export_and_download_copy_keep_single_allocation(self) -> None:
        params = {
            "paper_no": "T-COPY", "batch": "T-COPY", "total_weight_kg": 400,
            "buyer": "深圳海吉星", "weight": 400, "约定规格": "520g/尾",
        }
        first = self.client.get("/api/signoff/export", params=params)
        self.assertEqual(first.status_code, 200)
        # 重复导出（含 format=json 的重试）取回同一张凭据。
        again = self.client.get(
            "/api/signoff/export", params={**params, "format": "json"}
        ).json()
        self.assertTrue(again["ok"])
        self.assertTrue(again["reused"])

        sheets = self.client.get("/api/signoff/sheets", params={"paper_no": "T-COPY"}).json()
        self.assertEqual(sheets["total"], 1)
        sheet_id = sheets["items"][0]["id"]

        # 下载副本是纯读取，文件可下载且不改变台账/余量。
        copy_resp = self.client.get(f"/api/signoff/sheets/{sheet_id}/export")
        self.assertEqual(copy_resp.status_code, 200)
        self.assertIn("T-COPY-1", copy_resp.content.decode("utf-8-sig"))

        account = self.client.get("/api/signoff/reconcile", params={"batch": "T-COPY"}).json()
        self.assertEqual(account["委托重量kg"], 400)
        self.assertEqual(account["可用余量kg"], 0)
        self.assertEqual(account["实际可确认重量kg"], 0)

    def test_04_other_buyer_cannot_backfill_another_buyers_sheet(self) -> None:
        exported = self.client.post("/api/signoff/sheets", json={
            "paper_no": "T-BIND", "batch": "T-BIND", "total_weight_kg": 200,
            "buyer": "绑定买家甲", "weight": 200, "约定规格": "480g/尾",
        }).json()
        self.assertTrue(exported["ok"])

        bad = self.client.post("/api/signoff/backfill", json={
            "paper_no": "T-BIND", "buyer": "绑定买家乙",
            "lines": [{"line_no": 1, "actual_weight_kg": 200, "signer": "乙车司机"}],
        }).json()
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["code"], "BUYER_MISMATCH")
        self.assertIn("绑定买家甲", bad["message"])
        self.assertIn("不能持该清单签掉批次", bad["message"])

        ledger = self.client.get("/api/signoff/ledger", params={"paper_no": "T-BIND"}).json()
        self.assertEqual(ledger["total"], 0)
        sheet = self.client.get("/api/signoff/paper/T-BIND").json()["sheet"]
        self.assertEqual(sheet["明细"][0]["状态"], "待签认")

        # 绑定收购商本人回填成功。
        ok = self.client.post("/api/signoff/backfill", json={
            "paper_no": "T-BIND", "buyer": "绑定买家甲",
            "lines": [{"line_no": 1, "actual_weight_kg": 200, "signer": "甲码头签收人"}],
        }).json()
        self.assertTrue(ok["ok"], ok.get("message"))
        self.assertEqual(ok["created_signoffs"][0]["核销重量kg"], 200)

    # ------------------------------------------------------------------
    # H6 主场景：并发改约 + 回填、重试幂等、200kg 不重复签
    # ------------------------------------------------------------------

    def test_05_h6_concurrent_reassign_and_backfill_converge_once(self) -> None:
        # H6 1200kg 纸单已发出；批次总量 1200，约定规格 520g/尾。
        exported = self.client.post("/api/signoff/sheets", json={
            "paper_no": "H6", "batch": "H6", "total_weight_kg": 1200,
            "buyer": "厦门水产集团", "weight": 1200,
            "约定规格": "520g/尾", "质量等级": "特级", "operator": "合同员小陈",
        }).json()
        self.assertTrue(exported["ok"], exported.get("message"))
        self.assertEqual(exported["sheet"]["明细"][0]["行代码"], "H6-1")

        # 同一时刻到达：H6 行实装回填 1000kg（其余 200kg 正改约给另一车），
        # 以及把 200kg 改约给福州远洋渔业的另一车（闽渔-888）。
        outcomes: dict[str, dict] = {}

        def do_backfill() -> None:
            outcomes["backfill"] = self.client.post("/api/signoff/backfill", json={
                "paper_no": "H6", "operator": "码头登记员",
                "lines": [{
                    "line_no": 1, "actual_weight_kg": 1000, "signer": "码头老王",
                    "receipt_no": "HD-H6-01", "signed_at": "2026-12-05 10:05:00",
                }],
            }).json()

        def do_reassign() -> None:
            outcomes["reassign"] = self.client.post("/api/signoff/reassign", json={
                "paper_no": "H6", "line_no": 1, "amount_kg": 200,
                "target_buyer": "福州远洋渔业", "target_truck_no": "闽渔-888",
                "reason": "收购方核实品质后，200kg 改约另一车", "operator": "合同员小陈",
            }).json()

        t1 = threading.Thread(target=do_backfill)
        t2 = threading.Thread(target=do_reassign)
        t1.start(); t2.start(); t1.join(timeout=30); t2.join(timeout=30)

        self.assertTrue(outcomes["backfill"]["ok"], outcomes["backfill"].get("message"))
        self.assertTrue(outcomes["reassign"]["ok"], outcomes["reassign"].get("message"))

        target_code = outcomes["reassign"]["target_sheet"]["清单编号"]
        target_line_code = outcomes["reassign"]["target_line"]["行代码"]
        self.assertEqual(outcomes["reassign"]["target_line"]["委托重量kg"], 200)
        self.assertEqual(outcomes["reassign"]["source_line"]["委托重量kg"], 1000)
        self.assertEqual(outcomes["reassign"]["source_line"]["改约转出kg"], 200)
        self.assertEqual(outcomes["reassign"]["target_line"]["约定规格"], "520g/尾")

        # 合同员此刻对账：实际能确认 1000kg，剩余 200kg 待另一车签认，
        # 可用余量为 0，剩余问题有明确负责人。
        recon = self.client.get("/api/signoff/reconcile", params={"batch": "H6"}).json()
        self.assertEqual(recon["实际可确认重量kg"], 1000)
        self.assertEqual(recon["待签认重量kg"], 200)
        self.assertEqual(recon["可用余量kg"], 0)
        issues = recon["remaining_issues"]
        self.assertTrue(any(i["涉及重量kg"] == 200 and "福州远洋渔业" in str(i.get("负责人")) for i in issues),
                        issues)
        self.assertIn("福州远洋渔业", recon["问题负责人"])

        # 销售合同 SALE-20260901（厦门水产集团）凭 H6 凭据核销 1000kg。
        contract_a = self.client.get("/api/sale_contract/1").json()
        self.assertEqual(contract_a["收购商"], "厦门水产集团")
        self.assertEqual(contract_a["已签收重量kg"], 1000)
        self.assertEqual(contract_a["签收状态"], "部分签收")

        # 纸单登记响应中断后客户端重试同一回单：只核销一次，签认时间/规格不变。
        h6_before = self.client.get("/api/signoff/paper/H6").json()["sheet"]["明细"][0]
        retry = self.client.post("/api/signoff/backfill", json={
            "paper_no": "H6",
            "lines": [{"line_no": 1, "actual_weight_kg": 1000, "signer": "码头老王"}],
        }).json()
        self.assertTrue(retry["ok"])
        self.assertTrue(retry["duplicated"])
        self.assertEqual(retry["newly_written_off_kg"], 0)
        h6_after = self.client.get("/api/signoff/paper/H6").json()["sheet"]["明细"][0]
        self.assertEqual(h6_after["签认时间"], h6_before["签认时间"])
        self.assertEqual(h6_after["约定规格"], "520g/尾")
        self.assertEqual(h6_after["签认重量kg"], 1000)

        ledger_h6 = self.client.get("/api/signoff/ledger", params={"paper_no": "H6"}).json()
        h6_entries = [e for e in ledger_h6["items"] if e["幂等键"] == "H6::H6-1"]
        self.assertEqual(len(h6_entries), 1)
        self.assertEqual(h6_entries[0]["核销重量kg"], 1000)
        contract_a_after = self.client.get("/api/sale_contract/1").json()
        self.assertEqual(contract_a_after["已签收重量kg"], 1000)

        # 其他买家持 H6 清单试图签掉批次仍然被拒。
        cross = self.client.post("/api/signoff/backfill", json={
            "paper_no": "H6", "buyer": "福州远洋渔业",
            "lines": [{"line_no": 1, "actual_weight_kg": 1000}],
        }).json()
        self.assertFalse(cross["ok"])
        self.assertEqual(cross["code"], "BUYER_MISMATCH")

        # 另一车回单回填改约来的 200kg。
        target_backfill = self.client.post("/api/signoff/backfill", json={
            "paper_no": target_code,
            "lines": [{"line_no": 1, "actual_weight_kg": 200, "signer": "另一车老李",
                       "receipt_no": "HD-H6-02"}],
        }).json()
        self.assertTrue(target_backfill["ok"], target_backfill.get("message"))
        self.assertEqual(target_backfill["created_signoffs"][0]["行代码"], target_line_code)
        self.assertEqual(target_backfill["created_signoffs"][0]["合同编号"], "SALE-20260910")

        # 目标纸单重复回填同样只产生一次签收。
        target_retry = self.client.post("/api/signoff/backfill", json={
            "paper_no": target_code,
            "lines": [{"line_no": 1, "actual_weight_kg": 200, "signer": "另一车老李"}],
        }).json()
        self.assertTrue(target_retry["duplicated"])
        ledger_target = self.client.get(
            "/api/signoff/ledger", params={"paper_no": target_code}
        ).json()
        self.assertEqual(ledger_target["total"], 1)

        contract_b = self.client.get("/api/sale_contract/2").json()
        self.assertEqual(contract_b["收购商"], "福州远洋渔业")
        self.assertEqual(contract_b["已签收重量kg"], 200)

        # 终态对账：1200kg 全部恰好签认一次，无重复、无释放。
        final = self.client.get("/api/signoff/reconcile", params={"batch": "H6"}).json()
        self.assertEqual(final["实际可确认重量kg"], 1200)
        self.assertEqual(final["待签认重量kg"], 0)
        self.assertEqual(final["可用余量kg"], 0)
        batch_ledger = self.client.get("/api/signoff/ledger", params={"batch": "H6"}).json()
        total_written = sum(e["核销重量kg"] for e in batch_ledger["items"])
        self.assertEqual(total_written, 1200)
        keys = [e["幂等键"] for e in batch_ledger["items"]]
        self.assertEqual(len(keys), len(set(keys)))

    def test_06_loaded_weight_is_locked_when_reassign_arrives_later(self) -> None:
        self.client.post("/api/signoff/sheets", json={
            "paper_no": "T-LOCK", "batch": "T-LOCK", "total_weight_kg": 500,
            "buyer": "锁重买家", "weight": 500, "operator": "合同员小陈",
        })
        bf = self.client.post("/api/signoff/backfill", json={
            "paper_no": "T-LOCK",
            "lines": [{"line_no": 1, "actual_weight_kg": 500, "signer": "码头老王"}],
        }).json()
        self.assertTrue(bf["ok"])

        ra = self.client.post("/api/signoff/reassign", json={
            "paper_no": "T-LOCK", "line_no": 1, "amount_kg": 100,
            "target_buyer": "另一车买家",
        }).json()
        self.assertFalse(ra["ok"])
        self.assertEqual(ra["code"], "REASSIGN_LOCKED")
        self.assertEqual(ra["locked_kg"], 500)
        self.assertEqual(ra["transferable_kg"], 0)
        self.assertIn("不能回到可用余量", ra["message"])

        recon = self.client.get("/api/signoff/reconcile", params={"batch": "T-LOCK"}).json()
        self.assertEqual(recon["实际可确认重量kg"], 500)
        self.assertEqual(recon["可用余量kg"], 0)
        self.assertEqual(recon["委托重量kg"], 500)
        self.assertTrue(any("改约冲突" in str(i.get("类型")) and "合同办" in str(i.get("负责人"))
                            for i in recon["remaining_issues"]))

    def test_07_concurrent_identical_backfill_only_one_writeoff(self) -> None:
        self.client.post("/api/signoff/sheets", json={
            "paper_no": "T-DUP", "batch": "T-DUP", "total_weight_kg": 300,
            "buyer": "并发买家", "weight": 300,
        })
        payload = {
            "paper_no": "T-DUP",
            "lines": [{"line_no": 1, "actual_weight_kg": 300, "signer": "码头老周"}],
        }
        responses: list[dict] = []
        lock = threading.Lock()

        def hit() -> None:
            resp = self.client.post("/api/signoff/backfill", json=payload).json()
            with lock:
                responses.append(resp)

        threads = [threading.Thread(target=hit) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        self.assertEqual(len(responses), 8)
        self.assertTrue(all(r["ok"] for r in responses))
        created = [r for r in responses if r.get("created_signoffs")]
        self.assertEqual(len(created), 1)

        ledger = self.client.get("/api/signoff/ledger", params={"paper_no": "T-DUP"}).json()
        self.assertEqual(ledger["total"], 1)
        self.assertEqual(ledger["items"][0]["核销重量kg"], 300)

    def test_08_sale_contract_formal_signoff_by_export_line_code(self) -> None:
        self.client.post("/api/signoff/sheets", json={
            "paper_no": "T-CS", "batch": "T-CS", "total_weight_kg": 300,
            "buyer": "上海水产批发", "weight": 300,
        })
        bf = self.client.post("/api/signoff/backfill", json={
            "paper_no": "T-CS",
            "lines": [{"line_no": 1, "actual_weight_kg": 300, "signer": "码头签收人"}],
        }).json()
        self.assertTrue(bf["ok"])
        self.assertEqual(bf["created_signoffs"][0]["合同编号"], "SALE-20261101")

        sign = self.client.post("/api/sale_contract/3/sign-off", json={
            "line_codes": ["T-CS-1"], "operator": "合同员",
        }).json()
        self.assertTrue(sign["ok"], sign.get("message"))
        self.assertEqual(sign["contract"]["合同编号"], "SALE-20261101")
        self.assertEqual(sign["contract"]["已签收重量kg"], 300)

        # 重复办理正式签收仍然幂等。
        again = self.client.post("/api/sale_contract/3/sign-off", json={
            "line_codes": ["T-CS-1"],
        }).json()
        self.assertTrue(again["ok"])
        self.assertEqual(again["contract"]["已签收重量kg"], 300)

        missing = self.client.post("/api/sale_contract/3/sign-off", json={
            "line_codes": ["NO-SUCH-LINE"],
        }).json()
        self.assertFalse(missing["ok"])

    def test_09_ledger_and_batches_queryable(self) -> None:
        resp = self.client.get("/api/signoff/ledger")
        self.assertEqual(resp.status_code, 200)
        self.assertIsInstance(resp.json()["items"], list)

        batches = self.client.get("/api/signoff/batches").json()["batches"]
        h6 = next((b for b in batches if b["batch_label"] == "H6"), None)
        self.assertIsNotNone(h6)
        self.assertEqual(h6["confirmed_kg"], 1200)
        self.assertEqual(h6["sheet_count"], 2)  # H6 原单 + H6-R1 改约单

    def test_10_export_linked_to_harvest_snapshots_original_spec(self) -> None:
        created = self.client.post("/api/harvest", json={"values": {
            "收获日期": "2026-12-05", "养殖区": "AQUA-001",
            "出塘规格": "600g/尾", "总重量": "2000kg",
            "收购商": "联动买家", "质量等级": "一级", "操作员": "陈海生",
        }}).json()
        self.assertTrue(created["ok"], created.get("message"))
        harvest_id = created["entry"]["id"]

        exported = self.client.post(f"/api/harvest/{harvest_id}/sign-sheet", json={
            "paper_no": "T-H4", "weight": 150,
        }).json()
        self.assertTrue(exported["ok"], exported.get("message"))
        sheet = exported["sheet"]
        self.assertEqual(sheet["收获批次id"], harvest_id)
        self.assertEqual(sheet["约定规格"], "600g/尾")
        self.assertEqual(sheet["批次总重量kg"], 2000)
        # 未显式指定收购商时沿用收获批次登记的收购商。
        self.assertEqual(sheet["收购商"], "联动买家")

        recon = self.client.get(f"/api/harvest/{harvest_id}/reconcile").json()
        self.assertEqual(recon["total_kg"], 2000)
        self.assertEqual(recon["委托重量kg"], 150)
        self.assertEqual(recon["可用余量kg"], 1850)

    def test_11_validation_errors(self) -> None:
        no_buyer = self.client.post("/api/signoff/export", json={"batch": "X"}).json()
        self.assertFalse(no_buyer["ok"])
        self.assertIn("收购商", no_buyer["message"])

        bad_weight = self.client.post("/api/signoff/sheets", json={
            "paper_no": "T-BAD", "batch": "T-BAD", "buyer": "买家", "weight": 0,
        }).json()
        self.assertFalse(bad_weight["ok"])

        no_batch = self.client.get("/api/signoff/export", params={"buyer": "买家"}).json()
        self.assertFalse(no_batch["ok"])
        self.assertIn("批次", no_batch["message"])

        missing_paper = self.client.post("/api/signoff/backfill", json={
            "paper_no": "NOT-EXIST", "lines": [{"line_no": 1, "actual_weight_kg": 1}],
        }).json()
        self.assertFalse(missing_paper["ok"])

        bad_reassign = self.client.post("/api/signoff/reassign", json={
            "paper_no": "H6", "amount_kg": 10,
        }).json()
        self.assertFalse(bad_reassign["ok"])
        self.assertIn("target_buyer", bad_reassign["message"])

    def test_12_contract_action_entry_writeoff(self) -> None:
        # 新建一份专属销售合同，验证统一动作入口“码头签收核销”也能按台账核销。
        created = self.client.post("/api/sale_contract", json={"values": {
            "合同编号": "SALE-TEST-ACT", "收购商": "动作核销买家", "品种": "大黄鱼",
            "数量": 1000, "单价": "70元/kg", "签订日期": "2026-12-05",
            "交付期限": "2026-12-20",
        }}).json()
        self.assertTrue(created["ok"], created.get("message"))
        contract_id = created["entry"]["id"]

        self.client.post("/api/signoff/sheets", json={
            "paper_no": "T-ACT", "batch": "T-ACT", "total_weight_kg": 150,
            "buyer": "动作核销买家", "contract_no": "SALE-TEST-ACT",
            "weight": 150, "约定规格": "500g/尾",
        })
        bf = self.client.post("/api/signoff/backfill", json={
            "paper_no": "T-ACT",
            "lines": [{"line_no": 1, "actual_weight_kg": 150, "signer": "码头签收人"}],
        }).json()
        self.assertTrue(bf["ok"], bf.get("message"))

        action = self.client.post(
            f"/api/sale_contract/{contract_id}/actions",
            json={"action": "码头签收核销"},
        ).json()
        self.assertTrue(action["ok"], action.get("message"))
        self.assertEqual(action["entry"]["合同编号"], "SALE-TEST-ACT")
        self.assertEqual(action["entry"]["已签收重量kg"], 150)
        self.assertIn("T-ACT-1", action["entry"]["签收导出行"])

        # 没有台账记录的合同触发该动作时返回业务失败而不是 500。
        other = self.client.post("/api/sale_contract", json={"values": {
            "合同编号": "SALE-TEST-EMPTY", "收购商": "无台账买家", "品种": "鲈鱼", "数量": 100,
        }}).json()
        empty_action = self.client.post(
            f"/api/sale_contract/{other['entry']['id']}/actions",
            json={"action": "码头签收核销"},
        ).json()
        self.assertFalse(empty_action["ok"])


if __name__ == "__main__":
    unittest.main()
