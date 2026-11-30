import re
import time

import pytest

import app as app_module
import db
import mailer
import runner


@pytest.fixture
def outbox(monkeypatch):
    """Pretend email is configured and capture what would be sent."""
    box = []
    monkeypatch.setattr(mailer, "backend", lambda: "smtp")
    monkeypatch.setattr(mailer, "configured", lambda: True)
    monkeypatch.setattr(mailer, "send", lambda to, subject, text: box.append((to, subject, text)) or True)
    return box


def new_client():
    c = app_module.app.test_client()
    c.get("/login")
    with c.session_transaction() as s:
        c.csrf = s["csrf"]
    return c


def post(c, url, data=None, **kw):
    return c.post(url, data={**(data or {}), "_csrf": c.csrf}, **kw)


def signup(email, sample=False, company="Acme Stores"):
    c = new_client()
    data = {"name": "Pat Owner", "email": email, "company": company, "password": "correct horse 1"}
    if sample:
        data["sample"] = "1"
    r = post(c, "/signup", data)
    assert r.status_code == 302, r.data[:500]
    with c.session_transaction() as s:
        c.csrf = s["csrf"]
    return c, r


def link_in(text):
    return re.search(r"http://localhost(/\S+)", text).group(1)


def test_signup_creates_private_empty_workspace_and_verifies_email(outbox):
    c, r = signup("pat@example.com")
    assert r.headers["Location"].endswith("/start")
    u = db.one("SELECT * FROM users WHERE email = 'pat@example.com'")
    assert u["role"] == "admin" and u["email_verified"] == 0
    org = u["org_id"]
    assert org != db.demo_org_id()
    assert db.one("SELECT COUNT(*) AS n FROM products WHERE org_id = ?", (org,))["n"] == 0
    assert db.one("SELECT COUNT(*) AS n FROM locations WHERE org_id = ?", (org,))["n"] == 1
    assert c.get("/").status_code == 302  # empty workspace -> getting started
    assert c.get("/start").status_code == 200
    to, subject, text = outbox[-1]
    assert to == "pat@example.com" and "Confirm" in subject
    c.get(link_in(text))
    assert db.one("SELECT email_verified FROM users WHERE id = ?", (u["id"],))["email_verified"] == 1


def test_duplicate_email_and_weak_password_rejected():
    signup("dupe@example.com")
    c = new_client()
    r = post(c, "/signup", {"name": "X", "email": "dupe@example.com", "company": "Y", "password": "longenough1"})
    assert r.status_code == 400
    r = post(c, "/signup", {"name": "X", "email": "fresh@example.com", "company": "Y", "password": "short"})
    assert r.status_code == 400
    assert db.one("SELECT id FROM users WHERE email = 'fresh@example.com'") is None


def test_workspaces_cannot_see_or_touch_each_other():
    c, _ = signup("iso@example.com")
    org = db.one("SELECT org_id FROM users WHERE email = 'iso@example.com'")["org_id"]
    demo = db.demo_org_id()
    demo_pid = db.one("SELECT id FROM products WHERE org_id = ? LIMIT 1", (demo,))["id"]
    demo_po = db.one("SELECT id FROM purchase_orders WHERE org_id = ? LIMIT 1", (demo,))["id"]
    demo_sup = db.one("SELECT id FROM suppliers WHERE org_id = ? LIMIT 1", (demo,))["id"]
    demo_loc = db.one("SELECT id FROM locations WHERE org_id = ? LIMIT 1", (demo,))["id"]
    my_loc = db.one("SELECT id FROM locations WHERE org_id = ?", (org,))["id"]
    for url in [f"/products/{demo_pid}", f"/purchase-orders/{demo_po}", f"/suppliers/{demo_sup}/edit",
                f"/products/{demo_pid}/edit"]:
        assert c.get(url).status_code == 404, url
    assert b"Laptop" not in c.get("/products").data
    before = db.one("SELECT SUM(qty) AS q FROM stock WHERE product_id = ?", (demo_pid,))["q"]
    post(c, "/sales/new", {"location_id": my_loc, "product_id": str(demo_pid), "qty": "1"})
    post(c, "/sales/new", {"location_id": demo_loc, "product_id": str(demo_pid), "qty": "1"})
    post(c, f"/products/{demo_pid}/adjust", {"location_id": demo_loc, "counted": "0", "reason": "x"})
    post(c, f"/purchase-orders/{demo_po}/cancel")
    assert db.one("SELECT SUM(qty) AS q FROM stock WHERE product_id = ?", (demo_pid,))["q"] == before
    assert db.one("SELECT status FROM purchase_orders WHERE id = ?", (demo_po,))["status"] != "cancelled"
    # a product in my workspace can't point at someone else's supplier
    r = post(c, "/products/new", {"sku": "X1", "name": "Mine", "category": "C", "cost": "1", "price": "2",
                                  "reorder_level": "1", "primary_supplier_id": str(demo_sup)})
    assert db.one("SELECT id FROM products WHERE org_id = ? AND sku = 'X1'", (org,)) is None
    demo_run = runner.create_run({"crash": "none"}, None, demo)
    assert c.get(f"/api/runs/{demo_run}").status_code == 404
    assert c.get(f"/api/runs/{demo_run}/stream").status_code == 404
    assert post(c, f"/api/runs/{demo_run}/resume").status_code in (403, 404, 409)


def test_new_product_with_opening_stock_and_csv_import():
    c, _ = signup("data@example.com")
    org = db.one("SELECT org_id FROM users WHERE email = 'data@example.com'")["org_id"]
    loc = db.one("SELECT id FROM locations WHERE org_id = ?", (org,))["id"]
    r = post(c, "/products/new", {"sku": "abc-1", "name": "Blue mug", "category": "Kitchen", "cost": "2",
                                  "price": "6", "reorder_level": "5", "opening_stock": "40", "opening_location": loc})
    assert r.status_code == 302
    pid = db.one("SELECT id FROM products WHERE org_id = ? AND sku = 'ABC-1'", (org,))["id"]
    assert db.one("SELECT qty FROM stock WHERE product_id = ?", (pid,))["qty"] == 40
    import io
    csv_ok = "sku,name,category,cost,price,reorder_level,opening_stock\nABC-2,Red mug,Kitchen,2,6,5,12\n"
    post(c, "/products/import", {"file": (io.BytesIO(csv_ok.encode()), "p.csv")})
    p2 = db.one("SELECT id FROM products WHERE org_id = ? AND sku = 'ABC-2'", (org,))
    assert db.one("SELECT qty FROM stock WHERE product_id = ?", (p2["id"],))["qty"] == 12
    # the same SKU can exist in another workspace
    assert db.one("SELECT COUNT(*) AS n FROM products WHERE sku = 'ABC-1'")["n"] == 1
    c2, _ = signup("data2@example.com")
    post(c2, "/products/new", {"sku": "abc-1", "name": "Other mug", "category": "K", "cost": "1", "price": "2",
                               "reorder_level": "1"})
    assert db.one("SELECT COUNT(*) AS n FROM products WHERE sku = 'ABC-1'")["n"] == 2


def test_password_reset_link_works_once(outbox):
    c, _ = signup("reset@example.com")
    anon = new_client()
    post(anon, "/forgot", {"email": "reset@example.com"})
    post(anon, "/forgot", {"email": "nobody@example.com"})  # same response, no email
    mails = [m for m in outbox if "Reset" in m[1]]
    assert len(mails) == 1
    link = link_in(mails[0][2])
    assert anon.get(link).status_code == 200
    r = post(anon, link, {"password": "brand new pass", "confirm": "brand new pass"})
    assert r.status_code == 302
    assert c.get("/settings").status_code == 302  # the old session was signed out by the password change
    assert anon.get(link).status_code == 302  # used link is dead
    again = new_client()
    r = post(again, "/login", {"username": "reset@example.com", "password": "brand new pass"})
    assert r.status_code == 302 and r.headers["Location"] == "/"


def test_invite_teammate(outbox):
    c, _ = signup("boss@example.com")
    org = db.one("SELECT org_id FROM users WHERE email = 'boss@example.com'")["org_id"]
    post(c, "/users", {"email": "helper@example.com", "role": "staff"})
    to, subject, text = [m for m in outbox if m[0] == "helper@example.com"][-1]
    link = link_in(text)
    guest = new_client()
    assert b"Join Acme Stores" in guest.get(link).data
    r = post(guest, link, {"name": "Hal Helper", "password": "helper pass 1"})
    assert r.status_code == 302
    u = db.one("SELECT * FROM users WHERE email = 'helper@example.com'")
    assert u["org_id"] == org and u["role"] == "staff" and u["email_verified"] == 1
    assert guest.get("/users").status_code == 403  # staff can't manage the team
    other = new_client()
    assert other.get(link).status_code == 302  # invite already used


def test_demo_is_protected():
    demo = new_client()
    post(demo, "/login", {"username": "admin", "password": "admin123"})
    with demo.session_transaction() as s:
        demo.csrf = s["csrf"]
    post(demo, "/users", {"email": "spam@example.com", "role": "staff"})
    assert db.one("SELECT id FROM invites WHERE email = 'spam@example.com'") is None
    c, _ = signup("noreset@example.com")
    assert post(c, "/admin/reset").status_code == 403


def test_sample_workspace_planner_only_touches_its_own_data():
    c, r = signup("sample@example.com", sample=True)
    org = db.one("SELECT org_id FROM users WHERE email = 'sample@example.com'")["org_id"]
    assert db.one("SELECT COUNT(*) AS n FROM products WHERE org_id = ?", (org,))["n"] == 14
    r = c.post("/api/runs", json={}, headers={"X-CSRF-Token": c.csrf})
    rid = r.get_json()["id"]
    end = time.time() + 60
    while db.one("SELECT status FROM runs WHERE id = ?", (rid,))["status"] not in ("succeeded", "failed"):
        assert time.time() < end
        time.sleep(0.1)
    assert db.one("SELECT status FROM runs WHERE id = ?", (rid,))["status"] == "succeeded"
    pos = db.query("SELECT org_id FROM purchase_orders WHERE run_id = ?", (rid,))
    assert pos and all(p["org_id"] == org for p in pos)
    lines = db.query("SELECT p.org_id FROM po_lines l JOIN purchase_orders o ON o.id = l.po_id "
                     "JOIN products p ON p.id = l.product_id WHERE o.run_id = ?", (rid,))
    assert lines and all(x["org_id"] == org for x in lines)
    assert db.one("SELECT COUNT(*) AS n FROM purchase_orders WHERE org_id = ? AND run_id = ?",
                  (db.demo_org_id(), rid))["n"] == 0


def test_login_is_rate_limited():
    app_module.app.config["TEST_RATE_LIMITS"] = True
    try:
        c = new_client()
        codes = [post(c, "/login", {"username": "admin", "password": "wrong"}).status_code for _ in range(12)]
        assert 429 in codes
    finally:
        app_module.app.config["TEST_RATE_LIMITS"] = False
        import auth
        auth._hits.clear()
