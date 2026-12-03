import asyncio
import dataclasses
import json
import time
import unittest
from datetime import timedelta
from pathlib import Path

from tests.fakes import RETAIL_GOOD, FakeLLM, queue, rule_review
from tests.fixtures import make_retail
from tests.test_service import ApiBase, Base
from transformer.llm import BudgetExceeded, ModelAnswerError
from transformer.plans import PlanLimit, parse_plans
from transformer.schemas import ConfigError, check_config
from transformer.service import Busy
from transformer.usage import now

LOCAL = ["upload", "bucket", "local"]  # the test feeds are local files


def plans_file(**free):
    plan = {"schedule_min_hours": None, "storage": LOCAL, **free}
    return {"default": "free", "upgrade": "https://example.test/plans", "plans": {"free": plan, "paid": {"schedule_min_hours": 24, "storage": LOCAL}}}


class PlanTools:
    def use_plans(self, **free):
        (self.cfg_dir / "plans.json").write_text(json.dumps(plans_file(**free)))
        self.svc.cfg = dataclasses.replace(self.svc.cfg, max_cost_usd=1.0)

    def budget_llm(self, cost_per_call=0.1):
        """A scripted model that, like the real one, refuses a call once the run's cost limit is reached."""
        test = self

        class Capped(FakeLLM):
            def __init__(self, cfg):
                super().__init__(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review)
                self.cfg, self.spent = cfg, 0.0
                test.llms.append(self)

            def complete(self, task, payload):
                if self.spent >= self.cfg.max_cost_usd:
                    raise BudgetExceeded(f"spent {self.spent}")
                self.spent += cost_per_call
                return super().complete(task, payload)
        self.llms = []
        self.svc.llm_factory = Capped


class PlanBase(PlanTools, Base):
    pass


class TestPlanFile(unittest.TestCase):
    def test_a_plans_file_is_checked(self):
        parse_plans(plans_file())
        for bad in ({"plans": {}}, {"default": "x", "plans": {"free": {}}}, {"default": "free", "plans": {"free": {"max_rows": -1}}},
                    {"default": "free", "plans": {"free": {"nope": 1}}}, {"default": "free", "plans": {"free": {"storage": ["floppy"]}}},
                    {"default": "free", "plans": {"free": {"max_rows": True}}}):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                parse_plans(bad)

    def test_a_limit_says_whether_waiting_helps(self):
        self.assertEqual(PlanLimit("cooldown", "x", 30).code, "quota_exceeded")
        self.assertEqual(PlanLimit("storage", "x").code, "not_in_plan")
        self.assertEqual(PlanLimit("cooldown", "x", 30, "https://u").as_dict(), {"error": "x", "code": "quota_exceeded", "limit": "cooldown", "retry_after_seconds": 30, "upgrade": "https://u"})


class TestLimits(PlanBase):
    def test_nothing_is_limited_without_a_plans_file_or_for_the_administrator(self):
        self.assertIsNone(self.svc.plan_of("acme"))
        self.assertEqual(self.svc.run_job("acme_catalog", enforce=True)["status"], "locked_new")
        self.use_plans(max_runs_per_day=0, min_minutes_between_runs=1000)
        self.assertEqual(self.svc.run_job("acme_catalog")["status"], "reused")  # no enforce: the command line and the admin token

    def test_a_customer_without_a_plan_gets_the_default_and_a_named_plan_is_used(self):
        self.use_plans(max_runs_per_day=7)
        self.assertEqual(self.svc.plan_of("acme").name, "free")
        self.svc.set_customer_rules("acme", {"plan": "paid"})
        self.assertEqual(self.svc.plan_of("acme").name, "paid")
        refused = self.svc.set_customer_rules("acme", {"plan": "gold"})  # unknown: refused, and the file is put back
        self.assertTrue(any("plan 'gold' is not in plans.json" in e for e in refused["errors"]))
        self.assertEqual(self.svc.plan_of("acme").name, "paid")
        data = json.loads((self.cfg_dir / "customers" / "acme.json").read_text())
        data["plan"] = "gold"
        (self.cfg_dir / "customers" / "acme.json").write_text(json.dumps(data))
        self.assertTrue(any("plan 'gold' is not in plans.json" in e for e in check_config(self.cfg_dir)))

    def test_changing_a_plan_does_not_force_a_new_mapping(self):
        self.use_plans()
        self.svc.run_job("acme_catalog")
        self.svc.set_customer_rules("acme", {"plan": "paid"})
        self.assertEqual(self.svc.run_job("acme_catalog")["status"], "reused")  # config_hash ignores the plan

    def test_storage_kinds_not_in_the_plan_are_refused_before_anything_runs(self):
        self.use_plans(storage=["upload"])
        with self.assertRaises(PlanLimit) as cm:
            self.svc.run_job("acme_catalog", enforce=True)
        self.assertEqual((cm.exception.code, cm.exception.limit), ("not_in_plan", "storage"))
        self.assertEqual(self.llm.payloads, [])
        self.assertEqual(self.svc.usage.runs_since("acme", now() - timedelta(days=1)), 0)

    def test_a_file_over_the_size_limit_is_refused(self):
        self.use_plans(max_file_mb=0.0001)
        with self.assertRaises(PlanLimit) as cm:
            self.svc.run_job("acme_catalog", enforce=True)
        self.assertEqual(cm.exception.limit, "file_size")
        self.assertEqual(self.llm.payloads, [])

    def test_more_rows_than_the_plan_reads_stop_the_run_with_a_limit_not_a_failed_run(self):
        self.use_plans(max_rows=5)
        with self.assertRaises(PlanLimit) as cm:
            self.svc.run_job("acme_catalog", enforce=True)
        self.assertEqual((cm.exception.code, cm.exception.limit), ("not_in_plan", "row_count"))

    def test_the_cooldown_and_the_daily_cap_say_when_to_come_back(self):
        self.use_plans(min_minutes_between_runs=10, cache_identical_runs=False)
        self.svc.run_job("acme_catalog", enforce=True)
        with self.assertRaises(PlanLimit) as cm:
            self.svc.run_job("acme_catalog", enforce=True)
        self.assertEqual((cm.exception.code, cm.exception.limit), ("quota_exceeded", "cooldown"))
        self.assertTrue(0 < cm.exception.retry_after <= 600)
        self.use_plans(max_runs_per_day=1, cache_identical_runs=False)
        with self.assertRaises(PlanLimit) as cm:
            self.svc.run_job("acme_catalog", enforce=True)
        self.assertEqual(cm.exception.limit, "runs_per_day")
        self.assertTrue(0 < cm.exception.retry_after <= 86400)
        self.assertEqual(self.svc.run_job("acme_catalog")["status"], "reused")  # the administrator is not held back

    def test_a_run_that_crashed_is_paid_for_and_does_not_start_the_wait(self):
        self.use_plans(min_minutes_between_runs=10, cache_identical_runs=False, max_model_cost_usd_per_month=1.0)

        class Crash(FakeLLM):
            spent = 0.0

            def complete(self, task, payload):
                self.spent += 0.05  # a call that was billed and then gave nothing usable
                raise ModelAnswerError("The model ran out of room before it finished its answer.")
        self.svc.llm_factory = lambda cfg: Crash()
        crashed = self.svc.run_job("acme_catalog", enforce=True)
        self.assertEqual(crashed["status"], "error")
        self.assertIn("ran out of room", crashed["error"])
        self.assertAlmostEqual(crashed["cost_usd"], 0.05)
        self.assertAlmostEqual(self.svc.usage.cost_since("acme", now() - timedelta(days=1)), 0.05)  # counts against the month's allowance
        self.budget_llm()
        retry = self.svc.run_job("acme_catalog", enforce=True)  # not refused for the 10 minute wait: nothing was delivered
        self.assertEqual(retry["status"], "locked_new")
        with self.assertRaises(PlanLimit) as cm:
            self.svc.run_job("acme_catalog", enforce=True)  # a run that delivered does start it
        self.assertEqual(cm.exception.limit, "cooldown")

    def test_a_run_says_how_long_it_took_and_how_long_of_that_it_waited_for_the_model(self):
        self.use_plans(min_minutes_between_runs=None, cache_identical_runs=True)

        class Slow(FakeLLM):
            spent = 0.0

            def __init__(self, cfg):
                super().__init__(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review)

            def complete(self, task, payload):
                time.sleep(0.15)
                return super().complete(task, payload)
        self.svc.llm_factory = Slow
        first = self.svc.run_job("acme_catalog", enforce=True)
        self.assertGreaterEqual(first["model_seconds"], 0.2)  # two calls of 0.15 s
        self.assertGreaterEqual(first["seconds"], first["model_seconds"])  # the model's share is part of the whole
        again = self.svc.run_job("acme_catalog", enforce=True)
        self.assertEqual((again["status"], again["seconds"], again["model_seconds"]), ("cached", 0.0, 0.0))  # nothing ran: not the first run's time
        pushed = self.svc.for_push({"state": "done", "result": first})["result"]
        self.assertIn("seconds", pushed)  # a script with a push token sees it too

    def test_the_same_input_again_returns_the_earlier_result_without_counting_as_a_run(self):
        self.use_plans(max_runs_per_day=1, min_minutes_between_runs=60)
        first = self.svc.run_job("acme_catalog", enforce=True)
        again = self.svc.run_job("acme_catalog", enforce=True)  # would hit the cooldown and the daily cap if it counted
        self.assertEqual((again["status"], again["model_calls"], again["output"]), ("cached", 0, first["output"]))
        self.assertEqual(self.svc.usage.runs_since("acme", now() - timedelta(days=1)), 1)

    def test_a_changed_input_a_changed_rule_or_a_deleted_output_is_processed_again(self):
        self.use_plans(cache_identical_runs=True)
        first = self.svc.run_job("acme_catalog", enforce=True)
        time.sleep(0.01)
        Path(self.job["sources"]["stock"]).write_text(Path(self.job["sources"]["stock"]).read_text() + "\n")  # new content, same name
        self.assertEqual(self.svc.run_job("acme_catalog", enforce=True)["status"], "reused")
        self.svc.set_customer_rules("acme", {"notes": "changed"})  # a rule change: processed again, and needs the model to recheck
        self.llm.responders["propose_mapping"] = queue(RETAIL_GOOD)
        self.assertNotEqual(self.svc.run_job("acme_catalog", enforce=True)["status"], "cached")
        Path(first["output"]).unlink()
        self.assertNotEqual(self.svc.run_job("acme_catalog", enforce=True)["status"], "cached")

    def test_a_changed_synonym_or_setting_is_not_answered_from_the_old_result(self):
        self.use_plans()
        self.svc.run_job("acme_catalog", enforce=True)
        self.assertEqual(self.svc.run_job("acme_catalog", enforce=True)["status"], "cached")
        self.svc.set_customer_rules("acme", {"synonyms": {"test_availability": {"in_stock": ["ja", "vorraetig"], "out_of_stock": ["nein"]}}})
        self.assertEqual(self.svc.run_job("acme_catalog", enforce=True)["status"], "reused")  # synonyms act at run time: processed again, no model needed
        self.assertEqual(self.svc.run_job("acme_catalog", enforce=True)["status"], "cached")
        self.svc.cfg = dataclasses.replace(self.svc.cfg, output_format="csv")
        self.assertNotEqual(self.svc.run_job("acme_catalog", enforce=True)["status"], "cached")

    def test_a_flag_nobody_has_looked_at_is_not_answered_from_the_old_result_and_the_recheck_is_cached_again(self):
        self.use_plans()
        self.svc.run_job("acme_catalog", enforce=True)
        self.assertEqual(self.svc.run_job("acme_catalog", enforce=True)["status"], "cached")
        flag = self.svc.add_flag("acme", "test_retail", "price", "price looks far too low", "wrong_value", "id", "A-1003")
        again = self.svc.run_job("acme_catalog", enforce=True)  # the same input, but somebody reported a problem: the model looks at it
        self.assertNotEqual(again["status"], "cached")
        self.assertEqual(again["flags_considered"], [flag["id"]])
        self.assertEqual(self.svc.list_flags("acme")[0]["checked_version"], again["version"])
        self.assertEqual(self.svc.run_job("acme_catalog", enforce=True)["status"], "cached")  # looked at: the flag is still open, but the result is good again
        self.svc.add_flag("acme", "test_retail", "price", "and another one", "wrong_value")
        self.assertNotEqual(self.svc.run_job("acme_catalog", enforce=True)["status"], "cached")

    def test_one_customers_result_is_never_returned_to_another(self):
        self.use_plans()
        self.svc.create_customer("beta")
        job = dict(self.job, job="beta_catalog", customer="beta")
        (self.cfg_dir / "jobs" / "beta_catalog.json").write_text(json.dumps(job))
        self.svc.run_job("acme_catalog", enforce=True)
        self.llm.responders["propose_mapping"] = queue(RETAIL_GOOD)
        self.assertNotEqual(self.svc.run_job("beta_catalog", enforce=True)["status"], "cached")  # same files, different customer

    def test_a_customer_has_one_run_at_a_time(self):
        self.use_plans()
        self.svc._busy_customers.add("acme")
        with self.assertRaises(Busy):
            self.svc.run_job("acme_catalog", enforce=True)
        self.svc.run_job("acme_catalog")  # the administrator can still run it
        self.svc._busy_customers.discard("acme")
        self.svc.run_job("acme_catalog", enforce=True)

    def test_model_spending_is_capped_by_what_is_left_and_files_with_a_known_structure_still_run(self):
        self.use_plans(max_model_cost_usd_per_month=0.05, cache_identical_runs=False)
        self.budget_llm(cost_per_call=0.1)
        with self.assertRaises(PlanLimit) as cm:  # the first mapping needs two calls at $0.1; the plan allows $0.05 in all
            self.svc.run_job("acme_catalog", enforce=True)
        self.assertEqual((cm.exception.code, cm.exception.limit), ("quota_exceeded", "model_budget"))
        self.assertLessEqual(self.svc.usage.cost_since("acme", now() - timedelta(days=1)), 0.31)
        # lock a mapping as the administrator, then a customer run needs no model and works with no spending left
        self.budget_llm(cost_per_call=0.0)
        self.svc.run_job("acme_catalog")
        self.use_plans(max_model_cost_usd_per_month=0.0, cache_identical_runs=False)
        self.budget_llm(cost_per_call=0.1)
        self.assertEqual(self.svc.run_job("acme_catalog", enforce=True)["status"], "reused")
        self.assertEqual(self.llms[-1].payloads, [])

    def test_mappings_are_not_counted_only_what_the_model_costs_is_limited(self):
        self.use_plans(max_new_mappings_per_month=1, cache_identical_runs=False, max_model_cost_usd_per_month=5.0)  # a plans file from before still loads: the key does nothing
        self.budget_llm(cost_per_call=0.0)
        self.svc.run_job("acme_catalog", enforce=True)
        self.svc.set_customer_rules("acme", {"notes": "changed"})  # a rule change needs the model again
        self.llms.clear()
        self.svc.llm_factory = lambda cfg: FakeLLM(propose_mapping=queue(RETAIL_GOOD), repair_mapping=queue(RETAIL_GOOD), review_fields=rule_review)
        again = self.svc.run_job("acme_catalog", enforce=True)  # a second new mapping in the month: no count stops it
        self.assertNotEqual(again["status"], "error")

    def test_a_spent_model_budget_stops_a_run_that_needs_the_model_and_says_so(self):
        self.use_plans(cache_identical_runs=False, max_model_cost_usd_per_month=0.0)
        self.budget_llm(cost_per_call=0.1)
        with self.assertRaises(PlanLimit) as cm:
            self.svc.run_job("acme_catalog", enforce=True)
        self.assertEqual(cm.exception.limit, "model_budget")
        self.assertIn("model spending", str(cm.exception))

    def test_scheduled_runs_keep_to_the_plan_and_are_reported_not_raised(self):
        self.use_plans(max_runs_per_day=0, cache_identical_runs=False)
        self.svc.set_schedule("acme_catalog", "daily 03:00")
        res = self.svc.run_due()
        self.assertEqual((res["ran"], [(x["job"], x["limit"]) for x in res["limited"]]), ([], [("acme_catalog", "runs_per_day")]))

    def test_the_plan_decides_who_may_schedule(self):
        self.use_plans()
        with self.assertRaises(PlanLimit) as cm:  # the free plan has no schedule
            self.svc.set_schedule("acme_catalog", "daily 03:00", as_customer=True)
        self.assertEqual((cm.exception.limit, cm.exception.code), ("schedule", "not_in_plan"))
        self.assertIn("https://example.test/plans", str(cm.exception))
        self.svc.set_customer_rules("acme", {"plan": "paid"})
        self.assertEqual(self.svc.set_schedule("acme_catalog", "daily 03:00", as_customer=True)["schedule"], "daily 03:00")
        with self.assertRaises(PlanLimit):
            self.svc.set_schedule("acme_catalog", "every 6h", as_customer=True)
        self.assertEqual(self.svc.set_schedule("acme_catalog", "hourly")["schedule"], "hourly")  # administrator

    def test_usage_shows_what_is_left_and_when_it_resets(self):
        self.use_plans(max_runs_per_day=5, max_model_cost_usd_per_month=1.0)
        self.svc.run_job("acme_catalog", enforce=True)
        u = self.svc.usage_report("acme")
        self.assertEqual((u["plan"], u["used"]["runs_today"]), ("free", 1))
        self.assertEqual((u["remaining"]["runs_today"], u["remaining"]["model_cost_usd_this_month"]), (4, 1.0))
        self.assertNotIn("new_mappings_this_month", u["used"])  # mappings are not counted any more
        self.assertNotIn("new_mappings_this_month", u["remaining"])
        self.assertIn("resets", u)
        self.assertEqual(self.svc.usage_report("zzz-no-plans-file".replace("zzz-no-plans-file", "acme"))["customer"], "acme")


class TestPlansOverHttpAndMcp(PlanTools, ApiBase):
    def setUp(self):
        super().setUp()
        self.use_plans(max_runs_per_day=1, cache_identical_runs=False, min_minutes_between_runs=None)

    def wait_done(self, run_id, token):
        for _ in range(100):
            state = self.call("GET", f"/runs/{run_id}", token=token)[1]
            if state["state"] != "running":
                return state
            time.sleep(0.05)
        self.fail("run did not finish")

    def test_a_customer_runs_its_own_job_and_hits_the_limit_with_a_code_and_a_retry_time(self):
        code, started = self.call("POST", "/jobs/acme_catalog/run", {}, self.ACME)
        self.assertEqual(code, 202)
        self.assertEqual(self.wait_done(started["run_id"], self.ACME)["state"], "done")
        self.assertEqual(self.call("GET", f"/runs/{started['run_id']}", token=self.BETA)[0], 404)  # not beta's run
        self.assertEqual(self.call("POST", "/jobs/acme_catalog/run", {}, self.BETA)[0], 404)  # not beta's job
        code, body = self.call("POST", "/jobs/acme_catalog/run", {}, self.ACME)
        self.assertEqual((code, body["code"], body["limit"]), (429, "quota_exceeded", "runs_per_day"))
        self.assertGreater(body["retry_after_seconds"], 0)
        self.assertEqual(self.call("POST", "/jobs/acme_catalog/run", {}, self.ADMIN)[0], 202)  # the administrator is not limited

    def test_a_customer_asking_for_a_job_that_does_not_exist_learns_no_path(self):
        for method, path, body in (("GET", "/jobs/nope/status", None), ("POST", "/jobs/nope/run", {}), ("PUT", "/jobs/nope/schedule", {"schedule": None})):
            code, answer = self.call(method, path, body, self.ACME)
            self.assertEqual((code, answer), (404, {"error": "not found"}), path)
        self.assertEqual(self.call("GET", "/jobs/nope/status", token=self.ADMIN)[0], 400)  # the administrator still sees what is wrong

    def test_usage_over_http(self):
        code, body = self.call("GET", "/usage", token=self.ACME)
        self.assertEqual((code, body["plan"], body["customer"]), (200, "free", "acme"))
        self.assertEqual(self.call("GET", "/usage?customer=acme", token=self.ADMIN)[1]["customer"], "acme")
        self.assertEqual(self.call("GET", "/usage", token=self.ADMIN)[0], 400)

    def test_mcp_customer_server_runs_and_reads_usage_and_refusals_are_readable(self):
        try:
            from transformer.mcp_server import build_server
        except ImportError:
            self.skipTest("mcp is not installed")
        server = build_server(self.svc, customer="acme")
        names = {t.name for t in asyncio.run(server.list_tools())}
        self.assertTrue({"run_job", "usage", "set_schedule"} <= names)
        self.assertNotIn("get_review", names)
        asyncio.run(server.call_tool("run_job", {"job": "acme_catalog"}))
        with self.assertRaises(Exception) as cm:
            asyncio.run(server.call_tool("run_job", {"job": "acme_catalog"}))
        self.assertIn("quota_exceeded (runs_per_day)", str(cm.exception))
        self.assertIn("Retry in", str(cm.exception))
        with self.assertRaises(Exception) as unknown:  # an unknown job: no file path in the message
            asyncio.run(server.call_tool("job_status", {"job": "nope"}))
        self.assertNotIn("/", str(unknown.exception))


if __name__ == "__main__":
    unittest.main()
