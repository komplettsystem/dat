"""The loop: propose once, validate, repair, then lock the result so later files need no model call."""
import json
import traceback
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from . import classify as classify_mod
from . import drift, keys, mappings, structure
from .brain import Brain, LLMOutputError
from .config import Config
from .llm import LLM, BudgetExceeded, CountingLLM, ModelAnswerError
from .masking import PEOPLE_FEED, masker
from .plans import PlanLimit
from .sampling import Sample, draw_sample
from .sources import Source, profile_source
from .store import Store, fingerprint
from .schemas import Spec
from . import sinks
from .sources import read_rows
from .storage import Storage
from .transform import MappingError, RunStats, run, validate_mapping
from .validate import Report, is_filled, redact_problem, validate

EPS = 1e-9


@dataclass
class Attempt:
    mapping: dict
    report: Report
    sample: Sample


@dataclass
class Result:
    status: str  # reused | locked_new | kept_current | needs_review | needs_match | matched | error (needs_match: the file's columns do not fit the saved mapping, nothing was run; matched: a new mapping was made for review, it is saved but not locked and nothing was written)
    vertical: str = ""
    version: int | None = None
    llm_calls: int = 0
    cost_usd: float = 0.0
    iterations: list[dict] = field(default_factory=list)
    stopped: str = ""
    report: Report | None = None
    review_path: Path | None = None
    output_path: str | None = None
    rows_out: int = 0
    enrichment: dict = field(default_factory=dict)  # field -> what enrichment did and how precise it was
    extension_counts: dict = field(default_factory=dict)  # 'field:action' -> rows in the output
    merge: dict | None = None  # rows, unmatched and duplicate keys of the join, when two sources were merged
    flags_considered: list = field(default_factory=list)  # ids of open consumer flags the model had in view
    flag_findings: dict = field(default_factory=dict)  # flag id -> what the model said about that field when it reviewed
    error: str = ""
    preview: dict | None = None  # status matched: the first rows of the result, {columns, rows}, for the person who approves; never stored
    field_checks: dict = field(default_factory=dict)  # status matched: per mapped field the share of the sample that is filled and valid
    field_stats: dict = field(default_factory=dict)  # output column -> rows in which it has a value
    mapping_detail: list = field(default_factory=list)  # status matched or needs_review: per field {field, how, source {feed, column} or None, pinned, required, fill, valid}
    source_columns: dict = field(default_factory=dict)  # feed -> the column names of its file (names only), so a person can pick another column for a field
    unmapped: list = field(default_factory=list)  # target fields the mapping leaves empty
    mapping_lines: dict = field(default_factory=dict)  # target field -> the mapping for it in plain words (enrichment rules included), for the report
    notes: list = field(default_factory=list)  # plain sentences for the customer: what was adapted, what was left out, what to do next
    structure: dict | None = None  # how a new file differs from the one the mapping was made for (status needs_match)
    budget_stopped: bool = False  # the run stopped because the cost or call limit was reached
    values_moved: list = field(default_factory=list)  # what moved against the profile taken when the mapping was locked (plain lines), when the saved mapping kept running anyway
    can_accept: bool = False  # the moved values can be accepted as the new normal (no field fails its checks)


PREVIEW_ROWS = 10  # rows of the result shown to the person who approves a mapping


class Engine:
    def __init__(self, llm: LLM, cfg: Config, store: Store, out_dir: str | Path, storage: Storage | None = None, flags=None, rematch: bool = False, review: bool = False, approve: int | None = None, scope: str | None = None, out_stem: str | None = None, job: str | None = None):
        self.llm = CountingLLM(llm)
        self.brain = Brain(self.llm)
        self.out_stem = out_stem  # the name of the result file, when the caller has settled it; otherwise it is named after the first input file, or the schema
        self.job = job  # the job this run is for: flags filed for another job of the same customer and layout are not looked at
        self.cfg, self.store, self.out_dir = cfg, store, str(out_dir)  # out_dir is a path or a URI such as s3://bucket/out
        self.storage = storage or Storage(cfg.storage_options)
        self.flags = flags  # a FlagStore, or None
        self._flags: list = []
        self.scope = scope  # where this job's mappings are kept in the store: customer/job/schema; without it customer/schema (an explicit run without a job)
        self.review = review  # a new or changed mapping is saved but not locked and no output is written: a person looks at it first
        self.approve = approve  # the version of such a mapping the person approved: it is locked and the output is written
        self.rematch = rematch  # the customer said: fit the mapping to this file, even though its columns differ from the saved one
        self._notes: list = []
        self._columns: dict = {}
        self._overridden: dict = {}  # field -> what it was before a pin of the person replaced it (None: it was not filled), so undoing the pin can give it back
        self._kept_enrich: dict | None = None  # when a waiting mapping is edited: its text-search rules, kept as they were instead of proposed again
        self._enrichment_summary: dict = {}  # what enrichment did when the mapping in use was made
        self._from = None  # (fingerprint, version) of the earlier mapping this run started from

    # ---- one source set -> one vertical
    def process(self, spec: Spec, sources: dict[str, Source]) -> Result:
        """Open consumer flags for this customer and schema are shown to the model whenever it reviews or repairs, and a flag
        nobody has looked at yet stops a locked mapping from being reused blindly."""
        self._flags = self.flags.open_for(spec.rules.customer, spec.schema_id, self.job) if self.flags and self.cfg.flags_enabled else []
        personal = {n for n, f in spec.fields.items() if f.get("personal")} | set(spec.rules.mask_columns)
        if spec.kind == "leads":
            personal.add(PEOPLE_FEED)  # a column called plainly name is a person in a lead feed, a product or an event elsewhere
        self.llm.mask = masker(personal) if self.cfg.mask_samples else None
        try:
            result = self._process(spec, sources)
        finally:
            self.brain.consumer_flags = []
        result.flags_considered = [f.id for f in self._flags]
        if result.report:
            result.flag_findings = {f.id: result.report.fields[f.field].semantic_reason for f in self._flags
                                    if f.field in result.report.fields and result.report.fields[f.field].semantic_reason}
        if self._flags and result.status in ("locked_new", "kept_current") and result.version is not None:
            self.flags.mark_checked(result.flags_considered, result.version)
        return result

    def _process(self, spec: Spec, sources: dict[str, Source]) -> Result:
        calls_before, cost_before = self.llm.calls, self.llm.spent
        self._cost_before = cost_before
        vertical = seed = f"{spec.rules.customer}/{spec.schema_id}"
        scope = self.scope or seed  # the folder of this job's mappings; the fingerprint below keeps its old seed, so moving a mapping between folders never changes it
        profiles = {n: profile_source(s) for n, s in sources.items()}
        self._columns = {n: list(p.columns) for n, p in profiles.items()}  # what the files have, for the pins
        fp = fingerprint(seed, list(profiles.values()))
        locked = self.store.locked(scope, fp)
        self._notes, self._from, self._enrichment_summary, self._kept_enrich, self._overridden = [], None, {}, None, {}
        self._deferred: dict = {}  # field -> a classify pipeline the model wrote into the mapping, for the text-search step
        self._judged: dict = {}  # field -> how many category labels were judged and which were rejected, for the summary of the text search
        self._carry, self._seen, self._subject = None, None, set()  # a recheck of a locked mapping: its text-search rules, what the locked mapping did on this file, the fields the recheck is about
        approved = False
        if self.approve and (not locked or locked[0] != self.approve):  # the person approved a mapping that was made for review: lock it and run with it
            try:
                waiting, wmeta = self.store.load(scope, fp, self.approve)
            except (FileNotFoundError, ValueError):
                waiting, wmeta = None, {}
            if not waiting or not wmeta.get("awaiting_approval"):
                return Result("needs_match", spec.schema_id, notes=[f"There is no mapping waiting for approval for this file (version {self.approve}); it may be for a file with other columns, or already used. "
                                                                    'Match again, check the result, then run.'])
            if wmeta.get("config_hash") != spec.config_hash:  # the result format or the customer's rules changed since: what was checked is not what would run
                return Result("needs_match", spec.schema_id, notes=["The result format or your rules have changed since this mapping was made, so it cannot be approved as it is. Match again, check the result, then run."])
            locked, approved = (self.approve, waiting, wmeta), True  # locked below, once it has passed its checks on this file
        if not locked and self.review and not self.rematch:  # asked for review again while one still waits: show it, do not pay for another
            held = self._waiting(scope, fp, spec)
            if held:
                att = self._evaluate(held[1], spec, sources, review=False)  # structure only, no model call
                if att.report.good:
                    self._notes = ["This mapping was made earlier and is still waiting for your approval; no new one was made."]
                    return self._matched(spec, held[1], held[0], att, held[2].get("enrichment") or {}, calls_before, [])
        earlier = None if locked else self._earlier(scope, fp, profiles)
        if earlier and not self.rematch:
            change = structure.compare(earlier[2], earlier[3], profiles)
            if change.missing:  # a column the saved mapping reads is gone: not certain what is right, so nothing is run and the customer is asked
                return Result("needs_match", spec.schema_id, notes=structure.ask_sentences(change), structure=change.as_dict())
            locked = (earlier[1], earlier[2], earlier[3])  # every column it reads is there: it runs as it is, and is checked like any reused mapping
            self._from = (earlier[0], earlier[1])
            self._notes = structure.unread_sentence(change)
        drift_note = None

        if locked:
            version, mapping, meta = locked
            self._enrichment_summary = meta.get("enrichment") or {}
            if meta.get("config_hash") == spec.config_hash:
                att = self._evaluate(mapping, spec, sources, review=False)  # structure only, no model call
                now = drift.profile(att.sample.rows, spec)
                moved = drift.compare(meta.get("baseline"), now, len(att.sample.rows))
                unseen = [f"consumer flag {f.id} on {f.field}: {f.note}" for f in self._flags if f.checked_version is None]
                if approved and not (att.report.good and not moved):  # it passed when it was made; this file does not: nothing is repaired behind the person's back
                    return Result("needs_match", spec.schema_id, notes=["The mapping you approved does not pass its checks on this file any more. Match again, check the result, then run."])
                if att.report.good and not moved and (approved or not unseen):
                    if approved:
                        self.store.lock(scope, fp, version)
                    return self._finish("locked_new" if approved else "reused", spec, sources, mapping, version, calls_before, att.report, [], "approved" if approved else "locked mapping still valid")
                failing = self._failing(att.report)
                if not unseen:  # a flag is a person asking for a look, so it always gets one; moved values the model already looked at, and could not improve, do not
                    known = self._known(scope, fp, version, now, failing, len(att.sample.rows), moved)
                    if known:
                        self._notes += self._moved_sentence(moved, failing, known["attempts"])
                        result = self._finish("reused" if att.report.good else "kept_current", spec, sources, mapping, version, calls_before, att.report, [], "rechecked earlier, kept as it is")
                        result.values_moved, result.can_accept = moved, not failing
                        return result
                if moved or unseen:
                    drift_note = {"iteration": "drift" if moved else "flags", "problems": moved + unseen}
                self._carry = mapping.get("enrich") or {}  # a rebuilt mapping has no text search: the rules that worked are kept and tested again, the model adds only what is missing
                if self._from is None:
                    self._seen = {"profile": now, "failing": failing, "moved": moved}
                    self._subject = self._subject_of(moved, failing)
            if meta.get("config_hash") != spec.config_hash and meta.get("base_hash") and meta.get("base_hash") == spec.base_hash:
                self._kept_enrich = {f: e for f, e in mapping.get("enrich", {}).items() if f not in spec.rules.pins}  # only the person's pins changed: no new text search is asked for
                self._enrichment_summary = {f: s for f, s in (meta.get("enrichment") or {}).items() if f in self._kept_enrich or f not in spec.rules.pins}
            # the data drifted, or a person changed the schema or the customer rules: improve from the locked mapping
            template = dict(mapping, merge=spec.rules.merge) if spec.rules.merge else mapping
            start = self._build(spec, sources, self._unpinned(mapping["fields"], meta, spec), template)
        else:
            version, start = None, None
            drafted = self._waiting(scope, fp, spec, same_settings=False) if self.review and not self.rematch else None
            if drafted:  # settings changed since the draft was made (a pin, a rule): the person is editing it, so start from it, not from nothing
                try:
                    start = self._build(spec, sources, self._unpinned(drafted[1]["fields"], drafted[2], spec), drafted[1])
                    version = drafted[0]
                    if drafted[2].get("base_hash") and drafted[2].get("base_hash") == spec.base_hash:  # only the person's pins changed: the text search it had still stands
                        self._kept_enrich = {f: e for f, e in drafted[1].get("enrich", {}).items() if f not in spec.rules.pins}  # a field the person has now chosen is not also searched for in the text
                        self._enrichment_summary = {f: s for f, s in (drafted[2].get("enrichment") or {}).items() if f in self._kept_enrich or f not in spec.rules.pins}
                    self._notes.append("Your change is applied to the mapping that was waiting; everything else in it stays as it was.")
                except MappingError:
                    start = None
            start = start or (self._start_from(spec, sources, profiles, earlier) if earlier else None) or self._propose(spec, sources, profiles)

        iterations, signed, best, stopped = ([drift_note] if drift_note else []), None, None, ""
        current = start
        for i in range(self.cfg.max_iterations + 1):
            att = self._evaluate(current, spec, sources, review=True)
            iterations.append({"iteration": i, "score": round(att.report.score, 4), "good": att.report.good,
                               "problems": att.report.problems})
            if att.report.good:
                signed = att
                break
            if best is None or att.report.score > best.report.score + EPS:
                best = att
            else:
                stopped = "no improvement"
                break
            if i == self.cfg.max_iterations:
                stopped = "retry cap reached"
                break
            current = self.brain.repair_mapping(spec, current, att.report.for_prompt(),
                                                [p.for_prompt() for p in profiles.values()],
                                                lambda f, cur=current: self._build(spec, sources, f, cur))

        if signed:
            if self._kept_enrich is not None:  # an edited waiting mapping: nothing new is asked of the model for the text search
                final, enrichment = (dict(signed.mapping, enrich=self._kept_enrich) if self._kept_enrich else signed.mapping), dict(self._enrichment_summary)
            else:
                final, enrichment = self._enrichment(spec, sources, signed, profiles, self._carry)
            final_att = self._evaluate(final, spec, sources, review=False)
            lost = self._lost(spec, final_att, enrichment)
            if lost:
                self._notes.append("The new version would " + ("not be kept, because it would " if not self.review else "") + "stop filling fields the saved version fills: " + "; ".join(lost) + ".")
            if lost and not self.review:  # a recheck may improve a mapping, never make it quietly poorer; the saved version keeps running and the person is told
                best, stopped, signed = signed, "the new version would lose: " + "; ".join(lost), None
        if signed:
            meta = {"score": signed.report.score, "parent": version, "iterations": len(iterations), "config_hash": spec.config_hash,
                    "baseline": drift.profile(final_att.sample.rows, spec), "enrichment": enrichment, "structure": structure.snapshot(profiles),
                    "overridden": {f: o for f, o in self._overridden.items() if f in spec.rules.pins}, "base_hash": spec.base_hash}
            if self._from:
                meta["adapted_from"] = {"fingerprint": self._from[0], "version": self._from[1]}
            if self.review:  # saved for a person to look at; locked only when approved
                new_version = self.store.save(scope, fp, final, dict(meta, awaiting_approval=True))
                result = self._matched(spec, final, new_version, final_att, enrichment, calls_before, iterations)
                result.enrichment = enrichment
                return result
            new_version = self.store.save(scope, fp, final, meta)
            self.store.lock(scope, fp, new_version)
            result = self._finish("locked_new", spec, sources, final, new_version, calls_before, signed.report, iterations, "signed off")
            result.enrichment = enrichment
            return result

        review = self.store.write_review(scope, fp, self._review_text(spec, fp, best, iterations, stopped, version, values=False),
                                         self._review_text(spec, fp, best, iterations, stopped, version))
        if locked:
            if self._seen is not None:  # remember it: the same values in the next file are not another reason to ask the model
                earlier_check = self.store.checked(scope, fp)
                attempts = (earlier_check["attempts"] if earlier_check and earlier_check["version"] == version else 0) + 1
                self.store.note_check(scope, fp, version, self._seen["profile"], self._seen["failing"], attempts)
                self._notes += self._moved_sentence(self._seen["moved"], self._seen["failing"], attempts, stopped.startswith("the new version would lose"))
            result = self._finish("kept_current", spec, sources, locked[1], locked[0], calls_before,
                                  best.report, iterations, stopped)
            if self._seen is not None:
                result.values_moved, result.can_accept = self._seen["moved"], not self._seen["failing"]
        else:
            draft = self.store.save(scope, fp, best.mapping, {"score": best.report.score, "draft": True, "config_hash": spec.config_hash, "structure": structure.snapshot(profiles),
                                                                       "overridden": {f: o for f, o in self._overridden.items() if f in spec.rules.pins}, "base_hash": spec.base_hash})
            result = Result("needs_review", vertical, draft, self.llm.calls - calls_before, self.llm.spent - cost_before,
                            iterations, stopped, best.report, notes=list(self._notes))
            if self.review:  # the person is looking: show what the mapping does and what fails, so a change can be made or undone
                self._for_editing(result, spec, best.mapping, {n: {"fill": round(f.fill_rate, 3), "valid": round(f.valid_rate, 3)} for n, f in best.report.fields.items() if f.mapped})
                result.mapping_lines = self._mapping_lines(best.mapping)
        result.review_path = review
        return result

    # ---- several jobs: one failing feed must not fail the batch
    def process_batch(self, jobs: list[tuple[Spec, dict[str, Source]]]) -> list[Result]:
        results = []
        for spec, sources in jobs:
            calls_before, cost_before = self.llm.calls, self.llm.spent
            try:
                results.append(self.process(spec, sources))
            except PlanLimit:
                raise  # a customer's limit is the caller's to report, not a failed run
            except BudgetExceeded:
                results.append(Result("error", spec.schema_id, llm_calls=self.llm.calls - calls_before, cost_usd=self.llm.spent - cost_before,
                                      budget_stopped=True, error=traceback.format_exc()))
            except Exception:
                results.append(Result("error", spec.schema_id, llm_calls=self.llm.calls - calls_before, cost_usd=self.llm.spent - cost_before,
                                      error=traceback.format_exc()))
        return results

    # ---- pieces
    def _build(self, spec, sources, fields: dict, template: dict | None = None) -> dict:
        """Turn the model's fields into a full mapping; the merge key is never the model's job."""
        base = template or self._base(spec, sources)
        later = {f: ops for f, ops in fields.items() if isinstance(ops, list) and any(isinstance(o, dict) and o.get("op") == "classify" for o in ops)}
        if later:  # a category lookup is made after sign-off, from the customer's labels: the field leaves the mapping and goes to the text-search step with the model's own pipeline, instead of being sent back for repair
            fields = {f: ops for f, ops in fields.items() if f not in later}
            self._deferred.update(later)
        pins = self._pins(spec, sources)
        for f in pins:
            self._overridden.setdefault(f, fields.get(f))  # the first time wins: later rounds see the pinned pipeline there
        fields = {**fields, **{f: ops for f, ops in pins.items() if ops}}  # pinned fields are the customer rules', not the model's, to decide
        for f, ops in pins.items():
            if not ops:  # pinned to empty: the customer wants that field left empty
                fields.pop(f, None)
        mapping = {"vertical": base["vertical"], "sources": base["sources"], "merge": base.get("merge"), "fields": fields}
        return validate_mapping(mapping, spec)

    def _unpinned(self, fields: dict, meta: dict, spec) -> dict:
        """The fields of an earlier mapping, with every field whose pin has been undone since put back as it was before that pin (or taken out, if it was not filled)."""
        fields, before = dict(fields), dict(meta.get("overridden") or {})
        for f, original in list(before.items()):
            if f in spec.rules.pins:
                continue
            if original is None:
                fields.pop(f, None)
            else:
                fields[f] = original
            del before[f]
        self._overridden = before
        return fields

    def _pins(self, spec, sources) -> dict:
        """The pins that can be applied to these files: one that reads a column this file does not have is left out, with a note, instead of failing the run."""
        present = {(n, c) for n, s in sources.items() for c in (self._columns.get(n) or [])}
        usable = {}
        for field_name, ops in spec.rules.pins.items():
            missing = sorted(c for (n, c) in structure.reads(ops, list(sources)) if self._columns and (n, c) not in present)
            if missing:
                note = f'Your change for "{field_name}" was not applied: this file has no column {", ".join(chr(34) + c + chr(34) for c in missing)}.'
                if note not in self._notes:
                    self._notes.append(note)
            else:
                usable[field_name] = ops
        return usable

    def _base(self, spec, sources) -> dict:
        names = list(sources)
        base = {"vertical": spec.vertical, "sources": names, "merge": None}
        if len(names) > 1:
            if len(names) > 2:
                raise ValueError("at most two sources are merged")
            primary, other = names
            profiles = {n: profile_source(s) for n, s in sources.items()}
            fixed = spec.rules.merge
            if fixed:
                for name, col in fixed["key"].items():
                    if col not in profiles[name].columns:
                        raise ValueError(f"customer rules: merge column {col!r} is not in source {name!r}")
                base["merge"] = fixed
                return base
            cands = keys.candidates(profiles[primary], profiles[other])
            if not cands or cands[0].score < 0.5:
                raise keys.NoMergeKey(f"no usable merge key between {primary!r} and {other!r}")
            pick = cands[0] if keys.is_clear(cands) else self.brain.choose_merge_key(cands)
            base["merge"] = {"primary": primary, "key": {primary: pick.primary_col, other: pick.secondary_col}, "how": "left"}
        return base

    @staticmethod
    def _mapping_lines(mapping: dict) -> dict:
        return {**{k[6:]: v for k, v in mappings.lines(mapping).items() if k.startswith("field ")},
                **{f: mappings.field_line(e["pipeline"]) + " (found in the text)" for f, e in mapping.get("enrich", {}).items()}}

    def _detail(self, spec, mapping: dict, checks: dict | None = None) -> list:
        """The mapping per field for a person who may change it: where each field comes from (a column or not), whether the person pinned it, whether it is required."""
        out = []
        for name, how in self._mapping_lines(mapping).items():
            ops = mapping["fields"].get(name) or mapping.get("enrich", {}).get(name, {}).get("pipeline") or []
            first = ops[0] if ops else {}
            out.append({"field": name, "how": how, "source": {"feed": first["source"], "column": first["name"]} if first.get("op") == "col" else None,
                        "pinned": name in spec.rules.pins, "required": bool(spec.fields.get(name, {}).get("required")), **(checks or {}).get(name, {})})
        return out

    def _for_editing(self, result: Result, spec, mapping: dict, checks: dict | None = None) -> Result:
        shown = {f for f in spec.fields if f in mapping["fields"] or mapping.get("enrich", {}).get(f, {}).get("mode", "off") != "off"}
        result.mapping_detail = self._detail(spec, mapping, checks)
        result.source_columns = dict(self._columns)
        result.unmapped = [f for f in spec.fields if f not in shown]
        return result

    def _matched(self, spec, mapping: dict, version: int, att, enrichment: dict, calls_before: int, iterations: list) -> Result:
        """A mapping that passed its checks but is not locked and has written nothing: what it does in words, how the sample fares, and the first rows."""
        columns = [f for f in spec.fields if f in mapping["fields"] or mapping.get("enrich", {}).get(f, {}).get("mode", "off") != "off"]
        cell = lambda v: v if v is None or isinstance(v, (bool, int, float)) else str(v)[:120]
        rows = [[cell(out.get(c)) for c in columns] for _, out in att.sample.rows[:PREVIEW_ROWS]]
        checks = {n: {"fill": round(f.fill_rate, 3), "valid": round(f.valid_rate, 3)} for n, f in att.report.fields.items() if f.mapped}
        result = Result("matched", spec.schema_id, version, self.llm.calls - calls_before, self.llm.spent - self._cost_before, iterations, "waiting for approval", att.report,
                        enrichment=dict(enrichment), preview={"columns": columns, "rows": rows}, field_checks=checks, notes=list(self._notes),
                        mapping_lines=self._mapping_lines(mapping))
        return self._for_editing(result, spec, mapping, checks)

    def _waiting(self, scope: str, fp: str, spec, same_settings: bool = True):
        """The newest mapping saved for this structure that waits for approval (under the current settings, unless same_settings is False): (version, mapping, meta), or None."""
        for n in sorted(self.store.versions(scope, fp), reverse=True):
            mapping, meta = self.store.load(scope, fp, n)
            if meta.get("awaiting_approval") and (not same_settings or meta.get("config_hash") == spec.config_hash):
                return n, mapping, meta
        return None

    def _earlier(self, scope: str, fp: str, profiles: dict):
        """The locked mapping made for the same feeds under other columns, the latest one: (fingerprint, version, mapping, meta), or None."""
        for found in self.store.earlier_locked(scope, fp):
            if set(found[2].get("sources", [])) == set(profiles) and not found[3].get("draft"):
                return found
        return None

    def _start_from(self, spec, sources, profiles, earlier):
        """Matching again: the earlier mapping minus every field that reads a column this file lacks, so the model only has to do the rest.
        None when nothing is left to start from or the earlier mapping does not fit the schema any more."""
        fp, version, mapping, _ = earlier
        present = {(n, c) for n, p in profiles.items() for c in p.columns}
        merge = mapping.get("merge")
        if merge and any((s, c) not in present for s, c in merge.get("key", {}).items()):
            return None
        kept = {f: ops for f, ops in mapping["fields"].items() if structure.reads(ops, mapping["sources"]) <= present}
        if not kept:
            return None
        try:
            start = self._build(spec, sources, kept, mapping)
        except MappingError:
            return None
        self._from = (fp, version)
        self._notes.append(f"Fitted to this file again, starting from the mapping made for the earlier one: {len(kept)} of its {len(mapping['fields'])} fields could stay as they were.")
        return start

    def _propose(self, spec, sources, profiles) -> dict:
        base = self._base(spec, sources)
        return self.brain.propose_mapping(spec, [p.for_prompt() for p in profiles.values()],
                                          lambda f: self._build(spec, sources, f, base))

    def _subject_of(self, moved: list, failing: list) -> set:
        """The fields a recheck is about, which it may change freely: those whose values moved, those a consumer flagged, and those that fail their checks."""
        return {p.split(":")[0] for p in moved} | {f.field for f in self._flags} | set(failing)

    def _category_ids(self, spec) -> dict:
        """For a customer who wants numeric ids: field -> {full path: id} for the fields that hold a Google product category."""
        if self.cfg.category_as != "id":
            return {}
        return {f: sinks.category_ids(spec.vocabularies[fs["vocabulary"]]) for f, fs in spec.fields.items() if fs.get("vocabulary") == "google_product_category"}

    def _failing(self, report) -> list[str]:
        """The mapped or required fields that miss their threshold."""
        c = self.cfg
        return sorted(n for n, f in report.fields.items() if (f.mapped or f.required) and f.score < (c.field_threshold if f.required else c.optional_threshold))

    def _known(self, scope: str, fp: str, version: int, now: dict, failing: list, n: int, moved: list) -> dict | None:
        """The earlier recheck of this locked version, when it applies to what this file shows: the same failing fields and the same moved values, or it was tried
        `MAX_CHECKS` times already. Then the model is not asked again."""
        if not (failing or moved):
            return None
        seen = self.store.checked(scope, fp)
        if not seen or seen.get("version") != version:
            return None
        same = set(failing) <= set(seen["failing"]) and not drift.compare(seen["profile"], now, n)
        return seen if same or seen["attempts"] >= drift.MAX_CHECKS else None

    @staticmethod
    def _moved_sentence(moved: list, failing: list, attempts: int, declined: bool = False) -> list[str]:
        if failing:
            what = "These fields do not pass their checks on this file: " + ", ".join(failing) + "."
            how = "Change those fields or match again."
        elif moved:
            what = "Values moved since this mapping was made (" + "; ".join(moved[:3]) + ")."
            how = "If the new values are right, accept them and the saved mapping is compared with them from now on."
        else:
            return []
        stop = f" It has been checked {attempts} times, so automatic checks have stopped." if attempts >= drift.MAX_CHECKS else ""
        looked = "The model made a new version, which was not kept (see above)" if declined else "The model looked at the saved mapping and found nothing better"
        return [f"{what} {looked}, so the saved one keeps running as it is and the model is not asked again unless the values move further.{stop} {how}"]

    def _lost(self, spec, final_att, enrichment: dict) -> list[str]:
        """What a new version of a rechecked mapping would stop filling, on this file, that the saved one fills. The fields the recheck was about may change, and so may a
        text search that the quality check measured as too imprecise (its reason is in the report)."""
        if self._seen is None:
            return []
        measured = {f for f, s in enrichment.items() if "precision" in (s.get("dropped") or "")}
        return drift.lost(self._seen["profile"], drift.profile(final_att.sample.rows, spec), self._subject | measured)

    def _enrichment(self, spec, sources, signed: Attempt, profiles, previous: dict | None = None) -> tuple[dict, dict]:
        """After sign-off: find more values in free text and classify categories. The model proposes rules once from
        samples; the rules are locked in the mapping and run without it. Fields whose extractions are not judged
        precise enough are dropped. `previous` are the rules of the locked mapping that is being rechecked: they are kept and judged again on this file, and the
        model is asked only for fields they do not cover, so a recheck cannot lose a text search just because the model proposed something else this time."""
        c, rules, mapping = self.cfg, spec.rules, signed.mapping
        fields = [f for f, fs in spec.fields.items()
                  if f not in c.enrich_exclude and f not in rules.pins and rules.enrichment.get(f) != "off"
                  and "." not in f and "[" not in f
                  and fs["type"] not in ("url", "datetime", "date", "money", "json", "boolean")]
        if not c.enrich_enabled or not fields:
            return mapping, {}
        carried = {f: dict(e) for f, e in (previous or {}).items() if f in fields}
        summary: dict = {f: {"dropped": "this field can no longer be searched in the text"} for f in (previous or {}) if f not in fields}
        deferred = {f: ops for f, ops in self._deferred.items() if f in fields and f not in carried and f not in mapping["fields"]}  # the model has already said how: no second ask
        todo = [f for f in fields if f not in carried and f not in deferred]
        sample = [{"raw": ctx, "provided": {f: out[f] for f in fields if out.get(f) not in (None, "")}}  # empty fields are left out: a big schema has hundreds of them
              for ctx, out in signed.sample.rows[: c.enrich_sample_rows]]

        used = {(op["source"], op["name"]) for ops in mapping["fields"].values() for op in ops if op["op"] == "col"}

        def build(data: dict) -> dict:
            enrich = {}
            for f, pipeline in data.get("enrich", data).items():
                if f not in todo:
                    raise MappingError(f"enrich: {f!r} is not a field that can be enriched ({todo})")
                if (isinstance(pipeline, list) and pipeline and pipeline[0].get("op") == "col"
                        and all(op.get("op") in ("strip", "lower", "upper", "title") for op in pipeline[1:])
                        and (pipeline[0].get("source"), pipeline[0].get("name")) in used):
                    raise MappingError(f"enrich {f!r} only copies column {pipeline[0].get('name')!r}, which is already mapped; "
                                       "propose only values that add information")
                enrich[f] = {"pipeline": pipeline, "mode": rules.enrichment.get(f, c.enrich_policy), "winner": None}
            return validate_mapping(dict(mapping, enrich=enrich), spec, allow_classify=True)["enrich"]

        proposed: dict = {}
        if deferred:
            proposed = validate_mapping(dict(mapping, enrich={f: {"pipeline": ops, "mode": rules.enrichment.get(f, c.enrich_policy), "winner": None} for f, ops in deferred.items()}), spec, allow_classify=True)["enrich"]
        if todo:
            try:
                proposed = {**proposed, **self.brain.propose_enrichment(spec, todo, [p.for_prompt() for p in profiles.values()], sample, build)}
            except (MappingError, LLMOutputError, ModelAnswerError) as e:  # extra values are a bonus: a mapping that is signed off is not thrown away because the model gave no usable proposal for them
                summary["(all fields)"] = {"dropped": f"enrichment skipped, the model gave no usable proposal: {str(e)[:300]}"}
                if not carried:
                    return mapping, summary
        enrich = {**carried, **proposed}
        for f in list(proposed):
            try:
                enrich[f], note = self._resolve_classify(spec, sources, f, enrich[f], self._example_column(mapping))
            except (LLMOutputError, ModelAnswerError) as e:  # extra values are a bonus: a category the model could not be made to classify costs that field, not the run
                note = f"classification failed, the field is left to the customer's own value: {str(e)[:200]}"
            if note:
                summary[f] = {"dropped": note}
                del enrich[f]
        trial = dict(mapping, enrich=enrich)
        att = self._evaluate(trial, spec, sources, review=False)
        strata = self._category_column(mapping, enrich)
        found: dict = {}  # field -> category value -> the values found in that category, in sample order
        for ctx, out in att.sample.rows:
            category = str(ctx.get(strata[0], {}).get(strata[1], "")).strip().lower() if strata else ""
            for f, e in out.get("_extension", {}).items():
                pipe = enrich[f]["pipeline"][0]
                refs = pipe["sources"] if pipe["op"] == "text" else [pipe] if pipe["op"] == "col" else []
                text = " | ".join(str(ctx.get(r["source"], {}).get(r["name"], ""))[:300] for r in refs)
                found.setdefault(f, {}).setdefault(category, []).append({"field": f, "text": text, "provided": e.get("provided"), "suggested": e["suggested"], "action": e["action"]})
        cases, by_field = [], {}
        for f, groups in found.items():
            mine = by_field.setdefault(f, [])
            for case in self._spread(groups, c.enrich_review_cases):
                mine.append(dict(case, id=len(cases)))
                cases.append(mine[-1])
        verdicts: dict = {}
        for i in range(0, len(cases), c.enrich_review_batch):
            verdicts.update(self.brain.review_extractions([{k: v for k, v in x.items() if k != "provided"} for x in cases[i:i + c.enrich_review_batch]]))
        for f in list(enrich):
            mine = [x for x in by_field.get(f, []) if x["id"] in verdicts]  # a case the model left unanswered is not counted for or against the rules
            ok = sum(verdicts[x["id"]] for x in mine)
            precision = ok / len(mine) if mine else None
            summary[f] = {"mode": enrich[f]["mode"], "cases_reviewed": len(mine), "precision": precision, **({"carried_over": True} if f in carried else {}), **self._judged.get(f, {})}
            if precision is None or (precision < c.enrich_min_precision and not enrich[f].get("judged_labels")):  # a category lookup was judged label by label, with the products and the alternatives in view: a reviewer who sees only the label text does not overrule that
                summary[f]["dropped"] = "no extractions found in the sample" if precision is None else f"precision {precision:.2f} < {c.enrich_min_precision}"
                del enrich[f]
        conflicts = [x for x in cases if x["action"] == "kept_provided" and x["field"] in enrich and enrich[x["field"]]["mode"] == "reconcile"]
        if conflicts:
            decided = self.brain.reconcile_conflicts([{k: v for k, v in x.items() if k != "action"} for x in conflicts])
            for f in {x["field"] for x in conflicts}:
                votes = Counter(decided[x["id"]] for x in conflicts if x["field"] == f)
                n = sum(votes.values())
                winner = "suggested" if votes["suggested"] / n >= 0.8 else "provided" if votes["provided"] / n >= 0.8 else "undecided"
                enrich[f]["winner"] = winner
                summary[f]["reconcile"] = {"winner": winner, **dict(votes)}
        return (dict(mapping, enrich=enrich) if enrich else mapping), summary

    @staticmethod
    def _spread(groups: dict, limit: int) -> list:
        """Up to `limit` cases taken one group (customer category) after another, so a rule that works for the titles of one category and fails in another is seen."""
        queues, picked = [list(g) for g in groups.values()], []
        while len(picked) < limit and any(queues):
            for q in queues:
                if q and len(picked) < limit:
                    picked.append(q.pop(0))
        return picked

    @staticmethod
    def _category_column(mapping: dict, enrich: dict) -> tuple | None:
        """The (feed, column) that holds the customer's own product category: the source of a classified category, else of the first mapped category field read straight from a column."""
        for entry in enrich.values():
            pipe = entry["pipeline"]
            if pipe[0]["op"] == "col" and any(op["op"] == "map" for op in pipe[1:]):
                return pipe[0]["source"], pipe[0]["name"]
        for name in ("google_product_category", "fb_product_category", "product_type", "category"):
            pipe = mapping["fields"].get(name)
            if pipe and pipe[0]["op"] == "col":
                return pipe[0]["source"], pipe[0]["name"]
        return None

    @staticmethod
    def _example_column(mapping: dict) -> tuple | None:
        """The (feed, column) that holds a product's title, for example products next to a category label: the first of title, name, product name, description that is read straight from a column."""
        for name in ("title", "name", "product_name", "description"):
            pipe = mapping["fields"].get(name)
            if pipe and pipe[0]["op"] == "col":
                return pipe[0]["source"], pipe[0]["name"]
        return None

    def _resolve_classify(self, spec, sources, field_name: str, entry: dict, example_col: tuple | None = None) -> tuple[dict, str]:
        """Turn a `classify` op into a lookup table: one model pass over the distinct category labels, locked in the mapping. The model sees a few example product titles
        per label, because a label such as "Audio" can be broader than the products in it, and a second look judges every choice once with them."""
        pipe = entry["pipeline"]
        idx = next((i for i, op in enumerate(pipe) if op["op"] == "classify"), None)
        if idx is None:
            return entry, ""
        c = self.cfg
        start, vocab = pipe[0], spec.vocabularies[pipe[idx]["vocabulary"]]
        if start["op"] != "col":
            return entry, "classify needs a single source column"
        counts, examples = Counter(), {}
        titles = example_col if example_col and example_col[0] == start["source"] else None  # a title from another file would need the merge: not worth it for a hint
        for row in read_rows(sources[start["source"]]):
            v = row.get(start["name"])
            if v is not None and str(v).strip():
                label = str(v).strip()
                counts[label] += 1
                if len(counts) > c.classify_max_values:
                    return entry, f"more than {c.classify_max_values} distinct labels in column {start['name']!r}"
                if titles and len(examples.setdefault(label, [])) < c.classify_examples:
                    t = str(row.get(titles[1]) or "").strip()[:80]
                    if t and t not in examples[label]:
                        examples[label].append(t)
        labels = list(counts)
        table, shortlist = {}, {}
        for i in range(0, len(labels), c.classify_batch):
            batch = labels[i:i + c.classify_batch]
            terms = self.brain.classify_terms(batch, vocab.name, {b: examples[b] for b in batch if examples.get(b)})
            items = [{"label": b, "examples": examples.get(b, []), "candidates": classify_mod.candidates([b, *terms[b], *examples.get(b, [])], vocab)} for b in batch]
            choice = self.brain.classify_choose([it for it in items if it["candidates"]], vocab.name)
            for it in items:
                pick = choice.get(it["label"])
                table[it["label"]] = it["candidates"][pick] if pick is not None else None
                shortlist[it["label"]] = it
        chosen = [shortlist[b] for b in labels if table.get(b)]
        rejected = self._judge_choices(chosen, table, vocab.name)  # every choice is judged once, with the products it covers, so one wrong label cannot hide among sampled rows
        recovered = 0
        if rejected:  # one more try for those labels: the model is told which entry was judged wrong and picks again, and the new pick is judged too
            again = [dict(shortlist[b], **{"not": [shortlist[b]["candidates"].index(p)]}) for b, p in rejected.items()]
            try:
                choice = self.brain.classify_choose(again, vocab.name)
                retried = []
                for it in again:
                    pick = choice.get(it["label"])
                    if isinstance(pick, int) and pick not in it["not"]:
                        table[it["label"]] = it["candidates"][pick]
                        retried.append(shortlist[it["label"]])
                recovered = len(retried) - len(self._judge_choices(retried, table, vocab.name))
            except (LLMOutputError, ModelAnswerError):  # the retry is a bonus: the labels stay empty, as after the first judgment
                for b in rejected:
                    table[b] = None
            rejected = {b: p for b, p in rejected.items() if table.get(b) is None}
        self._judged[field_name] = {"labels_judged": len(chosen), "labels_rejected": rejected, "labels_recovered": recovered}
        if rejected:
            self._notes.append(f"For {len(rejected)} of {len(chosen)} category labels no choice held up when it was judged against the products, so those rows stay empty instead of carrying a doubtful category.")
        entry = dict(entry, pipeline=[*pipe[:idx], {"op": "strip"}, {"op": "map", "values": table, "default": None}, *pipe[idx + 1:]], judged_labels=True)
        return entry, ""

    def _judge_choices(self, items: list[dict], table: dict, vocabulary: str) -> dict:
        """Ask the judge about each chosen category; a rejected choice is removed from `table` and returned as {label: the rejected category}."""
        rejected = {}
        for i in range(0, len(items), self.cfg.classify_batch):
            asked = [{"label": it["label"], "examples": it["examples"], "chosen": table[it["label"]], "candidates": it["candidates"]} for it in items[i:i + self.cfg.classify_batch]]
            for label, right in self.brain.classify_review(asked, vocabulary).items():
                if not right:
                    rejected[label] = table[label]
                    table[label] = None
        return rejected

    def _flag_evidence(self, mapping, spec, sources) -> list[dict]:
        """What consumers reported, with the output and raw source values of the row they pointed at, so the model can see the problem."""
        wanted = {f.id: f for f in self._flags if f.row_key_field and f.row_key_value is not None}  # the key is erased when a flag's examples expire
        found: dict = {}
        if wanted:
            for ctx, out in run(mapping, sources, spec=spec):
                for fid, f in wanted.items():
                    if fid not in found and str(out.get(f.row_key_field, "")).strip().lower() == str(f.row_key_value).strip().lower():
                        found[fid] = (ctx, out)
                if len(found) == len(wanted):
                    break
        evidence = []
        for f in self._flags:
            item = {"flag": f.id, "field": f.field, "kind": f.kind, "note": f.note, "example": f.example, "reported_by": f.reporter}
            if f.id in found:
                ctx, out = found[f.id]
                item.update(row_found=True, output_value=out.get(f.field), raw={src: dict(list(row.items())[:20]) for src, row in ctx.items()})
            elif f.row_key_field:
                item["row_found"] = False
            evidence.append(item)
        return evidence

    def _evaluate(self, mapping, spec, sources, review: bool) -> Attempt:
        c = self.cfg
        passes: list[RunStats] = []

        def stream():
            passes.append(RunStats())
            return run(mapping, sources, passes[-1], spec)

        sample = draw_sample(stream, c.sample_size, c.seed, c.bias_factor, c.bias_min, c.max_resamples)
        if review and self._flags:
            self.brain.consumer_flags = self._flag_evidence(mapping, spec, sources)
        report = validate(sample.rows, spec, mapping, c, self.brain if review else None, passes[0])
        return Attempt(mapping, report, sample)

    @staticmethod
    def _same_place(a: str, b: str) -> bool:
        return a == b if "://" in a or "://" in b else Path(a).resolve() == Path(b).resolve()

    def _finish(self, status, spec, sources, mapping, version, calls_before, report, iterations, stopped) -> Result:
        fmt = self.cfg.output_format
        compression = sinks.resolve_compression(fmt, self.cfg.output_compression)
        first = next(iter(sources.values()), None)
        stem = self.out_stem or (sinks.stem_of(first.uri) if first is not None else None) or spec.schema_id
        uri = sinks.output_uri(self.out_dir, spec.rules.customer, stem, fmt, compression)
        if any(self._same_place(uri, s.uri) for s in sources.values()):  # the output is named after the input, so it can land on it: never write over what is being read
            uri = sinks.output_uri(self.out_dir, spec.rules.customer, f"{stem}_out", fmt, compression)
        meta = {"source": ", ".join(s.uri if "://" in s.uri else Path(s.uri).name for s in sources.values()), "layout": spec.schema_id}  # no server paths
        columns = [f for f in spec.fields if f in mapping["fields"] or mapping.get("enrich", {}).get(f, {}).get("mode", "off") != "off"]
        stats, tally, filled = RunStats(), Counter(), Counter()

        def rows():
            for _, out in run(mapping, sources, stats, spec):
                for fname, e in out.get("_extension", {}).items():
                    tally[f"{fname}:{e['action']}"] += 1
                for fname in columns:
                    if is_filled(out.get(fname)):
                        filled[fname] += 1
                yield out

        written = sinks.write_output(self.storage, uri, rows(), spec, columns, fmt, compression, meta, self._category_ids(spec))
        for fname, n in written.rejected.items():
            tally[f"{fname}:rejected"] += n
        for fname, n in written.dropped_formula.items():
            tally[f"{fname}:dropped_formula"] += n
        return Result(status, spec.schema_id, version, self.llm.calls - calls_before, self.llm.spent - self._cost_before,
                      iterations, stopped, report, output_path=uri, rows_out=stats.rows_out, extension_counts=dict(tally),
                      merge={"rows": stats.rows_in, "unmatched": stats.unmatched, "duplicate_keys": stats.duplicate_keys} if mapping.get("merge") else None,
                      notes=list(self._notes), enrichment=dict(self._enrichment_summary), field_stats={c: filled[c] for c in columns},
                      mapping_lines=self._mapping_lines(mapping))

    def _review_text(self, spec, fp, best: Attempt, iterations, stopped, locked_version, values: bool = True) -> str:
        """values=False leaves out everything that can quote customer data: the failing examples and the model's reasons."""
        kept = f"Locked version {locked_version} stays in place." if locked_version else "No version is locked; the best attempt is saved as an unlocked draft."
        lines = [f"# Review needed: {spec.schema_id} for {spec.rules.customer} ({fp})", "", f"Stopped: {stopped}. {kept}", "",
                 f"Best score {best.report.score:.3f} over {len(iterations)} evaluations.", "", "## Problems in the best attempt", ""]
        lines += [f"{n}. {p if values else redact_problem(p)}" for n, p in enumerate(best.report.problems, 1)]
        lines += ["", "## Sample", "",
                  f"{len(best.sample.rows)} of {best.sample.population} rows, method {best.sample.method}, "
                  f"{best.sample.resamples} resamples, skewed fields: {best.sample.skewed_fields or 'none'}.", "",
                  "## Examples of values that failed", ""]
        if not values:
            lines.append("Not kept in this file: failing values and the model's reasons expire (config.toml `retention_days`). The `review` command and the API show them while they are held.")
        for n, f in best.report.fields.items():
            if f.bad_examples and values:
                lines.append(f"{n}: {f.bad_examples}")
        lines += ["", "## What a person can change", "",
                  (f"Edit `config/customers/{spec.rules.customer}.json`" if spec.rules.customer != "default" else
                   "Create `config/customers/<name>.json` and run with `--customer <name>`") +
                  " (formats in `config/FORMAT.md`), commit it, and run again.", ""]
        n = 1
        for name, f in best.report.fields.items():
            vocab = spec.fields[name].get("vocabulary")
            if f.bad_examples and vocab and spec.vocabularies[vocab].kind == "closed":
                lines.append(f"{n}. `{name}` holds spellings that vocabulary `{vocab}` does not know. If they mean one of its values "
                             f"({', '.join(spec.vocabularies[vocab].canonical)}), add them under `synonyms.{vocab}`." + (f" Seen: {f.bad_examples}" if values else ""))
                n += 1
            elif f.mapped and f.score < 0.5:
                lines.append(f"{n}. `{name}` may be mapped to the wrong column. Say which column holds it under `hints.{name}`, or fix the pipeline under `pins.{name}`.")
                n += 1
            elif not f.mapped and f.required:
                lines.append(f"{n}. Required `{name}` has no mapping. If a source column holds it, say which under `hints.{name}`; if it is a fixed value for this customer, set it under `pins.{name}`.")
                n += 1
        return "\n".join(lines) + "\n"
