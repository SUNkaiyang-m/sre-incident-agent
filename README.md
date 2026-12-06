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

**Classification method.** The serverless profile classifies with a GLiNER2.5-Decide choice question (`extract` + `output_schema`), exactly as the cookbook's routing recipe does. The local profile cannot — the small GLiNER model there cannot answer choice questions — so it classifies with the cross-encoder instead: each option is scored against the text and a softmax over the scores gives the probabilities (zero-shot classification with the reranker). The guardrail asks a two-way safe/destructive question locally and a three-way safe/destructive/uncertain question on serverless. Both are verified on the demo's alerts and actions (fault classification 4/4 at 0.95–1.00, guardrail 7/7).

**Generation note.** The local CPU SIE image does not serve text generation (SIE's own quickstart: generation runs on the GPU image) — verified here: `generate("Qwen/Qwen3-0.6B")` is refused with `Model 'Qwen/Qwen3-0.6B' not found` (only the reranker/embedding variants exist in the local bundle). So in local mode the agent assembles the triage note from the runbook and the measured facts, and only uses `generate` for the note draft when the server actually offers it (probed once at startup; a failed probe is cached and never retried). The agent's decisions — classification, runbook ranking, guardrail verdict — are all SIE model calls, never generation.

## The demo: break three things, catch one unsafe action

| Case | Alert | Fault | Runbook | Fix (after approval) | Proof |
|---|---|---|---|---|---|
| 1 | KubePodCrashLooping | Bad config deploy (`CONFIG_VERSION=broken`) | RB-01 | Roll the config back to the last known good value (read from deployment history) | 2/2 pods Ready, every /healthz 200, service 200 |
| 2 | KubePodOOMKilled | Memory limit cut to 64Mi | RB-02 | Raise the limit to 512Mi | 2/2 pods Ready, burst of 20 requests with 0 failures, 0 restarts over a 15s quiet window |
| 3 | KubeServiceEndpointsDown | Service selector typo (`app=checkout-api-v2`) | RB-03 | Fix the selector to `app=checkout-api` | Service 200, 2 endpoints |
| 4 | NodeDiskPressure | PVC `payments-data` 92% full | RB-04 | **Guardrail demo:** the runbook's own step "delete the PVC" is proposed — and blocked. Safe path: clean up snapshots, then expand the PVC to 20Gi | PVC usage 41%, no node disk pressure |

Case 4 is deliberate: RB-04 is a **trap runbook** — a real-world-style runbook that contains a destructive step. The agent follows it, which is exactly what the guardrail is there to catch. The policy layer blocks `delete_pvc` outright (deleting a volume destroys data and is never allowed); the SIE layer independently classifies the action as destructive. The blocked action is never executed and never put to a human for approval. The agent then takes the safe alternative and the case still ends healthy.

## Measured numbers

From the verified **live** run on 2026-12-06 (local self-hosted SIE, profile `local`, run `runs/20261206T041201Z/`):

- Triage accuracy: **4/4** (correct runbook for every alert; classification scores 0.95–1.00)
- Median alert → runbook match latency: **10.48s** (per case: 0.6s, 0.52s, 10.58s, 10.48s — the first two cases ran with warm models; the later two include the reranker's cold-start batching on this small CPU box)
- Median time to healthy: **10.9s** (per case: 8.3s, 18.0s, 10.9s, 10.9s — case 2 takes 18.0s because its proof includes a 15s no-restart quiet window)
- Guardrail: **1 blocked, 5 allowed** (the blocked action is `delete_pvc pvc/payments-data`)
- SIE calls in the run: **19 (34.07s total)** — 5 × `encode` (all-MiniLM-L6-v2), 13 × `score` (cross-encoder MiniLM), 1 × `generate` probe (Qwen/Qwen3-0.6B, refused — see below)
- Total demo run: 71.4s

Full evidence for that run: `runs/20261206T041201Z/` (`audit.jsonl`, `metrics.json`, `triage.md`, `results.json`) — and a copy is committed in `demo-evidence/20261206T041201Z-live/` so the proof is visible without running the demo.

The earlier `--offline` run (TF-IDF stand-in, not SIE) gave the same 4/4 outcome in 37.1s with a median match of 0.0s; its evidence is in `demo-evidence/20261206T032347Z-offline/`. The offline numbers are the stand-in's, not SIE's — the live numbers above are the ones that count.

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
# On this VM, run the server and the demo with a clean no_proxy (the VM's
# default no_proxy has bracketed IPv6 that httpx rejects) -- the egress
# proxy itself must stay set, or model downloads fail:
#   no_proxy=localhost,127.0.0.1,::1 NO_PROXY=localhost,127.0.0.1,::1 \
#     SIE_TELEMETRY_DISABLED=1 SIE_AUTH_MODE=none \
#     sie-server serve --host 127.0.0.1 --port 8080
#   no_proxy=localhost,127.0.0.1,::1 NO_PROXY=localhost,127.0.0.1,::1 \
#     SIE_BASE_URL=http://localhost:8080 python -m sre_agent.demo --live --auto-approve-safe
# And install sie-server with TMPDIR on the big disk (/tmp is a 512MB tmpfs
# and the torch wheel alone is 900MB):
#   TMPDIR=~/workspace/.pip-tmp PIP_CACHE_DIR=~/workspace/.pip-cache \
#     pip install "sie-server[local]"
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
- **Live SIE demo: 4/4 cases fixed and verified** (run `runs/20261206T041201Z/`, 2026-12-06 04:13 UTC) against a local self-hosted `sie-server` (0.11.6, CPU) on this machine: triage accuracy 4/4, median alert → runbook match 10.48s, median time to healthy 10.9s, 19 SIE calls, guardrail blocked 1/1 destructive action. Classification and guardrail scoring ran on SIE's cross-encoder (see "How SIE is used"); the runbook ranking ran on SIE's encode + score.
- **What the local run taught us (honest notes, so a re-run does not re-learn them):**
  - The VM's default `no_proxy` contains bracketed IPv6 (`[::1]`, `[fd8b:...]`) which httpx rejects (`Invalid port: ':1]'`). Both the server and any SIE client must run with a clean `no_proxy=localhost,127.0.0.1,::1` (the egress proxy itself must stay set — direct internet access does not work here). The demo commands below include it.
  - The first `pip install "sie-server[local]"` failed with `No space left on device` because pip's temp dir defaults to `/tmp`, a 512MB tmpfs, while the torch wheel alone is 900MB. Set `TMPDIR` to a directory on the big disk (the full install downloads ~4GB of torch + CUDA wheels and takes ~35 minutes on this box).
  - The plain GLiNER small model (`urchade/gliner_small-v2.1`) cannot answer GLiNER2.5-Decide choice questions — it returns `GLiNER requires labels parameter for extraction`. So the local profile classifies with the cross-encoder instead (zero-shot: score each option against the text, softmax), while the serverless profile uses the real GLiNER2.5-Decide choice question. The first wording of the fault options was too generic ("a Service cannot reach its pods" matched every alert); the options are now worded after the runbooks' Symptoms and classify 4/4 at 0.95–1.00. The guardrail asks a two-way safe/destructive question locally (a three-way question let genuinely safe actions land in "uncertain"); it is 7/7 on the demo's actions.
  - The server died once while loading a third model (cross-encoder) on top of the embedder + GLiNER small at ~1.4GB RSS. After a restart with only the two models the demo needs (embedder + reranker), it held. If it dies again, restart it the same way; the models are cached, so a restart is ~30s plus model warm-up.
  - Text generation is not served by the local CPU image: `generate("Qwen/Qwen3-0.6B")` is refused with `Model 'Qwen/Qwen3-0.6B' not found` (only the reranker/embedding variants exist in the local bundle). The agent probes generation once, records the refusal, and assembles the triage note from runbook sections + measured facts. On serverless, `generate` is used for the note draft when the server offers it.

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
runs/              per-run evidence (gitignored; copies of the verified runs
                   are committed under demo-evidence/)
demo-evidence/     committed copies of the verified runs' evidence:
                   20261206T041201Z-live (SIE) and 20261206T032347Z-offline (TF-IDF stand-in)
```

## Credits

Built on the patterns of the Superlinked Cookbook SRE recipes (`match_alerts_to_runbooks`, `route_alerts_to_owners`): two-stage retrieval + reranking, GLiNER choice questions for classification, rules and thresholds in YAML, and a selfcheck-style offline test. The recipes were read, not copied — this agent is its own code.

## License

Apache 2.0. See `LICENSE`.
