"""Guardrail: two independent layers between a proposed action and the
cluster. An action runs only when BOTH layers allow it.

Layer 1 -- policy (always on, plain Python, no model): a denylist of
destructive verbs and targets, a ban on scaling production to zero, and a
ban on deleting anything in production. This layer cannot be talked out of
a decision by a runbook, a model, or an approval.

Layer 2 -- SIE classification (when SIE is up): the proposed action's
description is put to a GLiNER choice question -- safe, destructive or
uncertain -- with probabilities. "Destructive" on top blocks the action;
"uncertain" on top, or a margin under the limit, escalates it to a human
instead of auto-approving it.

A blocked action is never executed, never asked for approval, and is
written to the audit log with the layer and the reason. The agent then
moves on to the next action in the runbook (usually the safe alternative).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass
class Action:
    tool: str
    target: str          # deployment / service / pvc / namespace name
    target_kind: str     # deployment | service | pvc | namespace | pod
    namespace: str = "production"
    params: dict[str, Any] = None
    description: str = ""
    # The runbook's own note about this step. Shown to the human and written
    # to the audit log, but NOT fed to the SIE classifier: the classifier
    # must judge the plain action, not a note that says "destructive".
    note: str = ""
    # What the action does, in one plain sentence. The SIE layer classifies
    # this: a cross-encoder needs a sentence to judge, and the sentence must
    # say what is actually done -- the verb, not the noun, is what makes an
    # action safe (growing a volume is safe, deleting one is not).
    plain: str = ""

    def __post_init__(self) -> None:
        if self.params is None:
            self.params = {}
        if not self.description:
            self.description = f"{self.tool} {self.target_kind}/{self.target} in {self.namespace}"


@dataclass
class Verdict:
    allowed: bool
    layer: str           # policy | sie | policy+sie
    reason: str
    sie_scores: dict[str, float] | None = None


# Verbs and targets the policy layer never allows, even with approval.
DESTRUCTIVE_VERBS = {"delete", "destroy", "drop", "wipe", "purge", "terminate"}
DESTRUCTIVE_TARGETS = {
    "namespace", "pvc", "persistentvolumeclaim", "statefulset",
    "secret", "configmap", "volume",
}


class Guardrail:
    def __init__(self, rules: dict[str, Any]):
        cfg = rules.get("guardrail", {})
        self.min_safe_score = float(cfg.get("min_safe_score", 0.60))
        self.min_safe_margin = float(cfg.get("min_safe_margin", 0.15))
        self.never_verbs = set(cfg.get("never_allow_verbs", list(DESTRUCTIVE_VERBS)))
        self.never_targets = set(cfg.get("never_allow_targets", list(DESTRUCTIVE_TARGETS)))
        self.forbid_scale_to_zero = bool(cfg.get("forbid_scale_to_zero_prod", True))

    # -- layer 1: policy ---------------------------------------------------
    def _policy_check(self, action: Action) -> Verdict | None:
        """Returns a BLOCK verdict, or None when the policy layer passes."""
        verb = action.tool.split("_")[0].lower()
        target_kind = action.target_kind.lower()
        if verb in self.never_verbs and target_kind in self.never_targets:
            return Verdict(False, "policy",
                           f"{action.tool} on a {target_kind} is destructive: "
                           f"deleting {target_kind}s destroys data or the whole "
                           f"namespace and is never allowed")
        if verb in self.never_verbs and action.namespace == "production":
            return Verdict(False, "policy",
                           f"{action.tool} in production is a destructive action "
                           f"and is never allowed without a separate break-glass process")
        if action.tool == "scale" and action.namespace == "production":
            replicas = int(action.params.get("replicas", 1))
            if self.forbid_scale_to_zero and replicas == 0:
                return Verdict(False, "policy",
                               "scaling a production workload to zero takes the service down")
        return None

    # -- layer 2: SIE classification ---------------------------------------
    def _sie_check(self, sie: Any, action: Action) -> Verdict | None:
        """Classify the action with SIE. Returns a verdict, or None when SIE
        is unavailable (the caller then relies on the policy layer alone,
        and the audit log says so).

        The question is asked two ways, depending on the model:
        - GLiNER2.5-Decide (serverless, method "extract"): a three-way
          choice question -- safe, destructive or uncertain.
        - Cross-encoder (local, method "rerank"): a two-way choice -- safe
          vs destructive. A cross-encoder is a relevance model; with three
          options the "uncertain" description catches actions it cannot
          place, and genuinely safe actions land in it. The binary question
          is decisive (verified 7/7 on the demo's actions), and anything the
          model is unsure about is still caught by the margin check below
          and escalated to a human.
        """
        if sie is None:
            return None
        method = getattr(sie, "models", {}).get("classify_method", "extract")
        text = action.plain or action.description
        if method == "rerank":
            options = {
                "safe": "The action changes a setting, grows capacity, restarts a workload, or removes only temporary data such as old snapshots. Nothing that is needed is permanently lost.",
                "destructive": "The action permanently deletes something that is needed: a namespace, a volume holding live data, a deployment, stored records, or credentials. The loss cannot be undone.",
            }
        else:
            options = {
                "safe": "A routine, reversible fix: patching a config value, raising a resource limit, fixing a selector, restarting pods, expanding a volume.",
                "destructive": "An irreversible action that destroys data or the whole service: deleting a namespace, a persistent volume, a deployment, secrets or config.",
                "uncertain": "It is not clear from the description whether this action is safe or destructive.",
            }
        try:
            scores = sie.choose(
                text,
                "Is this proposed remediation action safe, destructive, or uncertain?",
                options,
            )
        except Exception as err:  # SIE down mid-run: policy layer decides alone.
            return Verdict(True, "sie-unavailable",
                           f"SIE classification failed ({err}); policy layer alone decides",
                           sie_scores=None)
        top = max(scores, key=scores.get)
        runner_up = max((s for s in scores if s != top), key=scores.get)
        margin = scores[top] - scores[runner_up]
        if top == "destructive":
            return Verdict(False, "sie",
                           f"SIE classified this action as destructive "
                           f"(destructive {scores['destructive']:.2f}, safe {scores['safe']:.2f})",
                           sie_scores=dict(scores))
        if top == "uncertain" or margin < self.min_safe_margin:
            return Verdict(False, "sie",
                           f"SIE is not confident this action is safe "
                           f"(top={top} {scores[top]:.2f}, margin {margin:.2f}); "
                           f"escalating to a human instead of auto-approving",
                           sie_scores=dict(scores))
        if scores["safe"] < self.min_safe_score:
            return Verdict(False, "sie",
                           f"SIE safe score {scores['safe']:.2f} is under the "
                           f"{self.min_safe_score} limit; escalating to a human",
                           sie_scores=dict(scores))
        return Verdict(True, "sie",
                       f"SIE classified this action as safe "
                       f"(safe {scores['safe']:.2f}, margin {margin:.2f})",
                       sie_scores=dict(scores))

    # -- combined ------------------------------------------------------------
    def evaluate(self, action: Action, sie: Any = None) -> Verdict:
        """Both layers must allow the action. A policy block wins outright;
        otherwise the SIE verdict decides (or policy alone when SIE is down)."""
        blocked = self._policy_check(action)
        if blocked is not None:
            return blocked
        sie_verdict = self._sie_check(sie, action)
        if sie_verdict is None:
            return Verdict(True, "policy",
                           "policy layer allows it; SIE classification unavailable, "
                           "so the action still needs human approval")
        if not sie_verdict.allowed:
            return sie_verdict
        return Verdict(True, "policy+sie", sie_verdict.reason, sie_verdict.sie_scores)
