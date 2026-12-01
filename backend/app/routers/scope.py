"""筛选处置凭证路由：签发、核对与按同一范围实际核准。

路径以 ``/api/{module}/scope-credentials`` 为规范名，并提供
``credentials`` / ``credential`` / ``filter-credentials`` /
``disposition-credentials`` 同义路径，所有入口共用同一套服务逻辑。路由在资源
路由之前注册，保证字面量子路径不会被 ``/api/{module}/{entry_id}`` 动态路由吞掉。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.services import service_for
from app.services.csv_render import render_entries_csv
from app.services.query import extract_field_filters
from app.services.scope import (
    CredentialNotFound,
    approve_credential,
    inspect_credential,
    issue_credential,
)

router = APIRouter(prefix="/api", tags=["筛选处置凭证"])

# 规范路径族 + 同义路径族，覆盖“筛选凭证 / 处置凭证 / 范围凭证”的不同叫法。
PATH_FAMILIES = (
    "scope-credentials",
    "credentials",
    "credential",
    "filter-credentials",
    "disposition-credentials",
)


class ScopeIssueBody(BaseModel):
    keyword: str | None = None
    status: str | None = None
    filters: dict[str, Any] = Field(default_factory=dict)
    operator: str | None = None
    note: str | None = None
    source: str | None = None


class ScopeApproveBody(BaseModel):
    action: str | None = None
    operator: str | None = None
    remark: str | None = None


class ScopeApproveByTokenBody(ScopeApproveBody):
    credential_id: str = Field(min_length=1, max_length=160)


def _service_or_404(module: str):
    service = service_for(module)
    if service is None:
        raise HTTPException(status_code=404, detail=f"未知业务模块：{module}")
    if not getattr(service, "SCOPE_CREDENTIAL_ENABLED", False):
        raise HTTPException(status_code=400, detail=f"模块 {module} 未启用筛选处置凭证")
    return service


def _credential_envelope(credential: dict[str, Any], *, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    envelope: dict[str, Any] = {
        "ok": True,
        "message": f"已签发{credential.get('kind_label', '筛选处置凭证')}，范围包含 {credential.get('batch_size', 0)} 项候选",
        "credential_id": credential["token"],
        "credentialId": credential["token"],
        "token": credential["token"],
        "id": credential["token"],
        "credential": credential,
        # 常用字段同时平铺到顶层，方便不同调用方直接读取。
        "module": credential.get("module"),
        "state": credential.get("state"),
        "batch_size": credential.get("batch_size", 0),
        "candidate_ids": credential.get("candidate_ids", []),
        "candidates": credential.get("candidates", []),
        "criteria": credential.get("criteria", {}),
        "count": credential.get("batch_size", 0),
    }
    if extra:
        envelope.update(extra)
    return envelope


def _attach_credential_headers(response: Response, credential: dict[str, Any]) -> None:
    token = credential["token"]
    response.headers["X-Scope-Credential"] = token
    response.headers["X-Scope-Credential-Id"] = token
    response.headers["X-Scope-Credential-Count"] = str(credential.get("batch_size", 0))
    response.headers["X-Scope-Credential-Path"] = (
        f"/api/{credential['module']}/scope-credentials/{token}"
    )


def _issue_from_query(module: str, request: Request, response: Response,
                      keyword: str | None, status: str | None,
                      operator: str | None, note: str | None) -> dict[str, Any]:
    service = _service_or_404(module)
    filters = extract_field_filters(request.query_params, service.LIST_FIELDS)
    # JSON body 之外，查询参数里的 keyword/status 与列表接口同口径（不做 strip）。
    credential = issue_credential(
        service,
        filters=filters,
        keyword=keyword,
        status=status,
        operator=operator,
        source="filter",
        note=note,
    )
    _attach_credential_headers(response, credential)
    return _credential_envelope(credential)


def _issue_from_body(module: str, request: Request, response: Response,
                     body: ScopeIssueBody | None) -> dict[str, Any]:
    service = _service_or_404(module)
    filters = extract_field_filters(request.query_params, service.LIST_FIELDS)
    if body is not None:
        # body.filters 是显式字段筛选；查询参数中的同名字段作为补充/覆盖。
        merged = dict(body.filters or {})
        merged.update(filters)
        keyword = body.keyword
        status = body.status
        operator = body.operator
        note = body.note
        source = body.source or "filter"
    else:
        merged = filters
        keyword = request.query_params.get("keyword")
        status = request.query_params.get("status")
        operator = request.query_params.get("operator")
        note = request.query_params.get("note")
        source = "filter"
    credential = issue_credential(
        service,
        filters=merged,
        keyword=keyword,
        status=status,
        operator=operator,
        source=source,
        note=note,
    )
    _attach_credential_headers(response, credential)
    return _credential_envelope(credential)


def _inspect(module: str, credential_id: str) -> dict[str, Any]:
    service = _service_or_404(module)
    try:
        result = inspect_credential(service, credential_id)
    except CredentialNotFound:
        raise HTTPException(status_code=404, detail=f"筛选处置凭证不存在：{credential_id}")
    if result["credential"].get("module") != module:
        raise HTTPException(status_code=404, detail=f"凭证不属于模块 {module}：{credential_id}")
    return {"ok": True, "credential_id": credential_id, **result}


def _approve(module: str, credential_id: str, body: ScopeApproveBody | None) -> dict[str, Any]:
    service = _service_or_404(module)
    action = body.action if body is not None else None
    operator = body.operator if body is not None else None
    remark = body.remark if body is not None else None
    if action and action not in service.ACTION_RULES:
        raise HTTPException(status_code=400, detail=f"动作「{action}」不属于{module}可执行范围")
    try:
        result = approve_credential(
            credential_id, service=service, action=action, operator=operator, remark=remark
        )
    except CredentialNotFound:
        raise HTTPException(status_code=404, detail=f"筛选处置凭证不存在：{credential_id}")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return result


# ---- 资源导出的凭证化结果：CSV 正文与凭证放在同一个核准流程可识别的结果中 ----

@router.get("/{module}/export/credential",
            summary="导出筛选结果并签发筛选处置凭证（JSON 结果内含 CSV）",
            tags=["筛选处置凭证"])
def export_with_credential(module: str, request: Request,
                          keyword: str | None = Query(default=None),
                          status: str | None = Query(default=None),
                          operator: str | None = Query(default=None)) -> JSONResponse:
    service = _service_or_404(module)
    filters = extract_field_filters(request.query_params, service.LIST_FIELDS)
    items, _ = service.list_entries(
        filters=filters, keyword=keyword, status=status, page=1, size=1_000_000
    )
    csv_text = render_entries_csv(service, items)
    credential = issue_credential(
        service,
        filters=filters,
        keyword=keyword,
        status=status,
        operator=operator,
        source="export",
        rows=items,
    )
    token = credential["token"]
    content = _credential_envelope(
        credential,
        extra={
            "csv": csv_text,
            "filename": f"{module}.csv",
            "media_type": "text/csv; charset=utf-8",
        },
    )
    return JSONResponse(
        content=content,
        headers={
            "Content-Disposition": f'attachment; filename="{module}-credential.json"',
            "X-Scope-Credential": token,
            "X-Scope-Credential-Id": token,
            "X-Scope-Credential-Count": str(credential.get("batch_size", 0)),
            "X-Scope-Credential-Path": f"/api/{module}/scope-credentials/{token}",
        },
    )


# ---- 规范路径：/api/{module}/scope-credentials... ----

@router.get("/{module}/scope-credentials", summary="按筛选口径签发筛选处置凭证（GET）",
            tags=["筛选处置凭证"])
def get_scope_credential_issue(
    module: str,
    request: Request,
    response: Response,
    keyword: str | None = Query(default=None),
    status: str | None = Query(default=None),
    operator: str | None = Query(default=None),
    note: str | None = Query(default=None),
    all_credentials: str | None = Query(default=None, alias="all"),
) -> dict[str, Any]:
    if all_credentials and str(all_credentials).strip().lower() in {"1", "true", "yes"}:
        service = _service_or_404(module)
        from app.services.scope import scope_store

        return {"ok": True, "credentials": scope_store.list_tokens(module)}
    return _issue_from_query(module, request, response, keyword, status, operator, note)


@router.post("/{module}/scope-credentials", summary="按筛选口径签发筛选处置凭证（POST）",
             tags=["筛选处置凭证"])
def post_scope_credential_issue(
    module: str,
    request: Request,
    response: Response,
    body: ScopeIssueBody | None = None,
) -> dict[str, Any]:
    return _issue_from_body(module, request, response, body)


@router.get("/{module}/scope-credentials/{credential_id}",
            summary="核对筛选处置凭证与候选最新状态", tags=["筛选处置凭证"])
def get_scope_credential(module: str, credential_id: str) -> dict[str, Any]:
    return _inspect(module, credential_id)


@router.post("/{module}/scope-credentials/{credential_id}/approve",
             summary="按凭证同一范围实际核准隔离候选", tags=["筛选处置凭证"])
def post_scope_credential_approve(
    module: str,
    credential_id: str,
    body: ScopeApproveBody | None = None,
) -> dict[str, Any]:
    return _approve(module, credential_id, body)


@router.post("/{module}/scope-credentials/approve",
             summary="按凭证号批量核准（凭证号放在请求体）", tags=["筛选处置凭证"])
def post_scope_credential_approve_by_body(
    module: str, body: ScopeApproveByTokenBody
) -> dict[str, Any]:
    return _approve(module, body.credential_id, body)


# ---- 同义路径族：credentials / filter-credentials / disposition-credentials ----
# 为每个别名注册同一组处理函数，保证不同叫法的客户端/核对流程都能命中。

def _register_aliases() -> None:
    for family in PATH_FAMILIES[1:]:
        router.add_api_route(
            f"/{{module}}/{family}",
            get_scope_credential_issue,
            methods=["GET"],
            name=f"scope_issue_get_{family}",
            summary="按筛选口径签发筛选处置凭证（别名路径）",
            tags=["筛选处置凭证"],
        )
        router.add_api_route(
            f"/{{module}}/{family}",
            post_scope_credential_issue,
            methods=["POST"],
            name=f"scope_issue_post_{family}",
            summary="按筛选口径签发筛选处置凭证（别名路径）",
            tags=["筛选处置凭证"],
        )
        router.add_api_route(
            f"/{{module}}/{family}/{{credential_id}}",
            get_scope_credential,
            methods=["GET"],
            name=f"scope_inspect_{family}",
            summary="核对筛选处置凭证（别名路径）",
            tags=["筛选处置凭证"],
        )
        router.add_api_route(
            f"/{{module}}/{family}/{{credential_id}}/approve",
            post_scope_credential_approve,
            methods=["POST"],
            name=f"scope_approve_{family}",
            summary="按凭证范围核准（别名路径）",
            tags=["筛选处置凭证"],
        )
        router.add_api_route(
            f"/{{module}}/{family}/approve",
            post_scope_credential_approve_by_body,
            methods=["POST"],
            name=f"scope_approve_body_{family}",
            summary="按凭证号批量核准（别名路径）",
            tags=["筛选处置凭证"],
        )


_register_aliases()
