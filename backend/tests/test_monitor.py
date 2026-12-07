"""监测补件核定的端到端回归：重叠补传、按梯隔离、更正重开和两班待办。"""

import os
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient


class MonitorScenarioTests(unittest.TestCase):
    """同一间临时库，每个用例先清空业务表再重放场景。"""

    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        os.environ["WORKBENCH_DB"] = str(Path(cls.temp.name) / "workbench.sqlite3")
        from app.main import app
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def setUp(self):
        from app import monitor
        from app.store import store
        for module in (monitor.CASE, monitor.MATERIAL, monitor.SEGMENT,
                       monitor.CHECK, monitor.HANDOVER):
            with store.edit(module):
                store.rows(module).clear()

    # ------------------------------------------------------------ 步骤

    def new_case(self, case_no="BX-001", elevator="A"):
        return self.client.post("/api/monitor/cases", json={
            "case_no": case_no,
            "elevator": elevator,
            "sample_date": "2026-12-07",
            "start_time": "07:00",
            "end_time": "08:00",
            "fault": "监测断传",
            "reporter": "值班室",
            "original_receipt": "SJ-9001",
        })

    def material(self, material_id, start, end, runs, elevator="A", source="补传"):
        return self.client.post("/api/monitor/materials", json={
            "case_no": "BX-001",
            "material_id": material_id,
            "elevator": elevator,
            "sample_date": "2026-12-07",
            "start_time": start,
            "end_time": end,
            "runs": runs,
            "source": source,
        })

    def case(self, case_no="BX-001"):
        return self.client.get(f"/api/monitor/cases/{case_no}").json()

    @staticmethod
    def segments(view):
        return [(s["segment_no"], s["区间"], s["状态"], s["运行量"])
                for s in view["区间"]]

    # ------------------------------------------------------------ 用例

    def test_overlapping_submissions_do_not_double_count(self):
        self.assertEqual(self.new_case().status_code, 200)
        original = self.material("M-OLD-1", "07:00", "07:40", 300, source="原件补传")
        overlap = self.material("M-OLD-2", "07:20", "08:00", 240)
        self.assertEqual(original.status_code, 200)
        self.assertEqual(overlap.status_code, 200)
        view = self.case()
        self.assertEqual([s["状态"] for s in view["区间"]], ["待结清", "待结清"])
        self.assertEqual([s["运行量"] for s in view["区间"]], [225.0, 195.0])
        self.assertEqual(view["运行量核对"]["按区间去重"], 420.0)
        self.assertEqual(view["运行量核对"]["补传原始合计"], 540.0)
        detail = {
            item["区间"]: item["material_id"]
            for segment in view["区间"] for item in segment["计入明细"]
        }
        self.assertEqual(
            detail,
            {
                "2026-12-07 07:00 ~ 2026-12-07 07:20": "M-OLD-1",
                "2026-12-07 07:20 ~ 2026-12-07 07:30": "M-OLD-1",
                "2026-12-07 07:30 ~ 2026-12-07 07:40": "M-OLD-1",
                "2026-12-07 07:40 ~ 2026-12-07 08:00": "M-OLD-2",
            },
        )

    def test_duplicate_submission_returns_original(self):
        self.new_case()
        body = {
            "case_no": "BX-001", "material_id": "M-1", "elevator": "A",
            "sample_date": "2026-12-07", "start_time": "07:00",
            "end_time": "07:40", "runs": 300, "source": "原件补传",
        }
        first = self.client.post("/api/monitor/materials", json=body).json()
        again = self.client.post("/api/monitor/materials", json=body).json()
        self.assertFalse(first["duplicate"])
        self.assertTrue(again["duplicate"])
        self.assertEqual(first["material"]["submission_ids"], ["SUB-0001"])
        self.assertEqual(again["material"]["submission_ids"], ["SUB-0001"])
        self.assertEqual(len(self.case()["材料"]), 1)
        changed = body | {"runs": 301}
        self.assertEqual(self.client.post("/api/monitor/materials", json=changed).status_code, 409)

    def test_settle_requires_original(self):
        self.new_case()
        self.material("M-ONLY", "07:00", "08:00", 300, source="补传")
        response = self.client.post(
            "/api/monitor/cases/BX-001/segments/1/settle", json={"operator": "甲"})
        self.assertEqual(response.status_code, 409)
        self.assertIn("原件", response.json()["detail"])

    def test_uncovered_segment_cannot_settle(self):
        self.new_case()
        self.material("M-OLD-1", "07:00", "07:40", 300, source="原件补传")
        self.material("M-OLD-2", "07:20", "07:50", 180)
        settle = self.client.post(
            "/api/monitor/cases/BX-001/segments/1/settle", json={"operator": "甲", "shift": "白班"})
        self.assertEqual(settle.status_code, 200)
        blocked = self.client.post(
            "/api/monitor/cases/BX-001/segments/2/settle", json={"operator": "甲"})
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(
            blocked.json()["detail"]["缺段"], ["2026-12-07 07:50 ~ 2026-12-07 08:00"])

    def test_second_shift_claims_only_uncovered_range(self):
        self.new_case()
        self.material("M-OLD-1", "07:00", "07:40", 300, source="原件补传")
        self.material("M-OLD-2", "07:20", "07:50", 180)
        self.client.post("/api/monitor/cases/BX-001/segments/1/settle", json={"operator": "甲"})
        claim = self.client.post(
            "/api/monitor/cases/BX-001/segments/2/checks", json={"worker": "乙"})
        self.assertEqual(claim.status_code, 200)
        self.assertEqual(claim.json()["check"]["区间"], "2026-12-07 07:50 ~ 2026-12-07 08:00")
        same = self.client.post(
            "/api/monitor/cases/BX-001/segments/2/checks", json={"worker": "乙"})
        self.assertTrue(same.json()["duplicate"])
        other = self.client.post(
            "/api/monitor/cases/BX-001/segments/2/checks", json={"worker": "丙"})
        self.assertEqual(other.status_code, 409)
        # 已结清的第一段不会再派现场核查
        closed = self.client.post(
            "/api/monitor/cases/BX-001/segments/1/checks", json={"worker": "乙"})
        self.assertEqual(closed.status_code, 409)

    def test_correction_reopens_basis_and_keeps_claim(self):
        self.new_case()
        self.material("M-OLD-1", "07:00", "07:40", 300, source="原件补传")
        self.material("M-OLD-2", "07:20", "08:00", 240)
        self.assertEqual(
            [s["状态"] for s in self.case()["区间"]], ["待结清", "待结清"])
        self.client.post("/api/monitor/cases/BX-001/segments/1/settle",
                         json={"operator": "甲", "shift": "白班"})
        second = self.client.post(
            "/api/monitor/cases/BX-001/segments/2/settle",
            json={"operator": "甲", "shift": "白班"})
        self.assertEqual(second.status_code, 200)
        claim = self.client.post(
            "/api/monitor/cases/BX-001/segments/2/checks", json={"worker": "乙"})
        self.assertEqual(claim.status_code, 409)  # 已结清，无需现场
        correction = self.client.post(
            "/api/monitor/materials/M-OLD-2/correction", json={"elevator": "B", "reason": "属B梯"})
        self.assertEqual(correction.status_code, 200)
        view = self.case()
        self.assertEqual([s["状态"] for s in view["区间"]], ["已结清", "待重核"])
        reopened = self.client.post(
            "/api/monitor/cases/BX-001/reopen", json={"operator": "乙", "shift": "夜班"})
        self.assertEqual(reopened.status_code, 200)
        basis = reopened.json()["上班结清依据"]
        self.assertEqual(len(basis), 2)
        settled = next(entry for entry in basis if entry["segment_no"] == 1)
        self.assertEqual(settled["运行量"], 225.0)
        self.assertTrue(settled["可验原件"])
        self.assertEqual(settled["班次"], "白班")
        self.assertFalse(settled["失效"])
        lost = next(entry for entry in basis if entry["segment_no"] == 2)
        self.assertTrue(lost["失效"])
        self.assertEqual(
            [item["material_id"] for item in lost["计入明细"]],
            ["M-OLD-1", "M-OLD-2"],
        )
        # 第二班随后领取被接回的区间，领取记录保留
        claim = self.client.post(
            "/api/monitor/cases/BX-001/segments/2/checks", json={"worker": "乙"})
        self.assertEqual(claim.status_code, 200)
        self.assertEqual(claim.json()["check"]["区间"], "2026-12-07 07:40 ~ 2026-12-07 08:00")
        self.assertEqual(
            [s["状态"] for s in self.case()["区间"]], ["已结清", "补查中"])
        # 重复补送原件与更正，不改变已有依据与领取
        self.assertTrue(self.material(
            "M-OLD-1", "07:00", "07:40", 300, source="原件补传").json()["duplicate"])
        again = self.client.post(
            "/api/monitor/materials/M-OLD-2/correction", json={"elevator": "B"})
        self.assertTrue(again.json()["duplicate"])
        self.assertEqual(
            len([c for c in self.case()["核查"] if c["状态"] == "已领取"]), 1)

    def test_b_material_cannot_close_a_segment(self):
        self.new_case()
        self.material("M-B", "07:00", "08:00", 200, elevator="B")
        view = self.case()
        self.assertEqual([s["缺段"] for s in view["区间"]],
                         [["2026-12-07 07:00 ~ 2026-12-07 07:30"],
                          ["2026-12-07 07:30 ~ 2026-12-07 08:00"]])
        settle = self.client.post("/api/monitor/cases/BX-001/segments/1/settle", json={})
        self.assertEqual(settle.status_code, 409)
        self.assertEqual(self.case()["运行量核对"]["按区间去重"], 0)

    def test_handover_is_idempotent_and_keeps_two_shifts_apart(self):
        self.new_case()
        self.material("M-OLD-1", "07:00", "07:40", 300, source="原件补传")
        self.material("M-OLD-2", "07:20", "07:50", 180)
        self.client.post("/api/monitor/cases/BX-001/segments/1/settle", json={"operator": "甲"})
        first = self.client.post(
            "/api/monitor/handover",
            json={"shift": "白班", "operator": "甲", "next_shift": "夜班"}).json()
        second = self.client.post(
            "/api/monitor/handover",
            json={"shift": "白班", "operator": "甲", "next_shift": "夜班"}).json()
        self.assertTrue(first["recorded"])
        self.assertFalse(second["recorded"])
        self.assertEqual(first["summary"]["已结清区间"], 1)
        self.assertEqual(first["summary"]["待结清区间"], 1)
        self.assertEqual(first["summary"]["待领取核查"], 0)
        self.assertEqual(first["summary"]["运行量合计"], 360.0)
        self.assertEqual(len(self.case()["交班"]), 1)
        # 下一班接手后，待办只落在剩余区间
        self.client.post("/api/monitor/cases/BX-001/segments/2/checks", json={"worker": "乙"})
        night = self.client.post(
            "/api/monitor/handover",
            json={"shift": "夜班", "operator": "乙", "next_shift": "早班"}).json()
        self.assertEqual(night["summary"]["已领取核查"], 1)
        self.assertEqual(night["summary"]["待领取核查"], 0)
        self.assertEqual(night["summary"]["待结清区间"], 0)
        self.assertEqual(len(self.case()["交班"]), 2)

    def test_close_waits_for_evidence(self):
        self.new_case()
        self.material("M-OLD-1", "07:00", "07:40", 300, source="原件补传")
        self.material("M-OLD-2", "07:20", "07:50", 180)
        self.client.post("/api/monitor/cases/BX-001/segments/1/settle", json={})
        claim = self.client.post(
            "/api/monitor/cases/BX-001/segments/2/checks", json={"worker": "乙"}).json()
        check_id = claim["check"]["id"]
        early = self.client.post("/api/monitor/cases/BX-001/close", json={"operator": "乙"})
        self.assertEqual(early.status_code, 409)
        wrong = self.client.post(
            f"/api/monitor/checks/{check_id}/evidence", json={"worker": "丙", "gps": "1,2"})
        self.assertEqual(wrong.status_code, 409)
        evidence = self.client.post(
            f"/api/monitor/checks/{check_id}/evidence",
            json={"worker": "乙", "gps": "31.2,121.4", "evidence": ["照片"]})
        self.assertEqual(evidence.status_code, 200)
        duplicate = self.client.post(
            f"/api/monitor/checks/{check_id}/evidence",
            json={"worker": "乙", "gps": "31.2,121.4", "evidence": ["照片"]})
        self.assertTrue(duplicate.json()["duplicate"])
        closed = self.client.post("/api/monitor/cases/BX-001/close", json={"operator": "乙"})
        self.assertEqual(closed.status_code, 200)
        self.assertEqual(closed.json()["case"]["状态"], "已结清")
        # 关闭后重放原件补送，不改动已结清的区间与运行量
        replay = self.material("M-OLD-1", "07:00", "07:40", 300, source="原件补传")
        self.assertTrue(replay.json()["duplicate"])
        self.assertEqual(self.case()["运行量核对"]["按区间去重"], 360.0)


if __name__ == "__main__":
    unittest.main()
