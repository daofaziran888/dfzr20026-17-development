"""困人事件交接结案：按事件移交结案资格的端到端场景测试。

覆盖需求叙述中的两条网络恢复分支与全部硬性核对点：
1. 甲班原概要已落账、成功回执可达：两班重送旧请求只产生一份有效概要；
2. 甲班原提交从未落账：值班员凭原交接号重开，看到缺签认/可签人/甲乙概要各自依据的现场报告；
   乙班在原事件上办完，甲班交回先前签过的材料供核对，重送后仍只有一份有效概要；
3. 原到场时间与签名始终归属于实际到场人（代签/篡改时间被拒，回写不覆盖原到场时间）；
4. 同一电梯的下一次困人救援是独立事件，可独立交接、独立结案。
"""
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient


class RescueHandoverScenarioTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work_dir = tempfile.mkdtemp(prefix="rh-handover-test-")
        cls._saved_env = {
            key: os.environ.get(key)
            for key in ("WORKBENCH_DB", "DISPATCH_DB", "RESCUE_HANDOVER_DB")
        }
        os.environ["WORKBENCH_DB"] = str(Path(cls.work_dir) / "workbench.sqlite3")
        os.environ["DISPATCH_DB"] = str(Path(cls.work_dir) / "dispatch.sqlite3")
        os.environ["RESCUE_HANDOVER_DB"] = str(Path(cls.work_dir) / "handover.sqlite3")
        from app.main import app

        cls.app = app
        cls.client = TestClient(app)
        cls.addClassCleanup(shutil.rmtree, cls.work_dir, ignore_errors=True)
        cls.addClassCleanup(cls._restore_env)

    @classmethod
    def _restore_env(cls):
        for key, value in cls._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.rh_db = Path(self.tmp.name) / "rescue_handover.sqlite3"
        self._env = patch.dict(os.environ, {"RESCUE_HANDOVER_DB": str(self.rh_db)})
        self._env.start()
        self.addCleanup(self._env.stop)
        self.addCleanup(self.tmp.cleanup)
        self.tag = uuid4().hex[:8]
        self.code = f"TJ-HO-{self.tag}"
        self.trapped = "2026-12-01 10:30"
        self.arrival_a = "2026-12-01 10:42"
        self.rescued = "2026-12-01 11:05"
        self.ev = f"EV-{self.tag}"
        self.jj = f"JJ-{self.tag}"
        self.fr_a = f"XC-{self.tag}-A"
        self.fr_b = f"XC-{self.tag}-B"
        self.req_a = f"REQ-A-{self.tag}"
        self.req_b = f"REQ-B-{self.tag}"

    # --  helpers ---------------------------------------------------------

    def create_rescue_report(self, *, code=None, trapped=None, arrival=None,
                             rescued=None, summary=""):
        resp = self.client.post("/api/rescue", json={"values": {
            "电梯编号": code or self.code,
            "困人时间": trapped or self.trapped,
            "被困人数": "2",
            "到达时间": arrival or self.arrival_a,
            "解救时间": rescued or self.rescued,
            "救援单位": "三菱电梯维保中心",
            "总结": summary,
        }})
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertTrue(body["ok"], body)
        return body["entry"]["id"]

    def create_event(self, rescue_id=None, *, event_no=None, code=None, trapped=None):
        resp = self.client.post("/api/rescue-handover/events", json={
            "事件号": event_no or self.ev,
            "电梯编号": code or self.code,
            "困人时间": trapped or self.trapped,
            "被困人数": "2",
            "rescue_id": rescue_id,
        })
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["event"]

    def create_report(self, report_no, reporter, arrived_at, kind="到场报告",
                      reported_at=None, content="现场情况记录", signature=None):
        resp = self.client.post("/api/rescue-handover/field-reports", json={
            "报告号": report_no,
            "event_no": self.ev,
            "报告类型": kind,
            "报告人": reporter,
            "到达时间": arrived_at,
            "报告时间": reported_at or (arrived_at or "2026-12-01 10:45"),
            "内容": content,
            "签名": signature or reporter,
        })
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["field_report"]

    def create_handover(self, handover_no=None, *, from_operator="马东",
                        to_operator="周敏", duty="赵磊"):
        resp = self.client.post("/api/rescue-handover/handovers", json={
            "交接号": handover_no or self.jj,
            "事件号": self.ev,
            "交班班": "甲班",
            "接班班": "乙班",
            "交班人": from_operator,
            "签收人": to_operator,
            "值班员": duty,
        })
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["handover"]

    def sign(self, kind, signer, *, handover_no=None, report_no="", status=200):
        payload = {
            "handover_no": handover_no or self.jj,
            "签认类型": kind,
            "签名人": signer,
            "签名": signer,
        }
        if report_no:
            payload["现场报告号"] = report_no
        resp = self.client.post("/api/rescue-handover/signoffs", json=payload)
        self.assertEqual(resp.status_code, status, resp.text)
        return resp.json()

    def submit_summary(self, request_no, *, shift, author, basis, arrived=None,
                       rescued=None, unit="三菱电梯维保中心", summary="概要内容",
                       status=200):
        payload = {
            "request_no": request_no,
            "handover_no": self.jj,
            "shift": shift,
            "author": author,
            "based_on_report": basis,
            "到达时间": arrived or self.arrival_a,
            "解救时间": rescued or self.rescued,
            "救援单位": unit,
            "总结": summary,
        }
        resp = self.client.post("/api/rescue-handover/summaries", json=payload)
        self.assertEqual(resp.status_code, status, resp.text)
        return resp.json(), payload

    def view(self, handover_no=None, prefix="/api/rescue-handover"):
        resp = self.client.get(f"{prefix}/handovers/{handover_no or self.jj}")
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    # --  分支一：甲班原概要已落账，回执可达 --------------------------------

    def test_01_receipt_arrives_both_resends_yield_one_effective(self):
        rid = self.create_rescue_report()
        self.create_event(rid)
        self.create_report(self.fr_a, "张伟", self.arrival_a,
                           content="张伟、刘洋首批到场，轿厢内2人，门机变频器过载")
        self.create_handover()

        # 甲班交班前已完成到场签认与解救签认，并发出原概要（服务端已落账）
        self.sign("到场签认", "张伟", report_no=self.fr_a)
        self.sign("解救签认", "张伟")
        a_body, a_payload = self.submit_summary(
            self.req_a, shift="甲班", author="马东", basis=self.fr_a,
            summary="变频器过载保护动作，复位后门机恢复；甲班已签报解救，概要交班前发出")
        self.assertFalse(a_body["replayed"])
        self.assertIsNotNone(a_body["receipt"])
        self.assertEqual(a_body["receipt"]["status"], "成功")

        # 乙班签收，只看到解救报告；随后登记自己的复核现场报告并补录乙版概要
        resp = self.client.post(f"/api/rescue-handover/handovers/{self.jj}/accept",
                                json={"operator": "周敏"})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.create_report(self.fr_b, "周敏", "2026-12-01 11:12", kind="复核报告",
                           reported_at="2026-12-01 11:18",
                           content="乙班交接后复核现场，设备已恢复，补录缺项")
        self.sign("到场签认", "周敏", report_no=self.fr_b)
        b_body, b_payload = self.submit_summary(
            self.req_b, shift="乙班", author="周敏", basis=self.fr_b,
            summary="乙班复核补录：现场设备恢复正常，被困人员已安全移出，材料补齐")
        self.assertFalse(b_body["replayed"])

        # 网络恢复：甲班原概要的成功回执可取
        receipt = self.client.get(f"/api/rescue-handover/requests/{self.req_a}/receipt")
        self.assertEqual(receipt.status_code, 200, receipt.text)
        self.assertEqual(receipt.json()["receipt"]["status"], "成功")
        probe = self.client.post("/api/rescue-handover/requests/probe",
                                 json={"request_no": self.req_a})
        self.assertTrue(probe.json()["found"])

        # 值班员凭原交接号重开：只剩结案签认缺失，可签人是值班员赵磊
        reopen = self.client.post(f"/api/rescue-handover/handovers/{self.jj}/reopen",
                                  json={"operator": "赵磊", "reason": "网络恢复后核对回执"})
        self.assertEqual(reopen.status_code, 200, reopen.text)
        view = reopen.json()["view"]
        self.assertEqual(view["missing_kinds"], ["结案签认"])
        close_item = next(i for i in view["checklist"] if i["kind"] == "结案签认")
        self.assertIn("赵磊", [s["name"] for s in close_item["eligible_signers"]])

        # 甲乙两份分别依据哪次现场报告，必须一目了然
        basis_map = {s["request_no"]: s["based_on_report"] for s in view["submissions"]}
        self.assertEqual(basis_map[self.req_a], self.fr_a)
        self.assertEqual(basis_map[self.req_b], self.fr_b)
        a_ver = next(s for s in view["submissions"] if s["request_no"] == self.req_a)
        self.assertEqual(a_ver["based_on_report_detail"]["reporter"], "张伟")
        self.assertEqual(a_ver["based_on_report_detail"]["arrived_at"], self.arrival_a)
        b_ver = next(s for s in view["submissions"] if s["request_no"] == self.req_b)
        self.assertEqual(b_ver["based_on_report_detail"]["reporter"], "周敏")

        # 代签与篡改原到场时间必须被拒
        bad = self.sign("到场签认", "马东", report_no=self.fr_a, status=409)
        self.assertIn("实际到场人", bad["detail"]["message"])
        tamper = self.client.post("/api/rescue-handover/summaries", json={
            "request_no": f"REQ-TAMPER-{self.tag}", "handover_no": self.jj,
            "shift": "甲班", "author": "马东", "based_on_report": self.fr_a,
            "到达时间": "2026-12-01 09:00", "总结": "篡改到场时间"})
        self.assertEqual(tamper.status_code, 409, tamper.text)

        # 值班员签署结案签认并以甲班原概要结案
        self.sign("结案签认", "赵磊")
        close = self.client.post(f"/api/rescue-handover/handovers/{self.jj}/close",
                                 json={"request_no": self.req_a, "operator": "赵磊"})
        self.assertEqual(close.status_code, 200, close.text)
        close_body = close.json()
        self.assertEqual(close_body["effective_summary"]["request_no"], self.req_a)
        self.assertEqual(close_body["view"]["effective_count"], 1)
        self.assertTrue(close_body["rescue_sync"]["synced"])

        # 两班分别重送旧请求：全部幂等返回，不产生新概要
        replay_a = self.client.post("/api/rescue-handover/summaries", json=a_payload)
        self.assertEqual(replay_a.status_code, 200, replay_a.text)
        self.assertTrue(replay_a.json()["replayed"])
        self.assertEqual(replay_a.json()["submission"]["replay_count"], 1)
        replay_b = self.client.post("/api/rescue-handover/summaries", json=b_payload)
        self.assertTrue(replay_b.json()["replayed"])

        view = self.view()
        self.assertEqual(len(view["submissions"]), 2)
        self.assertEqual(view["effective_count"], 1)
        self.assertEqual(view["effective_summary"]["request_no"], self.req_a)
        b_row = next(s for s in view["submissions"] if s["request_no"] == self.req_b)
        self.assertFalse(b_row["effective"])
        self.assertEqual(b_row["status"], "已存档")
        self.assertEqual(view["handover"]["status"], "已结案")

        # 已生效概要一直可查（主前缀与业务别名）
        eff = self.client.get("/api/rescue-handover/effective-summaries",
                              params={"elevator_code": self.code})
        self.assertEqual(eff.status_code, 200, eff.text)
        eff_nos = [i["request_no"] for i in eff.json()["items"]]
        self.assertIn(self.req_a, eff_nos)
        alias_view = self.client.get(
            f"/api/business/rescue-handover/handovers/{self.jj}")
        self.assertEqual(alias_view.status_code, 200)
        self.assertEqual(alias_view.json()["handover"]["handover_no"], self.jj)
        alias2 = self.client.get(f"/api/rescue/handovers/{self.jj}")
        self.assertEqual(alias2.status_code, 200)

        # 回写救援记录：状态已确认，原到场时间与实际到场人签名归属不变
        rescue = self.client.get(f"/api/rescue/{rid}")
        self.assertEqual(rescue.status_code, 200, rescue.text)
        rrow = rescue.json()
        self.assertEqual(rrow["status"], "已确认")
        self.assertEqual(rrow["到达时间"], self.arrival_a)
        self.assertIn("甲班已签报解救", rrow["总结"])
        self.assertEqual(rrow["事件号"], self.ev)
        fr_a_view = self.client.get("/api/rescue-handover/field-reports",
                                    params={"event_no": self.ev}).json()["items"]
        fr_a_row = next(r for r in fr_a_view if r["report_no"] == self.fr_a)
        self.assertEqual(fr_a_row["reporter"], "张伟")
        self.assertEqual(fr_a_row["arrived_at"], self.arrival_a)

    # --  分支二：甲班原提交从未落账，乙班办完，甲班交回材料核对 --------------

    def test_02_original_never_landed_b_completes_a_returns_materials(self):
        rid = self.create_rescue_report(summary="")
        self.create_event(rid)
        self.create_report(self.fr_a, "张伟", self.arrival_a,
                           content="甲班到场首报，人员已救出")
        self.create_handover()

        # 乙班签收并补录：登记复核报告、自己的到场签认、提交乙版概要
        accept = self.client.post(f"/api/rescue-handover/handovers/{self.jj}/accept",
                                  json={"operator": "周敏"})
        self.assertEqual(accept.status_code, 200, accept.text)
        self.create_report(self.fr_b, "周敏", "2026-12-01 11:12", kind="复核报告",
                           content="乙班补录缺项并复核")
        self.sign("到场签认", "周敏", report_no=self.fr_b)
        b_body, b_payload = self.submit_summary(
            self.req_b, shift="乙班", author="周敏", basis=self.fr_b,
            summary="乙班在原事件上补录结案材料：救援过程完整，人员平安")

        # 网络恢复核对：甲班旧请求查无落账
        probe = self.client.post("/api/rescue-handover/requests/probe",
                                 json={"request_no": self.req_a})
        self.assertEqual(probe.status_code, 200, probe.text)
        self.assertFalse(probe.json()["found"])
        self.assertFalse(probe.json()["landed"])
        receipt = self.client.get(f"/api/rescue-handover/requests/{self.req_a}/receipt")
        self.assertEqual(receipt.status_code, 404)
        lookup = self.client.get(f"/api/rescue-handover/requests/{self.req_a}")
        self.assertEqual(lookup.status_code, 404)

        # 值班员凭原交接号重开：看得出少哪份签认、谁还能签
        reopen = self.client.post(f"/api/rescue-handover/handovers/{self.jj}/reopen",
                                  json={"operator": "赵磊"})
        view = reopen.json()["view"]
        self.assertIn("到场签认", view["missing_kinds"])
        self.assertIn("解救签认", view["missing_kinds"])
        self.assertIn("结案签认", view["missing_kinds"])
        a_arrival_item = next(i for i in view["checklist"]
                              if i["kind"] == "到场签认" and i["field_report_no"] == self.fr_a)
        self.assertFalse(a_arrival_item["signed"])
        self.assertEqual(a_arrival_item["eligible_signers"][0]["name"], "张伟")
        rescue_item = next(i for i in view["checklist"] if i["kind"] == "解救签认")
        eligible_names = {s["name"] for s in rescue_item["eligible_signers"]}
        self.assertIn("张伟", eligible_names)
        self.assertIn("马东", eligible_names)
        close_item = next(i for i in view["checklist"] if i["kind"] == "结案签认")
        self.assertEqual(close_item["eligible_signers"][0]["name"], "赵磊")
        # 此刻只有乙版一份概要，依据乙的复核报告
        self.assertEqual(len(view["submissions"]), 1)
        self.assertEqual(view["submissions"][0]["request_no"], self.req_b)

        # 甲班交回先前签过的材料（含张伟的到场/解救签名与甲版概要内容）供核对
        a_return_payload = {
            "return_no": f"CL-{self.tag}",
            "request_no": self.req_a,
            "shift": "甲班",
            "operator": "马东",
            "based_on_report": self.fr_a,
            "到达时间": self.arrival_a,
            "解救时间": self.rescued,
            "救援单位": "三菱电梯维保中心",
            "总结": "甲班交回交班前已签概要：变频器过载复位恢复（原提交疑似未落账）",
            "materials": [
                {"name": "到场报告签字页", "kind": "到场签认", "signer": "张伟",
                 "signature": "张伟", "field_report_no": self.fr_a},
                {"name": "解救签认页", "kind": "解救签认", "signer": "张伟", "signature": "张伟"},
            ],
            "note": "甲班交回先前签过的材料供值班员核对",
        }
        ret = self.client.post(
            f"/api/rescue-handover/handovers/{self.jj}/material-returns",
            json=a_return_payload)
        self.assertEqual(ret.status_code, 200, ret.text)
        ret_body = ret.json()
        self.assertEqual(ret_body["verification"]["result"], "一致")
        self.assertTrue(all(c["ok"] for c in ret_body["verification"]["checks"]))

        # 交回材料补齐了甲班签认；现在只剩值班员结案签认
        view = self.view()
        self.assertEqual(view["missing_kinds"], ["结案签认"])
        fr_a_sign = next(s for s in view["signoffs"]
                         if s["kind"] == "到场签认" and s["field_report_no"] == self.fr_a)
        self.assertEqual(fr_a_sign["signer"], "张伟")
        self.assertEqual(fr_a_sign["source"], "甲班交回材料")

        # 乙班在原事件上办完：以乙版概要结案（值班员赵磊）
        close = self.client.post(f"/api/rescue-handover/handovers/{self.jj}/close",
                                 json={"request_no": self.req_b, "operator": "赵磊"})
        self.assertEqual(close.status_code, 200, close.text)
        close_body = close.json()
        self.assertEqual(close_body["effective_summary"]["request_no"], self.req_b)
        self.assertEqual(close_body["view"]["effective_count"], 1)
        self.assertTrue(close_body["rescue_sync"]["synced"])

        # 两班分别重送旧请求：甲的旧请求已随交回材料入册 -> 幂等；乙同样幂等
        replay_a = self.client.post("/api/rescue-handover/summaries", json={
            "request_no": self.req_a, "handover_no": self.jj, "shift": "甲班",
            "author": "马东", "based_on_report": self.fr_a,
            "到达时间": self.arrival_a, "解救时间": self.rescued,
            "救援单位": "三菱电梯维保中心",
            "总结": a_return_payload["总结"]})
        self.assertEqual(replay_a.status_code, 200, replay_a.text)
        self.assertTrue(replay_a.json()["replayed"], replay_a.text)
        replay_b = self.client.post("/api/rescue-handover/summaries", json=b_payload)
        self.assertTrue(replay_b.json()["replayed"])

        # 核对结果：甲乙两份都在，但只有乙一份有效概要
        view = self.view()
        self.assertEqual(len(view["submissions"]), 2)
        self.assertEqual(view["effective_count"], 1)
        self.assertEqual(view["effective_summary"]["request_no"], self.req_b)
        a_row = next(s for s in view["submissions"] if s["request_no"] == self.req_a)
        self.assertFalse(a_row["effective"])
        self.assertEqual(a_row["source"], "材料交回")
        self.assertEqual(len(view["material_returns"]), 1)
        self.assertEqual(view["material_returns"][0]["verification"].find("一致") >= 0, True)

        # 已结案事件不允许再以甲班请求产生第二份有效概要
        conflict = self.client.post(f"/api/rescue-handover/handovers/{self.jj}/close",
                                    json={"request_no": self.req_a, "operator": "赵磊"})
        self.assertEqual(conflict.status_code, 409)

        # 救援记录回写为乙班补录结论，但原到场时间仍是张伟的 10:42
        rescue = self.client.get(f"/api/rescue/{rid}").json()
        self.assertEqual(rescue["status"], "已确认")
        self.assertEqual(rescue["到达时间"], self.arrival_a)
        self.assertIn("乙班在原事件上补录", rescue["总结"])

    # --  同梯的下一次救援独立结案 ------------------------------------------

    def test_03_same_elevator_next_rescue_closes_independently(self):
        # 第一次救援（本测试内自建一套完整流程）
        rid1 = self.create_rescue_report()
        self.create_event(rid1)
        self.create_report(self.fr_a, "张伟", self.arrival_a)
        self.create_handover()
        self.sign("到场签认", "张伟", report_no=self.fr_a)
        self.sign("解救签认", "张伟")
        self.client.post(f"/api/rescue-handover/handovers/{self.jj}/accept",
                         json={"operator": "周敏"})
        self.submit_summary(self.req_a, shift="甲班", author="马东", basis=self.fr_a,
                            summary="第一次困人救援结案概要")
        c1 = self.client.post(f"/api/rescue-handover/handovers/{self.jj}/close",
                               json={"request_no": self.req_a, "operator": "赵磊"})
        self.assertEqual(c1.status_code, 200, c1.text)
        self.assertEqual(c1.json()["effective_summary"]["request_no"], self.req_a)

        # 同一台电梯（同梯）的下一次救援：不同困人时间、不同事件/交接号/报告/请求
        tag2 = uuid4().hex[:8]
        ev2 = f"EV2-{tag2}"
        jj2 = f"JJ2-{tag2}"
        fr_c = f"XC-{tag2}-C"
        req_c = f"REQ-C-{tag2}"
        trapped2 = "2026-12-02 08:15"
        arrival2 = "2026-12-02 08:28"
        rescued2 = "2026-12-02 08:52"
        rid2 = self.create_rescue_report(trapped=trapped2, arrival=arrival2,
                                          rescued=rescued2)
        r = self.client.post("/api/rescue-handover/events", json={
            "事件号": ev2, "电梯编号": self.code, "困人时间": trapped2,
            "被困人数": "1", "rescue_id": rid2})
        self.assertEqual(r.status_code, 200, r.text)
        self.client.post("/api/rescue-handover/field-reports", json={
            "报告号": fr_c, "event_no": ev2, "报告类型": "到场报告",
            "报告人": "李强", "到达时间": arrival2, "报告时间": "2026-12-02 08:30",
            "内容": "第二次困人，李强到场", "签名": "李强"})
        self.client.post("/api/rescue-handover/handovers", json={
            "交接号": jj2, "事件号": ev2, "交班班": "甲班", "接班班": "乙班",
            "交班人": "马东", "签收人": "周敏", "值班员": "赵磊"})
        self.client.post("/api/rescue-handover/signoffs", json={
            "handover_no": jj2, "kind": "到场签认", "signer": "李强",
            "field_report_no": fr_c})
        self.client.post("/api/rescue-handover/signoffs", json={
            "handover_no": jj2, "kind": "解救签认", "signer": "李强"})
        self.client.post(f"/api/rescue-handover/handovers/{jj2}/accept",
                         json={"operator": "周敏"})
        s = self.client.post("/api/rescue-handover/summaries", json={
            "request_no": req_c, "handover_no": jj2, "shift": "乙班", "author": "周敏",
            "based_on_report": fr_c, "到达时间": arrival2, "解救时间": rescued2,
            "救援单位": "三菱电梯维保中心", "总结": "同梯第二次救援独立结案"})
        self.assertEqual(s.status_code, 200, s.text)
        c2 = self.client.post(f"/api/rescue-handover/handovers/{jj2}/close",
                                json={"request_no": req_c, "operator": "赵磊"})
        self.assertEqual(c2.status_code, 200, c2.text)
        self.assertEqual(c2.json()["effective_summary"]["request_no"], req_c)

        # 两个事件各自只有一份有效概要，互不串扰
        v1 = self.view()
        v2 = self.view(jj2)
        self.assertEqual(v1["effective_summary"]["request_no"], self.req_a)
        self.assertEqual(v1["effective_count"], 1)
        self.assertEqual(v2["effective_summary"]["request_no"], req_c)
        self.assertEqual(v2["effective_count"], 1)
        self.assertEqual(v1["event"]["event_no"], self.ev)
        self.assertEqual(v2["event"]["event_no"], ev2)

        eff = self.client.get("/api/rescue-handover/effective-summaries",
                              params={"elevator_code": self.code}).json()["items"]
        eff_nos = {i["request_no"] for i in eff}
        self.assertEqual({self.req_a, req_c} & eff_nos, {self.req_a, req_c})

        # 两条救援记录各自回写，到场时间与签名归属各自实际到场人
        row1 = self.client.get(f"/api/rescue/{rid1}").json()
        row2 = self.client.get(f"/api/rescue/{rid2}").json()
        self.assertEqual(row1["到达时间"], self.arrival_a)
        self.assertEqual(row2["到达时间"], arrival2)
        self.assertEqual(row1["status"], "已确认")
        self.assertEqual(row2["status"], "已确认")
        reports = self.client.get("/api/rescue-handover/field-reports",
                                  params={"event_no": ev2}).json()["items"]
        self.assertEqual(reports[0]["reporter"], "李强")

    # --  契约与幂等边角 -----------------------------------------------------

    def test_04_event_idempotent_by_incident_and_probe_unknown(self):
        rid = self.create_rescue_report()
        e1 = self.create_event(rid)
        # 相同事件号重复登记幂等
        e2 = self.create_event(rid)
        self.assertEqual(e1["event_no"], e2["event_no"])
        # 同电梯同困人时间、不同事件号也识别为同一事件
        r = self.client.post("/api/rescue-handover/events", json={
            "电梯编号": self.code, "困人时间": self.trapped, "被困人数": "2"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["replayed"])
        self.assertEqual(r.json()["event"]["event_no"], self.ev)

        # 交接号重复办理幂等
        self.create_handover()
        h2 = self.create_handover()
        self.assertEqual(h2["handover_no"], self.jj)

        # 未知请求探测
        probe = self.client.post("/api/rescue-handover/requests/probe",
                                 json={"request_no": "REQ-NOT-EXIST"})
        self.assertFalse(probe.json()["found"])

        # 缺少必填字段返回 422
        bad = self.client.post("/api/rescue-handover/events", json={"电梯编号": self.code})
        self.assertEqual(bad.status_code, 422)
        bad_sum = self.client.post("/api/rescue-handover/summaries",
                                   json={"handover_no": self.jj})
        self.assertEqual(bad_sum.status_code, 422)

    def test_05_handover_from_rescue_id_and_path_aliases(self):
        # 只凭已有救援记录 id 办理交接：事件按电梯+困人时间自动归集并回链 rescue_id
        rid = self.create_rescue_report()
        r = self.client.post("/api/rescue-handover/handovers", json={
            "handover_no": self.jj, "rescue_id": rid,
            "from_shift": "甲班", "to_shift": "乙班",
            "from_operator": "马东", "to_operator": "周敏", "duty_officer": "赵磊"})
        self.assertEqual(r.status_code, 200, r.text)
        handover = r.json()["handover"]
        self.assertEqual(handover["handover_no"], self.jj)
        ev_no = handover["event_no"]
        ev = self.client.get(f"/api/rescue-handover/events/{ev_no}").json()["event"]
        self.assertEqual(ev["rescue_id"], rid)
        self.assertEqual(ev["elevator_code"], self.code)

        # 路径式别名：/api/rescue/handover/{no}/sign 与 /summary
        self.client.post("/api/rescue-handover/field-reports", json={
            "report_no": self.fr_a, "event_no": ev_no, "report_kind": "到场报告",
            "reporter": "张伟", "arrived_at": self.arrival_a, "signature": "张伟"})
        rs = self.client.post(f"/api/rescue/handover/{self.jj}/sign", json={
            "kind": "到场签认", "signer": "张伟", "field_report_no": self.fr_a})
        self.assertEqual(rs.status_code, 200, rs.text)
        self.assertEqual(rs.json()["signoff"]["signer"], "张伟")

        rs2 = self.client.post(f"/api/rescue/handover/{self.jj}/sign", json={
            "kind": "解救签认", "signer": "张伟"})
        self.assertEqual(rs2.status_code, 200, rs2.text)
        ra = self.client.post(f"/api/rescue/handover/{self.jj}/summary", json={
            "request_no": self.req_a, "shift": "甲班", "author": "马东",
            "based_on_report": self.fr_a, "arrived_at": self.arrival_a,
            "rescued_at": self.rescued, "rescue_unit": "三菱电梯维保中心",
            "summary": "路径别名提交的甲版概要"})
        self.assertEqual(ra.status_code, 200, ra.text)

        # 签收（路径别名）+ 交回材料列表端点
        ac = self.client.post(f"/api/rescue-handover/handover/{self.jj}/accept",
                               json={"operator": "周敏"})
        self.assertEqual(ac.status_code, 200, ac.text)
        mr = self.client.post(f"/api/rescue-handover/handovers/{self.jj}/material-returns",
                              json={"request_no": self.req_a, "shift": "甲班",
                                    "operator": "马东", "based_on_report": self.fr_a,
                                    "materials": ["到场报告签字页（张伟签名）",
                                                  "解救签认页（张伟签名）"],
                                    "note": "甲班交回纸质签认材料影像"})
        self.assertEqual(mr.status_code, 200, mr.text)
        self.assertEqual(mr.json()["verification"]["result"], "一致")
        lst = self.client.get(f"/api/rescue-handover/handovers/{self.jj}/material-returns")
        self.assertEqual(lst.status_code, 200, lst.text)
        self.assertEqual(lst.json()["total"], 1)
        self.assertIn("verification", lst.json()["items"][0])

    def test_06_reconcile_and_server_side_resend(self):
        rid = self.create_rescue_report()
        self.create_event(rid)
        self.create_report(self.fr_a, "张伟", self.arrival_a)
        self.create_handover()
        body, _ = self.submit_summary(
            self.req_a, shift="甲班", author="马东", basis=self.fr_a, summary="待核对概要")

        rec = self.client.post(f"/api/rescue-handover/handovers/{self.jj}/reconcile",
                                json={"operator": "赵磊"})
        self.assertEqual(rec.status_code, 200, rec.text)
        data = rec.json()
        self.assertFalse(data["can_close"])
        self.assertIn("结案签认", data["missing_kinds"])
        self.assertEqual(data["effective_count"], 0)

        rs = self.client.post(f"/api/rescue-handover/requests/{self.req_a}/resend",
                               json={"operator": "马东"})
        self.assertEqual(rs.status_code, 200, rs.text)
        self.assertTrue(rs.json()["replayed"])
        self.assertEqual(rs.json()["submission"]["replay_count"], 1)
        rs2 = self.client.post(f"/api/rescue-handover/summaries/{self.req_a}/resend", json={})
        self.assertEqual(rs2.status_code, 200, rs2.text)
        self.assertEqual(rs2.json()["submission"]["replay_count"], 2)

        # 从未落账的请求不能服务端重放
        missing = self.client.post(
            f"/api/rescue-handover/requests/REQ-GHOST-{self.tag}/resend", json={})
        self.assertEqual(missing.status_code, 404)


if __name__ == "__main__":
    unittest.main()
