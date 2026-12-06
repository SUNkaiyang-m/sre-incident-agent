"""Alerts: the shape of an Alertmanager webhook, normalized.

The demo generates alerts in this shape; a real Alertmanager would POST
the same fields. Only firing alerts are handled; resolved ones are ignored.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone


@dataclass
class Alert:
    id: str
    name: str
    service: str
    namespace: str = "production"
    severity: str = "critical"
    summary: str = ""
    description: str = ""
    labels: dict[str, str] = field(default_factory=dict)
    starts_at: str = ""

    def __post_init__(self) -> None:
        if not self.starts_at:
            self.starts_at = datetime.now(timezone.utc).isoformat()

    @property
    def text(self) -> str:
        """The text SIE reads: name + service + summary + description."""
        parts = [self.name, f"service {self.service}", self.summary, self.description]
        return ". ".join(p for p in parts if p)

    @classmethod
    def from_webhook(cls, payload: dict) -> "Alert | None":
        """Normalize one Alertmanager webhook payload. Returns None for a
        resolved alert (nothing to do) or an unreadable payload."""
        if payload.get("status") not in (None, "firing"):
            return None
        labels = payload.get("labels", {}) or {}
        annotations = payload.get("annotations", {}) or {}
        fingerprint = payload.get("fingerprint", "")[:8]
        return cls(
            id=f"AL-{fingerprint}" if fingerprint else "AL-?",
            name=labels.get("alertname", "UnknownAlert"),
            service=labels.get("service") or labels.get("app") or labels.get("job", ""),
            namespace=labels.get("namespace", "production"),
            severity=labels.get("severity", "critical"),
            summary=annotations.get("summary", ""),
            description=annotations.get("description", ""),
            labels=dict(labels),
            starts_at=payload.get("startsAt", ""),
        )
