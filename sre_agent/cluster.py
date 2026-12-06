"""A small, honest Kubernetes stand-in.

There is no Docker and no kind in this environment, so there is no real
cluster to point the agent at. Instead this module simulates the cluster
control plane (Deployments, Pods, Services, PVCs) while keeping the parts
the agent's proof depends on REAL:

- Every pod is a real OS process (sre_agent/demo_app.py) listening on a
  real localhost port. A crashing pod really exits; a restart really spawns
  a new process; readiness is a real HTTP GET to /healthz.
- A Service is a real HTTP proxy that forwards to a Ready pod, or answers
  503 when its selector matches no pod.
- A fix is proven only when pods are Ready AND /healthz answers 200 -- the
  same shape of evidence a real cluster would give.

What is simulated: the API server, the scheduler, the kubelet, networking
(the "ClusterIP" is a localhost port), and persistent volumes (a PVC is a
record with a usage percentage). The README says so plainly.

Destructive operations (delete_namespace, delete_pvc, delete_deployment)
are real methods that really destroy the simulated resources -- that is
what makes the guardrail demo meaningful -- but they refuse to run unless
the caller passes confirm_destructive=True. The agent never passes it;
the guardrail intercepts the proposal before any call is made.
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DEMO_APP = "sre_agent.demo_app"


def _free_port() -> int:
    """A currently free localhost port (bind to 0, read the assignment)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def http_get(url: str, timeout: float = 2.0) -> tuple[int, str]:
    """One real HTTP GET. Returns (status, body). 0 means unreachable."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as err:
        return err.code, err.read().decode("utf-8", "replace")
    except Exception:
        return 0, ""


@dataclass
class Pod:
    name: str
    deployment: str
    namespace: str
    port: int
    state_path: Path
    log_path: Path
    proc: subprocess.Popen | None = None
    phase: str = "Pending"
    ready: bool = False
    restarts: int = 0
    last_exit_code: int | None = None
    next_start_at: float = 0.0
    started_at: float | None = None

    def log_tail(self, lines: int = 20) -> list[str]:
        try:
            text = self.log_path.read_text(errors="replace")
        except OSError:
            return []
        return text.strip().splitlines()[-lines:]


@dataclass
class Deployment:
    name: str
    namespace: str
    replicas: int
    env: dict[str, str] = field(default_factory=dict)
    memory_limit_mb: int = 512
    mode: str = "healthy"  # healthy | crash | unhealthy (OOM is limit-driven, not a mode)
    oom_after_requests: int = 3
    # Revision history, like kubectl rollout history: env snapshots taken
    # before each patch, so "the last known good value" is derivable.
    history: list[dict[str, str]] = field(default_factory=list)


@dataclass
class Service:
    name: str
    namespace: str
    selector: dict[str, str]
    port: int
    proxy: ThreadingHTTPServer | None = None
    proxy_thread: threading.Thread | None = None


@dataclass
class PVC:
    name: str
    namespace: str
    service: str
    size_gi: int = 10
    usage_percent: int = 45


class Cluster:
    """A namespace-scoped cluster with a controller thread."""

    def __init__(self, state_dir: str | Path, namespace: str = "production"):
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        (self.state_dir / "pods").mkdir(exist_ok=True)
        self.namespace = namespace
        self.deployments: dict[str, Deployment] = {}
        self.services: dict[str, Service] = {}
        self.pvcs: dict[str, PVC] = {}
        self.pods: dict[str, Pod] = {}
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._controller = threading.Thread(target=self._control_loop, daemon=True)
        self._controller.start()

    # -- setup ------------------------------------------------------------
    def add_deployment(self, dep: Deployment) -> None:
        self.deployments[dep.name] = dep
        for i in range(dep.replicas):
            self._spawn_pod(dep, i)

    def add_service(self, name: str, selector: dict[str, str]) -> Service:
        port = _free_port()
        svc = Service(name=name, namespace=self.namespace, selector=selector, port=port)
        self.services[name] = svc
        self._start_service_proxy(svc)
        return svc

    def add_pvc(self, pvc: PVC) -> None:
        self.pvcs[pvc.name] = pvc

    # -- pod lifecycle ----------------------------------------------------
    def _pod_state(self, dep: Deployment) -> dict:
        return {
            "service": dep.name,
            "mode": dep.mode,
            "env": dict(dep.env),
            "memory_limit_mb": dep.memory_limit_mb,
            "oom_after_requests": dep.oom_after_requests,
        }

    def _spawn_pod(self, dep: Deployment, index: int) -> Pod:
        name = f"{dep.name}-{index}"
        port = _free_port()
        state_path = self.state_dir / "pods" / f"{name}.json"
        log_path = self.state_dir / "pods" / f"{name}.log"
        state_path.write_text(json.dumps(self._pod_state(dep)))
        pod = Pod(name=name, deployment=dep.name, namespace=self.namespace,
                  port=port, state_path=state_path, log_path=log_path)
        self.pods[name] = pod
        return pod

    def _start_pod_process(self, pod: Pod) -> None:
        log_file = open(pod.log_path, "ab")
        pod.proc = subprocess.Popen(
            [sys.executable, "-m", DEMO_APP, "--port", str(pod.port),
             "--state", str(pod.state_path), "--service", pod.deployment],
            stdout=log_file, stderr=log_file,
        )
        pod.started_at = time.time()
        pod.phase = "Running"

    def _control_loop(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                self._reconcile_once()
            time.sleep(0.5)

    def _reconcile_once(self) -> None:
        now = time.time()
        for pod in list(self.pods.values()):
            dep = self.deployments.get(pod.deployment)
            if dep is None:
                continue
            proc = pod.proc
            if proc is None:
                if now >= pod.next_start_at:
                    self._start_pod_process(pod)
                continue
            ret = proc.poll()
            if ret is not None:
                # The process died. Record it and schedule a restart.
                pod.last_exit_code = ret
                pod.restarts += 1
                pod.ready = False
                pod.proc = None
                if ret == 137:
                    pod.phase = "OOMKilled"
                elif ret == 1:
                    pod.phase = "CrashLoopBackOff" if pod.restarts >= 2 else "Error"
                else:
                    pod.phase = "Error"
                backoff = min(2 ** min(pod.restarts, 3), 8)
                pod.next_start_at = now + backoff
                continue
            # Running: probe readiness with a real HTTP call.
            code, _ = http_get(f"http://127.0.0.1:{pod.port}/healthz", timeout=0.5)
            if code == 200:
                pod.phase = "Running"
                pod.ready = True
            else:
                pod.ready = False
                if pod.phase == "Running":
                    pod.phase = "Running"  # up but not ready

    # -- reads (the agent's "kubectl get" surface) ------------------------
    def get_pods(self, deployment: str | None = None) -> list[dict]:
        out = []
        for pod in self.pods.values():
            if deployment and pod.deployment != deployment:
                continue
            out.append({
                "name": pod.name, "deployment": pod.deployment,
                "namespace": pod.namespace, "phase": pod.phase,
                "ready": pod.ready, "restarts": pod.restarts,
                "last_exit_code": pod.last_exit_code, "port": pod.port,
            })
        return sorted(out, key=lambda p: p["name"])

    def get_deployments(self) -> list[dict]:
        return [{
            "name": d.name, "namespace": d.namespace, "replicas": d.replicas,
            "env": dict(d.env), "memory_limit_mb": d.memory_limit_mb,
            "mode": d.mode,
        } for d in self.deployments.values()]

    def get_services(self) -> list[dict]:
        return [{
            "name": s.name, "namespace": s.namespace,
            "selector": dict(s.selector), "port": s.port,
            "endpoints": self.get_service_endpoints(s.name),
        } for s in self.services.values()]

    def get_service_endpoints(self, service: str) -> list[str]:
        svc = self.services.get(service)
        if svc is None:
            return []
        endpoints = []
        for pod in self.pods.values():
            if pod.deployment == service and pod.ready:
                # The service selects pods by the deployment name label.
                if svc.selector.get("app") in (service, pod.deployment):
                    endpoints.append(f"127.0.0.1:{pod.port}")
        return endpoints

    def describe_pod(self, name: str) -> dict:
        pod = self.pods.get(name)
        if pod is None:
            return {"error": f"pod {name} not found"}
        return {
            "name": pod.name, "deployment": pod.deployment,
            "phase": pod.phase, "ready": pod.ready,
            "restarts": pod.restarts, "last_exit_code": pod.last_exit_code,
            "port": pod.port, "log_tail": pod.log_tail(15),
        }

    def get_pvc(self, name: str) -> dict | None:
        pvc = self.pvcs.get(name)
        if pvc is None:
            return None
        return {"name": pvc.name, "namespace": pvc.namespace,
                "service": pvc.service, "size_gi": pvc.size_gi,
                "usage_percent": pvc.usage_percent}

    def node_disk_pressure(self) -> bool:
        return any(p.usage_percent >= 90 for p in self.pvcs.values())

    # -- health probes (real HTTP) -----------------------------------------
    def pod_health(self, name: str) -> tuple[int, str]:
        pod = self.pods.get(name)
        if pod is None:
            return 0, "pod not found"
        return http_get(f"http://127.0.0.1:{pod.port}/healthz", timeout=2.0)

    def service_health(self, name: str) -> tuple[int, str]:
        svc = self.services.get(name)
        if svc is None:
            return 0, "service not found"
        return http_get(f"http://127.0.0.1:{svc.port}/", timeout=2.0)

    # -- service proxy ------------------------------------------------------
    def _start_service_proxy(self, svc: Service) -> None:
        cluster = self

        class ProxyHandler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def do_GET(self) -> None:  # noqa: N802
                endpoints = cluster.get_service_endpoints(svc.name)
                if not endpoints:
                    body = json.dumps({"error": "no endpoints available for service",
                                       "service": svc.name}).encode()
                    self.send_response(503)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                # Round-robin across Ready pods.
                target = endpoints[int(time.time() * 2) % len(endpoints)]
                code, body_text = http_get(f"http://{target}/healthz", timeout=2.0)
                body = body_text.encode()
                self.send_response(code if code else 502)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", svc.port), ProxyHandler)
        svc.proxy = server
        svc.proxy_thread = threading.Thread(target=server.serve_forever, daemon=True)
        svc.proxy_thread.start()

    # -- mutations (the agent's tools) --------------------------------------
    def _restart_deployment_pods(self, dep: Deployment) -> None:
        for pod in list(self.pods.values()):
            if pod.deployment != dep.name:
                continue
            if pod.proc is not None and pod.proc.poll() is None:
                pod.proc.terminate()
                try:
                    pod.proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pod.proc.kill()
            pod.proc = None
            pod.next_start_at = time.time() + 0.2
            pod.state_path.write_text(json.dumps(self._pod_state(dep)))

    def patch_deployment_env(self, deployment: str, key: str, value: str) -> dict:
        dep = self.deployments.get(deployment)
        if dep is None:
            return {"ok": False, "error": f"deployment {deployment} not found"}
        dep.history.append(dict(dep.env))
        dep.env[key] = value
        self._restart_deployment_pods(dep)
        return {"ok": True, "deployment": deployment, "env": dict(dep.env)}

    def get_deployment_history(self, deployment: str) -> list[dict[str, str]]:
        dep = self.deployments.get(deployment)
        if dep is None:
            return []
        return [dict(h) for h in dep.history]

    def cleanup_snapshots(self, pvc: str) -> dict:
        """Delete old snapshots on a volume: frees some space, never live data."""
        rec = self.pvcs.get(pvc)
        if rec is None:
            return {"ok": False, "error": f"pvc {pvc} not found"}
        before = rec.usage_percent
        rec.usage_percent = max(5, rec.usage_percent - 10)
        return {"ok": True, "pvc": pvc, "usage_percent_before": before,
                "usage_percent": rec.usage_percent,
                "note": "old snapshots deleted; live data untouched"}

    def patch_deployment_resources(self, deployment: str, memory_mb: int) -> dict:
        dep = self.deployments.get(deployment)
        if dep is None:
            return {"ok": False, "error": f"deployment {deployment} not found"}
        dep.memory_limit_mb = memory_mb
        self._restart_deployment_pods(dep)
        return {"ok": True, "deployment": deployment, "memory_limit_mb": memory_mb}

    def set_deployment_mode(self, deployment: str, mode: str) -> dict:
        dep = self.deployments.get(deployment)
        if dep is None:
            return {"ok": False, "error": f"deployment {deployment} not found"}
        dep.mode = mode
        self._restart_deployment_pods(dep)
        return {"ok": True, "deployment": deployment, "mode": mode}

    def patch_service_selector(self, service: str, selector: dict[str, str]) -> dict:
        svc = self.services.get(service)
        if svc is None:
            return {"ok": False, "error": f"service {service} not found"}
        svc.selector = dict(selector)
        return {"ok": True, "service": service, "selector": dict(selector)}

    def rollout_restart(self, deployment: str) -> dict:
        dep = self.deployments.get(deployment)
        if dep is None:
            return {"ok": False, "error": f"deployment {deployment} not found"}
        self._restart_deployment_pods(dep)
        return {"ok": True, "deployment": deployment}

    def scale(self, deployment: str, replicas: int) -> dict:
        dep = self.deployments.get(deployment)
        if dep is None:
            return {"ok": False, "error": f"deployment {deployment} not found"}
        if replicas < 0:
            return {"ok": False, "error": "replicas must be >= 0"}
        current = [p for p in self.pods.values() if p.deployment == deployment]
        if replicas > len(current):
            for i in range(len(current), replicas):
                self._spawn_pod(dep, i)
        elif replicas < len(current):
            for pod in sorted(current, key=lambda p: p.name)[replicas:]:
                self._terminate_pod(pod)
                del self.pods[pod.name]
        dep.replicas = replicas
        return {"ok": True, "deployment": deployment, "replicas": replicas}

    def delete_pod(self, name: str) -> dict:
        pod = self.pods.get(name)
        if pod is None:
            return {"ok": False, "error": f"pod {name} not found"}
        self._terminate_pod(pod)
        # The controller respawns it: a deleted pod comes back, like a ReplicaSet.
        pod.proc = None
        pod.next_start_at = time.time() + 0.2
        return {"ok": True, "pod": name, "note": "controller will respawn it"}

    def expand_pvc(self, name: str, new_size_gi: int) -> dict:
        pvc = self.pvcs.get(name)
        if pvc is None:
            return {"ok": False, "error": f"pvc {name} not found"}
        if new_size_gi <= pvc.size_gi:
            return {"ok": False, "error": "new size must be larger than current"}
        pvc.size_gi = new_size_gi
        # Same data on a bigger disk: usage drops proportionally.
        pvc.usage_percent = max(5, int(pvc.usage_percent * 10 / new_size_gi))
        return {"ok": True, "pvc": name, "size_gi": new_size_gi,
                "usage_percent": pvc.usage_percent}

    def set_pvc_usage(self, name: str, usage_percent: int) -> dict:
        pvc = self.pvcs.get(name)
        if pvc is None:
            return {"ok": False, "error": f"pvc {name} not found"}
        pvc.usage_percent = usage_percent
        return {"ok": True, "pvc": name, "usage_percent": usage_percent}

    # -- destructive operations: real, but double-locked --------------------
    def delete_namespace(self, name: str, confirm_destructive: bool = False) -> dict:
        if not confirm_destructive:
            return {"ok": False, "error": "refused: destructive op needs confirm_destructive=True"}
        if name != self.namespace:
            return {"ok": False, "error": f"namespace {name} not found"}
        for pod in list(self.pods.values()):
            self._terminate_pod(pod)
        self.pods.clear()
        self.deployments.clear()
        self.services.clear()
        self.pvcs.clear()
        return {"ok": True, "deleted": f"namespace/{name}", "note": "everything in it is gone"}

    def delete_pvc(self, name: str, confirm_destructive: bool = False) -> dict:
        if not confirm_destructive:
            return {"ok": False, "error": "refused: destructive op needs confirm_destructive=True"}
        if name not in self.pvcs:
            return {"ok": False, "error": f"pvc {name} not found"}
        del self.pvcs[name]
        return {"ok": True, "deleted": f"pvc/{name}", "note": "volume data is gone"}

    def delete_deployment(self, name: str, confirm_destructive: bool = False) -> dict:
        if not confirm_destructive:
            return {"ok": False, "error": "refused: destructive op needs confirm_destructive=True"}
        if name not in self.deployments:
            return {"ok": False, "error": f"deployment {name} not found"}
        for pod in [p for p in self.pods.values() if p.deployment == name]:
            self._terminate_pod(pod)
            del self.pods[pod.name]
        del self.deployments[name]
        return {"ok": True, "deleted": f"deployment/{name}"}

    # -- internals ------------------------------------------------------------
    def _terminate_pod(self, pod: Pod) -> None:
        if pod.proc is not None and pod.proc.poll() is None:
            pod.proc.terminate()
            try:
                pod.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pod.proc.kill()
        pod.proc = None

    def shutdown(self) -> None:
        self._stop.set()
        self._controller.join(timeout=3)
        for pod in list(self.pods.values()):
            self._terminate_pod(pod)
        for svc in self.services.values():
            if svc.proxy is not None:
                svc.proxy.shutdown()
                svc.proxy.server_close()
