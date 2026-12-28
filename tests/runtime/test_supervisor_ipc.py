"""Tests for supervisor/worker IPC framing, calls, and process lifecycle."""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import logging
import os
import shutil
import subprocess
import sys
import textwrap
import threading
import time
import wave
from pathlib import Path

import pytest

from runtime.supervisor import ipc as supervisor_ipc
from runtime.supervisor.ipc import OpenWandSupervisor, WorkerClient, WorkerError, WorkerSpec, default_specs

pytestmark = pytest.mark.workflow


def _worker(module: str, role: str, name: str | None = None, env: dict[str, str] | None = None) -> WorkerClient:
    merged_env = {
        "OPENWAND_BRAIN_FAKE_LLM": "1",
        "CHAT_EXECUTION_MODE": "openwand",
        "CHAT_CONVERSATION_OWNER": "openwand",
        "PRIVACY_MODE": "builtin",
        **(env or {}),
    }
    return WorkerClient(WorkerSpec(name or role, module, role, env=merged_env))


@pytest.fixture
def configured_worker_env(tmp_path):
    """Run configured-user workflows without a developer profile or first-run UI."""
    # The wizard reads the settings file directly; a process environment flag
    # alone does not suppress it on a clean CI checkout.
    settings_path = tmp_path / "worker-settings.env"
    settings_path.write_text("OPENWAND_ONBOARDING_COMPLETE=True\n", encoding="utf-8")
    return {"OPENWAND_SETTINGS_ENV_PATH": str(settings_path)}


def _is_macos_offscreen_qt() -> bool:
    """Return whether this test is using macOS' headless Qt backend."""
    return sys.platform == "darwin" and os.environ.get("QT_QPA_PLATFORM", "offscreen") == "offscreen"


def test_begin_shutdown_blocks_every_future_worker_spawn(monkeypatch):
    """A quit barrier must make late startup/UI calls fail instead of respawning."""
    worker = WorkerClient(WorkerSpec("ui", "runtime.workers.ui_host", "ui"))
    spawned = []
    monkeypatch.setattr(worker, "_spawn", lambda: spawned.append(True))

    worker.begin_shutdown()

    with pytest.raises(WorkerError, match="ui is shutting down"):
        worker.start()
    with pytest.raises(WorkerError, match="ui is shutting down"):
        worker.restart()
    assert spawned == []


def _app_supervisor(tmp_path) -> OpenWandSupervisor:
    """Create the same worker process set the app supervisor starts."""
    specs = default_specs()
    for name, spec in specs.items():
        spec.env = {
            **spec.env,
            "OPENWAND_BRAIN_FAKE_LLM": "1",
            "CHAT_EXECUTION_MODE": "openwand",
            "CHAT_CONVERSATION_OWNER": "openwand",
            "PRIVACY_MODE": "builtin",
            "OPENWAND_RUN_LOG_DIR": str(tmp_path),
        }
        if name == "ui":
            spec.env["QT_QPA_PLATFORM"] = "offscreen"
            spec.env["OPENWAND_UI_FREEZE_THRESHOLD_SECONDS"] = "2.5"
            spec.env["OPENWAND_UI_FREEZE_WATCHDOG_INTERVAL_SECONDS"] = "0.25"
    return OpenWandSupervisor(specs)


def test_managed_process_snapshot_excludes_detached_installers(monkeypatch):
    """Only OpenWand-owned helpers join the final process-tree cleanup."""

    class FakeProcess:
        def __init__(self, pid, command, children=()):
            self.pid = pid
            self._command = command
            self._children = list(children)

        def cmdline(self):
            return list(self._command)

        def children(self, recursive=False):
            assert recursive is False
            return list(self._children)

    addon = FakeProcess(13, ["OpenWand.exe", "-m", "core.addon_host"])
    helper = FakeProcess(12, ["OpenWand.exe", "-m", "runtime.workers.hotkey_helper"], [addon])
    installer_probe = FakeProcess(15, ["OpenWand.exe", "-m", "runtime.workers.optional_deps_probe"])
    installer = FakeProcess(
        14,
        ["OpenWand.exe", "-m", "runtime.workers.optional_speech_installer"],
        [installer_probe],
    )
    interpreter = FakeProcess(
        16,
        ["python.exe", "-m", "runtime.workers.native_host"],
        [helper, installer],
    )
    root = FakeProcess(11, [".venv/python.exe", "-m", "runtime.workers.native_host"], [interpreter])
    monkeypatch.setattr(supervisor_ipc.psutil, "Process", lambda pid: {11: root}[pid])

    snapshot = supervisor_ipc._snapshot_managed_processes([11])

    assert [process.pid for process in snapshot] == [11, 16, 12, 13]


def test_full_worker_tree_exits_when_supervisor_process_dies(tmp_path: Path) -> None:
    """A hard supervisor crash must leave none of its real worker tree behind."""
    repo_root = Path(__file__).resolve().parents[2]
    supervisor_script = """
import json
import os
import time
import psutil

from runtime.supervisor.ipc import OpenWandSupervisor, default_specs

shared_env = {
    "OPENWAND_DATA_ROOT": os.environ["OPENWAND_TEST_DATA_ROOT"],
    "OPENWAND_RUN_LOG_DIR": os.environ["OPENWAND_TEST_LOG_ROOT"],
    "QT_QPA_PLATFORM": "offscreen",
    "OPENWAND_BRAIN_FAKE_LLM": "1",
    "CHAT_EXECUTION_MODE": "openwand",
    "CHAT_CONVERSATION_OWNER": "openwand",
    "PRIVACY_MODE": "builtin",
    "TTS_PROVIDER": "none",
    "OPENWAND_ONBOARDING_COMPLETE": "True",
}
specs = default_specs()
for spec in specs.values():
    spec.env = {**spec.env, **shared_env}
supervisor = OpenWandSupervisor(specs)
results = supervisor.start_all()
process = psutil.Process(os.getpid())
owned_pids = [child.pid for child in process.children(recursive=True)]
print(
    "OPENWAND_CRASH_TREE=" + json.dumps(
        {
            "owned_pids": owned_pids,
            "roles": sorted(results),
            "worker_pids": sorted(result["pid"] for result in results.values()),
        }
    ),
    flush=True,
)
time.sleep(1.0)
os._exit(23)
"""
    env = os.environ.copy()
    env["OPENWAND_TEST_DATA_ROOT"] = str(tmp_path / "data")
    env["OPENWAND_TEST_LOG_ROOT"] = str(tmp_path / "logs")

    started = time.monotonic()
    crashed = subprocess.run(
        [sys.executable, "-c", supervisor_script],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )

    assert crashed.returncode == 23
    payload_line = next(
        line for line in crashed.stdout.splitlines() if line.startswith("OPENWAND_CRASH_TREE=")
    )
    payload = json.loads(payload_line.removeprefix("OPENWAND_CRASH_TREE="))
    tracked_pids = set(payload["owned_pids"]) | set(payload["worker_pids"])
    assert payload["roles"] == ["audio", "brain", "native", "ui"]
    assert len(payload["worker_pids"]) == 4
    assert tracked_pids
    deadline = time.monotonic() + 10
    survivors = tracked_pids
    while survivors and time.monotonic() < deadline:
        survivors = {pid for pid in survivors if supervisor_ipc.psutil.pid_exists(pid)}
        if survivors:
            time.sleep(0.1)
    assert survivors == set()
    assert time.monotonic() - started < 45


def test_force_stop_managed_processes_terminates_then_kills_survivors(monkeypatch):
    """The final cleanup is platform-neutral and escalates only survivors."""

    class FakeProcess:
        def __init__(self, pid, *, stubborn=False):
            self.pid = pid
            self.running = True
            self.stubborn = stubborn
            self.terminated = False
            self.killed = False

        def is_running(self):
            return self.running

        def terminate(self):
            self.terminated = True
            if not self.stubborn:
                self.running = False

        def kill(self):
            self.killed = True
            self.running = False

    normal = FakeProcess(21)
    stubborn = FakeProcess(22, stubborn=True)

    def wait_procs(processes, timeout):
        assert timeout in {2.0, 5.0}
        gone = [process for process in processes if not process.running]
        alive = [process for process in processes if process.running]
        return gone, alive

    monkeypatch.setattr(supervisor_ipc.psutil, "wait_procs", wait_procs)

    survivors = supervisor_ipc._force_stop_managed_processes([normal, stubborn])

    assert survivors == []
    assert normal.terminated is True
    assert normal.killed is False
    assert stubborn.terminated is True
    assert stubborn.killed is True


def test_supervisor_shutdown_continues_after_one_worker_raises(monkeypatch):
    """One broken worker cannot prevent cleanup of later workers."""
    calls = []

    class FakeWorker:
        def __init__(self, name, pid, *, fail=False, alive=True):
            self.name = name
            self.pid = pid
            self.fail = fail
            self._alive = alive

        def alive(self):
            return self._alive

        def shutdown(self):
            calls.append(self.name)
            if self.fail:
                raise RuntimeError("stuck worker")

    supervisor = object.__new__(OpenWandSupervisor)
    supervisor.workers = {
        "first": FakeWorker("first", 31, fail=True),
        "second": FakeWorker("second", 32),
    }
    snapshot = [object()]
    forced = []
    monkeypatch.setattr(supervisor_ipc, "_snapshot_managed_processes", lambda pids: snapshot)
    monkeypatch.setattr(
        supervisor_ipc,
        "_force_stop_managed_processes",
        lambda processes: forced.append(processes) or [],
    )

    supervisor.shutdown()

    assert calls == ["first", "second"]
    assert forced == [snapshot]


def test_supervisor_shutdown_never_snapshots_an_exited_worker_pid(monkeypatch):
    """An exited worker's reusable PID never enters native process discovery."""
    shutdowns = []

    class FakeWorker:
        def __init__(self, name, pid, *, alive):
            self.name = name
            self.pid = pid
            self._alive = alive

        def alive(self):
            return self._alive

        def shutdown(self):
            shutdowns.append(self.name)

    supervisor = object.__new__(OpenWandSupervisor)
    supervisor.workers = {
        "already-exited": FakeWorker("already-exited", 41, alive=False),
        "still-live": FakeWorker("still-live", 42, alive=True),
    }
    snapshotted = []
    monkeypatch.setattr(
        supervisor_ipc,
        "_snapshot_managed_processes",
        lambda pids: snapshotted.extend(pids) or [],
    )
    monkeypatch.setattr(
        supervisor_ipc,
        "_force_stop_managed_processes",
        lambda _items: [],
    )

    supervisor.shutdown()

    assert snapshotted == [42]
    assert shutdowns == ["already-exited", "still-live"]


def test_supervisor_shutdown_can_skip_managed_process_audit(monkeypatch):
    """An isolated test can stop real workers without OS-wide process discovery."""
    shutdowns = []

    class FakeWorker:
        pid = 42

        def alive(self):
            return True

        def shutdown(self):
            shutdowns.append("worker")

    supervisor = object.__new__(OpenWandSupervisor)
    supervisor.workers = {"worker": FakeWorker()}
    monkeypatch.setattr(
        supervisor_ipc,
        "_snapshot_managed_processes",
        lambda _pids: pytest.fail("process audit must be skipped"),
    )
    monkeypatch.setattr(
        supervisor_ipc,
        "_force_stop_managed_processes",
        lambda _items: pytest.fail("forced audit cleanup must be skipped"),
    )

    supervisor.shutdown(audit_managed_processes=False)

    assert shutdowns == ["worker"]


def test_supervisor_startup_failure_matrix_cleans_every_partial_worker(monkeypatch):
    """All startup fault classes roll back the complete worker process set."""
    failures = (
        FileNotFoundError("required worker executable is missing"),
        ModuleNotFoundError("required worker dependency is missing"),
        WorkerError("inter-process startup times out"),
        WorkerError("an old worker process remains"),
        WorkerError("a stale process lock remains"),
        PermissionError("required OS permission is absent"),
        WorkerError("worker crashes during initialization"),
    )
    monkeypatch.setattr(supervisor_ipc, "_snapshot_managed_processes", lambda _pids: [])
    monkeypatch.setattr(supervisor_ipc, "_force_stop_managed_processes", lambda _items: [])

    for failure in failures:
        shutdowns: list[str] = []

        class FakeWorker:
            pid = None

            def __init__(self, name, error=None):
                self.name = name
                self.error = error

            def alive(self):
                return False

            def call(self, method, params, *, timeout):
                assert method == f"{self.name}.ping"
                assert params == {"value": self.name}
                assert timeout > 0
                if self.error is not None:
                    raise self.error
                return {"pong": True}

            def shutdown(self, shutdowns=shutdowns):
                shutdowns.append(self.name)

        supervisor = object.__new__(OpenWandSupervisor)
        supervisor.workers = {
            "native": FakeWorker("native"),
            "ui": FakeWorker("ui", failure),
            "brain": FakeWorker("brain"),
            "audio": FakeWorker("audio"),
        }
        with pytest.raises(type(failure), match=str(failure)):
            supervisor.start_all()
        assert shutdowns == ["native", "ui", "brain", "audio"]


@pytest.mark.skipif(importlib.util.find_spec("PySide6") is None, reason="PySide6 not installed")
def test_openwand_supervisor_starts_real_app_worker_process_set(tmp_path, runtime_state_guard):
    """The app architecture starts UI/native/brain/audio as separate workers."""
    supervisor = _app_supervisor(tmp_path)
    for name, worker in supervisor.workers.items():
        runtime_state_guard.watch_worker(name, worker)
    managed_processes = []
    try:
        results = supervisor.start_all()

        assert set(results) == {"native", "ui", "brain", "audio"}
        pids = {result["pid"] for result in results.values()}
        managed_processes = [supervisor_ipc.psutil.Process(pid) for pid in pids]
        assert len(pids) == len(results)
        for name, result in results.items():
            assert result["pong"] is True
            assert result["role"] == name
            assert result["boundary"]["ok"] is True
            assert result["boundary"]["forbidden_loaded"] == []

        assert supervisor.call("ui", "ui.ping", timeout=10)["pong"] is True
        if not _is_macos_offscreen_qt():
            # The real macOS app uses the Cocoa backend. The headless offscreen
            # backend can exit when top-level UI surfaces are opened, which is a
            # test harness limitation rather than the app architecture contract
            # this smoke test is meant to cover.
            supervisor.call("ui", "ui.chat.message_actions", {"actions": []}, timeout=10)
            assert supervisor.call("ui", "ui.show_chat", {"new": True}, timeout=30) == {
                "shown": True,
                "reused": False,
            }
            assert supervisor.call("ui", "ui.show_settings", timeout=10) == {"queued": True}
        assert supervisor.call("ui", "ui.ping", timeout=10)["pong"] is True

        events = []
        reply = supervisor.workers["brain"].call_with_events(
            "brain.query",
            {
                "intent_prompt": "architecture smoke prompt",
                "ambient_text": "architecture smoke context",
                "memory_enabled": False,
            },
            timeout=30,
            on_event=lambda event, data, req_id: events.append((event, data, req_id)),
        )
        assert "[fake-llm]" in reply["text"]
        assert "architecture smoke prompt" in reply["text"]
        assert any(event == "reply.chunk" for event, _data, _req_id in events)

        assert not list(tmp_path.glob("ui_freeze_*.log"))
    finally:
        supervisor.shutdown()
    assert all(not process.is_running() for process in managed_processes)


def test_native_worker_ping_and_boundary_status():
    worker = _worker("runtime.workers.native_host", "native")
    try:
        result = worker.call("ping", {"value": "hello"}, timeout=10)
        assert result["pong"] is True
        assert result["value"] == "hello"
        assert result["boundary"]["ok"] is True
        assert result["boundary"]["forbidden_loaded"] == []
    finally:
        worker.shutdown()


def test_audio_worker_ping_does_not_import_audio_stack():
    worker = _worker("runtime.workers.audio_host", "audio")
    try:
        result = worker.call("audio.ping", timeout=10)
        assert result["role"] == "audio"
        assert result["boundary"]["ok"] is True
        assert result["boundary"]["forbidden_loaded"] == []
    finally:
        worker.shutdown()


def test_audio_worker_synthesizes_playable_wav_over_ipc(tmp_path):
    """A real audio worker returns a playable offline WAV through IPC."""
    worker = _worker(
        "runtime.workers.audio_host",
        "audio",
        env={"OPENWAND_RUN_LOG_DIR": str(tmp_path)},
    )
    try:
        result = worker.call(
            "audio.tts.synthesize",
            {"text": "Audio worker IPC contract"},
            timeout=30,
        )

        audio_path = Path(result["path"])
        assert audio_path.is_relative_to(tmp_path / "audio")
        assert result == {
            "path": str(audio_path),
            "sample_rate": 22_050,
            "bytes": 2048,
            "provider": "fake",
        }
        with wave.open(str(audio_path), "rb") as wav_file:
            assert wav_file.getnchannels() == 1
            assert wav_file.getsampwidth() == 2
            assert wav_file.getframerate() == 22_050
            assert wav_file.getnframes() == 1024
    finally:
        worker.shutdown()


def test_brain_worker_exposes_boundary_status_without_ui_or_native_imports():
    worker = _worker("runtime.workers.brain_host", "brain")
    try:
        result = worker.call("brain.ping", timeout=20)
        assert result["role"] == "brain"
        assert result["boundary"]["ok"] is True
        assert result["boundary"]["forbidden_loaded"] == []
    finally:
        worker.shutdown()


def test_slow_addon_bootstrap_returns_early_then_pushes_real_ipc_snapshot(tmp_path):
    """A slow addon cannot hold startup hostage and appears through the live event later."""
    addon_dir = tmp_path / "addons" / "slow-menu"
    addon_dir.mkdir(parents=True)
    (addon_dir / "addon.toml").write_text(
        textwrap.dedent(
            """
            [addon]
            id = "slow-menu"
            name = "Slow menu"
            entry = "__init__.py"

            [permissions]
            ui = ["tray"]
            """
        ).strip(),
        encoding="utf-8",
    )
    (addon_dir / "__init__.py").write_text(
        textwrap.dedent(
            """
            import time

            time.sleep(2.0)

            def _run():
                return None

            def get_tray_actions():
                return [{"label": "Slow action", "callback": _run}]
            """
        ).strip(),
        encoding="utf-8",
    )
    (tmp_path / "addons.json").write_text(
        json.dumps(
            {
                "addons": {
                    "slow-menu": {
                        "enabled": True,
                        "approved_access_ids": ["full_code", "ui:tray"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    worker = _worker(
        "runtime.workers.brain_host",
        "brain",
        env={
            "OPENWAND_ADDONS_DIR": str(tmp_path / "addons"),
            "OPENWAND_ADDON_STORE": str(tmp_path / "addons.json"),
        },
    )
    changed = threading.Event()
    snapshots = []

    def on_changed(data, _req_id):
        snapshots.append(data)
        if any(
            addon.get("id") == "slow-menu" and "Slow action" in (addon.get("tray_actions") or [])
            for addon in data.get("addons") or []
        ):
            changed.set()

    worker.on_event("addons.changed", on_changed)
    try:
        worker.call("brain.ping", timeout=10)
        started = time.monotonic()
        early = worker.call(
            "brain.addons.ready",
            {"timeout_seconds": 0.05},
            timeout=10,
        )
        elapsed = time.monotonic() - started

        assert elapsed < 0.5
        assert early["ready"] is False
        assert early["addons"] == []
        assert changed.wait(10), snapshots
        assert any(snapshot.get("reason") == "loaded" for snapshot in snapshots)
    finally:
        worker.shutdown()


def test_brain_worker_query_accepts_allowed_tools_over_ipc():
    """A real brain worker accepts tool-policy fields over streamed IPC."""
    worker = _worker("runtime.workers.brain_host", "brain")
    events = []
    try:
        reply = worker.call_with_events(
            "brain.query",
            {
                "intent_prompt": "Summarize the test contract.",
                "memory_enabled": False,
                "use_tools": True,
                "allowed_tools": ["get_context.documents", "git_status"],
            },
            timeout=30,
            on_event=lambda event, data, req_id: events.append((event, data, req_id)),
        )

        assert reply["text"].startswith("[fake-llm]")
        assert "Summarize the test contract." in reply["text"]
        assert any(event == "reply.chunk" for event, _data, _req_id in events)
        done = [data for event, data, _req_id in events if event == "reply.done"]
        assert done == [{"text": reply["text"]}]
    finally:
        worker.shutdown()


def test_real_addon_tools_flow_from_addon_host_through_brain_policy(tmp_path):
    """Real addon discovery and MCP group policy produce the query allow-list."""
    from runtime.supervisor.flows import FlowController, PendingInvocation

    addon_dir = tmp_path / "addons" / "contract-tools"
    addon_dir.mkdir(parents=True)
    (addon_dir / "addon.toml").write_text(
        textwrap.dedent(
            """
            [addon]
            id = "contract-tools"
            name = "Contract tools"
            entry = "__init__.py"

            [permissions]
            tools = true
            """
        ).strip(),
        encoding="utf-8",
    )
    (addon_dir / "__init__.py").write_text(
        textwrap.dedent(
            """
            def get_tools():
                return [
                    {
                        "name": "mcp_contractserver_echo",
                        "description": "[MCP:contractserver] Echo back text.",
                        "input_schema": {"type": "object", "properties": {}},
                        "executor": lambda inputs: str(inputs.get("text", "")),
                    },
                    {
                        "name": "mcp_contractserver_add",
                        "description": "[MCP:contractserver] Add numbers.",
                        "input_schema": {"type": "object", "properties": {}},
                        "executor": lambda inputs: str(inputs),
                    },
                    {
                        "name": "mcp_contractserver_add",
                        "description": "[MCP:contractserver] Duplicate must be removed.",
                        "input_schema": {"type": "object", "properties": {}},
                        "executor": lambda inputs: str(inputs),
                    },
                ]
            """
        ).strip(),
        encoding="utf-8",
    )
    (tmp_path / "addons.json").write_text(
        json.dumps(
            {
                "addons": {
                    "contract-tools": {
                        "enabled": True,
                        "approved_access_ids": ["full_code", "tools"],
                    },
                    "mcp-bridge": {"enabled": False},
                    "ui-lab": {"enabled": False},
                }
            }
        ),
        encoding="utf-8",
    )

    worker = _worker(
        "runtime.workers.brain_host",
        "brain",
        env={
            "OPENWAND_ADDONS_DIR": str(tmp_path / "addons"),
            "OPENWAND_ADDON_STORE": str(tmp_path / "addons.json"),
            "OPENWAND_RUN_LOG_DIR": str(tmp_path / "logs"),
        },
    )
    flow = FlowController(
        native=worker,
        ui=worker,
        brain=worker,
        audio=worker,
        run_async=False,
    )
    try:
        discovered = worker.call("brain.addons.tools", timeout=20)
        assert discovered == {
            "tools": [
                {
                    "name": "mcp_contractserver_echo",
                    "description": "[MCP:contractserver] Echo back text.",
                },
                {
                    "name": "mcp_contractserver_add",
                    "description": "[MCP:contractserver] Add numbers.",
                },
            ]
        }

        pending = PendingInvocation(
            caller={
                "context_ambient": False,
                "context_documents_mode": "off",
                "context_browser_mode": "off",
                "context_github_mode": "off",
                "context_memory_mode": "off",
                "context_screenshot": "off",
                "file_access": "off",
                "tools": {
                    "mcp_server.contractserver": "off",
                    "mcp_contractserver_add": "on",
                },
            }
        )
        params = flow._brain_query_params("Use the permitted addon tool.", pending)

        assert params["use_tools"] is True
        assert params["allowed_tools"] == ["web_search", "retrieve_website", "mcp_contractserver_add"]
        assert params["pinned_tools"] == ["web_search", "retrieve_website", "mcp_contractserver_add"]
    finally:
        worker.shutdown()


@pytest.mark.skipif(importlib.util.find_spec("PySide6") is None, reason="PySide6 not installed")
@pytest.mark.usefixtures("isolated_default_profile")
def test_settings_persist_and_reload_across_real_workers(tmp_path, monkeypatch):
    """Settings persistence changes observable config in every long-lived worker."""
    import config
    from runtime.supervisor.flows import FlowController
    from ui.settings_panel import env as settings_env

    repo = Path(__file__).resolve().parents[2]
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "LLM_PROVIDER=groq",
                "LLM_MODEL=initial-model",
                "TTS_PROVIDER=none",
                # This persistence test exercises real workers, not model
                # downloads. Keep STT disabled so config reload cannot start
                # an unrelated network-backed Whisper warmup.
                "STT_PROVIDER=none",
                "STT_MODEL=tiny",
                "STT_DEVICE=cpu",
                "STT_COMPUTE_TYPE=int8",
                "HOTKEY_VOICE=f9",
                "CALLER_COUNT=1",
            ]
        ),
        encoding="utf-8",
    )
    original_env_file = config._ENV_FILE
    original_loaded_keys = set(config._LOADED_DOTENV_KEYS)
    original_settings_env = settings_env.ENV_PATH
    shared_env = {
        "OPENWAND_REPO_ROOT": str(tmp_path),
        "OPENWAND_ADDONS_DIR": str(tmp_path / "addons"),
        "OPENWAND_ADDON_STORE": str(tmp_path / "addons.json"),
        "OPENWAND_RUN_LOG_DIR": str(tmp_path / "logs"),
        "PYTHONPATH": os.pathsep.join([str(repo), str(repo / "runtime" / "brain")]),
    }
    native = _worker("runtime.workers.native_host", "native", env=shared_env)
    ui = _worker(
        "runtime.workers.ui_host",
        "ui",
        env={**shared_env, "QT_QPA_PLATFORM": "offscreen"},
    )
    brain = _worker("runtime.workers.brain_host", "brain", env=shared_env)
    audio = _worker("runtime.workers.audio_host", "audio", env=shared_env)

    class RealWorkerProbe:
        def __init__(self, worker):
            self.worker = worker
            self.calls = []

        def call(self, method, params=None, **kwargs):
            result = self.worker.call(method, params, **kwargs)
            self.calls.append((method, result))
            return result

        def call_with_events(self, *args, **kwargs):
            return self.worker.call_with_events(*args, **kwargs)

        def on_event(self, *args, **kwargs):
            return self.worker.on_event(*args, **kwargs)

    native_probe = RealWorkerProbe(native)
    brain_probe = RealWorkerProbe(brain)
    audio_probe = RealWorkerProbe(audio)
    flow = FlowController(
        native=native_probe,
        ui=ui,
        brain=brain_probe,
        audio=audio_probe,
        run_async=False,
    )
    try:
        monkeypatch.setattr(config, "_ENV_FILE", env_file)
        monkeypatch.setattr(config, "_LOADED_DOTENV_KEYS", set())
        monkeypatch.setattr(settings_env, "ENV_PATH", env_file)
        config.reload()

        before_brain = brain.call("brain.config.reload", timeout=20)
        before_audio = audio.call("audio.config.reload", timeout=20)
        before_native = native.call("native.config.reload", timeout=20)
        assert before_brain["llm_model"] == "initial-model"
        assert before_audio["tts_provider"] == "none"
        assert before_native["hotkey_voice"] == "f9"

        settings_env.write_settings_env(
            {
                "LLM_PROVIDER": "openai",
                "LLM_MODEL": "reloaded-model",
                "TTS_PROVIDER": "none",
                "HOTKEY_VOICE": "f10",
                "CALLER_COUNT": "2",
            }
        )
        persisted = settings_env.read_settings_env()
        assert persisted["LLM_MODEL"] == "reloaded-model"
        assert persisted["HOTKEY_VOICE"] == "f10"

        assert ui.call("ui.reload_config", timeout=20) == {"ok": True}
        flow.reload_settings(["LLM_PROVIDER", "LLM_MODEL", "TTS_PROVIDER", "HOTKEY_VOICE"])

        brain_reload = next(result for method, result in brain_probe.calls if method == "brain.config.reload")
        audio_reload = next(result for method, result in audio_probe.calls if method == "audio.config.reload")
        native_reload = next(result for method, result in native_probe.calls if method == "native.hotkeys.reload")
        assert brain_reload["llm_provider"] == "openai"
        assert brain_reload["llm_model"] == "reloaded-model"
        assert audio_reload["tts_provider"] == "none"
        assert native_reload["config"]["hotkey_voice"] == "f10"
        assert native_reload["config"]["caller_count"] == 2
    finally:
        try:
            native.call("native.hotkeys.stop", timeout=10)
        except Exception:
            pass
        for worker in (native, ui, brain, audio):
            worker.shutdown()
        config._ENV_FILE = original_env_file
        config._LOADED_DOTENV_KEYS = original_loaded_keys
        settings_env.ENV_PATH = original_settings_env
        config.reload()


def test_brain_worker_query_accepts_screenshot_base64_over_ipc(tmp_path):
    """A real brain worker accepts an image payload without OS screen capture."""
    image_path = tmp_path / "one-pixel.png"
    image_path.write_bytes(
        base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAFgAI/"
            "lW8g6QAAAABJRU5ErkJggg=="
        )
    )
    worker = _worker("runtime.workers.brain_host", "brain")
    events = []
    try:
        reply = worker.call_with_events(
            "brain.query",
            {
                "intent_prompt": "Describe the supplied image.",
                "memory_enabled": False,
                "screenshot_b64": base64.b64encode(image_path.read_bytes()).decode("ascii"),
            },
            timeout=30,
            on_event=lambda event, data, req_id: events.append((event, data, req_id)),
        )

        assert reply["text"].startswith("[fake-llm]")
        assert "Describe the supplied image." in reply["text"]
        assert any(event == "reply.chunk" for event, _data, _req_id in events)
        done = [data for event, data, _req_id in events if event == "reply.done"]
        assert done == [{"text": reply["text"]}]
    finally:
        worker.shutdown()


def test_brain_worker_chat_streams_history_over_ipc():
    """A real brain worker normalizes chat history and streams its reply."""
    worker = _worker("runtime.workers.brain_host", "brain")
    events = []
    try:
        reply = worker.call_with_events(
            "brain.chat",
            {
                "messages": [
                    {"role": "user", "content": "Earlier question"},
                    {"role": "assistant", "content": "Earlier answer"},
                    {"role": "user", "content": "Final IPC chat prompt"},
                ],
                "memory_enabled": False,
                "use_tools": True,
                "allowed_tools": ["git_status"],
            },
            timeout=30,
            on_event=lambda event, data, req_id: events.append((event, data, req_id)),
        )

        assert reply["text"].startswith("[fake-chat]")
        assert "Final IPC chat prompt" in reply["text"]
        assert "Earlier question" not in reply["text"]
        chunks = [data["text"] for event, data, _req_id in events if event == "reply.chunk"]
        assert "".join(chunks) == reply["text"]
        done = [data for event, data, _req_id in events if event == "reply.done"]
        assert done == [reply]
    finally:
        worker.shutdown()


def test_brain_worker_rewrite_returns_replacement_over_ipc():
    """A real brain worker returns rewrite text without exposing partial text."""
    worker = _worker("runtime.workers.brain_host", "brain")
    events = []
    try:
        reply = worker.call_with_events(
            "brain.rewrite",
            {
                "selected_text": "this sentence need fixing",
                "intent_prompt": "Fix the grammar",
                "rewrite_context": "A document editor is focused.",
            },
            timeout=30,
            on_event=lambda event, data, req_id: events.append((event, data, req_id)),
        )

        assert reply == {
            "text": "[fake-rewrite] Fix the grammar: this sentence need fixing",
            "visible_text": "",
        }
        assert not [event for event, _data, _req_id in events if event == "reply.chunk"]
        done = [data for event, data, _req_id in events if event == "reply.done"]
        assert done == [reply]
    finally:
        worker.shutdown()


def test_brain_worker_cancel_stops_active_stream_over_ipc():
    """A real cancel request interrupts a concurrent real worker stream."""
    worker = _worker("runtime.workers.brain_host", "brain")
    request_started = threading.Event()
    first_chunk = threading.Event()
    request_id = []
    events = []
    result = {}
    errors = []
    words = [str(index) for index in range(80)]

    def on_event(event, data, req_id):
        events.append((event, data, req_id))
        if event == "reply.chunk":
            first_chunk.set()

    def run_stream():
        try:
            result.update(
                worker.call_with_events(
                    "brain.echo",
                    {"text": " ".join(words), "delay": 0.02},
                    timeout=10,
                    on_started=lambda req_id: (request_id.append(req_id), request_started.set()),
                    on_event=on_event,
                )
            )
        except Exception as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    thread = threading.Thread(target=run_stream, name="test-brain-cancel")
    try:
        thread.start()
        assert request_started.wait(5), "stream request did not start"
        assert first_chunk.wait(5), "stream produced no chunk before cancellation"

        cancelled = worker.call("brain.cancel", {"target": request_id[0]}, timeout=5)
        thread.join(timeout=10)

        assert cancelled == {"cancelled": True}
        assert not thread.is_alive(), "cancelled stream did not finish"
        assert errors == []
        chunks = [data for event, data, _req_id in events if event == "reply.chunk"]
        assert 0 < len(chunks) < len(words)
        assert result["text"] != " ".join(words)
        assert [data for event, data, _req_id in events if event == "reply.done"] == [result]

        first_event_count = len(events)
        second_events = []
        second = worker.call_with_events(
            "brain.echo",
            {"text": "new conversation remains isolated", "delay": 0.001},
            timeout=10,
            on_event=lambda event, data, req_id: second_events.append((event, data, req_id)),
        )
        assert second == {"text": "new conversation remains isolated"}
        assert "".join(
            data["text"] for event, data, _req_id in second_events if event == "reply.chunk"
        ) == second["text"]
        time.sleep(0.05)
        assert len(events) == first_event_count
    finally:
        worker.shutdown()
        thread.join(timeout=2)


def test_immediate_cancel_catches_stream_while_worker_is_still_queueing_it():
    """Cancel from the start callback must not miss the write-to-dispatch race."""
    worker = _worker("runtime.workers.brain_host", "brain")
    cancel_results = []
    events = []
    text = " ".join(str(index) for index in range(100))

    try:
        result = worker.call_with_events(
            "brain.echo",
            {"text": text, "delay": 0.01},
            timeout=10,
            on_started=lambda request_id: cancel_results.append(
                worker.call("brain.cancel", {"target": request_id}, timeout=5)
            ),
            on_event=lambda event, data, req_id: events.append((event, data, req_id)),
        )

        assert cancel_results == [{"cancelled": True}]
        assert result["text"] != text
        assert [data for event, data, _req_id in events if event == "reply.done"] == [result]
    finally:
        worker.shutdown()


@pytest.mark.skipif(importlib.util.find_spec("PySide6") is None, reason="PySide6 not installed")
def test_real_bubble_stop_click_cancels_real_brain_query_over_ipc(tmp_path, monkeypatch):
    """A real bubble click cancels the live query running in the real brain process."""
    import config
    from runtime.supervisor.flows import FlowController, PendingInvocation

    monkeypatch.setattr(config, "CHAT_EXECUTION_MODE", "openwand")
    monkeypatch.setattr(config, "CHAT_CONVERSATION_OWNER", "openwand")

    class BoundaryWorker:
        def __init__(self):
            self.events = {}

        def call(self, _method, _params=None, *, timeout=30.0, wait=True):
            return {}

        def on_event(self, event, handler):
            self.events.setdefault(event, []).append(handler)

    test_data_root = tmp_path / "data"
    shared_env = {
        "OPENWAND_DATA_ROOT": str(test_data_root),
        "OPENWAND_RUN_LOG_DIR": str(tmp_path / "logs"),
        "OPENWAND_BRAIN_FAKE_LLM_DELAY": "0.02",
    }
    ui = _worker(
        "runtime.workers.ui_host",
        "ui",
        env={
            **shared_env,
            "QT_QPA_PLATFORM": "offscreen",
            "OPENWAND_UI_DEBUG_METHODS": "1",
        },
    )
    brain = _worker("runtime.workers.brain_host", "brain", env=shared_env)
    original_brain_call = brain.call
    cancel_results = []

    def recording_brain_call(method, params=None, **kwargs):
        result = original_brain_call(method, params, **kwargs)
        if method == "brain.cancel":
            cancel_results.append((dict(params or {}), result))
        return result

    brain.call = recording_brain_call
    boundary = BoundaryWorker()
    flow = FlowController(native=boundary, ui=ui, brain=brain, audio=boundary, run_async=True)
    flow.start()
    stop_seen = threading.Event()
    ui.on_event("ui.bubble.stop", lambda _data, _req_id: stop_seen.set())
    prompt = " ".join(f"cancel-word-{index}" for index in range(120))
    pending = PendingInvocation(
        caller_idx=0,
        caller={"paste_back": False, "context_memory_mode": "off"},
        context={},
    )
    pending.context_ready.set()
    query_thread = threading.Thread(
        target=flow._query,
        args=(prompt, pending),
        name="real-bubble-cancel-query",
    )

    try:
        query_thread.start()
        deadline = time.time() + 10
        while time.time() < deadline:
            with flow._lock:
                if flow._active_reply_stream_id is not None:
                    break
            time.sleep(0.01)
        else:
            pytest.fail("real brain query never became cancellable")

        click = ui.call("ui.debug.bubble.stop.click", timeout=10)
        assert stop_seen.wait(5), f"real bubble click emitted no stop event; ui stderr={ui.stderr_tail()!r}"
        deadline = time.time() + 5
        while time.time() < deadline and not cancel_results:
            time.sleep(0.01)
        assert cancel_results, f"stop event never called brain.cancel; brain stderr={brain.stderr_tail()!r}"
        assert cancel_results[0][1] == {"cancelled": True}
        query_thread.join(timeout=10)

        assert click == {"clicked": True, "close_cancels": True, "visible_after": False}
        assert not query_thread.is_alive(), (
            f"real brain query did not stop; cancel={cancel_results!r}; "
            f"brain stderr={brain.stderr_tail()!r}"
        )
        assert len(flow._last_reply) < len(f"[fake-llm] {prompt}")
        with flow._lock:
            assert flow._active_reply_stream_id is None

        follow_up = brain.call_with_events(
            "brain.query",
            {"intent_prompt": "follow-up remains isolated", "memory_enabled": False},
            timeout=10,
            on_event=lambda _event, _data, _req_id: None,
        )
        assert follow_up["text"].strip() == "[fake-llm] follow-up remains isolated"
    finally:
        query_thread.join(timeout=1)
        ui.shutdown()
        brain.shutdown()
        shutil.rmtree(test_data_root, ignore_errors=True)


@pytest.mark.parametrize("configured", [False, True])
def test_intent_workflow_settings_prevent_delayed_onboarding(
    tmp_path, monkeypatch, configured_worker_env, configured,
):
    """Configured picker workflows must not schedule a focus-stealing setup wizard."""
    pytest.importorskip("PySide6")
    from PySide6.QtCore import QTimer

    from runtime.workers.ui_host import QtProtocolHost
    from ui.settings_panel import env as settings_env

    settings_path = (
        Path(configured_worker_env["OPENWAND_SETTINGS_ENV_PATH"])
        if configured else tmp_path / "missing.env"
    )
    monkeypatch.setattr(settings_env, "ENV_PATH", settings_path)
    host = QtProtocolHost.__new__(QtProtocolHost)
    host._onboarding = None
    scheduled = []
    monkeypatch.setattr(QTimer, "singleShot", lambda delay, callback: scheduled.append((delay, callback)))

    host._show_onboarding_if_needed()

    # Capture the timer instead of depending on offscreen window activation:
    # the clean-checkout control schedules setup, while our workflows cannot.
    assert [delay for delay, _callback in scheduled] == ([] if configured else [250])


@pytest.mark.skipif(importlib.util.find_spec("PySide6") is None, reason="PySide6 not installed")
def test_real_intent_ui_routes_keep_in_openwand_and_rewrite_paste_back(tmp_path, monkeypatch, configured_worker_env):
    """Typing in the real picker drives both production branches and only rewrite pastes."""
    import config
    from runtime.supervisor.flows import FlowController

    monkeypatch.setattr(config, "CHAT_EXECUTION_MODE", "openwand")
    monkeypatch.setattr(config, "CHAT_CONVERSATION_OWNER", "openwand")
    callers = [
        {
            "label": "Keep in OpenWand",
            "paste_back": False,
            "context_ambient": False,
            "context_documents_mode": "off",
            "context_browser_mode": "off",
            "context_memory_mode": "off",
            "context_screenshot": "off",
            "context_clipboard": False,
            "context_tools": False,
            "intents": [],
        },
        {
            "label": "Rewrite in app",
            "paste_back": True,
            "context_ambient": False,
            "context_documents_mode": "off",
            "context_browser_mode": "off",
            "context_memory_mode": "off",
            "context_screenshot": "off",
            "context_clipboard": False,
            "context_tools": False,
            "intents": [],
        },
    ]
    monkeypatch.setattr(config, "CALLER_ROWS", callers)

    class NativeBoundary:
        def __init__(self):
            self.events = {}
            self.calls = []

        def call(self, method, params=None, *, timeout=30.0, wait=True):
            payload = dict(params or {})
            self.calls.append((method, payload))
            if method == "native.context.snapshot":
                return {
                    "platform": sys.platform,
                    "selected_text": "original selected words",
                    "clipboard_text": "",
                    "focus_token": 812,
                    "active_app": {
                        "pid": 7001,
                        # This subprocess test has no real editor HWND. Keep the
                        # process target while exercising the unanchored popup
                        # fallback instead of asking Win32 to track a fake HWND.
                        "window_id": 0,
                        "name": "Acceptance Editor",
                    },
                }
            if method == "native.paste_text":
                return {"ok": True, "clipboard_ok": True, "clipboard_restored": True}
            return {}

        def on_event(self, event, handler):
            self.events.setdefault(event, []).append(handler)

        def calls_for(self, method):
            return [params for called_method, params in self.calls if called_method == method]

    repo = Path(__file__).resolve().parents[2]
    shared_env = {
        **configured_worker_env,
        "OPENWAND_DATA_ROOT": str(tmp_path / "data"),
        "OPENWAND_RUN_LOG_DIR": str(tmp_path / "logs"),
        "PYTHONPATH": os.pathsep.join([str(repo), str(repo / "runtime" / "brain")]),
    }
    ui = _worker(
        "runtime.workers.ui_host",
        "ui",
        env={
            **shared_env,
            "QT_QPA_PLATFORM": "offscreen",
            "OPENWAND_UI_DEBUG_METHODS": "1",
        },
    )
    brain = _worker("runtime.workers.brain_host", "brain", env=shared_env)
    native = NativeBoundary()
    flow = FlowController(native=native, ui=ui, brain=brain, audio=native, run_async=True)
    flow.start()

    def submit_when_visible(text: str) -> None:
        deadline = time.time() + 10
        result = {}
        while time.time() < deadline:
            result = ui.call("ui.debug.intent.submit", {"text": text}, timeout=10)
            if result.get("submitted"):
                assert result == {"submitted": True, "text": text}
                return
            time.sleep(0.02)
        pytest.fail(
            f"intent picker never accepted {text!r}; last response={result!r}; "
            f"ui stderr={ui.stderr_tail()!r}; brain stderr={brain.stderr_tail()!r}"
        )

    try:
        flow.begin_caller(0)
        submit_when_visible("Keep this answer")
        deadline = time.time() + 10
        while time.time() < deadline and "Keep this answer" not in flow._last_reply:
            time.sleep(0.02)
        assert "[fake-llm] Keep this answer" in flow._last_reply
        keep_bubble = ui.call("ui.debug.bubble.snapshot", timeout=10)
        assert "[fake-llm] Keep this answer" in keep_bubble["text"]
        assert native.calls_for("native.paste_text") == []

        flow.begin_caller(1)
        submit_when_visible("Rewrite selected text")
        deadline = time.time() + 10
        while time.time() < deadline:
            accepted = ui.call("ui.debug.rewrite.accept", timeout=10)
            if accepted.get("clicked"):
                assert accepted == {"clicked": True}
                break
            time.sleep(0.02)
        else:
            pytest.fail("rewrite proposal never became available to accept")
        deadline = time.time() + 10
        while time.time() < deadline and not native.calls_for("native.paste_text"):
            time.sleep(0.02)
        paste_calls = native.calls_for("native.paste_text")
        assert len(paste_calls) == 1
        assert paste_calls[0]["text"].startswith("[fake-rewrite] Rewrite selected text")
        assert paste_calls[0]["text"].endswith(": original selected words")
        assert {key: value for key, value in paste_calls[0].items() if key != "text"} == {
            "target_pid": 7001,
            "focus_token": 812,
            "restore_clipboard": True,
        }
    finally:
        ui.shutdown()
        brain.shutdown()


@pytest.mark.skipif(importlib.util.find_spec("PySide6") is None, reason="PySide6 not installed")
def test_real_intent_failure_preserves_message_without_invented_recommendations(tmp_path, monkeypatch, configured_worker_env):
    """An unstructured local failure stays visible without invented provider advice."""
    import config
    from runtime.supervisor.flows import FlowController

    monkeypatch.setattr(config, "APP_LANGUAGE", "en")
    monkeypatch.setattr(config, "CHAT_EXECUTION_MODE", "openwand")
    monkeypatch.setattr(config, "CHAT_CONVERSATION_OWNER", "openwand")
    monkeypatch.setattr(
        config,
        "CALLER_ROWS",
        [
            {
                "label": "Ask",
                "paste_back": False,
                "context_ambient": False,
                "context_documents_mode": "off",
                "context_browser_mode": "off",
                "context_memory_mode": "off",
                "context_screenshot": "off",
                "context_clipboard": False,
                "context_tools": False,
                "intents": [],
            }
        ],
    )

    class BoundaryWorker:
        def __init__(self, *, fail_query=False):
            self.events = {}
            self.fail_query = fail_query

        def call(self, method, _params=None, *, timeout=30.0, wait=True):
            if method == "native.context.snapshot":
                return {
                    "platform": sys.platform,
                    "selected_text": "",
                    "active_app": {"pid": 9001, "window_id": 9001, "name": "Editor"},
                }
            return {}

        def call_with_events(
            self,
            method,
            _params=None,
            *,
            timeout=30.0,
            on_event,
            on_started=None,
        ):
            assert self.fail_query and method == "brain.query"
            if on_started is not None:
                on_started(41)
            raise RuntimeError("429 rate limit from provider")

        def on_event(self, event, handler):
            self.events.setdefault(event, []).append(handler)

    repo = Path(__file__).resolve().parents[2]
    ui = _worker(
        "runtime.workers.ui_host",
        "ui",
        env={
            "OPENWAND_DATA_ROOT": str(tmp_path / "data"),
            "OPENWAND_RUN_LOG_DIR": str(tmp_path / "logs"),
            "PYTHONPATH": os.pathsep.join([str(repo), str(repo / "runtime" / "brain")]),
            "QT_QPA_PLATFORM": "offscreen",
            "OPENWAND_UI_DEBUG_METHODS": "1",
            "APP_LANGUAGE": "en",
            **configured_worker_env,
        },
    )
    native = BoundaryWorker()
    brain = BoundaryWorker(fail_query=True)
    flow = FlowController(native=native, ui=ui, brain=brain, audio=native, run_async=True)
    try:
        assert ui.call("ui.ping", timeout=30)["pong"] is True
        flow.start()
        flow.begin_caller(0)
        pending = flow._pending
        assert pending is not None
        assert pending.context_ready.wait(30), "caller context never became ready"
        deadline = time.monotonic() + 30
        submitted = {}
        while time.monotonic() < deadline:
            submitted = ui.call(
                "ui.debug.intent.submit",
                {"text": "Trigger route failure"},
                timeout=10,
            )
            if submitted.get("submitted"):
                break
            time.sleep(0.02)
        else:
            pytest.fail(
                f"intent picker never accepted the failure request: {submitted!r}; "
                f"pending={flow._pending is not None}; worker stderr:\n{ui.stderr_tail()}"
            )

        deadline = time.time() + 10
        bubble = {}
        while time.time() < deadline:
            bubble = ui.call("ui.debug.bubble.snapshot", timeout=10)
            if "429 rate limit from provider" in bubble.get("text", ""):
                break
            time.sleep(0.02)
        assert "429 rate limit from provider" in bubble["text"]
        assert "OpenWand reported an error" in bubble["text"]
        assert "Recommendation:" not in bubble["text"]
        assert "billing" not in bubble["text"]
        assert bubble["visible"] is True
    finally:
        ui.shutdown()


def test_stream_activity_renews_idle_timeout():
    """A healthy stream may run past its idle limit while events keep arriving."""
    worker = _worker("runtime.workers.brain_host", "brain")
    # Keep the stream longer than the idle window without making normal
    # subprocess scheduling on hosted runners part of the assertion.
    words = [str(index) for index in range(20)]
    events = []
    try:
        assert worker.call("brain.ping", timeout=5)["pong"] is True
        reply = worker.call_with_events(
            "brain.echo",
            {"text": " ".join(words), "delay": 0.05},
            timeout=0.5,
            # This test isolates idle renewal. The independent hard-cap behavior
            # has its own test below and must not race slow hosted scheduling.
            total_timeout=10.0,
            on_event=lambda event, data, req_id: events.append((event, data, req_id)),
        )

        assert reply == {"text": " ".join(words)}
        assert "".join(
            data["text"] for event, data, _req_id in events if event == "reply.chunk"
        ) == reply["text"]
    finally:
        worker.shutdown()


def test_stream_total_timeout_cancels_active_brain_request(monkeypatch):
    """Continuous events cannot bypass the hard cap, and the orphan is cancelled."""
    worker = _worker("runtime.workers.brain_host", "brain")
    original_call = worker.call
    cancel_requests = []

    def recording_call(method, params=None, **kwargs):
        if method == "brain.cancel":
            cancel_requests.append(dict(params or {}))
        return original_call(method, params, **kwargs)

    monkeypatch.setattr(worker, "call", recording_call)
    try:
        assert worker.call("brain.ping", timeout=5)["pong"] is True
        with pytest.raises(WorkerError, match=r"total timeout"):
            worker.call_with_events(
                "brain.echo",
                {"text": " ".join(str(index) for index in range(100)), "delay": 0.03},
                # Keep ordinary hosted-runner scheduling well inside the idle
                # window so this test isolates the independent hard deadline.
                timeout=0.5,
                total_timeout=0.75,
                on_event=lambda _event, _data, _req_id: None,
            )

        assert len(cancel_requests) == 1
        assert isinstance(cancel_requests[0]["target"], int)
        assert worker.call("brain.ping", timeout=5)["pong"] is True
    finally:
        worker.shutdown()


def _brain_that_asks(tmp_path) -> tuple[WorkerClient, dict]:
    """The real brain, and a request in which it asks before it creates a file."""
    root = tmp_path / "allowed"
    root.mkdir()
    settings = tmp_path / "file-settings.env"
    settings.write_text(f"TOOL_FILE_ROOTS={root}\n", encoding="utf-8")
    worker = _worker("runtime.workers.brain_host", "brain", env={
        "OPENWAND_DATA_ROOT": str(tmp_path / "data"), "OPENWAND_SETTINGS_ENV_PATH": str(settings),
        "TOOL_FILE_ROOTS": str(root),
    })
    return worker, {
        "name": "create_file",
        "inputs": {"path": str(root / "new.txt"), "content": "written"},
        "access_mode": "ask",
    }


def test_time_the_user_takes_to_decide_is_not_the_brains(tmp_path):
    """The brain stays reachable while a window is open, and the wait uses up none of its time limit."""
    brain, request = _brain_that_asks(tmp_path)
    reached = []

    def on_event(event, data, _req_id):
        if event == "live_file.approval.request":
            time.sleep(2.0)  # longer than both limits below
            reached.append(brain.call("brain.ping", timeout=5)["pong"])
            brain.call(
                "brain.live_file.approval.respond", {"approval_id": data["approval_id"], "approved": True}, timeout=5,
            )

    try:
        assert brain.call("brain.ping", timeout=15)["pong"] is True
        brain.call_with_events(
            "brain.debug.live_file.execute", request, timeout=1.0, total_timeout=1.5, on_event=on_event,
        )
        assert reached == [True]
        assert Path(request["inputs"]["path"]).read_text(encoding="utf-8") == "written"
    finally:
        brain.shutdown()


@pytest.mark.skipif(importlib.util.find_spec("PySide6") is None, reason="PySide6 not installed")
@pytest.mark.parametrize("how", ["stop", "new question"])
def test_an_open_approval_goes_when_its_answer_is_over(tmp_path, configured_worker_env, how):
    """The real bubble's Stop and a newer question both end the work that waits for an approval, window and all."""
    from runtime.supervisor.flows import FlowController

    class Nothing:
        def call(self, _method, _params=None, *, timeout=30.0, wait=True):
            return {}

        def on_event(self, _event, _handler):
            pass

    brain, request = _brain_that_asks(tmp_path)
    ui = _worker("runtime.workers.ui_host", "ui", env={
        **configured_worker_env, "OPENWAND_DATA_ROOT": str(tmp_path / "ui-data"),
        "OPENWAND_RUN_LOG_DIR": str(tmp_path / "logs"),
        "QT_QPA_PLATFORM": "offscreen", "OPENWAND_UI_DEBUG_METHODS": "1",
    })
    flow = FlowController(native=Nothing(), ui=ui, brain=brain, audio=Nothing(), run_async=True)
    asked = threading.Event()

    def on_event(event, payload, _req_id=None):
        if event == "live_file.approval.request":
            asked.set()
            flow._handle_live_file_approval_request(payload)

    def work(generation):
        flow._brain_reply_call_with_events(
            "brain.debug.live_file.execute", request, timeout=60, on_event=on_event, generation=generation,
        )

    def bubble_asks():
        return "new.txt" in str(ui.call("ui.debug.bubble.snapshot", timeout=5).get("text"))

    try:
        assert ui.call("ui.ping", timeout=30)["pong"] is True
        flow.start()
        answer = threading.Thread(target=work, args=(flow._new_generation(),), daemon=True)
        answer.start()
        assert asked.wait(20)
        deadline = time.monotonic() + 10
        while not bubble_asks() and time.monotonic() < deadline:
            time.sleep(0.05)
        ui.call("ui.reply.notice", {"text": "Something else happened"}, timeout=5)
        assert bubble_asks()

        started = time.monotonic()
        if how == "stop":
            ui.call("ui.debug.bubble.stop.click", timeout=5)
        else:
            flow._new_generation()
        answer.join(5)

        assert not answer.is_alive() and time.monotonic() - started < 5
        assert not Path(request["inputs"]["path"]).exists()
        assert not bubble_asks()
        assert flow._open_decisions == {}
    finally:
        ui.shutdown()
        brain.shutdown()


_WINDOWS_THAT_WAIT = {
    "approval": ("ui.live_file.approval.request", {"kind": "command", "asker": "Claude", "diff": "npm test"}),
    "question": (
        "ui.live_file.approval.request",
        {"kind": "user_input", "asker": "Claude", "questions": [{"id": "q", "question": "Which?"}]},
    ),
    "form": ("ui.live_file.approval.request", {"kind": "mcp_elicitation", "server_name": "files", "message": "Where?"}),
    "privacy review": ("ui.privacy.review.request", {"count": 1, "scrubbed_preview": "text"}),
}


@pytest.mark.skipif(importlib.util.find_spec("PySide6") is None, reason="PySide6 not installed")
def test_the_app_reaches_the_ui_while_a_window_waits_for_the_user(tmp_path, configured_worker_env):
    """Qt doesn't run a timer inside itself: such a window used to keep every other request waiting."""
    ui = _worker("runtime.workers.ui_host", "ui", env={
        **configured_worker_env, "OPENWAND_DATA_ROOT": str(tmp_path / "data"),
        "OPENWAND_RUN_LOG_DIR": str(tmp_path / "logs"), "QT_QPA_PLATFORM": "offscreen",
    })
    try:
        assert ui.call("ui.ping", timeout=30)["pong"] is True
        for name, (method, params) in _WINDOWS_THAT_WAIT.items():
            decided = {}

            def ask(method=method, params=params, name=name, decided=decided):
                decided.update(ui.call(method, {**params, "approval_id": name}, timeout=30))

            window = threading.Thread(target=ask, daemon=True)
            window.start()
            time.sleep(0.5)
            assert ui.call("ui.ping", timeout=5)["pong"] is True, name
            assert window.is_alive(), f"{name} did not wait: {decided}"

            deadline = time.monotonic() + 10
            while not ui.call("ui.decision.close", {"approval_id": name}, timeout=5)["closed"]:
                assert time.monotonic() < deadline, f"{name} never opened"
                time.sleep(0.05)
            window.join(5)
            assert decided["approved"] is False, name

            # One that comes only after nobody waits for it any more doesn't open at all.
            assert ui.call(method, {**params, "approval_id": name}, timeout=5)["approved"] is False
    finally:
        ui.shutdown()


def test_live_file_edit_crosses_real_brain_approval_boundary(tmp_path):
    """A real brain request cannot edit until its matching approval is resolved."""
    repo = Path(__file__).resolve().parents[2]
    root = tmp_path / "allowed"
    root.mkdir()
    note = root / "note.txt"
    note.write_text("alpha beta", encoding="utf-8")
    (tmp_path / ".env").write_text(
        f"TOOL_FILE_ROOTS={root}\nTOOL_FILE_BLOCKED_GLOBS=.env*,**/.env*\n",
        encoding="utf-8",
    )
    worker = _worker(
        "runtime.workers.brain_host",
        "brain",
        env={
            "OPENWAND_REPO_ROOT": str(tmp_path),
            "PYTHONPATH": os.pathsep.join([str(repo), str(repo / "runtime" / "brain")]),
        },
    )

    def run_edit(*, approved: bool, replacement: str, feedback: str = ""):
        approval_ready = threading.Event()
        approval = {}
        result = {}
        errors = []

        def on_event(event, data, _req_id):
            if event == "live_file.approval.request":
                approval.update(data)
                approval_ready.set()

        def invoke():
            try:
                result.update(
                    worker.call_with_events(
                        "brain.debug.live_file.execute",
                        {
                            "name": "edit_file",
                            "inputs": {
                                "path": str(note),
                                "old": "beta",
                                "new": replacement,
                            },
                            "access_mode": "ask",
                        },
                        timeout=20,
                        on_event=on_event,
                    )
                )
            except Exception as exc:  # pragma: no cover - asserted below
                errors.append(exc)

        thread = threading.Thread(target=invoke, name="real-file-approval")
        thread.start()
        assert approval_ready.wait(10), "brain worker emitted no file approval request"
        assert approval["action"] == "edit_file"
        assert Path(approval["path"]).resolve() == note.resolve()
        assert "-alpha beta" in approval["diff"]
        response = worker.call(
            "brain.live_file.approval.respond",
            {
                "approval_id": approval["approval_id"],
                "approved": approved,
                "feedback": feedback,
            },
            timeout=10,
        )
        thread.join(timeout=20)
        expected_response = {"ok": True, "approved": approved}
        if feedback:
            expected_response["feedback"] = feedback
        assert response == expected_response
        assert not thread.is_alive()
        assert errors == []
        return result["result"]

    try:
        denied = run_edit(approved=False, replacement="gamma", feedback="Keep beta.")
        assert "Keep beta." in denied
        assert note.read_text(encoding="utf-8") == "alpha beta"

        accepted = run_edit(approved=True, replacement="gamma")
        assert "Edited note.txt" in accepted
        assert note.read_text(encoding="utf-8") == "alpha gamma"
    finally:
        worker.shutdown()


def test_real_brain_worker_file_tool_settings_reload(tmp_path):
    """A running brain worker applies changed blocked-file policy to its next tool call."""
    repo = Path(__file__).resolve().parents[2]
    root = tmp_path / "allowed"
    root.mkdir()
    note = root / "secret.txt"
    note.write_text("visible before reload", encoding="utf-8")
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"TOOL_FILE_ROOTS={root}\nTOOL_FILE_BLOCKED_GLOBS=.env*,**/.env*\n",
        encoding="utf-8",
    )
    worker = _worker(
        "runtime.workers.brain_host",
        "brain",
        env={
            "OPENWAND_REPO_ROOT": str(tmp_path),
            "PYTHONPATH": os.pathsep.join([str(repo), str(repo / "runtime" / "brain")]),
        },
    )
    request = {
        "name": "read_file",
        "inputs": {"path": str(note)},
        "access_mode": "auto",
    }
    try:
        before = worker.call("brain.debug.live_file.execute", request, timeout=20)["result"]
        assert "visible before reload" in before

        env_file.write_text(
            f"TOOL_FILE_ROOTS={root}\nTOOL_FILE_BLOCKED_GLOBS=secret*\n",
            encoding="utf-8",
        )
        assert worker.call("brain.config.reload", timeout=20)["ok"] is True

        after = worker.call("brain.debug.live_file.execute", request, timeout=20)["result"]
        assert "blocked" in after.lower()
        assert "visible before reload" not in after
    finally:
        worker.shutdown()


def test_brain_worker_memory_crud_persists_over_ipc(tmp_path):
    """A real brain worker completes an isolated durable-memory lifecycle."""
    repo = Path(__file__).resolve().parents[2]
    worker = _worker(
        "runtime.workers.brain_host",
        "brain",
        env={
            "OPENWAND_REPO_ROOT": str(tmp_path),
            "PYTHONPATH": os.pathsep.join([str(repo), str(repo / "runtime" / "brain")]),
        },
    )
    original = "The integration user prefers alpine tea."
    updated = "The integration user prefers jasmine tea."
    try:
        added = worker.call(
            "brain.memory.add",
            {"text": original, "category": "general"},
            timeout=20,
        )
        assert added == {"ok": True, "category": "general", "text": original}

        facts = worker.call("brain.memory.list", timeout=20)["facts"]
        assert len(facts) == 1
        fact_id = facts[0]["id"]
        assert facts[0]["text"] == original
        assert facts[0]["source"] == "manual"

        found = worker.call(
            "brain.memory.search",
            {"query": "Which tea does the integration user prefer?", "top_k": 3},
            timeout=20,
        )
        assert original in found["text"]

        changed = worker.call(
            "brain.memory.update",
            {"fact_id": fact_id, "text": updated, "category": "general"},
            timeout=20,
        )
        assert changed == {
            "ok": True,
            "id": fact_id,
            "text": updated,
            "category": "general",
        }
        assert worker.call("brain.memory.list", timeout=20)["facts"][0]["text"] == updated

        removed = worker.call("brain.memory.delete", {"fact_id": fact_id}, timeout=20)
        assert removed == {"ok": True, "id": fact_id}
        assert worker.call("brain.memory.list", timeout=20) == {"facts": []}
        assert (tmp_path / "memory" / "facts_fallback.json").is_file()
    finally:
        worker.shutdown()


@pytest.mark.skipif(importlib.util.find_spec("PySide6") is None, reason="PySide6 not installed")
def test_memory_ui_events_persist_across_real_brain_restart(tmp_path):
    """Real UI memory mutations survive a brain restart and remain searchable."""
    from runtime.supervisor.flows import FlowController

    repo = Path(__file__).resolve().parents[2]
    shared_env = {
        "OPENWAND_REPO_ROOT": str(tmp_path),
        "OPENWAND_RUN_LOG_DIR": str(tmp_path / "logs"),
        "PYTHONPATH": os.pathsep.join([str(repo), str(repo / "runtime" / "brain")]),
    }
    ui = _worker(
        "runtime.workers.ui_host",
        "ui",
        env={
            **shared_env,
            "QT_QPA_PLATFORM": "offscreen",
            "OPENWAND_UI_DEBUG_METHODS": "1",
        },
    )
    brain = _worker("runtime.workers.brain_host", "brain", env=shared_env)
    flow = FlowController(native=brain, ui=ui, brain=brain, audio=brain, run_async=False)
    ui.on_event("ui.memory.add", flow._on_memory_add)
    ui.on_event("ui.memory.update", flow._on_memory_update)
    ui.on_event("ui.memory.delete", flow._on_memory_delete)

    def wait_for_fact(predicate, timeout=10):
        deadline = time.time() + timeout
        facts = []
        while time.time() < deadline:
            facts = brain.call("brain.memory.list", timeout=10)["facts"]
            if predicate(facts):
                return facts
            time.sleep(0.05)
        pytest.fail(f"memory state did not converge; facts={facts!r}")

    try:
        assert ui.call(
            "ui.debug.memory.add",
            {"text": "The restart code is amber fox.", "category": "general"},
            timeout=10,
        ) == {"emitted": True}
        facts = wait_for_fact(lambda items: any("amber fox" in item["text"] for item in items))
        fact_id = next(item["id"] for item in facts if "amber fox" in item["text"])

        assert ui.call(
            "ui.debug.memory.update",
            {"id": fact_id, "text": "The restart code is violet fox.", "category": "general"},
            timeout=10,
        ) == {"emitted": True}
        wait_for_fact(lambda items: any("violet fox" in item["text"] for item in items))

        old_pid = brain.pid
        brain.restart()
        assert brain.call("brain.ping", timeout=20)["pid"] != old_pid
        restarted_facts = brain.call("brain.memory.list", timeout=20)["facts"]
        assert any(item["id"] == fact_id and "violet fox" in item["text"] for item in restarted_facts)
        search = brain.call(
            "brain.memory.search",
            {"query": "What is the restart code?", "top_k": 3},
            timeout=20,
        )
        assert "violet fox" in search["text"]

        assert ui.call("ui.debug.memory.delete", {"id": fact_id}, timeout=10) == {"emitted": True}
        wait_for_fact(lambda items: all(item["id"] != fact_id for item in items))
    finally:
        ui.shutdown()
        brain.shutdown()


def test_brain_worker_agent_run_streams_and_persists_over_ipc(tmp_path):
    """A real brain worker runs an offline agent and persists its final report."""
    scope = tmp_path / "agent-scope"
    scope.mkdir()
    log_root = tmp_path / "agent-runs"
    worker = _worker("runtime.workers.brain_host", "brain")
    events = []
    try:
        result = worker.call_with_events(
            "brain.agent.run",
            {
                "spec": {
                    "title": "IPC agent contract",
                    "objective": "Complete an offline no-op task",
                    "scope_folder": str(scope),
                    "allow_git": False,
                    "allow_shell": False,
                },
                "log_root": str(log_root),
            },
            timeout=60,
            on_event=lambda event, data, req_id: events.append((event, data, req_id)),
        )

        assert result["error"] == ""
        assert result["cancelled"] is False
        assert "Fake agent run complete." in result["final"]
        run_dir = Path(result["run_dir"])
        assert run_dir.is_relative_to(log_root)
        assert (run_dir / "final.md").read_text(encoding="utf-8") == result["final"]
        assert any(event == "agent.log" for event, _data, _req_id in events)
        done = [data for event, data, _req_id in events if event == "agent.done"]
        assert done == [result]
    finally:
        worker.shutdown()


def test_unknown_method_reports_error_without_killing_worker():
    worker = _worker("runtime.workers.native_host", "native")
    try:
        with pytest.raises(WorkerError):
            worker.call("native.nope", timeout=10)
        result = worker.call("ping", timeout=10)
        assert result["pong"] is True
    finally:
        worker.shutdown()


@pytest.mark.parametrize("streaming", [False, True])
def test_provider_error_fields_survive_the_real_worker_protocol(tmp_path, streaming):
    """Normal calls and event calls retain structured errors from the brain host."""
    root=Path(__file__).resolve().parents[2]
    module=tmp_path/'provider_error_worker.py'
    module.write_text(textwrap.dedent('''
        from runtime.bootstrap import configure_paths
        configure_paths(include_brain=True)
        from openwand_brain.host import _main
        from openwand_brain.handlers import HANDLERS
        from core.llm_clients.error_details import from_exception
        def fail():
            error=RuntimeError('SDK wrapper')
            error.status_code=429
            error.body={'error':{'message':'Original provider message.','status':'RESOURCE_EXHAUSTED'}}
            error.provider_error=from_exception(error,provider='google',model='test-model')
            raise error
        HANDLERS['test.provider_error']=fail
        raise SystemExit(_main())
    '''),encoding='utf-8')
    worker=WorkerClient(WorkerSpec('provider-error','provider_error_worker','brain',cwd=root,env={
        'PYTHONPATH':os.pathsep.join([str(tmp_path),str(root),str(root/'runtime/brain')]),
        'OPENWAND_BRAIN_FAKE_LLM':'1','OPENWAND_DATA_ROOT':str(tmp_path/'data'),
        'OPENWAND_ADDONS_DIR':str(tmp_path/'addons'),'PRIVACY_MODE':'builtin',
    },restart_limit=0))
    try:
        with pytest.raises(WorkerError) as caught:
            if streaming:
                worker.call_with_events('test.provider_error',{},timeout=30,on_event=lambda *_a:None)
            else:
                worker.call('test.provider_error',{},timeout=30)
        assert caught.value.provider_error['message']=='Original provider message.'
        assert caught.value.provider_error['provider']=='google'
        assert caught.value.provider_error['http_status']==429
        assert caught.value.provider_error['code']=='RESOURCE_EXHAUSTED'
    finally:
        worker.shutdown()


def test_worker_stderr_log_file_is_created_in_run_log_dir(tmp_path):
    worker = _worker(
        "runtime.workers.native_host",
        "native",
        env={"OPENWAND_RUN_LOG_DIR": str(tmp_path)},
    )
    try:
        result = worker.call("ping", timeout=10)
        assert result["pong"] is True

        deadline = time.time() + 5
        log_path = tmp_path / "native.stderr.log"
        while time.time() < deadline and not log_path.exists():
            time.sleep(0.05)
        assert log_path.exists()
    finally:
        worker.shutdown()


def test_kokoro_install_worker_stderr_is_promoted_to_console_log(caplog):
    """Kokoro pip progress from the UI worker should be visible in the .bat console."""
    worker = _worker("runtime.workers.ui_host", "ui")

    class FakeProc:
        stderr = io.BytesIO(b"[kokoro install] Running: python -m pip install kokoro\n")

    with caplog.at_level(logging.INFO):
        worker._stderr_loop(FakeProc())

    assert "[ui] [kokoro install] Running: python -m pip install kokoro" in caplog.text


def test_worker_respawns_after_process_death():
    worker = _worker("runtime.workers.native_host", "native")
    try:
        first = worker.call("ping", timeout=10)
        assert worker._proc is not None
        worker._proc.kill()
        worker._proc.wait(timeout=5)
        second = worker.call("ping", timeout=10)
        assert second["pong"] is True
        assert second["pid"] != first["pid"]
    finally:
        worker.shutdown()


def test_brain_worker_death_mid_stream_fails_request_and_recovers():
    """Killing a real active brain request does not poison the replacement worker."""
    worker = _worker("runtime.workers.brain_host", "brain")
    first_chunk = threading.Event()
    events = []
    errors = []

    def run_stream():
        try:
            worker.call_with_events(
                "brain.echo",
                {"text": " ".join(str(index) for index in range(500)), "delay": 0.02},
                timeout=30,
                on_event=lambda event, data, req_id: (
                    events.append((event, data, req_id)),
                    first_chunk.set() if event == "reply.chunk" else None,
                ),
            )
        except Exception as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    thread = threading.Thread(target=run_stream, name="brain-death-contract")
    try:
        thread.start()
        assert first_chunk.wait(10), "brain stream did not begin"
        original_pid = worker.pid
        assert worker._proc is not None
        worker._proc.kill()
        worker._proc.wait(timeout=10)
        thread.join(timeout=15)

        assert not thread.is_alive()
        assert len(errors) == 1
        assert isinstance(errors[0], WorkerError)
        assert "worker exited" in str(errors[0]).lower()
        event_count_after_death = len(events)

        recovered = worker.call("brain.ping", timeout=20)
        assert recovered["pid"] != original_pid
        reply = worker.call_with_events(
            "brain.echo",
            {"text": "replacement worker is clean", "delay": 0.001},
            timeout=10,
            on_event=lambda _event, _data, _req_id: None,
        )
        assert reply == {"text": "replacement worker is clean"}
        time.sleep(0.05)
        assert len(events) == event_count_after_death
    finally:
        worker.shutdown()
        thread.join(timeout=2)


def test_worker_exit_handler_fires_when_process_exits():
    seen = []
    worker = _worker("runtime.workers.native_host", "native")
    worker.on_exit(lambda returncode: seen.append(returncode))
    try:
        worker.call("ping", timeout=10)
        assert worker._proc is not None
        worker._proc.kill()
        worker._proc.wait(timeout=5)

        deadline = time.time() + 5
        while not seen and time.time() < deadline:
            time.sleep(0.05)
        assert seen
        assert seen[-1] is not None
    finally:
        worker.shutdown()


@pytest.mark.skipif(importlib.util.find_spec("PySide6") is None, reason="PySide6 not installed")
def test_ui_worker_emits_ready_event_and_passes_boundary():
    seen = []
    worker = _worker(
        "runtime.workers.ui_host",
        "ui",
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
    )
    worker.on_event("ui.ready", lambda data, req_id: seen.append(data))
    try:
        result = worker.call("ui.ping", timeout=30)
        deadline = time.time() + 5
        while not seen and time.time() < deadline:
            time.sleep(0.05)
        assert seen
        assert result["role"] == "ui"
        assert result["boundary"]["ok"] is True
        assert result["boundary"]["forbidden_loaded"] == []
    finally:
        worker.shutdown()


@pytest.mark.skipif(importlib.util.find_spec("PySide6") is None, reason="PySide6 not installed")
def test_ui_worker_freeze_watchdog_writes_log(tmp_path):
    worker = _worker(
        "runtime.workers.ui_host",
        "ui",
        env={
            **os.environ,
            "QT_QPA_PLATFORM": "offscreen",
            "OPENWAND_RUN_LOG_DIR": str(tmp_path),
            "OPENWAND_UI_DEBUG_METHODS": "1",
            "OPENWAND_UI_FREEZE_THRESHOLD_SECONDS": "0.1",
            "OPENWAND_UI_FREEZE_WATCHDOG_INTERVAL_SECONDS": "0.05",
            "OPENWAND_UI_FREEZE_LOG_COOLDOWN_SECONDS": "0.1",
            "OPENWAND_UI_SLOW_DISPATCH_SECONDS": "0.1",
        },
    )
    try:
        # Let startup settle so a startup-only freeze report cannot be mistaken
        # for the deliberately blocked dispatch below. A one-second block gives
        # heavily scheduled macOS runners several watchdog intervals to observe it.
        assert worker.call("ui.ping", timeout=30)["pong"] is True
        for path in tmp_path.glob("ui_freeze_*.log"):
            path.unlink(missing_ok=True)

        result = worker.call("ui.debug.block_event_loop", {"seconds": 1.0}, timeout=10)
        assert result["blocked_seconds"] == 1.0

        deadline = time.time() + 5
        freeze_logs = []
        matching_freeze_logs = []
        slow_logs = []
        while time.time() < deadline:
            freeze_logs = list(tmp_path.glob("ui_freeze_*.log"))
            matching_freeze_logs = [
                path
                for path in freeze_logs
                if "active_method=ui.debug.block_event_loop"
                in path.read_text(encoding="utf-8")
            ]
            slow_logs = list(tmp_path.glob("ui_slow_dispatch_*.log"))
            if matching_freeze_logs and slow_logs:
                break
            time.sleep(0.05)

        assert freeze_logs
        assert matching_freeze_logs
        assert slow_logs
        freeze_text = matching_freeze_logs[0].read_text(encoding="utf-8")
        slow_text = slow_logs[0].read_text(encoding="utf-8")
        assert "active_method=ui.debug.block_event_loop" in freeze_text
        assert "Thread stacks:" in freeze_text
        assert "method=ui.debug.block_event_loop" in slow_text
    finally:
        worker.shutdown()


@pytest.mark.skipif(importlib.util.find_spec("PySide6") is None, reason="PySide6 not installed")
def test_ui_worker_show_settings_does_not_block_event_loop(tmp_path):
    worker = _worker(
        "runtime.workers.ui_host",
        "ui",
        env={
            **os.environ,
            "QT_QPA_PLATFORM": "offscreen",
            "OPENWAND_RUN_LOG_DIR": str(tmp_path),
            "OPENWAND_UI_FREEZE_THRESHOLD_SECONDS": "2.5",
            "OPENWAND_UI_FREEZE_WATCHDOG_INTERVAL_SECONDS": "0.25",
        },
    )
    try:
        # Worker startup is outside the dispatch-latency contract below.
        assert worker.call("ui.ping", timeout=30)["pong"] is True
        for path in tmp_path.glob("ui_freeze_*.log"):
            path.unlink(missing_ok=True)
        started = time.perf_counter()
        result = worker.call("ui.show_settings", timeout=10)
        elapsed = time.perf_counter() - started
        assert result == {"queued": True}
        assert elapsed < 2.0

        time.sleep(0.5)
        ping = worker.call("ui.ping", timeout=10)
        assert ping["pong"] is True
        assert not list(tmp_path.glob("ui_freeze_*.log"))
    finally:
        worker.shutdown()


@pytest.mark.skipif(importlib.util.find_spec("PySide6") is None, reason="PySide6 not installed")
def test_ui_worker_show_memory_does_not_crash_or_block_event_loop(tmp_path):
    worker = _worker(
        "runtime.workers.ui_host",
        "ui",
        env={
            **os.environ,
            "QT_QPA_PLATFORM": "offscreen",
            "OPENWAND_RUN_LOG_DIR": str(tmp_path),
            "OPENWAND_UI_FREEZE_THRESHOLD_SECONDS": "2.5",
            "OPENWAND_UI_FREEZE_WATCHDOG_INTERVAL_SECONDS": "0.25",
        },
    )
    try:
        # Worker startup is outside the dispatch-latency contract below.
        assert worker.call("ui.ping", timeout=30)["pong"] is True
        for path in tmp_path.glob("ui_freeze_*.log"):
            path.unlink(missing_ok=True)
        started = time.perf_counter()
        result = worker.call(
            "ui.show_memory",
            {"facts": [{"id": "1", "text": "remember this", "category": "general"}]},
            timeout=10,
        )
        elapsed = time.perf_counter() - started
        assert result == {"queued": True}
        assert elapsed < 2.0

        time.sleep(0.5)
        ping = worker.call("ui.ping", timeout=10)
        assert ping["pong"] is True
        assert not list(tmp_path.glob("ui_freeze_*.log"))
    finally:
        worker.shutdown()


@pytest.mark.skipif(importlib.util.find_spec("PySide6") is None, reason="PySide6 not installed")
def test_ui_worker_bubble_clear_does_not_import_audio_or_freeze(tmp_path):
    if _is_macos_offscreen_qt():
        pytest.skip("macOS offscreen Qt cannot reliably construct overlay/tray surfaces")
    worker = _worker(
        "runtime.workers.ui_host",
        "ui",
        env={
            **os.environ,
            "QT_QPA_PLATFORM": "offscreen",
            "OPENWAND_RUN_LOG_DIR": str(tmp_path),
            "OPENWAND_UI_FREEZE_THRESHOLD_SECONDS": "2.5",
            "OPENWAND_UI_FREEZE_WATCHDOG_INTERVAL_SECONDS": "0.25",
        },
    )
    try:
        worker.call("ui.show_overlay", timeout=30)
        worker.call("ui.reply.notice", {"text": "hello", "timeout_ms": 10}, timeout=10)
        worker.call("ui.reply.reset", timeout=10)
        ping = worker.call("ui.ping", timeout=10)

        assert ping["pong"] is True
        assert not list(tmp_path.glob("ui_freeze_*.log"))
        assert "core.audio" not in worker.stderr_tail(80)
        assert "numpy" not in worker.stderr_tail(80).lower()
    finally:
        worker.shutdown()


def test_audio_startup_failure_keeps_other_workers_and_disables_relaunch(monkeypatch):
    from unittest.mock import Mock

    supervisor = object.__new__(OpenWandSupervisor)
    audio = WorkerClient(WorkerSpec("openwand-audio", "unused", "audio"))
    monkeypatch.setattr(audio, "_write", Mock(side_effect=WorkerError("broken speech import")))
    monkeypatch.setattr(audio, "_spawn", Mock())
    healthy = {name: Mock() for name in ("native", "ui", "brain")}
    for worker in healthy.values():
        worker.call.return_value = {"pong": True}
    supervisor.workers = {**healthy, "audio": audio}
    try:
        result = supervisor.start_all()
        assert result["audio"]["available"] is False
        assert "broken speech import" in result["audio"]["error"]
        for name, worker in healthy.items():
            assert result[name]["pong"] is True
            worker.shutdown.assert_not_called()
        for action in (lambda: audio.call("audio.record"), audio.restart):
            with pytest.raises(WorkerError, match="Audio is disabled"):
                action()
        assert audio._spawn.call_count == 1
    finally:
        audio.shutdown()


def test_worker_exit_error_includes_name_code_and_stderr(monkeypatch):
    from unittest.mock import Mock

    worker = WorkerClient(WorkerSpec("openwand-audio", "unused", "audio"))
    monkeypatch.setattr(worker, "_ensure_started", lambda: None)
    worker._proc = Mock()
    worker._proc.poll.return_value = 7
    worker._stderr_tail.append("ImportError: speech dependency could not load")
    monkeypatch.setattr(worker, "_write", lambda _request: worker._fail_pending("worker exited"))
    try:
        with pytest.raises(WorkerError) as error:
            worker.call("audio.ping")
        message = str(error.value)
        assert "openwand-audio" in message
        assert "audio.ping" in message
        assert "exit code: 7" in message
        assert "ImportError: speech dependency could not load" in message
    finally:
        worker._proc = None


def test_real_worker_startup_crash_reports_exit_code_and_import_error(tmp_path):
    module = tmp_path / "crashing_speech_worker.py"
    module.write_text(
        "import sys\nsys.stdin.readline()\nsys.stderr.write('ImportError: speech DLL failed to load\\n')\nsys.stderr.flush()\nsys.exit(7)\n",
        encoding="utf-8",
    )
    worker = WorkerClient(WorkerSpec(
        "openwand-audio", "crashing_speech_worker", "audio", cwd=tmp_path,
        env={"OPENWAND_DATA_ROOT": str(tmp_path / "data")},
    ))
    try:
        with pytest.raises(WorkerError) as error:
            worker.call("audio.ping", timeout=10)
        message = str(error.value)
        assert "openwand-audio" in message
        assert "exit code: 7" in message
        assert "ImportError: speech DLL failed to load" in message
    finally:
        worker.shutdown()
