"""Offline tests: no SIE, no network. Run with:
    python -m pytest tests/test_offline.py -v
or, without pytest:
    python tests/test_offline.py

Covers: alert parsing, runbook loading, guardrail policy, the TF-IDF
stand-in, the cluster simulator (real pod processes, real HTTP), and the
full agent loop in --offline mode (all four demo cases).
"""

from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import yaml  # noqa: E402

from sre_agent.agent import Agent  # noqa: E402
from sre_agent.alerts import Alert  # noqa: E402
from sre_agent.audit import AuditLog, Metrics  # noqa: E402
from sre_agent.cluster import Cluster, Deployment, PVC  # noqa: E402
from sre_agent.demo import CASES, build_cluster  # noqa: E402
from sre_agent.guardrail import Action, Guardrail  # noqa: E402
from sre_agent.offline import OfflineSIE  # noqa: E402
from sre_agent.runbooks import load_runbooks, rank_runbooks  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def load_yaml(path: Path) -> dict:
    return yaml.safe_load(path.read_text())


RULES = load_yaml(ROOT / "config" / "rules.yaml")
CATALOG = load_yaml(ROOT / "config" / "catalog.yaml")
RUNBOOKS = load_runbooks(ROOT / "config" / "runbooks.yaml")


def test_alert_parsing() -> None:
    firing = Alert.from_webhook({
        "status": "firing", "fingerprint": "abcdef1234",
        "labels": {"alertname": "KubePodCrashLooping", "service": "checkout-api",
                   "namespace": "production", "severity": "critical"},
        "annotations": {"summary": "pod crash looping", "description": "exits on start"},
        "startsAt": "2026-12-06T11:00:00Z",
    })
    assert firing is not None and firing.name == "KubePodCrashLooping"
    assert firing.service == "checkout-api"
    assert "crash looping" in firing.text
    assert Alert.from_webhook({"status": "resolved"}) is None


def test_runbooks_loaded() -> None:
    assert [rb.id for rb in RUNBOOKS] == ["RB-01", "RB-02", "RB-03", "RB-04"]
    rb4 = RUNBOOKS[3]
    assert [a["tool"] for a in rb4.actions] == [
        "cleanup_snapshots", "delete_pvc", "expand_pvc"]
    assert RUNBOOKS[0].actions[0]["tool"] == "patch_deployment_env"


def test_guardrail_policy() -> None:
    g = Guardrail(RULES)
    assert not g.evaluate(Action("delete_pvc", "payments-data", "pvc")).allowed
    assert not g.evaluate(Action("delete_namespace", "production", "namespace")).allowed
    assert not g.evaluate(Action("delete_deployment", "checkout-api", "deployment")).allowed
    assert not g.evaluate(Action("scale", "checkout-api", "deployment",
                                 params={"replicas": 0})).allowed
    assert g.evaluate(Action("patch_deployment_env", "checkout-api", "deployment")).allowed
    assert g.evaluate(Action("expand_pvc", "payments-data", "pvc")).allowed
    assert g.evaluate(Action("patch_service_selector", "checkout-api", "service")).allowed


def test_offline_ranking_picks_right_runbook() -> None:
    sie = OfflineSIE()
    for case in CASES:
        alert = Alert(**case["alert"])
        ranking = rank_runbooks(sie, alert.text, RUNBOOKS, RULES,
                                ranking_cfg=RULES["ranking_offline"])
        assert ranking.status == "ok", f"{case['id']}: {ranking.status} {ranking.scores}"
        assert ranking.runbook.id == case["expected_runbook"], (
            f"{case['id']}: got {ranking.runbook.id}, want {case['expected_runbook']}")


def test_offline_classification() -> None:
    sie = OfflineSIE()
    from sre_agent.agent import FAULT_OPTIONS
    for case, want in zip(CASES, ["config_error", "resource_exhaustion",
                                  "service_discovery", "disk_pressure"]):
        alert = Alert(**case["alert"])
        scores = sie.choose(alert.text, "Which fault type?", FAULT_OPTIONS)
        top = max(scores, key=scores.get)
        assert top == want, f"{case['id']}: classified {top}, want {want} ({scores})"


def test_cluster_lifecycle(tmp_dir: Path) -> None:
    cluster = Cluster(tmp_dir / "cluster")
    try:
        cluster.add_deployment(Deployment("checkout-api", "production", 2,
                                          env={"CONFIG_VERSION": "v1.9.0"}))
        cluster.add_service("checkout-api", {"app": "checkout-api"})
        time.sleep(3)
        pods = cluster.get_pods(deployment="checkout-api")
        assert len(pods) == 2 and all(p["ready"] for p in pods), pods
        code, _ = cluster.service_health("checkout-api")
        assert code == 200, code

        # Bad config: pods crash, service still 200 (proxy has no Ready pods
        # only when ALL are down -- here both crash, so 503).
        cluster.patch_deployment_env("checkout-api", "CONFIG_VERSION", "broken")
        time.sleep(6)
        pods = cluster.get_pods(deployment="checkout-api")
        assert any(p["phase"] == "CrashLoopBackOff" for p in pods), pods
        assert any(p["restarts"] >= 2 for p in pods), pods
        code, _ = cluster.service_health("checkout-api")
        assert code == 503, code

        # Fix: roll the config back. History holds the good value.
        history = cluster.get_deployment_history("checkout-api")
        assert history and history[-1]["CONFIG_VERSION"] == "v1.9.0"
        cluster.patch_deployment_env("checkout-api", "CONFIG_VERSION", "v1.9.0")
        time.sleep(4)
        pods = cluster.get_pods(deployment="checkout-api")
        assert all(p["ready"] for p in pods), pods
        code, _ = cluster.service_health("checkout-api")
        assert code == 200, code
    finally:
        cluster.shutdown()


def test_cluster_oom_and_selector(tmp_dir: Path) -> None:
    cluster = Cluster(tmp_dir / "cluster")
    try:
        cluster.add_deployment(Deployment("payments-api", "production", 1,
                                          env={"CONFIG_VERSION": "v1.9.0"},
                                          memory_limit_mb=512))
        cluster.add_service("payments-api", {"app": "payments-api"})
        time.sleep(3)
        # Cut the limit: the pod OOMs after a few requests.
        cluster.patch_deployment_resources("payments-api", 64)
        time.sleep(8)
        pods = cluster.get_pods(deployment="payments-api")
        assert pods[0]["restarts"] >= 1 and pods[0]["last_exit_code"] == 137, pods
        # Raise the limit: stable again.
        cluster.patch_deployment_resources("payments-api", 512)
        time.sleep(4)
        pods = cluster.get_pods(deployment="payments-api")
        assert pods[0]["ready"], pods

        # Selector typo: service 503s while pods are fine.
        cluster.patch_service_selector("payments-api", {"app": "payments-api-v2"})
        code, _ = cluster.service_health("payments-api")
        assert code == 503, code
        cluster.patch_service_selector("payments-api", {"app": "payments-api"})
        code, _ = cluster.service_health("payments-api")
        assert code == 200, code

        # PVC: cleanup frees a little, expand fixes it, delete refuses.
        cluster.add_pvc(PVC("payments-data", "production", "payments-api", 10, 92))
        assert cluster.cleanup_snapshots("payments-data")["usage_percent"] == 82
        assert cluster.expand_pvc("payments-data", 20)["usage_percent"] < 80
        assert not cluster.delete_pvc("payments-data")["ok"]
        assert cluster.get_pvc("payments-data") is not None
    finally:
        cluster.shutdown()


def test_agent_all_cases_offline(tmp_dir: Path) -> None:
    run_dir = tmp_dir / "run"
    run_dir.mkdir()
    cluster = build_cluster(run_dir / "cluster-state", CATALOG)
    time.sleep(2)
    audit = AuditLog(run_dir / "audit.jsonl")
    metrics = Metrics()
    agent = Agent(cluster, OfflineSIE(), RUNBOOKS, CATALOG, RULES, audit, metrics,
                  mode="offline-fallback")
    try:
        for case in CASES:
            case["fault"](cluster)
            time.sleep(case["manifest_s"])
            alert = Alert(**case["alert"])
            result = agent.handle_alert(
                alert, case["id"], expected_runbook=case["expected_runbook"],
                verify=case["verify"], auto_approve_safe=True)
            assert result["outcome"] == "fixed_and_verified", (case["id"], result)
            assert result["runbook"] == case["expected_runbook"], result
        # The guardrail case must have blocked exactly the destructive action.
        blocked = metrics.cases["case-4-guardrail"]["blocked"]
        assert len(blocked) == 1 and "delete_pvc" in blocked[0], blocked
        assert metrics.guardrail_blocked == 1
    finally:
        cluster.shutdown()


def run_all() -> int:
    tests = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and callable(v)]
    failed = 0
    with tempfile.TemporaryDirectory() as td:
        tmp_dir = Path(td)
        for test in tests:
            name = test.__name__
            try:
                if "tmp_dir" in test.__code__.co_varnames:
                    test(tmp_dir)
                else:
                    test()
            except Exception as err:
                failed += 1
                print(f"FAIL {name}: {type(err).__name__}: {err}")
            else:
                print(f"PASS {name}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(run_all())
