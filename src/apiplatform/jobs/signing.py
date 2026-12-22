"""Webhook signatures in the Standard Webhooks format, for the sender and for receivers.

The signature covers the message id, the time and the body, so none of them can be changed and an
old delivery cannot be sent again later. https://www.standardwebhooks.com
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import time
from collections.abc import Mapping
from typing import Any

REPLAY_WINDOW_S = 300


class WebhookVerificationError(Exception):
    """The webhook is not from the platform, was changed, or is too old. Answer with a 400."""


def _signature(secret: str, message_id: str, timestamp: str, body: bytes) -> str:
    try:
        key = base64.b64decode(secret.removeprefix("whsec_"), validate=True)
    except binascii.Error as e:
        raise ValueError("a webhook secret is `whsec_` followed by base64") from e
    signed = f"{message_id}.{timestamp}.".encode() + body
    return "v1," + base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()


def sign(secret: str, message_id: str, timestamp: int, body: bytes) -> dict[str, str]:
    """The headers to send with `body`."""
    return {
        "webhook-id": message_id,
        "webhook-timestamp": str(timestamp),
        "webhook-signature": _signature(secret, message_id, str(timestamp), body),
    }


def verify(
    secret: str,
    headers: Mapping[str, str],
    body: bytes,
    *,
    now: float | None = None,
    window_s: float = REPLAY_WINDOW_S,
) -> Any:
    """Return the parsed payload, or raise `WebhookVerificationError`.

    `body` must be the raw bytes as received. Within the window a delivery can still arrive twice:
    remember each `webhook-id` and ignore repeats.
    """
    given = {name.lower(): value for name, value in headers.items()}
    message_id = given.get("webhook-id", "")
    timestamp = given.get("webhook-timestamp", "")
    if not timestamp.isdecimal():
        raise WebhookVerificationError("webhook-timestamp is missing or not a number")
    age = (time.time() if now is None else now) - int(timestamp)
    if abs(age) > window_s:
        raise WebhookVerificationError("webhook-timestamp is outside the replay window")
    expected = _signature(secret, message_id, timestamp, body).encode()
    candidates = given.get("webhook-signature", "").split(" ")
    if not any(hmac.compare_digest(c.encode(), expected) for c in candidates):
        raise WebhookVerificationError("no signature matches")
    return json.loads(body)
