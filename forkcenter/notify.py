"""Optional notifications (webhook and/or e-mail).

Why this exists: GitHub does not notify you about your own activity. If the
token (FC_TOKEN) belongs to the same account that is @mentioned in the pull
request, GitHub will not send that account a notification. Use a separate bot
account for the token, or configure one of the channels below.

Configured through secrets (all optional):
  FC_WEBHOOK_URL, FC_WEBHOOK_KIND (slack | discord | teams | generic)
  FC_SMTP_HOST, FC_SMTP_PORT, FC_SMTP_USER, FC_SMTP_PASSWORD, FC_MAIL_FROM, FC_MAIL_TO
"""
from __future__ import annotations

import json
import os
import smtplib
import ssl
import urllib.request
from email.message import EmailMessage

from . import log


class Notifier:
    def __init__(self, webhook_url: str = "", kind: str = "generic", smtp: dict | None = None):
        self.webhook_url = webhook_url
        self.kind = (kind or "generic").lower()
        self.smtp = smtp or {}

    @classmethod
    def from_env(cls) -> "Notifier":
        smtp = {}
        if os.environ.get("FC_SMTP_HOST") and os.environ.get("FC_MAIL_TO"):
            smtp = {
                "host": os.environ["FC_SMTP_HOST"],
                "port": int(os.environ.get("FC_SMTP_PORT") or 587),
                "user": os.environ.get("FC_SMTP_USER", ""),
                "password": os.environ.get("FC_SMTP_PASSWORD", ""),
                "from": os.environ.get("FC_MAIL_FROM") or os.environ.get("FC_SMTP_USER", ""),
                "to": os.environ["FC_MAIL_TO"],
            }
        return cls(os.environ.get("FC_WEBHOOK_URL", ""), os.environ.get("FC_WEBHOOK_KIND", "generic"), smtp)

    @property
    def enabled(self) -> bool:
        return bool(self.webhook_url or self.smtp)

    def send(self, title: str, text: str, link: str | None = None) -> None:
        if self.webhook_url:
            try:
                self._webhook(title, text, link)
            except Exception as exc:  # notifications must never break a sync
                log.warn(f"Webhook notification failed: {exc}")
        if self.smtp:
            try:
                self._mail(title, text, link)
            except Exception as exc:
                log.warn(f"E-mail notification failed: {exc}")

    def _webhook(self, title: str, text: str, link: str | None) -> None:
        full = f"{text}\n{link}" if link else text
        if self.kind == "slack":
            payload = {"text": f"*{title}*\n{full}"}
        elif self.kind == "discord":
            payload = {"content": f"**{title}**\n{full}"[:1900]}
        elif self.kind == "teams":
            body = [{"type": "TextBlock", "text": title, "weight": "Bolder", "wrap": True},
                    {"type": "TextBlock", "text": text, "wrap": True}]
            card = {"type": "AdaptiveCard", "version": "1.4",
                    "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "body": body}
            if link:
                card["actions"] = [{"type": "Action.OpenUrl", "title": "Open on GitHub", "url": link}]
            payload = {"type": "message", "attachments": [
                {"contentType": "application/vnd.microsoft.card.adaptive", "content": card}]}
        else:
            payload = {"title": title, "text": text, "url": link}
        req = urllib.request.Request(self.webhook_url, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=30):
            pass

    def _mail(self, title: str, text: str, link: str | None) -> None:
        msg = EmailMessage()
        msg["Subject"] = title
        msg["From"] = self.smtp["from"]
        msg["To"] = self.smtp["to"]
        msg.set_content(f"{text}\n\n{link or ''}".strip())
        port = self.smtp["port"]
        if port == 465:
            server = smtplib.SMTP_SSL(self.smtp["host"], port, context=ssl.create_default_context(), timeout=30)
        else:
            server = smtplib.SMTP(self.smtp["host"], port, timeout=30)
            server.starttls(context=ssl.create_default_context())
        with server:
            if self.smtp.get("user"):
                server.login(self.smtp["user"], self.smtp["password"])
            server.send_message(msg)
