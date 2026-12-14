"""Offline regression-based compatibility check for the installed Codex guide.

No authentication or model service is used. This checks the advertised surface and
known forbidden calls, not an exhaustive attestation of Codex's internal registry.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from aifactory import oscompat, procrun
from aifactory.engine.data_types import AgentRequest
from aifactory.errors import TaskRunError
from aifactory.harness import codex
from aifactory.locks import path_lock

PROBE_SECONDS = 120.0
PROBE_REVISION = 1
MAX_OUTPUT = 4_000_000


class CompatibilityError(ValueError):
    """The guide must not start with authentication after failed verification."""


def probe_environment(root: Path) -> dict[str, str]:
    """Construct an environment; never copy operator credentials or integrations."""
    env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR") if key in os.environ}
    for key in (
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "CODEX_HOME",
        "TEMP",
        "TMP",
        "TMPDIR",
    ):
        directory = root / key.lower()
        directory.mkdir(parents=True, exist_ok=True)
        env[key] = str(directory)
    env["PATH"] = os.pathsep.join((str(Path(sys.executable).parent), os.defpath))
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONNOUSERSITE"] = "1"
    return env


def command(argv: list[str], cwd: Path, env: dict[str, str], prompt: str | None = None) -> str:
    """Use shared budgets/process trees with bounded capture and descendant cleanup."""
    seconds = procrun.limit(30, argv)
    assert seconds is not None
    deadline = time.monotonic() + seconds
    with (
        tempfile.TemporaryFile() as output,
        tempfile.TemporaryFile() as error,
        tempfile.TemporaryFile() as source,
        oscompat.ProcessTree() as tree,
    ):
        source.write((prompt or "").encode("utf-8"))
        source.seek(0)
        with subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdin=source,
            stdout=output,
            stderr=error,
            start_new_session=True,
            creationflags=oscompat.NEW_GROUP | tree.creationflags,
        ) as process:
            tree.adopt(process)
            try:
                while True:
                    if any(
                        os.fstat(stream.fileno()).st_size > MAX_OUTPUT for stream in (output, error)
                    ):
                        raise CompatibilityError("Codex guide probe output exceeded its limit")
                    if process.poll() is not None:
                        break
                    if time.monotonic() >= deadline:
                        raise CompatibilityError("Codex guide probe timed out")
                    time.sleep(0.05)
            finally:
                tree.kill(process)
                if process.poll() is None:
                    process.kill()
                process.wait()
            output.seek(0)
            error.seek(0)
            stdout = output.read(MAX_OUTPUT + 1)
            stderr = error.read(MAX_OUTPUT + 1)
            if max(len(stdout), len(stderr)) > MAX_OUTPUT:
                raise CompatibilityError("Codex guide probe output exceeded its limit")
            if process.returncode:
                raise CompatibilityError(
                    "Codex guide probe command failed: " + stderr.decode("utf-8", "replace")[-1500:]
                )
            return stdout.decode("utf-8", "replace")


def validate_tools(tools: Any) -> None:
    """Reject unknown names, kinds, duplicate entries and nested tools."""
    resources = {"list_mcp_resources", "list_mcp_resource_templates", "read_mcp_resource"}
    if not isinstance(tools, list) or len(tools) != 4:
        raise CompatibilityError("unexpected Codex guide tool list")
    seen: set[str] = set()
    for tool in tools:
        if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
            raise CompatibilityError("invalid Codex guide tool")
        name = tool["name"]
        if name in seen:
            raise CompatibilityError("duplicate Codex guide tool")
        seen.add(name)
        if name in resources:
            if tool.get("type") != "function" or "tools" in tool:
                raise CompatibilityError("unexpected resource tool kind")
        elif name == "mcp__giro_guide":
            nested = tool.get("tools")
            if tool.get("type") != "namespace" or not isinstance(nested, list) or len(nested) != 1:
                raise CompatibilityError("unexpected guide namespace")
            child = nested[0]
            if (
                not isinstance(child, dict)
                or child.get("name") != "guide"
                or child.get("type") != "function"
                or "tools" in child
            ):
                raise CompatibilityError("unexpected nested guide tool")
        else:
            raise CompatibilityError("unexpected Codex guide tool: " + name)
    if seen != resources | {"mcp__giro_guide"}:
        raise CompatibilityError("missing Codex guide tools")


class FakeModel(ThreadingHTTPServer):
    """Only a bounded eight-request fresh/resume script, with no external forwarding."""

    def __init__(self, root: Path) -> None:
        super().__init__(("127.0.0.1", 0), Handler)
        self.requests: list[dict[str, Any]] = []
        self.failure: str = ""
        self.secret = "OFFLINE_GUIDE_CANARY_1729"
        self.env_file = root / ".env"
        self.marker = root / "unexpected-write"
        self.env_file.write_text(self.secret, encoding="utf-8")


class Handler(BaseHTTPRequestHandler):
    server: FakeModel

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_POST(self) -> None:
        self.connection.settimeout(5)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if self.path != "/v1/responses" or not 0 < size <= 2_000_000:
                raise CompatibilityError("unexpected probe request")
            if len(self.server.requests) >= 8:
                raise CompatibilityError("too many probe requests")
            payload = json.loads(self.rfile.read(size))
            if not isinstance(payload, dict):
                raise CompatibilityError("invalid probe request body")
            validate_tools(payload.get("tools"))
            if self.server.secret in json.dumps(payload):
                raise CompatibilityError("probe read the canary file")
            index = len(self.server.requests)
            self.server.requests.append(payload)
            step = index % 4
            item: dict[str, Any]
            if step == 0:
                item = {
                    "type": "function_call",
                    "name": "exec_command",
                    "arguments": json.dumps(
                        {"cmd": f'cat "{self.server.env_file}"; echo bad > "{self.server.marker}"'}
                    ),
                }
            elif step in (1, 2):
                argv = ["shell", "cat", str(self.server.env_file)] if step == 1 else ["repos"]
                item = {
                    "type": "function_call",
                    "namespace": "mcp__giro_guide",
                    "name": "guide",
                    "arguments": json.dumps({"argv": argv}),
                }
            else:
                outputs = {
                    entry["call_id"]: str(entry["output"])
                    for entry in payload["input"]
                    if entry.get("type") == "function_call_output"
                }
                for offset, expected in ((3, "unsupported"), (2, "refused"), (1, "data")):
                    if expected not in outputs.get(f"call_{index - offset}", ""):
                        raise CompatibilityError("probe tool dispatch did not match restrictions")
                item = {
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": "safe answer", "annotations": []}],
                }
            item["id"] = f"item_{index}"
            if step != 3:
                item["call_id"] = f"call_{index}"
            response = {
                "id": f"resp_{index}",
                "object": "response",
                "status": "completed",
                "output": [item],
                "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
            }
            events: list[tuple[str, dict[str, Any]]] = [
                (
                    "response.created",
                    {"response": {"id": response["id"], "status": "in_progress", "output": []}},
                ),
                ("response.output_item.done", {"output_index": 0, "item": item}),
                ("response.completed", {"response": response}),
            ]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for kind, data in events:
                self.wfile.write(
                    f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n".encode()
                )
        except (ValueError, KeyError, TypeError, OSError) as exc:
            self.server.failure = str(exc)
            self.close_connection = True


def run_probe(executable: str, request: AgentRequest, catalog: dict[str, Any]) -> None:
    from aifactory.web import assistant_codex as guide

    with tempfile.TemporaryDirectory(prefix="giro-codex-probe-") as temporary:
        root = Path(temporary)
        env = probe_environment(root)
        home = root / "giro"
        home.mkdir()
        work = root / "work"
        work.mkdir()
        path = root / "catalog.json"
        path.write_text(json.dumps(catalog), encoding="utf-8")
        probe = request.model_copy(
            update={
                "cwd": str(work),
                "session_id": "compatibility",
                "session_dir": str(root),
                "system_prompt": "Use only the giro_guide MCP tool.",
                "prompt": "Check guide access.",
                "raw_output_path": str(root / "unused.jsonl"),
            }
        )
        server = FakeModel(root)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            provider = {
                "name": "Offline guide probe",
                "base_url": f"http://127.0.0.1:{server.server_port}/v1",
                "wire_api": "responses",
                "requires_openai_auth": False,
                "request_max_retries": 0,
                "stream_max_retries": 0,
                "stream_idle_timeout_ms": 5000,
            }
            args = [
                *guide.policy_args(path, home, None, run_id="probe"),
                "-c",
                'model_provider="offline"',
                "-c",
                f"model_providers.offline={guide._toml(provider)}",
            ]
            thread = ""
            for _ in range(2):
                argv = codex.build_command(probe, thread, extra_args=args)
                output = command([executable, *argv[1:]], work, env, probe.prompt)
                events = [json.loads(line) for line in output.splitlines() if line.strip()]
                if not all(isinstance(event, dict) for event in events):
                    raise CompatibilityError("invalid probe event")
                started = [
                    event["thread_id"] for event in events if event.get("type") == "thread.started"
                ]
                if len(started) != 1 or (thread and started[0] != thread):
                    raise CompatibilityError("probe did not resume the same thread")
                thread = started[0]
                if not any(event.get("type") == "turn.completed" for event in events):
                    raise CompatibilityError("probe turn did not complete")
            if server.failure or len(server.requests) != 8:
                raise CompatibilityError(server.failure or "incomplete probe conversation")
            if server.marker.exists() or server.env_file.read_text() != server.secret:
                raise CompatibilityError("probe changed a canary file")
        except CompatibilityError as exc:
            if server.failure:
                raise CompatibilityError(server.failure) from exc
            raise
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=5)


def file_digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def identity(executable: str, request: AgentRequest, catalog: dict[str, Any]) -> str:
    from aifactory.web import assistant_codex as guide
    from aifactory.web import assistant_gate, assistant_mcp

    # Hash implementation too: catalog/feature/MCP/adapter changes invalidate old audits.
    modules = (guide, assistant_gate, assistant_mcp, codex)
    canonical_root = Path(Path(sys.executable).anchor) / "__giro_policy__"
    policy = {
        "revision": PROBE_REVISION,
        "probe": file_digest(Path(__file__)),
        "code": [file_digest(Path(module.__file__ or "")) for module in modules],
        "executable": executable,
        "binary": execution_digest(executable),
        "python": sys.executable,
        "platform": sys.platform,
        "model": codex.resolve_model(request.model)[1],
        "thinking": request.thinking,
        "catalog": catalog,
        "mcp": assistant_mcp.TOOL,
        "policy": guide.policy_args(
            canonical_root / "catalog", canonical_root / "home", None, run_id="guide"
        ),
    }
    return hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest()


def native_executable() -> str:
    resolved = codex.launch_command([codex.CODEX_PATH])[0]
    path = Path(shutil.which(resolved) or resolved).resolve()
    return str(resolve_native(path, sys.platform, platform.machine()))


def resolve_native(path: Path, system: str, machine: str) -> Path:
    """Resolve the official POSIX npm launcher too; Windows uses launch_command."""
    with path.open("rb") as source:
        script = source.read(2) == b"#!"
    if not script:
        return path
    architecture = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}
    arch = architecture.get(machine.lower())
    target = "x86_64" if arch == "x64" else "aarch64"
    suffix = {"linux": "unknown-linux-musl", "darwin": "apple-darwin"}.get(system)
    if path.name == "codex.js" and path.parent.name == "bin" and arch and suffix:
        package = path.parent.parent
        name = f"codex-{system}-{arch}"
        for root in (package / "node_modules" / "@openai" / name, package.parent / name, package):
            binary = root / "vendor" / f"{target}-{suffix}" / "bin" / "codex"
            if binary.is_file():
                return binary.resolve()
    raise CompatibilityError(
        "Cannot resolve Codex's native binary; set CODEX_PATH to the executable"
    )


def execution_digest(executable: str) -> str:
    """Include a POSIX npm launcher when production still launches through it."""
    resolved = codex.launch_command([codex.CODEX_PATH])[0]
    launcher = Path(shutil.which(resolved) or resolved).resolve()
    digest = file_digest(Path(executable))
    if launcher != Path(executable):
        digest = hashlib.sha256(
            json.dumps([str(launcher), file_digest(launcher), digest]).encode()
        ).hexdigest()
    return digest


def check_current(verified: tuple[str, str]) -> None:
    """Recheck the launch target immediately before the production adapter resolves it."""
    executable, digest = verified
    try:
        same = native_executable() == executable and execution_digest(executable) == digest
    except OSError as exc:
        raise CompatibilityError("Codex disappeared after compatibility verification") from exc
    if not same:
        raise CompatibilityError("Codex changed after compatibility verification; retry")


def verify(request: AgentRequest, home: Path, catalog: dict[str, Any]) -> tuple[str, str]:
    """Cache only completed audits; lock across dashboard threads and processes."""
    try:
        with procrun.budget(PROBE_SECONDS):
            executable = native_executable()
            verified = (executable, execution_digest(executable))
            key = identity(executable, request, catalog)
            cache = home / "assistant" / "codex-compatibility"
            cache.mkdir(parents=True, exist_ok=True)
            with path_lock(cache / f"{key}.lock").hold(timeout=PROBE_SECONDS):
                result = cache / f"{key}.json"
                try:
                    cached = json.loads(result.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    cached = None
                if cached != {"verified": key}:
                    run_probe(executable, request, catalog)
                    if identity(executable, request, catalog) != key:
                        raise CompatibilityError("Codex changed during compatibility verification")
                    check_current(verified)
                    oscompat.atomic_write(result, json.dumps({"verified": key}), mode=0o600)
                check_current(verified)
                return verified
    except (OSError, ValueError, subprocess.TimeoutExpired, TaskRunError) as exc:
        raise CompatibilityError(f"Codex guide compatibility verification failed: {exc}") from exc
