"""Tests for Codex and Claude CLI account authentication helpers."""
from __future__ import annotations

import json
import subprocess

import pytest

from core.harness_clients import auth


def _completed(command: list[str], returncode: int, stdout: str = "", stderr: str = ""):
    return subprocess.CompletedProcess(command, returncode, stdout, stderr)


def test_codex_login_status_uses_cli_status(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth, "harness_executable", lambda provider: "codex-bin")
    isolated_environment = {"CODEX_HOME": "openwand-codex"}
    monkeypatch.setattr(auth, "_codex_environment", lambda: isolated_environment)
    calls = []

    def run(command, *, timeout, environment):
        calls.append((command, timeout, environment))
        return _completed(command, 0, "Logged in using ChatGPT\n")

    monkeypatch.setattr(auth, "_run", run)

    status = auth.harness_login_status("codex", timeout=3)

    assert calls == [(["codex-bin", "login", "status"], 3, isolated_environment)]
    assert status.available is True
    assert status.logged_in is True
    assert status.message == "Logged in using ChatGPT"


def test_codex_login_status_recognizes_logged_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth, "harness_executable", lambda provider: "codex-bin")
    monkeypatch.setattr(auth, "_codex_environment", lambda: {"CODEX_HOME": "openwand-codex"})
    monkeypatch.setattr(
        auth,
        "_run",
        lambda command, *, timeout, environment: _completed(command, 1, stderr="Not logged in"),
    )

    status = auth.harness_login_status("codex")

    assert status.available is True
    assert status.logged_in is False
    assert status.message == "Not logged in"


@pytest.mark.parametrize(
    ("logged_in", "auth_method", "expected_message"),
    [
        (False, "none", "Not logged in"),
        (True, "claude.ai", "Logged in using claude.ai"),
    ],
)
def test_claude_login_status_parses_bundled_cli_json(
    monkeypatch: pytest.MonkeyPatch,
    logged_in: bool,
    auth_method: str,
    expected_message: str,
) -> None:
    monkeypatch.setattr(auth, "harness_executable", lambda provider: "claude-bin")
    payload = json.dumps({"loggedIn": logged_in, "authMethod": auth_method})
    monkeypatch.setattr(
        auth,
        "_run",
        lambda command, *, timeout: _completed(command, 0, payload),
    )

    status = auth.harness_login_status("claude")

    assert status.logged_in is logged_in
    assert status.message == expected_message


def test_harness_login_commands_match_each_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth, "harness_executable", lambda provider: f"{provider}-bin")

    assert auth.harness_login_command("codex") == ["codex-bin", "login"]
    assert auth.harness_logout_command("codex") == ["codex-bin", "logout"]
    assert auth.harness_login_command("claude") == ["claude-bin", "auth", "login"]
    assert auth.harness_logout_command("claude") == ["claude-bin", "auth", "logout"]


def test_codex_login_environment_uses_openwand_state_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    expected = {"CODEX_HOME": "openwand-codex", "CODEX_SQLITE_HOME": "openwand-codex"}
    monkeypatch.setattr(auth, "_codex_environment_overrides", lambda: expected)

    assert auth.harness_login_environment("codex") == expected
    assert auth.harness_login_environment("claude") == {}


@pytest.mark.parametrize(
    ("provider", "url"),
    [("codex", "https://chatgpt.com/codex/install"), ("claude", "https://claude.ai/install")],
)
def test_harness_install_command_runs_the_official_installer(
    monkeypatch: pytest.MonkeyPatch, provider: str, url: str
) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(auth.os, "name", "nt")
        windows = auth.harness_install_command(provider)
        patch.setattr(auth.os, "name", "posix")
        posix = auth.harness_install_command(provider)

    assert windows[0] == "powershell.exe"
    assert windows[-3:] == ["iex", "(irm", f"{url}.ps1)"]
    # cmd.exe hosts the terminal, so nothing in the command may need quoting.
    assert not set('"|&<>^% ') & set("".join(windows))
    assert posix[:2] == ["bash", "-c"]
    assert f"curl -fsSL {url}.sh" in posix[2]


def test_codex_installer_does_not_offer_to_start_codex() -> None:
    assert auth.harness_install_environment("codex") == {"CODEX_NON_INTERACTIVE": "1"}
    assert auth.harness_install_environment("claude") == {}


def test_missing_harness_status_says_what_to_click(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(_provider: str) -> str:
        raise RuntimeError("not found")

    monkeypatch.setattr(auth, "harness_executable", missing)

    status = auth.harness_login_status("codex")

    assert status.available is False
    assert status.message == "Codex CLI is not installed. Click Install Codex CLI."
    assert auth.harness_installed("codex") is False
