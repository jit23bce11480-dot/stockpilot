"""Accounts: sign-up, sign-in, email verification, password reset, invites, settings and users.

Each sign-up creates a new workspace (org) with the new user as its admin. Admins
invite teammates by email; an invite link lets them pick a name and password and
join that workspace with the role the admin chose.
"""

import secrets
import time

from flask import abort, flash, g, redirect, render_template, request, url_for
from werkzeug.security import check_password_hash, generate_password_hash

import db
import mailer
from auth import (ROLES, can, is_demo, login_required, make_token, password_problem, rate_limited, read_token,
                  sign_in, valid_email)

VERIFY_MAX_AGE = 3 * 86400
RESET_MAX_AGE = 3600
INVITE_MAX_AGE = 7 * 86400


def _link(endpoint, **kw):
    return url_for(endpoint, _external=True, **kw)


def send_verification(user):
    if not user["email"] or not mailer.configured():
        return False
    token = make_token("verify", {"uid": user["id"], "email": user["email"]})
    mailer.send(user["email"], "Confirm your StockPilot email",
                f"Hi {user['name']},\n\nConfirm your email address by opening this link:\n\n"
                f"{_link('verify_email', token=token)}\n\nThe link works for 3 days. "
                "If you didn't sign up for StockPilot, ignore this email.\n")
    return True


def register(app):

    # ------------------------------------------------------------------ sign in / out

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if g.user:
            return redirect(url_for("dashboard"))
        if request.method == "POST":
            if rate_limited("login", 10, 300):
                flash("Too many sign-in attempts. Wait a few minutes and try again.", "error")
                return render_template("login.html", demo=db.DEMO_USERS), 429
            ident = request.form.get("username", "").strip().lower()
            u = db.one("SELECT * FROM users WHERE username = ? OR email = ?", (ident, ident))
            if u and check_password_hash(u["password_hash"], request.form.get("password", "")):
                sign_in(u["id"])
                nxt = request.args.get("next") or "/"
                return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else "/")
            flash("Wrong email/username or password.", "error")
        return render_template("login.html", demo=db.DEMO_USERS)

    @app.post("/logout")
    def logout():
        from flask import session
        session.clear()
        return redirect(url_for("login"))

    # ------------------------------------------------------------------ sign up

    @app.route("/signup", methods=["GET", "POST"])
    def signup():
        if g.user:
            return redirect(url_for("dashboard"))
        f = request.form
        if request.method == "POST":
            name, email = f.get("name", "").strip()[:80], f.get("email", "").strip().lower()
            company, pw = f.get("company", "").strip()[:80], f.get("password", "")
            problem = (None if name else "Enter your name.") or \
                      (None if valid_email(email) else "Enter a valid email address.") or \
                      (None if company else "Enter your company or store name.") or password_problem(pw)
            if not problem and rate_limited("signup", 5, 3600):
                problem = "Too many sign-ups from your network. Try again later."
            if not problem and db.one("SELECT id FROM users WHERE email = ? OR username = ?", (email, email)):
                problem = "There's already an account with that email. Sign in, or reset your password."
            if problem:
                flash(problem, "error")
                return render_template("signup.html", f=f), 400
            with db.tx() as c:
                org = c.one("INSERT INTO orgs (name, created_at) VALUES (?, ?) RETURNING id",
                            (company, time.time()))["id"]
                uid = c.one("INSERT INTO users (org_id, username, email, email_verified, name, password_hash, role, "
                            "created_at) VALUES (?, ?, ?, 0, ?, ?, 'admin', ?) RETURNING id",
                            (org, email, email, name, generate_password_hash(pw), time.time()))["id"]
                if f.get("sample"):
                    db.seed_sample_data(c, org, uid)
                else:
                    c.execute("INSERT INTO locations (org_id, code, name) VALUES (?, 'MAIN', 'Main location')", (org,))
                db.audit(c, org, uid, "create", "workspace", org, company)
            sign_in(uid)
            user = db.one("SELECT * FROM users WHERE id = ?", (uid,))
            try:
                sent = send_verification(user)
            except mailer.MailError:
                sent = False
            flash(f"Welcome to StockPilot, {name.split()[0]}!" +
                  (f" We sent a confirmation link to {email}." if sent else ""), "ok")
            return redirect(url_for("dashboard") if f.get("sample") else url_for("getting_started"))
        return render_template("signup.html", f={})

    @app.get("/start")
    @login_required()
    def getting_started():
        counts = db.one("SELECT (SELECT COUNT(*) FROM products WHERE org_id = ?) AS products, "
                        "(SELECT COUNT(*) FROM suppliers WHERE org_id = ?) AS suppliers, "
                        "(SELECT COUNT(*) FROM locations WHERE org_id = ?) AS locations, "
                        "(SELECT COUNT(*) FROM users WHERE org_id = ?) AS users",
                        (g.org, g.org, g.org, g.org))
        return render_template("start.html", counts=counts)

    @app.post("/start/sample-data")
    @login_required("admin")
    def load_sample_data():
        if db.one("SELECT COUNT(*) AS n FROM products WHERE org_id = ?", (g.org,))["n"]:
            flash("Sample data can only be added to an empty workspace.", "error")
            return redirect(url_for("getting_started"))
        with db.tx() as c:
            # The blank workspace's starter location is replaced by the sample business's two.
            c.execute("DELETE FROM locations WHERE org_id = ? AND id NOT IN (SELECT location_id FROM stock) "
                      "AND id NOT IN (SELECT location_id FROM purchase_orders) AND id NOT IN (SELECT location_id "
                      "FROM sales)", (g.org,))
            db.seed_sample_data(c, g.org, g.user["id"])
        flash("Sample data added: 14 products, 10 suppliers, 2 locations and 90 days of sales.", "ok")
        return redirect(url_for("dashboard"))

    # ------------------------------------------------------------------ email verification

    @app.get("/verify/<token>")
    def verify_email(token):
        data = read_token("verify", token, VERIFY_MAX_AGE)
        user = data and db.one("SELECT * FROM users WHERE id = ? AND email = ?", (data["uid"], data["email"]))
        if not user:
            flash("That confirmation link is invalid or has expired. Sign in and request a new one.", "error")
        else:
            db.execute("UPDATE users SET email_verified = 1 WHERE id = ?", (user["id"],))
            flash("Email confirmed. Thanks!", "ok")
        return redirect(url_for("dashboard") if g.user else url_for("login"))

    @app.post("/verify/resend")
    @login_required()
    def resend_verification():
        if rate_limited("verify", 3, 3600):
            flash("We've sent a few already. Check your spam folder, or try again in an hour.", "error")
        else:
            try:
                ok = send_verification(db.one("SELECT * FROM users WHERE id = ?", (g.user["id"],)))
                flash("Sent. Check your inbox." if ok else "Email isn't set up on this server.", "ok" if ok else "error")
            except mailer.MailError as e:
                flash(str(e), "error")
        return redirect(request.referrer or url_for("dashboard"))

    # ------------------------------------------------------------------ password reset

    @app.route("/forgot", methods=["GET", "POST"])
    def forgot():
        if request.method == "POST":
            email = request.form.get("email", "").strip().lower()
            if not mailer.configured():
                flash("Password reset by email isn't set up on this server. Ask your workspace admin to set a "
                      "new password for you.", "error")
            elif rate_limited("forgot", 5, 3600):
                flash("Too many requests. Try again later.", "error")
            else:
                u = db.one("SELECT * FROM users WHERE email = ?", (email,))
                if u:
                    token = make_token("reset", {"uid": u["id"], "pv": u["password_hash"][-10:]})
                    try:
                        mailer.send(u["email"], "Reset your StockPilot password",
                                    f"Hi {u['name']},\n\nSomeone (hopefully you) asked to reset your password. "
                                    f"Choose a new one here:\n\n{_link('reset_password', token=token)}\n\n"
                                    "The link works for 1 hour and only once. If you didn't ask for this, "
                                    "ignore this email; your password hasn't changed.\n")
                    except mailer.MailError:
                        pass  # same response either way, so the page doesn't reveal who has an account
                flash("If that email has an account, a reset link is on its way.", "ok")
                return redirect(url_for("login"))
        return render_template("forgot.html")

    @app.route("/reset/<token>", methods=["GET", "POST"])
    def reset_password(token):
        data = read_token("reset", token, RESET_MAX_AGE)
        u = data and db.one("SELECT * FROM users WHERE id = ?", (data["uid"],))
        # The token carries a fingerprint of the old password hash, so it dies once used.
        if not u or u["password_hash"][-10:] != data["pv"]:
            flash("That reset link is invalid, expired or already used. Request a new one.", "error")
            return redirect(url_for("forgot"))
        if request.method == "POST":
            pw = request.form.get("password", "")
            problem = password_problem(pw) or (None if pw == request.form.get("confirm") else "The passwords don't match.")
            if problem:
                flash(problem, "error")
            else:
                with db.tx() as c:
                    c.execute("UPDATE users SET password_hash = ?, email_verified = 1 WHERE id = ?",
                              (generate_password_hash(pw), u["id"]))
                    db.audit(c, u["org_id"], u["id"], "reset_password", "user", u["id"])
                sign_in(u["id"])
                flash("Password changed. You're signed in.", "ok")
                return redirect(url_for("dashboard"))
        return render_template("reset.html", u=u)

    # ------------------------------------------------------------------ invites

    @app.route("/invite/<token>", methods=["GET", "POST"])
    def accept_invite(token):
        data = read_token("invite", token, INVITE_MAX_AGE)
        inv = data and db.one("SELECT i.*, o.name AS org_name FROM invites i JOIN orgs o ON o.id = i.org_id "
                              "WHERE i.nonce = ? AND i.accepted_at IS NULL", (data["n"],))
        if not inv:
            flash("That invite link is invalid, expired or already used. Ask for a new one.", "error")
            return redirect(url_for("login"))
        if request.method == "POST":
            name, pw = request.form.get("name", "").strip()[:80], request.form.get("password", "")
            problem = (None if name else "Enter your name.") or password_problem(pw)
            if not problem and db.one("SELECT id FROM users WHERE email = ? OR username = ?", (inv["email"], inv["email"])):
                problem = "There's already an account with this email. Sign in with it instead."
            if problem:
                flash(problem, "error")
            else:
                with db.tx() as c:
                    if c.execute("UPDATE invites SET accepted_at = ? WHERE id = ? AND accepted_at IS NULL",
                                 (time.time(), inv["id"])) == 0:
                        abort(409, "This invite was just used.")
                    uid = c.one("INSERT INTO users (org_id, username, email, email_verified, name, password_hash, "
                                "role, created_at) VALUES (?, ?, ?, 1, ?, ?, ?, ?) RETURNING id",
                                (inv["org_id"], inv["email"], inv["email"], name, generate_password_hash(pw),
                                 inv["role"], time.time()))["id"]
                    db.audit(c, inv["org_id"], uid, "joined", "user", uid, inv["role"])
                sign_in(uid)
                flash(f"Welcome to {inv['org_name']}!", "ok")
                return redirect(url_for("dashboard"))
        return render_template("invite.html", inv=inv)

    # ------------------------------------------------------------------ settings

    @app.route("/settings", methods=["GET", "POST"])
    @login_required()
    def settings():
        if request.method == "POST":
            action = request.form.get("action")
            f = request.form
            if action == "profile":
                name = f.get("name", "").strip()[:80]
                if not name:
                    flash("Name can't be empty.", "error")
                elif is_demo():
                    flash("The shared demo accounts can't be changed. Sign up for your own workspace.", "error")
                else:
                    db.execute("UPDATE users SET name = ? WHERE id = ?", (name, g.user["id"]))
                    flash("Saved.", "ok")
            elif action == "password":
                u = db.one("SELECT * FROM users WHERE id = ?", (g.user["id"],))
                problem = (None if check_password_hash(u["password_hash"], f.get("current", ""))
                           else "Your current password is wrong.") or password_problem(f.get("new", ""))
                if is_demo():
                    problem = "The shared demo accounts can't be changed. Sign up for your own workspace."
                if problem:
                    flash(problem, "error")
                else:
                    with db.tx() as c:
                        c.execute("UPDATE users SET password_hash = ? WHERE id = ?",
                                  (generate_password_hash(f["new"]), u["id"]))
                        db.audit(c, g.org, u["id"], "change_password", "user", u["id"])
                    sign_in(u["id"])  # other sessions of this user are now signed out
                    flash("Password changed. Other devices have been signed out.", "ok")
            elif action == "workspace" and can("admin"):
                name = f.get("org_name", "").strip()[:80]
                if name and not is_demo():
                    db.execute("UPDATE orgs SET name = ? WHERE id = ?", (name, g.org))
                    flash("Workspace renamed.", "ok")
            elif action == "location" and can("manager"):
                code = f.get("code", "").strip().upper()[:12]
                lname = f.get("loc_name", "").strip()[:80]
                loc_id = f.get("loc_id")
                if not code or not lname:
                    flash("A location needs a short code and a name.", "error")
                elif db.one("SELECT id FROM locations WHERE org_id = ? AND code = ? AND id <> ?",
                            (g.org, code, int(loc_id or 0))):
                    flash(f"Code {code} is already used.", "error")
                else:
                    with db.tx() as c:
                        if loc_id:
                            c.execute("UPDATE locations SET code = ?, name = ? WHERE id = ? AND org_id = ?",
                                      (code, lname, int(loc_id), g.org))
                        else:
                            c.execute("INSERT INTO locations (org_id, code, name) VALUES (?, ?, ?)", (g.org, code, lname))
                        db.audit(c, g.org, g.user["id"], "update" if loc_id else "create", "location", None, code)
                    flash("Location saved.", "ok")
            return redirect(url_for("settings"))
        locations = db.query("SELECT l.*, (SELECT COALESCE(SUM(qty), 0) FROM stock s WHERE s.location_id = l.id) AS units "
                             "FROM locations l WHERE l.org_id = ? ORDER BY l.id", (g.org,))
        return render_template("settings.html", locations=locations, mail_backend=mailer.backend())

    # ------------------------------------------------------------------ users & invites

    @app.route("/users", methods=["GET", "POST"])
    @login_required("admin")
    def users():
        if request.method == "POST":
            f = request.form
            email, role = f.get("email", "").strip().lower(), f.get("role")
            if is_demo():
                flash("Invites are turned off in the shared demo. Sign up for your own workspace to invite your team.",
                      "error")
            elif role not in ROLES or not valid_email(email):
                flash("Enter a valid email and pick a role.", "error")
            elif db.one("SELECT id FROM users WHERE email = ? OR username = ?", (email, email)):
                flash("That email already has a StockPilot account.", "error")
            elif rate_limited("invite", 20, 3600):
                flash("Too many invites in the last hour. Try again later.", "error")
            else:
                nonce = secrets.token_urlsafe(16)
                with db.tx() as c:
                    c.execute("INSERT INTO invites (org_id, email, role, nonce, invited_by, created_at) "
                              "VALUES (?, ?, ?, ?, ?, ?)", (g.org, email, role, nonce, g.user["id"], time.time()))
                    db.audit(c, g.org, g.user["id"], "invite", "user", None, f"{email} as {role}")
                link = _link("accept_invite", token=make_token("invite", {"n": nonce}))
                try:
                    sent = mailer.send(email, f"{g.user['name']} invited you to {g.user['org_name']} on StockPilot",
                                       f"Hi,\n\n{g.user['name']} invited you to join {g.user['org_name']} on "
                                       f"StockPilot as a {role}.\n\nAccept the invite and choose your password here:"
                                       f"\n\n{link}\n\nThe link works for 7 days.\n")
                except mailer.MailError as e:
                    sent = False
                    flash(str(e), "error")
                if sent:
                    flash(f"Invite emailed to {email}.", "ok")
                else:
                    flash(f"Invite created. Email isn't set up on this server, so send {email} this link yourself "
                          f"(valid 7 days): {link}", "ok")
            return redirect(url_for("users"))
        rows = db.query("SELECT id, username, email, email_verified, name, role FROM users WHERE org_id = ? ORDER BY id",
                        (g.org,))
        invites = db.query("SELECT * FROM invites WHERE org_id = ? AND accepted_at IS NULL AND created_at > ? "
                           "ORDER BY id DESC", (g.org, time.time() - INVITE_MAX_AGE))
        return render_template("users.html", rows=rows, invites=invites, mail_on=mailer.configured())

    def _member(uid):
        u = db.one("SELECT * FROM users WHERE id = ? AND org_id = ?", (uid, g.org))
        if not u:
            abort(404)
        if u["id"] == g.user["id"]:
            flash("Use Settings to change your own account.", "error")
            return None
        if is_demo():
            flash("Demo accounts can't be changed.", "error")
            return None
        return u

    @app.post("/users/<int:uid>/role")
    @login_required("admin")
    def user_role(uid):
        u, role = _member(uid), request.form.get("role")
        if u and role in ROLES:
            with db.tx() as c:
                c.execute("UPDATE users SET role = ? WHERE id = ?", (role, uid))
                db.audit(c, g.org, g.user["id"], "role", "user", uid, role)
            flash("Role updated.", "ok")
        return redirect(url_for("users"))

    @app.post("/users/<int:uid>/password")
    @login_required("admin")
    def user_password(uid):
        u, pw = _member(uid), request.form.get("password", "")
        if u:
            problem = password_problem(pw)
            if problem:
                flash(problem, "error")
            else:
                with db.tx() as c:
                    c.execute("UPDATE users SET password_hash = ? WHERE id = ?", (generate_password_hash(pw), uid))
                    db.audit(c, g.org, g.user["id"], "set_password", "user", uid)
                flash(f"New password set for {u['name']}. Their other sessions are signed out.", "ok")
        return redirect(url_for("users"))

    @app.post("/users/<int:uid>/remove")
    @login_required("admin")
    def user_remove(uid):
        u = _member(uid)
        if u:
            with db.tx() as c:
                c.execute("DELETE FROM users WHERE id = ?", (uid,))
                db.audit(c, g.org, g.user["id"], "remove", "user", uid, u["email"] or u["username"])
            flash(f"{u['name']} no longer has access.", "ok")
        return redirect(url_for("users"))

    @app.post("/invites/<int:iid>/revoke")
    @login_required("admin")
    def invite_revoke(iid):
        db.execute("DELETE FROM invites WHERE id = ? AND org_id = ? AND accepted_at IS NULL", (iid, g.org))
        flash("Invite cancelled.", "ok")
        return redirect(url_for("users"))

    @app.post("/admin/reset")
    @login_required("admin")
    def reset_demo():
        if not is_demo():
            abort(403, "Only the shared demo workspace can be reset.")
        db.reset_demo()
        from flask import session
        session.clear()
        flash("Demo data reset. Sign in again.", "ok")
        return redirect(url_for("login"))
