import json
import sqlite3
import unittest

from tests.test_service import ApiBase, Base
from transformer.schemas import ConfigError
from transformer.tokens import MAX_ACTIVE, TokenStore


class TestStore(unittest.TestCase):
    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = TokenStore(f"{self._tmp.name}/t.db")
        self.path = f"{self._tmp.name}/t.db"

    def test_the_token_is_shown_once_and_only_its_hash_is_kept(self):
        made = self.store.create("acme", "push", "sales  sheet\nscript")
        self.assertTrue(made["token"].startswith("rw_") and len(made["token"]) > 40)
        self.assertEqual(made["label"], "sales sheet script")
        import contextlib
        with contextlib.closing(sqlite3.connect(self.path)) as db:
            dump = " ".join(str(c) for row in db.execute("SELECT * FROM tokens") for c in row)
        self.assertNotIn(made["token"], dump)
        self.assertNotIn("token", self.store.list("acme")[0])
        self.assertEqual(self.store.lookup(made["token"]), {"id": made["id"], "customer": "acme", "scope": "push"})

    def test_a_revoked_or_unknown_token_finds_nobody_and_use_is_recorded(self):
        made = self.store.create("acme")
        self.assertIsNone(self.store.list("acme")[0]["last_used_at"])
        self.assertIsNotNone(self.store.lookup(made["token"]))
        self.assertIsNotNone(self.store.list("acme")[0]["last_used_at"])
        for bad in ("", "rw_", "rw_nope", made["token"][3:], made["token"] + "x"):
            self.assertIsNone(self.store.lookup(bad), bad)
        self.store.revoke(made["id"])
        self.assertIsNone(self.store.lookup(made["token"]))
        self.assertIsNotNone(self.store.list("acme")[0]["revoked_at"])

    def test_a_customer_revokes_only_its_own_and_the_number_of_live_tokens_is_capped(self):
        a, b = self.store.create("acme"), self.store.create("beta")
        with self.assertRaises(KeyError):
            self.store.revoke(a["id"], "beta")
        with self.assertRaises(KeyError):
            self.store.revoke(999)
        self.assertIsNotNone(self.store.lookup(a["token"]))
        with self.assertRaises(ValueError):
            self.store.create("acme", "admin")
        for _ in range(MAX_ACTIVE - 1):
            self.store.create("acme")
        with self.assertRaises(ValueError):
            self.store.create("acme")
        self.store.revoke(a["id"])
        self.store.create("acme")  # a revoked token frees its place


class TestReplacingTokens(unittest.TestCase):
    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = TokenStore(f"{self._tmp.name}/t.db")

    def test_a_token_is_replaced_by_one_with_the_same_scope_and_label_and_the_old_one_dies(self):
        old = self.store.create("acme", "push", "sheet script")
        new = self.store.rotate(old["id"], "acme")
        self.assertEqual((new["scope"], new["label"], new["replaced"]), ("push", "sheet script", old["id"]))
        self.assertIsNone(self.store.lookup(old["token"]))
        self.assertEqual(self.store.lookup(new["token"])["customer"], "acme")
        with self.assertRaises(KeyError):  # an already cancelled token cannot be rotated again
            self.store.rotate(old["id"], "acme")

    def test_only_the_owner_can_replace_a_token_and_a_full_token_list_cannot_overflow(self):
        mine = self.store.create("acme")
        with self.assertRaises(KeyError):
            self.store.rotate(mine["id"], "beta")
        with self.assertRaises(KeyError):
            self.store.rotate(999, "acme")
        self.assertIsNotNone(self.store.lookup(mine["token"]))  # the refused attempt changed nothing
        for _ in range(MAX_ACTIVE - 1):
            self.store.create("acme")
        self.store.rotate(mine["id"], "acme")  # replacing frees one place and takes one: it works at the limit

    def test_the_operator_can_cancel_every_token_of_a_customer_at_once(self):
        a, b, other = self.store.create("acme"), self.store.create("acme", "push"), self.store.create("beta")
        self.assertEqual(self.store.revoke_all("acme"), {"revoked_tokens": 2, "customer": "acme"})
        self.assertEqual((self.store.lookup(a["token"]), self.store.lookup(b["token"])), (None, None))
        self.assertIsNotNone(self.store.lookup(other["token"]))
        self.assertEqual(self.store.revoke_all("acme")["revoked_tokens"], 0)


class TestOverHttp(ApiBase):
    def make(self, customer=None, scope="customer", token=None, label="x"):
        body = {"scope": scope, "label": label, **({"customer": customer} if customer else {})}
        return self.call("POST", "/tokens", body, token or self.ADMIN)

    def test_the_administrator_issues_a_token_that_then_works_without_a_restart(self):
        code, made = self.make("acme")
        self.assertEqual(code, 201)
        self.assertEqual(self.call("GET", "/usage", token=made["token"])[1]["customer"], "acme")
        self.assertEqual(self.call("GET", "/jobs", token=made["token"])[1]["jobs"][0]["job"], "acme_catalog")
        self.assertEqual(self.make("nobody")[0], 400)  # an unknown customer
        self.assertEqual(self.make(None)[0], 400)  # the administrator must say which
        self.assertEqual(self.make("acme", "root")[0], 400)

    def test_a_customer_makes_a_push_token_for_a_script_and_revokes_it(self):
        code, push = self.make(token=self.ACME, scope="push", label="sheet script")
        self.assertEqual(code, 201)
        listed = self.call("GET", "/tokens", token=self.ACME)[1]["tokens"]
        self.assertEqual([(t["id"], t["scope"], t["label"]) for t in listed], [(push["id"], "push", "sheet script")])
        self.assertNotIn(push["token"], json.dumps(listed))
        self.assertEqual(self.call("GET", "/tokens", token=self.BETA)[1]["tokens"], [])
        self.assertEqual(self.call("DELETE", f"/tokens/{push['id']}", token=self.BETA)[0], 404)  # not beta's
        self.assertEqual(self.call("DELETE", f"/tokens/{push['id']}", token=self.ACME)[0], 200)
        self.assertEqual(self.call("GET", "/usage", token=push["token"])[0], 401)  # revoked: unknown now

    def test_a_push_token_can_send_data_and_start_a_run_and_nothing_else(self):
        _, push = self.make("acme", "push")
        tok = push["token"]
        self.assertEqual(self.call("GET", "/usage", token=tok)[0], 200)
        for method, path, body in [("GET", "/jobs", None), ("GET", "/flags", None), ("POST", "/flags", {"schema": "s", "field": "f", "note": "n"}),
                                   ("GET", "/tokens", None), ("POST", "/tokens", {"scope": "customer"}), ("DELETE", "/tokens/1", None),
                                   ("PUT", "/jobs/acme_catalog/schedule", {"schedule": None}), ("GET", "/uploads", None), ("GET", "/outputs", None),
                                   ("GET", "/jobs/acme_catalog/status", None), ("DELETE", "/uploads/a.csv", None)]:
            code, answer = self.call(method, path, body, tok)
            self.assertEqual((code, answer.get("code")), (403, "token_scope"), f"{method} {path}")
        import urllib.error
        import urllib.request
        for method, path in (("GET", "/outputs/x.csv"),):
            req = urllib.request.Request(self.base + path, method=method, headers={"Authorization": f"Bearer {tok}"})
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(req)
            with cm.exception:
                self.assertEqual(cm.exception.code, 403)
        put = urllib.request.Request(f"{self.base}/uploads/a.csv", method="PUT", data=b"a,b\n1,2\n", headers={"Authorization": f"Bearer {tok}"})
        with urllib.request.urlopen(put) as r:
            self.assertEqual(r.status, 201)
        self.assertEqual(self.call("POST", "/jobs/acme_catalog/run", {}, tok)[0], 202)  # a push token may start a run of its own customer's job
        self.assertEqual(self.call("POST", "/jobs/acme_catalog/run", {}, self.make("beta", "push")[1]["token"])[0], 404)  # but not another customer's

    def test_a_customer_replaces_a_leaked_token_by_asking_for_a_new_one(self):
        _, mine = self.make("acme")
        code, new = self.call("POST", "/tokens/rotate", {}, mine["token"])
        self.assertEqual((code, new["scope"], new["replaced"]), (201, "customer", mine["id"]))
        self.assertEqual(self.call("GET", "/usage", token=mine["token"])[0], 401)  # the leaked one is dead at once
        self.assertEqual(self.call("GET", "/usage", token=new["token"])[0], 200)
        _, push = self.make("acme", "push")
        self.assertEqual(self.call("POST", "/tokens/rotate", {}, push["token"])[0], 403)  # a push token cannot manage tokens, itself included
        code, again = self.call("POST", f"/tokens/{push['id']}/rotate", {}, new["token"])  # but the customer can replace it, by id
        self.assertEqual((code, again["scope"]), (201, "push"))
        self.assertEqual(self.call("GET", "/usage", token=push["token"])[0], 401)
        self.assertEqual(self.call("POST", f"/tokens/{push['id']}/rotate", {}, new["token"])[0], 404)  # already replaced
        self.assertEqual(self.call("POST", f"/tokens/{again['id']}/rotate", {}, self.BETA)[0], 404)  # not beta's

    def test_a_token_set_in_the_servers_settings_cannot_be_replaced_through_the_api(self):
        code, body = self.call("POST", "/tokens/rotate", {}, self.ACME)
        self.assertEqual(code, 400)
        self.assertIn("ask the operator", body["error"])

    def test_old_environment_tokens_still_work_and_keep_the_full_scope(self):
        self.assertEqual(self.call("GET", "/tokens", token=self.ACME)[0], 200)

    def test_an_unknown_token_is_refused_like_before(self):
        self.assertEqual(self.call("GET", "/usage", token="rw_" + "a" * 43)[0], 401)
        self.assertEqual(self.call("GET", "/usage", token="a" * 46)[0], 401)


class TestService(Base):
    def test_a_token_needs_a_customer_that_exists(self):
        with self.assertRaises(ConfigError):
            self.svc.create_token("nobody")
        self.assertEqual(self.svc.create_token("acme", "push", "x")["customer"], "acme")


if __name__ == "__main__":
    unittest.main()
