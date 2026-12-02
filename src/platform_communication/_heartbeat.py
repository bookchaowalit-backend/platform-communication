"""Cron worker heartbeat, standard library only.

Posts delivery counts and fixed failure labels (never recipients or bodies) to
HEARTBEAT_URL with HEARTBEAT_TOKEN as a bearer token. Off unless both are set.
A monitoring failure never fails the delivery run.
"""

from __future__ import annotations

import json
import os
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any

JOB = "communication-worker"
MAX_RECEIPT_BYTES = 4096


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: it would carry the bearer token to another URL."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect).open


def send(
    ok: bool,
    handled: int,
    *,
    uncertain: int = 0,
    unreported_dead: int = 0,
    env: Mapping[str, str] = os.environ,
    opener: Callable[..., Any] = _OPENER,
) -> bool:
    """Return True only when the monitor confirms it recorded the heartbeat."""
    url = env.get("HEARTBEAT_URL", "").strip()
    token = env.get("HEARTBEAT_TOKEN", "").strip()
    if not url or not token or not url.startswith("https://"):
        return False
    failed = [] if ok else [JOB]
    payload: dict[str, Any] = {"cron_ok": ok, "failed": failed, "handled": handled}
    if ok:
        if uncertain:
            failed.append("delivery_uncertain")
        if unreported_dead:
            failed.append("delivery_dead")
        payload["delivery"] = {"uncertain": uncertain, "unreported_dead": unreported_dead}
    payload["ok"] = not failed
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json", "User-Agent": f"{JOB}/1"},
    )
    try:
        with opener(request, timeout=10) as response:
            raw = response.read(MAX_RECEIPT_BYTES + 1)
        if len(raw) > MAX_RECEIPT_BYTES:
            return False
        receipt = json.loads(raw)
    except Exception:  # noqa: BLE001 - monitoring must not fail the run
        return False
    return isinstance(receipt, dict) and receipt.get("recorded") is True
