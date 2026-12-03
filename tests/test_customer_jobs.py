import asyncio
import io
import json
import unittest
from pathlib import Path

from tests.test_plans import LOCAL, PlanTools
from tests.test_service import ApiBase, Base
from transformer.jobs import customer_job_name, load_job
from transformer.plans import PlanLimit, parse_plans
from transformer.schemas import ConfigError

SOURCES = {"catalog": "catalog.csv", "stock": "stock.csv"}


class Own(PlanTools, Base):
    def upload_feeds(self, customer="acme"):
        for name in ("catalog.csv", "stock.csv"):
            data = (self.t / "feeds" / name).read_bytes()
            self.svc.save_upload(customer, name, io.BytesIO(data), len(data))

    def made(self, name="catalog", customer="acme", sources=None, **kw):
        return self.svc.create_customer_job(customer, name, "test_retail", sources or SOURCES, **kw)


class TestMakingAJob(Own):
    def test_a_customer_makes_a_job_that_is_kept_outside_the_operators_files_and_runs(self):
        made = self.made("my_feed", description="the shop feed")
        self.assertEqual((made["created"], made["job"], made["schema"]), (True, "acme--my_feed", "test_retail"))
        self.assertEqual(made["reads_uploads"], SOURCES)
        self.assertNotIn("sources", made)  # where our storage is stays internal
        self.assertTrue((self.svc.jobs_dir / "acme--my_feed.json").exists())
        self.assertFalse((self.cfg_dir / "jobs" / "acme--my_feed.json").exists())  # not in config/, so not in git
        self.assertEqual(json.loads((self.svc.jobs_dir / "acme--my_feed.json").read_text())["sources"], {"catalog": "upload://catalog.csv", "stock": "upload://stock.csv"})
        self.assertIn("acme--my_feed", [j["job"] for j in self.svc.jobs()])
        self.assertEqual(self.svc.status("acme--my_feed")["customer"], "acme")
        self.upload_feeds()
        r = self.svc.run_job("acme--my_feed", enforce=True)
        self.assertEqual((r["status"], r["rows"]), ("locked_new", 600))

    def test_the_operators_check_ignores_customer_jobs_and_the_operators_jobs_are_still_found(self):
        self.made()
        self.assertEqual(self.svc.job("acme_catalog").customer, "acme")
        self.assertEqual({j.job for j in self.svc.all_jobs()}, {"acme_catalog", "acme--catalog"})
        with self.assertRaises(ConfigError):
            load_job(self.cfg_dir, "acme--catalog")  # config/ alone does not know customer jobs

    def test_the_name_is_short_plain_and_cannot_cross_into_another_customers_names(self):
        for bad in ("a--b", "x" * 41, "../evil", "a/b", "", ".hidden", None, 5):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                self.made(bad)
        self.assertEqual(customer_job_name("acme", "a-b_c.d"), "acme--a-b_c.d")
        self.assertEqual(list(self.svc.jobs_dir.glob("*.json")) if self.svc.jobs_dir.exists() else [], [])

    def test_a_job_name_is_not_reused_and_what_is_wrong_leaves_nothing_behind(self):
        self.made("one")
        with self.assertRaises(ConfigError):
            self.made("one")
        for kw, what in (({"sources": {}}, "no feed"), ({"sources": {"a": "a.csv", "b": "b.csv", "c": "c.csv"}}, "three feeds"), ({"sources": {"../x": "a.csv"}}, "bad feed name"),
                         ({"sources": {"a": "notes.docx"}}, "a format that cannot be read"), ({"sources": "catalog.csv"}, "not a mapping")):
            with self.subTest(what=what), self.assertRaises(ConfigError):
                self.svc.create_customer_job("acme", "two", "test_retail", **kw)
        with self.assertRaises(ConfigError):
            self.svc.create_customer_job("acme", "two", "no_such_schema", SOURCES)
        with self.assertRaises(ConfigError):
            self.svc.create_customer_job("nobody", "two", "test_retail", SOURCES)
        self.assertEqual([p.name for p in self.svc.jobs_dir.glob("*.json")], ["acme--one.json"])

    def test_a_customers_own_rules_must_fit_the_schema_it_picks(self):
        with self.assertRaises(ConfigError):  # acme pins a `currency` field that test_leads does not have
            self.svc.create_customer_job("acme", "leads", "test_leads", {"leads": "leads.csv"})
        self.assertFalse(self.svc.jobs_dir.exists() and list(self.svc.jobs_dir.glob("*.json")))

    def test_a_file_whose_name_does_not_start_with_its_owner_is_not_loaded(self):
        self.made()
        path = self.svc.jobs_dir / "acme--catalog.json"
        data = json.loads(path.read_text())
        data["customer"] = "so"  # as if someone edited the owner: the name still says acme
        path.write_text(json.dumps(data))
        with self.assertRaises(ConfigError):
            self.svc.job("acme--catalog")
        (self.svc.jobs_dir / "so--x.json").write_text(json.dumps({**data, "job": "so--x", "customer": "acme"}))
        with self.assertRaises(ConfigError):
            self.svc.job("so--x")


class TestWhereAJobMayRead(Own):
    def test_a_job_never_reads_a_path_or_protocol_that_reaches_this_servers_files(self):
        self.use_plans()  # a plan that allows upload, bucket and local, so only the rule about customers stands in the way
        for ref in ("/etc/passwd", "file:///etc/passwd", "local:///etc/passwd", "http://169.254.169.254/x", "memory://x.csv", "sftp://h/x.csv", "ftp://h/x.csv",
                    "../x.csv", "sub/x.csv", "~/x.csv", "C:\\x.csv", "upload://../x.csv", "github://a/b/c.csv"):
            with self.subTest(ref=ref), self.assertRaises(ConfigError):
                self.made("p", sources={"a": ref})
        for ref in ("/etc", "file:///etc", "local:///etc"):
            with self.subTest(output=ref), self.assertRaises(ConfigError):
                self.made("q", sources={"a": "a.csv"}, output=ref)
        self.assertFalse(self.svc.jobs_dir.exists() and list(self.svc.jobs_dir.glob("*.json")))

    def test_cloud_storage_needs_a_plan_that_includes_it_and_a_result_goes_nowhere_else(self):
        self.use_plans(storage=["upload"])
        with self.assertRaises(PlanLimit) as e:
            self.made("c", sources={"a": "s3://bucket/a.csv"})
        self.assertEqual((e.exception.limit, e.exception.code), ("storage", "not_in_plan"))
        self.use_plans(storage=["upload", "bucket"])
        for ref in ("s3://bucket/a.csv", "gs://bucket/a.csv", "az://box/a.csv"):
            self.made(ref.split(":")[0], sources={"a": ref})
        self.made("o", sources={"a": "a.csv"}, output="s3://bucket/out")
        with self.assertRaises(ConfigError):  # the results of an uploaded file are held for download; a result cannot be written to an upload
            self.made("o2", sources={"a": "a.csv"}, output="upload://x.csv")
        self.use_plans(storage=["upload"])
        with self.assertRaises(PlanLimit):
            self.made("o3", sources={"a": "a.csv"}, output="s3://bucket/out")


class TestHowManyJobs(Own):
    def use_jobs(self, n):
        self.use_plans(max_jobs=n)

    def test_the_plan_limits_the_jobs_a_customer_made_and_deleting_one_frees_a_place(self):
        self.use_jobs(2)
        self.made("a")
        self.made("b")
        with self.assertRaises(PlanLimit) as e:
            self.made("c")
        self.assertEqual((e.exception.limit, e.exception.code), ("jobs", "not_in_plan"))
        self.assertEqual(self.svc.delete_customer_job("acme", "acme--a"), {"deleted": "acme--a"})
        self.made("c")
        self.assertEqual(sorted(p.name for p in self.svc.jobs_dir.glob("*.json")), ["acme--b.json", "acme--c.json"])

    def test_one_customers_jobs_do_not_use_up_anothers_places_and_the_operators_do_not_count(self):
        self.use_jobs(1)
        self.made("a")  # acme also has the operator's job acme_catalog: it does not count
        self.svc.create_customer_job("so", "a", "test_retail", SOURCES)
        with self.assertRaises(PlanLimit):
            self.made("b")

    def test_no_plans_file_means_no_limit_but_the_other_rules_still_apply(self):
        for i in range(30):
            self.made(f"j{i}")
        with self.assertRaises(ConfigError):
            self.made("bad", sources={"a": "/etc/passwd"})

    def test_the_new_plan_keys_are_checked_and_shipped(self):
        for bad in ({"max_jobs": -1}, {"max_own_schemas": "many"}, {"max_jobs": True}):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                parse_plans({"default": "free", "plans": {"free": bad}})
        shipped = parse_plans(json.loads((Path(__file__).resolve().parent.parent / "config" / "plans.json").read_text()))
        self.assertEqual((shipped.plans["free"].max_jobs, shipped.plans["paid"].max_jobs), (3, 20))


class TestDeletingAndScheduling(Own):
    def test_a_customer_deletes_only_its_own_jobs_and_never_while_one_runs(self):
        self.made()
        with self.assertRaises(KeyError):
            self.svc.delete_customer_job("so", "acme--catalog")  # someone else's
        with self.assertRaises(KeyError):
            self.svc.delete_customer_job("acme", "acme_catalog")  # the operator's, which has no customer file
        with self.assertRaises(ConfigError):
            self.svc.delete_customer_job("acme", "../x")
        self.svc._running.add("acme--catalog")
        from transformer.service import Busy
        with self.assertRaises(Busy):
            self.svc.delete_customer_job("acme", "acme--catalog")
        self.svc._running.clear()
        self.svc.delete_customer_job("acme", "acme--catalog")
        self.assertTrue((self.cfg_dir / "jobs" / "acme_catalog.json").exists())
        self.assertFalse((self.svc.jobs_dir / "acme--catalog.json").exists())

    def test_a_schedule_set_on_a_customer_job_is_written_next_to_it_and_follows_the_plan(self):
        self.made("cloud", sources={"a": "s3://bucket/a.csv"})
        self.use_plans(schedule_min_hours=24, storage=["upload", "bucket"])
        self.assertEqual(self.svc.set_schedule("acme--cloud", "daily 03:00", as_customer=True)["schedule"], "daily 03:00")
        self.assertEqual(json.loads((self.svc.jobs_dir / "acme--cloud.json").read_text())["schedule"], "daily 03:00")
        self.assertNotIn("acme--cloud", [p.stem for p in (self.cfg_dir / "jobs").glob("*.json")])
        with self.assertRaises(PlanLimit):
            self.svc.set_schedule("acme--cloud", "hourly", as_customer=True)

    def test_a_job_that_reads_uploads_cannot_be_scheduled_because_uploads_are_deleted(self):
        self.made()
        self.use_plans(schedule_min_hours=24)
        before = (self.svc.jobs_dir / "acme--catalog.json").read_text()
        for as_customer in (True, False):  # nobody can schedule it, the operator included
            with self.subTest(as_customer=as_customer), self.assertRaises(ConfigError) as e:
                self.svc.set_schedule("acme--catalog", "daily 03:00", as_customer=as_customer)
            self.assertIn("cloud storage", str(e.exception))
            self.assertIn("catalog.csv", str(e.exception))
        self.assertEqual((self.svc.jobs_dir / "acme--catalog.json").read_text(), before)
        self.assertIsNone(self.svc.set_schedule("acme--catalog", None)["schedule"])  # removing a schedule is always allowed

    def test_one_scheduled_job_that_cannot_run_does_not_stop_the_scheduler(self):
        legacy = dict(self.job, job="acme_legacy", sources={"catalog": "upload://catalog.csv", "stock": "upload://stock.csv"}, schedule="daily 03:00")
        (self.cfg_dir / "jobs" / "acme_legacy.json").write_text(json.dumps(legacy))  # written by hand: a schedule on uploads cannot be set any more
        due = self.svc.run_due()
        self.assertEqual([f["job"] for f in due["failed"]], ["acme_legacy"])
        self.assertIn("Upload it again", due["failed"][0]["error"])
        self.upload_feeds()
        self.assertEqual([r["job"] for r in self.svc.run_due()["ran"]], ["acme_legacy"])


class TestOverHttp(ApiBase):
    def test_a_customer_makes_lists_runs_and_deletes_a_job_and_nobody_else_can_touch_it(self):
        code, made = self.call("POST", "/jobs", {"job": "feed", "schema": "test_retail", "sources": SOURCES}, self.ACME)
        self.assertEqual((code, made["job"], made["reads_uploads"]), (201, "acme--feed", SOURCES))
        listed = {j["job"]: j for j in self.call("GET", "/jobs", token=self.ACME)[1]["jobs"]}
        self.assertEqual(listed["acme--feed"]["reads_uploads"], SOURCES)
        self.assertNotIn("sources", listed["acme--feed"])
        self.assertEqual(self.call("GET", "/jobs", token=self.BETA)[1]["jobs"], [])
        for method, path in (("GET", "/jobs/acme--feed/status"), ("POST", "/jobs/acme--feed/run"), ("DELETE", "/jobs/acme--feed"), ("PUT", "/jobs/acme--feed/schedule")):
            with self.subTest(path=path):
                self.assertEqual(self.call(method, path, {"schedule": None} if method == "PUT" else None, self.BETA)[0], 404)  # beta cannot learn it exists
        # beta may use the same name for a job of its own, and the two stay apart
        self.assertEqual(self.call("POST", "/jobs", {"job": "feed", "schema": "test_retail", "sources": SOURCES}, self.BETA)[1]["job"], "beta--feed")
        self.assertEqual(self.call("POST", "/jobs", {"job": "feed", "schema": "test_retail", "sources": SOURCES}, self.ACME)[0], 400)  # acme already has it
        self.assertEqual(self.call("DELETE", "/jobs/acme--feed", token=self.ACME), (200, {"deleted": "acme--feed"}))
        self.assertEqual(self.call("GET", "/jobs/acme--feed/status", token=self.ACME)[0], 404)

    def test_what_a_customer_cannot_ask_for_is_refused_with_a_reason(self):
        for body in ({"job": "x", "schema": "test_retail", "sources": {"a": "file:///etc/passwd"}}, {"job": "x", "schema": "nope", "sources": SOURCES},
                     {"job": "x", "schema": "test_retail"}, {"job": "a--b", "schema": "test_retail", "sources": SOURCES}):
            with self.subTest(body=body):
                code, answer = self.call("POST", "/jobs", body, self.ACME)
                self.assertEqual(code, 400)
                self.assertNotIn(str(self.t), json.dumps(answer))  # an answer carries no path of ours
        code, spoof = self.call("POST", "/jobs", {"job": "spoof", "customer": "beta", "schema": "test_retail", "sources": SOURCES}, self.ACME)
        self.assertEqual((code, spoof["job"]), (201, "acme--spoof"))  # a customer token makes jobs for its own customer only, whatever the body says
        self.assertEqual(self.call("GET", "/jobs", token=self.BETA)[1]["jobs"], [])
        self.assertEqual(self.call("DELETE", "/jobs/acme_catalog", token=self.ACME)[0], 404)  # the operator's job for acme is the operator's
        self.assertEqual(self.call("DELETE", "/jobs/acme_catalog", token=self.ADMIN)[0], 400)

    def test_the_administrator_still_writes_jobs_into_config_and_a_script_token_cannot_make_any(self):
        code, made = self.call("POST", "/jobs", {"job": "beta_leads", "customer": "beta", "schema": "test_leads", "sources": {"leads": "x.csv"}}, self.ADMIN)
        self.assertEqual((code, made["created"]), (201, True))
        self.assertTrue((self.cfg_dir / "jobs" / "beta_leads.json").exists())
        code, push = self.call("POST", "/tokens", {"scope": "push", "label": "script"}, self.ACME)
        self.assertEqual(self.call("POST", "/jobs", {"job": "x", "schema": "test_retail", "sources": SOURCES}, push["token"])[0], 403)
        self.assertEqual(self.call("DELETE", "/jobs/acme_catalog", token=push["token"])[0], 403)


class TestOverMcp(Own):
    def test_a_customer_server_offers_job_tools_and_the_default_and_admin_servers_do_not_mix_them_up(self):
        from transformer.mcp_server import build_server
        names = lambda server: {t.name for t in asyncio.run(server.list_tools())}
        mine = build_server(self.svc, customer="acme")
        self.assertTrue({"create_job", "delete_job"} <= names(mine))
        self.assertNotIn("customer_name", json.dumps([t.input_schema for t in asyncio.run(mine.list_tools()) if t.name == "create_job"]))  # the customer is the server's, not an argument
        self.assertNotIn("create_job", names(build_server(self.svc)))
        self.assertIn("customer_name", json.dumps([t.input_schema for t in asyncio.run(build_server(self.svc, admin=True).list_tools()) if t.name == "create_job"]))
        asyncio.run(mine.call_tool("create_job", {"name": "viamcp", "schema": "test_retail", "sources": SOURCES}))
        self.assertTrue((self.svc.jobs_dir / "acme--viamcp.json").exists())
        listed = asyncio.run(mine.call_tool("list_jobs", {}))
        self.assertIn("acme--viamcp", json.dumps(listed, default=str))
        self.assertNotIn("upload://", json.dumps(listed, default=str))
        asyncio.run(mine.call_tool("delete_job", {"job": "acme--viamcp"}))
        self.assertFalse((self.svc.jobs_dir / "acme--viamcp.json").exists())


if __name__ == "__main__":
    unittest.main()
