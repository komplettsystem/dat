import io
import json
import os
import time
import unittest
import urllib.error
import urllib.request
from datetime import timedelta
from pathlib import Path

from tests.fakes import RETAIL_GOOD, RETAIL_SWAPPED, FakeLLM, queue, rule_review
from tests.test_plans import PlanTools, plans_file
from tests.test_service import ApiBase, Base
from transformer.plans import PlanLimit
from transformer.schemas import ConfigError
from transformer.usage import now

UPLOADS_ONLY = {"storage": ["upload"]}


class UploadBase(PlanTools, Base):
    """A customer on a plan that takes uploads only, with a job reading `upload://catalog.csv` and `upload://stock.csv`."""

    def setUp(self):
        super().setUp()
        (self.cfg_dir / "plans.json").write_text(json.dumps(plans_file(**UPLOADS_ONLY)))
        self.job_file = self.cfg_dir / "jobs" / "acme_catalog.json"
        self.job_file.write_text(json.dumps(dict(self.job, sources={"catalog": "upload://catalog.csv", "stock": "upload://stock.csv"})))
        self.feeds = self.t / "feeds"
        self.cache = self.svc.cache

    def upload_feeds(self):
        for name in ("catalog.csv", "stock.csv"):
            self.svc.save_upload("acme", name, io.BytesIO((self.feeds / name).read_bytes()), (self.feeds / name).stat().st_size)

    def age(self, path, days):
        t = time.time() - days * 86400
        os.utime(path, (t, t))


class TestUploadsAndOutputs(UploadBase):
    def test_a_result_is_named_after_its_input_and_two_jobs_reading_one_file_do_not_overwrite_each_other(self):
        (self.cfg_dir / "jobs" / "acme--second.json").write_text(json.dumps(dict(self.job, job="acme--second", sources={"catalog": "upload://catalog.csv", "stock": "upload://stock.csv"})))
        self.upload_feeds()
        first = self.svc.run_job("acme_catalog", enforce=True)
        self.llm = FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review)  # the second job makes a mapping of its own
        second = self.svc.run_job("acme--second", enforce=True)
        self.assertEqual((first["download"], second["download"]), ("catalog.jsonl", "catalog_2.jsonl"))  # the file's name; the second job's result takes a number, like a second upload of one name
        self.assertEqual(second["report"], "catalog_2.report.json")
        self.assertEqual([o["name"] for o in self.svc.list_outputs("acme")], ["catalog.jsonl", "catalog.report.json", "catalog_2.jsonl", "catalog_2.report.json"])  # nothing was overwritten
        again = self.svc.run_job("acme_catalog", enforce=True)
        self.assertEqual(again["download"], "catalog.jsonl")  # a job running again keeps its own name: that is what replaces its earlier result
        self.assertEqual(self.svc.run_job("acme--second", enforce=True)["download"], "catalog_2.jsonl")

    def test_a_job_that_reads_a_pattern_or_a_folder_is_named_by_its_own_name(self):
        job = self.svc.job("acme_catalog")
        for source in ("s3://landing/acme/*.csv.gz", "s3://landing/acme/", str(self.feeds)):
            with self.subTest(source=source):
                other = type(job)(**{**job.__dict__, "job": "acme--v1.2", "sources": {"catalog": source}})
                self.assertEqual(self.svc._output_stem(other), "v1_2")  # a dot in the name would cut the report's name short

    def test_an_uploaded_file_runs_and_the_output_waits_for_download_in_the_cache(self):
        self.upload_feeds()
        rec = self.svc.run_job("acme_catalog", enforce=True)
        self.assertEqual(rec["status"], "locked_new")
        self.assertEqual(rec["download"], "catalog.jsonl")
        self.assertEqual(rec["report"], "catalog.report.json")
        self.assertEqual([o["name"] for o in self.svc.list_outputs("acme")], ["catalog.jsonl", "catalog.report.json"])  # the report is listed and fetched like the output
        self.assertEqual(len(self.svc.output_file("acme", "catalog.jsonl").read_text().splitlines()), 600)
        self.assertEqual(self.svc.list_outputs("beta"), [])  # held per customer
        with self.assertRaises(FileNotFoundError):
            self.svc.output_file("beta", "catalog.jsonl")

    def test_names_cannot_point_anywhere_else_and_unreadable_formats_are_refused(self):
        for bad in ("../x.csv", "a/b.csv", ".hidden.csv", "x..csv", "", "a" * 101 + ".csv"):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                self.svc.upload_path("acme", bad)
        with self.assertRaises(ValueError):
            self.svc.upload_path("acme", "notes.exe")
        with self.assertRaises(ConfigError):
            self.svc.upload_path("../beta", "a.csv")

    def test_a_missing_upload_says_it_expired_and_what_to_do(self):
        with self.assertRaises(FileNotFoundError) as cm:
            self.svc.run_job("acme_catalog", enforce=True)
        self.assertIn("Upload it again", str(cm.exception))

    def test_the_size_limit_is_checked_before_reading_and_again_while_reading(self):
        self.use_plans(max_file_mb=0.001, storage=["upload"])
        (self.cfg_dir / "plans.json").write_text(json.dumps(plans_file(max_file_mb=0.001, storage=["upload"])))

        class Unreadable:
            def read(self, n=-1):
                raise AssertionError("a file declared too large must not be read")
        with self.assertRaises(PlanLimit) as cm:
            self.svc.save_upload("acme", "big.csv", Unreadable(), 5_000_000)
        self.assertEqual((cm.exception.limit, cm.exception.code), ("file_size", "not_in_plan"))
        with self.assertRaises(PlanLimit) as cm:  # no length given: counted while reading
            self.svc.save_upload("acme", "big.csv", io.BytesIO(b"x" * 5000), None)
        self.assertEqual(cm.exception.limit, "file_size")
        self.assertEqual(list(self.cache.rglob("big.csv*")), [])  # nothing half-written is left

    def test_what_a_customer_holds_is_capped_and_a_full_cache_says_when_space_frees_up(self):
        (self.cfg_dir / "plans.json").write_text(json.dumps(plans_file(max_cache_mb=0.002, storage=["upload"])))
        self.svc.save_upload("acme", "a.csv", io.BytesIO(b"x" * 1500), 1500)
        with self.assertRaises(PlanLimit) as cm:
            self.svc.save_upload("acme", "b.csv", io.BytesIO(b"x" * 1500), 1500)
        self.assertEqual((cm.exception.limit, cm.exception.code), ("cache_size", "quota_exceeded"))
        self.svc.save_upload("acme", "a.csv", io.BytesIO(b"y" * 1900), 1900)  # replacing a file frees its own space
        self.svc.delete_upload("acme", "a.csv")
        self.svc.save_upload("acme", "b.csv", io.BytesIO(b"x" * 1500), 1500)

    def test_a_plan_without_uploads_refuses_them(self):
        (self.cfg_dir / "plans.json").write_text(json.dumps(plans_file(storage=["bucket"])))
        with self.assertRaises(PlanLimit) as cm:
            self.svc.save_upload("acme", "a.csv", io.BytesIO(b"a,b\n1,2\n"), 8)
        self.assertEqual(cm.exception.limit, "storage")

    def test_customers_never_see_server_paths(self):
        self.upload_feeds()
        shown = self.svc.for_customer({"output": "/srv/x", "review": "/srv/r", "error": "Traceback...\n  File \"/srv/a.py\"\nValueError: bad", "rows": 3,
                                       "last_run": {"output": "/srv/x", "status": "reused"}})
        self.assertEqual(shown, {"error": "ValueError: bad", "rows": 3, "last_run": {"status": "reused"}})


class TestPurge(UploadBase):
    def test_files_older_than_the_retention_are_deleted_and_newer_ones_kept(self):
        self.upload_feeds()
        self.svc.run_job("acme_catalog", enforce=True)
        up, out, rep = self.svc.upload_path("acme", "catalog.csv"), self.svc.output_file("acme", "catalog.jsonl"), self.svc.output_file("acme", "catalog.report.json")
        self.age(up, 0.5)
        self.age(out, 0.5)
        self.age(rep, 0.5)
        self.assertEqual(self.svc.purge()["files_deleted"], 0)  # a day is the default and half a day is younger
        self.age(up, 2)
        res = self.svc.purge()
        self.assertEqual(res["files_deleted"], 1)
        self.assertFalse(up.exists())
        self.assertTrue(out.exists())
        self.age(out, 2)
        self.age(rep, 2)
        self.svc.purge()
        self.assertFalse(out.exists())
        self.assertFalse(rep.exists())  # the report is deleted with its output, on the same clock
        self.assertFalse((self.cache / "outputs" / "acme").exists())  # the empty folder goes too

    def test_the_plan_sets_the_retention(self):
        (self.cfg_dir / "plans.json").write_text(json.dumps(plans_file(storage=["upload"], retention_days=7)))
        self.upload_feeds()
        up = self.svc.upload_path("acme", "catalog.csv")
        self.age(up, 3)
        self.assertEqual(self.svc.purge()["files_deleted"], 0)
        self.age(up, 8)
        self.assertEqual(self.svc.purge()["files_deleted"], 1)

    def test_purge_only_touches_the_cache_never_an_output_destination_or_the_store(self):
        bucket_like = self.t / "customer_bucket" / "out" / "acme"  # a job's own output location, however old
        bucket_like.mkdir(parents=True)
        mine, outside, link_target = bucket_like / "result.jsonl", self.t / "out" / "x.jsonl", self.t / "precious.txt"
        outside.parent.mkdir(exist_ok=True)
        for p in (mine, outside, link_target):
            p.write_text("keep")
            self.age(p, 100)
        (self.cache / "uploads" / "acme").mkdir(parents=True)
        os.symlink(link_target, self.cache / "uploads" / "acme" / "link.csv")  # a link inside the cache that points outside
        locked = self.svc.store._dir("acme/test_retail", "abc123") / "v1.json"
        locked.write_text("{}")
        self.age(locked, 100)
        self.svc.purge()
        for p in (mine, outside, link_target, locked, self.cache / "uploads" / "acme" / "link.csv"):
            self.assertTrue(p.exists() or p.is_symlink(), p)
        self.assertEqual(link_target.read_text(), "keep")

    def test_an_interrupted_write_is_cleaned_after_an_hour(self):
        d = self.cache / "uploads" / "acme"
        d.mkdir(parents=True)
        stale, fresh = d / "a.csv.part", d / "b.csv.part"
        stale.write_text("x")
        fresh.write_text("x")
        self.age(stale, 0.1)
        self.svc.purge()
        self.assertFalse(stale.exists())
        self.assertTrue(fresh.exists())

    def test_flag_examples_and_row_keys_expire_but_the_flag_stays(self):
        flag = self.svc.add_flag("acme", "test_retail", "price", "too low", "wrong_value", "id", "A-1", {"price": "1.00 EUR"}, "x")
        recent = self.svc.add_flag("acme", "test_retail", "price", "again", "wrong_value", "id", "A-2", None, "x")
        res = self.svc.purge(now=now() + timedelta(days=2))
        self.assertEqual(res["flag_examples_erased"], 2)
        got = self.svc.flags.get(flag["id"])
        self.assertEqual((got.example, got.row_key_value, got.note, got.status, got.row_key_field), (None, None, "too low", "open", "id"))
        self.assertIsNotNone(recent)

    def test_a_flag_whose_row_key_expired_does_not_break_the_next_run(self):
        self.upload_feeds()
        self.svc.run_job("acme_catalog", enforce=True)
        self.svc.add_flag("acme", "test_retail", "price", "too low", "wrong_value", "id", "A-1", None, "x")
        self.svc.purge(now=now() + timedelta(days=2))
        self.upload_feeds()
        rec = self.svc.run_job("acme_catalog")  # the flag forces a recheck, now without the row to look at
        self.assertIn(rec["status"], ("locked_new", "kept_current"))
        self.assertEqual(rec["error"], "")

    def test_cached_results_expire_with_the_retention(self):
        self.upload_feeds()
        self.svc.run_job("acme_catalog", enforce=True)
        self.assertEqual(self.svc.purge()["cached_results_dropped"], 0)
        self.assertEqual(self.svc.purge(now=now() + timedelta(days=2))["cached_results_dropped"], 1)

    def test_a_run_for_a_customer_purges_that_customers_expired_files_first(self):
        self.upload_feeds()
        stale = self.svc.upload_path("acme", "old.csv")
        stale.write_text("a\n1\n")
        self.age(stale, 3)
        self.svc.run_job("acme_catalog", enforce=True)
        self.assertFalse(stale.exists())


class TestExamplesLeaveTheCommittedFiles(UploadBase):
    def needs_review(self):
        self.llm = FakeLLM(propose_mapping=queue(RETAIL_SWAPPED), repair_mapping=queue(RETAIL_SWAPPED), review_fields=rule_review)
        self.svc.llm_factory = lambda cfg: self.llm
        self.upload_feeds()
        return self.svc.run_job("acme_catalog", enforce=True)

    def test_the_committed_review_has_no_customer_values_and_the_details_are_held_apart(self):
        rec = self.needs_review()
        self.assertEqual(rec["status"], "needs_review")
        committed = Path(rec["review"]).read_text()
        self.assertNotIn("navy blue", committed)  # a failing price value
        self.assertNotIn("look like prices", committed)  # the model's reason can quote values
        self.assertIn("semantic 0.10", committed)  # the score is kept
        review = self.svc.review("acme_catalog")
        self.assertIn("navy blue", review["details"])
        self.assertIn("look like prices", review["details"])
        self.assertIn(str(self.cache / "details"), str(self.svc.store.details_root))
        self.age(next((self.cache / "details").rglob("*.md")), 3)
        self.svc.purge()
        self.assertIsNone(self.svc.review("acme_catalog")["details"])
        self.assertIn("semantic 0.10", self.svc.review("acme_catalog")["text"])  # the guidance stays

    def test_the_run_log_keeps_scores_but_not_the_models_reasons(self):
        self.needs_review()
        logged = json.dumps(self.svc.last_run(self.svc.job("acme_catalog")))
        self.assertIn("semantic 0.10", logged)
        self.assertNotIn("look like prices", logged)

    def test_the_record_the_caller_gets_still_has_the_reasons(self):
        rec = self.needs_review()
        self.assertTrue(any("look like prices" in p for p in rec["problems"]))

    def test_without_a_details_folder_the_values_stay_in_the_review_as_before(self):
        from transformer.store import Store
        store = Store(self.t / "plain")
        path = store.write_review("a/b", "fp", "no values", "with values")
        self.assertEqual(path.read_text(), "with values")
        self.assertIsNone(store.review_details(path))


class TestFilesOverHttp(PlanTools, ApiBase):
    def setUp(self):
        super().setUp()
        (self.cfg_dir / "plans.json").write_text(json.dumps(plans_file(max_file_mb=1, **UPLOADS_ONLY)))
        (self.cfg_dir / "jobs" / "acme_catalog.json").write_text(json.dumps(dict(self.job, sources={"catalog": "upload://catalog.csv", "stock": "upload://stock.csv"})))

    def put(self, name, data, token, headers=None):
        req = urllib.request.Request(f"{self.base}/uploads/{name}", method="PUT", data=data, headers={"Authorization": f"Bearer {token}", **(headers or {})})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.load(e)

    def get_raw(self, path, token):
        req = urllib.request.Request(self.base + path, headers={"Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.load(e)

    def test_upload_run_download_and_delete(self):
        feeds = self.t / "feeds"
        for name in ("catalog.csv", "stock.csv"):
            code, body = self.put(name, (feeds / name).read_bytes(), self.ACME)
            self.assertEqual((code, body["use_in_a_job_as"]), (201, f"upload://{name}"))
        self.assertEqual([u["name"] for u in self.call("GET", "/uploads", token=self.ACME)[1]["uploads"]], ["catalog.csv", "stock.csv"])
        self.assertEqual(self.call("GET", "/uploads", token=self.BETA)[1]["uploads"], [])
        _, started = self.call("POST", "/jobs/acme_catalog/run", {}, self.ACME)
        for _ in range(100):
            state = self.call("GET", f"/runs/{started['run_id']}", token=self.ACME)[1]
            if state["state"] != "running":
                break
            time.sleep(0.05)
        self.assertEqual((state["state"], state["result"]["download"]), ("done", "catalog.jsonl"))
        self.assertNotIn("output", state["result"])  # no server path for a customer
        self.assertEqual(self.call("GET", "/outputs", token=self.ACME)[1]["outputs"][0]["name"], "catalog.jsonl")
        code, data = self.get_raw("/outputs/catalog.jsonl", self.ACME)
        self.assertEqual((code, len(data.splitlines())), (200, 600))
        self.assertEqual(self.get_raw("/outputs/catalog.jsonl", self.BETA)[0], 404)  # beta has no such output
        self.assertEqual(self.get_raw("/outputs/acme_catalog.jsonl?customer=acme", self.BETA)[0], 404)  # a customer token cannot name another customer
        self.assertEqual(self.call("DELETE", "/uploads/catalog.csv", token=self.ACME)[0], 200)
        self.assertEqual(self.call("DELETE", "/uploads/catalog.csv", token=self.ACME)[0], 404)

    def test_a_file_over_the_limit_is_refused_with_the_answer_not_a_dropped_connection(self):
        code, body = self.put("big.csv", b"x" * 3_000_000, self.ACME)
        self.assertEqual((code, body["code"], body["limit"]), (403, "not_in_plan", "file_size"))

    def test_upload_needs_a_token_a_valid_name_and_a_customer(self):
        self.assertEqual(self.put("a.csv", b"a\n1\n", "wrong-token-0123456789")[0], 401)
        self.assertEqual(self.put("..%2Fa.csv", b"a\n1\n", self.ACME)[0], 400)
        self.assertEqual(self.put("a.exe", b"a", self.ACME)[0], 400)
        self.assertEqual(self.put("a.csv", b"a\n1\n", self.ADMIN)[0], 400)  # the administrator must say which customer
        self.assertEqual(self.put("a.csv?customer=acme", b"a\n1\n", self.ADMIN)[0], 201)
        self.assertEqual(self.get_raw("/outputs/catalog.jsonl", "wrong-token-0123456789")[0], 401)


class TestAgentInstructions(PlanTools, ApiBase):
    def test_they_are_public_and_every_call_and_tool_they_name_exists(self):
        import asyncio
        import re
        from transformer.api import Api
        from transformer.instructions import AGENT_INSTRUCTIONS
        with urllib.request.urlopen(f"{self.base}/llms.txt") as r:  # no token
            self.assertEqual((r.status, r.headers["Content-Type"].split(";")[0]), (200, "text/plain"))
            self.assertEqual(r.read().decode(), AGENT_INSTRUCTIONS)
        api = Api(self.svc, self.ADMIN)
        routes = [(m, re.compile(p)) for (m, p, _) in api.routes()] + [("PUT", re.compile(r"/uploads/[^/]+")), ("GET", re.compile(r"/outputs/[^/]+")), ("GET", re.compile(r"/health")), ("GET", re.compile(r"/llms\.txt")), ("GET", re.compile(r"/sample-catalog(-changed)?\.csv")), ("POST", re.compile(r"/tokens/rotate")), ("POST", re.compile(r"/invitation-requests"))]
        named = re.findall(r"\b(GET|POST|PUT|DELETE) (/[\w/<>{}.\-]*)", AGENT_INSTRUCTIONS)
        self.assertGreaterEqual(len(named), 6)
        for method, path in named:
            concrete = re.sub(r"<[^>]+>", "1", path)  # 1 fits both name and numeric-id patterns
            self.assertTrue(any(m == method and p.fullmatch(concrete) for m, p in routes), f"{method} {path} is not a route")
        try:
            from transformer.mcp_server import build_server
        except ImportError:
            return
        tools = {t.name for t in asyncio.run(build_server(self.svc, customer="acme").list_tools())}
        for tool in re.findall(r"`([a-z_]+)`", AGENT_INSTRUCTIONS) + re.findall(r"\b(list_jobs|flag_issue)\b", AGENT_INSTRUCTIONS):
            if tool not in ("download", "retry_after_seconds", "quota_exceeded", "not_in_plan", "upgrade", "failed", "limit", "push", "token_scope", "replaced", "reused", "locked_new", "matched", "needs_match", "kept_current", "needs_review", "cached", "error", "values_moved", "can_accept"):  # names of answer fields and states, not tools
                self.assertIn(tool, tools, tool)


class TestAgentInstructionsCoverTheStatuses(unittest.TestCase):
    def test_every_status_a_run_can_end_with_is_explained_to_an_agent(self):
        import re
        from transformer.engine import Result
        from transformer.instructions import AGENT_INSTRUCTIONS
        listed = re.search(r"status: str  # ([a-z_ |]+)", (Path(__file__).parent.parent / "transformer" / "engine.py").read_text()).group(1).strip().split(" | ")
        self.assertGreaterEqual(len(listed), 7)
        for status in listed + ["cached"]:  # cached comes from the service, not the engine
            self.assertRegex(AGENT_INSTRUCTIONS, rf"- `{status}`: ", status)


class TestFilesOverMcp(UploadBase):
    def test_an_upload_says_when_it_replaced_a_file_and_an_agent_can_delete_one(self):
        import asyncio
        try:
            from transformer.mcp_server import build_server
        except ImportError:
            self.skipTest("mcp is not installed")
        server = build_server(self.svc, customer="acme")
        call = lambda tool, args: str(asyncio.run(server.call_tool(tool, args)))
        self.assertIn('"replaced": false', call("upload_text", {"name": "a.csv", "content": "x\n1\n"}))
        self.assertIn('"replaced": true', call("upload_text", {"name": "a.csv", "content": "x\n2\n"}))
        self.assertIn('"deleted": "a.csv"', call("delete_upload", {"name": "a.csv"}))
        self.assertNotIn("a.csv", call("list_uploads", {}))
        self.assertIn('"replaced": false', call("upload_text", {"name": "a.csv", "content": "x\n3\n"}))  # the name is free again

    def test_a_customer_server_uploads_runs_and_reads_the_output_as_text(self):
        import asyncio
        try:
            from transformer.mcp_server import build_server
        except ImportError:
            self.skipTest("mcp is not installed")
        server = build_server(self.svc, customer="acme")
        names = {t.name for t in asyncio.run(server.list_tools())}
        self.assertTrue({"upload_text", "list_uploads", "list_outputs", "get_output_text"} <= names)
        self.assertFalse({"upload_text", "get_output_text"} & {t.name for t in asyncio.run(build_server(self.svc).list_tools())})  # not on the unscoped server
        for name in ("catalog.csv", "stock.csv"):
            asyncio.run(server.call_tool("upload_text", {"name": name, "content": (self.feeds / name).read_text()}))
        ran = asyncio.run(server.call_tool("run_job", {"job": "acme_catalog"}))
        self.assertIn("catalog.jsonl", str(ran))
        for shown in (ran, asyncio.run(server.call_tool("job_status", {"job": "acme_catalog"})), asyncio.run(server.call_tool("list_jobs", {}))):
            self.assertNotIn(str(self.t), str(shown))  # no server path, and no storage location of the job
        out = asyncio.run(server.call_tool("get_output_text", {"name": "catalog.jsonl", "max_chars": 50}))
        self.assertIn("truncated", str(out))
        with self.assertRaises(Exception):
            asyncio.run(server.call_tool("upload_text", {"name": "../x.csv", "content": "a"}))


if __name__ == "__main__":
    unittest.main()
