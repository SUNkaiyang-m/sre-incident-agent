"""Runbooks: load, and rank against an alert with SIE.

Ranking is two stages, exactly like the cookbook's match_alerts_to_runbooks
recipe: embeddings pre-filter to the top-k runbooks, then a reranker scores
each one against the alert. Python applies the score limit and the
close-second margin; a best runbook under the limit is no_confident_match,
two runbooks within the margin is runbooks_close (both shown, no action).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import yaml


@dataclass
class Runbook:
    id: str
    title: str
    owner: str
    symptoms: str
    check: str
    mitigate: list[str]
    escalate: str
    actions: list[dict[str, Any]] = field(default_factory=list)

    @property
    def text(self) -> str:
        """What SIE reads for this runbook: title + symptoms + check."""
        return f"{self.title}. Symptoms: {self.symptoms} Check: {self.check}"


def load_runbooks(path: str | Path) -> list[Runbook]:
    data = yaml.safe_load(Path(path).read_text())
    out = []
    for raw in data.get("runbooks", []):
        out.append(Runbook(
            id=raw["id"], title=raw["title"], owner=raw.get("owner", ""),
            symptoms=raw.get("symptoms", ""), check=raw.get("check", ""),
            mitigate=list(raw.get("mitigate", [])),
            escalate=raw.get("escalate", ""),
            actions=list(raw.get("actions", [])),
        ))
    return out


@dataclass
class Ranking:
    runbook: Runbook | None
    score: float
    runner_up: Runbook | None
    runner_up_score: float
    status: str  # ok | no_confident_match | runbooks_close
    scores: dict[str, float]  # runbook id -> reranker score
    latency_s: float


def _cosine(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    a_norm = a / (np.linalg.norm(a, axis=1, keepdims=True) + 1e-9)
    b_norm = b / (np.linalg.norm(b, axis=1, keepdims=True) + 1e-9)
    return a_norm @ b_norm.T


def rank_runbooks(
    sie: Any,
    alert_text: str,
    runbooks: list[Runbook],
    rules: dict[str, Any],
    ranking_cfg: dict[str, Any] | None = None,
) -> Ranking:
    """Rank runbooks for one alert with SIE encode + score.

    `sie` is the guarded SIE client (sie_client.SIE). Raises SIEUnavailable
    when SIE refuses; transient failures propagate so the caller can mark
    the case needs_review. `ranking_cfg` overrides rules["ranking"] -- the
    agent passes the offline calibration when it runs in --offline mode.
    """
    import time

    started = time.monotonic()
    cfg = ranking_cfg if ranking_cfg is not None else rules["ranking"]
    top_k = int(cfg.get("prefilter_top_k", 3))

    # Stage 1: embeddings, cosine pre-filter to the top-k runbooks.
    vectors = np.asarray(sie.encode([alert_text] + [rb.text for rb in runbooks]),
                         dtype=float)
    sims = _cosine(vectors[:1], vectors[1:])[0]
    order = np.argsort(-sims)[:top_k]
    shortlist = [runbooks[int(i)] for i in order]

    # Stage 2: the reranker reads the alert against each shortlisted runbook.
    scores = sie.rerank(alert_text, [(rb.id, rb.text) for rb in shortlist])
    ranked = sorted(shortlist, key=lambda rb: scores[rb.id], reverse=True)
    best = ranked[0]
    best_score = float(scores[best.id])
    runner_up = ranked[1] if len(ranked) > 1 else None
    runner_up_score = float(scores[runner_up.id]) if runner_up is not None else 0.0

    min_score = float(cfg.get("min_rerank_score", 0.50))
    margin = float(cfg.get("close_margin", 0.10))
    if best_score < min_score:
        status = "no_confident_match"
    elif runner_up is not None and (best_score - runner_up_score) < margin:
        status = "runbooks_close"
    else:
        status = "ok"
    return Ranking(
        runbook=best if status == "ok" else None,
        score=best_score,
        runner_up=runner_up if status == "runbooks_close" else None,
        runner_up_score=runner_up_score,
        status=status,
        scores={rb.id: float(scores[rb.id]) for rb in shortlist},
        latency_s=time.monotonic() - started,
    )
