import csv
import io
import json
import shutil
import subprocess
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

from tests.test_plans import plans_file
from tests.test_service import ApiBase

ROOT = Path(__file__).resolve().parent.parent
NODE = shutil.which("node")
PROPS = {"SERVICE_URL": "https://svc.example/", "TOKEN": "rw_secret", "FILE_NAME": "sheet.jsonl", "SHEET_NAME": "Leads"}


def play(scenario: dict) -> dict:
    """Run the Google Sheets script against stand-ins for Google's objects and return what it would have sent."""
    with tempfile.TemporaryDirectory() as t:
        path = Path(t) / "scenario.json"
        path.write_text(json.dumps(scenario))
        out = subprocess.run([NODE, "tests/gas_harness.js", str(path)], cwd=ROOT, capture_output=True, text=True, timeout=60)
    if out.returncode != 0:
        raise AssertionError(out.stderr)
    return json.loads(out.stdout)


def day(iso: str) -> dict:
    return {"__date": iso}


@unittest.skipUnless(NODE, "node is not installed")
class TestTheScriptsLogic(unittest.TestCase):
    def test_a_sheet_becomes_json_lines_under_the_header_row_and_is_uploaded_with_the_token(self):
        rows = [["Leads, November"], [], ["id", "email", "added", "stamp", "", "id", "paid"],
                ["L1", "a@b.co", day("2026-11-01T00:00:00Z"), day("2026-11-01T10:15:00Z"), "", "x", True],
                ["", "", "", "", "", "", ""],
                ["L2", "", day("2026-11-02T00:00:00Z"), "", "ignored", "y", 12.5]]
        got = play({"properties": {**PROPS, "HEADER_ROW": "3"}, "tabs": {"Leads": rows}})
        self.assertIsNone(got["error"])
        (up,) = got["calls"]
        self.assertEqual((up["method"], up["url"], up["headers"]), ("put", "https://svc.example/uploads/sheet.jsonl", {"Authorization": "Bearer rw_secret"}))
        lines = [json.loads(x) for x in up["payload"].splitlines()]
        self.assertEqual(lines[0], {"id": "L1", "email": "a@b.co", "added": "2026-11-01", "stamp": "2026-11-01 10:15:00", "column_5": None, "id_2": "x", "paid": True})
        self.assertEqual(lines[1], {"id": "L2", "email": None, "added": "2026-11-02", "stamp": None, "column_5": "ignored", "id_2": "y", "paid": 12.5})
        self.assertEqual(len(lines), 2)  # the blank row is skipped

    def test_the_job_is_started_after_a_good_upload_and_not_after_a_refused_one(self):
        base = {"properties": {**PROPS, "JOB": "acme_catalog"}, "tabs": {"Leads": [["id"], ["L1"]]}}
        ok = play(base)
        self.assertEqual([(c["method"], c["url"]) for c in ok["calls"]], [("put", "https://svc.example/uploads/sheet.jsonl"), ("post", "https://svc.example/jobs/acme_catalog/run"),
                                                                           ("get", "https://svc.example/runs/r1")])
        self.assertIn("The run finished: status locked_new, 1 rows, result x.csv.", ok["log"][-1])
        refused = play({**base, "responses": [{"code": 403, "text": '{"code": "not_in_plan"}'}]})
        self.assertEqual(len(refused["calls"]), 1)
        self.assertIn("upload was refused (HTTP 403)", refused["error"])
        self.assertIn("not_in_plan", refused["error"])

    def test_the_script_waits_for_the_run_and_says_how_it_ended(self):
        base = {"properties": {**PROPS, "JOB": "acme_catalog"}, "tabs": {"Leads": [["id"], ["L1"]]}}
        started = {"code": 202, "text": '{"run_id": "r9"}'}
        failed = play({**base, "responses": [{"code": 201, "text": "{}"}, started, {"code": 200, "text": json.dumps({"state": "failed", "limit": {"error": "The free plan allows 20 runs a day"}})}]})
        self.assertIn("The run failed: The free plan allows 20 runs a day", failed["error"])
        busy = [{"code": 201, "text": "{}"}, started] + [{"code": 200, "text": '{"state": "running"}'}] * 25
        going = play({**base, "responses": busy})
        self.assertIsNone(going["error"])
        self.assertEqual(len(going["slept"]), 20)  # about a minute, then it stops waiting
        self.assertIn("still going", going["log"][-1])
        quota = play({**base, "responses": [{"code": 201, "text": "{}"}, {"code": 429, "text": '{"code": "quota_exceeded", "retry_after_seconds": 600}'}]})
        self.assertIn("run was refused (HTTP 429)", quota["error"])

    def test_the_spreadsheet_gets_a_menu(self):
        got = play({"properties": PROPS, "tabs": {}, "openMenu": True})
        self.assertEqual(got["menus"], [{"title": "Data transformer", "items": [["Send this sheet", "pushSheet"]]}])

    def test_missing_settings_and_empty_sheets_say_what_to_fix(self):
        self.assertIn("TOKEN is missing", play({"properties": {k: v for k, v in PROPS.items() if k != "TOKEN"}, "tabs": {"Leads": [["id"], ["L1"]]}})["error"])
        self.assertIn('no tab named "Leads"', play({"properties": PROPS, "tabs": {"Other": [["id"]]}})["error"])
        self.assertIn("must end in .jsonl", play({"properties": {**PROPS, "FILE_NAME": "sheet.csv"}, "tabs": {"Leads": [["id"]]}})["error"])
        self.assertIn("Nothing to send", play({"properties": PROPS, "tabs": {"Leads": [["id", "name"]]}})["error"])
        self.assertIn("HEADER_ROW must be", play({"properties": {**PROPS, "HEADER_ROW": "0"}, "tabs": {"Leads": [["id"]]}})["error"])


@unittest.skipUnless(NODE, "node is not installed")
class TestTheScriptEndToEnd(ApiBase):
    """What the script sends, replayed against the real API with a push token: upload, run, and the result is the same as for any file."""

    def test_the_sheet_the_script_sends_is_mapped_like_a_file(self):
        (self.cfg_dir / "plans.json").write_text(json.dumps(plans_file(storage=["upload"])))
        (self.cfg_dir / "jobs" / "acme_catalog.json").write_text(json.dumps(dict(self.job, sources={"catalog": "upload://sheet.jsonl", "stock": "upload://stock.csv"})))
        stock = (self.t / "feeds" / "stock.csv")
        self.svc.save_upload("acme", "stock.csv", io.BytesIO(stock.read_bytes()), stock.stat().st_size)
        _, push = self.call("POST", "/tokens", {"customer": "acme", "scope": "push", "label": "sheet"}, self.ADMIN)
        with open(self.t / "feeds" / "catalog.csv", newline="", encoding="utf-8") as f:
            table = [["Shop export"], *csv.reader(f, delimiter=";")]
        got = play({"properties": {"SERVICE_URL": self.base, "TOKEN": push["token"], "FILE_NAME": "sheet.jsonl", "SHEET_NAME": "Leads", "HEADER_ROW": "2", "JOB": "acme_catalog"},
                    "tabs": {"Leads": table}})
        self.assertIsNone(got["error"])
        up, run = got["calls"][:2]
        put = urllib.request.Request(up["url"], method="PUT", data=up["payload"].encode(), headers=up["headers"])
        with urllib.request.urlopen(put) as r:
            self.assertEqual(r.status, 201)
        post = urllib.request.Request(run["url"], method="POST", data=run["payload"].encode(), headers={**run["headers"], "Content-Type": run["contentType"]})
        with urllib.request.urlopen(post) as r:
            run_id = json.load(r)["run_id"]
        for _ in range(200):
            state = self.call("GET", f"/runs/{run_id}", token=push["token"])[1]
            if state["state"] != "running":
                break
            time.sleep(0.05)
        self.assertEqual((state["state"], state["result"]["rows"]), ("done", 600), state)


if __name__ == "__main__":
    unittest.main()
