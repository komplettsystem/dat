"""The administrator's page (/admin): it holds nothing itself, every call needs the administrator token, and it can make an account together with its
first invitation link. The same option serves the command line (`invite create --new`) and deploy/invite.sh."""
import json
import re
import shutil
import subprocess
import sys
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from tests.test_service import ApiBase, Base
from transformer.api import PAGE_HEADERS, Api

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "transformer" / "web"


def fetch(url):
    try:
        with urllib.request.urlopen(url) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        with e:
            return e.code, e.headers, e.read()


class TestThePage(ApiBase):
    def test_it_is_served_like_the_other_pages_and_kept_out_of_search(self):
        for path, ctype in (("/admin", "text/html"), ("/admin.js", "text/javascript")):
            status, headers, body = fetch(self.base + path)
            self.assertEqual((status, headers["Content-Type"].split(";")[0]), (200, ctype), path)
            self.assertEqual(headers["Content-Security-Policy"], PAGE_HEADERS["Content-Security-Policy"])
            self.assertEqual((headers["X-Frame-Options"], headers["Cache-Control"]), ("DENY", "no-store"))
        self.assertIn('<meta name="robots" content="noindex">', (WEB / "admin.html").read_text())
        self.assertNotIn("admin", (WEB / "index.html").read_text().lower().replace("administrator", ""))  # nothing on the public pages points to it

    def test_the_html_holds_no_script_and_no_handlers(self):
        html = (WEB / "admin.html").read_text()
        self.assertEqual(re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", html), [])
        self.assertNotRegex(html, r"\son[a-z]+\s*=|javascript:")

    def test_the_page_loads_its_script_and_nothing_else(self):
        html = (WEB / "admin.html").read_text()
        self.assertEqual(re.findall(r'<script[^>]*\bsrc="([^"]*)"', html), ["/admin.js"])  # without the tag the buttons do nothing

    def test_the_script_uses_only_elements_the_page_has_and_never_stores_the_token(self):
        js, html = (WEB / "admin.js").read_text(), (WEB / "admin.html").read_text()
        for element in set(re.findall(r'\$\("([\w-]+)"\)', js)):
            self.assertIn(f'id="{element}"', html, element)
        self.assertNotRegex(js, r"sessionStorage|localStorage|document\.cookie")  # the master token lives in memory only
        self.assertNotRegex(js, r"innerHTML|insertAdjacentHTML|document\.write")  # names and labels are written as text

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_the_script_is_valid_javascript(self):
        done = subprocess.run([shutil.which("node"), "--check", str(WEB / "admin.js")], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_every_call_it_makes_goes_to_a_route_that_exists_and_needs_the_administrator(self):
        js = (WEB / "admin.js").read_text()
        api = Api(self.svc, self.ADMIN)
        routes = {(m, p): admin for (m, p, admin) in api.routes()}
        calls = re.findall(r'call\("(GET|POST|DELETE)", "(/[^"]*)"', js)
        self.assertGreaterEqual(len(calls), 4)
        for method, path in calls:
            concrete = path + "1" if path.endswith("/") else path
            hit = [admin for (m, p), admin in routes.items() if m == method and re.fullmatch(p, concrete)]
            self.assertEqual(hit, [True], f"{method} {path}")


HARNESS = r"""
const fs = require("fs");
const made = {};
function node(id) {
  return {id, hidden: false, value: "", _text: "", className: "", children: [], listeners: {}, dataset: {},
          get textContent() { return this._text; }, set textContent(v) { this._text = v; if (v === "") this.children = []; },
          appendChild(c) { this.children.push(c); return c; }, addEventListener(t, f) { this.listeners[t] = f; }};
}
const els = {};
const document = {getElementById: (id) => els[id] || (els[id] = node(id)), createElement: (t) => node(t)};
const calls = [];
let clipboard = null;
global.document = document;
global.location = {origin: "https://svc.test"};
Object.defineProperty(global, "navigator", {value: {clipboard: {writeText: async (t) => { clipboard = t; }}}, configurable: true});
global.fetch = async (path, init) => {
  const auth = (init.headers || {}).Authorization || "";
  const body = init.body ? JSON.parse(init.body) : null;
  calls.push({method: init.method, path, auth, body});
  const reply = (status, json) => ({status, headers: {get: () => "application/json"}, json: async () => json});
  if (path === "/invitations" && init.method === "GET") {
    if (auth === "Bearer admin-token") return reply(200, {invitations: [{id: 1, customer: "acme", scope: "customer", label: "", status: "pending", expires_at: "2026-12-05T10:00:00"},
                                                                         {id: 2, customer: "beta", scope: "customer", label: "x", status: "claimed", expires_at: "2026-12-04T10:00:00", accepted_version: 1}]});
    return reply(auth === "Bearer customer-token" ? 403 : 401, {error: "no"});
  }
  if (path === "/customers") return reply(200, {customers: [{customer: "acme"}, {customer: "beta"}]});
  if (path === "/invitations" && init.method === "POST") return reply(201, {id: 3, customer: body.customer, scope: "customer", path: "/invite/inv_abc", expires_at: "2026-12-05T10:00:00", new_customer: body.customer === "newbie"});
  if (path.indexOf("/invitations/") === 0 && init.method === "DELETE") return reply(200, {revoked_invitation: 1});
  return reply(404, {error: "no route"});
};
eval(fs.readFileSync("transformer/web/admin.js", "utf8"));
const E = (id) => document.getElementById(id);
E("work").hidden = true;  // as in the page
E("made").hidden = true;
const tick = () => new Promise((r) => setTimeout(r, 5));
(async () => {
  const out = {};
  E("token").value = "customer-token"; E("unlock").listeners.click(); await tick();
  out.customer = {msg: E("signin-msg").textContent, workHidden: E("work").hidden, signinHidden: E("signin").hidden};
  E("token").value = "wrong"; E("unlock").listeners.click(); await tick();
  out.wrong = {msg: E("signin-msg").textContent, workHidden: E("work").hidden};
  E("token").value = "admin-token"; E("token").listeners.keydown({key: "Enter"}); await tick();
  out.admin = {workHidden: E("work").hidden, signinHidden: E("signin").hidden, tokenField: E("token").value, customers: E("customers").children.map((c) => c.value),
               rows: E("rows").children.length, revokeButtons: E("rows").children.filter((tr) => tr.children[5].children.length).length};
  E("customer").value = "newbie"; E("hours").value = "24"; E("label").value = "for me"; E("make").listeners.click(); await tick();
  const post = calls.filter((c) => c.method === "POST").pop();
  out.make = {post, link: E("link").textContent, madeHidden: E("made").hidden, msg: E("make-msg").textContent};
  E("copy").listeners.click(); await tick();
  out.copied = clipboard;
  const before = calls.length;
  E("customer").value = ""; E("make").listeners.click(); await tick();
  E("customer").value = "acme"; E("hours").value = "0"; E("make").listeners.click(); await tick();
  E("hours").value = "721"; E("make").listeners.click(); await tick();
  out.refused = {extraCalls: calls.length - before, msg: E("make-msg").textContent};
  E("rows").children.find((tr) => tr.children[5].children.length).children[5].children[0].listeners.click(); await tick();
  out.revoke = calls.filter((c) => c.method === "DELETE").map((c) => c.path);
  process.stdout.write(JSON.stringify(out));
})();
"""


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class TestWhatThePageDoes(unittest.TestCase):
    """The page's logic with a stand-in for the browser and for the service."""

    @classmethod
    def setUpClass(cls):
        done = subprocess.run([shutil.which("node"), "-e", HARNESS], cwd=ROOT, capture_output=True, text=True, timeout=30)
        assert done.returncode == 0, done.stderr
        cls.out = json.loads(done.stdout)

    def test_a_customer_token_or_a_wrong_one_does_not_unlock_it_and_says_why(self):
        self.assertIn("customer token", self.out["customer"]["msg"])
        self.assertEqual((self.out["customer"]["workHidden"], self.out["customer"]["signinHidden"]), (True, False))
        self.assertIn("does not unlock", self.out["wrong"]["msg"])
        self.assertTrue(self.out["wrong"]["workHidden"])

    def test_the_administrator_token_unlocks_it_and_is_wiped_from_the_field(self):
        a = self.out["admin"]
        self.assertEqual((a["workHidden"], a["signinHidden"], a["tokenField"]), (False, True, ""))
        self.assertEqual(a["customers"], ["acme", "beta"])  # the existing accounts are offered
        self.assertEqual((a["rows"], a["revokeButtons"]), (2, 1))  # only a pending link can be revoked

    def test_making_a_link_sends_the_name_the_hours_and_the_make_the_account_option_and_shows_the_link_once(self):
        m = self.out["make"]
        self.assertEqual(m["post"]["body"], {"customer": "newbie", "hours": 24, "label": "for me", "create_customer": True})
        self.assertEqual(m["post"]["auth"], "Bearer admin-token")
        self.assertEqual((m["link"], m["madeHidden"]), ("https://svc.test/invite/inv_abc", False))
        self.assertIn("new account newbie", m["msg"])
        self.assertEqual(self.out["copied"], "https://svc.test/invite/inv_abc")

    def test_an_empty_name_or_impossible_hours_are_refused_before_anything_is_sent(self):
        self.assertEqual(self.out["refused"]["extraCalls"], 0)
        self.assertIn("1 to 720", self.out["refused"]["msg"])

    def test_revoking_asks_the_service_for_that_invitation(self):
        self.assertEqual(self.out["revoke"], ["/invitations/1"])



class TestMakingTheAccountWithTheLink(ApiBase):
    def test_a_customer_token_cannot_unlock_the_page(self):
        self.assertEqual(self.call("GET", "/invitations", token=self.ACME)[0], 403)
        self.assertEqual(self.call("POST", "/invitations", {"customer": "acme"}, token=self.ACME)[0], 403)
        self.assertEqual(self.call("GET", "/invitations", token="wrong-token-0123456789")[0], 401)
        self.assertEqual(self.call("GET", "/invitations", token=self.ADMIN)[0], 200)

    def test_a_new_name_is_refused_unless_the_request_says_to_make_the_account(self):
        status, answer = self.call("POST", "/invitations", {"customer": "newcomer"}, token=self.ADMIN)
        self.assertEqual(status, 400)
        self.assertIn("unknown customer", answer["error"])
        names = lambda: [c["customer"] for c in self.call("GET", "/customers", token=self.ADMIN)[1]["customers"]]
        self.assertNotIn("newcomer", names())

    def test_with_the_option_the_account_and_the_link_are_made_and_the_answer_says_so(self):
        status, made = self.call("POST", "/invitations", {"customer": "newcomer", "create_customer": True, "hours": 24, "label": "page"}, token=self.ADMIN)
        self.assertEqual(status, 201)
        self.assertTrue(made["new_customer"])
        self.assertTrue(made["path"].startswith("/invite/inv_"))
        self.assertIn("newcomer", [c["customer"] for c in self.call("GET", "/customers", token=self.ADMIN)[1]["customers"]])
        token = self.svc.tokens.claim(made["path"].rsplit("/", 1)[1])  # the link works
        self.assertEqual(token["customer"], "newcomer")
        again = self.call("POST", "/invitations", {"customer": "newcomer", "create_customer": True}, token=self.ADMIN)[1]
        self.assertNotIn("new_customer", again)  # an account that exists is not made again

    def test_a_bad_request_leaves_no_empty_account_behind(self):
        for body in ({"customer": "ghost", "create_customer": True, "hours": 0}, {"customer": "ghost", "create_customer": True, "hours": 99999},
                     {"customer": "ghost", "create_customer": True, "scope": "nonsense"}, {"customer": "../ghost", "create_customer": True},
                     {"customer": "ghost", "create_customer": "yes"}):
            self.assertEqual(self.call("POST", "/invitations", body, token=self.ADMIN)[0], 400, body)
        self.assertNotIn("ghost", [c["customer"] for c in self.call("GET", "/customers", token=self.ADMIN)[1]["customers"]])

    def test_a_pending_invitation_can_be_revoked_from_the_page_call(self):
        made = self.call("POST", "/invitations", {"customer": "acme"}, token=self.ADMIN)[1]
        self.assertEqual(self.call("DELETE", f"/invitations/{made['id']}", token=self.ADMIN)[0], 200)
        row = [i for i in self.call("GET", "/invitations", token=self.ADMIN)[1]["invitations"] if i["id"] == made["id"]][0]
        self.assertEqual(row["status"], "revoked")


class TestCommandLineAccount(Base):
    def run_cli(self, *args):
        s = self.settings
        out = subprocess.run([sys.executable, "-I", "-m", "transformer", *args, "--config", s.config_path, "--config-dir", s.config_dir, "--store", s.store_dir,
                              "--state", s.state_dir, "--out", s.out_dir], cwd=ROOT, capture_output=True, text=True, timeout=60)
        return out

    def test_invite_create_makes_the_account_only_with_the_new_flag(self):
        refused = self.run_cli("invite", "create", "fresh-account")
        self.assertNotEqual(refused.returncode, 0)
        made = self.run_cli("invite", "create", "fresh-account", "--new", "--base-url", "https://svc.example")
        self.assertEqual(made.returncode, 0, made.stderr)
        self.assertIn("Made the account fresh-account", made.stdout)
        self.assertRegex(made.stdout, r"https://svc\.example/invite/inv_")
        again = self.run_cli("invite", "create", "fresh-account", "--new", "--base-url", "https://svc.example")
        self.assertEqual(again.returncode, 0)
        self.assertNotIn("Made the account", again.stdout)


if __name__ == "__main__":
    unittest.main()
