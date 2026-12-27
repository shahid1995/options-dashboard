"""Minimal pluggable email delivery boundary (F-01).

The baseline project had no email transport.  This module defines a tiny
sender interface plus a safe default (no-op) implementation so account
verification and owner-claim flows can be exercised end-to-end without a
provider.  Tests inject an in-memory recording sender; real deployments must
configure a concrete sender before verification emails can leave the system.

Security:
- Raw tokens are passed only to the configured sender; they are never logged.
- Delivery failures are logged with the error class only (no token, no body).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Protocol

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EmailMessage:
    to: str
    subject: str
    text_body: str


class EmailSender(Protocol):
    def send(self, message: EmailMessage) -> None:  # pragma: no cover - protocol
        ...


class NoopEmailSender:
    """Default sender: records nothing sensitive and sends nothing.

    Deployment limitation: until a real sender is configured, verification
    and claim tokens are not delivered to users.
    """

    def send(self, message: EmailMessage) -> None:
        logger.info(
            "Email delivery is not configured; message suppressed",
            extra={"event": "auth.email.suppressed"},
        )


_sender: EmailSender = NoopEmailSender()


def get_email_sender() -> EmailSender:
    return _sender


def set_email_sender(sender: EmailSender) -> None:
    global _sender
    _sender = sender


def reset_email_sender() -> None:
    global _sender
    _sender = NoopEmailSender()


def deliver_email(message: EmailMessage) -> bool:
    """Best-effort delivery.  Returns True when the sender accepted it."""
    try:
        _sender.send(message)
        return True
    except Exception as exc:  # pylint: disable=broad-exception-caught  # delivery boundary must fail closed without leaking secrets
        logger.error(
            "Email delivery failed: %s",
            type(exc).__name__,
            extra={"event": "auth.email.delivery_failed"},
        )
        return False


def build_action_link(token: str, purpose: str, frontend_origin: str) -> str:
    """Build the user-facing link carrying the raw token in the URL fragment."""
    route = "claim-account" if purpose == "claim_account" else "verify-email"
    return f"{frontend_origin.rstrip('/')}/{route}#token={token}"
