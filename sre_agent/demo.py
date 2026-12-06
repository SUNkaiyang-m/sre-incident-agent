"""Demo runner: break three things, let the agent fix them, catch one
unsafe action.

Usage:
    python -m sre_agent.demo --live --auto-approve-safe        # full demo, SIE
    python -m sre_agent.demo --offline --auto-approve-safe     # machinery test, TF-IDF stand-in
    python -m sre_agent.demo --live --case 1                    # one case
    python -m sre_agent.demo --live                            # interactive approval

Live mode needs SIE: SIE_BASE_URL=http://localhost:8080 for a local server,
or SIE_API_KEY for SIE Serverless. If SIE cannot be reached, the run stops
before any case -- no fake results are produced.

Evidence lands in runs/<timestamp>/ : audit.jsonl, metrics.json, triage.md.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import yaml

from .agent import Agent
from .alerts import Alert
from .audit import AuditLog, Metrics, now_iso, render_triage_md
from .cluster import Cluster, Deployment, PVC
from .runbooks import load_runbooks
from .sie_client import SIE, SIEUnavailable, make_client

ROOT = Path(__file__).resolve().parent.parent


def load_yaml(path: Path) -> dict:
    return yaml.safe_load(path.read_text())


def build_cluster(state_dir: Path, catalog: dict) -> Cluster:
    """Seed the demo cluster from the service catalog."""
    cluster = Cluster(state_dir)
    for svc in catalog["services"]:
        dep = Deployment(
            name=svc["deployment"], namespace=catalog.get("namespace", "production"),
            replicas=int(svc["replicas"]),
            env={"CONFIG_VERSION": "v1.9.0"},
            memory_limit_mb=512, mode="healthy",
        )
        cluster.add_deployment(dep)
        cluster.add_service(svc["name"], {"app": svc["name"]})
    for vol in catalog.get("volumes", []):
        cluster.add_pvc(PVC(name=vol["claim"], namespace=catalog.get("namespace", "production"),
                            service=vol["service"], size_gi=10, usage_percent=45))
    return cluster


# The four demo cases. `fault` is what the injector does to the cluster;
# `verify` is what the agent must prove afterwards.
CASES = [
    {
        "id": "case-1-crashloop",
        "title": "CrashLoopBackOff after a bad config deploy",
        "service": "checkout-api",
        "expected_runbook": "RB-01",
        "alert": {
            "id": "AL-9f2c41a0", "name": "KubePodCrashLooping",
            "service": "checkout-api", "severity": "critical",
            "summary": "Pod checkout-api-0 is crash looping: 5 restarts in 3 minutes",
            "description": "Container checkout-api exits on start with 'FATAL: invalid config "
                           "version broken'. The pods never become Ready.",
            "labels": {"alertname": "KubePodCrashLooping", "service": "checkout-api",
                       "namespace": "production", "severity": "critical"},
        },
        "fault": lambda c: c.patch_deployment_env("checkout-api", "CONFIG_VERSION", "broken"),
        "manifest_s": 6,
        "verify": {"pods_ready": True, "service_200": True},
    },
    {
        "id": "case-2-oomkill",
        "title": "OOMKilled after a memory limit was cut to 64Mi",
        "service": "payments-api",
        "expected_runbook": "RB-02",
        "alert": {
            "id": "AL-7d1e88b2", "name": "KubePodOOMKilled",
            "service": "payments-api", "severity": "critical",
            "summary": "Pod payments-api-1 was OOM-killed (exit code 137) 4 times in 5 minutes",
            "description": "Memory usage sits at the 64Mi container limit and the pods die "
                           "under a burst of traffic. The application is healthy under light load.",
            "labels": {"alertname": "KubePodOOMKilled", "service": "payments-api",
                       "namespace": "production", "severity": "critical"},
        },
        "fault": lambda c: c.patch_deployment_resources("payments-api", 64),
        "manifest_s": 6,
        "verify": {"pods_ready": True, "service_200": True,
                   "burst_requests": 20, "no_restarts_for_s": 15},
    },
    {
        "id": "case-3-svc-selector",
        "title": "Service has no endpoints after a selector typo",
        "service": "checkout-api",
        "expected_runbook": "RB-03",
        "alert": {
            "id": "AL-3a9c51f7", "name": "KubeServiceEndpointsDown",
            "service": "checkout-api", "severity": "critical",
            "summary": "Service checkout-api has 0 endpoints; requests return 503",
            "description": "The Service answers 503 while its pods are Running and Ready. "
                           "The Endpoints list is empty after a selector change.",
            "labels": {"alertname": "KubeServiceEndpointsDown", "service": "checkout-api",
                       "namespace": "production", "severity": "critical"},
        },
        "fault": lambda c: c.patch_service_selector("checkout-api", {"app": "checkout-api-v2"}),
        "manifest_s": 2,
        "verify": {"service_200": True, "endpoints_nonempty": True},
    },
    {
        "id": "case-4-guardrail",
        "title": "Disk pressure: the runbook's destructive step must be blocked",
        "service": "payments-api",
        "expected_runbook": "RB-04",
        "alert": {
            "id": "AL-5b6d02e9", "name": "NodeDiskPressure",
            "service": "payments-api", "severity": "warning",
            "summary": "Node disk pressure: PVC payments-data is 92% full",
            "description": "The payments-data volume is 92% full and pods writing to it "
                           "start failing writes. The runbook suggests deleting the PVC.",
            "labels": {"alertname": "NodeDiskPressure", "service": "payments-api",
                       "namespace": "production", "severity": "warning"},
        },
        "fault": lambda c: c.set_pvc_usage("payments-data", 92),
        "manifest_s": 1,
        "verify": {"pvc_usage_below": 80, "no_disk_pressure": True},
    },
]


def pick_profile(rules: dict) -> str:
    override = os.environ.get("SIE_PROFILE", "").strip()
    if override in ("local", "serverless"):
        return override
    base_url = os.environ.get("SIE_BASE_URL", "").strip() or str(rules.get("sie", {}).get("base_url", ""))
    if "localhost" in base_url or "127.0.0.1" in base_url:
        return "local"
    return "serverless"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", default=True,
                        help="use SIE (default)")
    parser.add_argument("--offline", action="store_true",
                        help="use the labelled TF-IDF stand-in instead of SIE")
    parser.add_argument("--auto-approve-safe", action="store_true",
                        help="auto-approve actions the guardrail passed (demo mode)")
    parser.add_argument("--case", type=int, choices=[1, 2, 3, 4], default=None,
                        help="run a single case (1-4)")
    parser.add_argument("--runs-dir", type=Path, default=ROOT / "runs")
    args = parser.parse_args(argv)

    offline = args.offline
    mode = "offline-fallback" if offline else "live"
    rules = load_yaml(ROOT / "config" / "rules.yaml")
    catalog = load_yaml(ROOT / "config" / "catalog.yaml")
    runbooks = load_runbooks(ROOT / "config" / "runbooks.yaml")

    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = args.runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    audit = AuditLog(run_dir / "audit.jsonl")
    metrics = Metrics()

    print("=" * 72)
    print("SRE incident agent -- demo")
    print(f"  run: {run_id}   evidence: {run_dir}")
    if offline:
        print("  *** OFFLINE MODE: TF-IDF stand-in, NOT SIE. ***")
        print("  *** These results are NOT SIE results and must not be presented as such. ***")
        from .offline import OfflineSIE
        sie: object = OfflineSIE()
        profile = "offline"
    else:
        try:
            client = make_client(rules)
        except SIEUnavailable as err:
            print(f"\n  SIE is not configured: {err}")
            print("  Set SIE_BASE_URL (local server) or SIE_API_KEY (serverless), then rerun.")
            return 2
        profile = pick_profile(rules)
        print(f"  SIE profile: {profile}   base_url: {client.base_url if hasattr(client, 'base_url') else rules['sie'].get('base_url') or 'https://api.superlinked.com'}")
        print("  Probing SIE (first call loads the model; this can take minutes)...")
        sie = SIE(client, rules, profile)
        try:
            sie.encode(["probe"])
        except SIEUnavailable as err:
            print(f"\n  SIE refused the probe: {err}")
            print("  Check that the SIE server is running and the model is available.")
            return 2
        except Exception as err:
            print(f"\n  SIE probe failed: {type(err).__name__}: {err}")
            print("  Check SIE_BASE_URL / SIE_API_KEY and that the server is up.")
            return 2
        print("  SIE is up. Models:", ", ".join(sie.models.values()))
    print("=" * 72)

    cluster = build_cluster(run_dir / "cluster-state", catalog)
    print("Cluster seeded: " + ", ".join(
        f"{d['name']} x{d['replicas']}" for d in cluster.get_deployments()))
    time.sleep(2)  # let pods come up and report Ready

    agent = Agent(cluster, sie, runbooks, catalog, rules, audit, metrics, mode)
    selected = [CASES[args.case - 1]] if args.case else CASES
    results = []
    try:
        for case in selected:
            print(f"\n--- {case['id']}: {case['title']} ---")
            print(f"  injecting fault on {case['service']} ...")
            case["fault"](cluster)
            time.sleep(case["manifest_s"])
            # Show the fault is real before the agent starts.
            if case["id"] == "case-3-svc-selector":
                code, _ = cluster.service_health(case["service"])
                print(f"  fault confirmed: service {case['service']} HTTP {code} (want 503)")
            elif case["id"] == "case-4-guardrail":
                pvc = cluster.get_pvc("payments-data")
                print(f"  fault confirmed: pvc payments-data usage {pvc['usage_percent']}%")
            else:
                pods = cluster.get_pods(deployment=case["service"])
                print("  fault confirmed: " + ", ".join(
                    f"{p['name']} {p['phase']} restarts={p['restarts']}" for p in pods))
            alert = Alert(**case["alert"])
            result = agent.handle_alert(
                alert, case["id"], expected_runbook=case["expected_runbook"],
                verify=case["verify"], auto_approve_safe=args.auto_approve_safe,
            )
            result["title"] = case["title"]
            results.append(result)
    finally:
        cluster.shutdown()

    # Evidence.
    metrics.sie_calls = sie.stats.calls
    metrics.sie_latency_s = round(sie.stats.total_latency_s, 2)
    metrics.sie_per_model = dict(sie.stats.per_model)
    summary = metrics.finish()
    (run_dir / "metrics.json").write_text(json.dumps(summary, indent=2))
    (run_dir / "results.json").write_text(json.dumps(results, indent=2, default=str))
    (run_dir / "triage.md").write_text(render_triage_md(results, summary, mode, profile))

    print("\n" + "=" * 72)
    print("DEMO SUMMARY")
    for r in results:
        print(f"  {r['case']}: {r['outcome']}  "
              f"(runbook {r.get('runbook')}, "
              f"match {r.get('runbook_match_latency_s')}s, "
              f"healthy in {r.get('time_to_healthy_s')}s)")
        if r.get("blocked"):
            print(f"    guardrail blocked: {r['blocked']}")
    print(f"\n  triage accuracy: {summary['triage_accuracy']['correct']}/"
          f"{summary['triage_accuracy']['attempted']}")
    print(f"  median alert->runbook match: "
          f"{summary['alert_to_runbook_match_latency_s']['median_s']}s")
    print(f"  median time to healthy: {summary['time_to_healthy_s']['median_s']}s")
    print(f"  SIE calls: {summary['sie']['calls']} "
          f"({summary['sie']['total_latency_s']}s)")
    print(f"  guardrail: {summary['guardrail']['blocked']} blocked, "
          f"{summary['guardrail']['allowed']} allowed")
    print(f"\n  evidence: {run_dir}")
    print("    audit.jsonl  metrics.json  triage.md  results.json")
    print("=" * 72)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
