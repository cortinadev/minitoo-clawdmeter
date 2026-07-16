"""Best-effort Claude Code usage reader (like Clawdmeter's daemon).

Reads the Claude Code OAuth token and asks the Anthropic API for the current
rate-limit utilization via response headers.

Note: `/v1/messages/count_tokens` does NOT carry these headers (verified --
its 200 response has no anthropic-ratelimit-* headers at all). Only a real
completion call on `/v1/messages` returns them, so this makes a minimal one
(max_tokens=1, a one-word prompt) -- a negligible but non-zero cost per call,
unlike count_tokens which really is free.

This is EXPERIMENTAL: the exact credential storage and header names can change
between Claude Code versions. Everything here fails soft (returns None) so the
status-hook mode -- which needs none of this -- keeps working regardless.
"""

from __future__ import annotations

import json
import os
import subprocess
import urllib.error
import urllib.request
from typing import Optional

CREDENTIALS_FILE = os.path.expanduser("~/.claude/.credentials.json")
KEYCHAIN_SERVICE = "Claude Code-credentials"

API_URL = "https://api.anthropic.com/v1/messages"
UTILIZATION_HEADERS = [
    "anthropic-ratelimit-unified-5h-utilization",
    "anthropic-ratelimit-unified-utilization",
]
WEEKLY_UTILIZATION_HEADERS = [
    "anthropic-ratelimit-unified-7d-utilization",
]


def _token_from_file() -> Optional[str]:
    if not os.path.exists(CREDENTIALS_FILE):
        return None
    try:
        with open(CREDENTIALS_FILE) as fh:
            data = json.load(fh)
        return data.get("claudeAiOauth", {}).get("accessToken")
    except (json.JSONDecodeError, OSError):
        return None


def _token_from_keychain() -> Optional[str]:
    try:
        out = subprocess.run(
            ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
            capture_output=True, text=True, timeout=5,
        )
    except (FileNotFoundError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    raw = out.stdout.strip()
    try:
        return json.loads(raw).get("claudeAiOauth", {}).get("accessToken")
    except json.JSONDecodeError:
        return raw or None


def get_token() -> Optional[str]:
    return _token_from_file() or _token_from_keychain()


def _headers():
    token = get_token()
    if not token:
        return None

    body = json.dumps({
        "model": "claude-haiku-4-5-20251001",
        "max_tokens": 1,
        "messages": [{"role": "user", "content": "hi"}],
    }).encode()
    req = urllib.request.Request(API_URL, data=body, method="POST")
    req.add_header("content-type", "application/json")
    req.add_header("authorization", f"Bearer {token}")
    req.add_header("anthropic-version", "2023-06-01")
    req.add_header("anthropic-beta", "oauth-2025-04-20")

    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.headers
    except urllib.error.HTTPError as exc:
        return exc.headers  # rate-limit headers are present even on errors
    except (urllib.error.URLError, OSError):
        return None


def _read_pct(headers, names) -> Optional[float]:
    for name in names:
        raw = headers.get(name)
        if raw is None:
            continue
        try:
            value = float(raw)
        except ValueError:
            continue
        return value * 100.0 if value <= 1.0 else value
    return None


def get_utilization() -> Optional[float]:
    """Return current 5h (session) utilization as a percentage 0..100, or None."""
    headers = _headers()
    if headers is None:
        return None
    return _read_pct(headers, UTILIZATION_HEADERS)


def get_weekly_utilization() -> Optional[float]:
    """Return current 7-day (weekly) utilization as a percentage 0..100, or None."""
    headers = _headers()
    if headers is None:
        return None
    return _read_pct(headers, WEEKLY_UTILIZATION_HEADERS)
