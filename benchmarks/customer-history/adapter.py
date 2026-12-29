"""Configurable black-box HTTP client and subprocess lifecycle manager."""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from urllib.parse import urlencode, urlparse


def pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def load_contract(path: Path | None) -> dict:
    default_path = Path(__file__).with_name("contract.default.json")
    contract = json.loads(default_path.read_text(encoding="utf-8"))
    if path is not None:
        override = json.loads(path.read_text(encoding="utf-8"))
        for key, value in override.items():
            if isinstance(value, dict) and isinstance(contract.get(key), dict):
                contract[key] = {**contract[key], **value}
            else:
                contract[key] = value
    return contract


class ManagedHTTPTarget:
    """Black-box HTTP harness against either an external base URL or a managed subprocess."""

    def __init__(
        self,
        contract: dict,
        *,
        base_url: str | None = None,
        app_dir: Path | None = None,
        state_dir: Path | None = None,
    ):
        self.contract = contract
        self.external_base_url = base_url.rstrip("/") if base_url else None
        self.app_dir = app_dir.resolve() if app_dir else None
        self._owned_tmpdir = None
        if state_dir is not None:
            self.state_dir = state_dir.resolve()
        else:
            self._owned_tmpdir = tempfile.TemporaryDirectory(prefix="rewind-history-qa-")
            self.state_dir = Path(self._owned_tmpdir.name)
        self.proc: subprocess.Popen | None = None
        self.host = "127.0.0.1"
        self.port: int | None = None
        self.stdout_tail: list[str] = []

        if self.external_base_url:
            parsed = urlparse(self.external_base_url)
            self.host = parsed.hostname or "127.0.0.1"
            self.port = parsed.port or (443 if parsed.scheme == "https" else 80)
        elif self.app_dir is None:
            raise ValueError("Specify either --base-url or --app-dir for HTTP target mode.")

    @property
    def can_restart(self) -> bool:
        return self.app_dir is not None and self.external_base_url is None

    def start(self) -> None:
        if self.external_base_url is not None:
            self._wait_ready()
            return
        assert self.app_dir is not None
        launch = self.contract["launch"]
        self.port = pick_free_port()
        entrypoint = self.app_dir / launch["entrypoint"]
        if not entrypoint.is_file():
            raise FileNotFoundError(f"Server entrypoint not found: {entrypoint}")
        cmd = [sys.executable, str(entrypoint), launch.get("port_flag", "--port"), str(self.port)]
        extra_args = launch.get("extra_args", [])
        for arg in extra_args:
            cmd.append(arg.format(port=self.port, state_dir=str(self.state_dir)))

        env = os.environ.copy()
        for k, v in launch.get("env", {}).items():
            env[k] = str(v)
        # Never allow live Groq calls during QA.
        env["GROQ_API_KEY"] = ""
        if launch.get("state_dir_env"):
            env[launch["state_dir_env"]] = str(self.state_dir)
        if launch.get("db_path_env"):
            env[launch["db_path_env"]] = str(self.state_dir / "history.db")

        self.proc = subprocess.Popen(
            cmd,
            cwd=str(self.app_dir),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self._wait_ready()

    def _wait_ready(self, timeout_s: float = 10.0) -> None:
        deadline = time.monotonic() + timeout_s
        demo_route = self.contract["routes"]["demo"]
        last_err = None
        while time.monotonic() < deadline:
            if self.proc is not None and self.proc.poll() is not None:
                output = self.proc.stdout.read() if self.proc.stdout else ""
                raise RuntimeError(f"Target server exited early ({self.proc.returncode}): {output[-800:]}")
            try:
                status, _ = self.request("GET", demo_route)
                if 200 <= status < 500:
                    return
            except (OSError, HTTPException) as exc:
                last_err = exc
            time.sleep(0.05)
        raise RuntimeError(f"Timed out waiting for target server on {self.host}:{self.port} ({last_err})")

    def stop(self) -> None:
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=5)
            if self.proc.stdout:
                try:
                    self.stdout_tail.append(self.proc.stdout.read()[-2000:])
                except OSError:
                    pass
                self.proc.stdout.close()
            self.proc = None

    def restart(self) -> None:
        if not self.can_restart:
            raise RuntimeError("Server restart requires --app-dir (not external --base-url).")
        self.stop()
        self.start()

    def close(self) -> None:
        self.stop()
        if self._owned_tmpdir is not None:
            shutil.rmtree(self._owned_tmpdir.name, ignore_errors=True)
            self._owned_tmpdir = None

    def request(
        self,
        method: str,
        path: str,
        payload: object | None = None,
        *,
        raw_body: bytes | None = None,
        content_type: str = "application/json",
        headers: dict[str, str] | None = None,
        timeout: float = 5.0,
    ) -> tuple[int, object]:
        assert self.port is not None
        conn = HTTPConnection(self.host, self.port, timeout=timeout)
        req_headers = dict(headers or {})
        body_bytes: bytes | None = None
        if raw_body is not None:
            body_bytes = raw_body
            if "Content-Type" not in req_headers and content_type is not None:
                req_headers["Content-Type"] = content_type
        elif payload is not None:
            body_bytes = json.dumps(payload).encode("utf-8")
            if "Content-Type" not in req_headers and content_type is not None:
                req_headers["Content-Type"] = content_type
        try:
            conn.request(method, path, body=body_bytes, headers=req_headers)
            resp = conn.getresponse()
            raw = resp.read()
            try:
                parsed = json.loads(raw) if raw else {}
            except ValueError:
                parsed = {"raw_text": raw.decode("utf-8", errors="replace")}
            return resp.status, parsed
        finally:
            conn.close()

    def get_demo(self) -> tuple[int, dict]:
        status, body = self.request("GET", self.contract["routes"]["demo"])
        return status, body if isinstance(body, dict) else {"body": body}

    def evaluate_policy(self, payload: dict) -> tuple[int, dict]:
        status, body = self.request("POST", self.contract["routes"]["policy"], payload)
        return status, body if isinstance(body, dict) else {"body": body}

    def enforce(self, payload: dict, *, headers: dict[str, str] | None = None) -> tuple[int, dict]:
        status, body = self.request("POST", self.contract["routes"]["enforce"], payload, headers=headers)
        return status, body if isinstance(body, dict) else {"body": body}

    def get_history(self, **params: object) -> tuple[int, dict]:
        route = self.contract["routes"].get("history", "/api/history")
        query = urlencode({k: v for k, v in params.items() if v is not None})
        full = f"{route}?{query}" if query else route
        status, body = self.request("GET", full)
        return status, body if isinstance(body, dict) else {"body": body}

    def reset(self, payload: dict | None = None) -> tuple[int, dict]:
        route = self.contract["routes"].get("reset", "/api/reset")
        status, body = self.request("POST", route, payload or {})
        return status, body if isinstance(body, dict) else {"body": body}
