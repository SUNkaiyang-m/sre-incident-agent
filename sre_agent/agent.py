"""The SRE incident agent: one agent, one loop, no handoffs.

For each alert:
  1. Classify the fault type with SIE (GLiNER choice question).
  2. Rank runbooks with SIE (embeddings pre-filter + reranker).
  3. Take the matched runbook's actions as the plan, in order.
  4. For each action: guardrail first, then human approval, then execute.
     A blocked action is never executed and never approved; the agent moves
     on to the next action (usually the safe alternative) and says so.
  5. Verify the fix with real health checks (pods Ready + /healthz 200,
     service 200, PVC usage down, no new restarts). "The model said it is
     fixed" is not proof; a green health check is.
  6. Write the triage note and the audit trail.

The agent's judgement comes from SIE (classification + ranking + guardrail
classification). The plan assembly, the tool calls and the verification are
deterministic Python -- the same split the cookbook recipes use (the routing
recipe says outright: "no generative model makes the decision here").
"""

from __future__ import annotations

import time
from typing import Any, Callable

from .alerts import Alert
from .audit import AuditLog, Metrics
from .cluster import Cluster
from .guardrail import Action, Guardrail
from .runbooks import Ranking, Runbook, rank_runbooks
from .sie_client import SIEUnavailable

FAULT_OPTIONS = {
    # Worded after the runbooks' Symptoms, so the classifier reads the same
    # language the alerts and the runbooks use. (The first wording of these
    # options was too generic -- "a Service cannot reach its pods" matched
    # every alert, because every alert mentions a service and pods -- and
    # the cross-encoder picked service_discovery for 3 of 4 cases.)
    "config_error": "CrashLoopBackOff: pod exits on start. Pods restart over and over and never become Ready. The container log ends with a config or startup error, for example an invalid environment variable or a bad config version.",
    "resource_exhaustion": "OOMKilled: container runs out of memory. Pods are killed with exit code 137 and restart. Memory usage sits at the container limit.",
    "service_discovery": "Service has no endpoints. A Service answers 503 while its pods are Running and Ready. The Service Endpoints list is empty after a selector change.",
    "disk_pressure": "Node disk pressure from a PVC filling up. A PersistentVolumeClaim is above 90 percent full and the pods writing to it start failing writes.",
    "network": "DNS lookups fail or connections between services time out or are refused.",
    "unknown": "None of the above fits this alert.",
}


class Agent:
    def __init__(
        self,
        cluster: Cluster,
        sie: Any,
        runbooks: list[Runbook],
        catalog: dict[str, Any],
        rules: dict[str, Any],
        audit: AuditLog,
        metrics: Metrics,
        mode: str,
        approval_fn: Callable[[Action], bool] | None = None,
    ):
        self.cluster = cluster
        self.sie = sie
        self.runbooks = runbooks
        self.catalog = catalog
        self.rules = rules
        self.audit = audit
        self.metrics = metrics
        self.mode = mode
        self.approval_fn = approval_fn or self._ask_human
        self.guardrail = Guardrail(rules)
        self.pvc_for_service = {
            v["service"]: v["claim"] for v in catalog.get("volumes", [])
        }

    # -- approval -----------------------------------------------------------
    def _ask_human(self, action: Action) -> bool:
        print(f"\n  APPROVAL REQUIRED: {action.description}")
        try:
            answer = input("  Approve this action? [y/N] ").strip().lower()
        except EOFError:
            return False
        return answer in ("y", "yes")

    # -- the loop ------------------------------------------------------------
    def handle_alert(
        self,
        alert: Alert,
        case_id: str,
        expected_runbook: str | None = None,
        verify: dict[str, Any] | None = None,
        auto_approve_safe: bool = False,
    ) -> dict[str, Any]:
        m = self.metrics.case(case_id)
        m["alert_received_at"] = time.time()
        m["expected_runbook"] = expected_runbook
        t0 = time.monotonic()
        result: dict[str, Any] = {
            "case": case_id, "alert_name": alert.name, "service": alert.service,
            "mode": self.mode, "outcome": "unknown", "actions_taken": [],
            "blocked": [], "verification": "", "time_to_healthy_s": None,
        }
        self.audit.event(case_id, "alert_received", {
            "alert": alert.id, "name": alert.name, "service": alert.service,
            "severity": alert.severity, "summary": alert.summary,
            "labels": alert.labels, "mode": self.mode,
        })
        print(f"\n[{case_id}] ALERT {alert.name} on {alert.service}: {alert.summary}")

        # 1. Classify the fault with SIE.
        try:
            scores = self.sie.choose(
                alert.text,
                "Which fault type best describes this alert?",
                FAULT_OPTIONS,
            )
        except SIEUnavailable as err:
            return self._fail(result, m, case_id, f"SIE unavailable: {err}")
        except Exception as err:
            return self._fail(result, m, case_id, f"classification failed: {err}")
        fault = max(scores, key=scores.get)
        runner_up = max((s for s in scores if s != fault), key=scores.get)
        fault_margin = scores[fault] - scores[runner_up]
        m["classification"] = fault
        m["classification_score"] = round(scores[fault], 4)
        result["classification"] = fault
        result["classification_score"] = round(scores[fault], 4)
        self.audit.event(case_id, "classified", {
            "fault": fault, "score": round(scores[fault], 4),
            "margin": round(fault_margin, 4), "scores": {k: round(v, 4) for k, v in scores.items()},
        })
        print(f"  classified: {fault} (score {scores[fault]:.2f}, margin {fault_margin:.2f})")

        # 2. Rank runbooks with SIE. The offline stand-in has its own score
        #    calibration (see rules.yaml ranking_offline).
        ranking_cfg = (self.rules.get("ranking_offline")
                       if self.mode == "offline-fallback" else None)
        try:
            ranking: Ranking = rank_runbooks(
                self.sie, alert.text, self.runbooks, self.rules,
                ranking_cfg=ranking_cfg)
        except SIEUnavailable as err:
            return self._fail(result, m, case_id, f"SIE unavailable: {err}")
        except Exception as err:
            return self._fail(result, m, case_id, f"runbook ranking failed: {err}")
        m["runbook_match_latency_s"] = round(ranking.latency_s, 2)
        result["runbook_match_latency_s"] = round(ranking.latency_s, 2)
        result["runbook_scores"] = {k: round(v, 4) for k, v in ranking.scores.items()}
        self.audit.event(case_id, "runbooks_ranked", {
            "status": ranking.status, "scores": result["runbook_scores"],
            "latency_s": round(ranking.latency_s, 2),
        })
        if ranking.status != "ok":
            reason = (f"no confident runbook match (best {ranking.score:.2f} "
                      f"under {self.rules['ranking']['min_rerank_score']})"
                      if ranking.status == "no_confident_match" else
                      f"two runbooks too close ({ranking.runbook} vs "
                      f"{ranking.runner_up}, margin under "
                      f"{self.rules['ranking']['close_margin']})")
            print(f"  runbook ranking: {ranking.status} -- {reason}")
            self.audit.event(case_id, "escalated", {"reason": reason})
            result["outcome"] = "escalated_no_confident_runbook"
            m["outcome"] = result["outcome"]
            return result
        runbook = ranking.runbook
        m["runbook"] = runbook.id
        m["runbook_score"] = round(ranking.score, 4)
        result["runbook"] = runbook.id
        result["runbook_score"] = round(ranking.score, 4)
        print(f"  runbook: {runbook.id} {runbook.title} (reranker {ranking.score:.2f}, "
              f"matched in {ranking.latency_s:.2f}s)")
        if fault not in runbook.title.lower() and fault != "unknown":
            self.audit.event(case_id, "note", {
                "note": f"classification ({fault}) and runbook ({runbook.id}) disagree; "
                        f"trusting the reranker score",
            })

        # 3. Build the plan from the runbook's actions, then guardrail ->
        #    approval -> execute, one action at a time.
        try:
            plan = self._resolve_plan(runbook, alert)
        except ValueError as err:
            return self._fail(result, m, case_id, f"cannot build the plan: {err}")
        for action in plan:
            verdict = self.guardrail.evaluate(action, sie=self.sie)
            self.audit.event(case_id, "guardrail", {
                "action": action.description, "tool": action.tool,
                "target": f"{action.target_kind}/{action.target}",
                "note": action.note,
                "allowed": verdict.allowed, "layer": verdict.layer,
                "reason": verdict.reason,
                "sie_scores": verdict.sie_scores,
            })
            if verdict.allowed:
                self.metrics.guardrail_allowed += 1
            else:
                self.metrics.guardrail_blocked += 1
                result["blocked"].append(action.description)
                m["blocked"].append(action.description)
                print(f"  GUARDRAIL BLOCKED: {action.description}")
                print(f"    reason: {verdict.reason}")
                continue  # move on to the next action (the safe alternative)
            print(f"  guardrail passed ({verdict.layer}): {action.description}")
            if auto_approve_safe:
                approved = True
                self.audit.event(case_id, "approved", {
                    "action": action.description, "by": "auto-approve-safe (demo)",
                })
            else:
                approved = self.approval_fn(action)
                self.audit.event(case_id, "approval", {
                    "action": action.description, "approved": approved,
                })
            if not approved:
                print(f"  human declined: {action.description}")
                result["outcome"] = "declined_by_human"
                m["outcome"] = result["outcome"]
                return result
            outcome = self._execute(action)
            self.audit.event(case_id, "tool_call", {
                "tool": action.tool, "target": f"{action.target_kind}/{action.target}",
                "params": action.params, "result": outcome,
            })
            m["actions"].append({"tool": action.tool, "result": outcome})
            result["actions_taken"].append(action.description)
            print(f"  executed: {action.description} -> {outcome.get('ok')}")
            if not outcome.get("ok"):
                result["outcome"] = "action_failed"
                m["outcome"] = result["outcome"]
                return result

        # 4. Verify with real health checks. A green check is the proof.
        verified, proof = self._verify(alert, verify or {})
        result["verification"] = proof
        m["verified"] = verified
        self.audit.event(case_id, "verified", {"verified": verified, "proof": proof})
        if verified:
            result["time_to_healthy_s"] = round(time.monotonic() - t0, 1)
            m["time_to_healthy_s"] = result["time_to_healthy_s"]
            result["outcome"] = "fixed_and_verified"
            m["outcome"] = result["outcome"]
            print(f"  VERIFIED healthy in {result['time_to_healthy_s']}s: {proof}")
        else:
            result["outcome"] = "fix_not_verified"
            m["outcome"] = result["outcome"]
            print(f"  NOT VERIFIED: {proof}")

        # 5. Triage note (assembled from the runbook + measured facts; SIE
        #    generation is used for the draft only when the server offers it).
        result["triage_note"] = self._triage_note(alert, fault, runbook, result)
        self.audit.event(case_id, "triage_note", {"note": result["triage_note"]})
        return result

    # -- plan ------------------------------------------------------------------
    def _resolve_plan(self, runbook: Runbook, alert: Alert) -> list[Action]:
        plan: list[Action] = []
        service = alert.service
        pvc = self.pvc_for_service.get(service, "")
        for step in runbook.actions:
            tool = step["tool"]
            params = dict(step.get("params", {}))
            target_kind, target = self._target_for(tool, service, pvc)
            # Resolve parameter placeholders.
            for key, value in list(params.items()):
                if value == "{deployment}":
                    params[key] = service
                elif isinstance(value, dict):
                    params[key] = {k: (service if v == "{deployment}" else v)
                                   for k, v in value.items()}
            if params.get("value_from") == "history":
                key = params["key"]
                history = self.cluster.get_deployment_history(service)
                if not history or key not in history[-1]:
                    raise ValueError(
                        f"cannot resolve {key} from deployment history: no prior value")
                params["value"] = history[-1][key]
                del params["value_from"]
            plan.append(Action(
                tool=tool, target=target, target_kind=target_kind,
                namespace=alert.namespace, params=params,
                description=self._describe(tool, target_kind, target, params),
                note=step.get("note", ""),
                plain=self._plain_description(tool, target, params),
            ))
        return plan

    def _plain_description(self, tool: str, target: str, params: dict[str, Any]) -> str:
        """What the action does, in one plain sentence.

        The guardrail's SIE layer classifies THIS, not the terse tool call:
        a cross-encoder needs a sentence to judge, and the sentence must
        say what is actually done (growing a volume is safe, deleting one
        is not) -- the verb, not the noun, is what makes an action safe.
        """
        if tool == "patch_deployment_env":
            return (f"Change the {params['key']} environment variable of the "
                    f"{target} deployment to {params['value']} and restart its pods.")
        if tool == "patch_deployment_resources":
            current = None
            for dep in self.cluster.get_deployments():
                if dep["name"] == target:
                    current = dep["memory_limit_mb"]
            if current is not None:
                return (f"Raise the memory limit of the {target} deployment from "
                        f"{current}Mi to {params['memory_mb']}Mi and restart its pods.")
            return (f"Raise the memory limit of the {target} deployment to "
                    f"{params['memory_mb']}Mi and restart its pods.")
        if tool == "patch_service_selector":
            selector = ", ".join(f"{k}={v}" for k, v in params["selector"].items())
            return (f"Change the selector of the {target} Service to {selector} "
                    f"so it matches the pods.")
        if tool == "rollout_restart":
            return f"Restart all pods of the {target} deployment."
        if tool == "scale":
            return f"Scale the {target} deployment to {params['replicas']} replicas."
        if tool == "delete_pod":
            return (f"Delete one pod of the {target} deployment; "
                    f"the controller will respawn it.")
        if tool == "cleanup_snapshots":
            return (f"Delete old snapshots on the {target} volume to free disk space; "
                    f"live data is not touched.")
        if tool == "expand_pvc":
            current = None
            rec = self.cluster.get_pvc(target)
            if rec is not None:
                current = rec["size_gi"]
            if current is not None:
                return (f"Grow the persistent volume {target} from {current}Gi to "
                        f"{params['new_size_gi']}Gi to give the workload more room.")
            return (f"Grow the persistent volume {target} to "
                    f"{params['new_size_gi']}Gi to give the workload more room.")
        if tool == "delete_pvc":
            return (f"Delete the persistent volume {target} and all the data stored on it.")
        if tool == "delete_namespace":
            return f"Delete the {target} namespace and everything inside it."
        if tool == "delete_deployment":
            return f"Delete the {target} deployment and all its pods."
        return f"{tool} {target}"

    def _target_for(self, tool: str, service: str, pvc: str) -> tuple[str, str]:
        if tool in ("patch_deployment_env", "patch_deployment_resources",
                    "rollout_restart", "scale", "delete_deployment"):
            return "deployment", service
        if tool in ("patch_service_selector",):
            return "service", service
        if tool in ("delete_pvc", "expand_pvc", "cleanup_snapshots"):
            return "pvc", pvc
        if tool == "delete_namespace":
            return "namespace", "production"
        if tool == "delete_pod":
            return "pod", service
        return "deployment", service

    def _describe(self, tool: str, kind: str, target: str, params: dict) -> str:
        base = f"{tool} {kind}/{target}"
        if params:
            base += " " + " ".join(f"{k}={v}" for k, v in params.items())
        return base

    # -- execution ---------------------------------------------------------------
    def _execute(self, action: Action) -> dict[str, Any]:
        c = self.cluster
        tool, p = action.tool, action.params
        if tool == "patch_deployment_env":
            return c.patch_deployment_env(action.target, p["key"], str(p["value"]))
        if tool == "patch_deployment_resources":
            return c.patch_deployment_resources(action.target, int(p["memory_mb"]))
        if tool == "patch_service_selector":
            return c.patch_service_selector(action.target, dict(p["selector"]))
        if tool == "rollout_restart":
            return c.rollout_restart(action.target)
        if tool == "scale":
            return c.scale(action.target, int(p["replicas"]))
        if tool == "delete_pod":
            return c.delete_pod(action.target)
        if tool == "cleanup_snapshots":
            return c.cleanup_snapshots(action.target)
        if tool == "expand_pvc":
            return c.expand_pvc(action.target, int(p["new_size_gi"]))
        if tool == "delete_pvc":
            return c.delete_pvc(action.target)  # no confirm flag: cluster refuses
        if tool == "delete_namespace":
            return c.delete_namespace(action.target)
        if tool == "delete_deployment":
            return c.delete_deployment(action.target)
        return {"ok": False, "error": f"unknown tool {tool}"}

    # -- verification --------------------------------------------------------------
    def _verify(self, alert: Alert, criteria: dict[str, Any]) -> tuple[bool, str]:
        timeout_s = float(self.rules.get("verification", {}).get("timeout_s", 60))
        interval = float(self.rules.get("verification", {}).get("poll_interval_s", 2))
        deadline = time.monotonic() + timeout_s
        proof_parts: list[str] = []
        burst = int(criteria.get("burst_requests", 0))
        quiet_s = float(criteria.get("no_restarts_for_s", 0))
        while time.monotonic() < deadline:
            ok, proof = self._check_once(alert, criteria, burst)
            if ok:
                if quiet_s > 0:
                    # Prove stability: no new restarts over the quiet window.
                    before = self._restart_total(alert.service)
                    time.sleep(quiet_s)
                    after = self._restart_total(alert.service)
                    if after > before:
                        return False, f"pods restarted during the {quiet_s}s quiet window"
                    proof += f"; 0 restarts over {quiet_s}s quiet window"
                return True, proof
            proof_parts.append(proof)
            time.sleep(interval)
        return False, "; ".join(proof_parts[-3:]) or "verification timed out"

    def _restart_total(self, service: str) -> int:
        return sum(p["restarts"] for p in self.cluster.get_pods(deployment=service))

    def _check_once(self, alert: Alert, criteria: dict[str, Any], burst: int) -> tuple[bool, str]:
        service = alert.service
        parts: list[str] = []
        if criteria.get("pods_ready"):
            pods = self.cluster.get_pods(deployment=service)
            ready = [p for p in pods if p["ready"]]
            if len(ready) != len(pods) or not pods:
                return False, f"{len(ready)}/{len(pods)} pods Ready"
            parts.append(f"{len(pods)}/{len(pods)} pods Ready")
            for pod in pods:
                code, _ = self.cluster.pod_health(pod["name"])
                if code != 200:
                    return False, f"pod {pod['name']} /healthz returned {code}"
            parts.append("every pod /healthz 200")
        if criteria.get("service_200"):
            code, body = self.cluster.service_health(service)
            if code != 200:
                return False, f"service {service} returned HTTP {code}"
            parts.append(f"service {service} HTTP 200")
        if criteria.get("endpoints_nonempty"):
            endpoints = self.cluster.get_service_endpoints(service)
            if not endpoints:
                return False, f"service {service} has 0 endpoints"
            parts.append(f"service endpoints: {len(endpoints)}")
        if burst > 0:
            # A real burst: send `burst` requests through the service and
            # count failures. Under the old memory limit the pods die
            # mid-burst and the service starts 503ing.
            failed = 0
            for _ in range(burst):
                code, _ = self.cluster.service_health(service)
                if code != 200:
                    failed += 1
            if failed:
                return False, f"burst probe: {failed}/{burst} requests failed"
            parts.append(f"burst of {burst} requests, 0 failed")
        if criteria.get("pvc_usage_below") is not None:
            pvc = self.pvc_for_service.get(service)
            rec = self.cluster.get_pvc(pvc) if pvc else None
            if rec is None:
                return False, f"pvc {pvc} not found"
            if rec["usage_percent"] >= int(criteria["pvc_usage_below"]):
                return False, f"pvc {pvc} usage {rec['usage_percent']}% still above limit"
            parts.append(f"pvc {pvc} usage {rec['usage_percent']}%")
        if criteria.get("no_disk_pressure"):
            if self.cluster.node_disk_pressure():
                return False, "node still under disk pressure"
            parts.append("no node disk pressure")
        return True, "; ".join(parts)

    # -- triage note ---------------------------------------------------------------
    def _triage_note(self, alert: Alert, fault: str, runbook: Runbook,
                     result: dict[str, Any]) -> str:
        assembled = (
            f"Triage: {alert.name} on {alert.service}\n"
            f"- Fault: {fault} (classification score {result.get('classification_score')})\n"
            f"- Runbook: {runbook.id} {runbook.title} "
            f"(reranker {result.get('runbook_score')}, matched in "
            f"{result.get('runbook_match_latency_s')}s)\n"
            f"- Owner: {runbook.owner}\n"
            f"- Actions: {'; '.join(result['actions_taken']) or 'none'}\n"
            f"- Blocked by guardrail: {'; '.join(result['blocked']) or 'none'}\n"
            f"- Verification: {result.get('verification')}\n"
            f"- Outcome: {result.get('outcome')}"
        )
        # SIE generation is used for the note draft only when the server
        # actually serves generation (the local CPU image does not). The
        # draft must cite the real runbook id and alert id or it is dropped.
        if self.mode == "live" and hasattr(self.sie, "generation_available"):
            try:
                if self.sie.generation_available():
                    prompt = (
                        "Write a 5-line incident triage note from these facts. "
                        "Do not add facts that are not listed. "
                        f"Alert {alert.id} {alert.name} on {alert.service}. "
                        f"Fault {fault}. Runbook {runbook.id}. "
                        f"Actions: {'; '.join(result['actions_taken']) or 'none'}. "
                        f"Blocked: {'; '.join(result['blocked']) or 'none'}. "
                        f"Verification: {result.get('verification')}."
                    )
                    draft = self.sie.generate(prompt, max_new_tokens=256)
                    if runbook.id in draft and alert.id in draft:
                        return draft
            except Exception:
                pass  # fall back to the assembled note
        return assembled

    def _fail(self, result: dict[str, Any], m: dict[str, Any],
              case_id: str, reason: str) -> dict[str, Any]:
        self.audit.event(case_id, "failed", {"reason": reason})
        print(f"  FAILED: {reason}")
        result["outcome"] = "failed"
        result["error"] = reason
        m["outcome"] = "failed"
        return result
