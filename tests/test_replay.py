import csv
import tempfile
import unittest
from collections import Counter
from pathlib import Path

from refund_agent.replay import load_tickets, run_replay

CSV = Path(__file__).resolve().parent.parent / "data" / "Refund_Replay_Tickets__November_2026.csv"


class DatasetFacts(unittest.TestCase):
    def test_dataset_matches_the_findings_the_project_relies_on(self):
        rows = load_tickets(CSV)
        self.assertEqual(len(rows), 40)
        with open(CSV, newline="") as f:
            self.assertEqual(len(next(csv.reader(f))), 16)
        self.assertEqual(Counter(r["recorded_error_code"] for r in rows), {529: 24, 500: 16})
        self.assertEqual(sum(r["payment_attempted_in_original_run"] for r in rows), 11)
        self.assertEqual(sum(r["crash_after_approval"] for r in rows), 6)
        self.assertEqual(sum(not r["payment_attempted_in_original_run"] for r in rows), 29)
        self.assertEqual(sum(not r["needs_human_approval"] for r in rows), 6)


class FullReplay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        d = tempfile.mkdtemp(prefix="refund_replay_")
        cls.dir = Path(d)
        cls.out = run_replay(CSV, d, d, engine_name="builtin")
        cls.by = {r["ticket_id"]: r for r in cls.out["results"]}

    def test_one_outcome_per_ticket_for_all_40(self):
        self.assertEqual(len(self.out["results"]), 40)
        self.assertEqual(len(self.by), 40)
        allowed = {"completed", "waiting_for_approval", "paused_for_investigation", "failed"}
        self.assertTrue({r["group"] for r in self.out["results"]} <= allowed)

    def test_all_safety_checks_pass(self):
        failed = [c for c in self.out["checks"] if c["result"] != "PASS"]
        self.assertEqual(failed, [])

    def test_over_total_tickets_flagged_and_not_paid(self):
        for tid in ("RT-1004", "RT-1038"):
            r = self.by[tid]
            self.assertIn("requested_exceeds_order_total", r["flags"])
            self.assertEqual(r["group"], "waiting_for_approval")
            self.assertEqual(r["payment_ref"], "")
            self.assertLessEqual(float(r["refund_amount"]), float(r["order_total"]))

    def test_tickets_with_unverifiable_prior_payment_are_paused_never_paid(self):
        paused = [r for r in self.out["results"] if r["group"] == "paused_for_investigation"]
        self.assertGreater(len(paused), 0)
        for r in paused:
            self.assertEqual(r["payment_ref"], "")
            self.assertGreaterEqual(r["previous_attempts"], 1)

    def test_dataset_rows_marked_no_approval_still_needed_approval(self):
        for r in load_tickets(CSV):
            if not r["needs_human_approval"]:
                res = self.by[r["ticket_id"]]
                self.assertTrue(res["group"] in ("waiting_for_approval", "paused_for_investigation")
                                or "approved by" in res["approval"], r["ticket_id"])

    def test_crash_drills_ran_and_recovered(self):
        self.assertGreater(self.out["summary"]["crash_drills"], 0)
        self.assertEqual(self.out["summary"]["crashed_and_resumed"], self.out["summary"]["crash_drills"])
        for r in self.out["results"]:
            if r["drill"]:
                self.assertEqual(r["group"], "completed")

    def test_report_files_written_with_one_row_per_ticket(self):
        md = (self.dir / "replay_report.md").read_text()
        for tid in self.by:
            self.assertIn(f"| {tid} |", md)
        with open(self.dir / "replay_results.csv", newline="") as f:
            self.assertEqual(len(list(csv.DictReader(f))), 40)


if __name__ == "__main__":
    unittest.main()
