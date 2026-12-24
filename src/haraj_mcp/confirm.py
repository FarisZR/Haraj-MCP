"""Two-step confirmation for tools that publish, change, delete or send.

The first call returns a preview and a code. The second call must repeat the
same arguments with that code. A code works once, for exactly the previewed
content, so an agent cannot act on something nobody saw, and a client that
repeats a request cannot publish a listing or send a message twice.

Codes live in memory: the server runs as one process, and a restart only
means asking for a new preview.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from typing import Any

CODE_LIFETIME_SECONDS = 15 * 60
MAX_PENDING = 200


class ConfirmationError(ValueError):
    pass


def _digest(action: str, payload: dict[str, Any]) -> str:
    text = json.dumps([action, payload], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


class Confirmations:
    def __init__(self) -> None:
        self._pending: dict[str, tuple[str, float]] = {}

    def issue(self, action: str, payload: dict[str, Any]) -> str:
        now = time.monotonic()
        self._pending = {c: p for c, p in self._pending.items() if p[1] > now}
        while len(self._pending) >= MAX_PENDING:
            self._pending.pop(next(iter(self._pending)))
        code = secrets.token_hex(4)
        self._pending[code] = (_digest(action, payload), now + CODE_LIFETIME_SECONDS)
        return code

    def redeem(self, action: str, payload: dict[str, Any], code: str) -> None:
        """Spend the code. Call this before the write, not after."""
        digest, expires = self._pending.get(code, ("", 0.0))
        if expires <= time.monotonic():
            raise ConfirmationError(
                "This confirmation code is unknown, expired or already used. Nothing was "
                "done by this call. If an earlier call may have gone through, check first; "
                "otherwise call again without a code for a new preview."
            )
        if not secrets.compare_digest(digest, _digest(action, payload)):
            raise ConfirmationError(
                "The arguments differ from the preview this code belongs to. Nothing was "
                "done. Call again without a code to preview the new content."
            )
        del self._pending[code]
