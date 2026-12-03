import dataclasses
import json
import time
import unittest
from pathlib import Path

from tests.test_plans import PlanTools, plans_file
from tests.test_service import ApiBase, Base

try:
    import openpyxl
except ImportError:
    openpyxl = None


class TestFormatPerRun(PlanTools, Base):
    """The test service writes jsonl by default; a run can ask for another format and the others are left alone."""

    def test_a_run_keeps_the_format_it_asked_for_and_the_default_applies_without_a_request(self):
        first = self.svc.run_job("acme_catalog")
        self.assertEqual((first["output_format"], Path(first["output"]).suffix), ("jsonl", ".jsonl"))
        asked = self.svc.run_job("acme_catalog", output_format="csv")
        self.assertEqual((asked["output_format"], Path(asked["output"]).suffix), ("csv", ".csv"))
        self.assertTrue(Path(first["output"]).exists())  # the earlier output in another format is untouched
        self.assertEqual(Path(self.svc.run_job("acme_catalog")["output"]).suffix, ".jsonl")  # a later run without a request is back to the default
        self.assertEqual(Path(self.svc.run_job("acme_catalog", output_format="csv")["output"]).read_text().splitlines()[0].split(",")[0], "id")

    @unittest.skipUnless(openpyxl, "openpyxl is not installed")
    def test_excel_can_be_asked_for_in_one_run(self):
        rec = self.svc.run_job("acme_catalog", output_format="xlsx")
        self.assertEqual(openpyxl.load_workbook(rec["output"]).active.max_row, 601)

    def test_an_unknown_format_is_refused_before_anything_runs(self):
        for bad in ("xml", "CSV ", "docx"):
            with self.assertRaisesRegex(ValueError, r"^format must be one of \["):  # the service's own message, not the config's "output_format must be ..."
                self.svc.run_job("acme_catalog", output_format=bad)
        self.assertEqual(self.llm.payloads, [])
        self.assertNotIn("acme_catalog", self.svc._running)  # nothing is left marked as running

    def test_a_customer_can_have_its_own_default_and_a_run_still_overrides_it(self):
        self.assertEqual(self.svc.set_customer_rules("acme", {"output_format": "csv"})["errors"], [])
        self.assertEqual(self.svc.run_job("acme_catalog")["output_format"], "csv")
        self.assertEqual(self.svc.run_job("acme_catalog", output_format="jsonl")["output_format"], "jsonl")
        refused = self.svc.set_customer_rules("acme", {"output_format": "pdf"})
        self.assertTrue(refused["errors"])
        self.assertEqual(json.loads((self.cfg_dir / "customers" / "acme.json").read_text())["output_format"], "csv")  # the bad value was put back

    def test_changing_the_default_does_not_force_a_new_mapping(self):
        self.svc.run_job("acme_catalog")
        self.svc.set_customer_rules("acme", {"output_format": "csv"})
        self.assertEqual(self.svc.run_job("acme_catalog")["status"], "reused")  # output_format is not part of the mapping

    def test_the_same_input_returns_the_earlier_result_only_for_the_same_format(self):
        (self.cfg_dir / "plans.json").write_text(json.dumps(plans_file()))
        self.svc.cfg = dataclasses.replace(self.svc.cfg, max_cost_usd=1.0)
        self.svc.run_job("acme_catalog", enforce=True, output_format="csv")
        self.assertEqual(self.svc.run_job("acme_catalog", enforce=True, output_format="csv")["status"], "cached")
        other = self.svc.run_job("acme_catalog", enforce=True, output_format="jsonl")
        self.assertNotEqual(other["status"], "cached")  # a different format is a different result
        self.assertEqual(other["output_format"], "jsonl")
        self.assertEqual(self.svc.run_job("acme_catalog", enforce=True, output_format="jsonl")["status"], "cached")


class TestFormatOverHttpAndMcp(PlanTools, ApiBase):
    def wait(self, run_id, token):
        for _ in range(200):
            state = self.call("GET", f"/runs/{run_id}", token=token)[1]
            if state["state"] != "running":
                return state
            time.sleep(0.05)
        self.fail("run did not finish")

    def test_the_api_takes_a_format_for_one_run_and_refuses_an_unknown_one(self):
        code, started = self.call("POST", "/jobs/acme_catalog/run", {"format": "csv"}, self.ACME)
        self.assertEqual(code, 202)
        state = self.wait(started["run_id"], self.ACME)
        self.assertEqual((state["state"], state["result"]["output_format"]), ("done", "csv"))
        code, body = self.call("POST", "/jobs/acme_catalog/run", {"format": "pdf"}, self.ACME)
        self.assertEqual(code, 400)
        self.assertIn("format must be one of", body["error"])
        _, started = self.call("POST", "/jobs/acme_catalog/run", {}, self.ACME)  # no format: the default again
        self.assertEqual(self.wait(started["run_id"], self.ACME)["result"]["output_format"], "jsonl")

    def test_the_upload_page_sends_the_chosen_format_and_remembers_it_in_the_browser_only(self):
        root = Path(__file__).resolve().parent.parent / "transformer" / "web"
        js, html = (root / "app.js").read_text(), (root / "index.html").read_text()
        self.assertIn('Object.assign(format ? {format} : {}, rematch ? {rematch: true} : {}, Object.keys(files).length ? {files} : {}, $("job").hidden ? {} : {review: true}, approving ? {approve: approving} : {})', js)
        self.assertIn('localStorage.setItem("format"', js)
        for value in ('value=""', 'value="csv"', 'value="xlsx"', 'value="jsonl"', 'value="parquet"'):
            self.assertIn(value, html)
        self.assertNotIn("document.cookie", js)  # no cookie: the choice is not sent along with every request

    def test_mcp_run_job_takes_a_format(self):
        import asyncio
        try:
            from transformer.mcp_server import build_server
        except ImportError:
            self.skipTest("mcp is not installed")
        ran = asyncio.run(build_server(self.svc, customer="acme").call_tool("run_job", {"job": "acme_catalog", "output_format": "csv"}))
        self.assertIn('"output_format": "csv"', str(ran))


if __name__ == "__main__":
    unittest.main()
