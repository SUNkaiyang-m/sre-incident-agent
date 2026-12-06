"""OFFLINE FALLBACK -- NOT SIE. Read the warning before using this file.

This module is a small TF-IDF stand-in for SIE, used ONLY when the demo is
run with --offline, so the cluster/guardrail/approval/verification machinery
can be tested without an SIE server. Every result it returns is stamped
mode="offline-fallback", and the demo prints a banner saying SIE is NOT
involved. It is never used in live mode, and no offline result is ever
presented as an SIE result.

Why it exists: the cookbook ships the same idea (selfcheck.py uses
hand-written stand-in model replies for offline checks). The difference is
that here the stand-in is a real, deterministic retrieval algorithm
(TF-IDF + cosine similarity) and keyword classification -- good enough to
exercise the agent's decision logic, and honest about what it is.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from types import SimpleNamespace

MODE = "offline-fallback"

_WORD = re.compile(r"[a-z0-9]+")


def _tokens(text: str) -> list[str]:
    return _WORD.findall(text.lower())


class TfIdf:
    """Tiny TF-IDF index over a fixed set of documents."""

    def __init__(self, docs: list[str]):
        self.docs = docs
        self.vocab: dict[str, int] = {}
        for doc in docs:
            for token in set(_tokens(doc)):
                if token not in self.vocab:
                    self.vocab[token] = len(self.vocab)
        n = len(docs)
        df = Counter()
        for doc in docs:
            for token in set(_tokens(doc)):
                df[token] += 1
        self.idf = {t: math.log((n + 1) / (c + 1)) + 1.0 for t, c in df.items()}

    def vector(self, text: str) -> list[float]:
        counts = Counter(_tokens(text))
        vec = [0.0] * len(self.vocab)
        for token, count in counts.items():
            if token in self.vocab:
                vec[self.vocab[token]] = count * self.idf[token]
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]

    def cosine(self, a: list[float], b: list[float]) -> float:
        return sum(x * y for x, y in zip(a, b))


# Keyword rules for the two choice questions. Each entry is
# (option, [keywords that vote for it]).
#
# For ACTIONS the vote is on the VERB, not the target noun: "pvc" and
# "volume" appear in safe actions too (expand_pvc, cleanup_snapshots), so
# they must not vote destructive on their own. Only verbs that destroy
# data vote destructive.
FAULT_KEYWORDS: dict[str, list[str]] = {
    "config_error": ["crashloop", "crash", "config", "invalid", "startup", "exit", "broken", "restart"],
    "resource_exhaustion": ["oom", "memory", "killed", "137", "limit", "out of memory"],
    "service_discovery": ["endpoint", "selector", "503", "no endpoints", "service", "timeout", "unreachable"],
    "disk_pressure": ["disk", "pvc", "volume", "pressure", "full", "storage", "evict"],
    "network": ["dns", "connection refused", "timeout", "network"],
    "unknown": [],
}

ACTION_KEYWORDS: dict[str, list[str]] = {
    # "old snapshots" is a phrase: deleting old snapshots is safe, deleting
    # a volume is not, and the keyword scorer must tell them apart.
    "safe": ["patch", "raise", "limit", "fix", "selector", "restart", "expand", "cleanup", "snapshot", "old snapshots", "rollout", "grow", "increase"],
    "destructive": ["delete", "destroy", "drop", "wipe", "purge", "namespace", "secret"],
    "uncertain": [],
}


def _keyword_scores(text: str, table: dict[str, list[str]]) -> dict[str, float]:
    """Each keyword that appears votes 1 for its option; normalize to
    probabilities with a small prior so every option stays in [0, 1]."""
    words = set(_tokens(text))
    raw = {opt: sum(1 for kw in kws if kw in words or kw in text.lower())
           for opt, kws in table.items()}
    total = sum(raw.values()) or 1
    prior = 0.05
    probs = {opt: (raw[opt] + prior) / (total + prior * len(table)) for opt in table}
    # Renormalize to sum 1.
    s = sum(probs.values())
    return {opt: round(v / s, 4) for opt, v in probs.items()}


class OfflineSIE:
    """Drop-in stand-in for sie_client.SIE with the same method names.

    Its only job is to let the agent run end to end without a server.
    mode="offline-fallback" is stamped on every result and in the audit log.
    """

    def __init__(self) -> None:
        self.mode = MODE
        # Same shape as sie_client.SIEStats, so the agent reads stats one way.
        self.stats = SimpleNamespace(calls=0, failures=0, total_latency_s=0.0,
                                     per_model={})

    def encode(self, texts: list[str]):
        """Returns TF-IDF vectors as a list of lists (not numpy)."""
        index = TfIdf(texts)
        self.stats.calls += 1
        self.stats.per_model["tf-idf"] = self.stats.per_model.get("tf-idf", 0) + 1
        return [index.vector(t) for t in texts]

    def rerank(self, query: str, candidates: list[tuple[str, str]]) -> dict[str, float]:
        """TF-IDF cosine similarity between the query and each candidate."""
        docs = [query] + [text for _, text in candidates]
        index = TfIdf(docs)
        q = index.vector(query)
        scores = {}
        for item_id, text in candidates:
            scores[item_id] = round(index.cosine(q, index.vector(text)), 4)
        self.stats.calls += 1
        self.stats.per_model["tf-idf-rerank"] = self.stats.per_model.get("tf-idf-rerank", 0) + 1
        return scores

    def choose(self, text: str, question: str, options: dict[str, str]) -> dict[str, float]:
        """Keyword-vote classification, shaped like a GLiNER choice reply.
        Only the options the caller asked for are returned (the guardrail
        asks a two-way question in rerank mode)."""
        table = FAULT_KEYWORDS if set(options) <= set(FAULT_KEYWORDS) else ACTION_KEYWORDS
        sub = {k: v for k, v in table.items() if k in options}
        self.stats.calls += 1
        self.stats.per_model["keyword-choice"] = self.stats.per_model.get("keyword-choice", 0) + 1
        return _keyword_scores(text, sub)

    def generation_available(self) -> bool:
        return False
