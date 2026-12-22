"""Mail delivery for Revive auth flows (reset / verification emails).

Stdlib only. One interface everywhere::

    send_mail(to, subject, body)

Implementations:

- :class:`DevOutboxMailer` writes one JSON file per message under an
  outbox directory (default ``data/outbox/`` next to the app root). It is
  the dev mailer: it only sends when explicitly constructed with
  ``dev_mode=True`` or when ``REVIVE_DEV_OUTBOX=1`` is in the environment,
  and raises :class:`NotConfigured` otherwise. In dev mode the body is
  written verbatim, which is how a raw reset/verify token reaches the
  developer; that is intended dev-only behavior.
- :class:`ResendMailer` and :class:`StubSmtpMailer` are real-provider
  shells: they check env presence in the constructor, raise
  :class:`NotConfigured` from ``send_mail`` unless configured, and do the
  actual delivery in a single ``_deliver`` method so tests can mock it.
  Nothing in this module ever prints or logs a credential value.

:func:`mailer_from_env` picks, in order: dev outbox, Resend, SMTP, else
raises :class:`NotConfigured`.
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

_DEFAULT_OUTBOX = Path(__file__).resolve().parent.parent / "data" / "outbox"


class NotConfigured(RuntimeError):
    """Raised when a mailer is asked to send without configuration."""


def _env_flag(env, name) -> bool:
    return str(env.get(name, "")).strip() == "1"


class DevOutboxMailer:
    """Write messages as JSON files to an outbox directory (dev only)."""

    def __init__(self, outbox_dir=None, dev_mode=False, env=None):
        self.outbox_dir = Path(outbox_dir) if outbox_dir else _DEFAULT_OUTBOX
        self.dev_mode = bool(dev_mode)
        self._env = os.environ if env is None else env

    @property
    def enabled(self) -> bool:
        return self.dev_mode or _env_flag(self._env, "REVIVE_DEV_OUTBOX")

    def send_mail(self, to, subject, body) -> str:
        """Write one JSON file and return its path as a string.

        Raises :class:`NotConfigured` when dev mode is not enabled.
        File contents: ``{"to", "subject", "body", "created_at"}``.
        """
        if not self.enabled:
            raise NotConfigured(
                "dev outbox is disabled; pass dev_mode=True or set"
                " REVIVE_DEV_OUTBOX=1"
            )
        self.outbox_dir.mkdir(parents=True, exist_ok=True)
        created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        stamp = created_at.replace(":", "").replace("-", "").replace("+", "")
        path = self.outbox_dir / f"{stamp}-{uuid.uuid4().hex[:12]}.json"
        payload = {
            "to": str(to),
            "subject": str(subject),
            "body": str(body),
            "created_at": created_at,
        }
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return str(path)


class ResendMailer:
    """Resend delivery; configured iff ``RESEND_API_KEY`` is present."""

    REQUIRED_ENV = ("RESEND_API_KEY",)

    def __init__(self, env=None, sender=None):
        self._env = os.environ if env is None else env
        self.sender = sender or self._env.get("RESEND_FROM") or "Revive <no-reply@revive.local>"

    @property
    def configured(self) -> bool:
        return all(self._env.get(name) for name in self.REQUIRED_ENV)

    def send_mail(self, to, subject, body):
        """Send via :meth:`_deliver`; raise NotConfigured when unconfigured."""
        if not self.configured:
            raise NotConfigured("Resend is not configured (RESEND_API_KEY missing)")
        return self._deliver(to, subject, body)

    def _deliver(self, to, subject, body):
        # Real network delivery lives here only, so tests mock this method
        # and never touch the network. The key is read, never printed.
        import urllib.request

        request = urllib.request.Request(
            "https://api.resend.com/emails",
            data=json.dumps(
                {"from": self.sender, "to": [str(to)],
                 "subject": str(subject), "text": str(body)}
            ).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self._env['RESEND_API_KEY']}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            return {"provider": "resend", "status": response.status, "to": str(to)}


class StubSmtpMailer:
    """SMTP delivery; configured iff ``SMTP_HOST`` is present in the env.

    Optional env: ``SMTP_PORT`` (default 587), ``SMTP_USER``,
    ``SMTP_PASSWORD``, ``SMTP_FROM``. Named a stub because delivery is one
    mockable :meth:`_deliver` method; tests replace it and never network.
    """

    REQUIRED_ENV = ("SMTP_HOST",)

    def __init__(self, env=None, sender=None):
        self._env = os.environ if env is None else env
        self.sender = sender or self._env.get("SMTP_FROM") or "no-reply@revive.local"

    @property
    def configured(self) -> bool:
        return all(self._env.get(name) for name in self.REQUIRED_ENV)

    def send_mail(self, to, subject, body):
        """Send via :meth:`_deliver`; raise NotConfigured when unconfigured."""
        if not self.configured:
            raise NotConfigured("SMTP is not configured (SMTP_HOST missing)")
        return self._deliver(to, subject, body)

    def _deliver(self, to, subject, body):
        # Real network delivery lives here only, so tests mock this method.
        # Credentials are read, never printed.
        import smtplib
        from email.message import EmailMessage

        message = EmailMessage()
        message["From"] = self.sender
        message["To"] = str(to)
        message["Subject"] = str(subject)
        message.set_content(str(body))
        host = self._env["SMTP_HOST"]
        port = int(self._env.get("SMTP_PORT") or 587)
        with smtplib.SMTP(host, port, timeout=15) as smtp:
            smtp.starttls()
            user = self._env.get("SMTP_USER")
            if user:
                smtp.login(user, self._env.get("SMTP_PASSWORD", ""))
            smtp.send_message(message)
        return {"provider": "smtp", "status": "sent", "to": str(to)}


def mailer_from_env(outbox_dir=None, env=None):
    """Build the mailer the environment configures.

    Order: ``REVIVE_DEV_OUTBOX=1`` -> :class:`DevOutboxMailer` (rooted at
    ``outbox_dir``), then ``RESEND_API_KEY`` -> :class:`ResendMailer`, then
    ``SMTP_HOST`` -> :class:`StubSmtpMailer`. Raises :class:`NotConfigured`
    when none of them is configured.
    """
    env = os.environ if env is None else env
    if _env_flag(env, "REVIVE_DEV_OUTBOX"):
        return DevOutboxMailer(outbox_dir, dev_mode=True, env=env)
    if env.get("RESEND_API_KEY"):
        return ResendMailer(env=env)
    if env.get("SMTP_HOST"):
        return StubSmtpMailer(env=env)
    raise NotConfigured(
        "no mailer configured: set REVIVE_DEV_OUTBOX=1, RESEND_API_KEY,"
        " or SMTP_HOST"
    )
