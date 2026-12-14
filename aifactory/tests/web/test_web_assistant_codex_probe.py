"""Compatibility caching, strict tool checks and bounded unauthenticated probes."""

from __future__ import annotations

import copy
import http.client
import json
import subprocess
import sys
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from aifactory import oscompat, procrun
from aifactory.engine.data_types import AgentRequest
from aifactory.harness import codex
from aifactory.web import assistant_codex as guide
from aifactory.web import assistant_codex_probe as probe


@pytest.fixture
def request_at(tmp_path: Path) -> AgentRequest:
    return AgentRequest(
        prompt="Why?",
        system_prompt="Use guide",
        model="gpt-5.5",
        thinking="low",
        cwd=str(tmp_path),
        session_id="test",
        session_dir=str(tmp_path / "sessions"),
        raw_output_path=str(tmp_path / "raw.jsonl"),
        allowed_commands=["./guide", "./guide *"],
    )


@pytest.fixture
def binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "codex.exe"
    path.write_bytes(b"CLI content, not a version string")
    monkeypatch.setattr(probe, "native_executable", lambda: str(path))
    monkeypatch.setattr(codex, "CODEX_PATH", str(path))
    return path


def catalog(model: str = "gpt-5.5") -> dict[str, Any]:
    return {"models": [{"slug": model, "shell_type": "disabled"}]}


@pytest.mark.parametrize(
    "system,machine,package_name,target",
    [
        ("linux", "x86_64", "codex-linux-x64", "x86_64-unknown-linux-musl"),
        ("darwin", "arm64", "codex-darwin-arm64", "aarch64-apple-darwin"),
    ],
)
@pytest.mark.parametrize("layout", ["nested", "sibling", "bundled"])
def test_posix_npm_resolves_actual_binary(
    tmp_path: Path,
    system: str,
    machine: str,
    package_name: str,
    target: str,
    layout: str,
) -> None:
    package = tmp_path / "@openai" / "codex"
    launcher = package / "bin" / "codex.js"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("#!/usr/bin/env node\n", encoding="utf-8")
    root = {
        "nested": package / "node_modules" / "@openai" / package_name,
        "sibling": package.parent / package_name,
        "bundled": package,
    }[layout]
    binary = root / "vendor" / target / "bin" / "codex"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"native executable")
    assert probe.resolve_native(launcher, system, machine) == binary.resolve()


def test_unknown_launcher_fails_clearly(tmp_path: Path) -> None:
    launcher = tmp_path / "custom-wrapper"
    launcher.write_text("#!/bin/sh\n", encoding="utf-8")
    with pytest.raises(probe.CompatibilityError, match="native binary"):
        probe.resolve_native(launcher, "linux", "x86_64")


def test_launcher_content_changes_execution_identity(
    binary: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launcher = tmp_path / "launcher.js"
    launcher.write_bytes(b"first launcher")
    monkeypatch.setattr(codex, "launch_command", lambda command: [str(launcher)])
    first = probe.execution_digest(str(binary))
    launcher.write_bytes(b"updated launcher")
    assert probe.execution_digest(str(binary)) != first


def tools() -> list[dict[str, Any]]:
    return [
        {"type": "function", "name": name}
        for name in ("list_mcp_resources", "list_mcp_resource_templates", "read_mcp_resource")
    ] + [
        {
            "type": "namespace",
            "name": "mcp__giro_guide",
            "tools": [{"type": "function", "name": "guide"}],
        }
    ]


def test_success_cache_and_invalidation(
    binary: Path,
    request_at: AgentRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(probe, "run_probe", lambda exe, req, cat: calls.append(req.model))
    data = catalog()
    first = probe.verify(request_at, tmp_path, data)
    assert first == (str(binary), probe.file_digest(binary))
    assert probe.verify(request_at, tmp_path, data) == first
    assert len(calls) == 1
    binary.write_bytes(b"updated CLI with the same advertised version")
    probe.verify(request_at, tmp_path, data)
    request_at.model = "gpt-6.1-sol"
    probe.verify(request_at, tmp_path, data)
    monkeypatch.setattr(probe, "PROBE_REVISION", probe.PROBE_REVISION + 1)
    probe.verify(request_at, tmp_path, data)
    changed = copy.deepcopy(data)
    changed["models"][0]["new_catalog_field"] = True
    probe.verify(request_at, tmp_path, changed)
    monkeypatch.setattr(guide, "DISABLED_FEATURES", (*guide.DISABLED_FEATURES, "future_tool"))
    probe.verify(request_at, tmp_path, changed)
    assert len(calls) == 6
    results = list((tmp_path / "assistant" / "codex-compatibility").glob("*.json"))
    assert len(results) == 6
    assert all(json.loads(path.read_text()) == {"verified": path.stem} for path in results)


def test_identity_ignores_session_paths_cwd_and_run_id(
    binary: Path,
    request_at: AgentRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = probe.identity(str(binary), request_at, catalog())
    other = tmp_path / "elsewhere"
    other.mkdir()
    monkeypatch.chdir(other)
    monkeypatch.setenv("GIRO_RUN_ID", "different-run")
    request_at.cwd = str(other)
    request_at.session_dir = str(other)
    request_at.prompt = "Different prompt"
    assert probe.identity(str(binary), request_at, catalog()) == before


@pytest.mark.parametrize("failure", ["unknown", "timeout"])
def test_failed_probe_is_never_cached(
    binary: Path,
    request_at: AgentRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    calls = []

    def fail(*args: Any) -> None:
        calls.append(True)
        if failure == "timeout":
            raise subprocess.TimeoutExpired("offline", 1)
        probe.validate_tools([*tools(), {"type": "function", "name": "shell"}])

    monkeypatch.setattr(probe, "run_probe", fail)
    for _ in range(2):
        with pytest.raises(probe.CompatibilityError):
            probe.verify(request_at, tmp_path, catalog())
    assert len(calls) == 2
    assert not list((tmp_path / "assistant" / "codex-compatibility").glob("*.json"))


def test_replacement_during_probe_does_not_publish_success(
    binary: Path,
    request_at: AgentRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(probe, "run_probe", lambda *args: binary.write_bytes(b"replaced"))
    with pytest.raises(probe.CompatibilityError, match="changed"):
        probe.verify(request_at, tmp_path, catalog())
    assert not list((tmp_path / "assistant" / "codex-compatibility").glob("*.json"))


def test_cache_hit_and_final_launch_recheck_binary(
    binary: Path,
    request_at: AgentRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(probe, "run_probe", lambda *args: None)
    verified = probe.verify(request_at, tmp_path, catalog())
    original = probe.check_current

    def replace_before_check(identity: tuple[str, str]) -> None:
        binary.write_bytes(b"replacement during cache load")
        original(identity)

    monkeypatch.setattr(probe, "check_current", replace_before_check)
    with pytest.raises(probe.CompatibilityError, match="changed"):
        probe.verify(request_at, tmp_path, catalog())
    with pytest.raises(probe.CompatibilityError, match="changed"):
        original(verified)


def test_corrupt_cache_is_reverified_and_publication_is_atomic(
    binary: Path,
    request_at: AgentRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []
    monkeypatch.setattr(probe, "run_probe", lambda *args: calls.append(True))
    probe.verify(request_at, tmp_path, catalog())
    result = next((tmp_path / "assistant" / "codex-compatibility").glob("*.json"))
    result.write_text("{partial", encoding="utf-8")
    original = oscompat.atomic_write

    def publish(path: Path, data: str, **kwargs: Any) -> None:
        assert path.read_text() == "{partial"
        original(path, data, **kwargs)

    monkeypatch.setattr(oscompat, "atomic_write", publish)
    probe.verify(request_at, tmp_path, catalog())
    assert calls == [True, True]
    assert json.loads(result.read_text()) == {"verified": result.stem}


def test_cache_write_failure_prevents_launch(
    binary: Path,
    request_at: AgentRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(probe, "run_probe", lambda *args: None)

    def fail(*args: Any, **kwargs: Any) -> None:
        raise OSError("cache unavailable")

    monkeypatch.setattr(oscompat, "atomic_write", fail)
    with pytest.raises(probe.CompatibilityError, match="cache unavailable"):
        probe.verify(request_at, tmp_path, catalog())
    assert not list((tmp_path / "assistant" / "codex-compatibility").glob("*.json"))


def test_concurrent_verification_shares_one_success(
    binary: Path,
    request_at: AgentRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def run(*args: Any) -> None:
        calls.append(True)
        entered.set()
        assert release.wait(5)

    monkeypatch.setattr(probe, "run_probe", run)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(probe.verify, request_at, tmp_path, catalog())
        assert entered.wait(5)
        second = pool.submit(probe.verify, request_at, tmp_path, catalog())
        release.set()
        assert first.result(timeout=10) == second.result(timeout=10)
    assert calls == [True]


@pytest.mark.parametrize(
    "mutation",
    [
        "unknown",
        "duplicate",
        "type",
        "nested",
        "nested_type",
        "nested_duplicate",
        "missing",
        "malformed",
    ],
)
def test_tool_surface_rejects_unknown_shapes(mutation: str) -> None:
    data = tools()
    probe.validate_tools(data)
    if mutation == "unknown":
        data[0]["name"] = "exec_command"
    elif mutation == "duplicate":
        data[0] = data[1]
    elif mutation == "type":
        data[0]["type"] = "custom"
    elif mutation == "nested":
        data[3]["tools"][0]["name"] = "shell"
    elif mutation == "nested_type":
        data[3]["tools"][0]["type"] = "custom"
    elif mutation == "nested_duplicate":
        data[3]["tools"] *= 2
    elif mutation == "missing":
        data.pop()
    else:
        data[3]["tools"] = None
    with pytest.raises(probe.CompatibilityError):
        probe.validate_tools(data)


def test_probe_environment_never_inherits_credentials(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key in (
        "OPENAI_API_KEY",
        "CODEX_HOME",
        "HTTP_PROXY",
        "PYTHONPATH",
        "OTEL_EXPORTER_OTLP_ENDPOINT",
    ):
        monkeypatch.setenv(key, "operator-secret")
    env = probe.probe_environment(tmp_path)
    assert "operator-secret" not in str(env)
    assert "OPENAI_API_KEY" not in env
    assert Path(env["CODEX_HOME"]).is_relative_to(tmp_path)
    assert not (Path(env["CODEX_HOME"]) / "auth.json").exists()


def test_bounded_command_success_and_output_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = probe.probe_environment(tmp_path)
    assert probe.command([sys.executable, "-c", "print('ok')"], tmp_path, env).strip() == "ok"
    monkeypatch.setattr(probe, "MAX_OUTPUT", 1024)
    with pytest.raises(probe.CompatibilityError, match="output exceeded"):
        probe.command([sys.executable, "-c", "print('x' * 2048)"], tmp_path, env)


def test_timeout_stops_descendants(tmp_path: Path) -> None:
    marker = tmp_path / "escaped"
    child = f"import time; from pathlib import Path; time.sleep(3); Path({str(marker)!r}).touch()"
    parent = (
        f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {child!r}]); "
        "time.sleep(30)"
    )
    with procrun.budget(1), pytest.raises(probe.CompatibilityError, match="timed out"):
        probe.command([sys.executable, "-c", parent], tmp_path, probe.probe_environment(tmp_path))
    # Waiting beyond the child's intended write catches orphaned descendants.
    threading.Event().wait(3.2)
    assert not marker.exists()


@pytest.fixture
def server(tmp_path: Path) -> Iterator[probe.FakeModel]:
    model = probe.FakeModel(tmp_path)
    worker = threading.Thread(target=model.serve_forever, daemon=True)
    worker.start()
    try:
        yield model
    finally:
        model.shutdown()
        model.server_close()
        worker.join(timeout=5)


@pytest.mark.parametrize("failure", ["unknown_tool", "oversized", "invalid_json", "wrong_path"])
def test_fake_server_rejects_invalid_requests(server: probe.FakeModel, failure: str) -> None:
    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
    payload = {"tools": tools(), "input": []}
    if failure == "unknown_tool":
        payload["tools"][0]["name"] = "exec_command"
    body = "{" if failure == "invalid_json" else json.dumps(payload)
    headers = {"Content-Length": "2000001"} if failure == "oversized" else {}
    path = "/wrong" if failure == "wrong_path" else "/v1/responses"
    try:
        connection.request("POST", path, body=body, headers=headers)
        with pytest.raises(http.client.RemoteDisconnected):
            connection.getresponse()
    finally:
        connection.close()
    assert server.failure
    assert not server.requests
