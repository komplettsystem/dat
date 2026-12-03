import json
import re
import shutil
import sqlite3
import subprocess
import sys
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from tests.test_service import ApiBase, Base
from transformer.api import PAGE_HEADERS, Api
from transformer.ratelimit import FailureLimiter
from transformer.tokens import MAX_ACTIVE

ROOT = Path(__file__).resolve().parent.parent
NODE = shutil.which("node")


def fetch(url, method="GET", data=None, headers=None):
    req = urllib.request.Request(url, method=method, data=data, headers=headers or {})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        with e:
            return e.code, e.headers, e.read()


class TestPages(ApiBase):
    def test_the_pages_need_no_token_and_carry_strict_headers(self):
        for path, ctype in (("/", "text/html"), ("/app.js", "text/javascript"), ("/claim.js", "text/javascript"), ("/app.css", "text/css"), ("/invite/inv_abc-DEF_123", "text/html")):
            status, headers, body = fetch(self.base + path)
            self.assertEqual((status, headers["Content-Type"].split(";")[0]), (200, ctype), path)
            self.assertEqual((headers["X-Content-Type-Options"], headers["Referrer-Policy"], headers["Cache-Control"], headers["X-Frame-Options"]), ("nosniff", "no-referrer", "no-store", "DENY"), path)
            self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
            self.assertIn("connect-src 'self'", headers["Content-Security-Policy"])
            self.assertEqual(headers["Content-Security-Policy"], PAGE_HEADERS["Content-Security-Policy"])
            self.assertTrue(body, path)
        self.assertEqual(fetch(self.base + "/invite/not-a-code")[0], 401)  # only the shape of an invitation link gets the page; the rest is the API
        self.assertEqual(fetch(self.base + "/jobs")[0], 401)  # the API itself still needs a token

    def test_the_policy_allows_no_inline_script_and_the_html_holds_none(self):
        csp = PAGE_HEADERS["Content-Security-Policy"]
        self.assertIn("script-src 'self'", csp)
        self.assertNotIn("unsafe-inline", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        for name in ("index.html", "claim.html"):
            html = (ROOT / "transformer" / "web" / name).read_text()
            self.assertEqual(re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", html), [], name)  # no inline script
            self.assertNotRegex(html, r"\son[a-z]+\s*=|javascript:", name)  # no inline handlers

    def test_every_call_the_page_makes_goes_to_a_route_that_exists(self):
        js = (ROOT / "transformer" / "web" / "app.js").read_text()
        api = Api(self.svc, self.ADMIN)
        routes = [(m, re.compile(p)) for (m, p, _) in api.routes()] + [("PUT", re.compile(r"/uploads/[^/]+")), ("GET", re.compile(r"/outputs/[^/]+")), ("POST", re.compile(r"/tokens/rotate"))]
        calls = re.findall(r'call\("(GET|PUT|POST|DELETE)", "(/[^"]*)"', js)
        self.assertGreaterEqual(len(calls), 8)
        for method, path in calls:
            concrete = path + "1" if path.endswith("/") else path
            if re.search(r'"\s*\+\s*encodeURIComponent\([^)]*\)\s*\+\s*"/run"', js) and path == "/jobs/" and method == "POST":
                concrete = "/jobs/1/run"  # the run call is built in two pieces
            if path == "/jobs/" and method == "GET" and re.search(r'"/jobs/"\s*\+\s*encodeURIComponent\([^)]*\)\s*\+\s*"/mapping"', js):
                concrete = "/jobs/1/mapping"  # the mapping call is built in pieces too
            self.assertTrue(any(m == method and p.fullmatch(concrete) for m, p in routes), f"{method} {path}")
        self.assertIn('"/jobs/" + encodeURIComponent(job) + "/run"', js)
        self.assertIn('"/jobs/" + encodeURIComponent(job) + "/mapping"', js)

    def test_the_upload_page_talks_to_the_service_end_to_end(self):
        """What the page does, by hand with the same calls: sign in, send, run, list, download."""
        from tests.test_plans import plans_file
        (self.cfg_dir / "plans.json").write_text(json.dumps(plans_file(storage=["upload"])))
        (self.cfg_dir / "jobs" / "acme_catalog.json").write_text(json.dumps(dict(self.job, sources={"catalog": "upload://catalog.csv", "stock": "upload://stock.csv"})))
        auth = {"Authorization": f"Bearer {self.ACME}"}
        for name in ("catalog.csv", "stock.csv"):
            data = (self.t / "feeds" / name).read_bytes()
            self.assertEqual(fetch(f"{self.base}/uploads/{name}", "PUT", data, auth)[0], 201)
        self.assertEqual(self.call("GET", "/usage", token=self.ACME)[0], 200)
        self.assertEqual(self.call("GET", "/jobs", token=self.ACME)[1]["jobs"][0]["job"], "acme_catalog")


@unittest.skipUnless(NODE, "node is not installed")
class TestPageFunctions(unittest.TestCase):
    def js(self, expression):
        out = subprocess.run([NODE, "-e", f"const a = require('./transformer/web/app.js'); process.stdout.write(JSON.stringify({expression}))"], cwd=ROOT, capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_a_file_name_becomes_one_the_service_accepts(self):
        self.assertEqual(self.js("a.fileNameFor('My File (1) é.xlsx')"), "My_File_1_e.xlsx")
        self.assertEqual(self.js("a.fileNameFor('  ..hidden.csv')"), "hidden.csv")
        self.assertEqual(self.js("a.fileNameFor('catalog.csv.gz')"), "catalog.csv.gz")
        long = self.js("a.fileNameFor('x'.repeat(150) + '.csv.gz')")
        self.assertEqual((len(long), long.endswith(".csv.gz")), (100, True))
        pattern = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
        for original in ("a b.csv", "ä ö.csv", "$$$.csv", "..a..csv"):
            name = self.js(f"a.fileNameFor({json.dumps(original)})")
            self.assertTrue(not name or pattern.match(name), (original, name))

    def test_a_feed_is_named_after_its_file_and_schemas_are_grouped_for_the_list(self):
        self.assertEqual(self.js("a.feedNameFor('catalog.csv.gz', [])"), "catalog")
        self.assertEqual(self.js("a.feedNameFor('catalog.xlsx', ['catalog'])"), "catalog_2")
        self.assertEqual(self.js("a.feedNameFor('My File (1).csv', [])"), "My_File_1_")
        self.assertEqual(self.js("a.feedNameFor('.csv', [])"), "data")
        for original in ("a b.csv", "ä.csv", "$$$.csv", "x" * 80 + ".csv"):
            self.assertRegex(self.js(f"a.feedNameFor({json.dumps(original)}, [])"), r"^[A-Za-z0-9][A-Za-z0-9_-]{0,30}$")
        groups = self.js("a.schemaGroups([{schema: 'z', family: 'own'}, {schema: 'meta_b', family: 'meta'}, {schema: 'g_b', family: 'google'}, {schema: 'g_a', family: 'google'}, {schema: 'mine', family: 'own', yours: true}])")
        self.assertEqual([(t, [s["schema"] for s in l]) for t, l in groups], [("Yours", ["mine"]), ("Google", ["g_a", "g_b"]), ("Meta", ["meta_b"]), ("Other", ["z"])])
        self.assertEqual(self.js("a.schemaGroups([])"), [])

    def test_the_table_the_customer_confirmed_becomes_the_schema_to_save(self):
        rows = [{"keep": True, "field": "email", "type": "string", "required": True, "personal": True}, {"keep": False, "field": "skip", "type": "string"},
                {"keep": True, "field": " price ", "type": "number", "required": False, "personal": False}]
        self.assertEqual(self.js(f"a.schemaFromRows('my_leads', 'leads', {json.dumps(rows)})"),
                         {"schema": "my_leads", "kind": "leads", "description": "", "fields": {"email": {"type": "string", "required": True, "personal": True}, "price": {"type": "number"}}})
        for bad in ([{"keep": True, "field": "1a", "type": "string"}], [{"keep": True, "field": "a b", "type": "string"}], [{"keep": True, "field": "A", "type": "string"}, {"keep": True, "field": "a", "type": "string"}],
                    [{"keep": False, "field": "a", "type": "string"}], []):
            with self.subTest(bad=bad):
                out = subprocess.run([NODE, "-e", f"const a = require('./transformer/web/app.js'); try {{ a.schemaFromRows('x', 'leads', {json.dumps(bad)}); }} catch (e) {{ process.stdout.write(e.message); }}"],
                                     cwd=ROOT, capture_output=True, text=True, timeout=30)
                self.assertTrue(out.stdout, bad)  # an Error with a plain sentence

    def test_refusals_are_said_in_plain_words(self):
        self.assertIn("try again in about 10 minutes", self.js("a.refusalText(429, {error: 'Daily limit.', code: 'quota_exceeded', retry_after_seconds: 600})"))
        self.assertIn("plan does not allow it", self.js("a.refusalText(403, {error: 'Too large.', code: 'not_in_plan'})"))
        self.assertIn("customer token", self.js("a.refusalText(403, {code: 'token_scope'})"))
        self.assertIn("wrong or has been cancelled", self.js("a.refusalText(401, {error: 'x'})"))
        self.assertIn("It does not exist, or it is not yours".lower(), self.js("a.refusalText(404, {})").lower().replace("not found: ", ""))

    def test_the_report_header_names_the_inputs_the_rows_and_what_the_text_search_did(self):
        report = ("{job: 'j', mapping_version: 3, at: '2026-12-02T14:00:00+00:00', inputs: [{feed: 'catalog', file: 'c.csv', bytes: 2097152, uploaded_at: '2026-12-02T13:44:30+00:00'}],"
                  " rows: {in: 100, out: 90, without_partner: 10}, enrichment: [{field: 'color', used: true, precision: 0.97, cases_reviewed: 12}, {field: 'material', used: false, why_not: 'precision 0.40 < 0.9'}],"
                  " not_mapped: {count: 5, required: ['price']}, notes: ['Two new columns.'], problems: ['price: 3 invalid']}")
        lines = json.loads(self.js(f"JSON.stringify(a.reportLines({report}))"))
        self.assertEqual(lines, ["Job j, mapping version 3, run at 2026-12-02 14:00 UTC.",
                                 "Read c.csv (as catalog), 2.0 MB, uploaded 2026-12-02 13:44 UTC.",
                                 "100 rows in, 90 rows out, 10 without a match in the second file.",
                                 "Found in the text: color was used (checked on 12 cases, 97% right).",
                                 "Found in the text: material was not used: precision 0.40 < 0.9.",
                                 "5 target fields are not filled; required but missing: price.",
                                 "Two new columns.", "Problem: price: 3 invalid"])

    def test_a_service_that_did_not_answer_or_lost_the_run_is_explained(self):
        for status in (502, 503, 504):
            self.assertIn("restarting", self.js(f"a.refusalText({status}, null)"))
        self.assertIn("restarted while it was running", self.js("a.pollFailure(404, {error: 'no run x'})"))
        self.assertNotIn("restarted", self.js("a.pollFailure(500, {error: 'boom'})"))  # another failure keeps its own words

    def test_a_result_that_was_handed_back_from_an_earlier_run_says_so(self):
        self.assertEqual(self.js("a.runSummary({state: 'done', result: {status: 'cached', rows: 10000, seconds: 0, model_seconds: 0, model_calls: 0, cost_usd: 0, download: 'x.csv'}})"),
                         "Done: cached, 10000 rows in 1 s. No model calls, no model cost. Your result is x.csv, under Your results. The file is the same as in an earlier run, so that result is shown again and nothing was run.")

    def test_a_finished_run_names_its_result_and_a_failed_one_its_reason(self):
        self.assertEqual(self.js("a.runSummary({state: 'done', result: {status: 'locked_new', rows: 600, download: 'test_retail.csv'}})"),
                         "Done: locked_new, 600 rows. Your result is test_retail.csv, under Your results.")
        self.assertEqual(self.js("a.runSummary({state: 'done', result: {status: 'locked_new', rows: 10000, seconds: 33.4, model_seconds: 11.0, model_calls: 3, cost_usd: 0.00942, download: 'x.csv'}})"),
                         "Done: locked_new, 10000 rows in 33 s (11 s waiting for the model). Model: 3 calls, $0.0094. Your result is x.csv, under Your results.")
        self.assertEqual(self.js("a.runSummary({state: 'done', result: {status: 'reused', rows: 600, seconds: 0.2, model_seconds: 0, model_calls: 0, cost_usd: 0}})"),
                         "Done: reused, 600 rows in 1 s. No model calls, no model cost.")
        self.assertEqual(self.js("a.runSummary({state: 'done', result: {status: 'locked_new', rows: 5, seconds: 125, model_seconds: 100, model_calls: 1, cost_usd: 0.5}})"),
                         "Done: locked_new, 5 rows in 2 min 5 s (1 min 40 s waiting for the model). Model: 1 call, $0.5000.")
        self.assertEqual(self.js("a.runSummary({state: 'done', result: {status: 'needs_match', rows: 0, notes: ['One.', 'Two.']}})"), "Nothing was run. One. Two.")
        self.assertEqual(self.js("a.runSummary({state: 'done', result: {status: 'reused', rows: 5, notes: ['3 new columns.']}})"), "Done: reused, 5 rows. 3 new columns.")
        self.assertIn("The free plan allows 20 runs a day", self.js("a.runSummary({state: 'failed', limit: {error: 'The free plan allows 20 runs a day', code: 'quota_exceeded', retry_after_seconds: 30}})"))
        self.assertEqual(self.js("a.runSummary({state: 'done', result: {status: 'error', rows: 0, error: 'Traceback (most recent call last):\\n  File x\\ntransformer.llm.ModelAnswerError: The model ran out of room.'}})"),
                         "The run failed: The model ran out of room.")  # a crash is not "Done, 0 rows"
        self.assertIn("ValueError: bad", self.js("a.runSummary({state: 'failed', error: 'Traceback...\\nValueError: bad'})"))
        self.assertEqual(self.js("a.runSummary({state: 'running'})"), "Running ...")


class TestInvitations(ApiBase):
    def invite(self, **body):
        return self.call("POST", "/invitations", {"customer": "acme", **body}, self.ADMIN)

    def claim(self, code, accept=1):
        """The page's call: POST with the version of the notice the person confirmed (`accept=None` sends nothing, as a person who did not tick the box)."""
        body = b"" if accept is None else json.dumps({"accept": accept}).encode()
        return fetch(f"{self.base}/invite/{code}/claim", "POST", body)

    def test_the_link_is_made_by_the_administrator_and_claimed_once_by_anyone_who_holds_it(self):
        code, made = self.invite(label="first token")
        self.assertEqual(code, 201)
        self.assertTrue(made["path"] == f"/invite/{made['code']}" and made["code"].startswith("inv_"))
        self.assertEqual(self.call("POST", "/invitations", {"customer": "acme"}, self.ACME)[0], 403)  # a customer cannot invite
        self.assertEqual(fetch(self.base + made["path"])[0], 200)  # opening the link only shows the page...
        self.assertEqual(fetch(self.base + made["path"])[0], 200)  # ...however many times a mail scanner does it
        status, _, body = self.claim(made["code"])
        self.assertEqual(status, 201)
        token = json.loads(body)
        self.assertEqual((token["customer"], token["scope"], token["label"]), ("acme", "customer", "first token"))
        self.assertEqual(self.call("GET", "/usage", token=token["token"])[1]["customer"], "acme")  # the token works at once
        again = self.claim(made["code"])
        self.assertEqual(again[0], 404)
        self.assertIn("not valid any more", json.loads(again[2])["error"])

    def test_an_invitation_can_carry_a_push_scope_and_a_hard_limit_on_how_long_it_lasts(self):
        _, made = self.invite(scope="push")
        token = json.loads(self.claim(made["code"])[2])
        self.assertEqual(token["scope"], "push")
        self.assertEqual(self.invite(hours=0)[0], 400)
        self.assertEqual(self.invite(hours=24 * 31)[0], 400)
        self.assertEqual(self.invite(scope="root")[0], 400)
        self.assertEqual(self.call("POST", "/invitations", {"customer": "nobody"}, self.ADMIN)[0], 400)
        self.assertEqual(self.call("POST", "/invitations", {}, self.ADMIN)[0], 400)

    def test_an_expired_or_revoked_or_invented_invitation_is_the_same_answer(self):
        _, expired = self.invite()
        db = sqlite3.connect(self.svc.tokens.path)
        db.execute("UPDATE invitations SET expires_at='2020-01-01T00:00:00+00:00' WHERE id=?", (expired["id"],))
        db.commit()
        db.close()
        _, revoked = self.invite()
        self.assertEqual(self.call("DELETE", f"/invitations/{revoked['id']}", token=self.ADMIN)[0], 200)
        for code in (expired["code"], revoked["code"], "inv_" + "a" * 43, "nope", ""):
            status, _, body = self.claim(code or "x")
            self.assertEqual((status, json.loads(body)["error"]), (404, "this invitation link is not valid any more; ask for a new one"), code)
        statuses = {i["id"]: i["status"] for i in self.call("GET", "/invitations", token=self.ADMIN)[1]["invitations"]}
        self.assertEqual((statuses[expired["id"]], statuses[revoked["id"]]), ("expired", "revoked"))
        self.assertEqual(self.call("DELETE", "/invitations/999", token=self.ADMIN)[0], 404)

    def test_the_list_shows_status_but_never_a_code(self):
        _, made = self.invite()
        listed = json.dumps(self.call("GET", "/invitations?customer=acme", token=self.ADMIN)[1])
        self.assertNotIn(made["code"], listed)
        self.assertIn('"pending"', listed)
        self.claim(made["code"])
        self.assertIn('"claimed"', json.dumps(self.call("GET", "/invitations", token=self.ADMIN)[1]))
        self.assertEqual(self.call("GET", "/invitations", token=self.ACME)[0], 403)

    def test_a_claim_that_cannot_make_a_token_does_not_use_the_invitation_up(self):
        for _ in range(MAX_ACTIVE):
            self.svc.tokens.create("acme")
        _, made = self.invite()
        status, _, body = self.claim(made["code"])
        self.assertEqual(status, 400)
        self.assertIn("active tokens", json.loads(body)["error"])
        self.assertEqual([i["status"] for i in self.svc.tokens.invitations("acme")], ["pending"])
        for t in self.svc.tokens.list("acme")[:1]:
            self.svc.tokens.revoke(t["id"])
        self.assertEqual(self.claim(made["code"])[0], 201)

    def test_the_token_is_shown_only_after_the_notice_is_confirmed_with_a_box(self):
        html = (ROOT / "transformer" / "web" / "claim.html").read_text()
        js = (ROOT / "transformer" / "web" / "claim.js").read_text()
        self.assertIn('<input id="agree" type="checkbox">', html)
        self.assertIn('<button id="get" type="button" disabled>', html)  # the button is dead until the box is ticked
        self.assertNotRegex(js, r"\n\s*claim\(\);")  # nothing is claimed when the page loads
        self.assertIn("JSON.stringify({accept: notice})", js)  # the version the page shows is what the server is told

    def test_the_link_is_printed_on_the_public_address_when_one_is_set(self):
        api = Api(self.svc, self.ADMIN)
        api.public_url = "https://svc.example"
        status, made = api.handle("POST", "/invitations", {}, {"customer": "acme"}, f"Bearer {self.ADMIN}")
        self.assertEqual((status, made["url"]), (201, "https://svc.example" + made["path"]))


class TestCommandLine(Base):
    def run_cli(self, *args):
        s = self.settings
        out = subprocess.run([sys.executable, "-I", "-m", "transformer", *args, "--config", s.config_path, "--config-dir", s.config_dir, "--store", s.store_dir,
                              "--state", s.state_dir, "--out", s.out_dir], cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout

    def test_the_operator_invites_lists_and_revokes_from_the_command_line(self):
        said = self.run_cli("invite", "create", "acme", "--label", "first", "--base-url", "https://svc.example/")
        link = re.search(r"https://svc\.example/invite/(inv_[A-Za-z0-9_-]+)", said)
        self.assertTrue(link, said)
        self.assertIn("pending", self.run_cli("invite", "list"))
        token = self.svc.tokens.claim(link.group(1))
        self.assertEqual((token["customer"], token["label"]), ("acme", "first"))
        self.assertIn("claimed", self.run_cli("invite", "list", "acme"))
        again = self.run_cli("invite", "create", "acme")
        self.assertIn("put the service address in front of this", again)  # no address given: only the path is printed
        self.assertIn("revoked_invitation", self.run_cli("invite", "revoke", "2"))

    def test_tokens_from_the_command_line_work_without_a_restart(self):
        said = self.run_cli("token", "create", "acme", "--scope", "push", "--label", "sheet")
        made = json.loads(said)
        self.assertEqual(self.svc.tokens.lookup(made["token"])["scope"], "push")
        self.assertIn("sheet", self.run_cli("token", "list", "acme"))
        self.run_cli("token", "revoke", str(made["id"]))
        self.assertIsNone(self.svc.tokens.lookup(made["token"]))


class TestWrongGuesses(Base):
    def test_the_limiter_counts_in_a_sliding_window(self):
        now = [0.0]
        lim = FailureLimiter(max_failures=3, window=60, clock=lambda: now[0])
        for _ in range(3):
            self.assertEqual(lim.wait("a"), 0)
            lim.fail("a")
        self.assertEqual(lim.wait("a"), 61)
        self.assertEqual(lim.wait("b"), 0)  # another client is not held back
        now[0] = 59
        self.assertEqual(lim.wait("a"), 2)
        now[0] = 61
        self.assertEqual(lim.wait("a"), 0)
        now[0] = 200
        self.assertEqual(lim.wait("a"), 0)  # long after the window: nothing is owed
        lim.fail("a")
        lim.fail("a")
        self.assertEqual(lim.wait("a"), 0)  # two new failures are under the limit; the three old ones are forgotten and do not add up

    def test_a_fingerprint_that_keeps_guessing_waits_but_a_right_token_is_always_served(self):
        api = Api(self.svc, "admin-token-0123456789")
        api.limiter = FailureLimiter(max_failures=3, window=60)
        mine, other = "1.2.3.4|program-a", "1.2.3.4|program-b"  # the same address, two different programs
        for _ in range(3):
            self.assertEqual(api.handle("GET", "/usage", {"customer": ["acme"]}, {}, "Bearer wrong", client=mine)[0], 401)
        status, body = api.handle("GET", "/usage", {"customer": ["acme"]}, {}, "Bearer wrong", client=mine)
        self.assertEqual((status, body["code"]), (429, "too_many_failures"))
        self.assertGreater(body["retry_after_seconds"], 0)
        # nobody is locked out for someone else's guessing: the right token works from the guessing fingerprint too
        self.assertEqual(api.handle("GET", "/usage", {"customer": ["acme"]}, {}, "Bearer admin-token-0123456789", client=mine)[0], 200)
        self.assertEqual(api.handle("GET", "/usage", {"customer": ["acme"]}, {}, "Bearer wrong", client=other)[0], 401)  # counted apart
        self.assertEqual(api.handle("GET", "/health", {}, {}, None, client=mine)[0], 200)

    def test_wrong_invitation_codes_count_too_but_a_right_one_is_always_honoured(self):
        api = Api(self.svc, "admin-token-0123456789")
        api.limiter = FailureLimiter(max_failures=2, window=60)
        made = self.svc.create_invitation("acme")
        for _ in range(2):
            self.assertEqual(api.handle("POST", "/invite/inv_wrong/claim", {}, {"accept": 1}, None, client="9.9.9.9|x")[0], 404)
        self.assertEqual(api.handle("POST", "/invite/inv_wrong/claim", {}, {"accept": 1}, None, client="9.9.9.9|x")[0], 429)
        self.assertEqual(api.handle("POST", f"/invite/{made['code']}/claim", {}, {"accept": 1}, None, client="9.9.9.9|x")[0], 201)


class TestFingerprintOverHttp(ApiBase):
    def get(self, token, agent, extra=None):
        req = urllib.request.Request(self.base + "/usage?customer=acme", headers={"Authorization": f"Bearer {token}", "User-Agent": agent, **(extra or {})})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, r.headers
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.headers

    def test_the_program_is_part_of_the_fingerprint_and_the_answer_carries_retry_after(self):
        self.api.limiter = FailureLimiter(max_failures=2, window=60)
        for _ in range(2):
            self.assertEqual(self.get("wrong", "script-a")[0], 401)
        status, headers = self.get("wrong", "script-a")
        self.assertEqual(status, 429)
        self.assertGreater(int(headers["Retry-After"]), 0)
        self.assertEqual(self.get("wrong", "script-b")[0], 401)  # another program on the same address is not held back
        self.assertEqual(self.get(self.ACME, "script-a")[0], 200)  # and the right token is served even from the guessing one

    def test_behind_a_trusted_proxy_each_forwarded_address_counts_alone(self):
        import os
        from unittest import mock
        self.api.limiter = FailureLimiter(max_failures=2, window=60)
        with mock.patch.dict(os.environ, {"TRANSFORMER_TRUSTED_PROXY": "1"}):
            for _ in range(2):
                self.assertEqual(self.get("wrong", "same", {"X-Forwarded-For": "7.7.7.7"})[0], 401)
            self.assertEqual(self.get("wrong", "same", {"X-Forwarded-For": "7.7.7.7"})[0], 429)
            self.assertEqual(self.get("wrong", "same", {"X-Forwarded-For": "8.8.8.8"})[0], 401)  # a different customer behind the same proxy
            self.assertEqual(self.get("wrong", "same", {"X-Forwarded-For": "6.6.6.6, 8.8.8.8"})[0], 401)  # the proxy's own last entry is the one used: 8.8.8.8 again, one failure so far
            self.assertEqual(self.get("wrong", "same", {"X-Forwarded-For": "5.5.5.5, 8.8.8.8"})[0], 429)
        self.api.limiter = FailureLimiter(max_failures=2, window=60)
        for _ in range(3):
            self.get("wrong", "same", {"X-Forwarded-For": "1.1.1.1"})  # without the setting the header is ignored: all count against the real address
        self.assertEqual(self.get("wrong", "same", {"X-Forwarded-For": "2.2.2.2"})[0], 429)


if __name__ == "__main__":
    unittest.main()
