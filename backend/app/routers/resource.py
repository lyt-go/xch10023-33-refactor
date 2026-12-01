"""统一资源接口：查询、导出、登记和动作按模块 key 分派到领域服务。

列表与 CSV 导出的筛选参数提取、谓词口径和 CSV 渲染分别收拢到
``app.services.query`` 与 ``app.services.csv_render``，两个入口共用同一实现；
导出还可以携带/签发“筛选处置凭证”，凭证号通过响应头交给核准流程识别，
CSV 正文的字段、转义和排序保持不变。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse

from app.schemas import ActionPayload, ActionResult, EntryPayload, PageResult
from app.services import service_for
from app.services.csv_render import render_entries_csv
from app.services.query import extract_field_filters
from app.services.scope import scope_store

router = APIRouter(prefix="/api", tags=["业务资源"])

# 这些查询参数用于在导出时关联或签发筛选处置凭证，不属于任何 LIST_FIELDS，
# 因此不会进入字段筛选口径。
CREDENTIAL_ISSUE_FLAGS = {"issue_credential", "with_credential", "include_credential", "scope_credential"}
CREDENTIAL_TOKEN_KEYS = ("credential_id", "credential")
TRUTHY = {"1", "true", "yes", "on", "issue", "new", "create"}


def require_service(module: str):
    service = service_for(module)
    if service is None:
        raise HTTPException(status_code=404, detail=f"未知业务模块：{module}")
    return service


def credential_intent(query_params) -> tuple[bool, str | None]:
    """解析导出请求上的凭证意图，返回 (是否当场签发, 关联的既有凭证号)。"""
    for key in CREDENTIAL_ISSUE_FLAGS:
        value = query_params.get(key)
        if value is not None and str(value).strip().lower() in TRUTHY:
            return True, None
    for key in CREDENTIAL_TOKEN_KEYS:
        value = query_params.get(key)
        if value is None:
            continue
        text = str(value).strip()
        if not text:
            continue
        if text.lower() in TRUTHY:
            return True, None
        return False, text
    return False, None


@router.get("/{module}", response_model=PageResult[dict])
def list_entries(
    module: str,
    request: Request,
    response: Response,
    keyword: str | None = Query(default=None),
    status: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=200),
) -> PageResult[dict]:
    service = require_service(module)
    # 与导出共用同一条参数提取口径（只收 LIST_FIELDS 且非空的字段筛选）。
    filters = extract_field_filters(request.query_params, service.LIST_FIELDS)
    items, total = service.list_entries(
        filters=filters, keyword=keyword, status=status, page=page, size=size)
    result = PageResult(items=items, total=total, page=page, size=size)

    # 可选的筛选处置凭证：默认列表响应与历史完全一致；仅当请求显式携带
    # 凭证意图（如 ?issue_credential=1 或 ?credential=<凭证号>）时，
    # 才按“完整筛选结果”签发/关联凭证并通过响应头回传凭证号。
    issue_now, credential_token = credential_intent(request.query_params)
    credential = None
    if issue_now and getattr(service, "SCOPE_CREDENTIAL_ENABLED", False):
        credential = service.issue_scope_credential(
            filters=filters, keyword=keyword, status=status, source="list"
        )
        credential_token = credential["token"]
    elif credential_token and getattr(service, "SCOPE_CREDENTIAL_ENABLED", False):
        credential = scope_store.get(credential_token)
        if credential is None or credential.get("module") != module:
            raise HTTPException(
                status_code=404,
                detail=f"筛选处置凭证不存在或不属于模块 {module}：{credential_token}",
            )
    if credential_token and credential is not None:
        response.headers["X-Scope-Credential"] = credential_token
        response.headers["X-Scope-Credential-Id"] = credential_token
        response.headers["X-Scope-Credential-Count"] = str(credential.get("batch_size", total))
        response.headers["X-Scope-Credential-Path"] = f"/api/{module}/scope-credentials/{credential_token}"

    return result


@router.get("/{module}/export")
def export_entries(
    module: str,
    request: Request,
    keyword: str | None = Query(default=None),
    status: str | None = Query(default=None),
) -> StreamingResponse:
    service = require_service(module)
    filters = extract_field_filters(request.query_params, service.LIST_FIELDS)
    # 导出沿用历史分页上限：一次取全量（1_000_000），排序由筛选流水线保留。
    items, _ = service.list_entries(
        filters=filters, keyword=keyword, status=status, page=1, size=1_000_000)
    csv_text = render_entries_csv(service, items)

    headers: dict[str, str] = {
        "Content-Disposition": f'attachment; filename="{module}.csv"',
    }

    # 筛选处置凭证：默认导出与历史完全一致（不带凭证头、不产生凭证）；
    # 仅对启用了凭证能力的模块（当前为 quarantine），在显式要求时按本次导出
    # 的同一口径与同一批行签发，或关联已有凭证并回传凭证号。
    credential_enabled = bool(getattr(service, "SCOPE_CREDENTIAL_ENABLED", False))
    issue_now, credential_token = credential_intent(request.query_params)
    credential = None
    if credential_enabled and issue_now:
        credential = service.issue_scope_credential(
            filters=filters,
            keyword=keyword,
            status=status,
            source="export",
            rows=items,
        )
        credential_token = credential["token"]
    elif credential_enabled and credential_token:
        credential = scope_store.get(credential_token)
        if credential is None or credential.get("module") != module:
            raise HTTPException(
                status_code=404,
                detail=f"筛选处置凭证不存在或不属于模块 {module}：{credential_token}",
            )

    if credential is not None and credential_token:
        headers["X-Scope-Credential"] = credential_token
        headers["X-Scope-Credential-Id"] = credential_token
        headers["X-Scope-Credential-Path"] = f"/api/{module}/scope-credentials/{credential_token}"
        headers["X-Scope-Credential-Count"] = str(credential.get("batch_size", len(items)))

    return StreamingResponse(
        iter([csv_text]), media_type="text/csv; charset=utf-8", headers=headers,
    )


@router.get("/{module}/{entry_id}", response_model=dict)
def get_entry(module: str, entry_id: int) -> dict[str, Any]:
    service = require_service(module)
    entry = service.get_entry(entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"{service.ENTITY} {entry_id} 不存在或已归档")
    return entry


@router.post("/{module}", response_model=ActionResult)
def create_entry(module: str, payload: EntryPayload) -> ActionResult:
    service = require_service(module)
    entry, missing = service.create_entry(payload.values)
    if missing:
        return ActionResult(ok=False, message=f"缺少必填字段：{'、'.join(missing)}")
    return ActionResult(ok=True, message=f"{service.ENTITY}已登记", entry=entry)


@router.post("/{module}/{entry_id}/actions", response_model=ActionResult)
def run_action(module: str, entry_id: int, payload: ActionPayload) -> ActionResult:
    service = require_service(module)
    entry, message = service.run_action(entry_id, payload.action.strip())
    return ActionResult(ok=entry is not None, message=message, entry=entry)
