"""模块服务基类：共享查询、登记、动作和统计骨架，业务差异留在各模块文件。"""
from __future__ import annotations

from typing import Any

from app.services.query import apply_pagination, filter_rows
from app.store import store


class BaseModuleService:
    MODULE = ""
    ENTITY = ""
    LIST_FIELDS: list[str] = []
    REQUIRED_FIELDS: list[str] = []
    STATUS_ORDER: list[str] = []
    ACTION_RULES: dict[str, str] = {}
    NEGATIVE_ACTIONS: list[str] = []
    ACTION_HOLD = None

    # 筛选处置凭证（scope credential）策略：
    # SCOPE_CREDENTIAL_ENABLED 控制该模块是否开放凭证批量核准；
    # SCOPE_APPROVE_ACTION 是凭证核准实际执行的动作（需在 ACTION_RULES 中）；
    # SCOPE_SNAPSHOT_FIELDS 是签发后逐字段比对的业务列，任一变化即视为
    # “值班人当时看到的候选已变化”，旧凭证不自动核准该项。
    SCOPE_CREDENTIAL_ENABLED: bool = False
    SCOPE_APPROVE_ACTION: str | None = None
    SCOPE_SNAPSHOT_FIELDS: list[str] = []

    def list_entries(
        self,
        *,
        filters: dict[str, str] | None = None,
        keyword: str | None = None,
        status: str | None = None,
        page: int = 1,
        size: int = 20,
    ) -> tuple[list[dict[str, Any]], int]:
        # 列表与导出共用 app.services.query 的同一套筛选口径。
        rows = filter_rows(
            store.rows(self.MODULE),
            filters=filters,
            keyword=keyword,
            status=status,
            list_fields=self.LIST_FIELDS,
        )
        total = len(rows)
        return apply_pagination(rows, page, size), total

    # ----- 筛选处置凭证：薄封装，核心编排见 app.services.scope -----

    def issue_scope_credential(self, **kwargs: Any) -> dict[str, Any]:
        from app.services.scope import issue_credential

        return issue_credential(self, **kwargs)

    def get_scope_credential(self, token: str) -> dict[str, Any] | None:
        from app.services.scope import scope_store

        return scope_store.get(token)

    def inspect_scope_credential(self, token: str) -> dict[str, Any]:
        from app.services.scope import inspect_credential

        return inspect_credential(self, token)

    def approve_scope_credential(self, token: str, **kwargs: Any) -> dict[str, Any]:
        from app.services.scope import approve_credential

        return approve_credential(token, service=self, **kwargs)

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        return store.find(self.MODULE, entry_id)

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        with store.edit(self.MODULE):
            return self._create_entry(values)

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing
        rows = store.rows(self.MODULE)
        entry = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        entry["status"] = self.STATUS_ORDER[0]
        entry["pending"] = True
        entry["abnormal"] = False
        rows.append(entry)
        return entry, []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        with store.edit(self.MODULE):
            return self._run_action(entry_id, action)

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"
        hold = self.ACTION_HOLD
        if hold and action == hold['action']:
            field = hold['match_field']
            if not entry.get(field):
                return None, f"缺少{field}，无法核验"
            if any(row.get(field) == entry[field] and row['status'] == hold['source_status']
                   for row in store.rows(hold['source'])):
                return None, hold['message']
        entry["status"] = target
        entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        return entry, f"{self.ENTITY}已{action}"

    def domain_snapshot(self) -> dict[str, Any]:
        """返回本模块的状态统计与业务对象，供其他模块读取。"""
        rows = store.rows(self.MODULE)
        by_status = {
            status: sum(1 for row in rows if row.get("status") == status)
            for status in self.STATUS_ORDER
        }
        return {
            "module": self.MODULE,
            "entity": self.ENTITY,
            "artifact": f"{self.ENTITY}状态记录",
            "count": len(rows),
            "by_status": by_status,
            "abnormal": sum(1 for row in rows if row.get("abnormal")),
        }
