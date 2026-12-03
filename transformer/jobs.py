"""A job is one recurring piece of work for one customer: which feeds, which target schema, where the output goes, when it runs.

config/jobs/<job>.json:
  {"job": "acme_catalog", "customer": "acme", "schema": "google_merchant_product",
   "sources": {"catalog": "s3://landing/acme/catalog/*.csv.gz", "stock": "s3://landing/acme/stock/"},
   "output": "s3://warehouse/out", "schedule": "daily 03:00", "description": "..."}

The first source is the primary one. `schedule` is set by the customer, has no default, and a job without one is reported as a warning (forms: see schedule.py).
`python -m transformer run-due`, or `serve --scheduler`, runs the jobs that are due. `output` is optional: without it the base
output location of the run is used.

A customer makes jobs of its own (`Service.create_customer_job`). They are kept apart from the operator's files, in `state/customer_jobs/`, and
are named `<customer>--<name>`, so two customers never share a name and a file can be tied to its owner by its name alone.
"""
import json
from dataclasses import dataclass, field
from pathlib import Path

from .schemas import ConfigError, safe_name

KEYS = {"job", "customer", "schema", "sources", "output", "schedule", "description", "pins"}
MAX_PINS = 100  # changes one job may carry


@dataclass(frozen=True)
class Job:
    job: str
    customer: str
    schema: str
    sources: dict
    output: str | None = None
    schedule: str = ""
    description: str = ""
    pins: dict = field(default_factory=dict)  # target field -> the pipeline the customer chose for it in this job ([] leaves the field empty); only customers' jobs have them

    def warnings(self) -> list[str]:
        return [] if self.schedule else [f"job {self.job} has no schedule: nothing will run it unless someone starts it by hand. A customer sets one (for example daily 03:00)."]


PREFIX_SEP = "--"  # a customer's job is called <customer>--<name>; the name a customer chooses may not contain it


def customer_job_name(customer: str, name: str) -> str:
    """The stored name of a job a customer made: <customer>--<name>. The part the customer chooses is short and has no `--` in it."""
    safe_name(customer, "customer")
    if not isinstance(name, str) or PREFIX_SEP in name or len(name) > 40:
        raise ConfigError(f"bad job name {name!r}: letters, digits, _ . - only, at most 40 characters, and no double dash")
    return safe_name(f"{customer}{PREFIX_SEP}{safe_name(name, 'job name')}", "job name")


def job_file(config_dir: str | Path, name: str, customer_dir: str | Path | None = None) -> Path | None:
    """Where a job's file is: the operator's `config/jobs`, else the customers' folder. None when there is no such job."""
    name = safe_name(name, "job")
    for folder in (Path(config_dir) / "jobs", *([Path(customer_dir)] if customer_dir else [])):
        if (folder / f"{name}.json").exists():
            return folder / f"{name}.json"
    return None


def load_job(config_dir: str | Path, name: str, customer_dir: str | Path | None = None) -> Job:
    path = job_file(config_dir, name, customer_dir)
    if path is None:
        raise ConfigError(f"no job {name!r}: {Path(config_dir) / 'jobs' / (name + '.json')} does not exist")
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ConfigError(f"{path}: not valid JSON: {e}") from e
    extra = set(d) - KEYS
    if extra:
        raise ConfigError(f"{path}: unknown keys {sorted(extra)}")
    for key in ("customer", "schema", "sources"):
        if not d.get(key):
            raise ConfigError(f"{path}: missing {key!r}")
    if d.get("job", name) != name:
        raise ConfigError(f"{path}: `job` must equal the file name {name!r}")
    if customer_dir and path.parent == Path(customer_dir) and not name.startswith(f"{d['customer']}{PREFIX_SEP}"):
        raise ConfigError(f"{path}: a customer's job must be called {d['customer']}{PREFIX_SEP}<name>")  # the owner is the one in the name, never only the one in the file
    if not isinstance(d["sources"], dict) or not 1 <= len(d["sources"]) <= 2:
        raise ConfigError(f"{path}: `sources` must name one or two feeds as {{name: path or URI}}")
    if d.get("schedule"):
        from .schedule import parse_schedule
        try:
            parse_schedule(d["schedule"])
        except ConfigError as e:
            raise ConfigError(f"{path}: {e}") from e
    pins = d.get("pins", {})
    if not isinstance(pins, dict) or len(pins) > MAX_PINS or any(not isinstance(ops, list) for ops in pins.values()):
        raise ConfigError(f"{path}: `pins` must map a field to a list of steps ([] leaves it empty), at most {MAX_PINS}")
    return Job(name, d["customer"], d["schema"], d["sources"], d.get("output"), d.get("schedule", ""), d.get("description", ""), pins)


def list_jobs(config_dir: str | Path, customer_dir: str | Path | None = None) -> list[Job]:
    names = {p.stem for p in (Path(config_dir) / "jobs").glob("*.json")}
    if customer_dir and Path(customer_dir).is_dir():
        names |= {p.stem for p in Path(customer_dir).glob("*.json")}
    return [load_job(config_dir, n, customer_dir) for n in sorted(names)]
