"""隔离记录领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

除通用列表/导出口径外，本模块启用“筛选处置凭证”：值班人按岗位与即将超期等
条件筛出候选后签发凭证，核准流程按凭证快照范围逐项复核，迟到续期等凭证后
变化的记录不会被无条件核准。
"""
from __future__ import annotations

from app.services.base import BaseModuleService


class QuarantineService(BaseModuleService):
    MODULE = "quarantine"
    ENTITY = "隔离记录"
    OPERATION_TERM = "转入隔离"
    ACTION_HOLD = None
    LIST_FIELDS = ["拒绝原因", "报文编号", "处置时限", "登记编号", "负责人", "生效版本", "附注"]
    REQUIRED_FIELDS = ["拒绝原因", "报文编号", "处置时限"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    # 既有动作保持不变；新增“核准处置”等核准动作供筛选处置凭证按同一范围办理，
    # 同时保留几个同义动作名，便于值班人/外部流程以既有动作接口核准单条记录。
    ACTION_RULES = {
        "转入隔离": "已确认",
        "核准处置": "已确认",
        "核准隔离": "已确认",
        "核准": "已确认",
        "提交确认": "待确认",
        "撤回记录": "已撤回",
    }
    NEGATIVE_ACTIONS = ["撤回记录"]

    # 筛选处置凭证：凭证核准默认执行“核准处置”，推进到“已确认”。
    SCOPE_CREDENTIAL_ENABLED = True
    SCOPE_APPROVE_ACTION = "核准处置"
    # 这些业务列在凭证签发后若发生变化（典型：I34 迟到续期延长处置时限、
    # 生效版本换版），说明值班人当时看到的候选已不是同一条处置事实。
    SCOPE_SNAPSHOT_FIELDS = [
        "拒绝原因",
        "报文编号",
        "处置时限",
        "登记编号",
        "负责人",
        "生效版本",
        "附注",
    ]
