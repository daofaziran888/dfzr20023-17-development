"""收购签认清单（码头签收凭据）领域服务。

业务链路（对应“收获批次缺少现场签收依据”的补建）：

1. ``issue_sheet`` —— 按出塘批次 + 收购商导出收购签认清单，持久化为可回填的
   码头签收凭据（纸单）。每条明细带稳定的“导出行号/行代码”，并快照原表约定规格。
   同一纸单编号/幂等键重复导出只取回原凭据，下载副本不会新增委托或释放重量。
2. ``backfill`` —— 回办公室上传码头回单，按（纸单编号, 导出行号）幂等登记实装
   重量，只核销一次；同步写合同签收台账并核销销售合同已签份额。
3. ``reassign`` —— 合同办改约：把某行“尚未实装确认”的重量切片转到另一车/另一
   收购商的新凭据。已实际装车的重量锁定，不能回到可用余量；转出后原行委托调减，
   同一批重量不会被两辆车各签一次。
4. ``reconcile`` / ``batch_accounts`` —— 改约与回填同时到达后，合同员可查到
   实际能确认的重量、可用余量、剩余问题及其负责人。

所有写操作在单个 ``BEGIN IMMEDIATE`` 事务内完成跨模块（签认清单 / 台账 /
问题单 / 收获批次 / 销售合同）原子更新，进程内再以可重入锁串行化。
"""
from __future__ import annotations

import re
import threading
from datetime import datetime
from typing import Any

from app.services.base import BaseModuleService
from app.store import Store, store

SHEET_MODULE = "sign_sheet"
LEDGER_MODULE = "contract_signoff"
ISSUE_MODULE = "signoff_issue"
CONTRACT_MODULE = "sale_contract"
HARVEST_MODULE = "harvest"

LINE_PENDING = "待签认"
LINE_SIGNED = "已签认"
LINE_TRANSFERRED = "已改约转出"

SHEET_ISSUED = "已发出"
SHEET_PARTIAL = "部分签认"
SHEET_SIGNED = "已签认"
SHEET_VOID = "已作废"

ISSUE_OPEN = "待处理"
ISSUE_RESOLVED = "已解决"

_EPS = 1e-6


def parse_kg(value: Any) -> float | None:
    """把 ``1200kg`` / ``1,200`` / 1200 等重量表达解析为 kg 数值。"""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).replace(",", "").replace("，", "")
    match = re.search(r"[-+]?\d+(?:\.\d+)?", text)
    return float(match.group()) if match else None


def kg_value(value: float | None) -> int | float | None:
    """整数值在记录里存 int，便于与测试中的 1200 直接相等比较。"""
    if value is None:
        return None
    if abs(value - round(value)) < _EPS:
        return int(round(value))
    return round(value, 3)


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def today_code() -> str:
    return datetime.now().strftime("%Y%m%d")


def pick(data: Any, *names: str) -> Any:
    """按多个可能的字段名取入参，兼容中英文/业务别名。"""
    if not isinstance(data, dict):
        return None
    for name in names:
        if name in data and data[name] not in (None, ""):
            return data[name]
    for name in names:
        for key, value in data.items():
            if str(key).strip() == name and value not in (None, ""):
                return value
    return None


def _norm_buyer(value: Any) -> str:
    return str(value).strip() if value is not None else ""


class SignOffService(BaseModuleService):
    MODULE = SHEET_MODULE
    ENTITY = "收购签认清单"
    OPERATION_TERM = "导出签认清单"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "清单编号", "纸单编号", "出塘批次", "收购商",
        "委托重量kg", "已签认重量kg", "状态", "导出时间",
    ]
    REQUIRED_FIELDS = ["收购商"]
    STATUS_ORDER = [SHEET_ISSUED, SHEET_PARTIAL, SHEET_SIGNED, SHEET_VOID]
    ACTION_RULES = {}
    NEGATIVE_ACTIONS = []

    def __init__(self) -> None:
        super().__init__()
        # 同一进程内的改约/回填串行化；跨进程由 SQLite BEGIN IMMEDIATE 兜底。
        self._lock = threading.RLock()

    # ------------------------------------------------------------------
    # 读取
    # ------------------------------------------------------------------
    def list_sheets(
        self,
        *,
        buyer: str | None = None,
        batch: str | None = None,
        paper_no: str | None = None,
        status: str | None = None,
        keyword: str | None = None,
    ) -> list[dict[str, Any]]:
        rows = list(store.rows(SHEET_MODULE))
        if buyer:
            rows = [r for r in rows if buyer.casefold() in str(r.get("收购商", "")).casefold()]
        if batch:
            rows = [
                r for r in rows
                if batch.casefold() in str(r.get("出塘批次", "")).casefold()
                or batch.casefold() in str(r.get("批次键", "")).casefold()
            ]
        if paper_no:
            rows = [
                r for r in rows
                if str(r.get("纸单编号", "")) == paper_no
                or str(r.get("清单编号", "")) == paper_no
            ]
        if status:
            rows = [r for r in rows if r.get("状态") == status]
        if keyword:
            kw = keyword.casefold()
            rows = [
                r for r in rows
                if kw in str(r.get("清单编号", "")).casefold()
                or kw in str(r.get("纸单编号", "")).casefold()
                or kw in str(r.get("收购商", "")).casefold()
                or kw in str(r.get("出塘批次", "")).casefold()
            ]
        return rows

    def get_sheet(self, sheet_ref: Any) -> dict[str, Any] | None:
        sheets = store.rows(SHEET_MODULE)
        return self._find_sheet(sheets, sheet_ref)

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        """通用资源入口 ``POST /api/sign_sheet`` 也走签发领域逻辑。"""
        sheet, error, _reused = self.issue_sheet(values)
        if error is not None or sheet is None:
            return None, [error or "签认清单生成失败"]
        return sheet, []

    def list_ledger(
        self,
        *,
        contract_no: str | None = None,
        buyer: str | None = None,
        batch: str | None = None,
        paper_no: str | None = None,
    ) -> list[dict[str, Any]]:
        rows = list(store.rows(LEDGER_MODULE))
        if contract_no:
            rows = [r for r in rows if str(r.get("合同编号", "")) == contract_no]
        if buyer:
            rows = [r for r in rows if buyer.casefold() in str(r.get("收购商", "")).casefold()]
        if batch:
            rows = [r for r in rows if batch.casefold() in str(r.get("出塘批次", "")).casefold()]
        if paper_no:
            rows = [r for r in rows if str(r.get("纸单编号", "")) == paper_no]
        return rows

    def batch_accounts(self) -> list[dict[str, Any]]:
        sheets = list(store.rows(SHEET_MODULE))
        ledger = list(store.rows(LEDGER_MODULE))
        keys: dict[str, dict[str, Any]] = {}
        for sheet in sheets:
            key = sheet.get("批次键") or f"batch:{sheet.get('出塘批次')}"
            account = keys.setdefault(key, self._empty_account(key, sheet.get("出塘批次", key)))
            account["sheets"].append(sheet)
            total = parse_kg(sheet.get("批次总重量kg"))
            if total is not None:
                account["total_kg"] = total
            if sheet.get("收获批次id") is not None:
                account["harvest_id"] = sheet.get("收获批次id")
        for entry in ledger:
            key = entry.get("批次键") or f"batch:{entry.get('出塘批次')}"
            account = keys.setdefault(key, self._empty_account(key, entry.get("出塘批次", key)))
            account["ledger"].append(entry)
        accounts = []
        for account in keys.values():
            accounts.append(self._summarize_account(account))
        accounts.sort(key=lambda a: str(a.get("batch_key")))
        return accounts

    def reconcile(self, data: dict[str, Any] | None = None) -> dict[str, Any]:
        data = data or {}
        sheets = list(store.rows(SHEET_MODULE))
        ledger = list(store.rows(LEDGER_MODULE))
        issues = list(store.rows(ISSUE_MODULE))

        key, label = self._resolve_batch_key(data, sheets)
        if key is None:
            return {"ok": True, "batches": self.batch_accounts()}

        account = self._empty_account(key, label)
        account["sheets"] = [s for s in sheets if (s.get("批次键") or f"batch:{s.get('出塘批次')}") == key]
        account["ledger"] = [
            e for e in ledger
            if (e.get("批次键") or f"batch:{e.get('出塘批次')}") == key
        ]
        for sheet in account["sheets"]:
            total = parse_kg(sheet.get("批次总重量kg"))
            if total is not None:
                account["total_kg"] = total
        summary = self._summarize_account(account)

        open_tickets = [
            i for i in issues
            if (i.get("批次键") or f"batch:{i.get('出塘批次')}") == key
            and i.get("状态") == ISSUE_OPEN
        ]
        remaining = self._derive_issues(summary, open_tickets)
        summary["remaining_issues"] = remaining
        summary["剩余问题"] = remaining
        summary["issues"] = remaining
        summary["remaining"] = remaining
        summary["实际可确认重量kg"] = summary["confirmed_kg"]
        summary["confirmed_weight_kg"] = summary["confirmed_kg"]
        summary["actual_confirmed_kg"] = summary["confirmed_kg"]
        summary["可用余量kg"] = summary["available_kg"]
        summary["available"] = summary["available_kg"]
        summary["待签认重量kg"] = summary["pending_kg"]
        summary["pending_weight_kg"] = summary["pending_kg"]
        summary["问题负责人"] = self._primary_owner(remaining)
        summary["owner"] = summary["问题负责人"]
        summary["responsible"] = summary["问题负责人"]
        coordinators = [
            str(s.get("操作员")) for s in account["sheets"] if s.get("操作员")
        ]
        coordinator = coordinators[-1] if coordinators else "合同办"
        summary["合同员"] = coordinator
        summary["coordinator"] = coordinator
        summary["合同跟进人"] = coordinator
        summary["ok"] = True
        summary["message"] = self._reconcile_message(summary, remaining)
        return summary

    # ------------------------------------------------------------------
    # 导出 / 签发
    # ------------------------------------------------------------------
    def issue_sheet(self, data: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None, bool]:
        """生成（或幂等取回）一张收购签认清单。

        返回 ``(sheet, error, reused)``；``reused=True`` 表示命中同纸单的重复导出。
        """
        with self._lock:
            with store.transaction() as db:
                return self._issue_locked(db, data)

    def _issue_locked(
        self, db: Any, data: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str | None, bool]:
        sheets = Store.read(db, SHEET_MODULE)
        ledger = Store.read(db, LEDGER_MODULE)
        contracts = Store.read(db, CONTRACT_MODULE)
        harvest_rows = Store.read(db, HARVEST_MODULE)
        issue_rows = Store.read(db, ISSUE_MODULE)

        harvest, harvest_id = self._resolve_harvest(data, harvest_rows)
        batch_no = pick(data, "batch_no", "batch", "批次", "批次编号", "出塘批次", "批次号")
        if harvest is not None:
            harvest_id = harvest.get("id")
            label = str(batch_no or f"收获批次#{harvest_id}")
            key = f"harvest-{harvest_id}" + (f":{batch_no}" if batch_no else "")
            spec_default = harvest.get("出塘规格")
            grade_default = harvest.get("质量等级")
            operator_default = harvest.get("操作员") or "合同办"
            total_default = parse_kg(harvest.get("总重量"))
            harvest_buyer = _norm_buyer(harvest.get("收购商"))
        else:
            if not batch_no:
                return None, "缺少出塘批次：请提供 harvest_id（收获批次id）或批次编号（如 H6）", False
            label = str(batch_no)
            key = f"batch:{label}"
            spec_default = None
            grade_default = None
            operator_default = "合同办"
            total_default = parse_kg(pick(data, "total_weight_kg", "total_weight", "批次总重量", "总重量"))
            harvest_buyer = ""

        # 收购商是清单的绑定方：显式入参优先；链接收获批次时可沿用批次登记的收购商。
        buyer = _norm_buyer(pick(data, "收购商", "buyer", "收购方", "买家")) or harvest_buyer
        if not buyer:
            return None, "缺少收购商：按收购商和批次生成签认清单必须标明收购商", False

        spec = pick(data, "约定规格", "agreed_spec", "出塘规格", "规格") or spec_default or ""
        grade = pick(data, "质量等级", "quality_grade", "等级") or grade_default or ""
        operator = str(pick(data, "操作员", "operator", "合同员", "经办人", "负责人") or operator_default)
        quality_owner = pick(data, "quality_owner", "核实人", "品质核实人", "质量核实人")
        truck_no = pick(data, "truck_no", "车牌", "车牌号", "车号", "车辆")
        contract_no = pick(data, "合同编号", "contract_no", "contract")
        if not contract_no:
            contract = self._match_contract(contracts, buyer)
            if contract:
                contract_no = contract.get("合同编号")

        paper_ref = pick(data, "paper_no", "sheet_no", "code", "清单编号", "纸单编号", "凭据编号", "单号")
        idem_key = pick(data, "idempotency_key", "幂等键", "export_key", "请求幂等号")
        ref = paper_ref or idem_key
        if ref is not None:
            existing = self._find_sheet(sheets, ref)
            if existing is not None:
                # 重复导出/下载副本：原样取回，不新建委托、不释放任何重量。
                return existing, None, True

        # 组装明细行（支持一次导出多行；单行入参最常见）。
        raw_lines = data.get("lines")
        line_inputs: list[dict[str, Any]]
        if isinstance(raw_lines, list) and raw_lines:
            line_inputs = [ln if isinstance(ln, dict) else {"重量": ln} for ln in raw_lines]
        else:
            weight = parse_kg(pick(
                data, "weight_kg", "weight", "委托重量", "委托重量kg",
                "entrust_weight_kg", "amount", "本次委托重量", "重量",
            ))
            if weight is None and total_default is not None:
                weight = total_default
            if weight is None:
                return None, "缺少这次委托重量（kg）：请提供 weight/委托重量", False
            line_inputs = [{"weight": weight}]

        normalized_lines: list[dict[str, Any]] = []
        for idx, ln in enumerate(line_inputs, start=1):
            w = parse_kg(pick(
                ln, "weight_kg", "weight", "委托重量kg", "委托重量",
                "entrust_weight_kg", "amount", "本次委托重量", "重量",
            ))
            if w is None or w <= 0:
                return None, f"第 {idx} 行委托重量必须为大于0的kg数值", False
            line_buyer = _norm_buyer(pick(ln, "收购商", "buyer")) or buyer
            normalized_lines.append({
                "行号": idx,
                "收购商": line_buyer,
                "约定规格": pick(ln, "约定规格", "agreed_spec", "出塘规格", "规格") or spec or "",
                "质量等级": pick(ln, "质量等级", "quality_grade", "等级") or grade or "",
                "委托重量kg": w,
                "合同编号": pick(ln, "合同编号", "contract_no") or contract_no,
                "车牌号": pick(ln, "truck_no", "车牌", "车号") or truck_no,
                "品质核实人": pick(ln, "quality_owner", "核实人", "品质核实人") or quality_owner,
                "备注": pick(ln, "备注", "remark") or "",
            })

        new_total = sum(float(ln["委托重量kg"]) for ln in normalized_lines)
        used = self._batch_entrusted(sheets, key)
        batch_total = total_default
        if batch_total is not None and used + new_total > float(batch_total) + _EPS:
            available = max(float(batch_total) - used, 0.0)
            return None, (
                f"批次 {label} 可用余量不足：批次总重量 {kg_value(batch_total)}kg，"
                f"已委托 {kg_value(used)}kg，本次申请 {kg_value(new_total)}kg，"
                f"剩余可用 {kg_value(available)}kg"
            ), False

        sheet_id = max((int(r.get("id", 0)) for r in sheets), default=0) + 1
        code = str(paper_ref).strip() if paper_ref else f"QS-{today_code()}-{sheet_id:04d}"
        if self._find_sheet(sheets, code) is not None:
            code = f"{code}-{sheet_id:04d}"
        ts = now_text()
        sheet: dict[str, Any] = {
            "id": sheet_id,
            "清单编号": code,
            "纸单编号": str(paper_ref).strip() if paper_ref else code,
            "幂等键": str(idem_key) if idem_key else None,
            "批次键": key,
            "出塘批次": label,
            "收获批次id": harvest_id,
            "批次总重量kg": kg_value(batch_total) if batch_total is not None else None,
            "收购商": buyer,
            "合同编号": contract_no,
            "约定规格": spec,
            "质量等级": grade,
            "操作员": operator,
            "车牌号": truck_no,
            "状态": SHEET_ISSUED,
            "导出时间": ts,
            "创建时间": ts,
            "更新时间": ts,
            "pending": True,
            "abnormal": False,
            "明细": [],
            "事件": [],
        }
        for ln in normalized_lines:
            line_no = int(ln["行号"])
            line_code = f"{code}-{line_no}" if paper_ref or not paper_ref else f"L{line_no}"
            line = {
                "行号": line_no,
                "行代码": line_code,
                "批次键": key,
                "出塘批次": label,
                "收获批次id": harvest_id,
                "收购商": ln["收购商"],
                "合同编号": ln["合同编号"],
                "约定规格": ln["约定规格"],
                "质量等级": ln["质量等级"],
                "委托重量kg": kg_value(float(ln["委托重量kg"])),
                "原始委托重量kg": kg_value(float(ln["委托重量kg"])),
                "改约转出kg": 0,
                "改约转入kg": 0,
                "状态": LINE_PENDING,
                "实装重量kg": None,
                "签认重量kg": None,
                "签收人": None,
                "签认时间": None,
                "回单编号": None,
                "回填次数": 0,
                "改约来源行": None,
                "车牌号": ln["车牌号"],
                "品质结果": None,
                "品质核实人": ln["品质核实人"],
                "备注": ln["备注"],
                "事件": [],
            }
            line["事件"].append({
                "时间": ts, "类型": "导出签发",
                "说明": f"按收购商「{buyer}」与批次「{label}」导出，委托重量 {line['委托重量kg']}kg，约定规格 {spec or '—'}",
                "操作人": operator,
            })
            sheet["明细"].append(line)

        sheet["事件"].append({
            "时间": ts, "类型": "导出签认清单",
            "说明": f"生成码头签收凭据 {code}，共 {len(sheet['明细'])} 行，委托合计 {kg_value(new_total)}kg",
            "操作人": operator,
        })
        self._refresh_sheet_totals(sheet)
        sheets.append(sheet)
        Store.write(db, SHEET_MODULE, sheets)

        # 为每行建立“剩余问题/待办”单：纸单已发出，收购方核实品质后码头签认。
        issue_id = max((int(r.get("id", 0)) for r in issue_rows), default=0)
        for line in sheet["明细"]:
            issue_id += 1
            owner_name = line.get("品质核实人") or line["收购商"]
            issue_rows.append({
                "id": issue_id,
                "编号": f"ISSUE-{issue_id:04d}",
                "批次键": key,
                "出塘批次": label,
                "关联清单": code,
                "关联纸单": sheet["纸单编号"],
                "关联行代码": line["行代码"],
                "类型": "品质核实与码头签认",
                "重量kg": line["委托重量kg"],
                "描述": f"纸单 {sheet['纸单编号']}（导出行 {line['行代码']}）已发出，"
                        f"委托 {line['委托重量kg']}kg，约定规格 {line.get('约定规格') or '—'}；"
                        f"收购方正在核实品质，待码头签认并回填回单。",
                "负责人": f"{owner_name}（收购方品质核实）",
                "负责人角色": "收购方",
                "责任人": owner_name,
                "合同跟进人": operator,
                "状态": ISSUE_OPEN,
                "创建时间": ts,
                "解决时间": None,
                "依据": {"清单编号": code, "行代码": line["行代码"], "委托重量kg": line["委托重量kg"]},
                "pending": True,
                "abnormal": False,
            })
        Store.write(db, ISSUE_MODULE, issue_rows)
        return sheet, None, False

    # ------------------------------------------------------------------
    # 回填（上传回单）—— 幂等签收 + 台账同步 + 合同核销
    # ------------------------------------------------------------------
    def backfill(self, data: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            with store.transaction() as db:
                return self._backfill_locked(db, data)

    def _backfill_locked(self, db: Any, data: dict[str, Any]) -> dict[str, Any]:
        sheets = Store.read(db, SHEET_MODULE)
        ledger = Store.read(db, LEDGER_MODULE)
        issues = Store.read(db, ISSUE_MODULE)
        contracts = Store.read(db, CONTRACT_MODULE)

        sheet = self._resolve_sheet(data, sheets)
        if sheet is None:
            ref = pick(data, "paper_no", "sheet_no", "sheet_code", "清单编号", "纸单编号", "凭据编号") or pick(data, "sheet_id", "id")
            return {"ok": False, "message": f"未找到纸单/收购签认清单：{ref}，请先按批次导出签认清单"}

        buyer = _norm_buyer(pick(data, "buyer", "收购商", "收购方"))
        if buyer and buyer != _norm_buyer(sheet.get("收购商")):
            return {
                "ok": False,
                "code": "BUYER_MISMATCH",
                "message": (
                    f"清单 {sheet.get('清单编号')} 按收购商「{sheet.get('收购商')}」生成并绑定，"
                    f"「{buyer}」不能持该清单签掉批次「{sheet.get('出塘批次')}」；"
                    f"请由绑定收购商回填，或为该收购商另行导出清单。"
                ),
                "sheet": sheet,
            }

        raw_lines = data.get("lines") if isinstance(data.get("lines"), list) else None
        if raw_lines is None:
            # 兼容 items / rows / receipt_lines / 明细 等回单行集合命名。
            for collection_key in ("items", "rows", "receipt_lines", "明细", "回单行"):
                candidate = data.get(collection_key)
                if isinstance(candidate, list) and candidate:
                    raw_lines = candidate
                    break
        if raw_lines is None and any(
            pick(data, k) is not None
            for k in ("actual_weight_kg", "actual_weight", "实装重量", "实装重量kg",
                      "签收重量", "签认重量", "weight", "重量")
        ):
            raw_lines = [data]
        if not raw_lines:
            return {"ok": False, "message": "回单缺少导出行实装重量：请提供 lines（按导出行号）或单行实装重量"}

        operator = str(pick(data, "operator", "登记人", "合同员", "经办人") or sheet.get("操作员") or "合同办")
        receipt_default = pick(data, "receipt_no", "回单编号", "回单号")
        returned_signoffs: list[dict[str, Any]] = []
        created_signoffs: list[dict[str, Any]] = []
        duplicate_codes: list[str] = []
        newly_written = 0.0
        first_sign_time: str | None = None

        for raw in raw_lines:
            ln = raw if isinstance(raw, dict) else {"实装重量": raw}
            line = self._find_line(sheet, ln)
            if line is None:
                ref = pick(ln, "line_no", "行号", "导出行号", "line_code", "行代码")
                return {"ok": False, "message": f"清单 {sheet.get('清单编号')} 上找不到导出行：{ref}"}

            key = f"{sheet.get('纸单编号')}::{line.get('行代码')}"
            existing_entry = next((e for e in ledger if e.get("幂等键") == key), None)
            if line.get("状态") == LINE_SIGNED or existing_entry is not None:
                # 中断重试：同一份纸单/同一导出行只核销一次，保留首次签认时间与规格。
                duplicate_codes.append(str(line.get("行代码")))
                line["回填次数"] = int(line.get("回填次数") or 0) + 1
                line["事件"].append({
                    "时间": now_text(), "类型": "重复回填幂等忽略",
                    "说明": f"收到重复回单（回单 {pick(ln, 'receipt_no', '回单编号') or line.get('回单编号') or '—'}），"
                            f"该行已于 {line.get('签认时间')} 签收 {line.get('签认重量kg')}kg，本次不重复核销",
                    "操作人": operator,
                })
                if existing_entry:
                    returned_signoffs.append(existing_entry)
                if first_sign_time is None:
                    first_sign_time = line.get("签认时间")
                continue

            actual = parse_kg(pick(
                ln, "actual_weight_kg", "actual_weight", "actual", "loaded_weight_kg",
                "loaded_weight", "signed_weight_kg", "signed_weight",
                "实装重量", "实装重量kg", "签收重量", "签认重量", "签认重量kg",
                "weight_kg", "weight", "重量",
            ))
            if actual is None or actual <= 0:
                return {"ok": False, "message": f"导出行 {line.get('行代码')} 的实装重量必须为大于0的kg数值"}
            entrust = float(line.get("委托重量kg") or 0)
            if actual > entrust + _EPS:
                return {
                    "ok": False,
                    "code": "WEIGHT_EXCEEDS_ENTRUST",
                    "message": (
                        f"导出行 {line.get('行代码')} 本次实装 {kg_value(actual)}kg 超过当前委托 "
                        f"{kg_value(entrust)}kg"
                        + (f"（其中 {line.get('改约转出kg')}kg 已改约转出到另一车）" if float(line.get("改约转出kg") or 0) > 0 else "")
                        + "；请按码头分车实际回单填报，已改约份额由接收车辆的凭据签认。"
                    ),
                }

            sign_time = str(pick(ln, "signed_at", "签认时间", "签收时间") or now_text())
            signer = pick(ln, "signer", "签收人", "签字人", "码头签收人") or pick(data, "signer", "签收人") or "码头签收人"
            receipt_no = pick(ln, "receipt_no", "回单编号", "回单号") or receipt_default or sheet.get("纸单编号")
            quality = pick(ln, "quality_result", "品质结果", "质检结果")

            line["状态"] = LINE_SIGNED
            line["实装重量kg"] = kg_value(actual)
            line["签认重量kg"] = kg_value(actual)
            line["签收人"] = str(signer)
            line["签认时间"] = sign_time
            line["回单编号"] = str(receipt_no)
            line["回填次数"] = int(line.get("回填次数") or 0) + 1
            if quality is not None:
                line["品质结果"] = str(quality)
            line["事件"].append({
                "时间": sign_time, "类型": "纸单回填签收",
                "说明": f"回单 {receipt_no} 登记实装 {kg_value(actual)}kg，签收人 {signer}；"
                        f"约定规格 {line.get('约定规格') or '—'} 以导出原表为准",
                "操作人": operator,
            })

            contract_no = line.get("合同编号") or sheet.get("合同编号") or pick(data, "合同编号", "contract_no")
            contract = next((c for c in contracts if str(c.get("合同编号")) == str(contract_no)), None) if contract_no else None
            if contract is None:
                contract = self._match_contract(contracts, line.get("收购商", sheet.get("收购商")))
                if contract:
                    contract_no = contract.get("合同编号")
                    line["合同编号"] = contract_no
                    sheet["合同编号"] = contract_no

            entry_id = max((int(e.get("id", 0)) for e in ledger), default=0) + 1
            entry = {
                "id": entry_id,
                "台账编号": f"TZ-{entry_id:05d}",
                "幂等键": key,
                "合同编号": contract_no,
                "收购商": line.get("收购商"),
                "出塘批次": line.get("出塘批次"),
                "批次键": line.get("批次键"),
                "收获批次id": line.get("收获批次id"),
                "导出行号": line.get("行代码"),
                "行号": line.get("行号"),
                "行代码": line.get("行代码"),
                "清单编号": sheet.get("清单编号"),
                "纸单编号": sheet.get("纸单编号"),
                "约定规格": line.get("约定规格"),
                "质量等级": line.get("质量等级"),
                "委托重量kg": line.get("委托重量kg"),
                "实装重量kg": kg_value(actual),
                "核销重量kg": kg_value(actual),
                "签收人": str(signer),
                "签认时间": sign_time,
                "回单编号": str(receipt_no),
                "登记人": operator,
                "品质结果": line.get("品质结果"),
                "来源": "码头签收凭据回填",
                "合同正式签收": True,
                "创建时间": now_text(),
                "status": LINE_SIGNED,
                "pending": False,
                "abnormal": False,
            }
            ledger.append(entry)
            created_signoffs.append(entry)
            returned_signoffs.append(entry)
            newly_written += actual
            if first_sign_time is None:
                first_sign_time = sign_time

            # 关闭对应的品质核实/签认待办单。
            for issue in issues:
                if issue.get("关联行代码") == line.get("行代码") and issue.get("状态") == ISSUE_OPEN:
                    issue["状态"] = ISSUE_RESOLVED
                    issue["解决时间"] = now_text()
                    issue["解决说明"] = f"回单 {receipt_no} 已回填，实装 {kg_value(actual)}kg 签收"

        self._refresh_sheet_totals(sheet)
        sheet["更新时间"] = now_text()
        sheet["事件"].append({
            "时间": now_text(),
            "类型": "回单回填",
            "说明": (
                f"回填 {len(created_signoffs)} 行，新增核销实装 {kg_value(newly_written)}kg"
                + (f"；重复行 {('、'.join(duplicate_codes))} 幂等忽略" if duplicate_codes else "")
            ),
            "操作人": operator,
        })

        # 同步合同签收台账：按台账重算受影响合同的已签/未签份额并核销。
        affected_contracts = self._sync_contracts(
            contracts, ledger,
            {e.get("合同编号") for e in created_signoffs if e.get("合同编号")},
        )

        Store.write(db, SHEET_MODULE, sheets)
        Store.write(db, LEDGER_MODULE, ledger)
        Store.write(db, ISSUE_MODULE, issues)
        Store.write(db, CONTRACT_MODULE, contracts)

        duplicated = bool(duplicate_codes) and not created_signoffs
        message = f"纸单 {sheet.get('纸单编号')} 回填完成：办理正式签收 {len(created_signoffs)} 行，核销实装 {kg_value(newly_written)}kg"
        if duplicate_codes:
            message += f"；{len(duplicate_codes)} 行重复回填已幂等忽略（仅核销一次）"
        return {
            "ok": True,
            "message": message,
            "sheet": sheet,
            "signoffs": returned_signoffs,
            "ledger": returned_signoffs,
            "created_signoffs": created_signoffs,
            "duplicated": duplicated,
            "duplicate": duplicated,
            "idempotent": bool(duplicate_codes),
            "duplicate_lines": duplicate_codes,
            "newly_written_off_kg": kg_value(newly_written),
            "first_sign_time": first_sign_time,
            "contracts": affected_contracts,
        }

    # ------------------------------------------------------------------
    # 改约
    # ------------------------------------------------------------------
    def reassign(self, data: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            with store.transaction() as db:
                return self._reassign_locked(db, data)

    def _reassign_locked(self, db: Any, data: dict[str, Any]) -> dict[str, Any]:
        sheets = Store.read(db, SHEET_MODULE)
        issues = Store.read(db, ISSUE_MODULE)
        contracts = Store.read(db, CONTRACT_MODULE)

        sheet = self._resolve_sheet(data, sheets)
        if sheet is None:
            ref = pick(data, "paper_no", "sheet_no", "sheet_code", "清单编号", "纸单编号") or pick(data, "sheet_id", "id")
            return {"ok": False, "message": f"未找到需要改约的纸单/签认清单：{ref}"}

        line = self._find_line(sheet, data)
        if line is None:
            return {"ok": False, "message": f"清单 {sheet.get('清单编号')} 上找不到要改约的导出行"}

        amount = parse_kg(pick(
            data, "amount_kg", "amount", "weight_kg", "weight",
            "改约重量", "改约重量kg", "转移重量", "数量",
        ))
        if amount is None or amount <= 0:
            return {"ok": False, "message": "改约重量必须为大于0的kg数值"}

        target_buyer = _norm_buyer(pick(
            data, "target_buyer", "target_收购商", "新收购商", "另一车收购商", "target_buyer_name",
        ))
        if not target_buyer:
            return {"ok": False, "message": "改约必须指定接收的另一车收购商（target_buyer）"}

        operator = str(pick(data, "operator", "合同员", "经办人") or sheet.get("操作员") or "合同办")
        reason = str(pick(data, "reason", "改约原因", "备注") or "合同办改约至另一车")
        target_truck = pick(data, "target_truck_no", "target_truck", "target_车牌", "另一车车牌", "车牌", "车号")
        target_contract_no = pick(data, "target_contract_no", "target_合同编号", "合同编号", "contract_no")
        target_paper_no = pick(data, "target_paper_no", "target_sheet_no", "目标纸单编号", "新纸单编号")
        ts = now_text()

        locked = float(line.get("实装重量kg") or 0)
        entrust = float(line.get("委托重量kg") or 0)
        transferable = max(entrust - locked, 0.0)
        if amount > transferable + _EPS:
            # 记录冲突问题单，便于合同员追查剩余问题负责人。
            issue_id = max((int(i.get("id", 0)) for i in issues), default=0) + 1
            issues.append({
                "id": issue_id,
                "编号": f"ISSUE-{issue_id:04d}",
                "批次键": line.get("批次键"),
                "出塘批次": line.get("出塘批次"),
                "关联清单": sheet.get("清单编号"),
                "关联纸单": sheet.get("纸单编号"),
                "关联行代码": line.get("行代码"),
                "类型": "改约冲突-已实装锁定",
                "重量kg": kg_value(amount),
                "描述": f"申请将 {line.get('行代码')} 的 {kg_value(amount)}kg 改约给「{target_buyer}」，"
                        f"但该行已有 {kg_value(locked)}kg 实际装车签收，已实装重量不可释放；"
                        f"当前未签认可改约余量仅 {kg_value(transferable)}kg。原因：{reason}",
                "负责人": f"{operator}（合同办）",
                "负责人角色": "合同办",
                "责任人": operator,
                "合同跟进人": operator,
                "状态": ISSUE_OPEN,
                "创建时间": ts,
                "解决时间": None,
                "依据": {"申请改约kg": kg_value(amount), "已实装kg": kg_value(locked), "可改约kg": kg_value(transferable)},
                "pending": True,
                "abnormal": True,
            })
            Store.write(db, ISSUE_MODULE, issues)
            return {
                "ok": False,
                "code": "REASSIGN_LOCKED",
                "message": (
                    f"改约失败：导出行 {line.get('行代码')} 已有 {kg_value(locked)}kg 实际装车并回填签收，"
                    f"已实际装车的重量不能回到可用余量；该行尚未签认、可改约的重量仅 "
                    f"{kg_value(transferable)}kg，本次申请 {kg_value(amount)}kg。"
                ),
                "locked_kg": kg_value(locked),
                "transferable_kg": kg_value(transferable),
                "requested_kg": kg_value(amount),
                "issue": issues[-1],
            }

        # 1) 源行调减委托，锁定已实装部分。
        line["委托重量kg"] = kg_value(entrust - amount)
        line["改约转出kg"] = kg_value(float(line.get("改约转出kg") or 0) + amount)
        if float(line["委托重量kg"]) <= _EPS and line.get("状态") != LINE_SIGNED:
            line["状态"] = LINE_TRANSFERRED
        line["事件"].append({
            "时间": ts, "类型": "改约转出",
            "说明": f"将 {kg_value(amount)}kg 改约给「{target_buyer}」"
                    f"{f'（车牌 {target_truck}）' if target_truck else ''}；"
                    f"本行委托由 {kg_value(entrust)}kg 调减为 {kg_value(entrust - amount)}kg，"
                    f"已实装 {kg_value(locked)}kg 保持锁定。原因：{reason}",
            "操作人": operator,
        })

        # 2) 目标凭据：指定纸单号已存在则向其追加行，否则新建一张另一车的清单。
        target_sheet = self._find_sheet(sheets, str(target_paper_no).strip()) if target_paper_no else None
        if target_sheet is not None and _norm_buyer(target_sheet.get("收购商")) != target_buyer:
            return {
                "ok": False,
                "code": "TARGET_PAPER_BUYER_MISMATCH",
                "message": f"目标纸单 {target_paper_no} 已绑定收购商「{target_sheet.get('收购商')}」，不能接收「{target_buyer}」的改约份额",
            }

        if target_sheet is None:
            target_sheet_id = max((int(r.get("id", 0)) for r in sheets), default=0) + 1
            if target_paper_no:
                target_code = str(target_paper_no).strip()
            else:
                # 同一源纸单的第 N 次改约生成 H6-R1、H6-R2……
                suffix = 1
                source_code = str(sheet.get("纸单编号") or sheet.get("清单编号") or "")
                pattern = re.compile(rf"^{re.escape(source_code)}-R(\d+)$")
                for existing in sheets:
                    match = pattern.match(str(existing.get("清单编号", "")))
                    if match:
                        suffix = max(suffix, int(match.group(1)) + 1)
                target_code = f"{source_code}-R{suffix}"
            target_contract = None
            if target_contract_no:
                target_contract = next((c for c in contracts if str(c.get("合同编号")) == str(target_contract_no)), None)
            if target_contract is None:
                target_contract = self._match_contract(contracts, target_buyer)
            target_sheet = {
                "id": target_sheet_id,
                "清单编号": target_code,
                "纸单编号": target_code,
                "幂等键": None,
                "批次键": line.get("批次键"),
                "出塘批次": line.get("出塘批次"),
                "收获批次id": line.get("收获批次id"),
                "批次总重量kg": sheet.get("批次总重量kg"),
                "收购商": target_buyer,
                "合同编号": target_contract_no or (target_contract.get("合同编号") if target_contract else None),
                "约定规格": line.get("约定规格"),
                "质量等级": line.get("质量等级"),
                "操作员": operator,
                "车牌号": target_truck,
                "状态": SHEET_ISSUED,
                "导出时间": ts,
                "创建时间": ts,
                "更新时间": ts,
                "pending": True,
                "abnormal": False,
                "明细": [],
                "事件": [],
            }
            sheets.append(target_sheet)
            target_sheet["事件"].append({
                "时间": ts, "类型": "改约生成凭据",
                "说明": f"由纸单 {sheet.get('纸单编号')} 导出行 {line.get('行代码')} 改约转入 {kg_value(amount)}kg，"
                        f"接收收购商「{target_buyer}」",
                "操作人": operator,
            })

        target_line_no = max((int(l.get("行号", 0)) for l in target_sheet["明细"]), default=0) + 1
        target_line_code = f"{target_sheet['清单编号']}-{target_line_no}"
        target_line = {
            "行号": target_line_no,
            "行代码": target_line_code,
            "批次键": line.get("批次键"),
            "出塘批次": line.get("出塘批次"),
            "收获批次id": line.get("收获批次id"),
            "收购商": target_buyer,
            "合同编号": target_sheet.get("合同编号"),
            "约定规格": line.get("约定规格"),  # 原表约定规格随批次快照带到新车凭据
            "质量等级": line.get("质量等级"),
            "委托重量kg": kg_value(amount),
            "原始委托重量kg": kg_value(amount),
            "改约转出kg": 0,
            "改约转入kg": kg_value(amount),
            "状态": LINE_PENDING,
            "实装重量kg": None,
            "签认重量kg": None,
            "签收人": None,
            "签认时间": None,
            "回单编号": None,
            "回填次数": 0,
            "改约来源行": line.get("行代码"),
            "车牌号": target_truck,
            "品质结果": None,
            "品质核实人": None,
            "备注": f"改约自 {sheet.get('纸单编号')} {line.get('行代码')}：{reason}",
            "事件": [{
                "时间": ts, "类型": "改约转入",
                "说明": f"承接 {line.get('行代码')} 改约份额 {kg_value(amount)}kg，等待另一车码头签认",
                "操作人": operator,
            }],
        }
        target_sheet["明细"].append(target_line)
        self._refresh_sheet_totals(target_sheet)
        target_sheet["更新时间"] = ts

        sheet["事件"].append({
            "时间": ts, "类型": "改约",
            "说明": f"改约 {kg_value(amount)}kg 至新凭据 {target_sheet.get('清单编号')}（行 {target_line_code}），接收方「{target_buyer}」",
            "操作人": operator,
        })
        self._refresh_sheet_totals(sheet)
        sheet["更新时间"] = ts

        # 新份额的待办问题单：剩余 200kg 由另一车收购方负责签认。
        issue_id = max((int(i.get("id", 0)) for i in issues), default=0) + 1
        issues.append({
            "id": issue_id,
            "编号": f"ISSUE-{issue_id:04d}",
            "批次键": line.get("批次键"),
            "出塘批次": line.get("出塘批次"),
            "关联清单": target_sheet.get("清单编号"),
            "关联纸单": target_sheet.get("纸单编号"),
            "关联行代码": target_line_code,
            "类型": "改约份额待另一车签认",
            "重量kg": kg_value(amount),
            "描述": f"改约份额 {kg_value(amount)}kg 已开给「{target_buyer}」"
                    f"{f'（车牌 {target_truck}）' if target_truck else ''}，尚未签认，"
                    f"不得与原纸单 {sheet.get('纸单编号')} 重复签收。原因：{reason}",
            "负责人": f"{target_buyer}（另一车码头签认）",
            "负责人角色": "收购方",
            "责任人": target_buyer,
            "合同跟进人": operator,
            "状态": ISSUE_OPEN,
            "创建时间": ts,
            "解决时间": None,
            "依据": {"来源行": line.get("行代码"), "改约kg": kg_value(amount), "目标行": target_line_code},
            "pending": True,
            "abnormal": False,
        })

        Store.write(db, SHEET_MODULE, sheets)
        Store.write(db, ISSUE_MODULE, issues)

        account = self._summarize_account(self._account_from_sheets(
            line.get("批次键"), line.get("出塘批次"), sheets, Store.read(db, LEDGER_MODULE),
        ))
        return {
            "ok": True,
            "message": (
                f"改约完成：{kg_value(amount)}kg 已从 {line.get('行代码')} 转至 "
                f"{target_sheet.get('清单编号')} / {target_line_code}（{target_buyer}）；"
                f"已实装 {kg_value(locked)}kg 保持锁定，原行剩余委托 {line.get('委托重量kg')}kg"
            ),
            "source_sheet": sheet,
            "source_line": line,
            "target_sheet": target_sheet,
            "target_line": target_line,
            "account": account,
        }

    # ------------------------------------------------------------------
    # 销售合同按导出行号正式签收
    # ------------------------------------------------------------------
    def sign_contract_lines(self, contract_ref: Any, data: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            with store.transaction() as db:
                contracts = Store.read(db, CONTRACT_MODULE)
                ledger = Store.read(db, LEDGER_MODULE)
                sheets = Store.read(db, SHEET_MODULE)

                contract = self._find_contract(contracts, contract_ref)
                if contract is None:
                    return {"ok": False, "message": f"销售合同 {contract_ref} 不存在"}

                selected = self._select_ledger(ledger, data, contract)
                if not selected:
                    return {
                        "ok": False,
                        "message": f"合同 {contract.get('合同编号')} 尚无匹配导出行的码头签收台账记录，请先上传纸单回单回填",
                    }

                ts = now_text()
                codes = []
                for entry in selected:
                    entry["合同正式签收"] = True
                    entry["合同签收时间"] = ts
                    codes.append(entry.get("行代码"))
                affected = self._sync_contracts(contracts, ledger, {contract.get("合同编号")})
                Store.write(db, LEDGER_MODULE, ledger)
                Store.write(db, CONTRACT_MODULE, contracts)
                return {
                    "ok": True,
                    "message": f"销售合同 {contract.get('合同编号')} 已按导出行号正式签收 {len(selected)} 行",
                    "contract": affected[0] if affected else contract,
                    "signoffs": selected,
                    "line_codes": codes,
                }

    # ------------------------------------------------------------------
    # CSV 凭据
    # ------------------------------------------------------------------
    def sheet_csv(self, sheet: dict[str, Any]) -> str:
        import csv
        import io

        output = io.StringIO()
        output.write("﻿")
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow([
            "导出行号", "行代码", "收购商", "出塘批次", "约定规格", "质量等级",
            "清单编号", "纸单编号", "合同编号", "车牌号",
            "委托重量(kg)", "实装重量(kg)", "签认重量(kg)", "签收人", "签认时间",
            "回单编号", "行状态", "码头签收签字", "收购方签字", "备注",
        ])

        def cell(value: Any) -> str:
            text = "" if value is None else str(value)
            # 防止表格公式注入，与通用导出保持一致。
            return "'" + text if text.startswith(("=", "+", "-", "@")) else text

        for line in sheet.get("明细", []):
            writer.writerow([
                cell(line.get("行号")),
                cell(line.get("行代码")),
                cell(line.get("收购商")),
                cell(line.get("出塘批次")),
                cell(line.get("约定规格")),
                cell(line.get("质量等级")),
                cell(sheet.get("清单编号")),
                cell(sheet.get("纸单编号")),
                cell(line.get("合同编号") or sheet.get("合同编号")),
                cell(line.get("车牌号") or sheet.get("车牌号")),
                cell(line.get("委托重量kg")),
                cell(line.get("实装重量kg")),
                cell(line.get("签认重量kg")),
                cell(line.get("签收人")),
                cell(line.get("签认时间")),
                cell(line.get("回单编号")),
                cell(line.get("状态")),
                "",  # 码头签收签字（纸单现场手签）
                "",  # 收购方签字
                cell(line.get("备注")),
            ])
        return output.getvalue()

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------
    def _resolve_harvest(self, data: dict[str, Any], rows: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, Any]:
        raw = pick(data, "harvest_id", "harvestId", "harvest", "收获批次id", "收获批次ID", "收获批次")
        if raw in (None, ""):
            return None, None
        try:
            hid = int(float(str(raw)))
        except (TypeError, ValueError):
            # 允许直接传收获日期/批次文本时不按 id 解析
            return None, raw
        return next((r for r in rows if r.get("id") == hid), None), hid

    @staticmethod
    def _find_sheet(sheets: list[dict[str, Any]], ref: Any) -> dict[str, Any] | None:
        if ref is None or ref == "":
            return None
        if isinstance(ref, int) or (isinstance(ref, str) and str(ref).isdigit()):
            try:
                sid = int(ref)
                by_id = next((s for s in sheets if s.get("id") == sid), None)
                if by_id:
                    return by_id
            except (TypeError, ValueError):
                pass
        text = str(ref).strip()
        return next(
            (s for s in sheets
             if str(s.get("清单编号", "")) == text
             or str(s.get("纸单编号", "")) == text
             or str(s.get("幂等键") or "") == text),
            None,
        )

    def _resolve_sheet(self, data: dict[str, Any], sheets: list[dict[str, Any]]) -> dict[str, Any] | None:
        sheet_id = pick(data, "sheet_id", "sheetId", "id", "清单id")
        ref = pick(data, "paper_no", "sheet_no", "sheet_code", "code", "清单编号", "纸单编号", "凭据编号", "单号")
        sheet = self._find_sheet(sheets, sheet_id if sheet_id not in (None, "") else ref)
        return sheet

    @staticmethod
    def _find_line(sheet: dict[str, Any], ref_data: dict[str, Any]) -> dict[str, Any] | None:
        line_code = pick(ref_data, "line_code", "lineCode", "行代码", "导出行号代码", "export_line_code")
        line_ref = pick(ref_data, "line_no", "lineNo", "line", "line_index", "行号", "导出行号", "导出序号")
        for line in sheet.get("明细", []):
            if line_code is not None and str(line.get("行代码")) == str(line_code):
                return line
        if line_ref is not None:
            text = str(line_ref).strip()
            for line in sheet.get("明细", []):
                if str(line.get("行代码")) == text:
                    return line
                try:
                    if int(float(text)) == int(line.get("行号")):
                        return line
                except (TypeError, ValueError):
                    continue
        # 单行清单且未指定行号时，默认唯一行。
        lines = sheet.get("明细", [])
        if len(lines) == 1 and line_code is None and line_ref is None:
            return lines[0]
        if len(lines) == 1 and line_ref is not None and str(line_ref).strip() in ("1", "01"):
            return lines[0]
        return None

    @staticmethod
    def _match_contract(contracts: list[dict[str, Any]], buyer: str) -> dict[str, Any] | None:
        buyer = _norm_buyer(buyer)
        if not buyer:
            return None
        exact = [c for c in contracts if _norm_buyer(c.get("收购商")) == buyer and c.get("status") == "已确认"]
        if exact:
            return exact[0]
        any_match = [c for c in contracts if _norm_buyer(c.get("收购商")) == buyer]
        return any_match[0] if any_match else None

    @staticmethod
    def _find_contract(contracts: list[dict[str, Any]], ref: Any) -> dict[str, Any] | None:
        if ref is None:
            return None
        if isinstance(ref, int) or str(ref).isdigit():
            cid = int(ref)
            by_id = next((c for c in contracts if c.get("id") == cid), None)
            if by_id:
                return by_id
        text = str(ref).strip()
        return next((c for c in contracts if str(c.get("合同编号", "")) == text), None)

    @staticmethod
    def _select_ledger(ledger: list[dict[str, Any]], data: dict[str, Any], contract: dict[str, Any]) -> list[dict[str, Any]]:
        cno = contract.get("合同编号")
        entries = [e for e in ledger if e.get("合同编号") == cno]
        codes = data.get("line_codes") or data.get("导出行号") or data.get("行代码")
        if isinstance(codes, str):
            codes = [c.strip() for c in codes.split(",") if c.strip()]
        line_nos = data.get("line_nos") or data.get("行号")
        paper = pick(data, "paper_no", "纸单编号", "清单编号")
        if codes:
            code_set = {str(c) for c in codes}
            entries = [e for e in entries if str(e.get("行代码")) in code_set or str(e.get("导出行号")) in code_set]
        if line_nos:
            if isinstance(line_nos, (int, str)):
                line_nos = [line_nos]
            wanted = {int(float(x)) for x in line_nos if str(x).strip()}
            entries = [e for e in entries if e.get("行号") in wanted]
        if paper:
            entries = [e for e in entries if str(e.get("纸单编号")) == str(paper)]
        return entries

    @staticmethod
    def _sync_contracts(contracts: list[dict[str, Any]], ledger: list[dict[str, Any]], contract_nos: set[Any]) -> list[dict[str, Any]]:
        updated = []
        for contract in contracts:
            cno = contract.get("合同编号")
            if cno not in contract_nos:
                continue
            entries = [e for e in ledger if e.get("合同编号") == cno]
            signed = sum(float(e.get("核销重量kg") or 0) for e in entries)
            contract["已签收重量kg"] = kg_value(signed)
            contract["核销重量kg"] = kg_value(signed)
            qty = parse_kg(contract.get("数量")) or 0.0
            contract["未签收重量kg"] = kg_value(max(qty - signed, 0.0))
            if signed <= 0:
                contract["签收状态"] = "待签收"
            elif qty > 0 and signed + _EPS >= qty:
                contract["签收状态"] = "已全额签收"
            else:
                contract["签收状态"] = "部分签收"
            contract["签收导出行"] = sorted({str(e.get("行代码")) for e in entries if e.get("行代码")})
            updated.append(contract)
        return updated

    @staticmethod
    def _refresh_sheet_totals(sheet: dict[str, Any]) -> None:
        lines = sheet.get("明细", [])
        sheet["委托重量kg"] = kg_value(sum(float(l.get("委托重量kg") or 0) for l in lines))
        sheet["已签认重量kg"] = kg_value(sum(float(l.get("签认重量kg") or l.get("实装重量kg") or 0) for l in lines if l.get("状态") == LINE_SIGNED))
        if lines and all(l.get("状态") == LINE_SIGNED for l in lines):
            sheet["状态"] = SHEET_SIGNED
            sheet["pending"] = False
        elif any(l.get("状态") == LINE_SIGNED for l in lines):
            sheet["状态"] = SHEET_PARTIAL
            sheet["pending"] = True
        else:
            sheet["状态"] = SHEET_ISSUED
            sheet["pending"] = True

    @staticmethod
    def _batch_entrusted(sheets: list[dict[str, Any]], key: str) -> float:
        total = 0.0
        for sheet in sheets:
            if (sheet.get("批次键") or f"batch:{sheet.get('出塘批次')}") != key:
                continue
            if sheet.get("状态") == SHEET_VOID:
                continue
            for line in sheet.get("明细", []):
                if line.get("状态") != "已作废":
                    total += float(line.get("委托重量kg") or 0)
        return total

    @staticmethod
    def _empty_account(key: str, label: str) -> dict[str, Any]:
        return {
            "batch_key": key,
            "batch_label": label,
            "total_kg": None,
            "sheets": [],
            "ledger": [],
        }

    @classmethod
    def _account_from_sheets(cls, key: str, label: str, sheets: list[dict[str, Any]], ledger: list[dict[str, Any]]) -> dict[str, Any]:
        account = cls._empty_account(key, label)
        account["sheets"] = [s for s in sheets if (s.get("批次键") or f"batch:{s.get('出塘批次')}") == key]
        account["ledger"] = [e for e in ledger if (e.get("批次键") or f"batch:{e.get('出塘批次')}") == key]
        for sheet in account["sheets"]:
            total = parse_kg(sheet.get("批次总重量kg"))
            if total is not None:
                account["total_kg"] = total
            if sheet.get("收获批次id") is not None:
                account["harvest_id"] = sheet.get("收获批次id")
        return cls._summarize_account(account)

    @staticmethod
    def _summarize_account(account: dict[str, Any]) -> dict[str, Any]:
        lines = [line for sheet in account["sheets"] for line in sheet.get("明细", [])]
        entrusted = sum(float(l.get("委托重量kg") or 0) for l in lines)
        loaded = sum(
            float(l.get("实装重量kg") or 0)
            for l in lines if l.get("状态") == LINE_SIGNED
        )
        signed_ledger = sum(float(e.get("核销重量kg") or 0) for e in account["ledger"])
        confirmed = max(loaded, signed_ledger)
        transferred_out = sum(float(l.get("改约转出kg") or 0) for l in lines)
        transferred_in = sum(float(l.get("改约转入kg") or 0) for l in lines)
        total = account.get("total_kg")
        available = (float(total) - entrusted) if total is not None else None
        pending = sum(max(float(l.get("委托重量kg") or 0) - float(l.get("实装重量kg") or 0), 0.0)
                      for l in lines if l.get("状态") != LINE_SIGNED)
        return {
            "batch_key": account["batch_key"],
            "batch_label": account["batch_label"],
            "harvest_id": account.get("harvest_id"),
            "total_kg": kg_value(total) if total is not None else None,
            "entrusted_kg": kg_value(entrusted),
            "委托重量kg": kg_value(entrusted),
            "loaded_kg": kg_value(loaded),
            "实装重量kg": kg_value(loaded),
            "confirmed_kg": kg_value(confirmed),
            "实际可确认重量kg": kg_value(confirmed),
            "signed_ledger_kg": kg_value(signed_ledger),
            "reassigned_out_kg": kg_value(transferred_out),
            "reassigned_in_kg": kg_value(transferred_in),
            "available_kg": kg_value(available) if available is not None else None,
            "可用余量kg": kg_value(available) if available is not None else None,
            "pending_kg": kg_value(pending),
            "待签认重量kg": kg_value(pending),
            "sheet_count": len(account["sheets"]),
            "line_count": len(lines),
            "sheets": account["sheets"],
            "ledger": account["ledger"],
        }

    @staticmethod
    def _resolve_batch_key(data: dict[str, Any], sheets: list[dict[str, Any]]) -> tuple[str | None, str | None]:
        paper = pick(data, "paper_no", "sheet_no", "sheet_code", "清单编号", "纸单编号")
        if paper:
            sheet = SignOffService._find_sheet(sheets, paper)
            if sheet:
                return sheet.get("批次键"), sheet.get("出塘批次")
        harvest_id = pick(data, "harvest_id", "harvestId", "收获批次id")
        if harvest_id not in (None, ""):
            try:
                hid = int(float(str(harvest_id)))
                return f"harvest-{hid}", f"收获批次#{hid}"
            except (TypeError, ValueError):
                pass
        batch = pick(data, "batch", "batch_no", "批次", "批次编号", "出塘批次")
        if batch:
            return f"batch:{batch}", str(batch)
        return None, None

    @staticmethod
    def _derive_issues(summary: dict[str, Any], open_tickets: list[dict[str, Any]]) -> list[dict[str, Any]]:
        issues: list[dict[str, Any]] = []
        represented_codes: set[str] = set()
        for sheet in summary.get("sheets", []):
            operator = sheet.get("操作员") or "合同办"
            for line in sheet.get("明细", []):
                pending_w = max(float(line.get("委托重量kg") or 0) - float(line.get("实装重量kg") or 0), 0.0)
                if line.get("状态") == LINE_SIGNED or pending_w <= _EPS:
                    continue
                represented_codes.add(str(line.get("行代码")))
                is_reassign = bool(line.get("改约来源行"))
                owner_person = line.get("品质核实人") or line.get("收购商")
                if is_reassign:
                    issue_type = "改约份额待另一车签认"
                    problem = (
                        f"改约转入的 {kg_value(pending_w)}kg 尚未由「{line.get('收购商')}」"
                        f"（车牌 {line.get('车牌号') or '未登记'}）码头签认，"
                        f"来源行 {line.get('改约来源行')} 已调出，不能与原纸单重复签收。"
                    )
                    owner = f"{line.get('收购商')}（另一车码头签认）"
                    role = "收购方"
                else:
                    quality = line.get("品质结果")
                    issue_type = "品质核实与码头签认"
                    problem = (
                        f"纸单 {sheet.get('纸单编号')} 导出行 {line.get('行代码')} 尚有 "
                        f"{kg_value(pending_w)}kg 未回填签认；"
                        + (f"品质结论：{quality}。" if quality else "收购方正在核实品质，码头纸单待签认回传。")
                        + f"原表约定规格：{line.get('约定规格') or '—'}。"
                    )
                    owner = f"{owner_person}（收购方品质核实）"
                    role = "收购方"
                issues.append({
                    "类型": issue_type,
                    "问题": problem,
                    "问题描述": problem,
                    "批次": summary.get("batch_label"),
                    "纸单编号": sheet.get("纸单编号"),
                    "清单编号": sheet.get("清单编号"),
                    "导出行号": line.get("行代码"),
                    "行代码": line.get("行代码"),
                    "收购商": line.get("收购商"),
                    "涉及重量kg": kg_value(pending_w),
                    "重量kg": kg_value(pending_w),
                    "状态": ISSUE_OPEN,
                    "负责人": owner,
                    "owner": owner,
                    "负责人角色": role,
                    "责任人": owner_person,
                    "owner_name": owner_person,
                    "合同跟进人": operator,
                    "coordinator": operator,
                })
        for ticket in open_tickets:
            code = str(ticket.get("关联行代码") or "")
            if code in represented_codes and ticket.get("类型") != "改约冲突-已实装锁定":
                continue
            issues.append({
                "类型": ticket.get("类型"),
                "问题": ticket.get("描述"),
                "问题描述": ticket.get("描述"),
                "批次": ticket.get("出塘批次"),
                "纸单编号": ticket.get("关联纸单"),
                "清单编号": ticket.get("关联清单"),
                "导出行号": ticket.get("关联行代码"),
                "行代码": ticket.get("关联行代码"),
                "收购商": None,
                "涉及重量kg": ticket.get("重量kg"),
                "重量kg": ticket.get("重量kg"),
                "状态": ticket.get("状态"),
                "负责人": ticket.get("负责人"),
                "owner": ticket.get("负责人"),
                "负责人角色": ticket.get("负责人角色"),
                "责任人": ticket.get("责任人"),
                "合同跟进人": ticket.get("合同跟进人"),
                "coordinator": ticket.get("合同跟进人"),
                "ticket_id": ticket.get("id"),
                "编号": ticket.get("编号"),
            })
        return issues

    @staticmethod
    def _primary_owner(issues: list[dict[str, Any]]) -> str | None:
        if not issues:
            return None
        # 冲突类问题优先由合同办负责裁决；其余取第一条未决问题负责人。
        conflict = next((i for i in issues if "冲突" in str(i.get("类型", ""))), None)
        target = conflict or issues[0]
        return target.get("负责人") or target.get("owner")

    @staticmethod
    def _reconcile_message(summary: dict[str, Any], issues: list[dict[str, Any]]) -> str:
        parts = [
            f"批次「{summary.get('batch_label')}」实际可确认（已回填核销）"
            f"{summary.get('实际可确认重量kg')}kg",
        ]
        if summary.get("待签认重量kg"):
            parts.append(f"尚有 {summary.get('待签认重量kg')}kg 待签认")
        if summary.get("可用余量kg") is not None:
            parts.append(f"可用余量 {summary.get('可用余量kg')}kg")
        if issues:
            parts.append(f"剩余问题负责人：{SignOffService._primary_owner(issues)}")
        return "，".join(parts) + "。"


# 供通用资源路由 / 注册表使用的单例在 services 注册表中构造。
signoff_service = SignOffService()
