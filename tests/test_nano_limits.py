import csv
import dataclasses
import json
import unittest
from pathlib import Path

from tests.fakes import RETAIL_SWAPPED, FakeLLM, queue, rule_review
from tests.test_plans import LOCAL, PlanTools, plans_file
from tests.test_service import ApiBase, Base
from transformer.config import Config
from transformer.plans import PlanLimit, parse_plans
from transformer.schemas import ConfigError

try:
    import openpyxl
except ImportError:
    openpyxl = None


class TestKeys(unittest.TestCase):
    def test_the_new_keys_are_checked_like_the_others(self):
        parse_plans(plans_file(max_excel_rows=10, max_json_mb=5))
        for bad in ({"max_excel_rows": -1}, {"max_json_mb": "big"}, {"max_json_mb": True}):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                parse_plans({"default": "free", "plans": {"free": bad}})

    def test_the_shipped_paid_plan_fits_the_small_server(self):
        paid = parse_plans(json.loads((Path(__file__).resolve().parent.parent / "config" / "plans.json").read_text())).plans["paid"]
        self.assertLessEqual((paid.max_file_mb, paid.max_rows, paid.max_excel_rows, paid.max_json_mb), (100, 500_000, 100_000, 50))

    def test_parallel_runs_must_be_at_least_one(self):
        with self.assertRaises(ValueError):
            Config(max_parallel_runs=0)
        self.assertEqual(Config().max_parallel_runs, 2)


class TestFormatSpecificLimits(PlanTools, Base):
    def sources(self, **files):
        data = json.loads((self.cfg_dir / "jobs" / "acme_catalog.json").read_text())
        data["sources"] = {"catalog": files["catalog"], "stock": data["sources"]["stock"]}
        (self.cfg_dir / "jobs" / "acme_catalog.json").write_text(json.dumps(data))

    def catalog_rows(self):
        with open(self.job["sources"]["catalog"], newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f, delimiter=";"))

    @unittest.skipUnless(openpyxl, "openpyxl is not installed")
    def test_a_workbook_gets_its_own_lower_row_limit_and_csv_does_not(self):
        wb = openpyxl.Workbook()
        ws = wb.active
        rows = self.catalog_rows()
        ws.append(list(rows[0]))
        for r in rows:
            ws.append(list(r.values()))
        path = self.t / "feeds" / "catalog.xlsx"
        wb.save(path)
        self.use_plans(max_rows=100_000, max_excel_rows=50)
        self.sources(catalog=str(path))
        with self.assertRaises(PlanLimit) as cm:
            self.svc.run_job("acme_catalog", enforce=True)
        self.assertEqual((cm.exception.limit, cm.exception.code), ("row_count", "not_in_plan"))
        self.sources(catalog=self.job["sources"]["catalog"])  # the same data as csv: 600 rows, under max_rows
        self.assertEqual(self.svc.run_job("acme_catalog", enforce=True)["status"], "locked_new")

    @unittest.skipUnless(openpyxl, "openpyxl is not installed")
    def test_the_excel_limit_never_raises_the_general_one(self):
        self.assertEqual(self.svc._row_cap(parse_plans(plans_file(max_rows=10, max_excel_rows=50)).get(None), "a.xlsx"), 10)
        self.assertEqual(self.svc._row_cap(parse_plans(plans_file(max_rows=100, max_excel_rows=50)).get(None), "a.xlsx"), 50)
        self.assertEqual(self.svc._row_cap(parse_plans(plans_file(max_excel_rows=50)).get(None), "a.xlsx"), 50)
        self.assertIsNone(self.svc._row_cap(parse_plans(plans_file(max_excel_rows=50)).get(None), "a.csv"))
        self.assertIsNone(self.svc._row_cap(None, "a.xlsx"))

    def test_a_big_json_array_is_refused_with_the_advice_to_send_jsonl(self):
        path = self.t / "feeds" / "catalog.json"
        path.write_text(json.dumps(self.catalog_rows()))
        self.sources(catalog=str(path))
        self.use_plans(max_json_mb=0.001)
        with self.assertRaises(PlanLimit) as cm:
            self.svc.run_job("acme_catalog", enforce=True)
        self.assertEqual((cm.exception.limit, cm.exception.code), ("file_size", "not_in_plan"))
        self.assertIn("jsonl", str(cm.exception))
        self.assertEqual(self.llm.payloads, [])
        jsonl = self.t / "feeds" / "catalog.jsonl"  # the same rows as jsonl are not held to the array limit
        jsonl.write_text("\n".join(json.dumps(r) for r in self.catalog_rows()))
        self.sources(catalog=str(jsonl))
        self.assertEqual(self.svc.run_job("acme_catalog", enforce=True)["status"], "locked_new")


class TestSimultaneousRuns(PlanTools, Base):
    def test_a_run_over_the_servers_limit_is_told_to_retry_and_nothing_is_left_marked(self):
        self.svc.cfg = dataclasses.replace(self.svc.cfg, max_parallel_runs=1)
        self.svc._running.add("some_other_job")
        for enforce in (False, True):
            with self.assertRaises(PlanLimit) as cm:
                self.svc.run_job("acme_catalog", enforce=enforce)
            self.assertEqual((cm.exception.code, cm.exception.limit, cm.exception.retry_after), ("quota_exceeded", "server_busy", 30))
        self.assertEqual(self.svc._running, {"some_other_job"})
        self.assertEqual(self.svc._busy_customers, set())
        self.svc._running.discard("some_other_job")
        self.assertEqual(self.svc.run_job("acme_catalog")["status"], "locked_new")

    def test_the_scheduler_reports_a_busy_server_and_tries_again_later(self):
        self.svc.cfg = dataclasses.replace(self.svc.cfg, max_parallel_runs=1)
        self.svc.set_schedule("acme_catalog", "daily 03:00")
        self.svc._running.add("some_other_job")
        res = self.svc.run_due()
        self.assertEqual((res["ran"], [(x["job"], x["limit"]) for x in res["limited"]]), ([], [("acme_catalog", "server_busy")]))
        self.svc._running.discard("some_other_job")
        self.assertEqual(len(self.svc.run_due()["ran"]), 1)  # still due, so the next check runs it


class TestWhatAScriptsTokenSees(ApiBase):
    def test_a_push_token_gets_how_a_run_went_but_never_the_text_that_can_quote_data(self):
        self.llm = FakeLLM(propose_mapping=queue(RETAIL_SWAPPED), repair_mapping=queue(RETAIL_SWAPPED), review_fields=rule_review)
        self.svc.llm_factory = lambda cfg: self.llm
        _, push = self.call("POST", "/tokens", {"customer": "acme", "scope": "push"}, self.ADMIN)
        code, started = self.call("POST", "/jobs/acme_catalog/run", {}, push["token"])
        self.assertEqual(code, 202)
        import time
        for _ in range(200):
            as_push = self.call("GET", f"/runs/{started['run_id']}", token=push["token"])[1]
            if as_push["state"] != "running":
                break
            time.sleep(0.05)
        as_customer = self.call("GET", f"/runs/{started['run_id']}", token=self.ACME)[1]
        self.assertTrue(any("look like prices" in p for p in as_customer["result"]["problems"]))  # the customer token sees the reason
        self.assertEqual(as_push["state"], "done")
        self.assertEqual(as_push["result"]["status"], "needs_review")
        self.assertNotIn("problems", as_push["result"])
        self.assertNotIn("flag_findings", as_push["result"])
        self.assertNotIn("look like prices", json.dumps(as_push))
        self.assertIn("rows", as_push["result"])

    def test_a_failed_run_tells_a_push_token_only_that_it_failed_unless_a_limit_stopped_it(self):
        state = {"run_id": "r", "job": "j", "state": "failed", "error": "ValueError: bad value 'jane@x.com'"}
        self.assertNotIn("jane", json.dumps(self.svc.for_push(state)))
        self.assertIn("The run failed", self.svc.for_push(state)["error"])
        limited = dict(state, limit={"error": "The free plan allows 20 runs a day", "code": "quota_exceeded"})
        self.assertIn("20 runs a day", json.dumps(self.svc.for_push(limited)))
        self.assertNotIn("jane", json.dumps(self.svc.for_push(limited)))  # the raw error text is dropped even when a limit is reported alongside


if __name__ == "__main__":
    unittest.main()
