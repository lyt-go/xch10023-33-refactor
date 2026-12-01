"""筛选处置凭证服务入口（别名模块）。

核心编排与持久化在 :mod:`app.services.scope`；这里提供一个按模块分派的
``CredentialService`` 外观，方便领域代码或测试以
``CredentialService().issue("quarantine", ...)`` 的方式使用同一套口径。
"""
from __future__ import annotations

from typing import Any

from app.services import service_for
from app.services.scope import (
    CredentialNotFound,
    ScopeCredentialStore,
    approve_credential,
    inspect_credential,
    issue_credential,
    scope_store,
)

__all__ = [
    "CredentialService",
    "CredentialNotFound",
    "ScopeCredentialStore",
    "scope_store",
    "issue_credential",
    "inspect_credential",
    "approve_credential",
]


class CredentialService:
    """按模块 key 操作筛选处置凭证；所有方法都复用 scope 模块的共用实现。"""

    def __init__(self, module: str = "quarantine") -> None:
        self.module = module
        self.service = service_for(module)
        if self.service is None:
            raise ValueError(f"未知业务模块：{module}")

    def issue(self, **kwargs: Any) -> dict[str, Any]:
        kwargs.setdefault("source", "filter")
        return issue_credential(self.service, **kwargs)

    def get(self, token: str) -> dict[str, Any] | None:
        return scope_store.get(token)

    def inspect(self, token: str) -> dict[str, Any]:
        return inspect_credential(self.service, token)

    def approve(self, token: str, **kwargs: Any) -> dict[str, Any]:
        return approve_credential(token, service=self.service, **kwargs)

    def list(self, limit: int = 100) -> list[dict[str, Any]]:
        return scope_store.list_tokens(self.module, limit=limit)
