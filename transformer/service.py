"""The one place that knows how to do things: run a job, report status, take flags, edit a customer's rules.

The command line, the HTTP API and the MCP server are thin wrappers around this class, so they cannot drift apart.
"""
import csv
import dataclasses
import hashlib
import json
import re
import shutil
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import OUTPUT_FORMATS, Config, load_config
from .engine import Engine
from .flags import FlagStore
from .jobs import MAX_PINS, PREFIX_SEP, Job, customer_job_name, job_file, list_jobs, load_job
from .llm import make_llm
from .plans import Plan, PlanLimit, load_plans
from .schedule import is_due, min_gap, parse_schedule, parse_time
from .schema_from_example import draft_schema, read_example
from .schemas import ConfigError, build_spec, check_config, check_own_schema, load_rules, safe_name, schema_path
from .sources import Source, layout_options
from .retention import delete_older, folder_bytes
from .storage import Storage, describe, protocol_of
from .transform import validate_mapping
from .store import Store
from . import mappings, report, sinks, structure
from .signups import InvitationRequests
from .tokens import TokenStore
from .validate import redact_problem
from .usage import Usage, day_start, month_start, next_day, next_month
from .usage import now as usage_now

CUSTOMER_PROTOCOLS = ("s3", "gs", "az")  # the cloud storage a customer may name in a job it makes itself: never a path or a protocol that reaches the server's own files
_FILE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
RULE_KEYS = {"description", "hints", "sources", "pins", "synonyms", "merge", "notes", "enrichment", "plan", "mask_columns", "output_format", "category_as"}


@dataclass
class Settings:
    config_dir: str = "config"
    config_path: str = "config.toml"
    store_dir: str = "store"
    state_dir: str = "state"  # runtime data that is not versioned: run log, flag database
    out_dir: str = "out"
    cache_dir: str = ""  # what is held for a short time (uploads, outputs for download, review details); default <state_dir>/cache


class Busy(RuntimeError):
    pass


MIN_MODEL_BUDGET_USD = 0.03  # a mapping costs a cent or two; with less than this left, matching again is pointless


@dataclass
class _Prep:
    """What `_prepare` decided for one run: the plan, the config to run with (spending capped to what is left), the earlier result when
    the same input was already processed, and why the cap is lower than usual."""
    plan: Plan | None
    cfg: Config
    sig: str | None = None
    cached: dict | None = None
    budget_reason: str = ""
    model_budget_left: float | None = None  # dollars of the plan's monthly model budget left when the run began; None: no cap
    resets: int | None = None
    fmt: str = ""  # the output format of this run
    files: dict | None = None  # the upload the caller chose for a feed in this run, instead of the one the job names
    review: bool = False  # a new or changed mapping waits for approval instead of being locked and run
    approve: int | None = None  # the version of a waiting mapping the caller approves
    rematch: bool = False  # the customer asked to fit the mapping to a file whose columns differ from the saved one


class Service:
    def __init__(self, settings: Settings | None = None, llm_factory=None):
        self.s = settings or Settings()
        self.cfg: Config = load_config(self.s.config_path)
        self.llm_factory = llm_factory or make_llm
        self.cache = Path(self.s.cache_dir) if self.s.cache_dir else Path(self.s.state_dir) / "cache"
        self.store = Store(self.s.store_dir, self.cache / "details")  # failing example values expire, so they do not sit next to the committed files
        self.flags = FlagStore(Path(self.s.state_dir) / "flags.db")
        self._runs: dict[str, dict] = {}
        self._running: set[str] = set()
        self._busy_customers: set[str] = set()
        self.usage = Usage(Path(self.s.state_dir) / "usage.db")
        self.tokens = TokenStore(Path(self.s.state_dir) / "tokens.db")
        self.signups = InvitationRequests(Path(self.s.state_dir) / "requests.db")
        self.jobs_dir = Path(self.s.state_dir) / "customer_jobs"  # jobs customers made themselves; not in git
        self.schemas_dir = Path(self.s.state_dir) / "customer_schemas"  # <customer>/<schema>.json: target schemas customers brought; not in git
        self._lock = threading.Lock()
        self._migrate_store()

    @staticmethod
    def _scope(job: Job) -> str:
        """Where a job's mappings are kept in the store: customer/job/schema. The job is in it so two jobs never share a mapping (and a mapping can be
        edited for one job only); the schema is in it because a deleted job leaves its mappings, and a job made again under the same name for another schema
        must not find them."""
        return f"{safe_name(job.customer, 'customer')}/{safe_name(job.job, 'job')}/{safe_name(job.schema, 'schema')}"

    @staticmethod
    def _line_is_of(line: str, job: Job) -> bool:
        try:
            return json.loads(line).get("job") == job.job
        except (ValueError, AttributeError):  # a damaged line is not carried over, and does not stop the service from starting
            return False

    def _migrate_store(self) -> None:
        """Mappings used to be kept per customer and schema. Each job gets a copy of those of its schema, once; the old folder stays as it was (it is no longer read)."""
        for job in self.all_jobs():
            old = Path(self.store.root) / safe_name(job.customer, "customer") / safe_name(job.schema, "schema")
            new = Path(self.store.root) / self._scope(job)
            if old.is_dir() and not new.exists():
                new.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(old, new)
            older = Path(self.s.state_dir) / "runs" / f"{safe_name(job.customer)}__{safe_name(job.schema)}.jsonl"  # run logs were kept per customer and schema too: each job takes its own lines
            mine = self._runs_log(job)
            if older.is_file() and not mine.exists():
                own = [line for line in older.read_text(encoding="utf-8").splitlines() if self._line_is_of(line, job)]
                if own:
                    mine.parent.mkdir(parents=True, exist_ok=True)
                    mine.write_text("\n".join(own) + "\n", encoding="utf-8")

    # ---- what exists
    def job(self, name: str) -> Job:
        """A job by name: the operator's (config/jobs) or one a customer made (state/customer_jobs)."""
        return load_job(self.s.config_dir, name, self.jobs_dir)

    def all_jobs(self) -> list[Job]:
        return list_jobs(self.s.config_dir, self.jobs_dir)

    def spec(self, schema_id: str, customer: str | None = None, job_pins: dict | None = None):
        """The schema's spec with the customer's rules applied. A customer's own schema is found before a shipped one of the same name."""
        return build_spec(self.s.config_dir, schema_id, customer, self.schemas_dir, job_pins)

    def _spec_of(self, job: Job):
        """The spec a job runs with: the customer's rules and, over them, what the customer chose for this job."""
        return self.spec(job.schema, job.customer, job.pins)

    # ---- a customer changes what one of its jobs does with one field
    def _newest_mapping(self, job: Job):
        """(mapping, meta) of the version of this job saved last (waiting or locked), the one a person is looking at; (None, {}) if none."""
        newest = max((p for p in (Path(self.store.root) / self._scope(job)).glob("*/v*.json")), key=lambda p: p.stat().st_mtime, default=None)
        if newest is None:
            return None, {}
        saved = json.loads(newest.read_text(encoding="utf-8"))
        return saved["mapping"], saved["meta"]

    def _customer_job_path(self, job: Job) -> Path:
        path = self.jobs_dir / f"{job.job}.json"
        if not path.exists():
            raise ConfigError("this job was set up by the operator: ask for the change instead. Only a job you made yourself can be changed here.")
        return path

    def set_job_pin(self, job_name: str, field: str, feed: str | None = None, column: str | None = None, empty: bool = False) -> dict:
        """A customer says: in this job, fill this field from that column (or leave it empty). Only a feed and a column are taken, never steps: the steps
        are the ones the mapping already had for the field (the model wrote those), with the column replaced. The change is kept in the job and holds
        until it is undone; the next match starts from the mapping that was looked at, with the change applied."""
        job = self.job(job_name)
        path = self._customer_job_path(job)
        spec = self._spec_of(job)
        if not isinstance(field, str) or field not in spec.fields:
            raise ConfigError(f"{field!r} is not a field of {job.schema}")
        mapping, meta = self._newest_mapping(job)
        if empty:
            if spec.fields[field].get("required"):
                raise ConfigError(f"{field!r} is required: a row without it counts as a mistake, so it cannot be left empty")
            ops = []
        else:
            if feed not in job.sources:
                raise ConfigError(f"the job has no feed {feed!r}; its feeds are {', '.join(job.sources)}")
            if not isinstance(column, str) or not column.strip() or len(column) > 200 or any(ord(c) < 32 for c in column):
                raise ConfigError("name the column of the file this field should come from")
            known = ((meta.get("structure") or {}).get(feed) or {}).get("columns")
            if known and column not in known:
                raise ConfigError(f"the file has no column {column!r}")
            before = ((mapping or {}).get("fields", {}).get(field)) or (((mapping or {}).get("enrich", {}).get(field) or {}).get("pipeline"))
            kept = before[1:] if before and before[0].get("op") in ("col", "text", "const") else []
            ops = [{"op": "col", "source": feed, "name": column}, *kept]
            read = sorted({n for n, _ in structure.reads(ops, list(job.sources))})  # the feeds this one field reads: a lone feed needs no join to be checked
            check = {"vertical": spec.vertical, "sources": read, "fields": {field: ops}}
            if len(read) > 1:
                check["merge"] = (mapping or {}).get("merge") or {"primary": read[0], "key": {n: "-" for n in read}, "how": "left"}
            try:
                validate_mapping(check, spec)
            except ValueError as e:  # MappingError
                raise ConfigError(f"that does not fit the field {field!r}: {e}") from e
        with self._lock:
            data = json.loads(path.read_text(encoding="utf-8"))
            pins = dict(data.get("pins") or {})
            if field not in pins and len(pins) >= MAX_PINS:
                raise ConfigError(f"a job can carry {MAX_PINS} changes at most")
            pins[field] = ops
            data["pins"] = pins
            part = path.with_suffix(".part")
            part.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            part.replace(path)
        return {"job": job.job, "field": field, "pinned": mappings.field_line(ops) if ops else "left empty"}

    def clear_job_pin(self, job_name: str, field: str) -> dict:
        job = self.job(job_name)
        path = self._customer_job_path(job)
        with self._lock:
            data = json.loads(path.read_text(encoding="utf-8"))
            pins = dict(data.get("pins") or {})
            if field not in pins:
                raise FileNotFoundError(f"no change of yours for {field!r} in this job")
            del pins[field]
            if pins:
                data["pins"] = pins
            else:
                data.pop("pins", None)
            part = path.with_suffix(".part")
            part.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            part.replace(path)
        return {"job": job.job, "field": field, "undone": True}

    def _own_schema_files(self, customer: str) -> list[Path]:
        folder = self.schemas_dir / safe_name(customer, "customer")
        return sorted(folder.glob("*.json")) if folder.is_dir() else []

    def schemas(self, customer: str | None = None) -> list[dict]:
        """The shipped schemas, and with a customer also the ones that customer brought (never another customer's)."""
        out = []
        for p in sorted((Path(self.s.config_dir) / "schemas").glob("*.json")):
            d = json.loads(p.read_text())
            out.append({"schema": d["schema"], "vertical": d["vertical"], "family": d["family"], "kind": d["kind"], "fields": len(d["fields"])})
        if customer:
            for p in self._own_schema_files(customer):
                d = json.loads(p.read_text())
                out.append({"schema": d["schema"], "vertical": d["vertical"], "family": "own", "kind": d["kind"], "fields": len(d["fields"]), "yours": True})
        return out

    def describe_schema(self, schema_id: str, customer: str | None = None) -> dict:
        spec = self.spec(schema_id, customer)
        return {"schema": schema_id, "vertical": spec.vertical, "description": spec.description,
                "fields": {n: {k: v for k, v in f.items() if k in ("type", "required", "required_when", "vocabulary", "lookup", "description", "values", "max_length")}
                           for n, f in spec.fields.items()},
                "vocabularies": {n: {"kind": v.kind, "entries": len(v.canonical) if v.kind != "pattern" else None} for n, v in spec.vocabularies.items()}}

    def customers(self) -> list[dict]:
        jobs = self.all_jobs()
        out = []
        for p in sorted((Path(self.s.config_dir) / "customers").glob("*.json")):
            d = json.loads(p.read_text())
            name = d.get("customer", p.stem)
            out.append({"customer": name, "description": d.get("description", ""), "jobs": [j.job for j in jobs if j.customer == name],
                        "open_flags": len(self.flags.list(name, status="open"))})
        return out

    def jobs(self) -> list[dict]:
        return [{"job": j.job, "customer": j.customer, "schema": j.schema, "sources": j.sources, "output": j.output,
                 "schedule": j.schedule, "description": j.description, "warnings": j.warnings()} for j in self.all_jobs()]

    # ---- operating
    def _runs_log(self, job: Job) -> Path:
        return Path(self.s.state_dir) / "runs" / f"{safe_name(job.customer)}__{safe_name(job.job)}.jsonl"

    def last_run(self, job: Job) -> dict | None:
        path = self._runs_log(job)
        if not path.exists():
            return None
        lines = path.read_text(encoding="utf-8").strip().splitlines()
        return json.loads(lines[-1]) if lines else None

    def status(self, job_name: str) -> dict:
        job = self.job(job_name)
        scope = self._scope(job)
        locked = self.store.latest_locked(scope)
        review = self.store.latest_review(scope)
        last = self.last_run(job)
        due = None
        if job.schedule:
            due = is_due(parse_schedule(job.schedule), parse_time(last["at"]) if last else None, datetime.now(timezone.utc))
        return {"job": job.job, "customer": job.customer, "schema": job.schema, "schedule": job.schedule or None, "due_now": due,
                "warnings": job.warnings(),
                "locked": {"fingerprint": locked[0], "version": locked[1]} if locked else None,
                "last_run": last,
                "open_flags": len(self.flags.open_for(job.customer, job.schema, job.job)),
                "latest_review": str(review) if review else None}

    def review(self, job_name: str) -> dict | None:
        job = self.job(job_name)
        path = self.store.latest_review(self._scope(job))
        return {"path": str(path), "text": path.read_text(encoding="utf-8"), "details": self.store.review_details(path)} if path else None

    # ---- the locked mapping in plain words, what changed between versions, and going back to an older version
    def _locked_structure(self, job) -> tuple[str, str, int, list[int]]:
        """(scope, structure, locked version, all versions) of the job's current mapping."""
        scope = self._scope(job)
        found = self.store.latest_locked(scope)
        if found is None:
            raise FileNotFoundError("no mapping is locked for this job yet: run it once with a file")
        return scope, found[0], found[1], self.store.versions(scope, found[0])

    @staticmethod
    def _version(value, have: list[int]) -> int:
        try:
            n = int(value)
        except (TypeError, ValueError):
            raise ValueError("a version is a number") from None
        if n not in have:
            raise ValueError(f"there is no version {n}; the versions are {have}")
        return n

    def mapping_view(self, job_name: str, version=None) -> dict:
        """The job's locked mapping (or an older version of it) as readable text: which column feeds which target field, and what is done to it."""
        job = self.job(job_name)
        scope, fp, locked, have = self._locked_structure(job)
        n = locked if version is None else self._version(version, have)
        mapping, meta = self.store.load(scope, fp, n)
        spec = self._spec_of(job)
        return {"job": job.job, "schema": job.schema, "version": n, "locked_version": locked, "versions": have, "parent": meta.get("parent"),
                "score": meta.get("score"), "text": mappings.explain(mapping, meta, list(spec.fields))}

    def mapping_diff(self, job_name: str, old, new) -> dict:
        job = self.job(job_name)
        scope, fp, locked, have = self._locked_structure(job)
        a, b = self._version(old, have), self._version(new, have)
        changes = mappings.diff(self.store.load(scope, fp, a)[0], self.store.load(scope, fp, b)[0])
        return {"job": job.job, "from": a, "to": b, "locked_version": locked, "changes": changes, "same": not changes}

    def rollback_mapping(self, job_name: str, version) -> dict:
        """Lock an older version again. The next run uses it; if the target layout changed since it was signed off, that run checks it first."""
        job = self.job(job_name)
        scope, fp, locked, have = self._locked_structure(job)
        n = self._version(version, have)
        self.store.lock(scope, fp, n)
        return {"job": job.job, "locked_version": n, "was": locked}

    def accept_values(self, job_name: str) -> dict:
        """The person says the values that moved in the last run are right. The locked mapping is compared with them from now on; no model is asked."""
        job = self.job(job_name)
        done = self.store.accept(self._scope(job))
        if not done:
            raise ValueError("nothing waits for acceptance: the last run did not find moved values that the saved mapping was left running on")
        return {"job": job.job, "accepted_versions": done}

    def set_schedule(self, job_name: str, schedule: str | None, as_customer: bool = False) -> dict:
        """Set (or, with None, remove) a job's schedule by rewriting its file. A person commits the change.
        as_customer applies the customer's plan: no scheduling on some plans, a shortest gap between runs on others. Without a
        plans file the older `customer_min_schedule_hours` of config.toml applies (24 by default)."""
        job = self.job(job_name)
        if schedule:
            uploaded = [str(u)[9:] for u in job.sources.values() if str(u).startswith("upload://")]
            if uploaded:
                raise ConfigError(f"Job {job.job} reads a file you upload ({', '.join(uploaded)}). Uploads are deleted after about a day, so a scheduled run would find nothing to read. "
                                  "A schedule needs a data source that stays: make a job that reads your own cloud storage (s3://, gs:// or az://), and schedule that one.")
            gap = min_gap(parse_schedule(schedule))
            if as_customer:
                plan = self.plan_of(job.customer)
                if plan is None:
                    hours = self.cfg.customer_min_schedule_hours
                elif plan.schedule_min_hours is None:
                    raise self._limit("schedule", f"The {plan.name} plan has no scheduled runs. Start runs yourself, or move to a plan that includes a schedule.")
                else:
                    hours = plan.schedule_min_hours
                if gap < timedelta(hours=hours):
                    raise self._limit("schedule", f"Schedule {schedule!r} runs more often than once every {hours:g} hours, which customers cannot set themselves. "
                                                  "Choose daily HH:MM or weekly, or ask for a more frequent schedule.")
        path = job_file(self.s.config_dir, job.job, self.jobs_dir)
        data = json.loads(path.read_text(encoding="utf-8"))
        if schedule:
            data["schedule"] = schedule
        else:
            data.pop("schedule", None)
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return {"job": job.job, "schedule": schedule or None, "warnings": self.job(job.job).warnings()}

    # ---- plans and usage
    def plan_of(self, customer: str) -> Plan | None:
        """The customer's plan, or None when there is no plans file (nothing is limited)."""
        plans = load_plans(self.s.config_dir)
        return None if plans is None else plans.get(load_rules(Path(self.s.config_dir), customer).plan)

    def _limit(self, limit: str, message: str, retry_after: int | None = None) -> PlanLimit:
        plans = load_plans(self.s.config_dir)
        upgrade = plans.upgrade if plans else ""
        return PlanLimit(limit, message + (f" Plans: {upgrade}" if upgrade else ""), retry_after, upgrade)

    def usage_report(self, customer: str) -> dict:
        """What the customer has used and what is left, for the customer or an agent acting for it."""
        plan, t = self.plan_of(customer), usage_now()
        used = {"runs_today": self.usage.runs_since(customer, day_start(t)),
                "model_cost_usd_this_month": round(self.usage.cost_since(customer, month_start(t)), 4)}
        if plan is None:
            return {"customer": customer, "plan": None, "limits": None, "used": used}
        left = lambda cap, spent: None if cap is None else max(0, cap - spent)
        return {"customer": customer, "plan": plan.name, "description": plan.description,
                "limits": {k: getattr(plan, k) for k in ("schedule_min_hours", "storage", "max_file_mb", "max_rows", "min_minutes_between_runs", "max_runs_per_day",
                                                         "max_model_cost_usd_per_month", "max_cache_mb", "retention_days", "max_jobs", "max_own_schemas")},
                "used": used,
                "remaining": {"runs_today": left(plan.max_runs_per_day, used["runs_today"]),
                              "model_cost_usd_this_month": left(plan.max_model_cost_usd_per_month, used["model_cost_usd_this_month"])},
                "resets": {"daily_limits": next_day(t).isoformat(timespec="seconds"), "monthly_limits": next_month(t).isoformat(timespec="seconds")},
                "same_input_again": "returns the earlier result and is not counted" if plan.cache_identical_runs else "is processed again"}

    @staticmethod
    def _kind(uri: str) -> str:
        return "upload" if str(uri).startswith("upload://") else ("local" if protocol_of(str(uri)) == "file" else "bucket")

    def _category_as_for(self, job: Job) -> str:
        """How a Google product category is written for this customer: its own choice, else the service's."""
        return load_rules(Path(self.s.config_dir), job.customer).category_as or self.cfg.category_as

    def _format_for(self, job: Job, requested: str | None) -> str:
        """The output format of one run: what the caller asked for, else the customer's own default (its rules), else the service's."""
        fmt = requested or load_rules(Path(self.s.config_dir), job.customer).output_format or self.cfg.output_format
        if fmt not in OUTPUT_FORMATS:
            raise ValueError(f"format must be one of {list(OUTPUT_FORMATS)}, not {fmt!r}")
        return fmt

    @staticmethod
    def _format_of(uri: str) -> str:
        try:
            return describe(uri)[1]
        except ValueError:
            return ""

    @staticmethod
    def _row_cap(plan: Plan | None, uri: str) -> int | None:
        """How many rows a run may read from this source: the plan's limit, and for a workbook the lower one for workbooks."""
        if plan is None:
            return None
        rows = plan.max_rows
        if plan.max_excel_rows is not None and Service._format_of(uri) == "xlsx":
            rows = plan.max_excel_rows if rows is None else min(rows, plan.max_excel_rows)
        return rows

    def _prepare(self, job: Job, fmt: str, files: dict | None = None) -> "_Prep":
        """Everything a customer's plan says about this run, checked before any work: where the files are, how big, whether the
        same input was already processed, how often, and how much model spending is left."""
        plan = self.plan_of(job.customer)
        if plan is None:
            return _Prep(None, self.cfg)
        for uri in [*self._uris(job, files).values(), *([job.output] if job.output else [])]:
            if self._kind(uri) not in plan.storage:
                raise self._limit("storage", f"The {plan.name} plan does not read from or write to {self._kind(uri)} storage ({uri!r}); it allows {', '.join(plan.storage)}.")
        storage = Storage(self.cfg.storage_options)
        total, parts = 0, []
        for uri in self._sources(job, files).values():
            size, sig = storage.signature(uri)
            total += size
            parts.append(sig)
            if plan.max_json_mb is not None and self._format_of(uri) == "json" and size > plan.max_json_mb * 1_048_576:
                raise self._limit("file_size", f"A .json file holds one big array that is loaded whole into memory: it is {size / 1_048_576:.0f} MB and the {plan.name} plan allows {plan.max_json_mb:g} MB. Send .jsonl instead, which is read line by line.")
        if plan.max_file_mb is not None and total > plan.max_file_mb * 1_048_576:
            raise self._limit("file_size", f"The input is {total / 1_048_576:.1f} MB; the {plan.name} plan allows {plan.max_file_mb:g} MB per run.")
        sig = None if None in parts else json.dumps(parts)
        prep = _Prep(plan, self.cfg, sig=sig)
        if plan.cache_identical_runs and sig:
            hit = self.usage.get_result(self._result_key(job, sig, fmt))
            stamp = hit.get("_output_signature") if hit else None
            if hit and hit.get("output") and storage.exists(hit["output"]) and stamp and stamp == storage.signature(hit["output"])[1]:  # the output is still the one that run wrote: a later run on another file may have written over it
                hit = {k: v for k, v in hit.items() if k != "_output_signature"}
                prep.cached = dict(hit, status="cached", cached_from=hit["at"], at=usage_now().isoformat(timespec="seconds"), model_calls=0, cost_usd=0.0, seconds=0.0, model_seconds=0.0)  # nothing ran: not the first run's time
                return prep
        t = usage_now()
        last = self.usage.last_run_at(job.customer, job.job)
        if plan.min_minutes_between_runs is not None and last:
            wait = (last + timedelta(minutes=plan.min_minutes_between_runs) - t).total_seconds()
            if wait > 0:
                raise self._limit("cooldown", f"Job {job.job} ran {int((t - last).total_seconds() // 60)} minutes ago; the {plan.name} plan waits {plan.min_minutes_between_runs:g} minutes between runs.", int(wait) + 1)
        if plan.max_runs_per_day is not None and self.usage.runs_since(job.customer, day_start(t)) >= plan.max_runs_per_day:
            raise self._limit("runs_per_day", f"The {plan.name} plan allows {plan.max_runs_per_day} runs a day; the limit resets at 00:00 UTC.", int((next_day(t) - t).total_seconds()) + 1)
        month = month_start(t)
        cost_left = None if plan.max_model_cost_usd_per_month is None else max(0.0, plan.max_model_cost_usd_per_month - self.usage.cost_since(job.customer, month))
        prep.model_budget_left = cost_left
        changes = {}
        if cost_left is not None and cost_left < self.cfg.max_cost_usd:  # the run may spend what the month still allows, no more
            changes = {"max_cost_usd": cost_left, "max_calls": 0 if cost_left <= 0 else self.cfg.max_calls}
            prep.budget_reason = "model_budget"
            prep.resets = int((next_month(t) - t).total_seconds()) + 1
        prep.cfg = dataclasses.replace(self.cfg, **changes) if changes else self.cfg
        return prep

    def _result_key(self, job: Job, sig: str, fmt: str) -> str:
        spec = self._spec_of(job)
        locked = self.store.latest_locked(self._scope(job))
        words = {n: [v.kind, v.canonical, sorted(v.synonyms.items()), v.pattern] for n, v in sorted(spec.vocabularies.items())}  # incl. the customer's synonyms
        settings = dataclasses.asdict(dataclasses.replace(self.cfg, output_format=fmt, category_as=self._category_as_for(job)))  # the output format, thresholds and enrichment settings change the output too
        unseen = sorted(f.id for f in self.flags.open_for(job.customer, job.schema, job.job) if f.checked_version is None) if self.cfg.flags_enabled else []  # a flag nobody has looked at forces one recheck, so it must not be answered from the old result
        return hashlib.sha256(json.dumps([job.customer, job.job, sig, spec.config_hash, words, settings, locked, unseen], default=str, sort_keys=True).encode()).hexdigest()

    # ---- files held for a short time: uploads, outputs for download
    @staticmethod
    def _file_name(name: str) -> str:
        if not isinstance(name, str) or not _FILE_NAME.match(name) or ".." in name:
            raise ConfigError(f"bad file name {name!r}: start with a letter or digit, then letters, digits, _ . - only (at most 100 characters)")
        return name

    def retention_days(self, customer: str) -> float:
        try:
            plan = self.plan_of(customer)
        except (ConfigError, FileNotFoundError):  # a customer whose file is gone still has its leftovers deleted
            plan = None
        return plan.retention_days if plan is not None and plan.retention_days is not None else self.cfg.retention_days

    def upload_path(self, customer: str, name: str) -> Path:
        describe(self._file_name(name))  # refuses a name whose format we cannot read
        return self.cache / "uploads" / safe_name(customer, "customer") / name

    def _uris(self, job: Job, files: dict | None) -> dict:
        """The job's feeds and where they are read from in this run: its own sources, except for the feeds the caller named an upload for."""
        return {**job.sources, **{feed: f"upload://{name}" for feed, name in (files or {}).items()}}

    @staticmethod
    def _check_approval(review, approve) -> tuple:
        if not isinstance(review, bool):
            raise ValueError("review must be true or false")
        if approve is not None and (not isinstance(approve, int) or isinstance(approve, bool) or approve < 1):
            raise ValueError("approve must be the version number of a mapping waiting for approval")
        return review, approve

    def _check_files(self, job: Job, files) -> dict:
        """What a run may be told about its input: {feed: name of an upload of this customer}, for feeds the job has. Nothing is changed in the job."""
        if files is None:
            return {}
        if not isinstance(files, dict) or not files:
            raise ValueError('files must name an upload for each feed it changes, like {"catalog": "catalog-2026-12-02.csv"}')
        for feed, name in files.items():
            if feed not in job.sources:
                raise ValueError(f"the job has no feed {feed!r}; its feeds are {', '.join(job.sources)}")
            if not self.upload_path(job.customer, name).exists():  # a bad name is refused by upload_path
                raise FileNotFoundError(f"upload {name!r} is not there: uploads are kept {self.retention_days(job.customer):g} day(s). Upload it again.")
        if len(set(files.values())) < len(files):
            raise ValueError("two feeds cannot read the same upload")
        return dict(files)

    def _sources(self, job: Job, files: dict | None = None) -> dict:
        """The job's sources with `upload://name` replaced by the customer's uploaded file."""
        out = {}
        for n, uri in self._uris(job, files).items():
            if str(uri).startswith("upload://"):
                path = self.upload_path(job.customer, str(uri)[9:])
                if not path.exists():
                    raise FileNotFoundError(f"upload {path.name!r} is not there: uploads are kept {self.retention_days(job.customer):g} day(s) and a new upload replaces the old one. Upload it again.")
                uri = str(path)
            out[n] = uri
        return out

    def _output_base(self, job: Job) -> str:
        """Where the output goes: the job's own destination, or the cache the service deletes from, for uploaded input and for customers under a plan."""
        if job.output:
            return job.output
        held = any(str(u).startswith("upload://") for u in job.sources.values()) or load_plans(self.s.config_dir) is not None
        return str(self.cache / "outputs") if held else self.s.out_dir

    def _output_stem(self, job: Job, files: dict | None = None) -> str:
        """The name of a result: the file it is made from (the first feed), `catalog.csv` gives `catalog.<format>`, whatever the layout or the destination.
        When the first feed is not one file (a pattern, a folder) the job's own name is used. A result held for download whose name another job of the
        customer already holds (two jobs reading one file) gets a number, like a second upload of one name: `catalog_2`; the report file says whose it is."""
        base = sinks.stem_of(next(iter(self._uris(job, files).values()), "")) or safe_name(job.job.split(PREFIX_SEP, 1)[-1], "job name").replace(".", "_")
        if self._output_base(job) != str(self.cache / "outputs"):
            return base
        folder = self.cache / "outputs" / safe_name(job.customer, "customer")
        for n in range(1, 100):
            stem = base if n == 1 else f"{base}_{n}"
            if self._report_owner(folder / f"{stem}.report.json") in (None, job.job):
                return stem
        return base

    @staticmethod
    def _report_owner(path: Path) -> str | None:
        try:
            return json.loads(path.read_text(encoding="utf-8")).get("job")
        except (OSError, ValueError, AttributeError):
            return None

    def save_upload(self, customer: str, name: str, stream, length: int | None = None) -> dict:
        """Store an uploaded file for a customer, replacing one of the same name. The plan's file size and held-bytes limits are checked
        before reading when the length is known, and again while reading."""
        plan = self.plan_of(customer)
        path = self.upload_path(customer, name)
        if plan is not None and "upload" not in plan.storage:
            raise self._limit("storage", f"The {plan.name} plan does not take uploads.")
        cap = None if plan is None or plan.max_file_mb is None else int(plan.max_file_mb * 1_048_576)
        held = folder_bytes(self.cache / "uploads" / customer, skip=path) + folder_bytes(self.cache / "outputs" / customer)
        room = None if plan is None or plan.max_cache_mb is None else int(plan.max_cache_mb * 1_048_576) - held

        def refuse(size_known: bool):
            if cap is not None and size_known and (length or 0) > cap:
                return self._limit("file_size", f"The file is {length / 1_048_576:.1f} MB; the {plan.name} plan allows {plan.max_file_mb:g} MB per file.")
            return self._limit("cache_size", f"The {plan.name} plan holds {plan.max_cache_mb:g} MB per customer and {held / 1_048_576:.1f} MB are held. Delete an upload, or wait: files expire after "
                                              f"{self.retention_days(customer):g} day(s).", int(self.retention_days(customer) * 86400))

        if length is not None and ((cap is not None and length > cap) or (room is not None and length > room)):
            raise refuse(cap is not None and length > cap)
        path.parent.mkdir(parents=True, exist_ok=True)
        replaced = path.exists()
        tmp = path.with_name(path.name + ".part")
        size = 0
        try:
            with open(tmp, "wb") as f:
                while chunk := stream.read(min(1 << 20, (length - size) if length is not None else 1 << 20)):
                    size += len(chunk)
                    if (cap is not None and size > cap) or (room is not None and size > room):
                        length = size
                        raise refuse(cap is not None and size > cap)
                    f.write(chunk)
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)
        return {"name": name, "bytes": size, "replaced": replaced, "use_in_a_job_as": f"upload://{name}", "expires_after_days": self.retention_days(customer)}

    def _held(self, kind: str, customer: str) -> list[dict]:
        folder = self.cache / kind / safe_name(customer, "customer")
        days = self.retention_days(customer)
        out = []
        for p in sorted(folder.glob("*")) if folder.is_dir() else []:
            if p.is_file() and not p.is_symlink() and not p.name.endswith(".part"):
                modified = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc)
                out.append({"name": p.name, "bytes": p.stat().st_size, "modified": modified.isoformat(timespec="seconds"),
                            "expires": (modified + timedelta(days=days)).isoformat(timespec="seconds")})
        return out

    def list_uploads(self, customer: str) -> list[dict]:
        return self._held("uploads", customer)

    def list_outputs(self, customer: str) -> list[dict]:
        return self._held("outputs", customer)

    def delete_upload(self, customer: str, name: str) -> dict:
        path = self.upload_path(customer, name)
        if not path.exists():
            raise FileNotFoundError(f"no upload {name!r}")
        path.unlink()
        return {"deleted": name}

    def output_file(self, customer: str, name: str) -> Path:
        path = self.cache / "outputs" / safe_name(customer, "customer") / self._file_name(name)
        if not path.is_file() or path.is_symlink():
            raise FileNotFoundError(f"no output {name!r}: outputs are kept {self.retention_days(customer):g} day(s)")
        return path

    # ---- tokens
    def create_token(self, customer: str, scope: str = "customer", label: str = "") -> dict:
        if not (Path(self.s.config_dir) / "customers" / f"{safe_name(customer, 'customer')}.json").exists():
            raise ConfigError(f"unknown customer {customer!r}")
        return self.tokens.create(customer, scope, label)

    def list_tokens(self, customer: str | None = None) -> list[dict]:
        return self.tokens.list(customer)

    def revoke_token(self, token_id: int, customer: str | None = None) -> dict:
        return self.tokens.revoke(token_id, customer)

    def rotate_token(self, token_id: int, customer: str | None = None) -> dict:
        return self.tokens.rotate(token_id, customer)

    def create_invitation(self, customer: str, scope: str = "customer", label: str = "", hours: float = 72, create_customer: bool = False) -> dict:
        """A one-time link for a customer. An account that does not exist is refused, unless `create_customer` says to make it (the administrator's
        page and `invite create --new` do); the answer then carries `new_customer: true`, so a mistyped name does not go unnoticed."""
        exists = (Path(self.s.config_dir) / "customers" / f"{safe_name(customer, 'customer')}.json").exists()
        if not exists and not create_customer:
            raise ConfigError(f"unknown customer {customer!r}")
        made = self.tokens.invite(customer, scope, label, hours)  # checks scope and hours first, so a bad request leaves no empty account behind
        if not exists:
            self.create_customer(customer)
            made["new_customer"] = True
        return made

    # ---- requests for an invitation (see signups.py)
    def request_invitation(self, email: str) -> str:
        """'stored', 'known' or 'full'. Only the public form calls this, and only when `invitation_requests` is on."""
        return self.signups.add(email)

    def invitation_requests(self) -> list[dict]:
        return self.signups.list()

    def request_handled(self, request_id: int) -> dict:
        return self.signups.done(request_id)

    def purge(self, customers: list[str] | None = None, now: datetime | None = None) -> dict:
        """Delete what has been held longer than its retention: uploads, outputs, review details, cached results, and the example row and
        row key of flags. Only the cache folder and the usage and flag databases are touched, never an output destination or `store/`."""
        t = now or usage_now()
        if customers is None:
            seen = {p.stem for p in (Path(self.s.config_dir) / "customers").glob("*.json")}
            for kind in ("uploads", "outputs", "details"):
                seen |= {p.name for p in (self.cache / kind).glob("*") if p.is_dir()}
            customers = sorted(c for c in seen if _FILE_NAME.match(c))
        out = {"files_deleted": 0, "flag_examples_erased": 0, "cached_results_dropped": 0,
               "invitation_requests_expired": self.signups.expire(t - timedelta(days=self.cfg.invitation_request_days))}
        for c in customers:
            cutoff = t - timedelta(days=self.retention_days(c))
            for kind in ("uploads", "outputs", "details"):
                out["files_deleted"] += delete_older(self.cache / kind / c, cutoff)
            out["flag_examples_erased"] += self.flags.expire_examples(c, cutoff)
            out["cached_results_dropped"] += self.usage.drop_results_before(c, cutoff)
        out["files_deleted"] += delete_older(self.cache, t - timedelta(hours=1), ".part")  # an interrupted upload or write
        return out

    @staticmethod
    def for_push(state: dict) -> dict:
        """A run's state as a script's `push` token may see it: how it went, never the text of problems, which can quote values from the data."""
        keep = ("at", "job", "customer", "schema", "status", "output_format", "version", "model_calls", "cost_usd", "seconds", "model_seconds", "rows", "download", "merge",
                "extension_counts", "stopped", "cached_from")
        out = {k: v for k, v in state.items() if k in ("run_id", "job", "state", "limit")}
        if isinstance(state.get("result"), dict):
            out["result"] = {k: v for k, v in state["result"].items() if k in keep}
        if state.get("state") == "failed" and not state.get("limit"):
            out["error"] = "The run failed. Use the customer token, or ask the operator, for the reason."
        if out.get("result", {}).get("status") == "matched":
            out["result"]["notes"] = ["A new mapping was made for this file and waits for a person to check it. Open the service page with your customer token, look at it and press Run."]
        if out.get("result", {}).get("status") == "needs_match":
            out["result"]["notes"] = ["The columns of this file differ from the ones the job was set up with, so nothing was run. Open the service page with your customer token and press Match again."]
        return out

    @staticmethod
    def for_customer(obj):
        """A run record or status as a customer may see it: no server paths, and an error cut down to its last line."""
        if isinstance(obj, list):
            return [Service.for_customer(x) for x in obj]
        if not isinstance(obj, dict):
            return obj
        out = {k: Service.for_customer(v) for k, v in obj.items() if k not in ("output", "review", "latest_review")}
        if isinstance(out.get("error"), str) and out["error"]:
            out["error"] = out["error"].strip().splitlines()[-1]
        return out

    def run_due(self, now: datetime | None = None) -> dict:
        """Run every job whose schedule says it is due. Jobs without a schedule are listed with a warning and never run here.
        The customer's plan applies to scheduled runs too, so a spending limit holds when nobody is watching."""
        now = now or datetime.now(timezone.utc)
        out = {"ran": [], "not_due": [], "no_schedule": [], "busy": [], "limited": [], "failed": [], "warnings": []}
        for job in self.all_jobs():
            if not job.schedule:
                out["no_schedule"].append(job.job)
                out["warnings"] += job.warnings()
                continue
            last = self.last_run(job)
            if not is_due(parse_schedule(job.schedule), parse_time(last["at"]) if last else None, now):
                out["not_due"].append(job.job)
                continue
            try:
                record = self.run_job(job.job, enforce=True)
                out["ran"].append(record)
                if record["status"] == "needs_match":  # nobody is there to press Match again: the job is flagged, and the run is not repeated before its next slot
                    out.setdefault("needs_match", []).append({"job": job.job, "notes": record["notes"]})
            except Busy:
                out["busy"].append(job.job)
            except PlanLimit as e:
                out["limited"].append({"job": job.job, **e.as_dict()})
            except Exception as e:  # one job that cannot run (its upload has expired, say) must not stop the others
                out["failed"].append({"job": job.job, "error": f"{type(e).__name__}: {e}"})
        out["purged"] = self.purge()
        return out

    def _begin(self, job: Job, enforce: bool, output_format: str | None = None, files: dict | None = None) -> "_Prep":
        """Mark the job (and, for a customer's own request, the customer) as running, and check the plan."""
        fmt = self._format_for(job, output_format)
        files = self._check_files(job, files)
        with self._lock:
            if job.job in self._running:
                raise Busy(f"job {job.job!r} is already running")
            if len(self._running) >= self.cfg.max_parallel_runs:
                raise PlanLimit("server_busy", f"The server is already processing {len(self._running)} runs. Try again in a minute.", 30)
            if enforce and job.customer in self._busy_customers:
                raise Busy(f"customer {job.customer!r} already has a run going; wait for it to finish")
            self._running.add(job.job)
            if enforce:
                self._busy_customers.add(job.customer)
        try:
            if enforce:
                self.purge([job.customer])
            prep = self._prepare(job, fmt, files) if enforce else _Prep(None, self.cfg)
            prep.cfg = dataclasses.replace(prep.cfg, output_format=fmt, category_as=self._category_as_for(job))
            prep.fmt = fmt
            prep.files = files or None
            return prep
        except BaseException:
            self._end(job)
            raise

    def _end(self, job: Job) -> None:
        with self._lock:
            self._running.discard(job.job)
            self._busy_customers.discard(job.customer)

    def run_job(self, job_name: str, enforce: bool = False, output_format: str | None = None, rematch: bool = False, files: dict | None = None, review: bool = False, approve: int | None = None) -> dict:
        """Run a job now and return what happened. This can cost model calls (capped by max_cost_usd or max_calls).
        enforce applies the customer's plan: use it for a customer's own request and for scheduled runs, not for an administrator.
        output_format (csv, xlsx, jsonl or parquet) is for this run only; without it the customer's own default or the service's applies."""
        job = self.job(job_name)
        review, approve = self._check_approval(review, approve)  # before the job is marked as running: a refusal must leave nothing behind
        prep = self._begin(job, enforce, output_format, files)
        prep.rematch, prep.review, prep.approve = rematch, review, approve
        try:
            return self._answer(job, prep)
        finally:
            self._end(job)

    def start_run(self, job_name: str, enforce: bool = False, output_format: str | None = None, rematch: bool = False, files: dict | None = None, review: bool = False, approve: int | None = None) -> str:
        """Run in the background; poll `run_state` with the returned id. Plan limits are checked before it starts."""
        job = self.job(job_name)
        review, approve = self._check_approval(review, approve)  # before the job is marked as running: a refusal must leave nothing behind
        prep = self._begin(job, enforce, output_format, files)
        prep.rematch, prep.review, prep.approve = rematch, review, approve
        run_id = uuid.uuid4().hex[:12]
        self._runs[run_id] = {"run_id": run_id, "job": job.job, "state": "running"}

        def work():
            try:
                self._runs[run_id] = {"run_id": run_id, "job": job.job, "state": "done", "result": self._answer(job, prep)}
            except Exception as e:  # reported through run_state, not lost
                self._runs[run_id] = {"run_id": run_id, "job": job.job, "state": "failed", "error": f"{type(e).__name__}: {e}"}
                if isinstance(e, PlanLimit):
                    self._runs[run_id]["limit"] = e.as_dict()
            finally:
                self._end(job)

        threading.Thread(target=work, daemon=True).start()
        return run_id

    def run_state(self, run_id: str) -> dict:
        if run_id not in self._runs:
            raise KeyError(f"no run {run_id}")
        return self._runs[run_id]

    def _answer(self, job: Job, prep: "_Prep") -> dict:
        if prep.cached:
            self.usage.add_run(job.customer, job.job, "cached", 0, 0.0, prep.cached.get("rows", 0), cached=True)
            return prep.cached
        return self._run(job, prep)

    def _run(self, job: Job, prep: "_Prep") -> dict:
        spec = self._spec_of(job)
        storage = Storage(self.cfg.storage_options)
        sources = {n: Source(n, uri, storage, self._row_cap(prep.plan, uri), layout_options(spec.rules.sources.get(n))) for n, uri in self._sources(job, prep.files).items()}
        engine = Engine(self.llm_factory(prep.cfg), prep.cfg, self.store, self._output_base(job), storage, self.flags, rematch=prep.rematch, review=prep.review, approve=prep.approve, scope=self._scope(job), out_stem=self._output_stem(job, prep.files), job=job.job)
        started = time.monotonic()
        (r,) = engine.process_batch([(spec, sources)])
        seconds = time.monotonic() - started
        record = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "job": job.job, "customer": job.customer, "schema": job.schema,
                  "status": r.status, "output_format": prep.fmt, "version": r.version, "model_calls": r.llm_calls, "cost_usd": round(r.cost_usd, 5), "seconds": round(seconds, 1), "model_seconds": round(engine.llm.seconds, 1), "rows": r.rows_out,
                  "output": r.output_path, "merge": r.merge, "extension_counts": r.extension_counts, "stopped": r.stopped,
                  "problems": (r.report.problems[:10] if r.report else []), "review": str(r.review_path) if r.review_path else None,
                  "flags_considered": r.flags_considered, "flag_findings": r.flag_findings, "error": r.error[-600:] if r.error else "", "notes": list(r.notes), "structure": r.structure}
        if r.values_moved:
            record["values_moved"], record["can_accept"] = r.values_moved, r.can_accept
        if r.mapping_detail:  # matched, or not good enough yet but looked at: what the person needs to read it and to change a field
            record["mapping"], record["columns"], record["unmapped"] = r.mapping_detail, r.source_columns, r.unmapped
        if r.status == "matched":
            record["preview"] = r.preview
            record["approval"] = {"version": r.version, "how": 'run the job again with approve set to this version (the page: press Run), or match again'}
        if r.status == "needs_match" and prep.model_budget_left is not None and prep.model_budget_left < MIN_MODEL_BUDGET_USD:
            record["notes"].append(f"Your plan's model budget for this month is nearly used up (${prep.model_budget_left:.3f} left; a new mapping costs a cent or two), so matching again is not possible before it resets at the start of next month (UTC).")
        record["inputs"] = self._inputs(job, prep.files)
        if r.output_path and Path(r.output_path).is_relative_to(self.cache / "outputs"):
            record["download"] = Path(r.output_path).name  # fetched with GET /outputs/<name>
            record["report"] = self._write_report(job, r, record)  # fetched the same way, and deleted with the output
        logged = {k: v for k, v in record.items() if k not in ("preview", "mapping", "columns", "unmapped")}  # rows of the result and the customer's spellings are not kept in the run log
        logged = dict(logged, problems=[redact_problem(p) for p in record["problems"]], flag_findings={k: "" for k in record["flag_findings"]})  # the model's reasons can quote values
        log = self._runs_log(job)
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps(logged, ensure_ascii=False) + "\n")
        self.usage.add_run(job.customer, job.job, r.status, r.llm_calls, r.cost_usd, r.rows_out)
        if prep.plan and prep.plan.cache_identical_runs and prep.sig and r.output_path and r.status in ("reused", "locked_new", "kept_current"):
            stamp = storage.signature(r.output_path)[1]  # what the output looks like now; a later run that overwrites it makes this entry stale
            if stamp:
                self.usage.put_result(self._result_key(job, prep.sig, prep.fmt), job.customer, dict(record, _output_signature=stamp))
        if r.budget_stopped and prep.budget_reason:
            what = "model spending"
            raise self._limit(prep.budget_reason, f"This run needs the model (a new file structure or a changed one), and the {prep.plan.name} plan's monthly allowance for {what} is used up. "
                                                   "Files with a structure already seen still run; the limit resets at the start of next month (UTC).", prep.resets)
        return record

    def _inputs(self, job: Job, files: dict | None) -> list:
        """What this run read: per feed the file name, its size and when it was uploaded (or where else it came from)."""
        out = []
        for feed, uri in self._uris(job, files).items():
            if str(uri).startswith("upload://"):
                path = self.upload_path(job.customer, str(uri)[9:])
                stat = path.stat()
                out.append({"feed": feed, "file": path.name, "bytes": stat.st_size,
                            "uploaded_at": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(timespec="seconds")})
            else:
                out.append({"feed": feed, "file": str(uri) if "://" in str(uri) else Path(str(uri)).name})  # no server paths
        return out

    def _write_report(self, job: Job, r, record: dict) -> str:
        """The report of a run, as a file next to its output: same folder, so it is listed, downloaded and deleted like the output."""
        data = report.build(job=job.job, customer=job.customer, schema=job.schema, result=r, inputs=record["inputs"], seconds=record["seconds"],
                            model_seconds=record["model_seconds"], at=record["at"])
        output = Path(r.output_path)
        name = output.name.split(".", 1)[0] + ".report.json"
        part = output.parent / (name + ".part")
        part.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        part.replace(output.parent / name)
        return name

    # ---- consumer flags
    def add_flag(self, customer: str, schema: str, field: str, note: str, kind: str = "wrong_value", row_key_field: str | None = None,
                 row_key_value: str | None = None, example: dict | None = None, reporter: str = "unknown", job: str | None = None) -> dict:
        """A flag belongs to the job whose output looks wrong. Without `job`, the customer's only job on that layout is taken; with several, the caller must say
        which; with none (an explicit run), the flag is for no job in particular and every run of that layout looks at it."""
        safe_name(customer, "customer")
        if not (Path(self.s.config_dir) / "customers" / f"{customer}.json").exists():
            raise ConfigError(f"unknown customer {customer!r}")
        spec = self.spec(schema, customer)  # also proves the schema exists
        mine = [j for j in self.all_jobs() if j.customer == customer and j.schema == schema]
        if job is not None:
            if job not in [j.job for j in mine]:
                raise ValueError(f"{customer} has no job {job!r} that makes {schema}" + (f"; its jobs for it are {', '.join(j.job for j in mine)}" if mine else ""))
        elif len(mine) == 1:
            job = mine[0].job
        elif mine:
            raise ValueError(f"{customer} has {len(mine)} jobs that make {schema} ({', '.join(j.job for j in mine)}): say which job's output looks wrong with `job`")
        if row_key_field is not None and row_key_field not in spec.fields:
            raise ValueError(f"row key field {row_key_field!r} is not a field of {schema}")
        key = (row_key_field, row_key_value) if row_key_field and row_key_value is not None else None
        return self.flags.add(customer, schema, field, note, kind, key, example, reporter, set(spec.fields), job).as_dict()

    def list_flags(self, customer: str | None = None, schema: str | None = None, status: str | None = None, job: str | None = None) -> list[dict]:
        return [f.as_dict() for f in self.flags.list(customer, schema, status, job)]

    def close_flag(self, flag_id: int, status: str, note: str = "") -> dict:
        return self.flags.close(flag_id, status, note).as_dict()

    # ---- setting up customers and jobs (these write files in the config directory; a person commits them)
    def create_customer(self, name: str, description: str = "") -> dict:
        path = Path(self.s.config_dir) / "customers" / f"{safe_name(name, 'customer')}.json"
        if path.exists():
            raise ConfigError(f"customer {name!r} already exists")
        path.write_text(json.dumps({"customer": name, "description": description}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return {"customer": name, "file": str(path)}

    def set_customer_rules(self, name: str, patch: dict) -> dict:
        """Replace the given top-level keys in a customer's rules file (null removes a key). The whole config is checked afterwards;
        if anything is inconsistent the file is restored and the problems are returned."""
        path = Path(self.s.config_dir) / "customers" / f"{safe_name(name, 'customer')}.json"
        if not path.exists():
            raise ConfigError(f"unknown customer {name!r}")
        unknown = set(patch) - RULE_KEYS
        if unknown:
            raise ConfigError(f"cannot set {sorted(unknown)}; allowed: {sorted(RULE_KEYS)}")
        before = path.read_text(encoding="utf-8")
        data = json.loads(before)
        for k, v in patch.items():
            if v is None:
                data.pop(k, None)
            else:
                data[k] = v
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        errors = check_config(self.s.config_dir)
        if errors:
            path.write_text(before, encoding="utf-8")
            return {"changed": [], "errors": errors}
        return {"changed": sorted(patch), "file": str(path), "errors": []}

    def create_job(self, name: str, customer: str, schema: str, sources: dict, output: str | None = None, schedule: str = "", description: str = "") -> dict:
        path = Path(self.s.config_dir) / "jobs" / f"{safe_name(name, 'job')}.json"
        if path.exists():
            raise ConfigError(f"job {name!r} already exists")
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {"job": name, "customer": customer, "schema": schema, "sources": sources, "output": output, "schedule": schedule, "description": description}
        path.write_text(json.dumps({k: v for k, v in data.items() if v not in (None, "")}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        errors = check_config(self.s.config_dir)
        if errors:
            path.unlink()
            return {"created": False, "errors": errors}
        return {"created": True, "file": str(path), "errors": []}

    # ---- jobs a customer makes itself
    @staticmethod
    def job_for_customer(job: dict) -> dict:
        """A customer sees what its job is called and does, and which uploaded files it reads, not where our storage is."""
        out = {k: v for k, v in job.items() if k not in ("sources", "output")}
        out["reads_uploads"] = {n: str(u)[9:] for n, u in (job.get("sources") or {}).items() if str(u).startswith("upload://")}
        return out

    def _customer_uri(self, plan: Plan | None, ref, what: str, output: bool = False) -> str:
        """A file name (an upload) or a cloud storage address, as a customer may write it in a job. Anything that could reach a file on this server is refused."""
        if not isinstance(ref, str) or not ref.strip():
            raise ConfigError(f"{what}: give the name of an uploaded file, for example catalog.csv")
        ref = ref.strip()
        if "://" not in ref:
            ref = "upload://" + ref
        if ref.startswith("upload://"):
            if output:
                raise ConfigError(f"{what}: results are held for download; only your own cloud storage (s3://, gs://, az://) can be a destination")
            try:
                describe(self._file_name(ref[9:]))  # a name whose format we cannot read is refused now, not at the first run
            except ValueError as e:
                raise ConfigError(f"{what}: {e}") from e
            kind = "upload"
        elif protocol_of(ref) in CUSTOMER_PROTOCOLS:
            kind = "bucket"
        else:
            raise ConfigError(f"{what}: use the name of an uploaded file, or an s3://, gs:// or az:// address of your own storage")
        if plan is not None and kind not in plan.storage:
            raise self._limit("storage", f"The {plan.name} plan does not read from or write to {kind} storage ({ref!r}); it allows {', '.join(plan.storage)}.")
        return ref

    def _customer_job_files(self, customer: str) -> list[Path]:
        if not self.jobs_dir.is_dir():
            return []
        return [p for p in sorted(self.jobs_dir.glob("*.json")) if json.loads(p.read_text(encoding="utf-8")).get("customer") == customer]

    def create_customer_job(self, customer: str, name: str, schema: str, sources: dict, description: str = "", output: str | None = None) -> dict:
        """A customer makes a job of its own: a target schema and the files it reads. The job is called <customer>--<name>. The customer's plan
        says how many jobs it may have and where it may read from; a job can never name a path on this server."""
        customer = safe_name(customer, "customer")
        if not (Path(self.s.config_dir) / "customers" / f"{customer}.json").exists():
            raise ConfigError(f"unknown customer {customer!r}")
        stored = customer_job_name(customer, name)
        if not isinstance(sources, dict) or not 1 <= len(sources) <= 2:
            raise ConfigError("sources must name one or two feeds, for example {\"catalog\": \"catalog.csv\"}")
        plan = self.plan_of(customer)
        uris = {safe_name(feed, "feed name"): self._customer_uri(plan, ref, f"source {feed!r}") for feed, ref in sources.items()}
        out = self._customer_uri(plan, output, "output", output=True) if output else None
        if not isinstance(schema, str) or schema_path(self.s.config_dir, schema, customer, self.schemas_dir) is None:
            raise ConfigError(f"no schema {schema!r}: the list of schemas shows the ones you can use")
        self.spec(schema, customer)  # fits this customer's own rules
        path = self.jobs_dir / f"{stored}.json"
        with self._lock:
            if path.exists() or job_file(self.s.config_dir, stored) is not None:
                raise ConfigError(f"you already have a job called {name!r}")
            if plan is not None and plan.max_jobs is not None and len(self._customer_job_files(customer)) >= plan.max_jobs:
                raise self._limit("jobs", f"The {plan.name} plan allows {plan.max_jobs} jobs of your own. Delete one, or move to a plan with more.")
            data = {"job": stored, "customer": customer, "schema": schema, "sources": uris, "output": out, "description": str(description)[:200]}
            self.jobs_dir.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({k: v for k, v in data.items() if v not in (None, "")}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        try:
            job = self.job(stored)
        except ConfigError:
            path.unlink()
            raise
        return {"created": True, **self.job_for_customer({"job": job.job, "customer": job.customer, "schema": job.schema, "sources": job.sources,
                                                           "schedule": job.schedule, "description": job.description})}

    def delete_customer_job(self, customer: str, job_name: str) -> dict:
        """A customer deletes a job it made. The operator's jobs for it cannot be deleted this way; the locked mapping of its schema stays."""
        stored = safe_name(job_name, "job")
        path = self.jobs_dir / f"{stored}.json"
        if not path.exists() or self.job(stored).customer != customer:
            raise KeyError(f"no job {job_name!r}")
        with self._lock:
            if stored in self._running:
                raise Busy(f"job {stored!r} is running; delete it when the run is finished")
            path.unlink()
        return {"deleted": stored}

    # ---- target schemas a customer brings
    def put_customer_schema(self, customer: str, doc) -> dict:
        """A customer adds a target schema of its own, or replaces one it added. Checked more tightly than the operator's files (see check_own_schema);
        the plan limits how many. A changed schema makes the next run map the data again, because a locked mapping is tied to the schema it was made for."""
        customer = safe_name(customer, "customer")
        if not (Path(self.s.config_dir) / "customers" / f"{customer}.json").exists():
            raise ConfigError(f"unknown customer {customer!r}")
        if len(json.dumps(doc, default=str)) > 100_000:
            raise ConfigError("the schema is larger than 100 KB")
        clean = check_own_schema(self.s.config_dir, doc)
        plan = self.plan_of(customer)
        path = self.schemas_dir / customer / f"{clean['schema']}.json"
        with self._lock:
            mine = self._own_schema_files(customer)
            if plan is not None and plan.max_own_schemas is not None and path not in mine and len(mine) >= plan.max_own_schemas:
                raise self._limit("own_schemas", f"The {plan.name} plan allows {plan.max_own_schemas} schemas of your own. Delete one, or move to a plan with more.")
            path.parent.mkdir(parents=True, exist_ok=True)
            before = path.read_text(encoding="utf-8") if path.exists() else None
            path.write_text(json.dumps(clean, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            try:
                self.spec(clean["schema"], customer)  # the customer's own rules (pins, synonyms) must fit it, as for a shipped schema
            except ConfigError:
                path.write_text(before, encoding="utf-8") if before is not None else path.unlink()
                raise
        return {"saved": True, "schema": clean["schema"], "fields": len(clean["fields"]), "replaced": before is not None}

    def draft_customer_schema(self, customer: str, upload: str, name: str, kind: str = "catalog", description: str = "") -> dict:
        """A draft schema from an example file the customer has uploaded: its columns and a type guessed for each. Nothing is saved; the customer
        reads the draft, changes it, and saves it with put_customer_schema."""
        customer = safe_name(customer, "customer")
        path = self.upload_path(customer, upload)
        if not path.exists():
            raise FileNotFoundError(f"upload {upload!r} is not there: send the example file first (files are kept {self.retention_days(customer):g} day(s))")
        try:
            columns, rows = read_example(Storage(self.cfg.storage_options), str(path))
        except (ValueError, ImportError, OSError, csv.Error) as e:
            raise ConfigError(f"the example {upload!r} cannot be read: " + str(e).replace(str(path), upload).replace(str(path.parent), "").strip()[:300]) from e
        out = draft_schema(columns, rows, name, kind, description)
        check_own_schema(self.s.config_dir, out["schema"])  # a draft the service would refuse is refused now, with the reason
        return out

    def delete_customer_schema(self, customer: str, schema_id: str) -> dict:
        customer = safe_name(customer, "customer")
        path = self.schemas_dir / customer / f"{safe_name(schema_id, 'schema')}.json"
        if not path.exists():
            raise KeyError(f"no schema {schema_id!r} of yours")
        using = [j.job for j in self.all_jobs() if j.customer == customer and j.schema == schema_id]
        if using:
            raise ConfigError(f"the job {using[0]} uses this schema; delete the job first")
        path.unlink()
        return {"deleted": schema_id}
