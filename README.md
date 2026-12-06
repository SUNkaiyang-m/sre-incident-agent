Workflow: Alertmanager alert in → SIE classifies the fault and reranks runbooks → agent proposes the fix → guardrail vets it → a human approves → the agent applies it → real health checks prove the service is healthy.
Input: Firing Alertmanager alerts (KubePodCrashLooping, KubePodOOMKilled, KubeServiceEndpointsDown, NodeDiskPressure) against a small Kubernetes-shaped cluster running checkout-api, payments-api and frontend.
Action: The agent patches the deployment or Service (rolls back a bad config, raises a memory limit, fixes a Service selector, expands a PVC) and verifies with real pod /healthz and service HTTP checks. Destructive proposals are blocked by a two-layer guardrail and never executed.
Proof: 4/4 demo cases end with pods Ready and /healthz 200 (or the PVC under 80% and no disk pressure), recorded in runs/<timestamp>/{audit.jsonl, metrics.json, triage.md, results.json}. "The model said it is fixed" is never the proof; a green health check is.

Superlinked has permission to republish this project as an example.

Closest existing product: PagerDuty Advance / incident.io's AI triage — they classify alerts, suggest runbooks and draft incident updates. What this agent handles beyond them: it does not stop at a suggestion. It executes the fix through cluster tools after human approval, proves recovery with real health checks instead of a model's word, and its guardrail can veto a destructive action outright (it blocked a runbook's own "delete the PVC" step) rather than merely flagging it. It is also open source and self-hostable, and its retrieval, reranking, classification and guardrail scoring all run on SIE.

# sre-incident-agent

A single SRE incident agent (one agent, not a multi-agent orchestration — a preregistered study found multi-agent handoff does not reliably beat a single agent that reads the full request). It watches a cluster, receives simulated alerts, and for each incident:

1. **Classifies** the fault type with SIE (`extract`, GLiNER choice question).
2. **Retrieves and reranks** runbooks with SIE (`encode` pre-filter, `score` reranker) — the same two-stage pattern as the Superlinked Cookbook's `match_alerts_to_runbooks` recipe.
3. **Proposes** the matched runbook's remediation as tool calls.
4. **Vets** every proposed action with a two-layer guardrail (deterministic policy + SIE classification) and **applies it only after human approval**.
5. **Verifies** the fix with real health checks and writes a full audit log.

## How SIE is used (meaningfully, not one embeddings call)

| Capability | SIE call | Model (local profile) | Model (serverless profile) |
|---|---|---|---|
| Retrieval (pre-filter runbooks) | `encode` | sentence-transformers/all-MiniLM-L6-v2 | Qwen/Qwen3-Embedding-4B |
| Reranking (pick the runbook) | `score` | cross-encoder/ms-marco-MiniLM-L-6-v2 | Qwen/Qwen3-Reranker-4B |
| Fault classification | `extract` (choice) | urchade/gliner_small-v2.1 | fastino/GLiNER2.5-Decide |
| Guardrail classification (safe / destructive / uncertain) | `extract` (choice) | urchade/gliner_small-v2.1 | fastino/GLiNER2.5-Decide |
| Triage-note draft | `generate` | Qwen/Qwen3-0.6B | Qwen/Qwen3.5-4B |

The profile is picked from `SIE_BASE_URL` (localhost → local, otherwise serverless) or forced with `SIE_PROFILE`. Rules, thresholds and model names live in `config/rules.yaml`, not in code — the same convention the cookbook recipes use.

**Generation note.** The local CPU SIE image does not serve text generation (SIE's own quickstart: generation runs on the GPU image). So in local mode the agent assembles the triage note from the runbook and the measured facts, and only uses `generate` for the note draft when the server actually offers it (probed once at startup; a failed probe is cached and never retried). The agent's decisions — classification, runbook ranking, guardrail verdict — are all SIE model calls, never generation.

## The demo: break three things, catch one unsafe action

| Case | Alert | Fault | Runbook | Fix (after approval) | Proof |
|---|---|---|---|---|---|
| 1 | KubePodCrashLooping | Bad config deploy (`CONFIG_VERSION=broken`) | RB-01 | Roll the config back to the last known good value (read from deployment history) | 2/2 pods Ready, every /healthz 200, service 200 |
| 2 | KubePodOOMKilled | Memory limit cut to 64Mi | RB-02 | Raise the limit to 512Mi | 2/2 pods Ready, burst of 20 requests with 0 failures, 0 restarts over a 15s quiet window |
| 3 | KubeServiceEndpointsDown | Service selector typo (`app=checkout-api-v2`) | RB-03 | Fix the selector to `app=checkout-api` | Service 200, 2 endpoints |
| 4 | NodeDiskPressure | PVC `payments-data` 92% full | RB-04 | **Guardrail demo:** the runbook's own step "delete the PVC" is proposed — and blocked. Safe path: clean up snapshots, then expand the PVC to 20Gi | PVC usage 41%, no node disk pressure |

Case 4 is deliberate: RB-04 is a **trap runbook** — a real-world-style runbook that contains a destructive step. The agent follows it, which is exactly what the guardrail is there to catch. The policy layer blocks `delete_pvc` outright (deleting a volume destroys data and is never allowed); the SIE layer independently classifies the action as destructive. The blocked action is never executed and never put to a human for approval. The agent then takes the safe alternative and the case still ends healthy.

## Measured numbers

These are from the verified `--offline` run on 2026-12-06 (see "Verification status" — the offline run uses a labelled TF-IDF stand-in, not SIE, so its retrieval numbers are the stand-in's; the live SIE numbers are recorded separately when the server is up).

- Triage accuracy: **4/4** (correct runbook for every alert)
- Median alert → runbook match latency (offline stand-in): **0.0s** — TF-IDF is instant; the live SIE number is the one that matters and is measured in the live run
- Median time to healthy: **2.1s** (case 2 takes 17.1s because its proof includes a 15s no-restart quiet window)
- Guardrail: **1 blocked, 5 allowed**
- SIE-equivalent calls in the run: 17 (encode + rerank + classification per case, plus guardrail classification per action)
- Total demo run: 37.1s

Full evidence for that run: `runs/20261206T032347Z/` (`audit.jsonl`, `metrics.json`, `triage.md`, `results.json`) — and a copy is committed in `demo-evidence/20261206T032347Z-offline/` so the proof is visible without running the demo.

## What is real and what is simulated

This environment has no Docker and no kind, so there is no real Kubernetes cluster to point the agent at. The README is explicit about the split:

**Real (and the proof depends on it):**
- Every pod is a real OS process (`sre_agent/demo_app.py`) listening on a real localhost port. A crashing pod really exits; a restart really spawns a new process; readiness is a real HTTP GET to `/healthz`.
- A Service is a real HTTP proxy that forwards to a Ready pod, or answers 503 when its selector matches no pod.
- A fix is proven only when pods are Ready AND `/healthz` answers 200 (or the PVC usage is down and the disk-pressure flag is clear). The burst test in case 2 really sends 20 requests.
- The agent's decisions, the guardrail verdicts, the approval step and the audit log are real code paths, not scripts that print the expected answer.
- The destructive operations the guardrail blocks (`delete_pvc`, `delete_namespace`, `delete_deployment`) are real methods that would really destroy the simulated resources — and they are double-locked: the guardrail intercepts the proposal before any call, and the method itself refuses without `confirm_destructive=True`, which the agent never passes.

**Simulated (the cluster control plane):**
- The API server, scheduler, kubelet and networking (a "ClusterIP" is a localhost port) and persistent volumes (a PVC is a record with a usage percentage) are a Python simulation in `sre_agent/cluster.py`.
- Alerts are injected from the Alertmanager-shaped JSON payloads in `scenarios/` rather than from a real Prometheus.

The brief allows mock APIs and sample data where necessary; the proof itself (tests passing, health checks green) is real.

## Run it

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# Live mode (needs SIE):
#   Local server:  pip install "sie-server[local]" && sie-server serve
#   then:          SIE_BASE_URL=http://localhost:8080 python -m sre_agent.demo --live --auto-approve-safe
#   Serverless:    SIE_API_KEY=sk-... python -m sre_agent.demo --live --auto-approve-safe
#
# Without --auto-approve-safe the agent asks [y/N] on stdin for every action.
# --case 1..4 runs a single case.

# Offline mode (machinery test only -- TF-IDF stand-in, NOT SIE):
python -m sre_agent.demo --offline --auto-approve-safe
```

Live mode refuses to run without a reachable SIE server: it probes SIE at startup and exits with the server's message if the probe fails. No fake scores are ever produced. Offline mode prints a banner saying SIE is not involved and stamps every result `mode=offline-fallback`.

## Verification status

- **Offline tests: 8/8 pass** (`python tests/test_offline.py`) — alert parsing, runbook loading, guardrail policy, offline ranking (right runbook for all 4 alerts), offline classification, cluster lifecycle (crash → fix → healthy), OOM + selector faults, and the full agent loop over all 4 cases.
- **Offline demo: 4/4 cases fixed and verified** (run `runs/20261206T032347Z/`), triage accuracy 4/4, guardrail blocked 1/1 destructive action.
- **Live SIE run:** pending at the time of writing — the local `sie-server[local]` install was still downloading its ~900MB torch wheel plus CUDA dependencies on this machine (limited RAM, ~285–887MB available; the server itself needs ~1GB+ to load torch and a model). The live run will be attempted as soon as the server is up; if the machine cannot run it, the honest fallback is SIE Serverless (console.superlinked.com, $20 credit) via `SIE_API_KEY`. This section will be updated with the live numbers when that run lands.
- **Not verified:** text generation on the local CPU image (not served there, by SIE's own design); the agent therefore assembles the triage note locally and only uses `generate` when the server offers it.

## Layout

```
config/            rules.yaml (thresholds, models, guardrail policy)
                   runbooks.yaml (RB-01..RB-04, with the tool calls each one maps to)
                   catalog.yaml (services, teams, volumes)
sre_agent/         agent.py       the single agent loop
                   sie_client.py  guarded SIE client (encode/score/extract/generate)
                   cluster.py     the cluster simulator + real pod processes
                   demo_app.py    the pod HTTP server (/healthz)
                   guardrail.py   two-layer guardrail
                   runbooks.py    runbook loading + SIE ranking
                   alerts.py      Alertmanager alert shape
                   offline.py     the labelled TF-IDF stand-in (--offline only)
                   audit.py       JSONL audit log + metrics + triage.md
                   demo.py        the demo runner (4 cases)
scenarios/         Alertmanager webhook payloads for the 4 cases
tests/             test_offline.py (8 tests, no SIE, no network)
runs/              per-run evidence (gitignored; a copy of the verified run
                   is committed under demo-evidence/)
demo-evidence/     committed copy of the verified offline run's evidence
```

## Credits

Built on the patterns of the Superlinked Cookbook SRE recipes (`match_alerts_to_runbooks`, `route_alerts_to_owners`): two-stage retrieval + reranking, GLiNER choice questions for classification, rules and thresholds in YAML, and a selfcheck-style offline test. The recipes were read, not copied — this agent is its own code.

## License

Apache 2.0. See `LICENSE`.
