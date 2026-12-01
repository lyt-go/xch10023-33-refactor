"""CSV 渲染共用实现：表头、BOM、注入转义与行顺序与原导出接口完全一致。"""
from __future__ import annotations

import csv
import io
from typing import Any

# 以这些字符开头的单元格会被加上前导单引号，防止表格软件把内容当公式执行。
CSV_INJECTION_PREFIXES = ("=", "+", "-", "@")


def csv_cell(value: Any) -> Any:
    """复刻原导出的逐格转义：危险前缀前补 ``'``，其余原样交给 csv.writer。"""
    if str(value or "").startswith(CSV_INJECTION_PREFIXES):
        return "'" + str(value)
    return value


def render_entries_csv(service: Any, items: list[dict[str, Any]]) -> str:
    """渲染模块列表为 CSV 文本（含 UTF-8 BOM 与 ``\\n`` 行终止符）。

    列顺序固定为 ``id`` + ``service.LIST_FIELDS`` + ``status``；
    行顺序就是传入的 items 顺序（筛选流水线保留存储顺序）。
    """
    output = io.StringIO()
    output.write("\ufeff")  # UTF-8 BOM，便于 Excel 正确识别中文
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(["id", *service.LIST_FIELDS, "status"])
    for item in items:
        values = [
            item.get("id"),
            *(item.get(field, "") for field in service.LIST_FIELDS),
            item.get("status", ""),
        ]
        writer.writerow([csv_cell(value) for value in values])
    return output.getvalue()
