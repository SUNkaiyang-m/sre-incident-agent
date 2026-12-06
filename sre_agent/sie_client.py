"""SIE client for the SRE incident agent.

Uses sie_sdk.SIEClient exactly as the Superlinked Cookbook recipes do:
make_client() reads SIE_API_KEY / SIE_BASE_URL from the environment (or a
.env file), and every model call goes through the guarded() wrapper, which
separates fatal refusals (bad key, unknown model, no credits) from transient
failures (timeout, busy server, model still loading).

SIE is REQUIRED in live mode: if the server cannot be reached, or a call is
refused, the run stops with SIE's message and writes no triage output.
There is no silent fallback to invented scores. The demo's --offline mode
(see offline.py) is a separate, explicitly labelled TF-IDF stand-in used
only for testing the cluster/guardrail machinery without SIE; its outputs
are stamped mode=offline-fallback and are never presented as SIE results.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import numpy as np
from sie_sdk import SIEClient
from sie_sdk.client.errors import SIEConnectionError, SIEError
from sie_sdk.types import Item

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - dotenv is in requirements
    def load_dotenv(*args: Any, **kwargs: Any) -> bool:
        return False


class SIEUnavailable(RuntimeError):
    """Raised when SIE cannot be used at all (no server, refused, bad config)."""


@dataclass
class SIEStats:
    calls: int = 0
    failures: int = 0
    total_latency_s: float = 0.0
    # model -> number of calls, for the metrics report.
    per_model: dict[str, int] = field(default_factory=dict)

    def record(self, model: str, latency_s: float, ok: bool) -> None:
        self.calls += 1
        self.total_latency_s += latency_s
        self.per_model[model] = self.per_model.get(model, 0) + 1
        if not ok:
            self.failures += 1


def make_client(rules: dict[str, Any]) -> SIEClient:
    """Build an SIE client from SIE_API_KEY / SIE_BASE_URL in env or .env.

    Mirrors the cookbook's make_client(): a base URL means SIE Cluster or
    SIE Local (the key is then optional); otherwise the key means SIE
    Serverless at https://api.superlinked.com.
    """
    load_dotenv()
    sie_cfg = rules.get("sie", {})
    api_key = os.environ.get("SIE_API_KEY", "").strip() or str(sie_cfg.get("api_key", "")).strip()
    base_url = os.environ.get("SIE_BASE_URL", "").strip() or str(sie_cfg.get("base_url", "")).strip()
    if not api_key and not base_url:
        raise SIEUnavailable(
            "No SIE endpoint configured. Set SIE_BASE_URL to a local SIE server "
            "(e.g. http://localhost:8080) or SIE_API_KEY for SIE Serverless "
            "(get one at https://console.superlinked.com/console/keys)."
        )
    base_url = base_url or "https://api.superlinked.com"
    timeout_s = float(sie_cfg.get("timeout_s", 300))
    return SIEClient(api_key=api_key or None, base_url=base_url, timeout_s=timeout_s)


def is_fatal(error: SIEError) -> bool:
    """A refusal (bad key, unknown model, no credits, bad input) never passes
    on retry, so the run stops. Anything else may pass and is transient."""
    name = type(error).__name__
    return name in {
        "InsufficientCreditsError",
        "AccountInactiveError",
        "GatedModelError",
        "SpendLimitError",
        "InvalidInputError",
        "ModelNotFoundError",
    } or "not found" in str(error).lower() and "model" in str(error).lower()


def describe(error: Exception) -> str:
    return f"{type(error).__name__}: {error}"


class SIE:
    """Guarded SIE calls with timing, for one agent run."""

    def __init__(self, client: SIEClient, rules: dict[str, Any], profile: str):
        self.client = client
        self.rules = rules
        self.profile = profile
        self.models = rules["models"][profile]
        self.stats = SIEStats()
        self.provision_timeout_s = float(rules["sie"].get("provision_timeout_s", 300))
        self._generation_available: bool | None = None

    # -- low-level guard -------------------------------------------------
    def _call(self, model: str, work: Callable[[], Any]) -> Any:
        started = time.monotonic()
        try:
            result = work()
        except SIEError as err:
            self.stats.record(model, time.monotonic() - started, ok=False)
            if is_fatal(err):
                raise SIEUnavailable(f"SIE refused the call to {model}: {describe(err)}") from err
            raise
        except (SIEConnectionError, ConnectionError, TimeoutError) as err:
            self.stats.record(model, time.monotonic() - started, ok=False)
            raise
        self.stats.record(model, time.monotonic() - started, ok=True)
        return result

    # -- capabilities ----------------------------------------------------
    def encode(self, texts: list[str]) -> np.ndarray:
        """Dense vectors, one per text. Returns an (n, d) array."""
        model = self.models["embed"]
        items = [Item(text=t) for t in texts]
        results = self._call(
            model,
            lambda: self.client.encode(
                model, items, provision_timeout_s=self.provision_timeout_s
            ),
        )
        if not isinstance(results, list):
            results = [results]
        vectors = []
        for r in results:
            dense = r["dense"] if isinstance(r, dict) else getattr(r, "dense")
            vectors.append(np.asarray(dense, dtype=float))
        return np.stack(vectors)

    def rerank(self, query: str, candidates: list[tuple[str, str]]) -> dict[str, float]:
        """Score every candidate against the query.

        candidates is a list of (item_id, text). Returns {item_id: score}.
        The server echoes each item's id in its score entry, so scores are
        matched back to candidates by id (not by position). A reply that
        does not score every candidate exactly once is a failed call.
        """
        model = self.models["rerank"]
        items = [Item(id=item_id, text=text) for item_id, text in candidates]
        result = self._call(
            model,
            lambda: self.client.score(
                model,
                Item(text=query),
                items,
                provision_timeout_s=self.provision_timeout_s,
            ),
        )
        scores = result["scores"] if isinstance(result, dict) else result.scores
        out: dict[str, float] = {}
        for entry in scores:
            if isinstance(entry, dict):
                item_id, score = str(entry.get("item_id")), entry.get("score")
            else:
                item_id, score = str(entry.item_id), entry.score
            if not isinstance(score, (int, float)) or score != score:  # NaN check
                raise SIEError(f"reranker returned a non-finite score for {item_id}: {score!r}")
            out[item_id] = float(score)
        wanted = {item_id for item_id, _ in candidates}
        if set(out) != wanted:
            raise SIEError(
                f"reranker did not score every candidate exactly once: "
                f"got {sorted(out)}, wanted {sorted(wanted)}"
            )
        return out

    def choose(self, text: str, question: str, options: dict[str, str]) -> dict[str, float]:
        """One choice question: a probability per option.

        The method depends on the profile (rules.yaml classify_method):
        - "extract": a GLiNER2.5-Decide choice question via client.extract.
        - "rerank": zero-shot classification with the cross-encoder -- each
          option description is scored against the text, then a softmax
          over the scores gives the probabilities. Used locally, where the
          small GLiNER model cannot answer choice questions.
        """
        method = self.models.get("classify_method", "extract")
        if method == "rerank":
            return self._choose_via_rerank(text, options)
        return self._choose_via_extract(text, question, options)

    def _choose_via_extract(self, text: str, question: str,
                            options: dict[str, str]) -> dict[str, float]:
        model = self.models["classify"]
        schema = {"choice": {"type": "choice", "instructions": question, "criteria": options}}
        reply = self._call(
            model,
            lambda: self.client.extract(
                model,
                Item(text=text),
                output_schema=schema,
                options={"overflow_policy": "error"},
                provision_timeout_s=self.provision_timeout_s,
            ),
        )
        return _read_choice_probabilities(reply, options)

    def _choose_via_rerank(self, text: str, options: dict[str, str]) -> dict[str, float]:
        """Score every option description against the text with the
        cross-encoder, then softmax the scores into probabilities."""
        import math

        scores = self.rerank(text, [(opt, desc) for opt, desc in options.items()])
        # Softmax over the cross-encoder logits (numerically stable).
        top = max(scores.values())
        exps = {opt: math.exp(s - top) for opt, s in scores.items()}
        total = sum(exps.values())
        return {opt: round(v / total, 4) for opt, v in exps.items()}

    def generate(self, prompt: str, max_new_tokens: int = 256) -> str:
        """Text generation. The local CPU image does not serve generation, so
        this raises SIEUnavailable there; the agent then assembles the note
        from runbook sections instead (see agent.py)."""
        model = self.models["generate"]
        result = self._call(
            model,
            lambda: self.client.generate(
                model, prompt, max_new_tokens=max_new_tokens, temperature=0.0,
                provision_timeout_s=self.provision_timeout_s,
            ),
        )
        text = result["text"] if isinstance(result, dict) else result.text
        return str(text).strip()

    def generation_available(self) -> bool:
        """Probe once, with a tiny call, whether this server serves
        generation. Cached: a failed probe is not retried."""
        if self._generation_available is not None:
            return self._generation_available
        try:
            out = self.generate("Reply with a single word: ok.", max_new_tokens=4)
            self._generation_available = bool(out)
        except Exception:
            self._generation_available = False
        return self._generation_available


def _read_choice_probabilities(reply: Any, options: dict[str, str]) -> dict[str, float]:
    """Parse a GLiNER choice reply into {option: probability}.

    Tolerant of the shapes the SDK returns: the reply is an ExtractResult
    whose payload holds the question id mapping to option probabilities.
    """
    data = reply
    # Unwrap SDK result objects to plain data.
    for attr in ("data", "result", "payload"):
        if hasattr(data, attr):
            data = getattr(data, attr)
    if isinstance(data, dict) and "choice" in data:
        data = data["choice"]
    if isinstance(data, dict) and "probabilities" in data:
        data = data["probabilities"]
    if not isinstance(data, dict):
        raise SIEError(f"choice reply has no probabilities: {reply!r}")
    values: dict[str, float] = {}
    for key, value in data.items():
        if key not in options:
            continue
        number = None
        if isinstance(value, (int, float)):
            number = float(value)
        elif isinstance(value, dict):
            for sub in ("probability", "score", "value"):
                if isinstance(value.get(sub), (int, float)):
                    number = float(value[sub])
                    break
        if number is None or not 0.0 <= number <= 1.0:
            raise SIEError(f"probability for {key} is not a number from 0 to 1: {value!r}")
        values[str(key)] = number
    missing = set(options) - set(values)
    if missing:
        raise SIEError(f"choice reply is missing options: {sorted(missing)}")
    return values
