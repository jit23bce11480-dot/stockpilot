"""Outgoing email.

Configure ONE of these (as environment variables on your host):

* Brevo (free plan, works on hosts that block SMTP ports, such as Render's free tier):
    BREVO_API_KEY, MAIL_FROM            (MAIL_FROM must be a sender verified in Brevo)
* Any SMTP server (Gmail with an app password, Outlook, Mailgun, ...):
    SMTP_HOST, SMTP_PORT (default 587), SMTP_USER, SMTP_PASSWORD, MAIL_FROM

With neither set, emails aren't sent: they're printed to the server log, and
features that need email (verification, invites) degrade gracefully.
"""

import json
import os
import smtplib
import ssl
import threading
import urllib.request
from email.message import EmailMessage

SENT = []          # last few messages, for tests and debugging
_sent_lock = threading.Lock()


def _from():
    return os.environ.get("MAIL_FROM", "")


def backend():
    if os.environ.get("BREVO_API_KEY") and _from():
        return "brevo"
    if os.environ.get("SMTP_HOST") and _from():
        return "smtp"
    return None


def configured():
    return backend() is not None


class MailError(Exception):
    pass


def send(to, subject, text):
    """Send a plain-text email. Returns True if handed to a provider, False if only logged."""
    with _sent_lock:
        SENT.append({"to": to, "subject": subject, "text": text})
        del SENT[:-50]
    kind = backend()
    if kind is None:
        print(f"[mail not configured] To: {to} | {subject}\n{text}\n", flush=True)
        return False
    try:
        if kind == "brevo":
            name, _, addr = _from().rpartition(" ")
            sender = {"email": addr.strip("<>"), "name": name or "StockPilot"} if "<" in _from() else {"email": _from()}
            req = urllib.request.Request(
                "https://api.brevo.com/v3/smtp/email",
                data=json.dumps({"sender": sender, "to": [{"email": to}], "subject": subject,
                                 "textContent": text}).encode(),
                headers={"api-key": os.environ["BREVO_API_KEY"], "Content-Type": "application/json",
                         "Accept": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=15) as r:
                if r.status >= 300:
                    raise MailError(f"Brevo answered {r.status}")
        else:
            msg = EmailMessage()
            msg["From"], msg["To"], msg["Subject"] = _from(), to, subject
            msg.set_content(text)
            port = int(os.environ.get("SMTP_PORT", "587"))
            ctx = ssl.create_default_context()
            if port == 465:
                with smtplib.SMTP_SSL(os.environ["SMTP_HOST"], port, timeout=15, context=ctx) as s:
                    s.login(os.environ.get("SMTP_USER", ""), os.environ.get("SMTP_PASSWORD", ""))
                    s.send_message(msg)
            else:
                with smtplib.SMTP(os.environ["SMTP_HOST"], port, timeout=15) as s:
                    s.starttls(context=ctx)
                    if os.environ.get("SMTP_USER"):
                        s.login(os.environ["SMTP_USER"], os.environ.get("SMTP_PASSWORD", ""))
                    s.send_message(msg)
    except MailError:
        raise
    except Exception as e:  # network, auth, provider errors
        print(f"[mail error] {type(e).__name__}: {e}", flush=True)
        raise MailError("The email couldn't be sent. Check the mail settings on the server.") from e
    return True
