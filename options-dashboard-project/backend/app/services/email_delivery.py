"""Explicit, fail-safe pluggable email delivery boundary (F-01).

The baseline project had no email transport.  This module defines a tiny
sender interface plus a safe default (no-op) implementation so account
verification and owner-claim flows can be exercised end-to-end without a
provider.  Tests inject an in-memory recording sender; real deployments must
configure a concrete sender before verification emails can leave the system.

Contracts:
- ``send`` returns an explicit :class:`EmailDeliveryResult`; a missing or
  malformed result is treated as a delivery failure, never as success.
- The default :class:`NoopEmailSender` reports ``not_configured`` and can
  never be treated as a successful delivery.
- Raw tokens are passed only to the configured sender; they are never logged.
- Delivery failures are logged with the error class only (no token, no body).
- Readiness exposes only non-sensitive status/configuration booleans.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from enum import Enum
from typing import Protocol

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EmailMessage:
    to: str
    subject: str
    text_body: str


class EmailDeliveryStatus(str, Enum):
    """Outcome of one delivery attempt."""

    ACCEPTED = "accepted"
    FAILED = "failed"
    NOT_CONFIGURED = "not_configured"


@dataclass(frozen=True)
class EmailDeliveryResult:
    """Explicit delivery outcome returned by every sender implementation."""

    accepted: bool
    status: EmailDeliveryStatus
    error_type: str | None = None


class EmailSender(Protocol):
    def send(self, message: EmailMessage) -> EmailDeliveryResult:  # pragma: no cover - protocol
        ...


class NoopEmailSender:
    """Default sender: sends nothing and never claims success.

    Deployment limitation: until a real sender is configured, verification
    and claim tokens are not delivered to users.
    """

    configured = False

    def send(self, message: EmailMessage) -> EmailDeliveryResult:
        del message  # never log the recipient or message body
        logger.info(
            "Email delivery is not configured; message suppressed",
            extra={"event": "auth.email.suppressed"},
        )
        return EmailDeliveryResult(
            accepted=False, status=EmailDeliveryStatus.NOT_CONFIGURED
        )


class _SenderRegistry:
    """Thread-safe holder for the active sender (no module globals)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sender: EmailSender = NoopEmailSender()

    def get(self) -> EmailSender:
        with self._lock:
            return self._sender

    def set(self, sender: EmailSender | None) -> None:
        if sender is None:
            raise ValueError("email sender must not be None")
        with self._lock:
            self._sender = sender

    def reset(self) -> None:
        with self._lock:
            self._sender = NoopEmailSender()


_registry = _SenderRegistry()


def get_email_sender() -> EmailSender:
    return _registry.get()


def set_email_sender(sender: EmailSender | None) -> None:
    _registry.set(sender)


def reset_email_sender() -> None:
    _registry.reset()


def get_email_delivery_readiness() -> dict[str, object]:
    """Return non-sensitive email-delivery readiness for the readiness probe.

    Never includes recipient addresses, credentials, tokens or provider keys.
    Only an explicitly configured sender is reported as configured.
    """
    sender = get_email_sender()
    configured = bool(getattr(sender, "configured", False))
    if isinstance(sender, NoopEmailSender) or not configured:
        return {"configured": False, "status": "not_configured"}
    return {"configured": True, "status": "configured"}


def deliver_email(message: EmailMessage) -> EmailDeliveryResult:
    """Attempt delivery and return an explicit, fail-safe result.

    Any raised exception, missing result, or non-accepted result is treated
    as a failed delivery.  A sender must return
    ``EmailDeliveryResult(accepted=True, status=EmailDeliveryStatus.ACCEPTED)``
    to be considered successful.
    """
    sender = get_email_sender()
    try:
        result = sender.send(message)
    except Exception as exc:  # pylint: disable=broad-exception-caught  # delivery boundary must fail closed without leaking secrets
        logger.error(
            "Email delivery failed: %s",
            type(exc).__name__,
            extra={"event": "auth.email.delivery_failed"},
        )
        return EmailDeliveryResult(
            accepted=False,
            status=EmailDeliveryStatus.FAILED,
            error_type=type(exc).__name__,
        )

    if not isinstance(result, EmailDeliveryResult):
        logger.error(
            "Email delivery failed: sender returned no explicit result",
            extra={"event": "auth.email.invalid_result"},
        )
        return EmailDeliveryResult(
            accepted=False,
            status=EmailDeliveryStatus.FAILED,
            error_type="InvalidSenderResult",
        )

    if result.accepted and result.status == EmailDeliveryStatus.ACCEPTED:
        return result

    status = (
        result.status
        if result.status != EmailDeliveryStatus.ACCEPTED
        else EmailDeliveryStatus.FAILED
    )
    if status == EmailDeliveryStatus.NOT_CONFIGURED:
        logger.error(
            "Email delivery not configured; undelivered message rejected",
            extra={"event": "auth.email.not_configured"},
        )
    else:
        logger.error(
            "Email delivery failed: %s",
            result.error_type or "sender_rejected",
            extra={"event": "auth.email.delivery_failed"},
        )
    return EmailDeliveryResult(
        accepted=False,
        status=status,
        error_type=result.error_type or "SenderRejected",
    )


def build_action_link(token: str, purpose: str, frontend_origin: str) -> str:
    """Build the user-facing link carrying the raw token in the URL fragment."""
    routes = {
        "claim_account": "claim-account",
        "password_reset": "reset-password",
    }
    route = routes.get(purpose, "verify-email")
    return f"{frontend_origin.rstrip('/')}/{route}#token={token}"
