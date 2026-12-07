# 电梯安全监察调度服务

接收电梯档案、维保计划与故障处置请求，分配可过期的安全监察租约并核对回执。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 困人事件交接结案（按事件移交结案资格）

救援记录之外，新增「同一次困人事件跨甲/乙两班交接、凭原交接号重开核对、唯一有效概要结案」的办理链路，实现见 `backend/app/rescue_handover.py`，数据独立保存在 `backend/runtime/rescue_handover.sqlite3`（可用环境变量 `RESCUE_HANDOVER_DB` 改址）。同一组接口同时挂载在 `/api/rescue-handover`、`/api/business/rescue-handover` 与 `/api/rescue/<动作>`（含单数 `/api/rescue/handover/...`）三个前缀；请求体同时接受中文字段名（如 `交接号`、`现场报告号`、`签名人`）与英文字段名（`handover_no`、`report_no`、`signer`）。

典型办理顺序（详见 `backend/tests/test_rescue_handover.py` 的两条分支场景）：

1. `POST /api/rescue-handover/events` 登记困人事件（或在办理交接时用 `rescue_id` 关联已有救援记录；同电梯+同困人时间幂等归集）。
2. `POST /api/rescue-handover/field-reports` 登记每次现场报告（`报告人` 即实际到场人、`到达时间` 为原到场时间）。
3. `POST /api/rescue-handover/handovers` 凭 `交接号` 办理甲班→乙班的结案资格移交；`POST /handovers/{交接号}/accept` 由乙班签收。
4. `POST /api/rescue-handover/signoffs` 登记签认：`到场签认` 必须由该次现场报告的实际到场人本人签署（代签返回 409），另有 `解救签认`、`交接签认`、`结案签认`。
5. `POST /api/rescue-handover/summaries` 提交或**重送旧概要请求**：`request_no` 是幂等键，同号同内容重送返回原记录与回执（`replayed=true`），同号不同内容返回 409；每份概要用 `based_on_report` 标明依据的现场报告，概要到达时间锚定首场到场报告，篡改原到场时间返回 409。
6. 网络恢复后用 `POST /api/rescue-handover/requests/probe`（或 `GET /requests/{request_no}`、`GET /requests/{request_no}/receipt`）核对原提交是否落账、取回成功回执。
7. 值班员 `POST /handovers/{交接号}/reopen` 凭原交接号重开；`GET /handovers/{交接号}` 返回核对视图：`missing_signoffs`（现在少哪份签认）、每项的 `eligible_signers`（谁还能签）、甲乙各版本及其 `based_on_report_detail`（分别依据哪次现场报告）、`effective_summary`。
8. 甲班可经 `POST /handovers/{交接号}/material-returns` 交回先前签过的材料，系统核对签名与实际到场人是否一致并补登签认。
9. `POST /handovers/{交接号}/close` 以指定 `request_no` 结案：签认不齐返回 409 并附缺失清单；同一事件由数据库部分唯一索引与事务保证**只有一份有效概要**，其余版本归档可查；有效概要回写 `/api/rescue/{id}` 救援记录为「已确认」，且不覆盖实际到场人的原到场时间。
10. `GET /api/rescue-handover/effective-summaries` 供已生效概要长期查询；同一电梯的下一次困人事件使用新的事件号/交接号，独立交接与结案，互不影响。

```sh
curl -s -X POST http://127.0.0.1:8000/api/rescue-handover/handovers \
  -H 'Content-Type: application/json' \
  -d '{"交接号":"JJ-20261201-001","事件号":"EV-20261201-001","交班班":"甲班","接班班":"乙班","值班员":"赵磊"}'
curl -s http://127.0.0.1:8000/api/rescue-handover/handovers/JJ-20261201-001
```

运行 `make test` 会执行全部契约与场景测试（含 `tests/test_rescue_handover.py` 的回执到达/从未落账两条分支、幂等重送唯一性、到场归属与同梯独立结案）。
