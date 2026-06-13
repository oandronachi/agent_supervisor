"""Progress + completion notifications.

The always-on channel is a single console line. Optionally a Windows toast and/or SMTP email can be
enabled; both are best-effort and degrade silently. CADENCE is the runner's job (it decides how
often to emit routine progress); this module only delivers what it's handed. IMMEDIATE events
(completion, deadlock, needs-human) bypass throttling and are the only ones that email.
"""

from __future__ import annotations

import subprocess
import sys
from typing import Optional

from .core import utcnow

IMMEDIATE_EVENTS = {"complete", "terminated", "deadlock", "needs-human", "blocked"}


class Notifier:
    def __init__(self, cfg):
        self.cfg = cfg

    def send(self, title: str, body: str = "", event: str = "progress") -> None:
        line = f"[{utcnow()}] {event.upper()}: {title}"
        if body:
            line += f" — {body}"
        if self.cfg.notify_console:
            print(line, flush=True)
        if self.cfg.notify_os_toast and sys.platform.startswith("win"):
            self._toast(title, body or event)
        if self.cfg.notify_email and event in IMMEDIATE_EVENTS:
            self._email(f"[agent_supervisor:{self.cfg.run_slug}] {event}: {title}", body or title)

    def progress(self, finalized: int, total: int, current: Optional[str],
                 last_lane: str, mode: str) -> None:
        """The progress line format: '<finalized>/<total> packages, current=<wp_id>,
        last lane=<pass|fail>, mode=<full|infra-degraded|degraded-review>'."""
        self.send(
            f"{finalized}/{total} packages",
            f"current={current or '-'}, last lane={last_lane}, mode={mode}",
            "progress",
        )

    # ------------------------------------------------------------------ #
    def _toast(self, title: str, body: str) -> None:  # pragma: no cover - Windows only
        ps = (
            "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications,"
            " ContentType=WindowsRuntime] > $null; "
            "$t=[Windows.UI.Notifications.ToastNotificationManager]::"
            "GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
            f"$t.GetElementsByTagName('text')[0].AppendChild($t.CreateTextNode('{title}'))>$null;"
            f"$t.GetElementsByTagName('text')[1].AppendChild($t.CreateTextNode('{body}'))>$null;"
            "$n=[Windows.UI.Notifications.ToastNotification]::new($t);"
            "[Windows.UI.Notifications.ToastNotificationManager]::"
            "CreateToastNotifier('agent_supervisor').Show($n);"
        )
        try:
            subprocess.run(["powershell", "-NoProfile", "-Command", ps], timeout=15)
        except Exception:
            pass

    def _email(self, subject: str, body: str) -> None:  # pragma: no cover - needs SMTP
        import smtplib
        from email.message import EmailMessage

        e = self.cfg.notify_email or {}
        try:
            msg = EmailMessage()
            msg["Subject"] = subject
            msg["From"] = e.get("from", e.get("user", ""))
            msg["To"] = e.get("to", "")
            msg.set_content(body)
            with smtplib.SMTP(e["smtp_host"], int(e.get("smtp_port", 587))) as s:
                s.starttls()
                if e.get("user"):
                    s.login(e["user"], e.get("password", ""))
                s.send_message(msg)
        except Exception as exc:
            print(f"[notify] email failed: {exc}", file=sys.stderr)
