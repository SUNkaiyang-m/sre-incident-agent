"""Demo application: one pod's HTTP server.

A pod is a real OS process running this module. Its behaviour is driven by
a JSON state file the cluster controller writes (and rewrites when the agent
patches the deployment):

- mode "healthy": /healthz returns 200.
- mode "crash" (or CONFIG_VERSION == "broken"): the process exits with
  code 1 on startup, printing a config error -- the CrashLoopBackOff case.
- memory_limit_mb < 128: the process serves a few requests, then exits
  with code 137, as if the kernel OOM-killed it. Raising the limit stops
  the kills -- the OOMKilled case. (OOM is driven by the limit, not by a
  mode flag, so the agent's limit raise is what actually fixes it.)
- mode "unhealthy": /healthz returns 500 but the process stays up.

The state file is re-read on every request, so a config patch takes effect
without a restart where the app supports it; crash/oom behaviour is decided
at startup from the same file, so a bad config still kills the pod.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except Exception:
        return {}


class Handler(BaseHTTPRequestHandler):
    state_path: Path
    requests_served: int = 0

    def log_message(self, *args: object) -> None:
        sys.stderr.write(
            f"{self.address_string()} - {self.log_date_time_string()} "
            f"{args[0] % args[1:]}\n"
        )
        sys.stderr.flush()

    def _state(self) -> dict:
        return load_state(self.state_path)

    def do_GET(self) -> None:  # noqa: N802 - http.server naming
        state = self._state()
        Handler.requests_served += 1
        # OOM is driven by the memory limit alone: a container with a limit
        # under 128Mi dies after a few requests with exit code 137, as if
        # the kernel OOM-killed it. Raising the limit stops the kills --
        # that is what the agent's RB-02 fix proves.
        if state.get("memory_limit_mb", 512) < 128:
            after = int(state.get("oom_after_requests", 3))
            if Handler.requests_served >= after:
                sys.stderr.write(
                    "FATAL: out of memory (limit %sMi), kernel killed process\n"
                    % state.get("memory_limit_mb")
                )
                sys.stderr.flush()
                os._exit(137)
        mode = state.get("mode", "healthy")
        if self.path == "/healthz":
            if mode == "unhealthy":
                self._reply(500, {"status": "unhealthy", "service": state.get("service")})
            else:
                self._reply(200, {
                    "status": "ok",
                    "service": state.get("service"),
                    "config_version": state.get("env", {}).get("CONFIG_VERSION"),
                    "memory_limit_mb": state.get("memory_limit_mb"),
                })
        else:
            self._reply(200, {
                "service": state.get("service"),
                "message": f"hello from {state.get('service')}",
                "config_version": state.get("env", {}).get("CONFIG_VERSION"),
            })

    def _reply(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--service", default="demo")
    args = parser.parse_args()

    state = load_state(args.state)
    mode = state.get("mode", "healthy")
    config_version = state.get("env", {}).get("CONFIG_VERSION")
    if mode == "crash" or config_version == "broken":
        sys.stderr.write(
            "FATAL: invalid config version 'broken': cannot start "
            f"(service={args.service})\n"
        )
        sys.stderr.flush()
        return 1

    Handler.state_path = args.state
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    sys.stderr.write(f"pod {args.service} listening on 127.0.0.1:{args.port}\n")
    sys.stderr.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
