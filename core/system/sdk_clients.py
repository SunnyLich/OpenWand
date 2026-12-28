"""SDK client constructors with macOS-safe HTTP defaults."""
from __future__ import annotations

import os

from core.system import macos_safety

_proxy_guard_installed = False


def disable_env_proxy_lookup() -> bool:
    """Avoid macOS SystemConfiguration proxy lookup inside worker threads."""
    return (
        macos_safety.safe_mode_enabled()
        and os.environ.get("OPENWAND_MACOS_TRUST_ENV_PROXIES") != "1"
    )


def install_proxy_guard() -> None:
    """Keep urllib proxy lookup from entering macOS SystemConfiguration."""
    global _proxy_guard_installed
    if _proxy_guard_installed or not disable_env_proxy_lookup():
        return
    import urllib.request

    urllib.request.getproxies = urllib.request.getproxies_environment
    _proxy_guard_installed = True


def httpx_client(**kwargs):
    """An HTTP client whose requests the user's Stop can cut short."""
    import httpx

    from core.system.stoppable_http import follow_stop

    install_proxy_guard()
    if disable_env_proxy_lookup():
        kwargs.setdefault("trust_env", False)
    kwargs.setdefault("event_hooks", {"request": [follow_stop]})
    return httpx.Client(**kwargs)


def _sdk_http_client(sdk):
    """The HTTP client for a model SDK: that SDK's own defaults, plus the user's Stop."""
    if disable_env_proxy_lookup():
        return httpx_client()
    from core.system.stoppable_http import follow_stop

    return sdk.DefaultHttpxClient(event_hooks={"request": [follow_stop]})


def openai_client(**kwargs):
    """Handle openai client for system sdk clients."""
    import openai

    install_proxy_guard()
    if "http_client" not in kwargs:
        kwargs["http_client"] = _sdk_http_client(openai)
    return openai.OpenAI(**kwargs)


def anthropic_client(**kwargs):
    """Handle anthropic client for system sdk clients."""
    import anthropic

    install_proxy_guard()
    if "http_client" not in kwargs:
        kwargs["http_client"] = _sdk_http_client(anthropic)
    return anthropic.Anthropic(**kwargs)
