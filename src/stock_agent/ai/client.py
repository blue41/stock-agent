"""Shared Anthropic client construction.

Normally authenticates with a standard API key. If
``STOCK_AGENT_USE_OAUTH_TOKEN`` is enabled, uses a Claude Code
``CLAUDE_CODE_OAUTH_TOKEN`` (subscription-scoped) instead — off by default,
see CLAUDE.md for the tradeoffs before turning it on.
"""

from __future__ import annotations

from typing import Any

from ..config import Config

# The Messages API only accepts a Claude Code OAuth token when the first system
# block identifies the caller as Claude Code; without it the API rejects the
# request with a spurious 429 rate_limit_error (no ratelimit headers). See
# system_prompt().
CLAUDE_CODE_IDENTITY = "You are Claude Code, Anthropic's official CLI for Claude."


def _using_oauth(config: Config) -> bool:
    return bool(config.use_oauth_token and config.anthropic_oauth_token)


def auth_mode(config: Config) -> str:
    """Which credential a call will use: ``"oauth"`` or ``"api_key"``.
    Recorded on stored AI output so a result can be traced to its auth path."""
    return "oauth" if _using_oauth(config) else "api_key"


def build_client(config: Config) -> Any:
    from anthropic import Anthropic

    if _using_oauth(config):
        return Anthropic(auth_token=config.anthropic_oauth_token)
    return Anthropic(api_key=config.anthropic_api_key)


def system_prompt(prompt: str, config: Config) -> Any:
    """The ``system=`` value for a Messages call.

    On the OAuth-token path, prepend the required Claude Code identity as the
    first system block and keep the caller's own prompt as a second block (both
    are honored). On the API-key path, pass the prompt through unchanged.
    """
    if _using_oauth(config):
        return [
            {"type": "text", "text": CLAUDE_CODE_IDENTITY},
            {"type": "text", "text": prompt},
        ]
    return prompt
