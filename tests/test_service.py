import asyncio
import json
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from tests.fakes import RETAIL_GOOD, FakeLLM, queue, rule_review
from tests.fixtures import make_retail
from tests.test_engine import ROOT, TEST_CONFIG
from transformer.api import Api, make_server, parse_customer_tokens
from transformer.flags import FlagStore
from transformer.jobs import load_job
from transformer.schemas import ConfigError, check_config, safe_name
from transformer.service import Busy, Service, Settings

CONFIG_TOML = 'model = "x/y"\nenrich_enabled = false\noutput_format = "jsonl"\n'


class Base(unittest.TestCase):
    """A service over a temporary config directory with a job for the customer `acme`, and a scripted model."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        t = Path(self._tmp.name)
        self.cfg_dir = t / "config"
        shutil.copytree(TEST_CONFIG, self.cfg_dir)
        (self.cfg_dir / "jobs").mkdir()
        cat, stock = make_retail(t / "feeds")
        self.job = {"job": "acme_catalog", "customer": "acme", "schema": "test_retail", "sources": {"catalog": str(cat), "stock": str(stock)}}
        (self.cfg_dir / "jobs" / "acme_catalog.json").write_text(json.dumps(self.job))
        (t / "config.toml").write_text(CONFIG_TOML)
        self.llm = FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review)
        self.settings = Settings(str(self.cfg_dir), str(t / "config.toml"), str(t / "store"), str(t / "state"), str(t / "out"))
        self.svc = Service(self.settings, lambda cfg: self.llm)
        self.t = t


class TestJobsAndNames(Base):
    def test_a_job_names_feeds_schema_and_customer_and_is_checked(self):
        job = load_job(self.cfg_dir, "acme_catalog")
        self.assertEqual((job.customer, job.schema, list(job.sources)), ("acme", "test_retail", ["catalog", "stock"]))
        self.assertEqual(check_config(self.cfg_dir), [])
        (self.cfg_dir / "jobs" / "bad.json").write_text(json.dumps({"job": "bad", "customer": "nobody", "schema": "nope", "sources": {"a": "x.csv"}}))
        errors = " | ".join(check_config(self.cfg_dir))
        self.assertIn("schema 'nope' has no file", errors)
        self.assertIn("customer 'nobody' has no file", errors)

    def test_names_cannot_point_outside_the_config_directory(self):
        for bad in ("../secrets", "a/b", "..", "x\\y", ""):
            with self.subTest(bad=bad):
                with self.assertRaises(ConfigError):
                    safe_name(bad)
        with self.assertRaises(ConfigError):
            load_job(self.cfg_dir, "../config")


class TestService(Base):
    def test_a_run_is_logged_and_status_shows_the_lock_the_last_run_and_open_flags(self):
        r = self.svc.run_job("acme_catalog")
        self.assertEqual((r["status"], r["version"], r["rows"]), ("locked_new", 1, 600))
        st = self.svc.status("acme_catalog")
        self.assertEqual(st["locked"]["version"], 1)
        self.assertEqual(st["last_run"]["status"], "locked_new")
        again = self.svc.run_job("acme_catalog")
        self.assertEqual((again["status"], again["model_calls"]), ("reused", 0))
        self.assertEqual(self.svc.status("acme_catalog")["last_run"]["status"], "reused")

    def test_a_job_cannot_run_twice_at_once(self):
        self.svc._running.add("acme_catalog")
        with self.assertRaises(Busy):
            self.svc.run_job("acme_catalog")

    def test_rules_can_be_changed_through_the_service_and_a_bad_change_is_rolled_back(self):
        path = self.cfg_dir / "customers" / "acme.json"
        before = path.read_text()
        bad = self.svc.set_customer_rules("acme", {"pins": {"no_such_field": [{"op": "const", "value": 1}]}})
        self.assertTrue(bad["errors"])
        self.assertEqual(path.read_text(), before)  # restored
        ok = self.svc.set_customer_rules("acme", {"hints": {"title": "product_name holds it"}})
        self.assertEqual((ok["changed"], ok["errors"]), (["hints"], []))
        self.assertEqual(json.loads(path.read_text())["hints"], {"title": "product_name holds it"})
        with self.assertRaises(ConfigError):
            self.svc.set_customer_rules("acme", {"customer": "other"})  # identity is not editable this way

    def test_customers_and_jobs_can_be_created_and_are_validated(self):
        self.svc.create_customer("newco", "a test customer")
        self.assertEqual(self.svc.create_job("newco_leads", "newco", "test_leads", {"leads": "x.csv"})["created"], True)
        self.assertEqual(self.svc.create_job("broken", "newco", "no_schema", {"a": "x.csv"})["created"], False)
        self.assertFalse((self.cfg_dir / "jobs" / "broken.json").exists())
        with self.assertRaises(ConfigError):
            self.svc.create_customer("../evil")
        self.assertIn("newco", [c["customer"] for c in self.svc.customers()])


class TestCategoriesAsIds(Base):
    def test_a_customer_chooses_how_a_google_category_is_written_and_the_service_default_is_the_path(self):
        path = self.cfg_dir / "customers" / "acme.json"
        rules = json.loads(path.read_text())
        job = self.svc.job("acme_catalog")
        self.assertEqual(self.svc._category_as_for(job), "path")
        path.write_text(json.dumps({**rules, "category_as": "id"}))
        self.assertEqual(self.svc._category_as_for(job), "id")
        prep = self.svc._begin(job, enforce=False)
        self.svc._end(job)
        self.assertEqual(prep.cfg.category_as, "id")  # the run's settings, which the engine writes the output by
        self.assertNotEqual(self.svc._result_key(job, "sig", "csv"), self._key_with("path", path, rules, job))  # a cached result in the other style is not handed back
        path.write_text(json.dumps({**rules, "category_as": "number"}))
        with self.assertRaises(ConfigError):
            self.svc._category_as_for(job)

    def _key_with(self, style, path, rules, job):
        path.write_text(json.dumps({**rules, "category_as": style}))
        return self.svc._result_key(job, "sig", "csv")

    def test_the_engine_rewrites_only_the_fields_that_hold_a_google_category_and_only_when_asked(self):
        from transformer.config import Config
        from transformer.engine import Engine
        from transformer.store import Store
        from transformer.schemas import build_spec
        google = build_spec(ROOT / "config", "google_merchant_product")
        for style, expected in (("id", {"google_product_category"}), ("path", set())):
            eng = Engine(FakeLLM(), Config(category_as=style), Store(self.t / "store"), self.t / "out")
            self.assertEqual(set(eng._category_ids(google)), expected)
        with self.assertRaises(ValueError):
            Config(category_as="number")


class TestFlagsBelongToAJob(Base):
    def second_job(self, name="acme_second", customer="acme"):
        (self.cfg_dir / "jobs" / f"{name}.json").write_text(json.dumps(dict(self.job, job=name, customer=customer)))

    def test_a_flag_is_filed_for_the_only_job_of_its_layout_and_with_two_jobs_the_caller_has_to_say_which(self):
        self.assertEqual(self.svc.add_flag("acme", "test_retail", "price", "too low")["job"], "acme_catalog")
        self.second_job()
        with self.assertRaises(ValueError) as said:
            self.svc.add_flag("acme", "test_retail", "price", "too low")
        self.assertIn("acme_catalog, acme_second", str(said.exception))
        self.assertEqual(self.svc.add_flag("acme", "test_retail", "price", "too low", job="acme_second")["job"], "acme_second")
        self.second_job("beta_job", customer="beta")
        for bad in ("nope", "beta_job"):  # a job that does not exist, and another customer's
            with self.subTest(job=bad), self.assertRaises(ValueError):
                self.svc.add_flag("acme", "test_retail", "price", "too low", job=bad)
        self.assertEqual([f["job"] for f in self.svc.list_flags("acme", job="acme_second")], ["acme_second"])

    def test_a_flag_is_looked_at_by_the_job_it_was_filed_for_and_not_by_another_job_on_the_same_layout(self):
        self.second_job()
        self.svc.run_job("acme_catalog")
        self.llm = FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review)  # the second job makes a mapping of its own
        self.svc.run_job("acme_second")
        flag = self.svc.add_flag("acme", "test_retail", "price", "too low", job="acme_second")
        self.assertEqual([self.svc.status(j)["open_flags"] for j in ("acme_catalog", "acme_second")], [0, 1])
        other = self.svc.run_job("acme_catalog")
        self.assertEqual((other["status"], other["model_calls"], other["flags_considered"]), ("reused", 0, []))  # not its flag
        own = self.svc.run_job("acme_second")
        self.assertEqual((own["status"], own["flags_considered"]), ("locked_new", [flag["id"]]))
        self.assertEqual(self.svc.run_job("acme_second")["status"], "reused")  # looked at: reuse resumes

    def test_a_flag_without_a_job_counts_for_every_job_of_the_layout(self):
        self.second_job()
        self.svc.run_job("acme_catalog")
        old = self.svc.flags.add("acme", "test_retail", "price", "from before flags had a job", valid_fields={"price"})
        self.assertIsNone(old.job)
        self.assertEqual([self.svc.status(j)["open_flags"] for j in ("acme_catalog", "acme_second")], [1, 1])
        self.assertEqual(self.svc.run_job("acme_catalog")["flags_considered"], [old.id])

    def test_a_flag_database_made_before_flags_had_a_job_is_still_read(self):
        import sqlite3
        from contextlib import closing
        path = self.t / "old.db"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TABLE flags (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, customer TEXT NOT NULL, schema_id TEXT NOT NULL,
                field TEXT NOT NULL, kind TEXT NOT NULL, note TEXT NOT NULL, row_key_field TEXT, row_key_value TEXT, example TEXT,
                reporter TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open', closed_note TEXT, checked_version INTEGER)""")
            db.execute("INSERT INTO flags (created_at, customer, schema_id, field, kind, note, reporter) VALUES ('2026-11-01T00:00:00+00:00','acme','test_retail','price','wrong_value','old','x')")
        store = FlagStore(path)
        self.assertEqual([(f.note, f.job) for f in store.list()], [("old", None)])
        self.assertEqual([f.note for f in store.open_for("acme", "test_retail", "any_job")], ["old"])
        self.assertEqual(store.add("acme", "test_retail", "price", "new", job="j").job, "j")  # and a new one can carry a job


class TestFlags(Base):
    def test_a_flag_on_a_locked_job_forces_one_recheck_with_the_row_evidence_then_reuse_resumes(self):
        self.svc.run_job("acme_catalog")
        flag = self.svc.add_flag("acme", "test_retail", "price", "price looks far too low", "wrong_value", "id", "A-1003", reporter="analyst")
        self.assertEqual((flag["status"], flag["checked_version"]), ("open", None))
        self.llm.payloads.clear()
        r = self.svc.run_job("acme_catalog")
        self.assertEqual(r["status"], "locked_new")  # not reused: somebody reported a problem nobody has looked at
        self.assertEqual(r["flags_considered"], [flag["id"]])
        review = next(p for t, p in self.llm.payloads if t == "review_fields")
        evidence = review["consumer_flags"][0]
        self.assertEqual((evidence["field"], evidence["row_found"], evidence["reported_by"]), ("price", True, "analyst"))
        self.assertIn("catalog", evidence["raw"])  # the raw source values of that row, for the model to compare
        self.assertEqual(evidence["raw"]["catalog"]["sku"], "A-1003")
        self.assertEqual(r["flag_findings"], {flag["id"]: "ok"})  # what the model said about the flagged field comes back with the run
        self.assertEqual(self.svc.list_flags("acme")[0]["checked_version"], r["version"])
        self.assertEqual(self.svc.list_flags("acme")[0]["status"], "open")  # a person or the reporter closes it, not the engine
        self.llm.payloads.clear()
        after = self.svc.run_job("acme_catalog")
        self.assertEqual((after["status"], after["model_calls"]), ("reused", 0))  # the flag has been looked at

    def test_a_row_the_source_does_not_contain_is_reported_as_not_found(self):
        self.svc.run_job("acme_catalog")
        self.svc.add_flag("acme", "test_retail", "price", "wrong", "wrong_value", "id", "Z-9999")
        self.llm.payloads.clear()
        self.svc.run_job("acme_catalog")
        review = next(p for t, p in self.llm.payloads if t == "review_fields")
        self.assertIs(review["consumer_flags"][0]["row_found"], False)

    def test_closed_flags_and_flags_of_other_customers_are_not_shown_to_the_model(self):
        self.svc.run_job("acme_catalog")
        done = self.svc.add_flag("acme", "test_retail", "price", "old problem")
        self.svc.close_flag(done["id"], "resolved", "fixed")
        self.svc.create_customer("other")
        self.svc.add_flag("other", "test_retail", "price", "someone else's problem")
        self.llm.payloads.clear()
        self.assertEqual(self.svc.run_job("acme_catalog")["status"], "reused")

    def test_flags_are_checked_when_they_are_made(self):
        with self.assertRaisesRegex(ValueError, "not a field"):
            self.svc.add_flag("acme", "test_retail", "nope", "x")
        with self.assertRaisesRegex(ConfigError, "unknown customer"):
            self.svc.add_flag("ghost", "test_retail", "price", "x")
        with self.assertRaisesRegex(ValueError, "kind"):
            self.svc.add_flag("acme", "test_retail", "price", "x", kind="bad")
        with self.assertRaisesRegex(ValueError, "needs a note"):
            self.svc.add_flag("acme", "test_retail", "price", "  ")

    def test_flags_export_and_import_keep_their_content_and_the_shipped_examples_import(self):
        a = self.svc.add_flag("acme", "test_retail", "price", "too low", "degraded", "id", "A-1", reporter="x")
        self.svc.close_flag(a["id"], "dismissed", "not a problem")
        path = self.t / "flags.jsonl"
        self.assertEqual(self.svc.flags.export(path), 1)
        other = FlagStore(self.t / "other.db")
        self.assertEqual(other.import_file(path), 1)
        got = other.list()[0]
        self.assertEqual((got.field, got.kind, got.row_key_value, got.status, got.closed_note), ("price", "degraded", "A-1", "dismissed", "not a problem"))
        real = Service(Settings(str(ROOT / "config"), str(self.t / "config.toml"), str(self.t / "s"), str(self.t / "st"), str(self.t / "o")), lambda c: self.llm)
        fields = {s["schema"]: set(real.describe_schema(s["schema"])["fields"]) for s in real.schemas()}
        self.assertEqual(real.flags.import_file(ROOT / "examples" / "flags.example.jsonl", fields), 3)  # the examples are valid against the shipped schemas
        self.assertEqual([f.status for f in real.flags.list()], ["open", "open", "resolved"])


class ApiBase(Base):
    ADMIN, ACME, BETA = "admin-token-0123456789", "acme-token-0123456789", "beta-token-0123456789"

    def setUp(self):
        super().setUp()
        self.svc.create_customer("beta")
        api = self.api = Api(self.svc, self.ADMIN, parse_customer_tokens(f"acme:{self.ACME},beta:{self.BETA}"))
        self.server = make_server(api, "127.0.0.1", 0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def call(self, method, path, body=None, token=None):
        req = urllib.request.Request(self.base + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Authorization": f"Bearer {token}"} if token else {})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.load(e)


class TestAcceptingMovedValues(ApiBase):
    def test_nothing_to_accept_is_said_plainly_and_only_the_owner_can_ask(self):
        self.svc.run_job("acme_catalog")
        code, answer = self.call("POST", "/jobs/acme_catalog/accept", {}, self.ACME)
        self.assertEqual(code, 400)
        self.assertIn("nothing waits for acceptance", json.dumps(answer))
        self.assertEqual(self.call("POST", "/jobs/acme_catalog/accept", {}, self.BETA)[0], 404)
        self.assertEqual(self.call("POST", "/jobs/acme_catalog/accept", {}, None)[0], 401)

    def test_a_run_that_kept_running_on_moved_values_says_so_in_its_answer(self):
        from unittest import mock
        from transformer.engine import Result
        moved = Result("reused", "test_retail", 1, values_moved=["price: median value is 7388.75, was 738.875"], can_accept=True, notes=["Values moved."])
        with mock.patch("transformer.service.Engine.process_batch", return_value=[moved]):
            record = self.svc.run_job("acme_catalog")
        self.assertEqual((record["values_moved"], record["can_accept"]), (["price: median value is 7388.75, was 738.875"], True))
        with mock.patch("transformer.service.Engine.process_batch", return_value=[Result("reused", "test_retail", 1)]):
            self.assertNotIn("values_moved", self.svc.run_job("acme_catalog"))

    def test_what_the_last_recheck_saw_becomes_the_profile_and_the_tool_is_there_for_customers_only(self):
        self.svc.run_job("acme_catalog")
        job = self.svc.job("acme_catalog")
        fp, version = self.svc.store.latest_locked(self.svc._scope(job))
        self.svc.store.note_check(self.svc._scope(job), fp, version, {"price": {"fill": 1.0, "median": 9.0}}, [], 1)
        self.assertEqual(self.call("POST", "/jobs/acme_catalog/accept", {}, self.ACME)[1]["accepted_versions"], [version])
        self.assertEqual(self.svc.store.locked(self.svc._scope(job), fp)[2]["baseline"]["price"]["median"], 9.0)
        from transformer.mcp_server import build_server
        names = lambda **kw: {t.name for t in asyncio.run(build_server(self.svc, **kw).list_tools())}
        self.assertIn("accept_values", names(customer="acme"))
        self.assertNotIn("accept_values", names())


class TestApi(ApiBase):
    def test_nothing_but_health_works_without_a_valid_token(self):
        self.assertEqual(self.call("GET", "/health")[0], 200)
        self.assertEqual(self.call("GET", "/jobs")[0], 401)
        self.assertEqual(self.call("GET", "/jobs", token="wrong-token-0123456789")[0], 401)

    def test_a_customer_token_sees_and_flags_only_its_own_customer(self):
        self.assertEqual([j["job"] for j in self.call("GET", "/jobs", token=self.ACME)[1]["jobs"]], ["acme_catalog"])
        self.assertEqual(self.call("GET", "/jobs", token=self.BETA)[1]["jobs"], [])
        self.assertNotIn("sources", self.call("GET", "/jobs", token=self.ACME)[1]["jobs"][0])  # internal storage locations stay internal
        self.assertIn("sources", self.call("GET", "/jobs", token=self.ADMIN)[1]["jobs"][0])
        self.assertEqual(self.call("GET", "/jobs/acme_catalog/status", token=self.BETA)[0], 404)  # beta cannot even learn it exists
        code, flag = self.call("POST", "/flags", {"schema": "test_retail", "field": "price", "note": "too low", "row_key_field": "id", "row_key_value": "A-1"}, self.ACME)
        self.assertEqual((code, flag["customer"], flag["reporter"]), (201, "acme", "api:acme"))
        self.assertEqual(self.call("POST", "/flags", {"customer": "beta", "schema": "test_retail", "field": "price", "note": "x"}, self.ACME)[0], 404)
        self.assertEqual(len(self.call("GET", "/flags", token=self.ACME)[1]["flags"]), 1)
        self.assertEqual(self.call("GET", "/flags", token=self.BETA)[1]["flags"], [])
        self.assertEqual(self.call("GET", "/flags?customer=acme", token=self.BETA)[0], 404)

    def test_only_the_administrator_can_list_customers_edit_rules_read_reviews_or_close_flags(self):
        for method, path, body in [("GET", "/customers", None), ("PUT", "/customers/acme/rules", {"notes": "x"}),
                                   ("GET", "/jobs/acme_catalog/review", None), ("POST", "/flags/1/close", {"status": "resolved"})]:
            with self.subTest(path=path):
                self.assertEqual(self.call(method, path, body, self.ACME)[0], 403)

    def test_the_administrator_runs_a_job_in_the_background_and_polls_it(self):
        code, started = self.call("POST", "/jobs/acme_catalog/run", {}, self.ADMIN)
        self.assertEqual(code, 202)
        for _ in range(100):
            state = self.call("GET", f"/runs/{started['run_id']}", token=self.ADMIN)[1]
            if state["state"] != "running":
                break
            time.sleep(0.1)
        self.assertEqual((state["state"], state["result"]["status"]), ("done", "locked_new"))
        status = self.call("GET", "/jobs/acme_catalog/status", token=self.ACME)[1]  # the customer sees the outcome of its own job
        self.assertEqual(status["last_run"]["rows"], 600)

    def test_bad_requests_get_clear_errors(self):
        self.assertEqual(self.call("POST", "/flags", {"schema": "test_retail", "field": "nope", "note": "x"}, self.ACME)[0], 400)
        self.assertEqual(self.call("POST", "/flags", {"field": "price"}, self.ACME)[0], 400)  # missing fields
        self.assertEqual(self.call("GET", "/nothing", token=self.ADMIN)[0], 404)
        self.assertEqual(self.call("GET", "/jobs/..%2Fconfig/status", token=self.ADMIN)[0], 400)

    def test_a_customer_sets_the_schedule_of_its_own_job_only(self):
        code, body = self.call("PUT", "/jobs/acme_catalog/schedule", {"schedule": "daily 04:00"}, self.ACME)
        self.assertEqual((code, body["schedule"]), (200, "daily 04:00"))
        self.assertEqual(self.call("GET", "/jobs/acme_catalog/status", token=self.ACME)[1]["schedule"], "daily 04:00")
        self.assertEqual(self.call("PUT", "/jobs/acme_catalog/schedule", {"schedule": "hourly"}, self.BETA)[0], 404)  # not beta's job
        self.assertEqual(self.call("PUT", "/jobs/acme_catalog/schedule", {"schedule": "whenever"}, self.ACME)[0], 400)
        code, body = self.call("PUT", "/jobs/acme_catalog/schedule", {"schedule": "every 6h"}, self.ACME)
        self.assertEqual((code, body["code"], body["limit"]), (403, "not_in_plan", "schedule"))
        self.assertEqual(self.call("GET", "/jobs/acme_catalog/status", token=self.ACME)[1]["schedule"], "daily 04:00")  # unchanged
        self.assertEqual(self.call("PUT", "/jobs/acme_catalog/schedule", {"schedule": "every 6h"}, self.ADMIN)[0], 200)  # administrator may
        self.call("PUT", "/jobs/acme_catalog/schedule", {"schedule": "daily 04:00"}, self.ACME)
        self.assertEqual(self.call("PUT", "/jobs/acme_catalog/schedule", {}, self.ACME)[0], 400)
        code, body = self.call("PUT", "/jobs/acme_catalog/schedule", {"schedule": None}, self.ACME)
        self.assertEqual((code, bool(body["warnings"])), (200, True))

    def test_the_server_refuses_weak_or_missing_tokens(self):
        with self.assertRaises(ValueError):
            Api(self.svc, "short")
        with self.assertRaises(ValueError):
            parse_customer_tokens("acme:short")


class TestMcp(Base):
    def setUp(self):
        super().setUp()
        try:
            from transformer.mcp_server import build_server
        except ImportError:
            self.skipTest("mcp is not installed")
        self.build = build_server

    def names(self, server):
        return {t.name for t in asyncio.run(server.list_tools())}

    def test_consumers_get_read_and_flag_tools_and_only_an_administrator_gets_the_rest(self):
        consumer = self.names(self.build(self.svc))
        self.assertEqual(consumer, {"list_jobs", "job_status", "list_schemas", "describe_schema", "flag_issue", "list_flags", "usage"})
        admin = self.names(self.build(self.svc, admin=True))
        self.assertTrue({"run_job", "get_review", "set_customer_rules", "create_job", "close_flag"} <= admin)

    def test_tools_work_and_a_scoped_server_cannot_reach_another_customer(self):
        server = self.build(self.svc, admin=True)
        run = asyncio.run(server.call_tool("run_job", {"job": "acme_catalog"}))
        self.assertIn("locked_new", str(run))
        flagged = asyncio.run(server.call_tool("flag_issue", {"customer_name": "acme", "schema": "test_retail", "field": "price", "note": "low",
                                                              "row_key_field": "id", "row_key_value": "A-1"}))
        self.assertIn("open", str(flagged))
        self.assertEqual(len(self.svc.list_flags("acme")), 1)
        self.svc.create_customer("beta")
        scoped = self.build(self.svc, admin=True, customer="beta")
        with self.assertRaises(Exception):
            asyncio.run(scoped.call_tool("job_status", {"job": "acme_catalog"}))
        with self.assertRaises(Exception):
            asyncio.run(scoped.call_tool("flag_issue", {"customer_name": "acme", "schema": "test_retail", "field": "price", "note": "x"}))


if __name__ == "__main__":
    unittest.main()
