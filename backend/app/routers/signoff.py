"""收购签认清单 API：按出塘批次导出码头签收凭据、回单回填、改约与对账。

路由全部返回平台统一的 ``{ok, message, ...}`` 信封；业务规则失败也返回 200 与
``ok: false``，与通用资源动作接口保持一致，便于码头/办公室端重试与幂等处理。
"""
from __future__ import annotations

import urllib.parse
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

from app.services.signoff import signoff_service

router = APIRouter(prefix="/api", tags=["收购签认清单"])


def _csv_response(sheet: dict[str, Any]) -> StreamingResponse:
    csv_text = signoff_service.sheet_csv(sheet)
    code = str(sheet.get("纸单编号") or sheet.get("清单编号") or sheet.get("id") or "sheet")
    download_name = f"收购签认清单-{code}.csv"
    return StreamingResponse(
        iter([csv_text]),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": (
                f"attachment; filename=sign-sheet-{code}.csv; "
                f"filename*=UTF-8''{urllib.parse.quote(download_name)}"
            )
        },
    )


def _error(result: dict[str, Any], status_code: int = 200) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=result)


async def _body(request: Request) -> dict[str, Any]:
    """读取 JSON 入参；兼容平台统一的 ``{"values": {...}}`` 包裹。"""
    try:
        raw = await request.json()
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    values = raw.get("values")
    if isinstance(values, dict):
        data = dict(values)
        for key, value in raw.items():
            if key != "values" and key not in data:
                data[key] = value
        return data
    return raw


def _query(request: Request) -> dict[str, Any]:
    return {key: value for key, value in request.query_params.items()}


def _issue_query_response(data: dict[str, Any]):
    """查询参数驱动的签发/导出：成功返回 CSV，``format=json`` 返回凭据 JSON。"""
    as_json = str(data.pop("format", "")).lower() in ("json", "object")
    sheet, error, reused = signoff_service.issue_sheet(data)
    if error is not None or sheet is None:
        return _error({"ok": False, "message": error or "签认清单生成失败"})
    if as_json:
        return {"ok": True, "message": "签认清单已生成", "sheet": sheet, "reused": reused}
    return _csv_response(sheet)


# ---------------------------------------------------------------------------
# 导出 / 签发
# ---------------------------------------------------------------------------

@router.get("/signoff/export")
def export_sign_sheet(request: Request):
    """按出塘批次 + 收购商生成签认清单并直接下载 CSV（GET 便于浏览器/前端下载）。

    带 ``paper_no``（如 H6）时重复导出取回同一张纸单，下载副本不产生新委托。
    ``?format=json`` 时返回凭据 JSON 而不是文件。
    """
    return _issue_query_response(_query(request))


@router.post("/signoff/export")
async def create_sign_sheet_export(request: Request):
    """生成签认清单并返回凭据 JSON（需要文件时用 GET 导出或 sheets/{id}/export）。"""
    data = await _body(request)
    sheet, error, reused = signoff_service.issue_sheet(data)
    if error is not None or sheet is None:
        return _error({"ok": False, "message": error or "签认清单生成失败"})
    return {
        "ok": True,
        "message": f"收购签认清单 {sheet.get('清单编号')} 已生成，可供码头签认回填",
        "sheet": sheet,
        "reused": reused,
    }


@router.post("/signoff/sheets")
async def create_sign_sheet(request: Request):
    return await create_sign_sheet_export(request)


@router.get("/signoff/sheets")
def list_sign_sheets(request: Request):
    q = _query(request)
    items = signoff_service.list_sheets(
        buyer=q.get("buyer") or q.get("收购商"),
        batch=q.get("batch") or q.get("batch_no") or q.get("批次"),
        paper_no=q.get("paper_no") or q.get("纸单编号"),
        status=q.get("status") or q.get("状态"),
        keyword=q.get("keyword"),
    )
    return {"ok": True, "items": items, "total": len(items)}


@router.get("/signoff/sheets/{sheet_ref}")
def get_sign_sheet(sheet_ref: str):
    sheet = signoff_service.get_sheet(sheet_ref)
    if sheet is None:
        return _error({"ok": False, "message": f"收购签认清单 {sheet_ref} 不存在"})
    return {"ok": True, "sheet": sheet, "entry": sheet}


@router.get("/signoff/sheets/{sheet_ref}/export")
def download_sign_sheet_copy(sheet_ref: str):
    """下载已签发凭据的副本：纯读取，绝不重新释放/占用重量。"""
    sheet = signoff_service.get_sheet(sheet_ref)
    if sheet is None:
        return _error({"ok": False, "message": f"收购签认清单 {sheet_ref} 不存在"}, status_code=404)
    return _csv_response(sheet)


@router.get("/signoff/paper/{paper_no}")
def get_paper(paper_no: str):
    sheet = signoff_service.get_sheet(paper_no)
    if sheet is None:
        return _error({"ok": False, "message": f"纸单 {paper_no} 不存在"})
    return {"ok": True, "sheet": sheet, "entry": sheet}


@router.get("/signoff/paper/{paper_no}/export")
def download_paper_copy(paper_no: str):
    sheet = signoff_service.get_sheet(paper_no)
    if sheet is None:
        return _error({"ok": False, "message": f"纸单 {paper_no} 不存在"}, status_code=404)
    return _csv_response(sheet)


# ---------------------------------------------------------------------------
# 回单回填（幂等）
# ---------------------------------------------------------------------------

@router.post("/signoff/backfill")
async def backfill_receipt(request: Request):
    data = await _body(request)
    return signoff_service.backfill(data)


@router.post("/signoff/receipt")
async def upload_receipt(request: Request):
    return await backfill_receipt(request)


@router.post("/signoff/upload-receipt")
async def upload_receipt_alias(request: Request):
    return await backfill_receipt(request)


@router.post("/signoff/sheets/{sheet_ref}/backfill")
async def backfill_sheet(sheet_ref: str, request: Request):
    data = await _body(request)
    data.setdefault("sheet_id", sheet_ref)
    data.setdefault("paper_no", sheet_ref)
    return signoff_service.backfill(data)


# ---------------------------------------------------------------------------
# 改约
# ---------------------------------------------------------------------------

@router.post("/signoff/reassign")
async def reassign(request: Request):
    data = await _body(request)
    return signoff_service.reassign(data)


@router.post("/signoff/sheets/{sheet_ref}/reassign")
async def reassign_sheet(sheet_ref: str, request: Request):
    data = await _body(request)
    data.setdefault("sheet_id", sheet_ref)
    data.setdefault("paper_no", sheet_ref)
    return signoff_service.reassign(data)


# ---------------------------------------------------------------------------
# 合同签收台账 / 对账
# ---------------------------------------------------------------------------

@router.get("/signoff/ledger")
def signoff_ledger(request: Request):
    q = _query(request)
    items = signoff_service.list_ledger(
        contract_no=q.get("contract_no") or q.get("合同编号"),
        buyer=q.get("buyer") or q.get("收购商"),
        batch=q.get("batch") or q.get("批次"),
        paper_no=q.get("paper_no") or q.get("纸单编号"),
    )
    return {"ok": True, "items": items, "total": len(items)}


@router.get("/signoff/reconcile")
def reconcile(request: Request):
    return signoff_service.reconcile(_query(request))


@router.get("/signoff/batches")
def batch_accounts():
    return {"ok": True, "batches": signoff_service.batch_accounts()}


@router.post("/signoff/contract-sign")
async def contract_sign(request: Request):
    data = await _body(request)
    ref = data.get("contract_id") or data.get("contract_no") or data.get("合同编号") or data.get("contract_ref")
    if ref is None:
        return _error({"ok": False, "message": "缺少合同编号或合同id（contract_no/contract_id）"})
    return signoff_service.sign_contract_lines(ref, data)


@router.post("/sale_contract/{contract_ref}/sign-off")
async def sale_contract_sign_off(contract_ref: str, request: Request):
    """销售合同按码头凭据的导出行号办理正式签收/核销。"""
    data = await _body(request)
    return signoff_service.sign_contract_lines(contract_ref, data)


# ---------------------------------------------------------------------------
# 挂在收获批次路径下的等价入口（便于按 harvest_id 直接操作）
# ---------------------------------------------------------------------------

@router.get("/harvest/sign-sheet/export")
def harvest_sign_sheet_export(request: Request):
    return _issue_query_response(_query(request))


@router.get("/harvest/sign-off/export")
def harvest_sign_off_export(request: Request):
    return _issue_query_response(_query(request))


@router.get("/harvest/export-signoff")
def harvest_export_signoff(request: Request):
    """兼容路径：/api/harvest/export-signoff?harvest_id=...&buyer=..."""
    return _issue_query_response(_query(request))


@router.post("/harvest/export-signoff")
async def harvest_export_signoff_post(request: Request):
    data = await _body(request)
    sheet, error, reused = signoff_service.issue_sheet(data)
    if error is not None or sheet is None:
        return _error({"ok": False, "message": error or "签认清单生成失败"})
    return {
        "ok": True,
        "message": f"收购签认清单 {sheet.get('清单编号')} 已生成",
        "sheet": sheet,
        "reused": reused,
    }


@router.get("/harvest/{harvest_id}/signoff/export")
def harvest_signoff_export_by_id(harvest_id: str, request: Request):
    data = _query(request)
    data["harvest_id"] = harvest_id
    return _issue_query_response(data)


@router.post("/harvest/{harvest_id}/sign-sheet")
async def harvest_create_sign_sheet(harvest_id: str, request: Request):
    data = await _body(request)
    data["harvest_id"] = harvest_id
    sheet, error, reused = signoff_service.issue_sheet(data)
    if error is not None or sheet is None:
        return _error({"ok": False, "message": error or "签认清单生成失败"})
    return {
        "ok": True,
        "message": f"收获批次 {harvest_id} 的收购签认清单 {sheet.get('清单编号')} 已生成",
        "sheet": sheet,
        "reused": reused,
    }


@router.post("/harvest/{harvest_id}/signoff")
async def harvest_create_signoff(harvest_id: str, request: Request):
    return await harvest_create_sign_sheet(harvest_id, request)


@router.get("/harvest/{harvest_id}/sign-sheets")
def harvest_sign_sheets(harvest_id: str):
    items = signoff_service.list_sheets()
    matched = [
        s for s in items
        if str(s.get("收获批次id")) == str(harvest_id)
        or f"harvest-{harvest_id}" == str(s.get("批次键"))
    ]
    return {"ok": True, "items": matched, "total": len(matched)}


@router.get("/harvest/{harvest_id}/reconcile")
def harvest_reconcile(harvest_id: str):
    return signoff_service.reconcile({"harvest_id": harvest_id})


@router.post("/harvest/{harvest_id}/reassign")
async def harvest_reassign(harvest_id: str, request: Request):
    data = await _body(request)
    data.setdefault("harvest_id", harvest_id)
    return signoff_service.reassign(data)


# ---------------------------------------------------------------------------
# 其他命名约定的兼容别名（sign_sheet 模块前缀 / receipts / status）
# ---------------------------------------------------------------------------

@router.post("/signoff/sheets/{sheet_ref}/receipt")
async def backfill_sheet_receipt(sheet_ref: str, request: Request):
    return await backfill_sheet(sheet_ref, request)


@router.get("/signoff/receipts")
def signoff_receipts(request: Request):
    return signoff_ledger(request)


@router.get("/signoff/status")
def signoff_status(request: Request):
    return signoff_service.reconcile(_query(request))


@router.post("/signoff/sign-contract")
async def signoff_sign_contract(request: Request):
    return await contract_sign(request)


@router.post("/sign_sheet/backfill")
async def sign_sheet_backfill(request: Request):
    return await backfill_receipt(request)


@router.post("/sign_sheet/reassign")
async def sign_sheet_reassign(request: Request):
    return await reassign(request)


@router.get("/sign_sheet/reconcile")
def sign_sheet_reconcile(request: Request):
    return signoff_service.reconcile(_query(request))


@router.get("/sign_sheet/ledger")
def sign_sheet_ledger(request: Request):
    return signoff_ledger(request)
