"""销售合同领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

收购签认链路中，销售合同凭码头签收凭据（合同签收台账）按导出行号核销已签份额；
除专用 ``/api/sale_contract/{id}/sign-off`` 接口外，也允许通过统一动作入口
``POST /api/sale_contract/{id}/actions`` 触发“码头签收核销”。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService


class SaleContractService(BaseModuleService):
    MODULE = "sale_contract"
    ENTITY = "销售合同"
    OPERATION_TERM = "提交确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["合同编号", "收购商", "品种", "数量", "单价", "签订日期", "交付期限"]
    REQUIRED_FIELDS = ["合同编号", "收购商", "品种"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"提交确认": "待确认", "提交销售合同": "已确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    # 凭码头签收凭据办理正式签收/核销的动作别名（统一动作入口兼容）。
    SIGN_OFF_ACTIONS = {"码头签收核销", "按导出行号签收", "码头签收", "正式签收"}

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        if action in self.SIGN_OFF_ACTIONS:
            # 延迟导入避免服务注册表初始化顺序上的循环依赖。
            from app.services.signoff import signoff_service

            result = signoff_service.sign_contract_lines(entry_id, {})
            if not result.get("ok"):
                return None, str(result.get("message") or "码头签收核销失败")
            contract = result.get("contract")
            return contract or {"id": entry_id}, str(result.get("message") or "销售合同已凭码头凭据核销签份")
        return super().run_action(entry_id, action)
