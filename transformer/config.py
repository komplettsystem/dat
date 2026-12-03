import tomllib
from dataclasses import dataclass, field
from pathlib import Path

TASKS = ("propose_mapping", "repair_mapping", "review_fields", "choose_merge_key", "propose_enrichment",
         "review_extractions", "reconcile_conflicts", "classify_terms", "classify_choose", "classify_review")
PROVIDERS = ("openrouter", "claude-cli")
OUTPUT_FORMATS = ("parquet", "jsonl", "csv", "xlsx")
CLAUDE_ALIASES = ("haiku", "sonnet", "opus")
REASONING_EFFORTS = ("", "none", "minimal", "low", "medium", "high")


@dataclass(frozen=True)
class Config:
    provider: str = "openrouter"  # "openrouter", or "claude-cli" for the local `claude` command on your plan (no cost data)
    model: str = "anthropic/claude-haiku-5.5"  # used for every task not listed under [models]
    models: dict = field(default_factory=dict)  # task -> model id, to try different models per step
    max_cost_usd: float = 1.0  # openrouter: a run stops when the model calls have cost this much
    max_calls: int = 300  # claude-cli: a run stops after this many calls (there is no cost to cap)
    max_output_tokens: int = 16384  # openrouter: most one answer may hold, thinking included; an answer cut off by it is an error, not a result
    reasoning_effort: str = "none"  # openrouter: how much a model may think before it writes (none, minimal, low, medium, high); "" leaves it to the model's own default
    enrich_enabled: bool = True  # find values in free text and classify categories after a mapping is signed off
    enrich_policy: str = "fill_empty"  # default per field: fill_empty | suggest_only | reconcile | off
    enrich_exclude: tuple = ("id", "title", "description", "link", "image_link", "price", "sale_price", "availability", "item_group_id")
    enrich_min_precision: float = 0.9  # a field whose extractions are judged correct less often than this is dropped
    enrich_sample_rows: int = 25
    enrich_review_cases: int = 100  # per field: how many found values the model judges when the rules are made, spread across the customer's categories
    enrich_review_batch: int = 100  # cases in one judging call
    classify_max_values: int = 300  # distinct category labels per field the engine will classify
    classify_batch: int = 20
    classify_examples: int = 5  # example product titles shown with each category label
    output_format: str = "csv"  # csv | xlsx | jsonl | parquet. csv opens in any spreadsheet; parquet is smaller and typed, for pipelines
    category_as: str = "path"  # path | id: write a Google product category as its full English path (readable) or its numeric id (the same in every language). A customer can set its own
    output_compression: str = "auto"  # auto (snappy in parquet, none otherwise) | none | gzip | bz2 | xz | zstd | snappy (parquet)
    storage_options: dict = field(default_factory=dict)  # protocol -> options, e.g. {"s3": {"endpoint_url": "https://..."}}; never credentials
    flags_enabled: bool = True  # open consumer flags are shown to the model and force a recheck of a locked mapping
    max_parallel_runs: int = 2  # runs at the same moment on this server; more are told to retry shortly (a run is one Python thread at a time, and memory adds up)
    mask_samples: bool = True  # personal values in what the model sees are replaced by their shape (transformer/masking.py)
    retention_days: float = 1.0  # uploads, held outputs, failing example values and flag examples are deleted after this (a plan can set its own)
    customer_min_schedule_hours: int = 24  # a customer (API or MCP with a customer token) may schedule a job no more often than this; 0 lifts the limit
    invitation_requests: bool = False  # a public page where a person asks for an invitation; the operator answers by hand (transformer/signups.py). Off until the imprint and privacy text exist
    invitation_request_days: float = 30.0  # a request that nobody has handled is deleted after this
    merge_min_match: float = 0.8  # share of primary rows that must find a partner row in the other source
    max_iterations: int = 5
    sample_size: int = 200
    field_threshold: float = 0.95
    optional_threshold: float = 0.8
    overall_threshold: float = 0.9
    bias_factor: float = 2.0
    bias_min: float = 0.02
    max_resamples: int = 3
    seed: int = 7

    def __post_init__(self):
        unknown = set(self.models) - set(TASKS)
        if unknown:
            raise ValueError(f"[models] names unknown tasks {sorted(unknown)}; known: {list(TASKS)}")
        if self.enrich_policy not in ("fill_empty", "suggest_only", "reconcile", "off"):
            raise ValueError(f"enrich_policy must be fill_empty, suggest_only, reconcile or off, not {self.enrich_policy!r}")
        if self.output_format not in OUTPUT_FORMATS:
            raise ValueError(f"output_format must be one of {OUTPUT_FORMATS}, not {self.output_format!r}")
        if self.category_as not in ("path", "id"):
            raise ValueError(f"category_as must be path or id, not {self.category_as!r}")
        if self.reasoning_effort not in REASONING_EFFORTS:
            raise ValueError(f"reasoning_effort must be one of {REASONING_EFFORTS}, not {self.reasoning_effort!r}")
        if self.max_output_tokens < 1024:
            raise ValueError("max_output_tokens must be at least 1024")
        if self.max_parallel_runs < 1:
            raise ValueError("max_parallel_runs must be at least 1")
        if not self.retention_days > 0:
            raise ValueError("retention_days must be more than 0")
        if not self.invitation_request_days > 0:
            raise ValueError("invitation_request_days must be more than 0")
        if self.provider not in PROVIDERS:
            raise ValueError(f"provider must be one of {PROVIDERS}, not {self.provider!r}")
        if self.provider == "claude-cli":
            bad = [m for m in [self.model, *self.models.values()] if m not in CLAUDE_ALIASES]
            if bad:
                raise ValueError(f"provider claude-cli takes only {CLAUDE_ALIASES} as model names, not {bad}")

    def model_for(self, task: str) -> str:
        return self.models.get(task, self.model)


def load_config(path: str | Path) -> Config:
    with open(path, "rb") as f:
        return Config(**tomllib.load(f))
