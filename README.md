# 流转 · 投递中心

接收投递请求，分配可过期的执行租约并核对完成回执。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 隔离清单：共用筛选口径与筛选处置凭证

`GET /api/quarantine`（列表）与 `GET /api/quarantine/export`（CSV 导出）共用 `backend/app/services/query.py` 的同一套筛选口径：`keyword` 只匹配首个列表字段（拒绝原因，大小写不敏感包含），`status` 精确匹配，其余查询参数中属于 `LIST_FIELDS` 的中文列按大小写不敏感包含过滤；列表的 `page/size` 分页语义、CSV 的列顺序（`id` + 七个业务列 + `status`）、UTF-8 BOM、公式前缀转义与存储顺序均保持不变。

值班人按筛选结果签发“筛选处置凭证”，把当时看到的候选（id 与完整行快照、筛选条件）固化为可追溯批次：

```sh
# 按岗位 + 登记编号筛出 I33、I34，并签发凭证（续期前的当时候选）
curl -G http://127.0.0.1:8000/api/quarantine/scope-credentials \
  --data-urlencode '负责人=隔离处置岗' --data-urlencode '登记编号=I3'
# 核对凭证：逐项返回最新状态、是否仍具资格、变化字段与“是否还能办”的说明
curl http://127.0.0.1:8000/api/quarantine/scope-credentials/SC-QUARANTINE-xxxx
# 按同一范围实际核准；凭证后发生迟到续期等变化的 I34 会被跳过且不会被误核准
curl -X POST http://127.0.0.1:8000/api/quarantine/scope-credentials/SC-QUARANTINE-xxxx/approve \
  -H 'Content-Type: application/json' -d '{"operator":"值班人"}'
```

同义路径 `/api/quarantine/credentials`、`/api/quarantine/credential`、`/api/quarantine/filter-credentials`、`/api/quarantine/disposition-credentials` 提供相同能力（POST 签发支持 `{"filters": {...}, "keyword": ..., "status": ...}`）。CSV 导出加 `&issue_credential=1` 会按本次导出的同一批行签发凭证，并通过 `X-Scope-Credential` 响应头把凭证号交给核准流程；`GET /api/quarantine/export/credential` 返回同时包含 `credential` 与 `csv` 的 JSON 结果；`&credential=<凭证号>` 可在导出时关联既有凭证。凭证保存在 `backend/runtime/workbench.sqlite3` 的 `scope_credentials` 表，列表、导出与核准跨请求可追踪；旧的列表、导出与 `POST /api/quarantine/{id}/actions` 接口仍按原有参数工作。
