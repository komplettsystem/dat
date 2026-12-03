"""A file whose columns differ from the one a mapping was made for: run the saved mapping when every column it reads is still there (and say what else is
new), ask before doing anything when one is gone, and fit the mapping again, from the saved one, only when the customer says so."""
import csv
import json
import shutil
import subprocess
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tests.fakes import RETAIL_GOOD, FakeLLM, col, queue, rule_review
from tests.test_engine import Base as EngineBase
from tests.test_engine import spec
from tests.test_plans import PlanBase
from tests.test_service import ApiBase
from transformer import structure
from transformer.config import Config
from transformer.engine import Engine
from transformer.plans import PlanLimit
from transformer.sources import Source, profile_source
from transformer.store import Store
from transformer.usage import now

ONE = {k: v for k, v in RETAIL_GOOD.items() if k != "stock_quantity"}  # one source: the catalog
CFG = Config(sample_size=100, enrich_enabled=False, output_format="jsonl")


def variant(src: Path, dst: Path, rename=None, drop=(), add=None) -> Path:
    """The same file with columns renamed, dropped or added (add: name -> value for every row)."""
    with open(src, newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f, delimiter=";"))
    head = [(rename or {}).get(c, c) for c in rows[0]]
    keep = [i for i, c in enumerate(rows[0]) if c not in drop]
    with open(dst, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow([head[i] for i in keep] + list(add or {}))
        for r in rows[1:]:
            w.writerow([r[i] for i in keep] + list((add or {}).values()))
    return dst


class TestWhatAMappingReads(unittest.TestCase):
    def test_columns_are_found_in_fields_enrichment_text_a_currency_column_and_the_merge_key(self):
        mapping = {"sources": ["a", "b"], "merge": {"primary": "a", "key": {"a": "id", "b": "ref"}, "how": "left"},
                   "fields": {"title": [col("a", "name"), {"op": "strip"}], "price": [col("a", "amount"), {"op": "money", "currency_from": {"source": "a", "name": "cur"}}],
                              "qty": [col("b", "qty")], "const": [{"op": "const", "value": "x"}]},
                   "enrich": {"color": {"pipeline": [{"op": "text", "sources": [{"source": "a", "name": "descr"}, {"source": "a", "name": "name"}]}, {"op": "find_vocab", "name": "c"}], "mode": "fill_empty"}}}
        used = structure.used_columns(mapping)
        self.assertEqual(set(used), {("a", "id"), ("b", "ref"), ("a", "name"), ("a", "amount"), ("a", "cur"), ("b", "qty"), ("a", "descr")})
        self.assertEqual(sorted(used[("a", "name")]), ["enrich: color", "title"])
        self.assertEqual(used[("a", "id")], ["merge key"])
        self.assertEqual(structure.reads([col("a", "x"), {"op": "vocab", "name": "x"}], ["a"]), {("a", "x")})  # the name of a vocabulary is not a column

    def test_a_name_with_a_known_part_is_offered_for_a_missing_column_and_an_unlike_one_is_not(self):
        profiles = {"c": type("P", (), {"columns": ["sku", "preis", "bemerkung"], "rows_profiled": 5})()}
        mapping = {"sources": ["c"], "fields": {"id": [col("c", "sku")], "price": [col("c", "preis_eur")]}}
        change = structure.compare(mapping, {}, profiles)
        self.assertEqual(change.suggestions, {("c", "preis_eur"): ["preis"]})  # "bemerkung" is not offered
        long = {"c": type("P", (), {"columns": ["sku", "bild_url_gross"], "rows_profiled": 5})()}  # little alike as text, but "bild" is one of its words
        self.assertEqual(structure.compare({"sources": ["c"], "fields": {"image": [col("c", "bild")]}}, {}, long).suggestions, {("c", "bild"): ["bild_url_gross"]})
        self.assertEqual(structure.compare(mapping, {}, {"c": type("P", (), {"columns": ["sku", "preis_eur"], "rows_profiled": 5})()}).missing, {})


class TestAChangedFile(EngineBase):
    def setUp(self):
        super().setUp()
        cat, _ = __import__("tests.fixtures", fromlist=["make_retail"]).make_retail(self.tmp / "retail")
        self.first = cat
        self.scope = "default/test_retail"
        first = self.process(FakeLLM(propose_mapping=queue(ONE), review_fields=rule_review), cat)
        self.assertEqual(first.status, "locked_new")
        self.fp = self.store_dir()

    def store_dir(self) -> str:
        (d,) = [p.name for p in (self.tmp / "store" / self.scope).iterdir() if (p / "locked").exists()]
        return d

    def process(self, llm, path, rematch=False, name="catalog"):
        self.llm = llm
        return Engine(llm, CFG, Store(self.tmp / "store"), self.tmp / "out", rematch=rematch).process(spec("retail"), {name: Source(name, path)})

    def test_a_locked_mapping_remembers_the_columns_of_the_file_it_was_made_for(self):
        meta = Store(self.tmp / "store").locked(self.scope, self.fp)[2]
        with open(self.first, encoding="utf-8") as f:
            columns = next(csv.reader(f, delimiter=";"))
        self.assertEqual(meta["structure"]["catalog"]["columns"], sorted(columns))
        self.assertGreater(meta["structure"]["catalog"]["rows"], 0)

    def test_extra_columns_and_columns_it_never_read_still_run_the_saved_mapping_with_no_model_call_and_say_so(self):
        newer = variant(self.first, self.tmp / "newer.csv", drop=["image_url"], add={"weight_g": "250", "ean": "123"})
        result = self.process(FakeLLM(), newer)  # a FakeLLM with no answers fails the test on any model call
        self.assertEqual((result.status, result.llm_calls, result.cost_usd), ("reused", 0, 0))
        self.assertEqual(result.rows_out, 600)
        (note,) = result.notes
        self.assertIn("2 new columns", note)
        self.assertIn('"weight_g"', note)
        self.assertIn('"ean"', note)
        self.assertNotIn("image_url", note)  # a column that went away and was never read is no news
        self.assertTrue(Path(result.output_path).exists())

    def test_the_same_file_again_has_nothing_to_report(self):
        result = self.process(FakeLLM(), self.first)
        self.assertEqual((result.status, result.notes), ("reused", []))

    def test_a_column_the_mapping_reads_that_is_gone_stops_the_run_and_asks_with_a_suggestion(self):
        renamed = variant(self.first, self.tmp / "renamed.csv", rename={"price_eur": "price"}, add={"ean": "1"})
        result = self.process(FakeLLM(), renamed)
        self.assertEqual((result.status, result.llm_calls, result.cost_usd, result.rows_out), ("needs_match", 0, 0, 0))
        self.assertIsNone(result.output_path)
        text = " ".join(result.notes)
        self.assertIn('Column "price_eur" is not in this file; the mapping uses it for price', text)
        self.assertIn('"price" may be the same column under a new name', text)
        self.assertIn("Match again", text)
        self.assertIn('1 new column in this file that nothing uses yet: "ean"', text)  # "price" is offered as a new name, so it is not also listed as new
        self.assertEqual(result.structure["missing"], [{"source": "catalog", "column": "price_eur", "fields": ["price"], "maybe": ["price"]}])
        self.assertIsNone(Store(self.tmp / "store").locked(self.scope, "no-such"))
        self.assertEqual(sorted(p.name for p in (self.tmp / "store" / self.scope).iterdir() if (p / "locked").exists()), [self.fp])  # nothing was saved or locked

    def test_matching_again_starts_from_the_saved_mapping_and_only_redoes_what_lost_its_column(self):
        renamed = variant(self.first, self.tmp / "renamed.csv", rename={"price_eur": "price"})
        fixed = dict(ONE, price=[col("catalog", "price"), {"op": "number", "decimal": ","}])
        result = self.process(FakeLLM(repair_mapping=queue(fixed), review_fields=rule_review), renamed, rematch=True)  # no propose_mapping answer: it must not be asked
        self.assertEqual(result.status, "locked_new")
        self.assertEqual(result.rows_out, 600)
        tasks = [t for t, _ in self.llm.payloads]
        self.assertNotIn("propose_mapping", tasks)
        sent = next(p for t, p in self.llm.payloads if t == "repair_mapping")
        self.assertNotIn("price", sent["current_mapping"])  # the field that lost its column was left out ...
        self.assertEqual(set(sent["current_mapping"]), set(ONE) - {"price"})  # ... and every other field was kept
        self.assertIn(f"{len(ONE) - 1} of its {len(ONE)} fields could stay as they were", " ".join(result.notes))
        newfp = [p.name for p in (self.tmp / "store" / self.scope).iterdir() if (p / "locked").exists() and p.name != self.fp][0]
        meta = Store(self.tmp / "store").locked(self.scope, newfp)[2]
        self.assertEqual(meta["adapted_from"], {"fingerprint": self.fp, "version": 1})
        again = self.process(FakeLLM(), renamed)  # the new structure is locked now: the next run is a plain reuse
        self.assertEqual((again.status, again.llm_calls), ("reused", 0))
        old = self.process(FakeLLM(), self.first)  # and the first structure is still locked under its own name
        self.assertEqual((old.status, old.llm_calls), ("reused", 0))

    def test_feeds_with_other_names_are_not_compared(self):
        profiles = {"shop": profile_source(Source("shop", self.first))}
        engine = Engine(FakeLLM(), CFG, Store(self.tmp / "store"), self.tmp / "out")
        self.assertIsNone(engine._earlier(self.scope, "x", profiles))
        self.assertIsNotNone(engine._earlier(self.scope, "x", {"catalog": profile_source(Source("catalog", self.first))}))

    def test_a_file_with_every_column_but_broken_values_is_improved_not_reused(self):
        newer = variant(self.first, self.tmp / "newer.csv", add={"ean": "1"})
        broken = self.tmp / "broken.csv"
        text = newer.read_text(encoding="utf-8").replace("https://shop.example/p/", "n/a-")
        broken.write_text(text, encoding="utf-8")
        fixed = dict(ONE, link=[{"op": "const", "value": "https://shop.example/x"}])
        result = self.process(FakeLLM(repair_mapping=queue(fixed), review_fields=rule_review), broken)
        self.assertEqual(result.status, "locked_new")  # the saved mapping did not pass the check on this file: the model repaired it, as for any reused mapping
        self.assertEqual([t for t, _ in self.llm.payloads].count("propose_mapping"), 0)


class TestAChangedFileThroughTheService(PlanBase):
    def setUp(self):
        super().setUp()
        self.use_plans(min_minutes_between_runs=10, cache_identical_runs=True)
        self.catalog = self.t / "feeds" / "catalog.csv"
        self.original = self.catalog.read_text(encoding="utf-8")
        first = self.svc.run_job("acme_catalog", enforce=True)
        self.assertEqual(first["status"], "locked_new")
        self.catalog.write_text(self.original.replace("price_eur", "price", 1), encoding="utf-8")

    def move_the_wait_away(self):
        with self.svc.usage._db() as db:
            db.execute("UPDATE runs SET at=?", ((now() - timedelta(hours=1)).isoformat(timespec="seconds"),))

    def test_the_answer_says_what_differs_costs_nothing_and_does_not_start_the_wait(self):
        self.move_the_wait_away()
        record = self.svc.run_job("acme_catalog", enforce=True)
        self.assertEqual((record["status"], record["model_calls"], record["cost_usd"], record["rows"]), ("needs_match", 0, 0, 0))
        self.assertIn('Column "price_eur" is not in this file', " ".join(record["notes"]))
        self.assertEqual(record["structure"]["missing"][0]["column"], "price_eur")
        self.assertEqual(self.svc.usage.model_runs_since("acme", now() - timedelta(days=1)), 1)  # only the first run used the model
        again = self.svc.run_job("acme_catalog", enforce=True)  # not refused for the wait: nothing was delivered
        self.assertEqual(again["status"], "needs_match")

    def test_matching_again_is_a_run_that_uses_the_model_and_its_cost_counts(self):
        self.move_the_wait_away()
        fixed = dict(RETAIL_GOOD, price=[col("catalog", "price"), {"op": "number", "decimal": ","}])
        self.svc.llm_factory = lambda cfg: FakeLLM(repair_mapping=queue(fixed), review_fields=rule_review)
        record = self.svc.run_job("acme_catalog", enforce=True, rematch=True)
        self.assertEqual(record["status"], "locked_new")
        self.assertGreater(record["model_calls"], 0)
        self.assertEqual(self.svc.usage.model_runs_since("acme", now() - timedelta(days=1)), 2)

    def test_when_the_months_model_budget_is_nearly_spent_the_answer_says_matching_again_is_not_possible(self):
        self.use_plans(min_minutes_between_runs=None, cache_identical_runs=True, max_model_cost_usd_per_month=0.01)
        record = self.svc.run_job("acme_catalog", enforce=True)
        self.assertEqual(record["status"], "needs_match")
        self.assertIn("model budget for this month is nearly used up", " ".join(record["notes"]))
        self.use_plans(min_minutes_between_runs=None, cache_identical_runs=True, max_model_cost_usd_per_month=0.5)
        self.assertNotIn("nearly used up", " ".join(self.svc.run_job("acme_catalog", enforce=True)["notes"]))  # a budget that is not nearly spent says nothing

    def test_a_script_with_a_push_token_is_told_to_open_the_page(self):
        self.move_the_wait_away()
        record = self.svc.run_job("acme_catalog", enforce=True)
        pushed = self.svc.for_push({"state": "done", "result": record})["result"]
        self.assertEqual(pushed["status"], "needs_match")
        self.assertNotIn("structure", pushed)
        self.assertIn("Open the service page", " ".join(pushed["notes"]))
        self.assertNotIn("price_eur", " ".join(pushed["notes"]))

    def test_a_scheduled_run_does_not_match_again_by_itself_and_the_job_is_flagged(self):
        job = dict(self.job, job="acme_daily", schedule="daily 03:00")
        (self.cfg_dir / "jobs" / "acme_daily.json").write_text(json.dumps(job))
        self.catalog.write_text(self.original, encoding="utf-8")  # this job has a mapping of its own: made on the file as it was
        self.llm = FakeLLM(propose_mapping=queue(RETAIL_GOOD), review_fields=rule_review)
        self.assertEqual(self.svc.run_job("acme_daily", enforce=True)["status"], "locked_new")
        self.catalog.write_text(self.original.replace("price_eur", "price", 1), encoding="utf-8")
        self.move_the_wait_away()
        result = self.svc.run_due(datetime.now(timezone.utc) + timedelta(days=1))  # tomorrow: the daily slot has come
        flagged = [x for x in result.get("needs_match", []) if x["job"] == "acme_daily"]
        self.assertEqual(len(flagged), 1)
        self.assertIn("Match again", " ".join(flagged[0]["notes"]))


WEB = Path(__file__).resolve().parent.parent / "transformer" / "web"
ROOT = WEB.parent.parent

PAGE_HARNESS = r"""
const fs = require("fs");
const realSetTimeout = setTimeout;
const els = {};
function node(id) {
  return {id, hidden: false, disabled: false, open: false, value: "", _text: "", className: "", children: [], listeners: {}, dataset: {}, files: [], selectedOptions: [],
          get textContent() { return this._text; }, set textContent(v) { this._text = v; if (v === "") this.children = []; },
          appendChild(c) { this.children.push(c); return c; }, addEventListener(t, f) { this.listeners[t] = f; }, setAttribute() {}, focus() { this.focused = true; }, querySelector() { return node("q"); }};
}
global.document = {getElementById: (id) => els[id] || (els[id] = node(id)), createElement: (t) => node(t), body: node("body")};
global.sessionStorage = {getItem: () => "tok", setItem() {}, removeItem() {}};
global.localStorage = {getItem: () => "", setItem() {}};
global.setTimeout = (f) => f();  // the page waits three seconds between looks at a run: no waiting here
const REPORT = {job: "acme_catalog", mapping_version: 2, at: "2026-12-02T14:00:00+00:00", inputs: [{feed: "catalog", file: "sample-catalog-v2-changed.csv", bytes: 3765765, uploaded_at: "2026-12-02T13:44:00+00:00"}],
                rows: {in: 600, out: 600}, enrichment: [{field: "color", used: true, precision: 1, cases_reviewed: 12}, {field: "material", used: false, why_not: "precision 0.50 < 0.9"}],
                not_mapped: {count: 3, required: []}, notes: [], problems: [],
                fields: [{field: "id", how: 'from the column "sku" of catalog', filled: 600, empty: 0, rejected: 0, found_in_text: {}}, {field: "color", how: "found", filled: 590, empty: 10, rejected: 0, found_in_text: {filled: 80}}]};
const posts = [];
const pinCalls = [];
const puts = [];
const jobPosts = [];
let failNext = false;
let lostNext = false;
let acceptNext = false;
const accepts = [];
let looks = 0;
global.fetch = async (path, init = {}) => {
  const body = typeof init.body === "string" ? JSON.parse(init.body) : null;  // an upload sends the file itself
  const reply = (status, json) => ({status, headers: {get: () => "application/json"}, json: async () => json});
  if (init.method === "POST" && path === "/jobs/acme_catalog/run" && failNext) { failNext = false; return {status: 502, headers: {get: () => "text/html"}, json: async () => null}; }
  if (init.method === "POST" && path === "/jobs/acme_catalog/run") { posts.push(body); return reply(202, {run_id: "r" + posts.length}); }
  if (init.method === "PUT" && path.indexOf("/uploads/") === 0) { puts.push(path); return reply(201, {name: path.slice(9)}); }
  if (init.method === "POST" && path === "/jobs") { jobPosts.push(body); return reply(201, {job: body.job}); }
  if (path.indexOf("/runs/") === 0 && lostNext) { lostNext = false; return reply(404, {error: "no run x"}); }
  if (init.method === "POST" && path === "/jobs/acme_catalog/accept") { accepts.push(body); return reply(200, {job: "acme_catalog", accepted_versions: [1]}); }
  if (path.indexOf("/runs/") === 0 && acceptNext) { acceptNext = false; return reply(200, {state: "done", result: {status: "reused", rows: 600, notes: ["Values moved since this mapping was made (price: median value is 7388.75, was 738.875)."], values_moved: ["price: median value is 7388.75, was 738.875"], can_accept: true}}); }
  if (path === "/sample-catalog.csv") return {status: 200, headers: {get: (h) => (h === "Content-Disposition" ? 'attachment; filename="sample-catalog-v2.csv"' : "text/csv")}, blob: async () => ({size: 3000000})};
  if (path === "/runs/r3") return reply(200, {state: "done", result: {status: "matched", version: 3, rows: 0, seconds: 5.2, model_seconds: 4, model_calls: 3, cost_usd: 0.0091, notes: [], problems: ["price: 3 invalid"],
    columns: {catalog: ["sku", "preis", "farbe"]}, unmapped: ["gtin", "size"],
    mapping: [{field: "id", how: 'from the column "sku" of catalog', source: {feed: "catalog", column: "sku"}, pinned: false, required: true, fill: 1, valid: 1},
              {field: "price", how: "from preis", source: {feed: "catalog", column: "preis"}, pinned: false, required: false, fill: 0.97, valid: 0.9}],
    preview: {columns: ["id", "price"], rows: [["A-1", "9.90 EUR"], ["A-2", null]]}}});
  if (path === "/runs/r7" || path === "/runs/r8") return reply(200, {state: "done", result: {status: "matched", version: path === "/runs/r7" ? 7 : 8, rows: 0, notes: [], problems: [], columns: {catalog: ["sku", "preis", "farbe"], stock: ["item_id", "qty"]}, unmapped: ["gtin"],
    mapping: [{field: "id", how: 'from the column "sku" of catalog', source: {feed: "catalog", column: "sku"}, pinned: false, required: true, fill: 1, valid: 1},
              {field: "color", how: path === "/runs/r8" ? 'from the column "farbe" of catalog' : "from nothing", source: {feed: "catalog", column: "farbe"}, pinned: path === "/runs/r8", required: false, fill: 1, valid: 1}],
    preview: {columns: ["id"], rows: [["A-1"]]}}});
  if (path === "/runs/r10") return reply(200, {state: "done", result: {status: "needs_review", version: 9, rows: 0, notes: [], problems: ["price: valid rate 0.00"], columns: {catalog: ["sku"]}, unmapped: [],
    mapping: [{field: "price", how: "from sku (your change)", source: {feed: "catalog", column: "sku"}, pinned: true, required: true, fill: 1, valid: 0}]}});
  if (path.indexOf("/jobs/acme_catalog/pins/") === 0) { pinCalls.push({method: init.method, path, body}); return reply(200, {field: path.split("/").pop(), pinned: "x"}); }
  if (path === "/runs/r5") return reply(200, {state: "done", result: {status: "matched", version: 5, rows: 0, notes: [], problems: [], mapping: [], preview: {columns: [], rows: []}}});
  if (path.indexOf("/runs/") === 0) {
    const first = path === "/runs/r1";
    return reply(200, {state: "done", result: first ? {status: "needs_match", rows: 0, notes: ["The columns differ.", 'Column "price_eur" is not in this file.']}
                                                    : {status: "locked_new", rows: 600, seconds: 4.2, model_seconds: 3, model_calls: 2, cost_usd: 0.0123, notes: [], report: "r.report.json"}});
  }
  if (path === "/usage") return reply(200, {customer: "acme", plan: "free", remaining: {}});
  if (path === "/jobs") return reply(200, {jobs: [{job: "acme_catalog", schema: "google_merchant_product", reads_uploads: {catalog: "sample-catalog-v1.csv"}}]});
  if (path === "/outputs") return reply(200, {outputs: []});
  if (path === "/uploads") return reply(200, {uploads: [...puts.map((p) => ({name: p.slice(9), bytes: 10, modified: "2026-12-02T12:00:00+00:00", expires: "2026-12-03T12:00:00+00:00"})), {name: "sample-catalog-v1.csv", bytes: 3688087, modified: "2026-12-02T11:04:00+00:00", expires: "2026-12-03T11:04:00+00:00"},
                                                          {name: "sample-catalog-v2-changed.csv", bytes: 3765765, modified: "2026-12-02T13:44:00+00:00", expires: "2026-12-03T13:44:00+00:00"},
                                                          {name: "example_columns.csv", bytes: 900, modified: "2026-12-02T14:00:00+00:00", expires: "2026-12-03T14:00:00+00:00"}]});
  if (path === "/outputs/r.report.json") return {status: 200, headers: {get: () => "application/octet-stream"}, text: async () => JSON.stringify(REPORT)};
  if (path === "/schemas") return reply(200, {schemas: []});
  return reply(404, {error: "no route " + path});
};
eval(fs.readFileSync("transformer/web/app.js", "utf8"));
const E = (id) => document.getElementById(id);
const tick = () => new Promise((r) => realSetTimeout(r, 20));
(async () => {
  await tick();
  E("job").value = "acme_catalog";
  E("job").listeners.change(); await tick();
  const pick = () => E("run-files").children.find((c) => c.children.length);
  const out = {startHidden: E("rematch").hidden,
               choice: {options: pick().children.map((o) => o.value), chosen: pick().value, label: E("run-files").children[0].textContent}};
  const valuesOf = (id) => E(id).children.map((o) => o.value);
  out.jobFilesBefore = {first: valuesOf("nj-file"), chosen: E("nj-file").value, second: valuesOf("nj-file2"), secondChosen: E("nj-file2").value};
  E("file").files = [{name: "new-file.csv", size: 3688087}];  // no name to type: the file is stored under its own name
  E("send").listeners.click(); await tick();  // the person sends a file: it becomes the file the run reads, although it is not the newest
  out.afterSend = {chosen: pick().value, msg: E("send-msg").textContent, put: puts[0], jobFile: E("nj-file").value};
  E("run").listeners.click(); await tick();
  out.reportBefore = E("report-box").hidden;
  out.first = {post: posts[0], msg: E("run-msg").textContent, rematchHidden: E("rematch").hidden, runEnabled: !E("run").disabled, acceptHidden: E("accept").hidden};
  E("rematch").listeners.click(); await tick();
  out.second = {post: posts[1], msg: E("run-msg").textContent, rematchHidden: E("rematch").hidden};
  out.afterRematch = {matchHidden: E("match-box").hidden};
  E("run").listeners.click(); await tick();  // the third run: the service says a new mapping waits for approval
  out.matched = {post: posts[2], rematchHidden: E("rematch").hidden, msg: E("run-msg").textContent, boxHidden: E("match-box").hidden, title: E("match-title").textContent,
                 tables: E("match-body").children.filter((c) => c.id === "table").map((t) => t.children.map((tr) => tr.children.map((td) => td.textContent))),
                 paragraphs: E("match-body").children.filter((c) => c.id === "p").map((c) => c.textContent)};
  E("run").listeners.click(); await tick();  // the fourth: Run is the approval
  out.approved = {post: posts[3], matchHidden: E("match-box").hidden, msg: E("run-msg").textContent};
  E("run").listeners.click(); await tick();  // a fifth run waits for approval again ...
  E("job").listeners.change(); await tick();  // ... but the person picks a job again: the waiting mapping is forgotten
  out.changed = {matchHidden: E("match-box").hidden};
  E("run").listeners.click(); await tick();
  out.afterChange = {post: posts[5]};
  E("run").listeners.click(); await tick();  // a matched mapping with columns to choose from
  const rowOf = (field) => E("match-body").children.filter((c) => c.id === "table")[0].children.filter((tr) => tr.children[0] && tr.children[0].textContent === field)[0];
  const select = rowOf("color").children[4].children[0];
  out.choices = {options: select.children.map((o) => [o.value, o.textContent]), tableCount: E("match-body").children.filter((c) => c.id === "table").length,
                 addRow: E("match-body").children.filter((c) => c.id === "p").map((c) => c.children.length)};
  select.value = "catalog\tfarbe"; select.listeners.change(); await tick();  // the person picks the column for a field
  const undo = rowOf("color").children[4].children.filter((c) => c.id === "button")[0];
  out.edit = {pin: pinCalls[0], post: posts[7], posts: posts.length, undoButton: !!undo, how: rowOf("color").children[1].textContent};
  undo.listeners.click(); await tick();  // and takes it back
  out.undone = {pin: pinCalls[1], posts: posts.length};
  out.choices.requiredHasEmpty = rowOf("id").children[4].children[0].children.some((o) => o.value === "empty");
  E("run").listeners.click(); await tick();  // a mapping that fails its checks: shown, with the change to undo, and nothing to approve
  out.notGood = {title: E("match-title").textContent, msg: E("run-msg").textContent, undo: !!rowOf("price").children[4].children.filter((c) => c.id === "button")[0], rematchHidden: E("rematch").hidden};
  failNext = true;
  E("run").listeners.click(); await tick();  // the service restarts under the request: 502
  out.failed = {msg: E("run-msg").textContent, rematchHidden: E("rematch").hidden, runEnabled: !E("run").disabled};
  lostNext = true;
  E("run").listeners.click(); await tick();  // the run started, then the service restarted: asking for it finds nothing
  out.lost = {msg: E("run-msg").textContent, rematchHidden: E("rematch").hidden};
  E("run").listeners.click(); await tick();
  out.afterNotGood = {post: posts[posts.length - 1]};
  out.report = {boxHidden: E("report-box").hidden, paragraphs: E("report-body").children.filter((c) => c.id === "p").map((c) => c.textContent),
                rows: E("report-body").children.filter((c) => c.id === "table")[0].children.length};
  E("nj-name").value = "mine"; E("nj-file2").value = "sample-catalog-v2-changed.csv";
  E("nj-make").listeners.click(); await tick();  // a new job reads files chosen from the uploaded ones
  out.madeJob = {post: jobPosts[0], msg: E("nj-msg").textContent};
  E("file").files = [{name: "new-file.csv", size: 10}];
  E("send").listeners.click(); await tick();  // the same name again: it gets a number, the first file stays
  out.again = {put: puts[puts.length - 1], msg: E("send-msg").textContent};
  E("job").value = "acme_catalog"; E("job").hidden = false;
  E("job").listeners.change(); await tick();
  acceptNext = true;
  E("run").listeners.click(); await tick();  // the saved mapping ran although values moved, and the person can say they are right
  out.moved = {acceptHidden: E("accept").hidden, msg: E("run-msg").textContent};
  E("accept").listeners.click(); await tick();
  out.accepted = {calls: accepts.length, acceptHidden: E("accept").hidden, msg: E("run-msg").textContent};
  E("file").files = [{name: "!!!", size: 10}];
  E("send").listeners.click(); await tick();  // a name the service cannot keep at all: said, not sent
  out.badName = {msg: E("send-msg").textContent, puts: puts.length};
  const putsBefore = puts.length;
  E("use-sample").listeners.click(); await tick();  // the sample: fetched and uploaded under its own name
  out.sample = {put: puts[puts.length - 1], added: puts.length - putsBefore, msg: E("send-msg").textContent, enabled: !E("use-sample").disabled && !E("send").disabled};
  E("use-sample").listeners.click(); await tick();  // again: it is held already, so it is used as it is and nothing is uploaded or numbered
  out.sampleAgain = {added: puts.length - putsBefore, msg: E("send-msg").textContent};
  const hint = E("run-files").children.filter((c) => c.className === "hint" && c.children.length)[0];
  out.mergeHint = {text: hint && hint.textContent, button: hint && hint.children[0].textContent};
  E("nj-schema").children.push({value: "", children: [{value: "ga4_event"}, {value: "google_merchant_product"}]});  // the form lists the schemas in groups; the harness's service has none, so a group is added
  hint.children[0].listeners.click();  // "Merge with a second file": the form opens with this job's file, and the second dropdown is next
  out.mergeForm = {open: E("new-job").open, focused: E("nj-file2").focused === true, schema: E("nj-schema").value, file: E("nj-file").value, chosen: E("run-files").children.filter((c) => c.children.length > 5)[0].value};
  process.stdout.write(JSON.stringify(out));
})();
"""


class TestThePageOffersMatchAgain(ApiBase):
    """The page as a visitor gets it from the server: the button is in the served HTML, the served script is the one that uses it, and every element the script
    looks up is in the page (a script that looks up a missing element stops at once, and the buttons do nothing)."""

    def fetch(self, path):
        import urllib.request
        with urllib.request.urlopen(self.base + path) as r:
            return r.read().decode()

    def test_the_served_page_has_the_button_hidden_and_loads_the_script_that_uses_it(self):
        import re
        html, js = self.fetch("/"), self.fetch("/app.js")
        self.assertRegex(html, r'<button id="rematch"[^>]*\bhidden\b')
        self.assertIn('<div id="run-files">', html)
        self.assertRegex(html, r'<details id="report-box" hidden>')
        self.assertRegex(html, r'<details id="new-job" hidden open>')  # the form with the second file is open: it is where two files are merged
        self.assertIn('<label for="nj-file2">Merge with ', html)
        self.assertEqual(re.findall(r'<script[^>]*\bsrc="([^"]*)"', html), ["/app.js"])
        self.assertIn('$("rematch").addEventListener("click", () => run(true))', js)
        self.assertIn('$("run").addEventListener("click", () => run(false))', js)  # a click handler that passed the click itself would read as "match again"
        self.assertEqual(set(re.findall(r'\$\("([\w-]+)"\)', js)) - set(re.findall(r'id="([\w-]+)"', html)), set())


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class TestThePageWhenTheFileDoesNotFit(unittest.TestCase):
    """The upload page's own script, run against a stand-in for the browser and the service: Run asks, the answer says what differs and offers Match again, and
    the button sends the second request with rematch."""

    @classmethod
    def setUpClass(cls):
        done = subprocess.run([shutil.which("node"), "-e", PAGE_HARNESS], cwd=ROOT, capture_output=True, text=True, timeout=30)
        assert done.returncode == 0, done.stderr
        cls.out = json.loads(done.stdout)

    def test_run_sends_no_rematch_shows_what_differs_and_offers_match_again(self):
        first = self.out["first"]
        self.assertTrue(self.out["startHidden"] is False)  # the page's own HTML hides it; the harness does not read the HTML, the served-page test above does
        self.assertEqual(first["post"], {"files": {"catalog": "new-file.csv"}, "review": True})  # no rematch key: the file that was chosen, and a mapping that has to be made waits for a look
        self.assertTrue(first["msg"].startswith("Nothing was run. The columns differ."))
        self.assertIn('Column "price_eur"', first["msg"])
        self.assertFalse(first["rematchHidden"])
        self.assertTrue(first["runEnabled"])

    def test_a_run_on_moved_values_offers_to_accept_them_and_a_normal_run_does_not(self):
        self.assertTrue(self.out["first"]["acceptHidden"])
        self.assertFalse(self.out["moved"]["acceptHidden"])
        self.assertIn("Values moved since this mapping was made", self.out["moved"]["msg"])  # the notes are in the line the person reads
        self.assertEqual((self.out["accepted"]["calls"], self.out["accepted"]["acceptHidden"]), (1, True))
        self.assertTrue(self.out["accepted"]["msg"].startswith("Accepted."))

    def test_a_run_reads_the_file_that_was_chosen_for_it_not_the_name_the_job_was_made_with(self):
        choice = self.out["choice"]
        self.assertEqual(choice["options"], ["example_columns.csv", "sample-catalog-v2-changed.csv", "sample-catalog-v1.csv"])  # newest first: every upload is offered
        self.assertEqual(choice["chosen"], "sample-catalog-v2-changed.csv")  # nothing sent in this visit: the newest file, not the job's old one and not an example_ file
        self.assertIn("job made with sample-catalog-v1.csv", choice["label"])
        self.assertEqual(self.out["afterSend"]["chosen"], "new-file.csv")  # a file just sent is the one the next run reads, even if it is not the newest
        self.assertEqual(self.out["first"]["post"], {"files": {"catalog": "new-file.csv"}, "review": True})

    def test_a_file_is_uploaded_under_its_own_name_and_a_new_job_chooses_among_the_uploaded_files(self):
        self.assertEqual(self.out["afterSend"]["put"], "/uploads/new-file.csv")  # no name field: the name comes from the file
        self.assertEqual(self.out["afterSend"]["msg"], "Uploaded as new-file.csv. Next, in step 2: choose the job and press Run.")  # it says what comes next
        before = self.out["jobFilesBefore"]
        self.assertEqual(before["first"], ["sample-catalog-v2-changed.csv", "sample-catalog-v1.csv"])  # example_ files are not data; newest first
        self.assertEqual(before["chosen"], "sample-catalog-v2-changed.csv")
        self.assertEqual(before["second"], ["", "sample-catalog-v2-changed.csv", "sample-catalog-v1.csv"])  # the second file is optional
        self.assertEqual(before["secondChosen"], "")
        self.assertEqual(self.out["afterSend"]["jobFile"], "new-file.csv")  # the file just uploaded is the one a new job offers
        self.assertEqual(self.out["madeJob"]["post"], {"job": "mine", "schema": "", "sources": {"new-file": "new-file.csv", "sample-catalog-v2-changed": "sample-catalog-v2-changed.csv"}})  # a feed is named after its file
        self.assertTrue(self.out["madeJob"]["msg"].endswith("Press Run."))
        self.assertEqual(self.out["badName"]["puts"], 2)  # the unusable name was refused before anything was uploaded
        self.assertIn("Rename the file", self.out["badName"]["msg"])

    def test_a_job_that_reads_one_file_leads_to_the_form_where_a_second_file_is_chosen(self):
        self.assertEqual(self.out["mergeHint"]["button"], "Merge with a second file")
        self.assertIn("reads one file", self.out["mergeHint"]["text"])
        form = self.out["mergeForm"]
        self.assertTrue(form["open"] and form["focused"])  # the form is open and the second dropdown has the focus
        self.assertEqual(form["schema"], "google_merchant_product")  # the job's own result is chosen already
        self.assertEqual(form["file"], form["chosen"])  # and the file the run would read

    def test_a_file_with_a_name_that_is_held_already_gets_a_number_and_nothing_is_overwritten(self):
        self.assertEqual(self.out["again"]["put"], "/uploads/new-file_2.csv")
        self.assertTrue(self.out["again"]["msg"].startswith("Uploaded as new-file_2.csv. A file called new-file.csv is already there; delete that one first if you want to replace it."))

    def test_the_sample_buttons_upload_the_sample_once_under_its_own_name(self):
        self.assertEqual((self.out["sample"]["put"], self.out["sample"]["added"]), ("/uploads/sample-catalog-v2.csv", 1))
        self.assertTrue(self.out["sample"]["msg"].startswith("Uploaded as sample-catalog-v2.csv."))
        self.assertTrue(self.out["sample"]["enabled"])  # the buttons are usable again
        self.assertEqual(self.out["sampleAgain"]["added"], 1)  # no second upload and no sample-catalog-v2_2.csv
        self.assertTrue(self.out["sampleAgain"]["msg"].startswith("sample-catalog-v2.csv is already uploaded."))

    def test_a_free_name_is_found_before_the_extension_and_within_the_length_the_service_accepts(self):
        free = lambda name, taken: json.loads(subprocess.run([shutil.which("node"), "-e", f"const a=require('./transformer/web/app.js');process.stdout.write(JSON.stringify(a.freeNameFor({json.dumps(name)},{json.dumps(taken)})))"], cwd=ROOT, capture_output=True, text=True).stdout)
        self.assertEqual(free("c.csv", []), "c.csv")
        self.assertEqual(free("c.csv", ["c.csv"]), "c_2.csv")
        self.assertEqual(free("c.csv", ["c.csv", "c_2.csv"]), "c_3.csv")
        self.assertEqual(free("c.csv.gz", ["c.csv.gz"]), "c_2.csv.gz")
        self.assertEqual(free("data", ["data"]), "data_2")
        long = free("x" * 98 + ".csv", ["x" * 98 + ".csv"])
        self.assertEqual((len(long), long.endswith("_2.csv")), (100, True))

    def test_a_mapping_made_for_review_is_shown_with_its_sample_checks_and_rows_and_the_next_run_approves_it(self):
        m = self.out["matched"]
        self.assertTrue(self.out["afterRematch"]["matchHidden"])  # a run that went through shows no mapping to approve
        self.assertEqual(m["post"], {"files": {"catalog": "new-file.csv"}, "review": True})  # nothing to approve yet
        self.assertFalse(m["boxHidden"])
        self.assertFalse(m["rematchHidden"])  # the panel offers Match again: the way out when the mapping is not right
        self.assertEqual(m["title"], "Mapping waiting for your approval (version 3)")
        self.assertTrue(m["msg"].startswith("Mapping ready (version 3) in 5 s (4 s waiting for the model). Model: 3 calls, $0.0091. Nothing is written yet"))
        fields, preview = m["tables"]
        self.assertEqual(fields[1:], [["id", 'from the column "sku" of catalog', "100%", "100%", ""], ["price", "from preis", "97%", "90%", ""]])
        self.assertEqual(preview, [["id", "price"], ["A-1", "9.90 EUR"], ["A-2", ""]])
        self.assertIn("Problem: price: 3 invalid", m["paragraphs"])
        self.assertEqual(self.out["approved"]["post"], {"files": {"catalog": "new-file.csv"}, "review": True, "approve": 3})  # Run on a waiting mapping is its approval
        self.assertTrue(self.out["approved"]["matchHidden"])  # and the panel goes once the file is made
        self.assertTrue(self.out["changed"]["matchHidden"])  # choosing a job again forgets the waiting mapping ...
        self.assertEqual(self.out["afterChange"]["post"], {"files": {"catalog": "new-file.csv"}, "review": True})  # ... so the next Run approves nothing

    def test_a_field_can_be_filled_from_another_column_from_the_panel_and_the_change_can_be_undone(self):
        c = self.out["choices"]
        self.assertEqual(c["options"], [["", "Fill it from ..."], ["catalog\tsku", "catalog: sku"], ["catalog\tpreis", "catalog: preis"], ["catalog\tfarbe", "catalog: farbe"], ["empty", "(leave this field empty)"]])  # the columns of the file the field comes from, not of the other one, and empty for an optional field
        self.assertEqual(c["tableCount"], 2)  # the mapping and the preview
        self.assertEqual(c["addRow"].count(3), 1)  # one line to add a field that is empty (its text and three controls: field, column, button)
        ch = self.out["edit"]
        self.assertEqual(ch["pin"], {"method": "PUT", "path": "/jobs/acme_catalog/pins/color", "body": {"feed": "catalog", "column": "farbe"}})  # a feed and a column, nothing else
        self.assertEqual(ch["post"], {"files": {"catalog": "new-file.csv"}, "review": True})  # the next run is a review: it approves nothing, although a mapping was waiting
        self.assertTrue(ch["undoButton"])  # a field that came from the person's change can be given back
        self.assertIn("(your change)", ch["how"])
        self.assertEqual(self.out["undone"]["pin"]["method"], "DELETE")
        self.assertEqual(self.out["undone"]["pin"]["path"], "/jobs/acme_catalog/pins/color")
        self.assertEqual(self.out["undone"]["posts"], ch["posts"] + 1)  # and the mapping is made again
        self.assertFalse(c["requiredHasEmpty"])  # a required field cannot be left empty
        ng = self.out["notGood"]
        self.assertEqual(ng["title"], "This mapping does not pass its checks yet (version 9)")
        self.assertTrue(ng["msg"].startswith("This mapping does not pass its checks yet (version 9)"))
        self.assertTrue(ng["undo"])  # the change that broke it can be taken back from the panel
        self.assertFalse(ng["rematchHidden"])
        failed = self.out["failed"]
        self.assertIn("restarting", failed["msg"])  # the person is told what happened, not "an error (502)"
        self.assertFalse(failed["rematchHidden"])  # and the button they were about to press is still there
        self.assertTrue(failed["runEnabled"])
        self.assertIn("restarted while it was running", self.out["lost"]["msg"])
        self.assertFalse(self.out["lost"]["rematchHidden"])
        self.assertEqual(self.out["afterNotGood"]["post"], {"files": {"catalog": "new-file.csv"}, "review": True})  # nothing to approve: Run makes a new review

    def test_the_report_of_a_run_is_shown_after_it_with_a_row_for_every_field(self):
        self.assertTrue(self.out["reportBefore"])
        report = self.out["report"]
        self.assertFalse(report["boxHidden"])
        text = " ".join(report["paragraphs"])
        self.assertIn("Job acme_catalog, mapping version 2", text)
        self.assertIn("Read sample-catalog-v2-changed.csv (as catalog)", text)
        self.assertIn("600 rows in, 600 rows out", text)
        self.assertIn("color was used (checked on 12 cases, 100% right)", text)
        self.assertIn("material was not used: precision 0.50 < 0.9", text)
        self.assertEqual(report["rows"], 3)  # the heading and the two fields

    def test_match_again_sends_rematch_and_the_button_goes_away_when_the_run_went_through(self):
        second = self.out["second"]
        self.assertEqual(second["post"], {"rematch": True, "files": {"catalog": "new-file.csv"}, "review": True})  # Match again reads the same file
        self.assertTrue(second["rematchHidden"])
        self.assertEqual(second["msg"], "Done: locked_new, 600 rows in 4 s (3 s waiting for the model). Model: 2 calls, $0.0123.")


class TestMatchAgainOverHttp(ApiBase):
    def test_the_run_call_takes_rematch_as_true_or_false_only_and_hands_it_on(self):
        seen = []
        original = self.svc.start_run
        self.svc.start_run = lambda job, **kw: seen.append(kw) or original(job, **kw)
        self.assertEqual(self.call("POST", "/jobs/acme_catalog/run", {"rematch": "yes"}, token=self.ACME)[0], 400)
        for body in ({"rematch": True}, {}):
            status, answer = self.call("POST", "/jobs/acme_catalog/run", body, token=self.ACME)
            self.assertEqual(status, 202)
            while self.svc.run_state(answer["run_id"])["state"] == "running":  # one run of a customer at a time, and none left running when the folders go
                time.sleep(0.05)
        self.assertEqual([kw["rematch"] for kw in seen], [True, False])


if __name__ == "__main__":
    unittest.main()
