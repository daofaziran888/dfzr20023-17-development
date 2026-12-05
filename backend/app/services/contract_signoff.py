"""合同签收台账模块服务。

台账记录由 ``SignOffService`` 在码头回单回填时幂等写入
（存储模块名 ``contract_signoff``）；这里仅复用通用列表/导出骨架，
让台账也能通过统一资源路由 ``/api/contract_signoff`` 查询与导出。
"""
from __future__ import annotations

from app.services.base import BaseModuleService


class ContractSignoffService(BaseModuleService):
    MODULE = "contract_signoff"
    ENTITY = "合同签收台账"
    OPERATION_TERM = "台账登记"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "台账编号", "合同编号", "收购商", "出塘批次",
        "行代码", "约定规格", "核销重量kg", "签认时间",
    ]
    REQUIRED_FIELDS = ["合同编号", "收购商"]
    STATUS_ORDER = ["已签认"]
    ACTION_RULES = {}
    NEGATIVE_ACTIONS = []
