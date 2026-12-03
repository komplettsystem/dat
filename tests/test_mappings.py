import asyncio
import json
import subprocess
import sys
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from tests.fakes import RETAIL_GOOD
from tests.test_service import ApiBase, Base
from transformer import mappings

ROOT = Path(__file__).resolve().parent.parent

MAPPING = {"vertical": "retail", "sources": ["catalog", "stock"], "merge": {"primary": "catalog", "key": {"catalog": "sku", "stock": "sku"}},
           "fields": RETAIL_GOOD}


class TestExplain(unittest.TestCase):
    def test_every_field_is_told_from_its_start_to_its_last_step(self):
        text = mappings.explain(MAPPING, {"score": 0.973}, ["id", "title", "price", "currency", "availability", "link", "color", "stock_quantity", "brand"])
        self.assertIn("Files used: catalog, stock.", text)
        self.assertIn('matched on "sku" of catalog, "sku" of stock; catalog sets the rows', text)
        self.assertIn('  price: from the column "price_eur" of catalog; read as a number, comma as the decimal mark', text)
        self.assertIn('  currency: from the fixed value "EUR"', text)
        self.assertIn('  availability: from the column "in_stock" of catalog; spelling made to match the list "test_availability"', text)
        self.assertIn("stay empty: brand.", text)  # a field the mapping does not fill is said, not hidden
        self.assertIn("quality score when it was signed off: 0.97", text)

    def test_a_translation_table_is_shortened_and_an_unknown_step_is_still_named(self):
        ops = [{"op": "col", "source": "catalog", "name": "c"}, {"op": "map", "values": {str(i): str(i * 2) for i in range(9)}}, {"op": "future_op"}]
        line = mappings.field_line(ops)
        self.assertIn('"0" to "0"', line)
        self.assertIn("and 3 more", line)
        self.assertNotIn('"8" to', line)
        self.assertTrue(line.endswith("; future_op"))
        self.assertEqual(mappings.field_line([]), "nothing")

    def test_every_operation_the_runner_knows_has_a_sentence(self):
        from transformer.transform import OPS_DOC
        for op in OPS_DOC:
            self.assertNotEqual(mappings._step({"op": op, "source": "s", "name": "n", "sources": [], "values": {}, "terms": {}}), op, op)

    def test_the_diff_names_added_removed_and_changed_parts_and_is_empty_for_equal_mappings(self):
        new = {**MAPPING, "fields": {**RETAIL_GOOD, "price": [{"op": "col", "source": "catalog", "name": "price_gross"}], "brand": [{"op": "const", "value": "X"}]}}
        del new["fields"]["color"]
        changes = mappings.diff(MAPPING, new)
        self.assertEqual(len(changes), 3, changes)
        self.assertIn('changed price: was from the column "price_eur" of catalog; read as a number, comma as the decimal mark; now from the column "price_gross" of catalog', changes)
        self.assertIn('added brand: from the fixed value "X"', changes)
        self.assertTrue(any(c.startswith("removed color: it was from the column") for c in changes))
        self.assertEqual(mappings.diff(MAPPING, MAPPING), [])
        self.assertIn("changed join", mappings.diff(MAPPING, {**MAPPING, "merge": {"primary": "stock", "key": {"catalog": "sku", "stock": "sku"}}})[0])



class Locked(Base):
    """A job that has run once, so version 1 of its mapping is locked; `make_v2` saves and locks a changed version 2."""

    def setUp(self):
        super().setUp()
        self.assertEqual(self.svc.run_job("acme_catalog")["status"], "locked_new")
        self.scope = self.svc._scope(self.svc.job("acme_catalog"))  # customer/job/schema
        self.fp = self.svc.store.latest_locked(self.scope)[0]

    def make_v2(self):
        mapping, meta = self.svc.store.load(self.scope, self.fp, 1)
        mapping = {**mapping, "fields": {**mapping["fields"], "price": [{"op": "col", "source": "catalog", "name": "price_gross"}]}}
        n = self.svc.store.save(self.scope, self.fp, mapping, {**meta, "parent": 1})
        self.svc.store.lock(self.scope, self.fp, n)
        return n


class TestService(Locked):
    def test_a_job_that_has_not_run_has_no_mapping_to_show(self):
        self.svc.create_customer("beta")
        (self.cfg_dir / "jobs" / "beta_catalog.json").write_text(json.dumps({**self.job, "job": "beta_catalog", "customer": "beta"}))
        with self.assertRaises(FileNotFoundError) as caught:
            self.svc.mapping_view("beta_catalog")
        self.assertIn("run it once", str(caught.exception))
        self.assertNotIn(str(self.t), str(caught.exception))  # no server path

    def test_the_view_tells_the_fields_the_versions_and_what_stays_empty(self):
        view = self.svc.mapping_view("acme_catalog")
        self.assertEqual((view["version"], view["locked_version"], view["versions"]), (1, 1, [1]))
        self.assertIn('  price: from the column "price_eur" of catalog', view["text"])
        self.assertIn("Files used: catalog, stock.", view["text"])
        self.assertIn("quality score", view["text"])
        spec_fields = list(self.svc.spec("test_retail", "acme").fields)
        unfilled = [f for f in spec_fields if f not in RETAIL_GOOD]
        self.assertTrue(unfilled)
        self.assertIn("stay empty: " + ", ".join(unfilled), view["text"])

    def test_a_version_must_be_a_number_that_exists(self):
        for bad in ("x", "2", 0, "1.5"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.svc.mapping_view("acme_catalog", bad)
        with self.assertRaises(ValueError) as caught:
            self.svc.mapping_view("acme_catalog", 7)
        self.assertIn("the versions are [1]", str(caught.exception))
        self.assertEqual(self.svc.mapping_view("acme_catalog", "1")["version"], 1)

    def test_the_diff_compares_two_versions_and_the_rollback_puts_the_older_one_back(self):
        self.assertEqual(self.svc.mapping_diff("acme_catalog", 1, 1), {"job": "acme_catalog", "from": 1, "to": 1, "locked_version": 1, "changes": [], "same": True})
        self.make_v2()
        diff = self.svc.mapping_diff("acme_catalog", 1, 2)
        self.assertEqual((diff["same"], diff["locked_version"]), (False, 2))
        self.assertEqual(len(diff["changes"]), 1)
        self.assertIn('changed price: was from the column "price_eur"', diff["changes"][0])
        self.assertIn("now from the column \"price_gross\"", diff["changes"][0])
        self.assertEqual(self.svc.mapping_view("acme_catalog", 1)["versions"], [1, 2])
        self.assertEqual(self.svc.rollback_mapping("acme_catalog", 1), {"job": "acme_catalog", "locked_version": 1, "was": 2})
        self.assertEqual(self.svc.store.latest_locked(self.scope), (self.fp, 1))
        self.assertEqual(self.svc.mapping_view("acme_catalog")["version"], 1)  # the one in use is version 1 again
        with self.assertRaises(ValueError):
            self.svc.rollback_mapping("acme_catalog", 9)
        self.assertEqual(self.svc.store.latest_locked(self.scope), (self.fp, 1))  # a refused rollback changes nothing


class TestApi(ApiBase):
    def setUp(self):
        super().setUp()
        self.svc.run_job("acme_catalog")

    def test_a_customer_reads_its_own_mapping_and_nobody_elses_and_only_the_operator_rolls_back(self):
        code, body = self.call("GET", "/jobs/acme_catalog/mapping", token=self.ACME)
        self.assertEqual(code, 200)
        self.assertIn('price: from the column "price_eur"', body["text"])
        self.assertNotIn(str(self.t), json.dumps(body))
        self.assertEqual(self.call("GET", "/jobs/acme_catalog/mapping", token=self.BETA)[0], 404)  # beta cannot tell the job exists
        self.assertEqual(self.call("GET", "/jobs/acme_catalog/mapping")[0], 401)
        self.assertEqual(self.call("GET", "/jobs/acme_catalog/mapping/diff?from=1&to=1", token=self.ACME)[1]["same"], True)
        self.assertEqual(self.call("GET", "/jobs/acme_catalog/mapping/diff?from=1&to=1", token=self.BETA)[0], 404)  # nor can it read the diff
        self.assertEqual(self.call("GET", "/jobs/acme_catalog/mapping/diff?from=1&to=1")[0], 401)
        self.assertEqual(self.call("POST", "/jobs/acme_catalog/mapping/rollback", {"version": 1}, self.ACME)[0], 403)
        self.assertEqual(self.call("POST", "/jobs/acme_catalog/mapping/rollback", {"version": 1}, self.ADMIN), (200, {"job": "acme_catalog", "locked_version": 1, "was": 1}))
        self.assertEqual(self.call("POST", "/jobs/acme_catalog/mapping/rollback", {}, self.ADMIN)[0], 400)
        self.assertEqual(self.call("POST", "/jobs/acme_catalog/mapping/rollback", {"version": 5}, self.ADMIN)[0], 400)

    def test_a_bad_version_is_a_400_and_a_job_without_a_mapping_a_404_with_a_plain_message(self):
        self.assertEqual(self.call("GET", "/jobs/acme_catalog/mapping?version=abc", token=self.ACME)[0], 400)
        self.assertEqual(self.call("GET", "/jobs/acme_catalog/mapping/diff?from=1", token=self.ACME)[0], 400)
        self.svc.create_customer("gamma")
        (self.cfg_dir / "jobs" / "gamma_catalog.json").write_text(json.dumps({**self.job, "job": "gamma_catalog", "customer": "gamma"}))
        code, body = self.call("GET", "/jobs/gamma_catalog/mapping", token=self.ADMIN)
        self.assertEqual(code, 404)
        self.assertIn("run it once", body["error"])

    def test_a_script_token_cannot_read_a_mapping(self):
        push = self.svc.create_token("acme", "push", "script")["token"]
        self.assertEqual(self.call("GET", "/jobs/acme_catalog/mapping", token=push)[0], 403)


class TestMcpTools(Base):
    def setUp(self):
        super().setUp()
        try:
            from transformer.mcp_server import build_server
        except ImportError:
            self.skipTest("mcp is not installed")
        self.build = build_server
        self.svc.run_job("acme_catalog")

    def names(self, server):
        return {t.name for t in asyncio.run(server.list_tools())}

    def test_the_tools_go_to_a_named_customer_and_the_operator_and_only_the_operator_can_roll_back(self):
        self.assertFalse({"describe_mapping", "mapping_changes", "rollback_mapping"} & self.names(self.build(self.svc)))  # the unscoped default shows no mappings
        mine = self.names(self.build(self.svc, customer="acme"))
        self.assertTrue({"describe_mapping", "mapping_changes"} <= mine)
        self.assertNotIn("rollback_mapping", mine)
        self.assertIn("rollback_mapping", self.names(self.build(self.svc, admin=True)))

    def test_a_scoped_server_reads_its_own_mapping_only(self):
        mine = self.build(self.svc, customer="acme")
        self.assertIn("price_eur", str(asyncio.run(mine.call_tool("describe_mapping", {"job": "acme_catalog"}))))
        self.svc.create_customer("beta")
        other = self.build(self.svc, customer="beta")
        with self.assertRaises(Exception):
            asyncio.run(other.call_tool("describe_mapping", {"job": "acme_catalog"}))


class TestCommandLine(Locked):
    def run_cli(self, *args, ok=True):
        s = self.settings
        out = subprocess.run([sys.executable, "-I", "-m", "transformer", *args, "--config", s.config_path, "--config-dir", s.config_dir, "--store", s.store_dir,
                              "--state", s.state_dir, "--out", s.out_dir], cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode == 0, ok, out.stderr)
        return out.stdout + out.stderr

    def test_show_diff_and_rollback_from_the_command_line(self):
        self.assertIn('price: from the column "price_eur"', self.run_cli("mapping", "show", "acme_catalog"))
        self.make_v2()
        self.assertIn("changed price", self.run_cli("mapping", "diff", "acme_catalog", "1", "2"))
        self.assertIn("read the same", self.run_cli("mapping", "diff", "acme_catalog", "1", "1"))
        self.assertIn("Version 1 is in use again (it was 2)", self.run_cli("mapping", "rollback", "acme_catalog", "1"))
        self.assertIn("there is no version 9", self.run_cli("mapping", "rollback", "acme_catalog", "9", ok=False))
        self.assertIn("two versions", self.run_cli("mapping", "diff", "acme_catalog", "1", ok=False))


if __name__ == "__main__":
    unittest.main()
