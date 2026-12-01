"""列表与 CSV 导出共用的筛选口径。

历史上资源路由的列表接口与导出接口各自从查询参数里提取一遍字段筛选，
再由基类 ``list_entries`` 执行同一套谓词。这里把“参数提取 + 谓词流水线”
收拢为唯一实现，两个入口（以及筛选处置凭证）都走同一口径，避免行为漂移。

语义严格保持重构前行为：

* 字段筛选只接受服务 ``LIST_FIELDS`` 中声明的列；参数值 ``strip()`` 后为空则忽略；
* 字段筛选与关键词都是大小写不敏感的“包含”匹配；
* ``keyword`` 只匹配 ``LIST_FIELDS[0]``（历史行为，不扩大到全部列）；
* ``status`` 为精确相等匹配；
* 全程保持存储顺序，不做额外排序（CSV 排序因此不变）。
"""
from __future__ import annotations

from typing import Any, Mapping


def extract_field_filters(
    query_params: Mapping[str, Any], list_fields: list[str]
) -> dict[str, str]:
    """从查询参数中提取列表字段筛选。

    与原路由内联逻辑逐行对应：键必须属于 ``LIST_FIELDS``，值去掉首尾空白后
    非空才收录。``QueryParams.items()`` 对重复键取最后一个值，这里沿用。
    """
    allowed = set(list_fields)
    filters: dict[str, str] = {}
    for key, value in query_params.items():
        if key in allowed and value is not None:
            text = str(value).strip()
            if text:
                filters[key] = text
    return filters


def filter_rows(
    rows: list[dict[str, Any]],
    *,
    filters: dict[str, str] | None = None,
    keyword: str | None = None,
    status: str | None = None,
    list_fields: list[str],
) -> list[dict[str, Any]]:
    """按统一筛选口径过滤行，返回新列表但保留行对象与原始顺序。"""
    result = list(rows)

    # 1) 声明字段的大小写不敏感包含匹配（基类还会再校验一次字段归属）。
    for field, expected in (filters or {}).items():
        if field not in list_fields:
            continue
        needle = expected.casefold()
        result = [
            row for row in result
            if needle in str(row.get(field, "")).casefold()
        ]

    # 2) 关键词固定匹配第一个列表字段——这是既有契约，不要改成全字段搜索。
    if keyword and list_fields:
        field = list_fields[0]
        needle = keyword.casefold()
        result = [
            row for row in result
            if needle in str(row.get(field, "")).casefold()
        ]

    # 3) 状态精确匹配。
    if status:
        result = [row for row in result if row.get("status") == status]

    return result


def apply_pagination(rows: list[dict[str, Any]], page: int, size: int) -> list[dict[str, Any]]:
    """分页切片，语义与原基类一致（page 从 1 开始）。"""
    start = (page - 1) * size
    return rows[start:start + size]
