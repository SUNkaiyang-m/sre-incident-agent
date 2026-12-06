"""Audit log and metrics: everything the agent does, written down.

- audit.jsonl: one JSON object per event (alert, SIE call, classification,
  ranking, guardrail verdict, approval, tool call, verification, outcome).
  This is the audit trail the brief asks for.
- metrics.json: the measured numbers for the demo (alert->runbook latency,
  triage accuracy, time-to-healthy per case, SIE call counts, guardrail
  interceptions).
- triage.md: a human-readable summary of the run, per case.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class AuditLog:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("")

    def event(self, case: str, step: str, detail: dict[str, Any]) -> dict[str, Any]:
        entry = {"ts": now_iso(), "case": case, "step": step, **detail}
        with self.path.open("a") as fh:
            fh.write(json.dumps(entry, default=str) + "\n")
        return entry


class Metrics:
    def __init__(self) -> None:
        self.started = time.monotonic()
        self.cases: dict[str, dict[str, Any]] = {}
        self.sie_calls = 0
        self.sie_latency_s = 0.0
        self.sie_per_model: dict[str, int] = {}
        self.guardrail_blocked = 0
        self.guardrail_allowed = 0

    def case(self, case_id: str) -> dict[str, Any]:
        return self.cases.setdefault(case_id, {
            "case": case_id, "alert_received_at": None,
            "runbook_match_latency_s": None, "runbook": None,
            "runbook_score": None, "classification": None,
            "classification_score": None, "actions": [],
            "blocked": [], "time_to_healthy_s": None,
            "outcome": None, "verified": False,
        })

    def finish(self) -> dict[str, Any]:
        total = time.monotonic() - self.started
        latencies = [c["runbook_match_latency_s"] for c in self.cases.values()
                     if c.get("runbook_match_latency_s") is not None]
        latencies.sort()
        median = latencies[len(latencies) // 2] if latencies else None
        correct = sum(1 for c in self.cases.values()
                      if c.get("runbook") and c.get("expected_runbook")
                      and c["runbook"] == c["expected_runbook"])
        attempted = sum(1 for c in self.cases.values() if c.get("expected_runbook"))
        healthy = [c["time_to_healthy_s"] for c in self.cases.values()
                   if c.get("time_to_healthy_s") is not None]
        return {
            "total_run_s": round(total, 2),
            "cases": self.cases,
            "alert_to_runbook_match_latency_s": {
                "per_case": {c["case"]: c.get("runbook_match_latency_s")
                             for c in self.cases.values()},
                "median_s": median,
            },
            "triage_accuracy": {
                "correct": correct, "attempted": attempted,
                "accuracy": (correct / attempted) if attempted else None,
            },
            "time_to_healthy_s": {
                "per_case": {c["case"]: c.get("time_to_healthy_s")
                             for c in self.cases.values()},
                "median_s": (sorted(healthy)[len(healthy) // 2] if healthy else None),
            },
            "sie": {
                "calls": self.sie_calls,
                "total_latency_s": round(self.sie_latency_s, 2),
                "per_model": self.sie_per_model,
            },
            "guardrail": {
                "blocked": self.guardrail_blocked,
                "allowed": self.guardrail_allowed,
            },
        }


def render_triage_md(results: list[dict[str, Any]], metrics: dict[str, Any],
                     mode: str, sie_profile: str) -> str:
    lines = [
        "# SRE incident agent — triage report",
        "",
        f"- Mode: **{mode}** (SIE profile: {sie_profile})",
        f"- Generated: {now_iso()}",
        "",
        "## Cases",
        "",
    ]
    for r in results:
        lines += [
            f"### {r['case']} — {r.get('title', '')}",
            "",
            f"- Alert: `{r.get('alert_name', '')}` on {r.get('service', '')}",
            f"- Classification: {r.get('classification', '')} "
            f"(score {r.get('classification_score', '')})",
            f"- Runbook: {r.get('runbook', '')} "
            f"(reranker score {r.get('runbook_score', '')}, "
            f"match took {r.get('runbook_match_latency_s', '')}s)",
            f"- Actions: {', '.join(r.get('actions_taken', [])) or 'none'}",
            f"- Blocked by guardrail: {', '.join(r.get('blocked', [])) or 'none'}",
            f"- Outcome: **{r.get('outcome', '')}**",
            f"- Verified: {r.get('verification', '')}",
            f"- Time to healthy: {r.get('time_to_healthy_s', '')}s",
            "",
        ]
    lines += [
        "## Measured numbers",
        "",
        f"- Median alert -> runbook match latency: "
        f"{metrics['alert_to_runbook_match_latency_s']['median_s']}s",
        f"- Triage accuracy: {metrics['triage_accuracy']['correct']}/"
        f"{metrics['triage_accuracy']['attempted']}",
        f"- Median time to healthy: {metrics['time_to_healthy_s']['median_s']}s",
        f"- SIE calls: {metrics['sie']['calls']} "
        f"({metrics['sie']['total_latency_s']}s total)",
        f"- Guardrail: {metrics['guardrail']['blocked']} blocked, "
        f"{metrics['guardrail']['allowed']} allowed",
        "",
    ]
    return "\n".join(lines)
