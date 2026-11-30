"""Sign-in state, roles, CSRF, rate limits and signed tokens, shared by every route."""

import collections
import functools
import re
import secrets
import threading
import time

from flask import abort, current_app, g, redirect, request, session, url_for
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

import db

ROLES = {"staff": 1, "manager": 2, "admin": 3}
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def load_user():
    g.user = None
    uid = session.get("uid")
    if uid:
        g.user = db.one("SELECT u.id, u.org_id, u.username, u.email, u.email_verified, u.name, u.role, "
                        "o.name AS org_name, o.is_demo FROM users u JOIN orgs o ON o.id = u.org_id WHERE u.id = ?",
                        (uid,))
        # Signing out everywhere: a password change bumps the session version.
        if g.user and session.get("pv") != password_version(uid):
            g.user = None
            session.clear()
    g.org = g.user["org_id"] if g.user else None


def password_version(uid):
    row = db.one("SELECT password_hash FROM users WHERE id = ?", (uid,))
    return row["password_hash"][-10:] if row else None


def sign_in(user_id):
    token = session.get("csrf")
    session.clear()  # drop anything from before sign-in
    if token:
        session["csrf"] = token
    session.permanent = True
    session["uid"] = user_id
    session["pv"] = password_version(user_id)


def check_csrf():
    if request.method == "POST":
        sent = request.form.get("_csrf") or request.headers.get("X-CSRF-Token")
        if not sent or not secrets.compare_digest(sent, session.get("csrf", "")):
            abort(400, "Your session expired. Reload the page and try again.")


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(24)
    return session["csrf"]


def can(role):
    return bool(g.get("user")) and ROLES[g.user["role"]] >= ROLES[role]


def login_required(role="staff"):
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*a, **kw):
            if not g.user:
                if request.path.startswith("/api/"):
                    abort(401)
                return redirect(url_for("login", next=request.full_path))
            if not can(role):
                abort(403, f"This needs the {role} role.")
            return fn(*a, **kw)
        return wrapper
    return deco


def is_demo():
    return bool(g.get("user")) and bool(g.user["is_demo"])


# ---------------------------------------------------------------------------
# Rate limiting (per process, per client IP)
# ---------------------------------------------------------------------------

_hits = collections.defaultdict(collections.deque)
_hits_lock = threading.Lock()


def rate_limited(bucket, limit, window_s):
    """True if this client has already made `limit` requests to `bucket` in the last `window_s` seconds."""
    if current_app.config.get("TESTING") and not current_app.config.get("TEST_RATE_LIMITS"):
        return False
    key = (bucket, request.remote_addr)
    now = time.time()
    with _hits_lock:
        q = _hits[key]
        while q and q[0] < now - window_s:
            q.popleft()
        if len(q) >= limit:
            return True
        q.append(now)
        return False


# ---------------------------------------------------------------------------
# Signed, expiring tokens for email links
# ---------------------------------------------------------------------------

def _serializer(purpose):
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt=f"stockpilot-{purpose}")


def make_token(purpose, data):
    return _serializer(purpose).dumps(data)


def read_token(purpose, token, max_age):
    """Returns the data, or None if the link is invalid or expired."""
    try:
        return _serializer(purpose).loads(token, max_age=max_age)
    except (BadSignature, SignatureExpired):
        return None


def valid_email(email):
    return bool(EMAIL_RE.match(email or "")) and len(email) <= 254


def password_problem(pw):
    if len(pw or "") < 8:
        return "Use a password of at least 8 characters."
    if len(pw) > 200:
        return "That password is too long."
    return None
