"""Plans: what a customer may do on a shared service. `config/plans.json`, versioned in git like every other rule.

  {"default": "free", "upgrade": "https://rules.work",
   "plans": {"free": {"schedule_min_hours": null, "storage": ["upload"], "max_file_mb": 5, ...}, "paid": {...}}}

A customer names its plan in `config/customers/<name>.json` (`"plan": "paid"`); a customer without one gets the default plan.
Without a plans file nothing is limited (a laptop, or a service run for one organisation). Limits apply to calls made with a
customer token (HTTP API, MCP with a customer) and to scheduled runs; the administrator token and the command line are not limited.
A key left out means no limit, except `schedule_min_hours` (left out or null: the customer cannot schedule) and `storage`
(left out: uploads only).
"""
import json
from dataclasses import dataclass
from pathlib import Path

from .schemas import ConfigError

STORAGE_KINDS = {"upload", "bucket", "local"}  # local paths exist for the administrator's own jobs and for tests
NUMBER_KEYS = {"max_file_mb", "max_rows", "max_excel_rows", "max_json_mb", "min_minutes_between_runs", "max_runs_per_day",
               "max_model_cost_usd_per_month", "max_cache_mb", "retention_days", "schedule_min_hours", "max_jobs", "max_own_schemas"}
RETIRED_KEYS = {"max_new_mappings_per_month"}  # counting mappings was dropped: the model budget is the limit. A plans file written before still loads; the key does nothing
KEYS = NUMBER_KEYS | RETIRED_KEYS | {"description", "storage", "cache_identical_runs"}


class PlanLimit(ValueError):
    """A customer asked for something its plan does not allow. With `retry_after` (seconds) waiting fixes it (HTTP 429,
    code quota_exceeded); without, only a different plan does (HTTP 403, code not_in_plan)."""

    def __init__(self, limit: str, message: str, retry_after: int | None = None, upgrade: str = ""):
        super().__init__(message)
        self.limit, self.retry_after, self.upgrade = limit, retry_after, upgrade

    @property
    def code(self) -> str:
        return "quota_exceeded" if self.retry_after is not None else "not_in_plan"

    def as_dict(self) -> dict:
        out = {"error": str(self), "code": self.code, "limit": self.limit}
        if self.retry_after is not None:
            out["retry_after_seconds"] = self.retry_after
        if self.upgrade:
            out["upgrade"] = self.upgrade
        return out


@dataclass(frozen=True)
class Plan:
    name: str
    description: str = ""
    schedule_min_hours: float | None = None  # None: no scheduling on this plan
    storage: tuple = ("upload",)
    max_file_mb: float | None = None  # per run, summed over the files of all sources, as stored (compressed)
    max_rows: int | None = None  # per run, counted while reading
    max_excel_rows: int | None = None  # the same for an .xlsx source, which reads about nine times slower per row
    max_json_mb: float | None = None  # for a .json source (one big array), which is loaded whole into memory; .jsonl is read line by line
    min_minutes_between_runs: float | None = None  # per job
    max_runs_per_day: int | None = None  # UTC day, runs that were not answered from the result cache
    max_model_cost_usd_per_month: float | None = None
    max_cache_mb: float | None = None  # uploads plus outputs held for the customer
    retention_days: float | None = None  # uploads, outputs and failing examples are deleted after this; None: the config.toml default
    cache_identical_runs: bool = True  # the same input again returns the earlier result and is not counted as a run
    max_jobs: int | None = None  # jobs a customer may have made itself (the operator's jobs for it do not count)
    max_own_schemas: int | None = None  # target schemas a customer may have uploaded itself


@dataclass(frozen=True)
class Plans:
    plans: dict
    default: str
    upgrade: str = ""

    def get(self, name: str | None) -> Plan:
        return self.plans[name or self.default]


def parse_plans(data: dict, where: str = "plans.json") -> Plans:
    plans_in = data.get("plans")
    if not isinstance(plans_in, dict) or not plans_in:
        raise ConfigError(f"{where}: `plans` must name at least one plan")
    extra = set(data) - {"default", "upgrade", "plans"}
    if extra:
        raise ConfigError(f"{where}: unknown keys {sorted(extra)}")
    plans = {}
    for name, p in plans_in.items():
        at = f"{where}: plan {name!r}"
        if not isinstance(p, dict):
            raise ConfigError(f"{at} must be an object")
        bad = set(p) - KEYS
        if bad:
            raise ConfigError(f"{at}: unknown keys {sorted(bad)}")
        for k in NUMBER_KEYS & set(p):
            v = p[k]
            if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0):
                raise ConfigError(f"{at}: {k} must be null or a number of at least 0")
        storage = p.get("storage", ["upload"])
        if not isinstance(storage, list) or not storage or set(storage) - STORAGE_KINDS:
            raise ConfigError(f"{at}: storage must be a list drawn from {sorted(STORAGE_KINDS)}")
        if "cache_identical_runs" in p and not isinstance(p["cache_identical_runs"], bool):
            raise ConfigError(f"{at}: cache_identical_runs must be true or false")
        plans[name] = Plan(name, p.get("description", ""), storage=tuple(storage),
                           **{k: p[k] for k in NUMBER_KEYS & set(p)}, **({"cache_identical_runs": p["cache_identical_runs"]} if "cache_identical_runs" in p else {}))
    default = data.get("default")
    if default not in plans:
        raise ConfigError(f"{where}: `default` must name one of the plans {sorted(plans)}")
    return Plans(plans, default, str(data.get("upgrade", "")))


def load_plans(config_dir: str | Path) -> Plans | None:
    """The plans of a config directory, or None when there is no plans file (nothing is limited)."""
    path = Path(config_dir) / "plans.json"
    if not path.exists():
        return None
    try:
        return parse_plans(json.loads(path.read_text(encoding="utf-8")), str(path))
    except json.JSONDecodeError as e:
        raise ConfigError(f"{path}: not valid JSON: {e}") from e
