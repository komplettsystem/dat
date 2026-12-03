import asyncio
import io
import json
import unittest
from pathlib import Path

from tests.test_customer_jobs import SOURCES, Own
from tests.test_plans import PlanTools
from tests.test_service import ApiBase
from transformer.plans import PlanLimit
from transformer.schemas import ConfigError, check_own_schema


def retail_like(name="acme_retail"):
    """A schema of the customer's own that has the shape of the test retail schema, so the scripted model's mapping fits it."""
    shipped = json.loads((Path(__file__).parent / "config" / "schemas" / "test_retail.json").read_text())
    return {"schema": name, "kind": "catalog", "description": "my own retail feed", "fields": shipped["fields"]}


SMALL = {"schema": "small", "kind": "leads", "description": "two fields", "fields": {"email": {"type": "string", "required": True, "personal": True},
                                                                                         "status": {"type": "enum", "values": ["new", "won"]}}}


class OwnSchemas(Own):
    """acme and so carry the operator's rules for the retail schema; cora and dan are plain customers, as every self-service customer is."""

    def setUp(self):
        super().setUp()
        self.svc.create_customer("cora")
        self.svc.create_customer("dan")


class TestWhatIsAccepted(OwnSchemas):
    def test_a_customer_brings_a_schema_that_only_it_sees_and_a_job_uses_it(self):
        saved = self.svc.put_customer_schema("acme", retail_like())
        self.assertEqual((saved["saved"], saved["schema"], saved["replaced"]), (True, "acme_retail", False))
        self.assertTrue((self.svc.schemas_dir / "acme" / "acme_retail.json").exists())
        self.assertFalse((self.cfg_dir / "schemas" / "acme_retail.json").exists())  # not in config/, so not in git
        mine = {s["schema"]: s for s in self.svc.schemas("acme")}
        self.assertEqual((mine["acme_retail"]["family"], mine["acme_retail"]["yours"]), ("own", True))
        self.assertNotIn("acme_retail", [s["schema"] for s in self.svc.schemas("so")])
        self.assertNotIn("acme_retail", [s["schema"] for s in self.svc.schemas()])
        self.assertIn("price", self.svc.describe_schema("acme_retail", "acme")["fields"])
        with self.assertRaises(ConfigError):
            self.svc.describe_schema("acme_retail", "so")  # another customer has no such schema
        self.svc.create_customer_job("acme", "own", "acme_retail", SOURCES)
        self.upload_feeds()
        r = self.svc.run_job("acme--own", enforce=True)
        self.assertEqual((r["status"], r["rows"], r["schema"]), ("locked_new", 600, "acme_retail"))

    def test_a_job_of_another_customer_cannot_use_it_and_two_customers_may_use_the_same_name(self):
        self.svc.put_customer_schema("cora", SMALL)
        with self.assertRaises(ConfigError):
            self.svc.create_customer_job("dan", "x", "small", {"a": "a.csv"})
        self.svc.put_customer_schema("dan", {**SMALL, "description": "dan's own meaning of small"})
        self.assertEqual(self.svc.describe_schema("small", "dan")["description"], "dan's own meaning of small")
        self.assertEqual(self.svc.describe_schema("small", "cora")["description"], "two fields")

    def test_replacing_a_schema_changes_its_fingerprint_so_a_locked_mapping_is_not_reused(self):
        self.svc.put_customer_schema("cora", SMALL)
        before = self.svc.spec("small", "cora").config_hash
        again = self.svc.put_customer_schema("cora", {**SMALL, "fields": {**SMALL["fields"], "note": {"type": "string"}}})
        self.assertTrue(again["replaced"])
        self.assertNotEqual(self.svc.spec("small", "cora").config_hash, before)

    def test_what_is_wrong_is_refused_in_plain_words_and_leaves_nothing_behind(self):
        shipped = "test_retail"
        bad = {
            "a pattern": {**SMALL, "fields": {"email": {"type": "string", "pattern": "^(a+)+$"}}},
            "a shipped name": {**SMALL, "schema": shipped},
            "an unknown key": {**SMALL, "family": "google"},
            "a bad kind": {**SMALL, "kind": "toys"},
            "no fields": {**SMALL, "fields": {}},
            "a bad type": {**SMALL, "fields": {"a": {"type": "blob"}}},
            "an enum without values": {**SMALL, "fields": {"a": {"type": "enum"}}},
            "a field name that is a path": {**SMALL, "fields": {"../a": {"type": "string"}}},
            "a field that is not an object": {**SMALL, "fields": {"a": "string"}},
            "too many fields": {**SMALL, "fields": {f"f{i}": {"type": "string"} for i in range(201)}},
            "too many values": {**SMALL, "fields": {"a": {"type": "enum", "values": [str(i) for i in range(201)]}}},
            "a value that is not text": {**SMALL, "fields": {"a": {"type": "enum", "values": [1, 2]}}},
            "a vocabulary that does not exist": {**SMALL, "fields": {"a": {"type": "enum", "vocabulary": "nope"}}},
            "a bad max_length": {**SMALL, "fields": {"a": {"type": "string", "max_length": 0}}},
            "a flag that is not true or false": {**SMALL, "fields": {"a": {"type": "string", "personal": "yes"}}},
            "a name that is a path": {**SMALL, "schema": "../x"},
            "a long description": {**SMALL, "description": "x" * 501},
            "not an object": ["a"],
        }
        for what, doc in bad.items():
            with self.subTest(what=what), self.assertRaises(ConfigError) as e:
                self.svc.put_customer_schema("cora", doc)
            self.assertNotIn(str(self.t), str(e.exception))  # no path of ours in the answer
        with self.assertRaises(ConfigError):
            self.svc.put_customer_schema("cora", {**SMALL, "fields": {f"f{i}": {"type": "string", "description": "d" * 500} for i in range(200)}})  # each part is allowed; together they are over 100 KB
        self.assertFalse(self.svc.schemas_dir.exists() and list(self.svc.schemas_dir.rglob("*.json")))

    def test_a_shipped_list_of_allowed_values_can_be_named_and_the_pattern_message_says_what_to_use_instead(self):
        doc = {**SMALL, "fields": {"currency": {"type": "enum", "vocabulary": "test_currency"}}}
        self.assertEqual(check_own_schema(self.cfg_dir, doc)["family"], "own")
        with self.assertRaises(ConfigError) as e:
            check_own_schema(self.cfg_dir, {**SMALL, "fields": {"a": {"type": "string", "pattern": "x"}}})
        self.assertIn("enum", str(e.exception))

    def test_the_customers_own_rules_must_fit_the_schema_or_nothing_is_saved(self):
        with self.assertRaises(ConfigError):  # acme pins a `currency` field, which SMALL does not have
            self.svc.put_customer_schema("acme", SMALL)
        self.assertFalse((self.svc.schemas_dir / "acme" / "small.json").exists())
        self.svc.put_customer_schema("dan", SMALL)
        before = (self.svc.schemas_dir / "dan" / "small.json").read_text()
        self.svc.set_customer_rules("dan", {"pins": {"status": [{"op": "const", "value": "new"}]}})
        self.svc.put_customer_schema("dan", {**SMALL, "description": "changed"})
        self.assertNotEqual((self.svc.schemas_dir / "dan" / "small.json").read_text(), before)
        with self.assertRaises(ConfigError):
            self.svc.put_customer_schema("dan", {**SMALL, "fields": {"email": {"type": "string"}}})  # drops the pinned field
        self.assertIn("changed", (self.svc.schemas_dir / "dan" / "small.json").read_text())  # the earlier version is back


EXAMPLE = b"Lead ID,Email,Created,Status\n1,a@example.com,2026-12-01 10:00:00,new\n2,b@example.com,2026-12-02 11:30:00,won\n"


class TestDraftFromExample(OwnSchemas):
    def upload(self, customer, name, data=EXAMPLE):
        self.svc.save_upload(customer, name, io.BytesIO(data), len(data))

    def test_an_uploaded_example_gives_a_draft_that_saves_nothing_until_the_customer_saves_it(self):
        self.upload("cora", "example.csv")
        out = self.svc.draft_customer_schema("cora", "example.csv", "my_leads", "leads")
        self.assertEqual([(c["from"], c["field"], c["type"]) for c in out["columns"]],
                         [("Lead ID", "Lead_ID", "integer"), ("Email", "Email", "string"), ("Created", "Created", "datetime"), ("Status", "Status", "string")])
        self.assertTrue(next(c for c in out["columns"] if c["from"] == "Email")["personal"])
        self.assertFalse((self.svc.schemas_dir / "cora").exists())  # a draft is not saved
        self.assertEqual(self.svc.put_customer_schema("cora", out["schema"])["fields"], 4)  # and the draft is what the service accepts
        self.assertEqual(self.svc.describe_schema("my_leads", "cora")["fields"]["Created"]["type"], "datetime")

    def test_what_is_wrong_is_said_without_a_path_of_ours(self):
        with self.assertRaises(FileNotFoundError):
            self.svc.draft_customer_schema("cora", "nothing.csv", "x", "leads")
        for bad in ("../x.csv", "a/b.csv", "notes.docx", ""):
            with self.subTest(upload=bad), self.assertRaises((ConfigError, ValueError)):
                self.svc.draft_customer_schema("cora", bad, "x", "leads")
        self.upload("cora", "broken.json", b'{"not": "a list"}')
        with self.assertRaises(ConfigError) as e:
            self.svc.draft_customer_schema("cora", "broken.json", "x", "leads")
        self.assertNotIn(str(self.t), str(e.exception))
        self.assertIn("broken.json", str(e.exception))
        self.upload("cora", "ok.csv")
        for name, kind in (("test_retail", "leads"), ("x", "toys"), ("../x", "leads")):  # a shipped name, a bad kind, a bad name
            with self.subTest(name=name), self.assertRaises(ConfigError):
                self.svc.draft_customer_schema("cora", "ok.csv", name, kind)
        self.upload("cora", "wide.csv", ("a," * 201 + "b\n").encode())
        with self.assertRaises(ConfigError):
            self.svc.draft_customer_schema("cora", "wide.csv", "x", "leads")

    def test_a_customer_drafts_only_from_its_own_uploads(self):
        self.upload("cora", "example.csv")
        with self.assertRaises(FileNotFoundError):
            self.svc.draft_customer_schema("dan", "example.csv", "x", "leads")


class TestHowManyAndDeleting(OwnSchemas, PlanTools):
    def test_the_plan_limits_the_schemas_a_customer_brought_but_replacing_one_is_always_allowed(self):
        self.use_plans(max_own_schemas=1)
        self.svc.put_customer_schema("dan", SMALL)
        self.svc.put_customer_schema("dan", {**SMALL, "description": "replaced"})
        with self.assertRaises(PlanLimit) as e:
            self.svc.put_customer_schema("dan", {**SMALL, "schema": "second"})
        self.assertEqual((e.exception.limit, e.exception.code), ("own_schemas", "not_in_plan"))
        self.svc.put_customer_schema("acme", retail_like())  # acme's own place is its own
        self.svc.delete_customer_schema("dan", "small")
        self.svc.put_customer_schema("dan", {**SMALL, "schema": "second"})

    def test_a_schema_cannot_be_deleted_while_a_job_uses_it_and_only_its_owner_deletes_it(self):
        self.svc.put_customer_schema("acme", retail_like())
        self.svc.create_customer_job("acme", "own", "acme_retail", SOURCES)
        with self.assertRaises(ConfigError) as e:
            self.svc.delete_customer_schema("acme", "acme_retail")
        self.assertIn("acme--own", str(e.exception))
        with self.assertRaises(KeyError):
            self.svc.delete_customer_schema("so", "acme_retail")
        self.svc.delete_customer_job("acme", "acme--own")
        self.assertEqual(self.svc.delete_customer_schema("acme", "acme_retail"), {"deleted": "acme_retail"})
        self.assertEqual([s for s in self.svc.schemas("acme") if s.get("yours")], [])

    def test_a_flag_can_name_a_schema_of_the_customers_own(self):
        self.svc.put_customer_schema("acme", retail_like())
        flag = self.svc.add_flag("acme", "acme_retail", "price", "looks too low")
        self.assertEqual((flag["customer"], flag["status"]), ("acme", "open"))
        self.assertEqual([f["id"] for f in self.svc.list_flags("acme", "acme_retail")], [flag["id"]])
        with self.assertRaises(ConfigError):
            self.svc.add_flag("so", "acme_retail", "price", "x")


class TestOverHttp(ApiBase):
    def test_a_customer_adds_reads_and_deletes_a_schema_and_nobody_else_sees_it(self):
        code, saved = self.call("PUT", "/schemas/small", {k: v for k, v in SMALL.items() if k != "schema"}, self.BETA)
        self.assertEqual((code, saved["schema"], saved["saved"]), (200, "small", True))
        self.assertIn("small", [s["schema"] for s in self.call("GET", "/schemas", token=self.BETA)[1]["schemas"]])
        self.assertNotIn("small", [s["schema"] for s in self.call("GET", "/schemas", token=self.ACME)[1]["schemas"]])
        self.assertEqual(self.call("GET", "/schemas/small", token=self.BETA)[1]["fields"]["status"]["values"], ["new", "won"])
        code, answer = self.call("GET", "/schemas/small", token=self.ACME)
        self.assertEqual(code, 400)
        self.assertNotIn(str(self.t), json.dumps(answer))
        self.assertEqual(self.call("DELETE", "/schemas/small", token=self.ACME)[0], 404)
        code, job = self.call("POST", "/jobs", {"job": "j", "schema": "small", "sources": {"a": "a.csv"}}, self.BETA)
        self.assertEqual((code, job["schema"]), (201, "small"))
        self.assertEqual(self.call("DELETE", "/schemas/small", token=self.BETA)[0], 400)  # a job uses it
        self.call("DELETE", "/jobs/beta--j", token=self.BETA)
        self.assertEqual(self.call("DELETE", "/schemas/small", token=self.BETA), (200, {"deleted": "small"}))

    def test_what_a_customer_cannot_send_is_refused_and_the_administrator_and_scripts_cannot_use_these_calls(self):
        self.assertEqual(self.call("PUT", "/schemas/small", {**SMALL, "fields": {"a": {"type": "string", "pattern": "x"}}}, self.BETA)[0], 400)
        self.assertEqual(self.call("PUT", "/schemas/other", SMALL, self.BETA)[0], 400)  # the name in the body differs from the address
        self.assertEqual(self.call("PUT", "/schemas/small", SMALL, self.ADMIN)[0], 400)  # the operator edits config/schemas
        code, push = self.call("POST", "/tokens", {"scope": "push", "label": "s"}, self.BETA)
        self.assertEqual(self.call("PUT", "/schemas/small", SMALL, push["token"])[0], 403)
        self.assertEqual(self.call("DELETE", "/schemas/small", token=push["token"])[0], 403)
        self.assertEqual(self.call("GET", "/schemas/nope", token=self.BETA)[0], 400)
        self.assertNotIn(str(self.t), json.dumps(self.call("GET", "/schemas/nope", token=self.BETA)[1]))


class TestDraftOverHttp(ApiBase):
    def put(self, token, name="example.csv", data=EXAMPLE):
        import urllib.request
        req = urllib.request.Request(f"{self.base}/uploads/{name}", method="PUT", data=data, headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req) as r:
            return r.status

    def test_a_customer_drafts_from_an_upload_and_the_others_cannot(self):
        self.assertEqual(self.put(self.BETA), 201)
        code, out = self.call("POST", "/schemas/draft", {"upload": "example.csv", "schema": "my_leads", "kind": "leads"}, self.BETA)
        self.assertEqual((code, [c["from"] for c in out["columns"]], out["rows_read"]), (200, ["Lead ID", "Email", "Created", "Status"], 2))
        self.assertNotIn("my_leads", [s["schema"] for s in self.call("GET", "/schemas", token=self.BETA)[1]["schemas"]])  # nothing was saved
        self.assertEqual(self.call("PUT", "/schemas/my_leads", out["schema"], self.BETA)[0], 200)
        self.assertEqual(self.call("POST", "/schemas/draft", {"upload": "example.csv", "schema": "x"}, self.ACME)[0], 404)  # acme has no such upload

    def test_a_draft_needs_a_customer_token_and_the_fields_it_names(self):
        self.put(self.BETA)
        self.assertEqual(self.call("POST", "/schemas/draft", {"upload": "example.csv", "schema": "x"}, self.ADMIN)[0], 400)
        code, push = self.call("POST", "/tokens", {"scope": "push", "label": "s"}, self.BETA)
        self.assertEqual(self.call("POST", "/schemas/draft", {"upload": "example.csv", "schema": "x"}, push["token"])[0], 403)
        self.assertEqual(self.call("POST", "/schemas/draft", {"schema": "x"}, self.BETA)[0], 400)
        self.assertEqual(self.call("POST", "/schemas/draft", {"upload": "example.csv"}, self.BETA)[0], 400)
        self.assertEqual(self.call("POST", "/schemas/draft", {"upload": "../example.csv", "schema": "x"}, self.BETA)[0], 400)


class TestOverMcp(OwnSchemas):
    def test_a_customer_server_adds_and_deletes_a_schema_and_lists_it(self):
        from transformer.mcp_server import build_server
        server = build_server(self.svc, customer="dan")
        names = {t.name for t in asyncio.run(server.list_tools())}
        self.assertTrue({"put_schema", "delete_schema"} <= names)
        self.assertNotIn("put_schema", {t.name for t in asyncio.run(build_server(self.svc).list_tools())})
        self.assertIn("draft_schema_from_example", names)
        self.assertNotIn("draft_schema_from_example", {t.name for t in asyncio.run(build_server(self.svc, admin=True).list_tools())})
        self.svc.save_upload("dan", "example.csv", io.BytesIO(EXAMPLE), len(EXAMPLE))
        drafted = asyncio.run(server.call_tool("draft_schema_from_example", {"upload": "example.csv", "schema": "from_file", "kind": "leads"}))
        self.assertIn("Lead_ID", json.dumps(drafted, default=str))
        self.assertFalse((self.svc.schemas_dir / "dan" / "from_file.json").exists())
        asyncio.run(server.call_tool("put_schema", {"schema": SMALL}))
        self.assertIn("small", json.dumps(asyncio.run(server.call_tool("list_schemas", {})), default=str))
        self.assertNotIn("small", json.dumps(asyncio.run(build_server(self.svc, customer="acme").call_tool("list_schemas", {})), default=str))
        asyncio.run(server.call_tool("delete_schema", {"schema": "small"}))
        self.assertFalse((self.svc.schemas_dir / "dan" / "small.json").exists())


if __name__ == "__main__":
    unittest.main()
