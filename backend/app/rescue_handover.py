"""困人事件交接结案：按事件移交结案资格、签认核对、概要幂等重送与唯一有效概要。

业务故事（甲班/乙班跨班交接同一次困人事件）：

* 甲班到场救援并已签报解救，概要在交班前发出，手机掉线，客户端拿不到回执；
* 乙班签收交接时只看得到解救报告，开始补录缺项，并依据自己掌握的现场报告形成乙版概要；
* 网络恢复后，甲班原概要要么已落账（可查到成功回执），要么从未落账（请求号查无记录）；
* 值班员凭「原交接号」重开，需要一眼看出：现在少哪份签认、谁还能签、
  甲乙两份概要分别依据了哪一次现场报告；
* 已经生效的概要始终可查；原提交确未受理时，乙班能在原事件上办完，
  甲班也能交回先前签过的材料供核对；
* 两班分别重送旧请求必须幂等，同一事件只产生一份有效概要；
  原到场时间与签名始终归属于实际到场人；同一电梯的下一次救援是独立事件，可独立结案。

持久化使用独立 SQLite（环境变量 RESCUE_HANDOVER_DB，
默认 runtime/rescue_handover.sqlite3），与 dispatch_feature 的工作流库同构；
结案时把唯一有效概要回写到 workbench 的 rescue 救援记录。

路由同时挂在三个前缀下，方便不同调用习惯：
  /api/rescue-handover/...                 （主前缀）
  /api/business/rescue-handover/...         （业务工作流别名）
  /api/rescue/handovers|events|...          （救援领域命名空间别名）
请求体同时接受中文业务字段名与英文规范字段名。
"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Body, HTTPException, Request

from app.store import store

router = APIRouter(tags=["困人事件交接结案"])

DB_ENV = "RESCUE_HANDOVER_DB"
DEFAULT_DB = "runtime/rescue_handover.sqlite3"

# ---------------------------------------------------------------------------
# 字段名归一：中文业务别名 -> 英文规范字段
# ---------------------------------------------------------------------------

ALIASES: dict[str, tuple[str, ...]] = {
    "event_no": ("event_no", "event_id", "incident_no", "case_no", "rescue_event_no",
                 "事件号", "事件编号", "困人事件号", "救援事件号", "困人事件编号"),
    "elevator_code": ("elevator_code", "elevator_no", "lift_code", "电梯编号", "电梯代码",
                      "注册代码", "电梯"),
    "trapped_at": ("trapped_at", "trapped_time", "困人时间", "被困时间", "事发时间"),
    "trapped_count": ("trapped_count", "trapped_persons", "被困人数", "人数", "被困人员数"),
    "rescue_id": ("rescue_id", "rescue_record_id", "救援记录id", "救援记录ID", "救援记录编号id", "记录id"),
    "report_no": ("report_no", "field_report_no", "site_report_no", "scene_report_no",
                  "field_report_id", "现场报告号", "报告号", "现场报告编号"),
    "report_kind": ("report_kind", "report_type", "报告类型", "现场报告类型", "报告类别"),
    "reporter": ("reporter", "arriver", "arrival_person", "到场人", "报告人", "实际到场人",
                 "到场人员", "现场报告人"),
    "arrived_at": ("arrived_at", "arrival_time", "到达时间", "到场时间", "到场时刻", "到场时间点"),
    "reported_at": ("reported_at", "report_time", "报告时间", "上报时间"),
    "content": ("content", "report_content", "内容", "报告内容", "现场情况", "现场描述"),
    "signature": ("signature", "sign", "签名", "签字", "签认签名", "签名留痕"),
    "handover_no": (
        "handover_no", "handover_id", "handoff_no", "transfer_no", "handover_ref",
        "交接号", "交接编号", "原交接号", "交接单号", "交接序号", "交接单编号",
    ),
    "from_shift": ("from_shift", "from_shift_name", "shift_from", "source_shift",
                   "交班班", "交出班次", "原班次", "交出班组"),
    "to_shift": ("to_shift", "to_shift_name", "shift_to", "target_shift",
                 "接班班", "接收班次", "下一班", "接班班组"),
    "from_operator": ("from_operator", "from_operator_name", "handover_from",
                     "交班人", "交出人", "交班值班员", "甲班值班员", "交出经办人"),
    "to_operator": (
        "to_operator", "to_operator_name", "handover_to", "receiver",
        "签收人", "接班值班员", "乙班值班员", "接班经办人", "接收人",
    ),
    "duty_officer": ("duty_officer", "duty_operator", "duty_leader", "值班员", "值班长",
                     "值班负责人", "当班值班员", "值班领导"),
    "operator": ("operator", "operator_name", "操作人", "办理人", "经办人", "提交人", "值班办理人"),
    "actor": ("actor", "actor_name", "操作人", "办理人", "操作账号"),
    "reason": ("reason", "reopen_reason", "原因", "重开原因", "说明", "备注"),
    "request_no": (
        "request_no", "request_id", "request_ref", "idempotency_key", "idempotent_key",
        "client_request_no", "original_request_no",
        "请求号", "请求编号", "旧请求号", "原请求号", "请求id", "request_id",
        "概要请求号", "提交请求号", "旧请求编号",
    ),
    "shift": ("shift", "shift_name", "班次", "班组", "班别"),
    "author": ("author", "submitter", "submitter_name", "sender", "提交人", "发送人",
               "概要撰写人", "撰写人"),
    "based_on_report": (
        "based_on_report", "based_on", "basis_report", "basis_report_no", "report_basis",
        "basis", "依据现场报告", "依据报告", "依据报告号", "来源现场报告", "现场报告依据",
    ),
    "rescued_at": ("rescued_at", "rescue_time", "获救时间", "解救时间", "解救完成时间"),
    "rescue_unit": ("rescue_unit", "rescue_org", "救援单位", "施救单位", "救援队伍"),
    "summary": ("summary", "summary_text", "case_summary", "overview", "概要", "总结",
                "概要内容", "救援总结", "案情概要", "结案概要"),
    "kind": ("kind", "signoff_kind", "sign_type", "confirmation_type",
             "签认类型", "签认种类", "签认类别", "类型"),
    "signer": ("signer", "signatory", "signer_name", "sign_name", "签名人", "签认人",
               "签署人", "签字人"),
    "signed_at": ("signed_at", "signed_time", "signature_time", "签名时间", "签认时间", "签署时间"),
    "note": ("note", "remark", "remarks", "note_text", "备注", "说明", "核对说明"),
    "materials": ("materials", "items", "attachments", "材料", "签过的材料", "材料清单",
                  "交回材料", "附件材料"),
    "signoffs": ("signoffs", "sign_off_list", "signoff_list", "签认列表", "签认材料", "附带签认"),
    "return_no": ("return_no", "material_return_no", "材料交回号", "交回号", "材料编号"),
    "verify_note": ("verify_note", "verification_note", "核对说明", "核验说明"),
}

SHIFT_MAP = {
    "甲": "甲班", "甲班": "甲班", "甲班次": "甲班", "一班": "甲班", "A": "甲班",
    "A班": "甲班", "A班组": "甲班", "shift_a": "甲班", "jia": "甲班",
    "乙": "乙班", "乙班": "乙班", "乙班次": "乙班", "二班": "乙班", "B": "乙班",
    "B班": "乙班", "B班组": "乙班", "shift_b": "乙班", "yi": "乙班",
}

KIND_MAP = {
    "到场签认": "到场签认", "到场": "到场签认", "到场确认": "到场签认",
    "到场签名": "到场签认", "arrival": "到场签认", "arrival_sign": "到场签认",
    "解救签认": "解救签认", "解救": "解救签认", "救援签认": "解救签认",
    "解救确认": "解救签认", "rescue": "解救签认", "rescue_sign": "解救签认",
    "交接签认": "交接签认", "交接": "交接签认", "移交签认": "交接签认",
    "签收签认": "交接签认", "handover": "交接签认", "handover_sign": "交接签认",
    "结案签认": "结案签认", "结案": "结案签认", "结案核准": "结案签认",
    "值班签认": "结案签认", "close": "结案签认", "closure": "结案签认",
    "closure_sign": "结案签认",
}

REQUIRED_KINDS = ["到场签认", "解救签认", "交接签认", "结案签认"]


def normalize(body: dict[str, Any] | None) -> dict[str, Any]:
    """把任意中英文键的请求体归一为规范字段；未识别键保留在 _extra。"""
    body = body or {}
    out: dict[str, Any] = {}
    for canonical, names in ALIASES.items():
        for name in names:
            if name in body and body[name] is not None and str(body[name]).strip() != "":
                out[canonical] = body[name]
                break
    extra = {k: v for k, v in body.items() if k not in {n for names in ALIASES.values() for n in names}}
    if extra:
        out["_extra"] = extra
    return out


def norm_shift(value: Any, default: str = "") -> str:
    if value is None:
        return default
    text = str(value).strip()
    return SHIFT_MAP.get(text, text or default)


def norm_kind(value: Any) -> str:
    text = str(value or "").strip()
    return KIND_MAP.get(text, text)


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def gen_no(prefix: str) -> str:
    return f"{prefix}-{datetime.now().strftime('%Y%m%d')}-{uuid4().hex[:6].upper()}"


def as_text(value: Any) -> str:
    return "" if value is None else str(value).strip()


# ---------------------------------------------------------------------------
# 持久化
# ---------------------------------------------------------------------------

SCHEMA_STATEMENTS = [
    """CREATE TABLE IF NOT EXISTS rh_events (
        id INTEGER PRIMARY KEY,
        event_no TEXT UNIQUE NOT NULL,
        elevator_code TEXT NOT NULL,
        trapped_at TEXT NOT NULL,
        trapped_count TEXT DEFAULT '',
        rescue_id INTEGER,
        status TEXT NOT NULL DEFAULT '进行中',
        created_at TEXT,
        updated_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS rh_field_reports (
        id INTEGER PRIMARY KEY,
        report_no TEXT UNIQUE NOT NULL,
        event_no TEXT NOT NULL,
        report_kind TEXT NOT NULL DEFAULT '到场报告',
        reporter TEXT NOT NULL DEFAULT '',
        arrived_at TEXT DEFAULT '',
        reported_at TEXT DEFAULT '',
        content TEXT DEFAULT '',
        signature TEXT DEFAULT '',
        created_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS rh_handovers (
        id INTEGER PRIMARY KEY,
        handover_no TEXT UNIQUE NOT NULL,
        event_no TEXT NOT NULL,
        from_shift TEXT NOT NULL DEFAULT '甲班',
        to_shift TEXT NOT NULL DEFAULT '乙班',
        from_operator TEXT DEFAULT '',
        to_operator TEXT DEFAULT '',
        duty_officer TEXT DEFAULT '',
        qualification TEXT NOT NULL DEFAULT '结案资格',
        status TEXT NOT NULL DEFAULT '已交接',
        handed_at TEXT DEFAULT '',
        accepted_at TEXT DEFAULT '',
        reopened_at TEXT DEFAULT '',
        closed_at TEXT DEFAULT '',
        close_request_no TEXT DEFAULT '',
        reopen_reason TEXT DEFAULT '',
        created_at TEXT,
        updated_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS rh_signoffs (
        id INTEGER PRIMARY KEY,
        handover_no TEXT NOT NULL,
        event_no TEXT NOT NULL,
        kind TEXT NOT NULL,
        signer TEXT NOT NULL DEFAULT '',
        signature TEXT DEFAULT '',
        signed_at TEXT DEFAULT '',
        field_report_no TEXT DEFAULT '',
        shift TEXT DEFAULT '',
        source TEXT DEFAULT '签认',
        created_at TEXT,
        UNIQUE(handover_no, kind, field_report_no, signer)
    )""",
    """CREATE TABLE IF NOT EXISTS rh_submissions (
        id INTEGER PRIMARY KEY,
        request_no TEXT UNIQUE NOT NULL,
        handover_no TEXT NOT NULL,
        event_no TEXT NOT NULL,
        shift TEXT NOT NULL DEFAULT '',
        author TEXT DEFAULT '',
        based_on_report TEXT DEFAULT '',
        payload TEXT NOT NULL DEFAULT '{}',
        arrived_at TEXT DEFAULT '',
        rescued_at TEXT DEFAULT '',
        rescue_unit TEXT DEFAULT '',
        summary_text TEXT DEFAULT '',
        status TEXT NOT NULL DEFAULT '已落账',
        source TEXT NOT NULL DEFAULT '概要提交',
        effective INTEGER NOT NULL DEFAULT 0,
        replay_count INTEGER NOT NULL DEFAULT 0,
        receipt_no TEXT DEFAULT '',
        receipt_at TEXT DEFAULT '',
        receipt_delivered_at TEXT DEFAULT '',
        return_no TEXT DEFAULT '',
        created_at TEXT,
        updated_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS rh_material_returns (
        id INTEGER PRIMARY KEY,
        return_no TEXT UNIQUE NOT NULL,
        handover_no TEXT NOT NULL,
        event_no TEXT NOT NULL,
        shift TEXT DEFAULT '',
        operator TEXT DEFAULT '',
        request_no TEXT DEFAULT '',
        based_on_report TEXT DEFAULT '',
        items TEXT NOT NULL DEFAULT '[]',
        verification TEXT NOT NULL DEFAULT '{}',
        returned_at TEXT DEFAULT '',
        created_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS rh_audit (
        id INTEGER PRIMARY KEY,
        handover_no TEXT DEFAULT '',
        event_no TEXT DEFAULT '',
        action TEXT NOT NULL,
        actor TEXT DEFAULT '',
        detail TEXT DEFAULT '',
        created_at TEXT
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_rh_one_effective "
    "ON rh_submissions(event_no) WHERE effective = 1",
]


@contextmanager
def database():
    path = Path(os.environ.get(DB_ENV, DEFAULT_DB))
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            for statement in SCHEMA_STATEMENTS:
                conn.execute(statement)
            conn.execute("BEGIN IMMEDIATE")
            yield conn
    finally:
        conn.close()


def row_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def audit(conn: sqlite3.Connection, *, handover_no: str = "", event_no: str = "",
          action: str, actor: str = "", detail: str = "") -> None:
    conn.execute(
        "INSERT INTO rh_audit(handover_no, event_no, action, actor, detail, created_at) "
        "VALUES (?,?,?,?,?,?)",
        (handover_no, event_no, action, actor, detail, now_text()),
    )


# ---------------------------------------------------------------------------
# 查询辅助
# ---------------------------------------------------------------------------

def get_handover(conn: sqlite3.Connection, handover_no: str) -> dict[str, Any] | None:
    return row_dict(conn.execute(
        "SELECT * FROM rh_handovers WHERE handover_no=?", (handover_no,)
    ).fetchone())


def get_event(conn: sqlite3.Connection, event_no: str) -> dict[str, Any] | None:
    return row_dict(conn.execute(
        "SELECT * FROM rh_events WHERE event_no=?", (event_no,)
    ).fetchone())


def latest_handover_for_event(conn: sqlite3.Connection, event_no: str) -> dict[str, Any] | None:
    return row_dict(conn.execute(
        "SELECT * FROM rh_handovers WHERE event_no=? ORDER BY id DESC LIMIT 1",
        (event_no,),
    ).fetchone())


def get_report(conn: sqlite3.Connection, report_no: str) -> dict[str, Any] | None:
    return row_dict(conn.execute(
        "SELECT * FROM rh_field_reports WHERE report_no=?", (report_no,)
    ).fetchone())


def list_reports(conn: sqlite3.Connection, event_no: str) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM rh_field_reports WHERE event_no=? ORDER BY id", (event_no,)
    ).fetchall()]


def list_signoffs(conn: sqlite3.Connection, handover_no: str) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM rh_signoffs WHERE handover_no=? ORDER BY id", (handover_no,)
    ).fetchall()]


def list_submissions(conn: sqlite3.Connection, event_no: str) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM rh_submissions WHERE event_no=? ORDER BY id", (event_no,)
    ).fetchall()]


def serialize_submission(row: dict[str, Any]) -> dict[str, Any]:
    data = dict(row)
    try:
        data["summary_data"] = json.loads(row.get("payload") or "{}")
    except json.JSONDecodeError:
        data["summary_data"] = {}
    data.pop("payload", None)
    data["effective"] = bool(row.get("effective"))
    receipt_no = row.get("receipt_no") or ""
    data["receipt"] = (
        {
            "receipt_no": receipt_no,
            "request_no": row["request_no"],
            "status": "成功",
            "issued_at": row.get("receipt_at") or "",
            "delivered_at": row.get("receipt_delivered_at") or "",
            "fetched": bool(row.get("receipt_delivered_at")),
        }
        if receipt_no
        else None
    )
    return data


def rescue_report_snapshot(event: dict[str, Any]) -> dict[str, Any] | None:
    """从 workbench rescue 模块读取关联解救报告（只读）。"""
    rid = event.get("rescue_id")
    row = None
    if rid:
        row = store.find("rescue", int(rid))
    if row is None:
        for candidate in store.rows("rescue"):
            if candidate.get("电梯编号") == event.get("elevator_code") and str(
                candidate.get("困人时间", "")
            )[:16] == str(event.get("trapped_at", ""))[:16]:
                row = candidate
                break
    return dict(row) if row else None


def build_checklist(
    conn: sqlite3.Connection,
    handover: dict[str, Any],
    reports: list[dict[str, Any]],
    signoffs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """按结案所需签认生成清单，并计算每项当前签署状态与仍可签署人。"""
    items: list[dict[str, Any]] = []
    event_no = handover["event_no"]

    # 1) 到场签认：每一次现场报告都要由该报告登记的实际到场人本人签认
    for report in reports:
        signer_name = report.get("reporter") or ""
        signed = next(
            (
                s for s in signoffs
                if s["kind"] == "到场签认"
                and s.get("field_report_no") == report["report_no"]
                and (not signer_name or s.get("signer") == signer_name)
            ),
            None,
        )
        eligible = []
        if signer_name:
            eligible.append({
                "name": signer_name,
                "role": "现场报告人/实际到场人",
                "field_report_no": report["report_no"],
            })
        items.append({
            "kind": "到场签认",
            "label": f"到场签认·{report['report_no']}（实际到场人 {signer_name or '未登记'}）",
            "field_report_no": report["report_no"],
            "report_kind": report.get("report_kind", "到场报告"),
            "required": True,
            "signed": signed is not None,
            "signer": signed.get("signer") if signed else "",
            "signature": signed.get("signature") if signed else "",
            "signed_at": signed.get("signed_at") if signed else "",
            "source": signed.get("source") if signed else "",
            "eligible_signers": eligible,
            "rule": "只能由该次现场报告登记的实际到场人本人签认，不得代签",
        })

    # 2) 解救签认：救援完成的签报（甲班已签报解救时应已存在）
    rescue_signed = next((s for s in signoffs if s["kind"] == "解救签认"), None)
    rescue_eligible: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for report in reports:
        if report.get("reporter") and report["reporter"] not in seen_names:
            seen_names.add(report["reporter"])
            rescue_eligible.append({
                "name": report["reporter"], "role": "现场救援人员/实际到场人",
            })
    if handover.get("from_operator") and handover["from_operator"] not in seen_names:
        rescue_eligible.append({"name": handover["from_operator"],
                                "role": f"{handover['from_shift']}交班值班员"})
    for sub in list_submissions(conn, event_no):
        if sub.get("author") and sub["author"] not in seen_names:
            seen_names.add(sub["author"])
            rescue_eligible.append({"name": sub["author"],
                                    "role": f"{sub.get('shift') or '当班'}概要报送人"})
    items.append({
        "kind": "解救签认",
        "label": "解救签认（救援完成情况签报）",
        "required": True,
        "signed": rescue_signed is not None,
        "signer": rescue_signed.get("signer") if rescue_signed else "",
        "signature": rescue_signed.get("signature") if rescue_signed else "",
        "signed_at": rescue_signed.get("signed_at") if rescue_signed else "",
        "source": rescue_signed.get("source") if rescue_signed else "",
        "eligible_signers": rescue_eligible,
        "rule": "由实施救援的到场人员或签报解救的班次签署",
    })

    # 3) 交接签认：接班班签收交接
    hand_signed = next((s for s in signoffs if s["kind"] == "交接签认"), None)
    hand_eligible = [{
        "name": handover.get("to_operator") or "",
        "role": f"{handover['to_shift']}接班签收人",
    }]
    if not handover.get("to_operator"):
        hand_eligible[0]["name"] = ""
        hand_eligible[0]["role"] = f"{handover['to_shift']}值班员（签收时登记）"
    items.append({
        "kind": "交接签认",
        "label": f"交接签认（{handover['to_shift']}签收结案资格）",
        "required": True,
        "signed": hand_signed is not None,
        "signer": hand_signed.get("signer") if hand_signed else "",
        "signature": hand_signed.get("signature") if hand_signed else "",
        "signed_at": hand_signed.get("signed_at") if hand_signed else "",
        "source": hand_signed.get("source") if hand_signed else "",
        "eligible_signers": hand_eligible,
        "rule": "由接班班（乙班）值班员签收，签收即承接结案资格",
    })

    # 4) 结案签认：值班员核准结案
    close_signed = next((s for s in signoffs if s["kind"] == "结案签认"), None)
    close_eligible = [{
        "name": handover.get("duty_officer") or "",
        "role": "值班员/值班长（结案核准）",
    }]
    if not handover.get("duty_officer"):
        close_eligible[0]["name"] = ""
        close_eligible[0]["role"] = "当班值班员（重开/结案时登记）"
    items.append({
        "kind": "结案签认",
        "label": "结案签认（值班员核准，唯一有效概要生效）",
        "required": True,
        "signed": close_signed is not None,
        "signer": close_signed.get("signer") if close_signed else "",
        "signature": close_signed.get("signature") if close_signed else "",
        "signed_at": close_signed.get("signed_at") if close_signed else "",
        "source": close_signed.get("source") if close_signed else "",
        "eligible_signers": close_eligible,
        "rule": "由当班值班员凭原交接号核对后签署",
    })
    return items


def build_view(conn: sqlite3.Connection, handover_no: str) -> dict[str, Any] | None:
    handover = get_handover(conn, handover_no)
    if handover is None:
        return None
    event = get_event(conn, handover["event_no"])
    reports = list_reports(conn, handover["event_no"])
    signoffs = list_signoffs(conn, handover_no)
    submissions = [serialize_submission(s) for s in list_submissions(conn, handover["event_no"])]
    returns = [dict(r) for r in conn.execute(
        "SELECT * FROM rh_material_returns WHERE handover_no=? ORDER BY id", (handover_no,)
    ).fetchall()]
    audit_rows = [dict(r) for r in conn.execute(
        "SELECT * FROM rh_audit WHERE handover_no=? ORDER BY id", (handover_no,)
    ).fetchall()]
    checklist = build_checklist(conn, handover, reports, signoffs)
    missing = [item for item in checklist if not item["signed"]]
    effective = next((s for s in submissions if s["effective"]), None)

    # 给每份概要版本标注它依据的现场报告及归属到场人/原到场时间
    report_map = {r["report_no"]: r for r in reports}
    for sub in submissions:
        basis = report_map.get(sub.get("based_on_report") or "")
        sub["based_on_report_detail"] = (
            {
                "report_no": basis["report_no"],
                "report_kind": basis.get("report_kind", ""),
                "reporter": basis.get("reporter", ""),
                "arrived_at": basis.get("arrived_at", ""),
            }
            if basis else None
        )
        original_arrival = next(
            (r.get("arrived_at") for r in reports
             if r.get("report_kind") == "到场报告" and r.get("arrived_at")),
            "",
        )
        sub["original_arrived_at"] = original_arrival
        sub["arrival_attribution_ok"] = (
            not sub.get("arrived_at")
            or not original_arrival
            or str(sub["arrived_at"])[:16] == str(original_arrival)[:16]
        )

    try:
        rescue_report = rescue_report_snapshot(event or {})
    except Exception:  # 工作台库不可用时不影响交接视图
        rescue_report = None

    return {
        "ok": True,
        "handover": handover,
        "event": event,
        "rescue_report": rescue_report,
        "field_reports": reports,
        "signoffs": signoffs,
        "checklist": checklist,
        "missing_signoffs": missing,
        "missing_kinds": [item["kind"] for item in missing],
        "eligible_signers": [
            {"kind": item["kind"], "signers": item["eligible_signers"]}
            for item in missing
        ],
        "submissions": submissions,
        "versions": submissions,
        "effective_summary": effective,
        "material_returns": returns,
        "audit": audit_rows,
        "effective_count": sum(1 for s in submissions if s["effective"]),
        "can_close": len(missing) == 0,
        "blockers": [
            f"缺少签认：{item['label']}" for item in missing
        ],
    }


def require_handover(conn: sqlite3.Connection, data: dict[str, Any]) -> dict[str, Any]:
    handover_no = as_text(data.get("handover_no"))
    if handover_no:
        handover = get_handover(conn, handover_no)
        if handover is None:
            raise HTTPException(404, detail=f"交接号 {handover_no} 不存在")
        return handover
    event_no = as_text(data.get("event_no"))
    if event_no:
        handover = latest_handover_for_event(conn, event_no)
        if handover is None:
            raise HTTPException(404, detail=f"事件 {event_no} 尚无交接单")
        return handover
    raise HTTPException(422, detail={"missing": ["handover_no"], "message": "必须提供交接号或事件号"})


def _event_from_rescue_id(conn: sqlite3.Connection, rescue_id: Any) -> dict[str, Any] | None:
    """按 workbench rescue 记录 id 找到或创建对应的交接事件。"""
    try:
        rid = int(rescue_id)
    except (TypeError, ValueError):
        return None
    rescue = store.find("rescue", rid)
    if rescue is None:
        return None
    elevator = as_text(rescue.get("电梯编号"))
    trapped = as_text(rescue.get("困人时间"))
    if not elevator or not trapped:
        return None
    existing = conn.execute(
        "SELECT * FROM rh_events WHERE rescue_id=? OR (elevator_code=? AND substr(trapped_at,1,16)=substr(?,1,16)) "
        "ORDER BY id LIMIT 1",
        (rid, elevator, trapped),
    ).fetchone()
    if existing:
        event = dict(existing)
        if not event.get("rescue_id"):
            conn.execute("UPDATE rh_events SET rescue_id=?, updated_at=? WHERE event_no=?",
                         (rid, now_text(), event["event_no"]))
            event = get_event(conn, event["event_no"])
        return event  # type: ignore[return-value]
    event_no = gen_no("EV")
    conn.execute(
        "INSERT INTO rh_events(event_no,elevator_code,trapped_at,trapped_count,rescue_id,"
        "status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)",
        (event_no, elevator, trapped, as_text(rescue.get("被困人数")), rid,
         "进行中", now_text(), now_text()),
    )
    return get_event(conn, event_no)


def resolve_event(conn: sqlite3.Connection, data: dict[str, Any]) -> dict[str, Any]:
    event_no = as_text(data.get("event_no"))
    if event_no:
        event = get_event(conn, event_no)
        if event is None:
            raise HTTPException(404, detail=f"困人事件 {event_no} 不存在，请先登记事件")
        return event
    rescue_id = data.get("rescue_id")
    if rescue_id not in (None, ""):
        event = _event_from_rescue_id(conn, rescue_id)
        if event is None:
            raise HTTPException(404, detail=f"救援记录 {rescue_id} 不存在，无法按其办理事件交接")
        return event
    elevator = as_text(data.get("elevator_code"))
    trapped = as_text(data.get("trapped_at"))
    if elevator and trapped:
        existing = conn.execute(
            "SELECT * FROM rh_events WHERE elevator_code=? AND substr(trapped_at,1,16)=substr(?,1,16)",
            (elevator, trapped),
        ).fetchone()
        if existing:
            return dict(existing)
        event_no = gen_no("EV")
        conn.execute(
            "INSERT INTO rh_events(event_no,elevator_code,trapped_at,trapped_count,"
            "rescue_id,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (event_no, elevator, trapped, as_text(data.get("trapped_count")),
             data.get("rescue_id"), "进行中", now_text(), now_text()),
        )
        return get_event(conn, event_no)  # type: ignore[return-value]
    raise HTTPException(422, detail={
        "missing": ["event_no"],
        "message": "必须提供事件号、救援记录id，或同时提供电梯编号与困人时间",
    })


def insert_signoff(
    conn: sqlite3.Connection, *, handover: dict[str, Any], kind: str, signer: str,
    signature: str = "", signed_at: str = "", field_report_no: str = "",
    shift: str = "", source: str = "签认",
) -> tuple[dict[str, Any], bool]:
    """登记一份签认；同交接/类型/报告/签名人幂等。返回 (签认行, 是否重复)。"""
    kind = norm_kind(kind)
    if kind not in REQUIRED_KINDS:
        raise HTTPException(422, detail={
            "message": f"未知签认类型：{kind}",
            "allowed": REQUIRED_KINDS,
        })
    signer = as_text(signer)
    if not signer:
        raise HTTPException(422, detail={"missing": ["signer"], "message": "签认必须有签名人"})

    event_no = handover["event_no"]
    if kind == "到场签认":
        report_no = as_text(field_report_no)
        reports = list_reports(conn, event_no)
        if not report_no:
            arrival_reports = [r for r in reports if r.get("report_kind") == "到场报告"]
            if len(arrival_reports) == 1:
                report_no = arrival_reports[0]["report_no"]
            elif len(reports) == 1:
                report_no = reports[0]["report_no"]
            else:
                raise HTTPException(422, detail={
                    "message": "存在多次现场报告，到场签认必须指定 field_report_no/现场报告号",
                })
        report = get_report(conn, report_no)
        if report is None or report["event_no"] != event_no:
            raise HTTPException(404, detail=f"现场报告 {report_no} 不属于事件 {event_no}")
        actual = report.get("reporter") or ""
        if actual and signer != actual:
            raise HTTPException(409, detail={
                "message": f"到场签认签名必须属于实际到场人「{actual}」，「{signer}」不得代签",
                "field_report_no": report_no,
                "actual_arriver": actual,
                "attempted_signer": signer,
            })

    existing = conn.execute(
        "SELECT * FROM rh_signoffs WHERE handover_no=? AND kind=? AND "
        "COALESCE(field_report_no,'')=? AND signer=?",
        (handover["handover_no"], kind, as_text(field_report_no), signer),
    ).fetchone()
    if existing:
        return dict(existing), True

    ts = signed_at or now_text()
    cur = conn.execute(
        "INSERT INTO rh_signoffs(handover_no,event_no,kind,signer,signature,signed_at,"
        "field_report_no,shift,source,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (handover["handover_no"], event_no, kind, signer, signature or signer, ts,
         as_text(field_report_no), shift or handover.get("to_shift") or "", source, now_text()),
    )
    new_row = conn.execute("SELECT * FROM rh_signoffs WHERE id=?", (cur.lastrowid,)).fetchone()
    return dict(new_row), False


# ---------------------------------------------------------------------------
# 路由：事件与现场报告
# ---------------------------------------------------------------------------

@router.post("/events")
def create_event(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    data = normalize(body)
    elevator = as_text(data.get("elevator_code"))
    trapped = as_text(data.get("trapped_at"))
    if not elevator or not trapped:
        raise HTTPException(422, detail={
            "missing": [f for f, v in (("elevator_code", elevator), ("trapped_at", trapped)) if not v],
            "message": "登记困人事件必须提供电梯编号与困人时间",
        })
    with database() as conn:
        event_no = as_text(data.get("event_no"))
        replayed = False
        if event_no:
            existing = get_event(conn, event_no)
            if existing:
                replayed = True
                event = existing
            else:
                conn.execute(
                    "INSERT INTO rh_events(event_no,elevator_code,trapped_at,trapped_count,"
                    "rescue_id,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)",
                    (event_no, elevator, trapped, as_text(data.get("trapped_count")),
                     data.get("rescue_id"), "进行中", now_text(), now_text()),
                )
                event = get_event(conn, event_no)
        else:
            same = conn.execute(
                "SELECT * FROM rh_events WHERE elevator_code=? AND substr(trapped_at,1,16)=substr(?,1,16)",
                (elevator, trapped),
            ).fetchone()
            if same:
                event = dict(same)
                replayed = True
            else:
                event_no = gen_no("EV")
                conn.execute(
                    "INSERT INTO rh_events(event_no,elevator_code,trapped_at,trapped_count,"
                    "rescue_id,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)",
                    (event_no, elevator, trapped, as_text(data.get("trapped_count")),
                     data.get("rescue_id"), "进行中", now_text(), now_text()),
                )
                event = get_event(conn, event_no)

        rescue_id = data.get("rescue_id")
        if not rescue_id:
            for row in store.rows("rescue"):
                if row.get("电梯编号") == elevator and str(row.get("困人时间", ""))[:16] == trapped[:16]:
                    rescue_id = row.get("id")
                    break
        if rescue_id and not event.get("rescue_id"):
            conn.execute("UPDATE rh_events SET rescue_id=?, updated_at=? WHERE event_no=?",
                         (int(rescue_id), now_text(), event["event_no"]))
            event = get_event(conn, event["event_no"])
        audit(conn, event_no=event["event_no"], action="登记困人事件",
              actor=as_text(data.get("operator")) or "值班员",
              detail=f"{elevator} {trapped} 被困{as_text(data.get('trapped_count')) or '?'}人")
    return {"ok": True, "replayed": replayed, "message": "困人事件已登记" + ("（事件已存在，幂等返回）" if replayed else ""),
            "event": event}


@router.get("/events")
def list_events(request: Request) -> dict[str, Any]:
    event_no = request.query_params.get("event_no") or request.query_params.get("事件号")
    with database() as conn:
        sql = ("SELECT e.*, "
               "(SELECT COUNT(*) FROM rh_handovers h WHERE h.event_no=e.event_no) AS handover_count, "
               "(SELECT COUNT(*) FROM rh_submissions s WHERE s.event_no=e.event_no AND s.effective=1) AS effective_count "
               "FROM rh_events e")
        params: list[Any] = []
        if event_no:
            sql += " WHERE e.event_no=?"
            params.append(event_no)
        sql += " ORDER BY e.id DESC LIMIT 200"
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    return {"ok": True, "items": rows, "total": len(rows)}


@router.get("/events/{event_no}")
def get_event_detail(event_no: str) -> dict[str, Any]:
    with database() as conn:
        event = get_event(conn, event_no)
        if event is None:
            raise HTTPException(404, detail=f"困人事件 {event_no} 不存在")
        handover = latest_handover_for_event(conn, event_no)
        view = build_view(conn, handover["handover_no"]) if handover else None
        reports = list_reports(conn, event_no)
        submissions = [serialize_submission(s) for s in list_submissions(conn, event_no)]
    return {"ok": True, "event": event, "field_reports": reports,
            "submissions": submissions, "handover": handover, "reconciliation": view}


@router.post("/field-reports")
def create_field_report(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    data = normalize(body)
    event_no = as_text(data.get("event_no"))
    report_no = as_text(data.get("report_no")) or gen_no("XC")
    reporter = as_text(data.get("reporter"))
    if not event_no or not reporter:
        raise HTTPException(422, detail={
            "missing": [f for f, v in (("event_no", event_no), ("reporter", reporter)) if not v],
            "message": "登记现场报告必须提供事件号与实际到场人（报告人）",
        })
    with database() as conn:
        event = get_event(conn, event_no)
        if event is None:
            raise HTTPException(404, detail=f"困人事件 {event_no} 不存在")
        existing = get_report(conn, report_no)
        replayed = existing is not None
        if existing is None:
            conn.execute(
                "INSERT INTO rh_field_reports(report_no,event_no,report_kind,reporter,arrived_at,"
                "reported_at,content,signature,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (report_no, event_no, norm_kind_report(data.get("report_kind")), reporter,
                 as_text(data.get("arrived_at")), as_text(data.get("reported_at")) or now_text(),
                 as_text(data.get("content")), as_text(data.get("signature")) or reporter, now_text()),
            )
            report = get_report(conn, report_no)
            audit(conn, event_no=event_no, action="登记现场报告", actor=reporter,
                  detail=f"{report_no} 到场时间 {as_text(data.get('arrived_at')) or '未填'}")
        else:
            report = existing
    return {"ok": True, "replayed": replayed,
            "message": "现场报告已登记" + ("（报告号已存在，幂等返回）" if replayed else ""),
            "field_report": report}


def norm_kind_report(value: Any) -> str:
    text = as_text(value)
    if text in ("复核报告", "补录报告", "复核", "补录"):
        return "复核报告"
    if text in ("到场报告", "初次报告", "首报", ""):
        return "到场报告" if not text else text
    return text


@router.get("/field-reports")
def list_field_reports(request: Request) -> dict[str, Any]:
    event_no = request.query_params.get("event_no") or request.query_params.get("事件号")
    with database() as conn:
        if event_no:
            rows = list_reports(conn, event_no)
        else:
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM rh_field_reports ORDER BY id DESC LIMIT 200").fetchall()]
    return {"ok": True, "items": rows, "total": len(rows)}


# ---------------------------------------------------------------------------
# 路由：交接单
# ---------------------------------------------------------------------------

@router.post("/handovers")
def create_handover(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    data = normalize(body)
    with database() as conn:
        event = resolve_event(conn, data)
        handover_no = as_text(data.get("handover_no")) or gen_no("JJ")
        existing = get_handover(conn, handover_no)
        replayed = existing is not None
        if existing is None:
            conn.execute(
                "INSERT INTO rh_handovers(handover_no,event_no,from_shift,to_shift,from_operator,"
                "to_operator,duty_officer,qualification,status,handed_at,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (handover_no, event["event_no"], norm_shift(data.get("from_shift"), "甲班"),
                 norm_shift(data.get("to_shift"), "乙班"), as_text(data.get("from_operator")),
                 as_text(data.get("to_operator")), as_text(data.get("duty_officer")),
                 "结案资格", "已交接", now_text(), now_text(), now_text()),
            )
            handover = get_handover(conn, handover_no)
            audit(conn, handover_no=handover_no, event_no=event["event_no"],
                  action="办理交接", actor=as_text(data.get("operator")) or as_text(data.get("from_operator")),
                  detail=f"{handover['from_shift']} -> {handover['to_shift']}，按事件移交结案资格")
        else:
            handover = existing
        view = build_view(conn, handover_no)
    return {"ok": True, "replayed": replayed,
            "message": "交接已办理，结案资格已按事件移交" + ("（交接号已存在，幂等返回）" if replayed else ""),
            "handover": handover, "view": view}


@router.get("/handovers")
def list_handovers(request: Request) -> dict[str, Any]:
    event_no = request.query_params.get("event_no") or request.query_params.get("事件号")
    status = request.query_params.get("status") or request.query_params.get("状态")
    with database() as conn:
        sql = "SELECT * FROM rh_handovers WHERE 1=1"
        params: list[Any] = []
        if event_no:
            sql += " AND event_no=?"
            params.append(event_no)
        if status:
            sql += " AND status=?"
            params.append(status)
        sql += " ORDER BY id DESC LIMIT 200"
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    return {"ok": True, "items": rows, "total": len(rows)}


@router.get("/handovers/{handover_no}")
def get_handover_view(handover_no: str) -> dict[str, Any]:
    """值班员凭原交接号重开/核对的统一视图：缺签认、可签人、两份概要的现场报告依据。"""
    with database() as conn:
        view = build_view(conn, handover_no)
    if view is None:
        raise HTTPException(404, detail=f"交接号 {handover_no} 不存在")
    return view


@router.post("/handovers/{handover_no}/accept")
def accept_handover(handover_no: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    data = normalize(body)
    with database() as conn:
        handover = get_handover(conn, handover_no)
        if handover is None:
            raise HTTPException(404, detail=f"交接号 {handover_no} 不存在")
        operator = as_text(data.get("operator")) or handover.get("to_operator") or f"{handover['to_shift']}值班员"
        conn.execute(
            "UPDATE rh_handovers SET status='已签收', to_operator=COALESCE(NULLIF(?,''),to_operator),"
            "accepted_at=COALESCE(NULLIF(accepted_at,''),?), updated_at=? WHERE handover_no=?",
            (operator, now_text(), now_text(), handover_no),
        )
        handover = get_handover(conn, handover_no)
        insert_signoff(
            conn, handover=handover, kind="交接签认", signer=operator,
            signature=as_text(data.get("signature")) or operator,
            source="交接签收", shift=handover["to_shift"],
        )
        audit(conn, handover_no=handover_no, event_no=handover["event_no"],
              action="乙班签收交接", actor=operator,
              detail="接班班签收解救报告与交接材料，承接原事件结案资格")
        view = build_view(conn, handover_no)
    return {"ok": True, "message": f"{handover['to_shift']}已签收交接号 {handover_no}",
            "handover": handover, "view": view}


@router.post("/handovers/{handover_no}/reopen")
def reopen_handover(handover_no: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    data = normalize(body)
    with database() as conn:
        handover = get_handover(conn, handover_no)
        if handover is None:
            raise HTTPException(404, detail=f"交接号 {handover_no} 不存在")
        actor = as_text(data.get("operator")) or handover.get("duty_officer") or "值班员"
        reason = as_text(data.get("reason")) or "网络恢复后核对原概要落账与签认情况"
        conn.execute(
            "UPDATE rh_handovers SET status='已重开', reopened_at=?, reopen_reason=?, "
            "duty_officer=COALESCE(NULLIF(?,''),duty_officer), updated_at=? WHERE handover_no=?",
            (now_text(), reason, actor, now_text(), handover_no),
        )
        handover = get_handover(conn, handover_no)
        audit(conn, handover_no=handover_no, event_no=handover["event_no"],
              action="值班员凭原交接号重开", actor=actor, detail=reason)
        view = build_view(conn, handover_no)
    return {"ok": True, "message": f"交接号 {handover_no} 已重开", "handover": handover, "view": view}


@router.post("/handovers/{handover_no}/reconcile")
def reconcile_handover(handover_no: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """核对（不改变状态）：重算缺哪份签认、谁还能签、甲乙概要的现场报告依据与有效概要唯一性。"""
    data = normalize(body)
    with database() as conn:
        handover = get_handover(conn, handover_no)
        if handover is None:
            raise HTTPException(404, detail=f"交接号 {handover_no} 不存在")
        actor = as_text(data.get("operator")) or handover.get("duty_officer") or "值班员"
        audit(conn, handover_no=handover_no, event_no=handover["event_no"],
              action="交接核对", actor=actor,
              detail="核对签认缺口、可签人、甲乙概要现场报告依据与唯一有效概要")
        view = build_view(conn, handover_no)
    return {
        "ok": True, "message": "核对完成", "view": view,
        "missing_kinds": view["missing_kinds"],
        "can_close": view["can_close"],
        "effective_count": view["effective_count"],
    }


@router.get("/handovers/{handover_no}/audit")
def handover_audit(handover_no: str) -> dict[str, Any]:
    with database() as conn:
        if get_handover(conn, handover_no) is None:
            raise HTTPException(404, detail=f"交接号 {handover_no} 不存在")
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM rh_audit WHERE handover_no=? ORDER BY id", (handover_no,)
        ).fetchall()]
    return {"ok": True, "items": rows, "total": len(rows)}


@router.get("/handovers/{handover_no}/material-returns")
def list_material_returns(handover_no: str) -> dict[str, Any]:
    """甲班交回的签认材料与核对结果列表（供值班员核对）。"""
    with database() as conn:
        if get_handover(conn, handover_no) is None:
            raise HTTPException(404, detail=f"交接号 {handover_no} 不存在")
        rows = []
        for r in conn.execute(
            "SELECT * FROM rh_material_returns WHERE handover_no=? ORDER BY id",
            (handover_no,),
        ).fetchall():
            item = dict(r)
            try:
                item["items"] = json.loads(item.get("items") or "[]")
            except json.JSONDecodeError:
                pass
            try:
                item["verification"] = json.loads(item.get("verification") or "{}")
            except json.JSONDecodeError:
                pass
            rows.append(item)
    return {"ok": True, "items": rows, "total": len(rows)}


# ---------------------------------------------------------------------------
# 路由：签认
# ---------------------------------------------------------------------------

@router.post("/signoffs")
def add_signoff(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    data = normalize(body)
    extra = data.get("_extra") if isinstance(data.get("_extra"), dict) else {}
    with database() as conn:
        handover = require_handover(conn, data)
        signoff, replayed = insert_signoff(
            conn, handover=handover, kind=as_text(data.get("kind")),
            signer=as_text(data.get("signer")), signature=as_text(data.get("signature")),
            signed_at=as_text(data.get("signed_at")),
            field_report_no=as_text(data.get("based_on_report") or data.get("report_no")),
            shift=norm_shift(data.get("shift")),
            source=as_text(extra.get("source")) or "签认",
        )
        audit(conn, handover_no=handover["handover_no"], event_no=handover["event_no"],
              action=f"登记签认·{signoff['kind']}", actor=signoff["signer"],
              detail=f"签名人 {signoff['signer']}" + (
                  f"，关联现场报告 {signoff['field_report_no']}" if signoff.get("field_report_no") else ""))
        view = build_view(conn, handover["handover_no"])
    return {"ok": True, "replayed": replayed,
            "message": "签认已登记" + ("（重复签认幂等返回）" if replayed else ""),
            "signoff": signoff, "missing_signoffs": view["missing_signoffs"],
            "can_close": view["can_close"]}


@router.get("/signoffs")
def list_signoffs_route(request: Request) -> dict[str, Any]:
    handover_no = request.query_params.get("handover_no") or request.query_params.get("交接号")
    event_no = request.query_params.get("event_no") or request.query_params.get("事件号")
    with database() as conn:
        if handover_no:
            rows = list_signoffs(conn, handover_no)
        elif event_no:
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM rh_signoffs WHERE event_no=? ORDER BY id", (event_no,)
            ).fetchall()]
        else:
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM rh_signoffs ORDER BY id DESC LIMIT 200").fetchall()]
    return {"ok": True, "items": rows, "total": len(rows)}


# ---------------------------------------------------------------------------
# 路由：概要提交 / 旧请求重送 / 回执核对
# ---------------------------------------------------------------------------

SUMMARY_FIELDS = ("arrived_at", "rescued_at", "rescue_unit", "summary")


def _summary_payload(data: dict[str, Any]) -> dict[str, Any]:
    return {key: as_text(data.get(key)) for key in SUMMARY_FIELDS}


@router.post("/summaries")
def submit_summary(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """提交概要；request_no 为客户端旧请求号，重送同一旧请求幂等返回原记录。"""
    data = normalize(body)
    request_no = as_text(data.get("request_no"))
    if not request_no:
        raise HTTPException(422, detail={"missing": ["request_no"],
                                        "message": "概要提交必须携带请求号（旧请求号/幂等键）"})
    with database() as conn:
        handover = require_handover(conn, data)
        event_no = handover["event_no"]
        event = get_event(conn, event_no)  # type: ignore[assignment]

        basis_no = as_text(data.get("based_on_report") or data.get("report_no"))
        basis = None
        if basis_no:
            basis = get_report(conn, basis_no)
            if basis is None or basis["event_no"] != event_no:
                raise HTTPException(404, detail=f"依据的现场报告 {basis_no} 不属于事件 {event_no}")

        payload = _summary_payload(data)
        # 原到场时间以「到场报告」登记的实际到场时间为锚，概要不得改写
        original_arrival = next(
            (r.get("arrived_at", "") for r in list_reports(conn, event_no)
             if r.get("report_kind") == "到场报告" and r.get("arrived_at")),
            "",
        )
        if payload["arrived_at"] and original_arrival and payload["arrived_at"][:16] != original_arrival[:16]:
            raise HTTPException(409, detail={
                "message": f"概要到达时间 {payload['arrived_at']} 与原到场时间 {original_arrival} 不一致；"
                           "原到场时间以实际到场人的现场报告为准，不得改写",
                "original_arrived_at": original_arrival,
                "attempted_arrived_at": payload["arrived_at"],
            })
        if not payload["arrived_at"] and original_arrival:
            payload["arrived_at"] = original_arrival

        fingerprint = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        existing = conn.execute(
            "SELECT * FROM rh_submissions WHERE request_no=?", (request_no,)
        ).fetchone()

        if existing is not None:
            existing = dict(existing)
            old_payload = json.loads(existing.get("payload") or "{}")
            old_fingerprint = json.dumps(
                {k: str(old_payload.get(k, "")) for k in SUMMARY_FIELDS},
                ensure_ascii=False, sort_keys=True,
            )
            if old_fingerprint != fingerprint:
                raise HTTPException(409, detail={
                    "message": f"请求号 {request_no} 已用于另一份概要内容，重复投递内容冲突",
                    "request_no": request_no,
                })
            conn.execute(
                "UPDATE rh_submissions SET replay_count=replay_count+1, updated_at=? WHERE request_no=?",
                (now_text(), request_no),
            )
            sub_row = conn.execute("SELECT * FROM rh_submissions WHERE request_no=?",
                                  (request_no,)).fetchone()
            submission = serialize_submission(dict(sub_row))
            replayed = True
            audit(conn, handover_no=handover["handover_no"], event_no=event_no,
                  action="重送旧概要请求（幂等）", actor=as_text(data.get("author")) or submission.get("author", ""),
                  detail=f"{request_no} 第 {submission['replay_count']} 次重送，返回原落账记录")
        else:
            ts = now_text()
            receipt_no = f"RC-{request_no}"
            cur = conn.execute(
                "INSERT INTO rh_submissions(request_no,handover_no,event_no,shift,author,"
                "based_on_report,payload,arrived_at,rescued_at,rescue_unit,summary_text,"
                "status,source,effective,replay_count,receipt_no,receipt_at,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (request_no, handover["handover_no"], event_no,
                 norm_shift(data.get("shift"), handover.get("to_shift") or ""),
                 as_text(data.get("author")) or as_text(data.get("operator")),
                 basis_no, json.dumps(payload, ensure_ascii=False),
                 payload["arrived_at"], payload["rescued_at"], payload["rescue_unit"],
                 payload["summary"], "已落账", as_text(data.get("_extra", {}).get("source")) or "概要提交",
                 0, 0, receipt_no, ts, ts, ts),
            )
            # 附带的签认材料一并登记
            for item in data.get("signoffs") or []:
                if isinstance(item, dict):
                    try:
                        insert_signoff(
                            conn, handover=handover,
                            kind=item.get("kind") or item.get("签认类型"),
                            signer=item.get("signer") or item.get("签名人"),
                            signature=item.get("signature") or item.get("签名", ""),
                            signed_at=item.get("signed_at") or item.get("签名时间", ""),
                            field_report_no=item.get("field_report_no")
                            or item.get("现场报告号") or basis_no or "",
                            shift=norm_shift(item.get("shift") or data.get("shift")),
                            source="概要附带签认",
                        )
                    except HTTPException:
                        raise
            submission = serialize_submission(dict(conn.execute(
                "SELECT * FROM rh_submissions WHERE id=?", (cur.lastrowid,)).fetchone()))
            replayed = False
            audit(conn, handover_no=handover["handover_no"], event_no=event_no,
                  action="提交概要", actor=submission.get("author", ""),
                  detail=f"{request_no}（{submission['shift']}）依据 {basis_no or '未指定现场报告'} 落账，"
                         f"回执 {receipt_no}")

        recon = {
            "event_no": event_no,
            "version_count": len(list_submissions(conn, event_no)),
            "effective_count": sum(1 for s in list_submissions(conn, event_no) if s["effective"]),
            "effective_request_no": next(
                (s["request_no"] for s in list_submissions(conn, event_no) if s["effective"]), None),
        }
        view = build_view(conn, handover["handover_no"])
    return {
        "ok": True, "replayed": replayed,
        "message": ("旧请求重送成功，返回原概要记录（幂等）" if replayed
                    else "概要已落账并生成成功回执"),
        "submission": submission,
        "receipt": submission.get("receipt"),
        "reconciliation": recon,
        "effective_summary": view["effective_summary"],
        "view": view,
    }


@router.get("/summaries")
def list_summaries(request: Request) -> dict[str, Any]:
    handover_no = request.query_params.get("handover_no") or request.query_params.get("交接号")
    event_no = request.query_params.get("event_no") or request.query_params.get("事件号")
    with database() as conn:
        if handover_no:
            handover = get_handover(conn, handover_no)
            if handover is None:
                raise HTTPException(404, detail=f"交接号 {handover_no} 不存在")
            event_no = handover["event_no"]
        if event_no:
            rows = [serialize_submission(dict(r)) for r in list_submissions(conn, event_no)]
        else:
            rows = [serialize_submission(dict(r)) for r in conn.execute(
                "SELECT * FROM rh_submissions ORDER BY id DESC LIMIT 200").fetchall()]
    return {"ok": True, "items": rows, "total": len(rows)}


@router.post("/requests/probe")
def probe_request(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """落账核对：网络恢复后用旧请求号探测原提交是否从未落账（始终 200，found 表明结果）。"""
    data = normalize(body)
    request_no = as_text(data.get("request_no"))
    if not request_no:
        raise HTTPException(422, detail={"missing": ["request_no"]})
    with database() as conn:
        row = conn.execute("SELECT * FROM rh_submissions WHERE request_no=?", (request_no,)).fetchone()
        if row is None:
            return {"ok": True, "found": False, "landed": False, "request_no": request_no,
                    "submission": None, "receipt": None,
                    "message": "未查到该请求的落账记录：原提交可能从未受理"}
        submission = serialize_submission(dict(row))
    return {"ok": True, "found": True, "landed": True, "request_no": request_no,
            "submission": submission, "receipt": submission.get("receipt"),
            "message": "原请求已落账，可取得成功回执"}


@router.get("/requests/{request_no}")
def get_request(request_no: str) -> dict[str, Any]:
    with database() as conn:
        row = conn.execute("SELECT * FROM rh_submissions WHERE request_no=?", (request_no,)).fetchone()
    if row is None:
        raise HTTPException(404, detail={
            "found": False, "request_no": request_no,
            "message": "原提交从未落账，请求号无记录",
        })
    return {"ok": True, "found": True, "submission": serialize_submission(dict(row))}


@router.get("/requests/{request_no}/receipt")
def get_receipt(request_no: str) -> dict[str, Any]:
    with database() as conn:
        row = conn.execute("SELECT * FROM rh_submissions WHERE request_no=?", (request_no,)).fetchone()
    if row is None:
        raise HTTPException(404, detail={
            "request_no": request_no, "delivered": False,
            "message": "没有成功回执：原概要提交未受理/未落账",
        })
    submission = serialize_submission(dict(row))
    return {"ok": True, "request_no": request_no, "receipt": submission.get("receipt"),
            "submission_status": submission["status"], "effective": submission["effective"]}


@router.post("/requests/{request_no}/receipt")
def deliver_receipt(request_no: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """模拟网络恢复后成功回执送达客户端（登记客户端取回执时间）。"""
    data = normalize(body)
    with database() as conn:
        row = conn.execute("SELECT * FROM rh_submissions WHERE request_no=?", (request_no,)).fetchone()
        if row is None:
            raise HTTPException(404, detail={
                "request_no": request_no, "delivered": False,
                "message": "原提交未落账，无回执可送达",
            })
        if not row["receipt_delivered_at"]:
            conn.execute("UPDATE rh_submissions SET receipt_delivered_at=? WHERE request_no=?",
                         (now_text(), request_no))
            audit(conn, event_no=row["event_no"], handover_no=row["handover_no"],
                  action="成功回执送达", actor=as_text(data.get("operator")) or "网络恢复",
                  detail=f"{request_no} 回执 {row['receipt_no']} 已送达")
        row = conn.execute("SELECT * FROM rh_submissions WHERE request_no=?", (request_no,)).fetchone()
    submission = serialize_submission(dict(row))
    return {"ok": True, "delivered": True, "request_no": request_no,
            "receipt": submission.get("receipt")}


@router.post("/requests/{request_no}/resend")
def resend_stored_request(request_no: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """对已落账旧请求做服务端重放：幂等返回原概要与回执，绝不产生第二份概要。

    客户端把旧请求体原样重送到 ``POST /summaries``（同 request_no + 同内容）走的是
    同一幂等路径；本端点用于仅按请求号触发一次服务端重放/核对。
    """
    data = normalize(body)
    with database() as conn:
        row = conn.execute("SELECT * FROM rh_submissions WHERE request_no=?", (request_no,)).fetchone()
        if row is None:
            raise HTTPException(404, detail={
                "request_no": request_no, "found": False,
                "message": "原请求从未落账，无原记录可重放；请用 /summaries 携带原请求内容重送",
            })
        conn.execute(
            "UPDATE rh_submissions SET replay_count=replay_count+1, updated_at=? WHERE request_no=?",
            (now_text(), request_no),
        )
        audit(conn, handover_no=row["handover_no"], event_no=row["event_no"],
              action="重送旧请求（服务端重放）",
              actor=as_text(data.get("operator")) or row["author"] or "值班员",
              detail=f"{request_no} 重放，仍对应同一份概要")
        row = conn.execute("SELECT * FROM rh_submissions WHERE request_no=?", (request_no,)).fetchone()
        submission = serialize_submission(dict(row))
        view = build_view(conn, row["handover_no"])
    return {
        "ok": True, "replayed": True, "request_no": request_no,
        "message": "旧请求已重放，返回原落账概要（不会产生第二份）",
        "submission": submission, "receipt": submission.get("receipt"),
        "effective_count": view["effective_count"],
        "effective_summary": view["effective_summary"],
    }


@router.post("/summaries/{request_no}/resend")
def resend_summary_alias(request_no: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """``/summaries/{request_no}/resend`` 别名，语义同请求重放。"""
    return resend_stored_request(request_no, body)


@router.get("/effective-summaries")
def list_effective_summaries(request: Request) -> dict[str, Any]:
    """已经生效的概要一直可查：列出全部事件的唯一有效概要。"""
    elevator = request.query_params.get("elevator_code") or request.query_params.get("电梯编号")
    with database() as conn:
        sql = ("SELECT s.*, h.handover_no, h.status AS handover_status, e.elevator_code, e.trapped_at "
               "FROM rh_submissions s "
               "LEFT JOIN rh_handovers h ON h.handover_no=s.handover_no "
               "LEFT JOIN rh_events e ON e.event_no=s.event_no "
               "WHERE s.effective=1")
        params: list[Any] = []
        if elevator:
            sql += " AND e.elevator_code=?"
            params.append(elevator)
        sql += " ORDER BY s.updated_at DESC LIMIT 200"
        rows = [serialize_submission(dict(r)) for r in conn.execute(sql, params).fetchall()]
    return {"ok": True, "items": rows, "total": len(rows)}


# ---------------------------------------------------------------------------
# 路由：甲班交回先前签过的材料供核对
# ---------------------------------------------------------------------------

@router.post("/handovers/{handover_no}/material-returns")
def return_materials(handover_no: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    data = normalize(body)
    with database() as conn:
        handover = get_handover(conn, handover_no)
        if handover is None:
            raise HTTPException(404, detail=f"交接号 {handover_no} 不存在")
        event_no = handover["event_no"]
        return_no = as_text(data.get("return_no")) or gen_no("CL")
        request_no = as_text(data.get("request_no")) or gen_no("REQ-MR")
        basis_no = as_text(data.get("based_on_report") or data.get("report_no"))
        if basis_no:
            basis = get_report(conn, basis_no)
            if basis is None or basis["event_no"] != event_no:
                raise HTTPException(404, detail=f"现场报告 {basis_no} 不属于事件 {event_no}")

        # 1) 登记交回的签认材料（含先前已签的到场/解救签认），并做归属核对
        checks: list[dict[str, Any]] = []
        raw_signoffs = list(data.get("signoffs") or [])
        for item in data.get("materials") or []:
            if isinstance(item, dict) and (item.get("kind") or item.get("签认类型")
                                           or item.get("signer") or item.get("签名人")):
                raw_signoffs.append(item)
        for item in raw_signoffs:
            kind = norm_kind(item.get("kind") or item.get("签认类型"))
            signer = as_text(item.get("signer") or item.get("签名人"))
            report_no = as_text(item.get("field_report_no") or item.get("现场报告号") or basis_no)
            try:
                signoff, _ = insert_signoff(
                    conn, handover=handover, kind=kind, signer=signer,
                    signature=as_text(item.get("signature") or item.get("签名")) or signer,
                    signed_at=as_text(item.get("signed_at") or item.get("签名时间")),
                    field_report_no=report_no,
                    shift=norm_shift(item.get("shift") or data.get("shift"), handover["from_shift"]),
                    source="甲班交回材料",
                )
                check = {"kind": kind, "signer": signer, "field_report_no": report_no, "ok": True}
                if kind == "到场签认" and report_no:
                    report = get_report(conn, report_no)
                    expected = report.get("reporter") if report else ""
                    check["expected_arriver"] = expected
                    check["ok"] = (not expected) or signer == expected
                    if not check["ok"]:
                        checks.append(check)
                        raise HTTPException(409, detail={
                            "message": f"交回材料中的到场签名「{signer}」与实际到场人「{expected}」不符",
                            "checks": checks,
                        })
                checks.append(check)
            except HTTPException:
                raise

        # 2) 交回的概要内容作为该旧请求的版本入册（来源：材料交回，待核对，不直接生效）
        payload = _summary_payload(data)
        existing_sub = conn.execute(
            "SELECT * FROM rh_submissions WHERE request_no=?", (request_no,)
        ).fetchone()
        if existing_sub is None:
            ts = now_text()
            conn.execute(
                "INSERT INTO rh_submissions(request_no,handover_no,event_no,shift,author,"
                "based_on_report,payload,arrived_at,rescued_at,rescue_unit,summary_text,"
                "status,source,effective,replay_count,return_no,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (request_no, handover_no, event_no,
                 norm_shift(data.get("shift"), handover["from_shift"]),
                 as_text(data.get("operator")) or handover.get("from_operator") or handover["from_shift"],
                 basis_no, json.dumps(payload, ensure_ascii=False),
                 payload["arrived_at"], payload["rescued_at"], payload["rescue_unit"],
                 payload["summary"], "交回核对", "材料交回", 0, 0, return_no, ts, ts),
            )
        else:
            conn.execute("UPDATE rh_submissions SET return_no=?, updated_at=? WHERE request_no=?",
                         (return_no, now_text(), request_no))

        items = data.get("materials") or []
        verification = {
            "result": "一致" if all(c.get("ok", True) for c in checks) else "不符",
            "checks": checks,
            "note": as_text(data.get("note")) or "交回签名与现场报告实际到场人核对",
        }
        conn.execute(
            "INSERT INTO rh_material_returns(return_no,handover_no,event_no,shift,operator,"
            "request_no,based_on_report,items,verification,returned_at,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (return_no, handover_no, event_no,
             norm_shift(data.get("shift"), handover["from_shift"]),
             as_text(data.get("operator")) or handover.get("from_operator", ""),
             request_no, basis_no, json.dumps(items, ensure_ascii=False),
             json.dumps(verification, ensure_ascii=False), now_text(), now_text()),
        )
        audit(conn, handover_no=handover_no, event_no=event_no,
              action="交回先前签过的材料供核对",
              actor=as_text(data.get("operator")) or handover.get("from_operator", ""),
              detail=f"{return_no} 对应旧请求 {request_no}，核对结果：{verification['result']}")
        view = build_view(conn, handover_no)
        returned = row_dict(conn.execute(
            "SELECT * FROM rh_material_returns WHERE return_no=?", (return_no,)).fetchone())
    return {"ok": True, "message": f"材料已交回并核对：{verification['result']}",
            "material_return": returned, "verification": verification, "view": view}


# ---------------------------------------------------------------------------
# 路由：值班员结案（唯一有效概要生效并回写救援记录）
# ---------------------------------------------------------------------------

def sync_rescue_record(event: dict[str, Any], target: dict[str, Any]) -> dict[str, Any]:
    """把有效概要回写到 workbench rescue 记录；原到场时间不同则保留原值。"""
    rid = event.get("rescue_id")
    if not rid:
        for row in store.rows("rescue"):
            if row.get("电梯编号") == event.get("elevator_code") and str(
                row.get("困人时间", "")
            )[:16] == str(event.get("trapped_at", ""))[:16]:
                rid = row.get("id")
                break
    if not rid:
        return {"synced": False, "reason": "未关联 workbench 救援记录"}
    payload = target.get("summary_data") or {}
    notes: list[str] = []
    result: dict[str, Any] = {"synced": False, "rescue_id": rid, "notes": notes}
    with store.edit("rescue"):
        row = next((r for r in store.rows("rescue") if r.get("id") == int(rid)), None)
        if row is None:
            result["reason"] = "救援记录不存在"
            return result
        if payload.get("rescued_at"):
            row["解救时间"] = payload["rescued_at"]
        if payload.get("rescue_unit"):
            row["救援单位"] = payload["rescue_unit"]
        if payload.get("summary"):
            row["总结"] = payload["summary"]
        arrival = payload.get("arrived_at") or target.get("arrived_at") or ""
        if arrival:
            old = str(row.get("到达时间") or "")
            if old and str(old)[:16] != str(arrival)[:16]:
                notes.append(f"保留实际到场人原到场时间 {old}，未采用概要值 {arrival}")
            else:
                row["到达时间"] = arrival
        row["status"] = "已确认"
        row["pending"] = False
        row["abnormal"] = False
        row["事件号"] = event.get("event_no", "")
        result["synced"] = True
    return result


@router.post("/handovers/{handover_no}/close")
def close_handover(handover_no: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    data = normalize(body)
    sync_info: dict[str, Any] = {}
    with database() as conn:
        handover = get_handover(conn, handover_no)
        if handover is None:
            raise HTTPException(404, detail=f"交接号 {handover_no} 不存在")
        event = get_event(conn, handover["event_no"])  # type: ignore[assignment]

        target_no = as_text(data.get("request_no") or data.get("summary_request_no"))
        submissions = list_submissions(conn, handover["event_no"])
        if target_no:
            target_row = next((s for s in submissions if s["request_no"] == target_no), None)
            if target_row is None:
                raise HTTPException(404, detail=f"概要请求 {target_no} 不属于交接号 {handover_no}")
        else:
            landed = [s for s in submissions if s["status"] in ("已落账", "交回核对")]
            if not landed:
                raise HTTPException(409, detail={"message": "事件尚无任何概要版本，无法结案"})
            target_row = sorted(landed, key=lambda s: s["id"])[0]
            target_no = target_row["request_no"]

        if handover["status"] == "已结案":
            effective = next((s for s in submissions if s["effective"]), None)
            if effective and effective["request_no"] != target_no:
                raise HTTPException(409, detail={
                    "message": f"事件已结案，唯一有效概要为 {effective['request_no']}，"
                               f"不能再以 {target_no} 结案",
                    "effective_request_no": effective["request_no"],
                })

        # 值班员结案签认（未单独签署时，结案动作本身即值班签认）
        operator = as_text(data.get("operator")) or handover.get("duty_officer") or "值班员"
        if not any(s["kind"] == "结案签认" for s in list_signoffs(conn, handover_no)):
            insert_signoff(
                conn, handover=handover, kind="结案签认", signer=operator,
                signature=as_text(data.get("signature")) or operator,
                source="值班结案",
            )

        view = build_view(conn, handover_no)
        if not view["can_close"]:
            raise HTTPException(409, detail={
                "message": "签认不齐，不能结案",
                "missing_signoffs": view["missing_signoffs"],
                "missing_kinds": view["missing_kinds"],
                "eligible_signers": view["eligible_signers"],
                "can_close": False,
            })

        ts = now_text()
        # 同一事件仅一份有效概要：先把其余版本归档（保留可查），再提升目标版本；
        # 库内还有 partial unique index ux_rh_one_effective 兜底。
        conn.execute(
            "UPDATE rh_submissions SET effective=0, status='已存档', updated_at=? "
            "WHERE event_no=? AND request_no<>?",
            (ts, handover["event_no"], target_no),
        )
        conn.execute("UPDATE rh_submissions SET effective=1, status='已生效', updated_at=? "
                     "WHERE request_no=?", (ts, target_no))
        conn.execute(
            "UPDATE rh_handovers SET status='已结案', closed_at=?, close_request_no=?, "
            "duty_officer=COALESCE(NULLIF(?,''),duty_officer), updated_at=? WHERE handover_no=?",
            (ts, target_no, operator, ts, handover_no),
        )
        conn.execute("UPDATE rh_events SET status='已结案', updated_at=? WHERE event_no=?",
                     (ts, handover["event_no"]))
        audit(conn, handover_no=handover_no, event_no=handover["event_no"],
              action="值班员结案", actor=operator,
              detail=f"以概要请求 {target_no} 作为唯一有效概要结案；甲乙版本保留可查")
        closed_handover = get_handover(conn, handover_no)
        view = build_view(conn, handover_no)
        target = serialize_submission(dict(conn.execute(
            "SELECT * FROM rh_submissions WHERE request_no=?", (target_no,)).fetchone()))
        sync_info = sync_rescue_record(event, target)

    return {
        "ok": True,
        "message": f"事件 {handover['event_no']} 已在原事件上结案，唯一有效概要：{target_no}",
        "handover": closed_handover,
        "effective_summary": target,
        "rescue_sync": sync_info,
        "view": view,
    }


# ---------------------------------------------------------------------------
# 路径别名：同一套办理逻辑暴露给常见的资源命名习惯
# （这些路由随 router 一起挂载到 /api/rescue-handover、
#   /api/business/rescue-handover 与 /api/rescue 三个前缀）
# ---------------------------------------------------------------------------

def _path_sign(handover_no: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """路径式签认：/handover/{交接号}/sign，交接号以路径为准。"""
    return add_signoff({**(body or {}), "handover_no": handover_no})


def _path_summary(handover_no: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """路径式概要提交：/handover/{交接号}/summary，交接号以路径为准。"""
    return submit_summary({**(body or {}), "handover_no": handover_no})


# 单数 handover 资源（在 /api/rescue 前缀下即 /api/rescue/handover/...）
router.add_api_route("/handover", create_handover, methods=["POST"])
router.add_api_route("/handover/{handover_no}", get_handover_view, methods=["GET"])
router.add_api_route("/handover/{handover_no}/accept", accept_handover, methods=["POST"])
router.add_api_route("/handover/{handover_no}/reopen", reopen_handover, methods=["POST"])
router.add_api_route("/handover/{handover_no}/close", close_handover, methods=["POST"])
router.add_api_route("/handover/{handover_no}/sign", _path_sign, methods=["POST"])
router.add_api_route("/handover/{handover_no}/summary", _path_summary, methods=["POST"])
router.add_api_route(
    "/handover/{handover_no}/material-return", return_materials, methods=["POST"])

# cases 别名：困人事件即案件
router.add_api_route("/cases", create_event, methods=["POST"])
router.add_api_route("/cases", list_events, methods=["GET"])
router.add_api_route("/cases/{event_no}", get_event_detail, methods=["GET"])

# site-reports 别名：现场报告
router.add_api_route("/site-reports", create_field_report, methods=["POST"])
router.add_api_route("/site-reports", list_field_reports, methods=["GET"])

# 落账核对的另一种动作命名
router.add_api_route("/requests/check", probe_request, methods=["POST"])
