"""隔离清单筛选口径收拢 + 筛选处置凭证（I33/I34 场景）契约测试。

覆盖三层：
1. 共用筛选/CSV 口径与重构前行为逐字一致（关键词仅命中首列、状态精确、
   分页切片、存储顺序、CSV BOM/表头/转义/行终止符）；
2. 凭证服务层：凭证追到签发当时候选快照，I34 迟到续期后被识别为变化项并
   跳过，只有 I33 被核准；重新按最新口径签发凭证后 I34 仍可办理；
3. 端到端 HTTP：拉起真实 uvicorn（临时数据库 + 随机端口），按任务叙述
   走一遍“筛选 → 凭证 → I34 续期 → 无凭证列表/导出 → 核对 → 凭证核准 →
   旧接口仍可用”的完整序列，并校验别名路径与错误码。
"""
from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from urllib import error as urlerror
from urllib import request as urlrequest
from urllib.parse import urlencode

BACKEND_DIR = Path(__file__).resolve().parents[1]

from app.services import service_for  # noqa: E402
from app.services.csv_render import render_entries_csv  # noqa: E402
from app.services.query import extract_field_filters, filter_rows  # noqa: E402
from app.services.scope import CredentialNotFound, ScopeCredentialStore  # noqa: E402
from app.store import store  # noqa: E402


def http_request(method, url, body=None, headers=None, timeout=15):
    """仅用标准库的 HTTP 调用，返回 (status, headers_lower, body_bytes)。"""
    data = None
    hdrs = dict(headers or {})
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urlrequest.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urlrequest.urlopen(req, timeout=timeout) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urlerror.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read()


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class IsolatedStoreCase(unittest.TestCase):
    """每个用例把全局 store 单例切到临时 sqlite 并重建种子，结束后还原路径。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self._orig_path = store.path
        store.path = self.tmp / "workbench.sqlite3"
        store.initialize()
        self.service = service_for("quarantine")

    def tearDown(self):
        store.path = self._orig_path
        self._tmp.cleanup()

    def create_quarantine(self, code, deadline, version="v1", post="隔离处置岗",
                          reason=None, note="批次候选", message_code=None):
        entry, missing = self.service.create_entry(
            {
                "拒绝原因": reason or f"{code} 即将超期的隔离",
                "报文编号": message_code or f"MSG-{code}",
                "处置时限": deadline,
                "登记编号": code,
                "负责人": post,
                "生效版本": version,
                "附注": note,
            }
        )
        self.assertFalse(missing, f"缺少必填字段：{missing}")
        return entry

    def renew_i34(self, deadline="2026-12-05 18:00", version="v2", note="迟到续期"):
        """模拟值班期间 I34 的迟到续期：在写事务内原地延长时限并换版。"""
        with store.edit("quarantine"):
            for row in store.rows("quarantine"):
                if row.get("登记编号") == "I34":
                    row["处置时限"] = deadline
                    row["生效版本"] = version
                    row["附注"] = note


class SharedFilterAndCsvTests(IsolatedStoreCase):
    def test_extract_field_filters_keeps_historical_rules(self):
        filters = extract_field_filters(
            {
                "负责人": "  隔离处置岗  ",
                "登记编号": "I3",
                "未知字段": "不会被收",
                "附注": "   ",
                "status": "已确认",
            },
            self.service.LIST_FIELDS,
        )
        self.assertEqual(filters, {"负责人": "隔离处置岗", "登记编号": "I3"})

    def test_filter_pipeline_semantics_and_order(self):
        # 注意：keyword 只搜第一个列表字段（拒绝原因），所以这些行的拒绝原因
        # 刻意不含登记编号，用来证明编号不会被关键词搜到。
        self.create_quarantine("I33", "2026-12-01 23:30", reason="第一批即将超期的隔离")
        self.create_quarantine("I34", "2026-12-01 18:00", reason="第一批即将超期的隔离")
        self.create_quarantine("I99", "2026-12-10 09:00", post="其他岗位", reason="其他岗位例行记录")

        # 字段筛选：大小写不敏感包含 + 保持存储顺序（id 升序）。
        items, total = self.service.list_entries(
            filters={"登记编号": "i3"}, page=1, size=20
        )
        self.assertEqual(total, 2)
        self.assertEqual([row["登记编号"] for row in items], ["I33", "I34"])

        # 岗位（负责人列）筛选同样走共用口径。
        items, total = self.service.list_entries(filters={"负责人": "岗"})
        self.assertEqual(total, 3)  # 隔离处置岗 + 其他岗位都包含“岗”
        self.assertEqual([row["id"] for row in items], [4, 5, 6])

        # 关键词只匹配 LIST_FIELDS[0]（拒绝原因），不会搜登记编号/报文编号。
        items, total = self.service.list_entries(keyword="I33")
        self.assertEqual(total, 0)
        items, total = self.service.list_entries(keyword="即将超期")
        self.assertEqual(total, 2)
        self.assertTrue(all("即将超期" in row["拒绝原因"] for row in items))
        items, total = self.service.list_entries(keyword="第一批")
        self.assertEqual(total, 2)

        # 关键词大小写不敏感（命中首列中的 ASCII 文本）。
        self.create_quarantine("K1", "2026-12-02 09:00", reason="URGENT review")
        items, total = self.service.list_entries(keyword="urgent")
        self.assertEqual(total, 1)
        self.assertEqual(items[0]["登记编号"], "K1")

        # 状态精确匹配；分页切片语义不变。（种子里 id=3 本来就是“已确认”。）
        entry = self.service.get_entry(4)
        self.assertIsNotNone(entry)
        action_entry, message = self.service.run_action(4, "核准处置")
        self.assertIsNotNone(action_entry, message)
        items, total = self.service.list_entries(status="已确认")
        self.assertEqual(total, 2)
        self.assertEqual([row["id"] for row in items], [3, 4])
        items, total = self.service.list_entries(filters={"登记编号": "I3"}, page=1, size=1)
        self.assertEqual((total, len(items), items[0]["登记编号"]), (2, 1, "I33"))
        items, _ = self.service.list_entries(filters={"登记编号": "I3"}, page=2, size=1)
        self.assertEqual(items[0]["登记编号"], "I34")

        # 直接调用共用流水线与服务方法结果一致。
        rows = store.rows("quarantine")
        direct = filter_rows(
            rows, filters={"登记编号": "I3"}, list_fields=self.service.LIST_FIELDS
        )
        self.assertEqual([row["id"] for row in direct], [4, 5])
        self.assertIsNot(entry, None)

    def test_csv_render_matches_legacy_bytes(self):
        entry, missing = self.service.create_entry(
            {
                "拒绝原因": "=1+1",
                "报文编号": "-MSG",
                "处置时限": "2026-12-01",
                "登记编号": "@I1",
                "负责人": "岗",
                "生效版本": "v1",
                "附注": "+note",
            }
        )
        self.assertFalse(missing)
        csv_text = render_entries_csv(self.service, [entry])
        expected = (
            "\ufeffid,拒绝原因,报文编号,处置时限,登记编号,负责人,生效版本,附注,status\n"
            "4,'=1+1,'-MSG,2026-12-01,'@I1,岗,v1,'+note,草稿\n"
        )
        self.assertEqual(csv_text, expected)
        self.assertTrue(csv_text.startswith("\ufeff"))  # BOM
        self.assertIn("\n", csv_text)
        self.assertNotIn("\r", csv_text)  # 行终止符固定为 \n


class CredentialServiceScenarioTests(IsolatedStoreCase):
    def test_credential_trace_and_renewal_gate(self):
        i33 = self.create_quarantine("I33", "2026-12-01 23:30")
        i34 = self.create_quarantine("I34", "2026-12-01 18:00")
        self.create_quarantine("I99", "2026-12-10 09:00", post="其他岗位")
        filters = {"负责人": "隔离处置岗", "登记编号": "I3"}

        credential = self.service.issue_scope_credential(filters=filters, operator="值班人-小王")
        token = credential["token"]
        self.assertTrue(token.startswith("SC-QUARANTINE-"))
        self.assertEqual(credential["candidate_ids"], [i33["id"], i34["id"]])
        # 快照保留续期前的处置时限与版本。
        snap_i34 = credential["candidates"][1]["snapshot"]
        self.assertEqual(snap_i34["处置时限"], "2026-12-01 18:00")
        self.assertEqual(snap_i34["生效版本"], "v1")
        # 凭证已持久化，新的存储实例也能追到同一批结果。
        self.assertEqual(ScopeCredentialStore().get(token)["candidate_ids"], [4, 5])

        # I34 迟到续期。
        self.renew_i34()

        inspection = self.service.inspect_scope_credential(token)
        by_code = {item["登记编号"]: item for item in inspection["checks"]}
        self.assertTrue(by_code["I33"]["eligible"])
        i34_check = by_code["I34"]
        self.assertFalse(i34_check["eligible"])
        self.assertEqual(i34_check["code"], "late_renewal")
        self.assertFalse(i34_check["handleable_under_credential"])
        # 稳定筛选字段未变，按最新口径重新签发后仍可办。
        self.assertTrue(i34_check["can_handle_after_refresh"])
        self.assertIn("续期", i34_check["message"])
        self.assertIn("2026-12-01 18:00", i34_check["message"])
        self.assertIn("2026-12-05 18:00", i34_check["message"])
        self.assertEqual(inspection["summary"], {"total": 2, "eligible": 1, "blocked": 1, "already_approved": 0})

        # 用原凭证实际核准：只核准 I33，绝不误核准续期的 I34。
        result = self.service.approve_scope_credential(token, operator="值班人-小王")
        self.assertTrue(result["ok"])
        self.assertEqual(result["summary"]["approved"], 1)
        self.assertEqual(result["summary"]["skipped"], 1)
        self.assertEqual([r["登记编号"] for r in result["approved"]], ["I33"])
        self.assertEqual(result["approved"][0]["action"], "核准处置")
        self.assertEqual(
            [(r["登记编号"], r["code"]) for r in result["skipped"]],
            [("I34", "late_renewal")],
        )
        self.assertEqual(store.find("quarantine", i33["id"])["status"], "已确认")
        i34_now = store.find("quarantine", i34["id"])
        self.assertEqual(i34_now["status"], "草稿")
        self.assertEqual(i34_now["处置时限"], "2026-12-05 18:00")

        # 凭证状态与核准记录落库。
        saved = ScopeCredentialStore().get(token)
        self.assertEqual(saved["state"], "partially_approved")
        self.assertEqual(saved["approved_ids"], [i33["id"]])

        # 重复使用同一凭证：I33 已确认不重复办理，I34 仍被拦截。
        again = self.service.approve_scope_credential(token)
        self.assertEqual(again["summary"]["approved"], 0)
        codes = {(s["登记编号"], s["code"]) for s in again["skipped"]}
        self.assertIn(("I33", "already_confirmed"), codes)
        self.assertIn(("I34", "late_renewal"), codes)

        # 未知凭证号。
        with self.assertRaises(CredentialNotFound):
            self.service.inspect_scope_credential("SC-QUARANTINE-MISSING")

    def test_plain_field_drift_blocks_without_renewal(self):
        self.create_quarantine("I77", "2026-12-02 09:00")
        credential = self.service.issue_scope_credential(filters={"登记编号": "I77"})
        with store.edit("quarantine"):
            for row in store.rows("quarantine"):
                if row.get("登记编号") == "I77":
                    row["附注"] = "值班备注被改动"
        result = self.service.approve_scope_credential(credential["token"])
        self.assertEqual(result["summary"]["approved"], 0)
        self.assertEqual(result["skipped"][0]["code"], "changed_after_issue")
        self.assertEqual(store.find("quarantine", 4)["status"], "草稿")

    def test_fresh_credential_after_renewal_can_approve_i34(self):
        """变化项并非永远不能办：按最新筛选重新签发凭证后可按新范围核准。"""
        self.create_quarantine("I34", "2026-12-01 18:00")
        old = self.service.issue_scope_credential(filters={"登记编号": "I34"})
        self.renew_i34()
        blocked = self.service.approve_scope_credential(old["token"])
        self.assertEqual(blocked["summary"]["approved"], 0)

        fresh = self.service.issue_scope_credential(filters={"登记编号": "I34"})
        self.assertEqual(fresh["candidates"][0]["snapshot"]["处置时限"], "2026-12-05 18:00")
        result = self.service.approve_scope_credential(fresh["token"])
        self.assertEqual(result["summary"]["approved"], 1)
        self.assertEqual(store.find("quarantine", 4)["status"], "已确认")


class HttpScenarioTests(unittest.TestCase):
    """拉起真实 uvicorn，走任务叙述的完整 HTTP 序列。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db_path = self.tmp / "server-workbench.sqlite3"
        self.log_path = self.tmp / "uvicorn.log"
        self.log_file = self.log_path.open("wb")
        self.port = free_port()
        env = {**os.environ, "WORKBENCH_DB": str(self.db_path)}
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app",
             "--host", "127.0.0.1", "--port", str(self.port)],
            cwd=str(BACKEND_DIR),
            env=env,
            stdout=self.log_file,
            stderr=subprocess.STDOUT,
        )
        self.base = f"http://127.0.0.1:{self.port}"
        self.addCleanup(self._stop_server)
        self._wait_healthy()

    def _stop_server(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=8)
        self.log_file.close()
        self._tmp.cleanup()

    def _wait_healthy(self):
        deadline = time.time() + 45
        while time.time() < deadline:
            if self.proc.poll() is not None:
                self.fail("uvicorn 提前退出：\n" + self.log_path.read_text(errors="replace")[-4000:])
            try:
                status, _, body = http_request("GET", self.base + "/api/health", timeout=3)
                if status == 200 and json.loads(body).get("ok"):
                    return
            except Exception:
                pass
            time.sleep(0.4)
        self.fail("uvicorn 未在超时内就绪：\n" + self.log_path.read_text(errors="replace")[-4000:])

    def _create(self, code, deadline):
        status, _, body = http_request(
            "POST", self.base + "/api/quarantine",
            {"values": {
                "拒绝原因": f"{code} 即将超期的隔离", "报文编号": f"MSG-{code}",
                "处置时限": deadline, "登记编号": code, "负责人": "隔离处置岗",
                "生效版本": "v1", "附注": "同岗位批次",
            }},
        )
        self.assertEqual(status, 200, body)
        data = json.loads(body)
        self.assertTrue(data["ok"], body)
        return data["entry"]

    def _renew_i34_directly(self):
        """直接改服务端使用的 sqlite，模拟凭证签发之后发生的迟到续期。"""
        conn = sqlite3.connect(self.db_path)
        try:
            raw = conn.execute(
                "SELECT records FROM modules WHERE name='quarantine'"
            ).fetchone()[0]
            records = json.loads(raw)
            for row in records:
                if row.get("登记编号") == "I34":
                    row["处置时限"] = "2026-12-05 18:00"
                    row["生效版本"] = "v2"
                    row["附注"] = "迟到续期"
            conn.execute(
                "UPDATE modules SET records=? WHERE name='quarantine'",
                (json.dumps(records, ensure_ascii=False),),
            )
            conn.commit()
        finally:
            conn.close()

    def test_full_narrative(self):
        i33 = self._create("I33", "2026-12-01 23:30")
        i34 = self._create("I34", "2026-12-01 18:00")
        # I99 属于其他岗位，不应进入这批候选。
        status, _, body = http_request(
            "POST", self.base + "/api/quarantine",
            {"values": {
                "拒绝原因": "其他岗位", "报文编号": "MSG-I99", "处置时限": "2026-12-10 09:00",
                "登记编号": "I99", "负责人": "其他岗位", "生效版本": "v1", "附注": "干扰项",
            }},
        )
        self.assertEqual(status, 200)
        i99 = json.loads(body)["entry"]

        q = urlencode({"负责人": "隔离处置岗", "登记编号": "I3"})

        # 1) 原筛选列表：关键词/状态/分页语义不变，筛出 I33、I34 两项。
        status, _, body = http_request("GET", f"{self.base}/api/quarantine?{q}")
        self.assertEqual(status, 200, body)
        listing = json.loads(body)
        self.assertEqual(listing["total"], 2)
        self.assertEqual({row["登记编号"] for row in listing["items"]}, {"I33", "I34"})

        status, _, body = http_request("GET", f"{self.base}/api/quarantine?{q}&page=1&size=1")
        page_one = json.loads(body)
        self.assertEqual((page_one["total"], page_one["page"], page_one["size"], len(page_one["items"])),
                         (2, 1, 1, 1))

        # 2) 用同一筛选口径签发筛选处置凭证（续期前的当时候选快照）。
        status, headers, body = http_request(
            "GET", f"{self.base}/api/quarantine/scope-credentials?{q}",
        )
        self.assertEqual(status, 200, body)
        credential = json.loads(body)
        token = credential["credential_id"]
        self.assertEqual(headers.get("x-scope-credential"), token)
        self.assertEqual(credential["candidate_ids"], [i33["id"], i34["id"]])
        self.assertEqual(
            credential["credential"]["candidates"][1]["snapshot"]["处置时限"],
            "2026-12-01 18:00",
        )

        # 列表接口的可选凭证头：默认响应体契约不变，仅多回传凭证号头。
        status, headers, body = http_request(
            "GET", f"{self.base}/api/quarantine?{q}&issue_credential=1",
        )
        self.assertEqual(status, 200, body)
        listed_with_cred = json.loads(body)
        self.assertEqual(set(listed_with_cred.keys()), {"items", "total", "page", "size"})
        self.assertTrue(headers.get("x-scope-credential", "").startswith("SC-QUARANTINE-"))

        # 3) 筛出之后、导出拿到之前，I34 迟到续期。
        self._renew_i34_directly()

        # 4) 同时访问无凭证的原筛选和导出：旧接口按自己的参数工作，
        #    列表/CSV 反映最新数据，CSV 字段/转义/排序保持不变，且不带凭证头。
        status, _, body = http_request("GET", f"{self.base}/api/quarantine?{q}")
        self.assertEqual(status, 200)
        fresh_list = json.loads(body)
        self.assertEqual(fresh_list["total"], 2)
        i34_row = next(row for row in fresh_list["items"] if row["登记编号"] == "I34")
        self.assertEqual((i34_row["处置时限"], i34_row["生效版本"]), ("2026-12-05 18:00", "v2"))

        status, headers, csv_bytes = http_request("GET", f"{self.base}/api/quarantine/export?{q}")
        self.assertEqual(status, 200)
        self.assertIn("text/csv", headers.get("content-type", ""))
        self.assertEqual(headers.get("content-disposition"),
                         'attachment; filename="quarantine.csv"')
        self.assertNotIn("x-scope-credential", headers)
        self.assertTrue(csv_bytes.startswith("\ufeff".encode("utf-8")))
        csv_text = csv_bytes.decode("utf-8-sig")
        lines = csv_text.splitlines()
        self.assertEqual(
            lines[0],
            "id,拒绝原因,报文编号,处置时限,登记编号,负责人,生效版本,附注,status",
        )
        self.assertEqual(len(lines), 3)  # 表头 + I33 + I34，顺序与筛选一致
        self.assertIn("2026-12-05 18:00", lines[2])
        self.assertIn("迟到续期", lines[2])
        self.assertIn("I33", lines[1])

        # 4b) 资源导出显式要求凭证时：CSV 正文不变，凭证号经响应头交给核准流程。
        status, headers, flagged_csv = http_request(
            "GET", f"{self.base}/api/quarantine/export?{q}&issue_credential=1"
        )
        self.assertEqual(status, 200)
        flagged_token = headers.get("x-scope-credential", "")
        self.assertTrue(flagged_token.startswith("SC-QUARANTINE-"))
        self.assertEqual(flagged_csv.decode("utf-8-sig").splitlines(), lines)
        status, _, body = http_request(
            "GET", f"{self.base}/api/quarantine/scope-credentials/{flagged_token}"
        )
        self.assertEqual(status, 200, body)

        # 4c) 未启用凭证能力的模块（如 endpoint）即使带凭证参数，导出仍保持旧行为。
        status, headers, other_csv = http_request(
            "GET", f"{self.base}/api/endpoint/export?issue_credential=1&credential=BOGUS"
        )
        self.assertEqual(status, 200, other_csv[:200])
        self.assertNotIn("x-scope-credential", headers)
        self.assertTrue(other_csv.startswith("\ufeff".encode("utf-8")))

        # 5) 核对凭证：范围可追到当时两项；I34 标注续期变化且不可按旧凭证办理。
        status, _, body = http_request(
            "GET", f"{self.base}/api/quarantine/scope-credentials/{token}",
        )
        self.assertEqual(status, 200, body)
        inspection = json.loads(body)
        checks = {c["登记编号"]: c for c in inspection["checks"]}
        self.assertTrue(checks["I33"]["eligible"])
        self.assertEqual(checks["I34"]["code"], "late_renewal")
        self.assertFalse(checks["I34"]["eligible"])
        self.assertIn("续期", checks["I34"]["message"])

        # 6) 用新核准凭证按同一范围实际核准：I33 核准，I34 不被误核准。
        status, _, body = http_request(
            "POST", f"{self.base}/api/quarantine/scope-credentials/{token}/approve",
            body={},
        )
        self.assertEqual(status, 200, body)
        approval = json.loads(body)
        self.assertTrue(approval["ok"], body)
        self.assertEqual(approval["summary"]["approved"], 1)
        self.assertEqual(approval["summary"]["skipped"], 1)
        self.assertEqual(approval["approved"][0]["登记编号"], "I33")
        self.assertEqual(approval["skipped"][0]["登记编号"], "I34")
        self.assertEqual(approval["skipped"][0]["code"], "late_renewal")

        status, _, body = http_request("GET", f"{self.base}/api/quarantine/{i33['id']}")
        self.assertEqual(json.loads(body)["status"], "已确认")
        status, _, body = http_request("GET", f"{self.base}/api/quarantine/{i34['id']}")
        i34_after = json.loads(body)
        self.assertEqual(i34_after["status"], "草稿")
        self.assertEqual(i34_after["处置时限"], "2026-12-05 18:00")

        # 7) 变化项的出路：按最新口径经别名路径重新签发凭证，I34 可被核准。
        status, _, body = http_request(
            "POST", f"{self.base}/api/quarantine/credentials",
            body={"filters": {"登记编号": "I34"}},
        )
        self.assertEqual(status, 200, body)
        fresh_token = json.loads(body)["credential_id"]
        status, _, body = http_request(
            "POST", f"{self.base}/api/quarantine/credentials/{fresh_token}/approve",
            body={"operator": "值班人-复核"},
        )
        self.assertEqual(status, 200, body)
        fresh_approval = json.loads(body)
        self.assertEqual(
            [(r["登记编号"], r["outcome"]) for r in fresh_approval["approved"]],
            [("I34", "approved")],
        )
        status, _, body = http_request("GET", f"{self.base}/api/quarantine/{i34['id']}")
        self.assertEqual(json.loads(body)["status"], "已确认")

        # 8) 旧动作接口仍按自己的参数工作（对干扰项执行“提交确认”）。
        status, _, body = http_request(
            "POST", f"{self.base}/api/quarantine/{i99['id']}/actions",
            body={"action": "提交确认"},
        )
        self.assertEqual(status, 200, body)
        legacy = json.loads(body)
        self.assertTrue(legacy["ok"], body)
        self.assertEqual(legacy["entry"]["status"], "待确认")

        status, _, body = http_request(
            "POST", f"{self.base}/api/quarantine/{i99['id']}/actions",
            body={"action": "不存在的动作"},
        )
        self.assertEqual(status, 200, body)
        self.assertFalse(json.loads(body)["ok"])

        # 9) 导出把凭证放进核准流程可识别的结果：JSON 凭证导出内含同口径 CSV。
        status, headers, body = http_request(
            "GET", f"{self.base}/api/quarantine/export/credential?{q}",
        )
        self.assertEqual(status, 200, body)
        exported = json.loads(body)
        self.assertTrue(exported["credential_id"].startswith("SC-QUARANTINE-"))
        self.assertEqual(exported["filename"], "quarantine.csv")
        self.assertTrue(exported["csv"].startswith("\ufeff"))
        self.assertEqual(
            exported["csv"].lstrip("\ufeff").splitlines()[0],
            "id,拒绝原因,报文编号,处置时限,登记编号,负责人,生效版本,附注,status",
        )
        self.assertEqual(headers.get("x-scope-credential"), exported["credential_id"])

        # 10) 错误路径与别名核对。
        status, _, _ = http_request(
            "GET", f"{self.base}/api/quarantine/scope-credentials/SC-QUARANTINE-MISSING"
        )
        self.assertEqual(status, 404)
        status, _, _ = http_request("GET", f"{self.base}/api/nope/scope-credentials")
        self.assertEqual(status, 404)
        status, _, _ = http_request(
            "GET", f"{self.base}/api/quarantine/export?{q}&credential=BOGUS-TOKEN"
        )
        self.assertEqual(status, 404)
        status, _, body = http_request(
            "GET", f"{self.base}/api/quarantine/filter-credentials?{q}"
        )
        self.assertEqual(status, 200, body)
        self.assertIn("credential_id", json.loads(body))


if __name__ == "__main__":
    unittest.main(verbosity=2)
