"""筛选处置凭证（filter disposition credential）。

值班人按共用筛选口径筛出候选后，系统把“当时看到的候选”固化为一张凭证：
凭证记录筛选口径、候选 id 与每行快照，并给出可追踪的凭证号。核准流程只按
凭证范围内的候选办理，且办理前用最新数据逐项复核：

* 候选仍存在；
* 当前数据仍满足凭证上的筛选口径；
* 快照中的处置字段没有变化（例如 I34 在签发后迟到续期，处置时限/生效版本
  被延长或换版）；
* 状态未进入已撤回/已确认等终态。

任一条件不满足都不会被无条件核准，而是返回逐项结论与“是否还能办”的说明；
只有与签发时一致、仍具资格的候选才会真正执行模块的核准动作。

凭证持久化在工作台同一个 sqlite 的 ``scope_credentials`` 表中，因此列表、
导出与核准即使在不同请求（乃至不同进程）间也能追到同一批结果。
"""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime
from typing import Any
from uuid import uuid4

from app.services.query import filter_rows
from app.store import store


class CredentialNotFound(LookupError):
    """凭证号不存在。"""


class ScopeCredentialStore:
    """凭证表的极简持久化；每次访问都确保表存在，兼容测试中切换数据库路径。"""

    TABLE = "scope_credentials"

    def _connect(self) -> sqlite3.Connection:
        return store.connect()

    def ensure_table(self) -> None:
        conn = self._connect()
        try:
            conn.execute(
                f"CREATE TABLE IF NOT EXISTS {self.TABLE} ("
                "token TEXT PRIMARY KEY, module TEXT NOT NULL, "
                "created_at REAL NOT NULL, payload TEXT NOT NULL)"
            )
            conn.commit()
        finally:
            conn.close()

    def save(self, credential: dict[str, Any]) -> None:
        self.ensure_table()
        conn = self._connect()
        try:
            conn.execute(
                f"INSERT INTO {self.TABLE}(token, module, created_at, payload) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(token) DO UPDATE SET module=excluded.module, "
                "created_at=excluded.created_at, payload=excluded.payload",
                (
                    credential["token"],
                    credential["module"],
                    float(credential.get("created_epoch") or time.time()),
                    json.dumps(credential, ensure_ascii=False),
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def get(self, token: str) -> dict[str, Any] | None:
        self.ensure_table()
        conn = self._connect()
        try:
            row = conn.execute(
                f"SELECT payload FROM {self.TABLE} WHERE token=?", (token,)
            ).fetchone()
        finally:
            conn.close()
        return json.loads(row[0]) if row else None

    def list_tokens(self, module: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        self.ensure_table()
        conn = self._connect()
        try:
            if module:
                rows = conn.execute(
                    f"SELECT token, module, created_at, payload FROM {self.TABLE} "
                    "WHERE module=? ORDER BY created_at DESC LIMIT ?",
                    (module, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT token, module, created_at, payload FROM {self.TABLE} "
                    "ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        finally:
            conn.close()
        result = []
        for token, mod, created_at, payload in rows:
            item = json.loads(payload)
            result.append(
                {
                    "token": token,
                    "credential_id": token,
                    "module": mod,
                    "created_at": item.get("created_at"),
                    "batch_size": item.get("batch_size"),
                    "state": item.get("state"),
                    "candidate_ids": item.get("candidate_ids", []),
                }
            )
        return result


scope_store = ScopeCredentialStore()


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def new_token(module: str) -> str:
    prefix = "SC-" + "".join(ch if ch.isalnum() else "_" for ch in module.upper())
    return f"{prefix}-{uuid4().hex[:16]}"


def _label(service: Any, row: dict[str, Any] | None, candidate: dict[str, Any]) -> str:
    if row is not None:
        code = row.get("登记编号")
        if code:
            return str(code)
    code = candidate.get("登记编号")
    return str(code) if code else f"{service.ENTITY}#{candidate.get('id')}"


def _parse_datetime(value: Any) -> datetime | None:
    if value is None or str(value).strip() == "":
        return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        pass
    # 兼容常见的 “YYYY-MM-DD HH:MM:SS” / “YYYY-MM-DD” 写法。
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _field_changes(service: Any, snapshot: dict[str, Any], current: dict[str, Any]) -> dict[str, dict[str, Any]]:
    fields = service.SCOPE_SNAPSHOT_FIELDS or service.LIST_FIELDS
    changes: dict[str, dict[str, Any]] = {}
    for field in fields:
        old = snapshot.get(field, "")
        new = current.get(field, "")
        if str(old if old is not None else "") != str(new if new is not None else ""):
            changes[field] = {"from": old, "to": new}
    return changes


def _renewal_info(changes: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    """识别“迟到续期”：处置时限被延后（可解析且新时间更晚）或生效版本换版。"""
    deadline_change = changes.get("处置时限")
    extended = False
    if deadline_change:
        old_dt = _parse_datetime(deadline_change["from"])
        new_dt = _parse_datetime(deadline_change["to"])
        if old_dt is not None and new_dt is not None and new_dt > old_dt:
            extended = True
    version_change = changes.get("生效版本") is not None
    if extended or version_change:
        return {"extended_deadline": extended, "version_changed": version_change}
    return None


def _change_message(label: str, changes: dict[str, dict[str, Any]], renewal: dict[str, Any] | None) -> str:
    parts = []
    for field, change in changes.items():
        old, new = change["from"], change["to"]
        if old == "" or old is None:
            parts.append(f"{field} 新增为「{new}」")
        elif new == "" or new is None:
            parts.append(f"{field} 由「{old}」清空")
        else:
            parts.append(f"{field} 由「{old}」变为「{new}」")
    detail = "；".join(parts)
    if renewal is not None:
        bits = ["该候选在凭证签发后发生迟到续期"]
        if renewal["extended_deadline"]:
            bits.append("处置时限已延后")
        if renewal["version_changed"]:
            bits.append("生效版本已换版")
        return (
            f"候选 {label} " + "，".join(bits) + f"（{detail}），"
            "其处置事实已不同于值班人当时筛出的候选，本凭证不自动核准该项。"
        )
    return f"候选 {label} 在凭证签发后字段发生变化（{detail}），已不是值班人当时看到的版本，本凭证不自动核准该项。"


def build_credential(
    service: Any,
    rows: list[dict[str, Any]],
    *,
    criteria: dict[str, Any],
    source: str,
    operator: str | None,
    note: str | None,
) -> dict[str, Any]:
    """从一批已按共用口径筛出的行构造凭证（快照这些行，顺序与列表/导出一致）。"""
    token = new_token(service.MODULE)
    created_epoch = time.time()
    candidates: list[dict[str, Any]] = []
    for row in rows:
        candidates.append(
            {
                "id": row.get("id"),
                "登记编号": row.get("登记编号"),
                "issued_status": row.get("status"),
                "matched_at": now_iso(),
                # 完整行快照：核对时逐字段比对，确保范围能追到当时看到的数据。
                "snapshot": {key: value for key, value in row.items()},
            }
        )
    credential = {
        "id": token,
        "credential_id": token,
        "token": token,
        "kind": "filter_disposition",
        "kind_label": "筛选处置凭证",
        "title": f"{service.ENTITY}筛选处置凭证",
        "module": service.MODULE,
        "entity": service.ENTITY,
        "created_at": now_iso(),
        "created_epoch": created_epoch,
        "issued_by": operator or "值班人",
        "source": source,
        "note": note,
        "criteria": criteria,
        "candidate_ids": [candidate["id"] for candidate in candidates],
        "candidates": candidates,
        "batch_size": len(candidates),
        "state": "issued",
        "approve_action": service.SCOPE_APPROVE_ACTION,
        "approved_ids": [],
        "results": [],
    }
    scope_store.save(credential)
    return credential


def issue_credential(
    service: Any,
    *,
    filters: dict[str, str] | None = None,
    keyword: str | None = None,
    status: str | None = None,
    operator: str | None = None,
    source: str = "filter",
    note: str | None = None,
    rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """按共用筛选口径签发凭证；可直接传入已筛好的行（导出场景保证与 CSV 同批）。"""
    criteria = {
        "keyword": keyword,
        "status": status,
        "filters": dict(filters or {}),
        "list_fields": list(service.LIST_FIELDS),
    }
    if rows is None:
        rows = filter_rows(
            store.rows(service.MODULE),
            filters=criteria["filters"],
            keyword=keyword,
            status=status,
            list_fields=service.LIST_FIELDS,
        )
    return build_credential(
        service, rows, criteria=criteria, source=source, operator=operator, note=note
    )


def evaluate_candidate(
    service: Any, credential: dict[str, Any], candidate: dict[str, Any]
) -> dict[str, Any]:
    """用最新数据复核一个凭证候选，返回可序列化的逐项结论（不做任何写操作）。"""
    cid = candidate.get("id")
    current = store.find(service.MODULE, cid)
    label = _label(service, current, candidate)
    base: dict[str, Any] = {
        "id": cid,
        "登记编号": (current or {}).get("登记编号") or candidate.get("登记编号"),
        "label": label,
        "snapshot_status": candidate.get("issued_status"),
        "current_status": current.get("status") if current else None,
    }

    if current is None:
        return {
            **base,
            "eligible": False,
            "code": "missing",
            "outcome": "skipped",
            "handleable_under_credential": False,
            "can_handle_after_refresh": False,
            "message": f"候选 {label}（{service.ENTITY}#{cid}）已不存在或已归档，凭证范围无法核对，不能办理。",
        }

    changes = _field_changes(service, candidate.get("snapshot", {}), current)
    criteria = credential.get("criteria", {})
    still_matches = bool(
        filter_rows(
            [current],
            filters=criteria.get("filters"),
            keyword=criteria.get("keyword"),
            status=criteria.get("status"),
            list_fields=service.LIST_FIELDS,
        )
    )

    terminal_last = service.STATUS_ORDER[-1] if service.STATUS_ORDER else "已撤回"
    confirmed_status = "已确认"

    if current.get("status") == terminal_last:
        return {
            **base,
            "changes": changes,
            "still_matches": still_matches,
            "eligible": False,
            "code": "withdrawn",
            "outcome": "skipped",
            "handleable_under_credential": False,
            "can_handle_after_refresh": False,
            "message": f"候选 {label} 已撤回，不属于可核准范围。",
        }

    if current.get("status") == confirmed_status or cid in credential.get("approved_ids", []):
        return {
            **base,
            "changes": changes,
            "still_matches": still_matches,
            "eligible": False,
            "code": "already_confirmed",
            "outcome": "already_approved",
            "handleable_under_credential": False,
            "can_handle_after_refresh": False,
            "message": f"候选 {label} 已是「{confirmed_status}」状态或已由本凭证核准，无需重复办理。",
        }

    if changes:
        renewal = _renewal_info(changes)
        return {
            **base,
            "changes": changes,
            "renewal": renewal,
            "still_matches": still_matches,
            "eligible": False,
            "code": "late_renewal" if renewal else "changed_after_issue",
            "outcome": "skipped",
            "handleable_under_credential": False,
            "can_handle_after_refresh": bool(still_matches),
            "message": _change_message(label, changes, renewal),
            "guidance": (
                "请按值班人当前的筛选口径重新生成筛选处置凭证，再对新范围实际核准。"
                if still_matches
                else "该记录已不满足原筛选口径，需重新筛选并核对后再办理。"
            ),
        }

    if not still_matches:
        return {
            **base,
            "changes": {},
            "still_matches": False,
            "eligible": False,
            "code": "out_of_scope",
            "outcome": "skipped",
            "handleable_under_credential": False,
            "can_handle_after_refresh": False,
            "message": f"候选 {label} 当前数据已不满足凭证上的筛选口径，超出本凭证范围，不能按原凭证核准。",
            "guidance": "请使用当前筛选结果重新签发凭证。",
        }

    return {
        **base,
        "changes": {},
        "still_matches": True,
        "eligible": True,
        "code": "eligible",
        "outcome": "ready",
        "handleable_under_credential": True,
        "can_handle_after_refresh": True,
        "message": f"候选 {label} 与凭证签发时的候选一致，符合本凭证核准范围。",
    }


def inspect_credential(service: Any, token: str) -> dict[str, Any]:
    credential = scope_store.get(token)
    if credential is None:
        raise CredentialNotFound(token)
    checks = [evaluate_candidate(service, credential, candidate) for candidate in credential["candidates"]]
    summary = {
        "total": len(checks),
        "eligible": sum(1 for item in checks if item["eligible"]),
        "blocked": sum(1 for item in checks if item["outcome"] == "skipped" and item["code"] != "already_confirmed"),
        "already_approved": sum(1 for item in checks if item["outcome"] == "already_approved"),
    }
    return {"credential": credential, "checks": checks, "summary": summary}


def resolve_approve_action(service: Any, action: str | None) -> str | None:
    if action:
        if action not in service.ACTION_RULES:
            raise ValueError(f"动作「{action}」不属于{service.MODULE}可执行范围")
        return action
    if service.SCOPE_APPROVE_ACTION and service.SCOPE_APPROVE_ACTION in service.ACTION_RULES:
        return service.SCOPE_APPROVE_ACTION
    # 回退：取第一个把状态推进到「已确认」的业务动作（与各模块 ACTION_RULES 配置一致）。
    for rule_action, target in service.ACTION_RULES.items():
        if target == "已确认":
            return rule_action
    return None


def approve_credential(
    token: str,
    *,
    service: Any | None = None,
    action: str | None = None,
    operator: str | None = None,
    remark: str | None = None,
) -> dict[str, Any]:
    """按凭证范围实际核准：逐项复核，只办理仍具资格的候选。"""
    credential = scope_store.get(token)
    if credential is None:
        raise CredentialNotFound(token)

    if service is None:
        # 延迟导入，避免 app.services 包初始化阶段的循环导入。
        from app.services import service_for

        service = service_for(credential["module"])
    if service is None:
        raise ValueError(f"未知业务模块：{credential.get('module')}")

    chosen_action = resolve_approve_action(service, action)
    if chosen_action is None:
        raise ValueError(f"模块 {service.MODULE} 没有可用于凭证核准的动作")

    checks = [
        evaluate_candidate(service, credential, candidate)
        for candidate in credential["candidates"]
    ]

    approved: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    results = list(credential.get("results", []))
    operator = operator or credential.get("issued_by") or "值班人"

    for check, candidate in zip(checks, credential["candidates"]):
        cid = candidate.get("id")
        if check["outcome"] == "already_approved":
            skipped.append(check)
            results.append(
                {
                    "id": cid,
                    "登记编号": check.get("登记编号"),
                    "outcome": "already_approved",
                    "code": check["code"],
                    "message": check["message"],
                    "at": now_iso(),
                }
            )
            continue
        if not check["eligible"]:
            skipped.append(check)
            results.append(
                {
                    "id": cid,
                    "登记编号": check.get("登记编号"),
                    "outcome": "skipped",
                    "code": check["code"],
                    "message": check["message"],
                    "guidance": check.get("guidance"),
                    "changes": check.get("changes"),
                    "at": now_iso(),
                }
            )
            continue

        entry, message = service.run_action(cid, chosen_action)
        if entry is None:
            record = {
                "id": cid,
                "登记编号": check.get("登记编号"),
                "outcome": "failed",
                "code": "action_failed",
                "message": message,
                "at": now_iso(),
            }
            failed.append({**check, "message": message})
            results.append(record)
            continue

        record = {
            "id": cid,
            "登记编号": entry.get("登记编号"),
            "outcome": "approved",
            "code": "approved",
            "action": chosen_action,
            "operator": operator,
            "remark": remark,
            "message": message,
            "entry": entry,
            "at": now_iso(),
        }
        approved.append(record)
        results.append(record)
        if cid not in credential.setdefault("approved_ids", []):
            credential["approved_ids"].append(cid)

    credential["results"] = results
    credential["last_action"] = chosen_action
    credential["last_operator"] = operator
    credential["last_approved_at"] = now_iso()

    if failed:
        credential["state"] = "completed_with_errors"
    elif approved and skipped:
        credential["state"] = "partially_approved"
    elif approved and not skipped:
        credential["state"] = "approved"
    elif skipped:
        credential["state"] = "blocked"
    else:
        credential["state"] = "issued"

    scope_store.save(credential)

    return {
        "ok": not failed,
        "credential_id": token,
        "credentialId": token,
        "token": token,
        "id": token,
        "action": chosen_action,
        "operator": operator,
        "credential": credential,
        "checks": checks,
        "results": results,
        "approved": approved,
        "skipped": skipped,
        "failed": failed,
        "approved_ids": credential["approved_ids"],
        "summary": {
            "total": len(checks),
            "approved": len(approved),
            "skipped": len(skipped),
            "failed": len(failed),
            "approved_ids": credential["approved_ids"],
        },
        "message": _batch_message(len(approved), len(skipped), len(failed)),
    }


def _batch_message(approved: int, skipped: int, failed: int) -> str:
    if failed:
        return f"凭证批次核准完成：{approved} 项已核准，{skipped} 项跳过，{failed} 项失败。"
    if approved and skipped:
        return f"凭证批次核准完成：{approved} 项已按同一范围核准，{skipped} 项因凭证后变化或越界跳过（详见逐项说明）。"
    if approved:
        return f"凭证批次核准完成：{approved} 项候选全部核准。"
    if skipped:
        return f"凭证批次未执行核准：{skipped} 项候选均不满足原凭证办理条件，需按最新筛选重新签发凭证。"
    return "凭证范围内没有候选。"
