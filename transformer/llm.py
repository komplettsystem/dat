"""The model interface. The engine only ever calls `complete(task, payload)`."""
import json
import os
import subprocess
import tempfile
import time
import urllib.request

from .config import Config
from .prompts import render


class BudgetExceeded(RuntimeError):
    pass


class ModelAnswerError(RuntimeError):
    """The model gave no usable answer (cut off, or empty). The message is plain words: a customer sees it."""


class LLM:
    def complete(self, task: str, payload: dict) -> str:
        raise NotImplementedError


class OpenRouterLLM(LLM):
    """OpenRouter chat completions. Each task uses the model the config names for it."""
    URL = "https://openrouter.ai/api/v1/chat/completions"

    def __init__(self, cfg: Config, api_key: str | None = None, max_tokens: int | None = None):
        self.cfg = cfg
        self.max_tokens = max_tokens or cfg.max_output_tokens
        self.api_key = api_key or os.environ.get("OPENROUTER_API_KEY")
        if not self.api_key:
            raise RuntimeError("OPENROUTER_API_KEY is not set")
        self.spent = 0.0  # US dollars, as reported by OpenRouter
        self.by_task: dict[str, dict] = {}

    def complete(self, task: str, payload: dict) -> str:
        system, user = render(task, payload)
        model = self.cfg.model_for(task)
        request = {"model": model, "max_tokens": self.max_tokens, "usage": {"include": True},
                   "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        if self.cfg.reasoning_effort:
            request["reasoning"] = {"effort": self.cfg.reasoning_effort}
        body = json.dumps(request).encode()
        for _ in range(2):  # an empty answer that was not cut off gets one more try; every try is paid for and counted
            if self.spent >= self.cfg.max_cost_usd:
                raise BudgetExceeded(f"spent ${self.spent:.4f}, limit max_cost_usd = {self.cfg.max_cost_usd}")
            req = urllib.request.Request(self.URL, data=body, headers={
                "content-type": "application/json", "authorization": f"Bearer {self.api_key}"})
            with urllib.request.urlopen(req, timeout=180) as resp:
                data = json.load(resp)
            usage = data["usage"]
            t = self.by_task.setdefault(task, {"model": model, "calls": 0, "cost": 0.0, "in": 0, "out": 0})
            t["calls"] += 1
            t["cost"] += usage["cost"]
            t["in"] += usage["prompt_tokens"]
            t["out"] += usage["completion_tokens"]
            self.spent += usage["cost"]
            choice = data["choices"][0]
            text = (choice.get("message") or {}).get("content")
            if choice.get("finish_reason") == "length":  # not retried: the same request would be cut off again, at the same price
                thought = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
                raise ModelAnswerError(f"The model ran out of room before it finished its answer (limit {self.max_tokens} tokens"
                                       + (f", {thought} of them spent thinking" if thought else "") + f", step {task}).")
            if isinstance(text, str) and text.strip():
                return text
        raise ModelAnswerError(f"The model returned an empty answer twice (step {task}).")


class ClaudeCliLLM(LLM):
    """The local `claude` command, signed in as the user: plan usage instead of per-token cost.

    No tools, no saved session, no project settings. Only the aliases haiku, sonnet and opus exist here.
    """

    def __init__(self, cfg: Config, command: str = "claude"):
        self.cfg = cfg
        self.command = command
        self.spent = 0.0  # unknown on a plan; stays 0
        self.by_task: dict[str, dict] = {}
        self.calls = 0

    def complete(self, task: str, payload: dict) -> str:
        if self.calls >= self.cfg.max_calls:
            raise BudgetExceeded(f"{self.calls} calls, limit max_calls = {self.cfg.max_calls}")
        system, user = render(task, payload)
        model = self.cfg.model_for(task)
        self.calls += 1
        r = subprocess.run([self.command, "-p", "--model", model, "--no-session-persistence", "--tools", "", "--setting-sources", ""],
                           input=f"{system}\n\nINPUT:\n{user}", capture_output=True, text=True, cwd=tempfile.gettempdir(), timeout=600)
        if r.returncode != 0:
            raise RuntimeError(f"claude exited {r.returncode}: {r.stderr.strip()[:300]}")
        t = self.by_task.setdefault(task, {"model": model, "calls": 0, "cost": 0.0, "in": 0, "out": 0})
        t["calls"] += 1
        return r.stdout


def make_llm(cfg: Config) -> LLM:
    return ClaudeCliLLM(cfg) if cfg.provider == "claude-cli" else OpenRouterLLM(cfg)


class CountingLLM(LLM):
    """Wraps any LLM and counts calls, so a run can state how many model calls it cost."""

    def __init__(self, inner: LLM):
        self.inner = inner
        self.tasks: list[str] = []
        self.seconds = 0.0  # time spent waiting for the model, all calls together
        self.mask = None  # a function payload -> payload, set by the engine: personal values never leave as they are

    @property
    def calls(self) -> int:
        return len(self.tasks)

    @property
    def spent(self) -> float:
        return getattr(self.inner, "spent", 0.0)

    def complete(self, task: str, payload: dict) -> str:
        self.tasks.append(task)
        started = time.monotonic()
        try:
            return self.inner.complete(task, self.mask(payload) if self.mask else payload)
        finally:
            self.seconds += time.monotonic() - started
