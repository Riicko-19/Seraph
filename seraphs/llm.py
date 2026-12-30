"""
LLM access layer.

Every model call in the pipeline goes through `LLMClient.complete_json()`:
prompt in, validated Pydantic model out. Providers are tried in order and,
when all of them are exhausted, the call RAISES.

It never invents an answer. The module this supersedes
(`utils/llm_client.py`) ended its fallback chain by returning a fabricated
response that the caller could not distinguish from a real one. In a
compliance system that is the worst available failure mode: an invented
obligation looks exactly like a real one all the way to the audit report.

Callers catch `LLMUnavailable` / `LLMOutputInvalid` and mark the work item
DEGRADED. Degrade capability, never degrade truthfulness.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import time
from dataclasses import dataclass, field
from typing import MutableMapping, Protocol, Sequence, TypeVar

from pydantic import BaseModel, ValidationError

M = TypeVar("M", bound=BaseModel)


# =============================================================================
# Errors
# =============================================================================

class LLMError(Exception):
    """Base for every failure in this layer."""


class LLMUnavailable(LLMError):
    """No provider could be reached. Mark the item DEGRADED; do not fabricate."""


class LLMBudgetExceeded(LLMUnavailable):
    """Daily cost ceiling hit. Subclasses LLMUnavailable so callers degrade identically."""


class LLMOutputInvalid(LLMError):
    """Every provider returned output that would not validate against the schema."""


# =============================================================================
# Pricing / cost budget
# =============================================================================

# USD per 1M tokens as (input, output). These drive the spend ceiling, so a
# stale rate means a wrong ceiling -- never wrong pipeline output. Verify
# against current provider pricing when you set a real budget.
PRICING: dict[str, tuple[float, float]] = {
    "gemini-3.8-flash": (1.50, 7.50),   # rate from 2027-01-01; half that before
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "claude-sonnet-5": (3.00, 15.00),
    "claude-haiku-4-5-20251001": (1.00, 5.00),
    "gpt-4o": (2.50, 10.00),
}
DEFAULT_PRICE = (1.00, 5.00)


def estimate_cost(model: str, tokens_in: int, tokens_out: int) -> float:
    price_in, price_out = PRICING.get(model, DEFAULT_PRICE)
    return (tokens_in / 1_000_000 * price_in) + (tokens_out / 1_000_000 * price_out)


@dataclass
class CostBudget:
    """Daily spend ceiling. Compliance work plus an LLM is a runaway-spend shape:
    a retry loop over a large document can burn a month's budget overnight."""

    daily_limit_usd: float = 5.0
    spent_usd: float = 0.0

    def check(self) -> None:
        if self.spent_usd >= self.daily_limit_usd:
            raise LLMBudgetExceeded(
                f"daily LLM budget exhausted: ${self.spent_usd:.4f} of ${self.daily_limit_usd:.2f}"
            )

    def record(self, usd: float) -> None:
        self.spent_usd += usd


# =============================================================================
# Providers
# =============================================================================

@dataclass
class Completion:
    text: str
    model: str
    tokens_in: int
    tokens_out: int

    @property
    def cost_usd(self) -> float:
        return estimate_cost(self.model, self.tokens_in, self.tokens_out)


class Provider(Protocol):
    name: str
    model: str

    def complete(self, system: str, user: str, max_tokens: int, temperature: float) -> Completion:
        ...


class GeminiProvider:
    name = "gemini"

    def __init__(self, model: str | None = None, api_key: str | None = None):
        from google import genai  # raises ImportError if absent

        key = api_key or os.getenv("GOOGLE_API_KEY")
        if not key:
            raise LLMUnavailable("GOOGLE_API_KEY not set")
        self._client = genai.Client(api_key=key)
        self.model = model or os.getenv("LLM_PRIMARY_MODEL") or "gemini-3.8-flash"

    def complete(self, system: str, user: str, max_tokens: int, temperature: float) -> Completion:
        resp = self._client.models.generate_content(
            model=self.model,
            contents=user,
            config={"system_instruction": system, "temperature": temperature,
                    "max_output_tokens": max_tokens},
        )
        usage = resp.usage_metadata
        return Completion(
            text=resp.text or "",  # None when blocked; "" then fails validation
            model=self.model,
            tokens_in=(usage and usage.prompt_token_count) or 0,
            # Thinking tokens are billed as output but reported separately.
            tokens_out=((usage and usage.candidates_token_count) or 0)
            + ((usage and usage.thoughts_token_count) or 0),
        )


class ClaudeProvider:
    name = "claude"

    def __init__(self, model: str = "claude-sonnet-5", api_key: str | None = None):
        import anthropic

        key = api_key or os.getenv("ANTHROPIC_API_KEY")
        if not key:
            raise LLMUnavailable("ANTHROPIC_API_KEY not set")
        self._client = anthropic.Anthropic(api_key=key)
        self.model = model

    def complete(self, system: str, user: str, max_tokens: int, temperature: float) -> Completion:
        resp = self._client.messages.create(
            model=self.model,
            max_tokens=max_tokens,
            temperature=temperature,
            system=system,
            messages=[{"role": "user", "content": user}],
        )
        return Completion(
            text=resp.content[0].text,
            model=self.model,
            tokens_in=resp.usage.input_tokens,
            tokens_out=resp.usage.output_tokens,
        )


class OpenAIProvider:
    name = "openai"

    def __init__(self, model: str = "gpt-4o", api_key: str | None = None):
        import openai

        key = api_key or os.getenv("OPENAI_API_KEY")
        if not key:
            raise LLMUnavailable("OPENAI_API_KEY not set")
        self._client = openai.OpenAI(api_key=key)
        self.model = model

    def complete(self, system: str, user: str, max_tokens: int, temperature: float) -> Completion:
        resp = self._client.chat.completions.create(
            model=self.model,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            max_tokens=max_tokens,
            temperature=temperature,
        )
        return Completion(
            text=resp.choices[0].message.content or "",
            model=self.model,
            tokens_in=resp.usage.prompt_tokens,
            tokens_out=resp.usage.completion_tokens,
        )


def build_default_providers() -> list[Provider]:
    """Construct whichever providers are actually usable, in fallback order.

    A provider whose library or key is missing is skipped silently -- that is a
    configuration state, not an error. An empty list is an error, and
    complete_json() will say so rather than pretending.
    """
    providers: list[Provider] = []
    for factory in (GeminiProvider, ClaudeProvider, OpenAIProvider):
        try:
            providers.append(factory())  # type: ignore[abstract]
        except (ImportError, LLMUnavailable):
            continue
    return providers


# =============================================================================
# JSON extraction
# =============================================================================

_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)


def extract_json(text: str) -> str:
    """Pull a JSON object out of a model response.

    Models wrap JSON in fences and preamble regardless of instructions, so this
    is a normal path, not an error path.
    """
    body = text.strip()
    fenced = _FENCE.search(body)
    if fenced:
        body = fenced.group(1).strip()
    start, end = body.find("{"), body.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no JSON object found in response")
    return body[start : end + 1]


# =============================================================================
# Client
# =============================================================================

@dataclass
class CallMeta:
    """Provenance for one completed call. Every record the pipeline writes
    carries this, so how a result was produced is always answerable."""

    provider: str
    model: str
    cost_usd: float
    cache_hit: bool
    attempts: int
    repaired: bool = False


@dataclass
class LLMClient:
    providers: Sequence[Provider] = field(default_factory=build_default_providers)
    cache: MutableMapping[str, str] = field(default_factory=dict)
    budget: CostBudget = field(default_factory=CostBudget)
    max_attempts_per_provider: int = 2
    backoff_base: float = 1.0
    backoff_cap: float = 30.0
    sleep = staticmethod(time.sleep)

    # -- internals ---------------------------------------------------------

    def _cache_key(self, system: str, user: str, schema: type[BaseModel]) -> str:
        raw = f"{schema.__name__}\x00{system}\x00{user}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _backoff(self, attempt: int) -> float:
        # Full jitter. Without it, everything that failed during one outage
        # retries in lockstep and recreates the herd that caused the failure.
        return random.uniform(0, min(self.backoff_base * 2**attempt, self.backoff_cap))

    @staticmethod
    def _is_transient(exc: Exception) -> bool:
        blob = f"{type(exc).__name__} {exc}".lower()
        markers = ("timeout", "timed out", "rate limit", "429", "500", "502",
                   "503", "504", "overloaded", "connection", "temporarily")
        return any(m in blob for m in markers)

    # -- public ------------------------------------------------------------

    def complete_json(
        self,
        *,
        system: str,
        user: str,
        schema: type[M],
        max_tokens: int = 4096,
        temperature: float = 0.1,
    ) -> tuple[M, CallMeta]:
        """Return a validated `schema` instance, or raise.

        Order of defence:
          1. cache        -- identical prompt never costs twice
          2. budget       -- refuse to spend past the daily ceiling
          3. per provider -- transient retry with jittered backoff
          4. one repair   -- hand the validation error back to the model
          5. next provider
          6. raise        -- never a fabricated answer
        """
        key = self._cache_key(system, user, schema)
        if key in self.cache:
            # The model that wrote the answer is stored with it. Reporting
            # "cache:cache" lost the provenance every obligation row promises.
            entry = json.loads(self.cache[key])
            if entry.keys() != {"provider", "model", "output"}:  # pre-provenance row
                entry = {"provider": "cache", "model": "unknown", "output": entry}
            return (
                schema.model_validate(entry["output"]),
                CallMeta(entry["provider"], entry["model"], 0.0, cache_hit=True, attempts=0),
            )

        if not self.providers:
            raise LLMUnavailable(
                "no LLM provider configured -- set GOOGLE_API_KEY, ANTHROPIC_API_KEY or OPENAI_API_KEY"
            )

        self.budget.check()

        attempts = 0
        last_invalid: Exception | None = None
        last_transport: Exception | None = None

        for provider in self.providers:
            prompt, repaired = user, False

            for attempt in range(self.max_attempts_per_provider):
                attempts += 1
                try:
                    completion = provider.complete(system, prompt, max_tokens, temperature)
                except Exception as exc:  # transport / provider-side failure
                    last_transport = exc
                    if self._is_transient(exc) and attempt < self.max_attempts_per_provider - 1:
                        self.sleep(self._backoff(attempt))
                        continue
                    break  # terminal for this provider -- try the next one

                self.budget.record(completion.cost_usd)

                try:
                    payload = extract_json(completion.text)
                    model_obj = schema.model_validate_json(payload)
                except (ValueError, ValidationError) as exc:
                    last_invalid = exc
                    if not repaired:
                        # One repair pass: show the model exactly what broke.
                        prompt = (
                            f"{user}\n\n---\nYour previous reply could not be parsed into the "
                            f"required schema.\nError: {exc}\nReturn ONLY valid JSON matching "
                            f"the schema. No prose, no code fences."
                        )
                        repaired = True
                        continue
                    break  # this provider cannot comply -- try the next one

                self.cache[key] = json.dumps({
                    "provider": provider.name, "model": completion.model,
                    "output": model_obj.model_dump(mode="json"),
                })
                return model_obj, CallMeta(
                    provider=provider.name,
                    model=completion.model,
                    cost_usd=completion.cost_usd,
                    cache_hit=False,
                    attempts=attempts,
                    repaired=repaired,
                )

        if last_invalid is not None:
            raise LLMOutputInvalid(
                f"no provider produced valid {schema.__name__} after {attempts} attempts: {last_invalid}"
            ) from last_invalid
        raise LLMUnavailable(
            f"all {len(self.providers)} provider(s) failed after {attempts} attempts: {last_transport}"
        ) from last_transport
