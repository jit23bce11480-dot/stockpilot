import csv
import functools
import io
import json
import os
import secrets
import time

from flask import (Flask, Response, abort, flash, g, jsonify, redirect, render_template, request,
                   session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

import db
import inventory
import pipeline
import runner
from inventory import InventoryError

APP_NAME = "StockPilot"
ROLES = {"staff": 1, "manager": 2, "admin": 3}

app = Flask(__name__)
app.config.update(
    SECRET_KEY=os.environ.get("SESSION_SECRET") or os.environ.get("SECRET_KEY") or secrets.token_hex(32),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=7 * 86400,
)

db.init()
runner.start_reaper()  # also resumes planner runs a previous process left unfinished


# ---------------------------------------------------------------------------
# Auth, roles, CSRF
# ---------------------------------------------------------------------------

@app.before_request
def load_user():
    g.user = None
    if session.get("uid"):
        g.user = db.one("SELECT id, username, name, role FROM users WHERE id = ?", (session["uid"],))
    if request.method == "POST":
        sent = request.form.get("_csrf") or request.headers.get("X-CSRF-Token")
        if not sent or not secrets.compare_digest(sent, session.get("csrf", "")):
            abort(400, "Your session expired. Reload the page and try again.")


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(24)
    return session["csrf"]


def can(role):
    return bool(g.user) and ROLES[g.user["role"]] >= ROLES[role]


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


@app.context_processor
def globals_():
    return {"csrf_token": csrf_token, "can": can, "APP_NAME": APP_NAME, "user": g.get("user"),
            "po_no": lambda i: f"PO-{i:05d}", "so_no": lambda i: f"SO-{i:05d}"}


@app.template_filter("money")
def money(v):
    return f"${(v or 0):,.2f}"


@app.template_filter("ago")
def ago(ts):
    if not ts:
        return "—"
    d = time.time() - ts
    if d < 0:
        d = -d
        return "in " + (f"{int(d // 86400)}d" if d >= 86400 else f"{int(d // 3600)}h")
    if d < 60:
        return "just now"
    if d < 3600:
        return f"{int(d // 60)}m ago"
    if d < 86400:
        return f"{int(d // 3600)}h ago"
    return f"{int(d // 86400)}d ago"


@app.template_filter("date")
def date(ts):
    return time.strftime("%b %d, %Y", time.localtime(ts)) if ts else "—"


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        u = db.one("SELECT * FROM users WHERE username = ?", (request.form.get("username", "").strip().lower(),))
        if u and check_password_hash(u["password_hash"], request.form.get("password", "")):
            token = session.get("csrf")
            session.clear()  # drop anything from before sign-in
            if token:
                session["csrf"] = token
            session.permanent = True
            session["uid"] = u["id"]
            nxt = request.args.get("next") or "/"
            return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else "/")
        flash("Wrong username or password.", "error")
    return render_template("login.html", demo=db.DEMO_USERS)


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


def back(default):
    ref = request.form.get("_next") or default
    return redirect(ref if ref.startswith("/") and not ref.startswith("//") else default)


def run_action(fn, success, default_url):
    """Run a domain action; show business-rule errors to the user instead of a 500."""
    try:
        result = fn()
        if success:
            flash(success(result) if callable(success) else success, "ok")
    except InventoryError as e:
        flash(str(e), "error")
    return back(default_url)


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------

@app.get("/")
@login_required()
def dashboard():
    now = time.time()
    with db.tx() as c:
        products = inventory.product_rows(c)
        sales = c.query("SELECT m.ts, -m.qty_delta AS qty, p.price FROM movements m JOIN products p "
                        "ON p.id = m.product_id WHERE m.kind = 'sale' AND m.ts >= ?", (now - 30 * 86400,))
        open_pos = c.one("SELECT COUNT(DISTINCT o.id) AS n, COALESCE(SUM((l.qty - l.received_qty) * l.unit_cost), 0) AS v "
                         "FROM purchase_orders o JOIN po_lines l ON l.po_id = o.id WHERE o.status IN ('sent', 'partial')")
        drafts = c.one("SELECT COUNT(*) AS n FROM purchase_orders WHERE status = 'draft'")["n"]
        late = c.query("SELECT o.id, o.expected_at, s.name AS supplier FROM purchase_orders o JOIN suppliers s "
                       "ON s.id = o.supplier_id WHERE o.status IN ('sent', 'partial') AND o.expected_at < ?", (now,))
        activity = c.query("SELECT a.*, u.name AS user_name FROM audit_log a LEFT JOIN users u ON u.id = a.user_id "
                           "ORDER BY a.id DESC LIMIT 8")
    days = [0.0] * 30
    units = [0] * 30
    for s in sales:
        i = 29 - min(29, int((now - s["ts"]) // 86400))
        days[i] += s["qty"] * s["price"]
        units[i] += s["qty"]
    by_cat = {}
    for p in products:
        by_cat[p["category"]] = by_cat.get(p["category"], 0) + p["value"]
    attention = sorted([p for p in products if p["health"] in ("out", "low")],
                       key=lambda p: (p["health"] != "out", p["days_of_cover"] if p["days_of_cover"] is not None else 0))
    for p in attention:
        p["suggest"] = inventory.suggested_qty(p["daily_demand"], p["lead_time_days"] or 7, p["on_hand"],
                                               p["on_order"], p["reorder_level"])
    kpis = {
        "value": sum(p["value"] for p in products),
        "skus": len(products),
        "units": sum(p["on_hand"] for p in products),
        "out": sum(p["health"] == "out" for p in products),
        "low": sum(p["health"] == "low" for p in products),
        "revenue7": sum(days[-7:]),
        "revenue_prev7": sum(days[-14:-7]),
        "open_pos": open_pos["n"], "open_po_value": open_pos["v"], "drafts": drafts,
        "stockout7": sum(1 for p in products if p["days_of_cover"] is not None and p["days_of_cover"] < 7),
    }
    chart_days = [{"label": time.strftime("%b %d", time.localtime(now - (29 - i) * 86400)),
                   "value": round(days[i], 2), "units": units[i]} for i in range(30)]
    chart_cat = [{"label": k, "value": round(v, 2)} for k, v in sorted(by_cat.items(), key=lambda kv: -kv[1])]
    return render_template("dashboard.html", kpis=kpis, attention=attention, late=late, activity=activity,
                           chart_days=chart_days, chart_cat=chart_cat)


# ---------------------------------------------------------------------------
# Products
# ---------------------------------------------------------------------------

@app.get("/products")
@login_required()
def products():
    rows = inventory.product_rows(where="1 = 1")
    q = request.args.get("q", "").strip().lower()
    cat = request.args.get("category", "")
    health = request.args.get("health", "")
    show_archived = request.args.get("archived") == "1"
    cats = sorted({r["category"] for r in rows})
    rows = [r for r in rows if (show_archived or r["active"])
            and (not q or q in r["name"].lower() or q in r["sku"].lower())
            and (not cat or r["category"] == cat) and (not health or r["health"] == health)]
    sort = request.args.get("sort", "name")
    keyf = {"name": lambda r: r["name"].lower(), "stock": lambda r: r["on_hand"], "value": lambda r: -r["value"],
            "cover": lambda r: (r["days_of_cover"] is None, r["days_of_cover"] or 0)}.get(sort, lambda r: r["name"])
    rows.sort(key=keyf)
    return render_template("products.html", rows=rows, cats=cats, q=q, cat=cat, health=health, sort=sort,
                           show_archived=show_archived)


@app.get("/products.csv")
@login_required()
def products_csv():
    rows = inventory.product_rows(where="1 = 1")
    buf = io.StringIO()
    w = csv.writer(buf)
    cols = ["sku", "name", "category", "unit", "cost", "price", "reorder_level", "on_hand", "on_order",
            "daily_demand", "days_of_cover", "supplier", "active"]
    w.writerow(cols)
    for r in rows:
        w.writerow([r[c] for c in cols])
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=stockpilot-products.csv"})


@app.post("/products/import")
@login_required("manager")
def products_import():
    f = request.files.get("file")
    if not f:
        flash("Choose a CSV file first.", "error")
        return redirect(url_for("products"))
    try:
        text = f.read().decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(text))
        need = {"sku", "name", "category", "cost", "price", "reorder_level"}
        if not reader.fieldnames or not need <= set(reader.fieldnames):
            raise InventoryError("CSV needs the columns: " + ", ".join(sorted(need)))
        created = updated = 0
        with db.tx() as c:
            for i, r in enumerate(reader, start=2):
                try:
                    vals = (r["name"].strip(), r["category"].strip(), (r.get("unit") or "ea").strip(),
                            float(r["cost"]), float(r["price"]), int(float(r["reorder_level"])))
                except (ValueError, AttributeError):
                    raise InventoryError(f"Row {i}: cost, price and reorder_level must be numbers")
                if not r["sku"].strip() or not vals[0]:
                    raise InventoryError(f"Row {i}: sku and name are required")
                if c.execute("UPDATE products SET name = ?, category = ?, unit = ?, cost = ?, price = ?, "
                             "reorder_level = ? WHERE sku = ?", (*vals, r["sku"].strip())):
                    updated += 1
                else:
                    c.execute("INSERT INTO products (sku, name, category, unit, cost, price, reorder_level, created_at) "
                              "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (r["sku"].strip(), *vals, time.time()))
                    created += 1
            db.audit(c, g.user["id"], "import", "product", None, f"{created} created, {updated} updated")
        flash(f"Import done: {created} created, {updated} updated. Nothing is saved if any row is bad.", "ok")
    except InventoryError as e:
        flash(str(e) + ". Nothing was imported.", "error")
    except UnicodeDecodeError:
        flash("That file isn't UTF-8 text. Export it as CSV and try again.", "error")
    return redirect(url_for("products"))


def _product_form_values():
    f = request.form
    try:
        vals = {
            "sku": f["sku"].strip().upper(), "name": f["name"].strip(), "category": f["category"].strip(),
            "unit": f.get("unit", "ea").strip() or "ea", "cost": float(f["cost"]), "price": float(f["price"]),
            "reorder_level": int(f["reorder_level"]),
            "primary_supplier_id": int(f["primary_supplier_id"]) if f.get("primary_supplier_id") else None,
            "backup_supplier_id": int(f["backup_supplier_id"]) if f.get("backup_supplier_id") else None,
        }
    except (KeyError, ValueError):
        raise InventoryError("Cost and price must be numbers and the reorder level a whole number")
    if not vals["sku"] or not vals["name"] or not vals["category"]:
        raise InventoryError("SKU, name and category are required")
    if vals["cost"] < 0 or vals["price"] < 0 or vals["reorder_level"] < 0:
        raise InventoryError("Numbers can't be negative")
    if vals["primary_supplier_id"] and vals["primary_supplier_id"] == vals["backup_supplier_id"]:
        raise InventoryError("The backup supplier must be different from the primary")
    return vals


@app.route("/products/new", methods=["GET", "POST"])
@login_required("manager")
def product_new():
    suppliers = db.query("SELECT id, name FROM suppliers WHERE active = 1 ORDER BY name")
    cats = [r["category"] for r in db.query("SELECT DISTINCT category FROM products ORDER BY category")]
    if request.method == "POST":
        try:
            v = _product_form_values()
            with db.tx() as c:
                if c.one("SELECT id FROM products WHERE sku = ?", (v["sku"],)):
                    raise InventoryError(f"SKU {v['sku']} already exists")
                pid = c.one("INSERT INTO products (sku, name, category, unit, cost, price, reorder_level, "
                            "primary_supplier_id, backup_supplier_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                            "RETURNING id", (*v.values(), time.time()))["id"]
                db.audit(c, g.user["id"], "create", "product", pid, v["sku"])
            flash(f"Created {v['name']}. Receive stock against a PO or use a stock count to set the opening quantity.", "ok")
            return redirect(url_for("product", pid=pid))
        except InventoryError as e:
            flash(str(e), "error")
    return render_template("product_form.html", p=request.form or {}, suppliers=suppliers, cats=cats, new=True)


@app.route("/products/<int:pid>/edit", methods=["GET", "POST"])
@login_required("manager")
def product_edit(pid):
    p = db.one("SELECT * FROM products WHERE id = ?", (pid,)) or abort(404)
    suppliers = db.query("SELECT id, name FROM suppliers WHERE active = 1 ORDER BY name")
    cats = [r["category"] for r in db.query("SELECT DISTINCT category FROM products ORDER BY category")]
    if request.method == "POST":
        try:
            v = _product_form_values()
            with db.tx() as c:
                if c.one("SELECT id FROM products WHERE sku = ? AND id <> ?", (v["sku"], pid)):
                    raise InventoryError(f"SKU {v['sku']} is used by another product")
                c.execute("UPDATE products SET sku = ?, name = ?, category = ?, unit = ?, cost = ?, price = ?, "
                          "reorder_level = ?, primary_supplier_id = ?, backup_supplier_id = ? WHERE id = ?",
                          (*v.values(), pid))
                db.audit(c, g.user["id"], "update", "product", pid, v["sku"])
            flash("Saved.", "ok")
            return redirect(url_for("product", pid=pid))
        except InventoryError as e:
            flash(str(e), "error")
            p = {**p, **request.form}
    return render_template("product_form.html", p=p, suppliers=suppliers, cats=cats, new=False)


@app.post("/products/<int:pid>/archive")
@login_required("manager")
def product_archive(pid):
    p = db.one("SELECT active FROM products WHERE id = ?", (pid,)) or abort(404)
    with db.tx() as c:
        c.execute("UPDATE products SET active = ? WHERE id = ?", (0 if p["active"] else 1, pid))
        db.audit(c, g.user["id"], "archive" if p["active"] else "restore", "product", pid)
    flash("Product archived. It's hidden from lists and the planner." if p["active"] else "Product restored.", "ok")
    return redirect(url_for("product", pid=pid))


@app.get("/products/<int:pid>")
@login_required()
def product(pid):
    with db.tx() as c:
        rows = inventory.product_rows(c, "p.id = ?", (pid,))
        if not rows:
            abort(404)
        p = rows[0]
        stock = c.query("SELECT l.id, l.name, l.code, COALESCE(s.qty, 0) AS qty FROM locations l "
                        "LEFT JOIN stock s ON s.location_id = l.id AND s.product_id = ? ORDER BY l.id", (pid,))
        moves = c.query("SELECT m.*, l.code AS loc, u.name AS user_name FROM movements m JOIN locations l "
                        "ON l.id = m.location_id LEFT JOIN users u ON u.id = m.user_id WHERE m.product_id = ? "
                        "AND NOT (m.kind = 'sale' AND m.ref_type = 'pos') ORDER BY m.id DESC LIMIT 40", (pid,))
        backup = c.one("SELECT name, lead_time_days FROM suppliers WHERE id = ?", (p["backup_supplier_id"],)) \
            if p["backup_supplier_id"] else None
        open_lines = c.query("SELECT o.id, o.status, o.expected_at, l.qty - l.received_qty AS remaining "
                             "FROM po_lines l JOIN purchase_orders o ON o.id = l.po_id WHERE l.product_id = ? "
                             "AND o.status IN ('draft', 'sent', 'partial') ORDER BY o.id DESC", (pid,))
    now = time.time()
    chart = [{"label": time.strftime("%b %d", time.localtime(now - (27 - i) * 86400)), "value": v}
             for i, v in enumerate(p["history"] or [0] * 28)]
    p["suggest"] = inventory.suggested_qty(p["daily_demand"], p["lead_time_days"] or 7, p["on_hand"],
                                           p["on_order"], p["reorder_level"])
    return render_template("product.html", p=p, stock=stock, moves=moves, backup=backup,
                           open_lines=open_lines, chart=chart)


@app.post("/products/<int:pid>/adjust")
@login_required("manager")
def product_adjust(pid):
    return run_action(lambda: inventory.adjust(g.user["id"], pid, int(request.form["location_id"]),
                                               request.form.get("counted"), request.form.get("reason")),
                      lambda d: f"Stock count saved ({d:+d}).", url_for("product", pid=pid))


@app.post("/products/<int:pid>/transfer")
@login_required()
def product_transfer(pid):
    return run_action(lambda: inventory.transfer(g.user["id"], pid, int(request.form["from_loc"]),
                                                 int(request.form["to_loc"]), request.form.get("qty")),
                      "Transfer done.", url_for("product", pid=pid))


# ---------------------------------------------------------------------------
# Suppliers
# ---------------------------------------------------------------------------

@app.get("/suppliers")
@login_required()
def suppliers():
    rows = db.query(
        "SELECT s.*, "
        "(SELECT COUNT(*) FROM products p WHERE p.primary_supplier_id = s.id AND p.active = 1) AS primary_for, "
        "(SELECT COUNT(*) FROM purchase_orders o WHERE o.supplier_id = s.id AND o.status IN ('sent', 'partial')) AS open_pos, "
        "(SELECT COUNT(*) FROM purchase_orders o WHERE o.supplier_id = s.id AND o.status = 'received') AS received_pos, "
        "(SELECT COUNT(*) FROM purchase_orders o WHERE o.supplier_id = s.id AND o.status = 'received' "
        "   AND o.closed_at <= o.expected_at) AS on_time "
        "FROM suppliers s ORDER BY s.active DESC, s.name")
    return render_template("suppliers.html", rows=rows)


def _supplier_values():
    f = request.form
    try:
        v = {"name": f["name"].strip(), "contact": f.get("contact", "").strip(), "email": f.get("email", "").strip(),
             "phone": f.get("phone", "").strip(), "lead_time_days": int(f["lead_time_days"]),
             "price_factor": float(f.get("price_factor") or 1)}
    except (KeyError, ValueError):
        raise InventoryError("Lead time must be a whole number of days")
    if not v["name"]:
        raise InventoryError("Name is required")
    if not 0 <= v["lead_time_days"] <= 365:
        raise InventoryError("Lead time must be between 0 and 365 days")
    return v


@app.route("/suppliers/new", methods=["GET", "POST"])
@app.route("/suppliers/<int:sid>/edit", methods=["GET", "POST"])
@login_required("manager")
def supplier_form(sid=None):
    s = db.one("SELECT * FROM suppliers WHERE id = ?", (sid,)) if sid else {}
    if sid and not s:
        abort(404)
    if request.method == "POST":
        try:
            v = _supplier_values()
            with db.tx() as c:
                if sid:
                    c.execute("UPDATE suppliers SET name = ?, contact = ?, email = ?, phone = ?, lead_time_days = ?, "
                              "price_factor = ? WHERE id = ?", (*v.values(), sid))
                    db.audit(c, g.user["id"], "update", "supplier", sid, v["name"])
                else:
                    sid = c.one("INSERT INTO suppliers (name, contact, email, phone, lead_time_days, price_factor) "
                                "VALUES (?, ?, ?, ?, ?, ?) RETURNING id", tuple(v.values()))["id"]
                    db.audit(c, g.user["id"], "create", "supplier", sid, v["name"])
            flash("Supplier saved.", "ok")
            return redirect(url_for("suppliers"))
        except InventoryError as e:
            flash(str(e), "error")
            s = {**s, **request.form}
    return render_template("supplier_form.html", s=s)


@app.post("/suppliers/<int:sid>/toggle")
@login_required("manager")
def supplier_toggle(sid):
    s = db.one("SELECT active FROM suppliers WHERE id = ?", (sid,)) or abort(404)
    with db.tx() as c:
        c.execute("UPDATE suppliers SET active = ? WHERE id = ?", (0 if s["active"] else 1, sid))
        db.audit(c, g.user["id"], "deactivate" if s["active"] else "activate", "supplier", sid)
    return redirect(url_for("suppliers"))


# ---------------------------------------------------------------------------
# Purchase orders
# ---------------------------------------------------------------------------

@app.get("/purchase-orders")
@login_required()
def pos():
    status = request.args.get("status", "")
    where, params = ("WHERE o.status = ?", (status,)) if status else ("", ())
    rows = db.query(
        "SELECT o.*, s.name AS supplier, l.name AS location, "
        "(SELECT COALESCE(SUM(qty * unit_cost), 0) FROM po_lines WHERE po_id = o.id) AS total, "
        "(SELECT COUNT(*) FROM po_lines WHERE po_id = o.id) AS lines "
        f"FROM purchase_orders o JOIN suppliers s ON s.id = o.supplier_id JOIN locations l ON l.id = o.location_id "
        f"{where} ORDER BY o.id DESC LIMIT 200", params)
    counts = {r["status"]: r["n"] for r in db.query("SELECT status, COUNT(*) AS n FROM purchase_orders GROUP BY status")}
    return render_template("pos.html", rows=rows, status=status, counts=counts, now=time.time())


@app.route("/purchase-orders/new", methods=["GET", "POST"])
@login_required("manager")
def po_new():
    if request.method == "POST":
        f = request.form
        lines = list(zip(f.getlist("product_id"), f.getlist("qty"), f.getlist("unit_cost")))
        try:
            po_id = inventory.create_manual_po(g.user["id"], f.get("supplier_id"), f.get("location_id"), lines,
                                               f.get("notes", "").strip() or None)
            flash("Draft created. Check it over, then send it to the supplier.", "ok")
            return redirect(url_for("po", po_id=po_id))
        except (InventoryError, TypeError, ValueError) as e:
            flash(str(e) if isinstance(e, InventoryError) else "Pick a supplier and location", "error")
    products = db.query("SELECT id, sku, name, cost, primary_supplier_id FROM products WHERE active = 1 ORDER BY name")
    suppliers = db.query("SELECT id, name, lead_time_days FROM suppliers WHERE active = 1 ORDER BY name")
    locations = db.query("SELECT * FROM locations ORDER BY id")
    return render_template("po_new.html", products=products, suppliers=suppliers, locations=locations,
                           preselect=request.args.get("product", type=int),
                           preselect_qty=request.args.get("qty", type=int))


@app.get("/purchase-orders/<int:po_id>")
@login_required()
def po(po_id):
    o = db.one("SELECT o.*, s.name AS supplier, s.email, s.lead_time_days, l.name AS location, u.name AS creator "
               "FROM purchase_orders o JOIN suppliers s ON s.id = o.supplier_id JOIN locations l ON l.id = o.location_id "
               "LEFT JOIN users u ON u.id = o.created_by WHERE o.id = ?", (po_id,)) or abort(404)
    lines = db.query("SELECT l.*, p.name, p.sku FROM po_lines l JOIN products p ON p.id = l.product_id "
                     "WHERE l.po_id = ? ORDER BY p.name", (po_id,))
    history = db.query("SELECT a.*, u.name AS user_name FROM audit_log a LEFT JOIN users u ON u.id = a.user_id "
                       "WHERE a.entity = 'purchase_order' AND a.entity_id = ? ORDER BY a.id", (po_id,))
    return render_template("po.html", o=o, lines=lines, history=history,
                           total=sum(l["qty"] * l["unit_cost"] for l in lines), now=time.time())


@app.post("/purchase-orders/<int:po_id>/<action>")
@login_required()
def po_action(po_id, action):
    if action == "receive":
        qty = {k.split("_", 1)[1]: v for k, v in request.form.items() if k.startswith("recv_")}
        return run_action(lambda: inventory.receive_po(g.user["id"], po_id, qty),
                          lambda st: "Received. Stock updated." + (" Some lines are still open." if st == "partial" else ""),
                          url_for("po", po_id=po_id))
    if action in ("send", "cancel"):
        if not can("manager"):
            abort(403, "This needs the manager role.")
        return run_action(lambda: inventory.transition_po(g.user["id"], po_id, action),
                          "Order sent to supplier." if action == "send" else "Order cancelled.",
                          url_for("po", po_id=po_id))
    abort(404)


# ---------------------------------------------------------------------------
# Sales
# ---------------------------------------------------------------------------

@app.get("/sales")
@login_required()
def sales():
    rows = db.query("SELECT s.*, l.name AS location, u.name AS user_name, "
                    "(SELECT SUM(qty) FROM sale_lines WHERE sale_id = s.id) AS units "
                    "FROM sales s JOIN locations l ON l.id = s.location_id LEFT JOIN users u ON u.id = s.user_id "
                    "ORDER BY s.id DESC LIMIT 200")
    return render_template("sales.html", rows=rows)


@app.route("/sales/new", methods=["GET", "POST"])
@login_required()
def sale_new():
    if request.method == "POST":
        f = request.form
        try:
            sid = inventory.create_sale(g.user["id"], int(f["location_id"]), f.get("customer"),
                                        list(zip(f.getlist("product_id"), f.getlist("qty"))))
            flash("Sale recorded and stock deducted.", "ok")
            return redirect(url_for("sale", sid=sid))
        except InventoryError as e:
            flash(str(e) + ". Nothing was saved.", "error")
    products = db.query("SELECT p.id, p.sku, p.name, p.price, s.location_id, s.qty FROM products p "
                        "LEFT JOIN stock s ON s.product_id = p.id WHERE p.active = 1 ORDER BY p.name")
    stock = {}
    catalog = {}
    for r in products:
        catalog[r["id"]] = {"id": r["id"], "name": r["name"], "sku": r["sku"], "price": r["price"]}
        if r["location_id"]:
            stock.setdefault(r["id"], {})[r["location_id"]] = r["qty"]
    locations = db.query("SELECT * FROM locations ORDER BY id")
    return render_template("sale_new.html", catalog=list(catalog.values()), stock=stock, locations=locations)


@app.get("/sales/<int:sid>")
@login_required()
def sale(sid):
    s = db.one("SELECT s.*, l.name AS location, u.name AS user_name FROM sales s JOIN locations l "
               "ON l.id = s.location_id LEFT JOIN users u ON u.id = s.user_id WHERE s.id = ?", (sid,)) or abort(404)
    lines = db.query("SELECT sl.*, p.name, p.sku FROM sale_lines sl JOIN products p ON p.id = sl.product_id "
                     "WHERE sl.sale_id = ?", (sid,))
    return render_template("sale.html", s=s, lines=lines)


# ---------------------------------------------------------------------------
# Reports & activity
# ---------------------------------------------------------------------------

@app.get("/reports")
@login_required()
def reports():
    with db.tx() as c:
        products = inventory.product_rows(c)
        by_loc = c.query("SELECT l.name, COALESCE(SUM(s.qty * p.cost), 0) AS value, COALESCE(SUM(s.qty), 0) AS units "
                         "FROM locations l LEFT JOIN stock s ON s.location_id = l.id LEFT JOIN products p "
                         "ON p.id = s.product_id AND p.active = 1 GROUP BY l.id, l.name ORDER BY l.id")
        rev90 = {r["product_id"]: r for r in c.query(
            "SELECT m.product_id, -SUM(m.qty_delta) AS units, -SUM(m.qty_delta * p.price) AS revenue, "
            "-SUM(m.qty_delta * (p.price - p.cost)) AS margin FROM movements m JOIN products p ON p.id = m.product_id "
            "WHERE m.kind = 'sale' AND m.ts >= ? GROUP BY m.product_id", (time.time() - 90 * 86400,))}
    by_cat = {}
    for p in products:
        d = by_cat.setdefault(p["category"], {"category": p["category"], "value": 0, "units": 0, "skus": 0})
        d["value"] += p["value"]
        d["units"] += p["on_hand"]
        d["skus"] += 1
        r = rev90.get(p["id"], {})
        p["rev90"] = r.get("revenue") or 0
        p["margin90"] = r.get("margin") or 0
        p["units90"] = r.get("units") or 0
    # ABC analysis: A = top 80% of revenue, B = next 15%, C = the rest.
    total_rev = sum(p["rev90"] for p in products) or 1
    running = 0
    abc = sorted(products, key=lambda p: -p["rev90"])
    for p in abc:
        running += p["rev90"]
        share = running / total_rev
        p["abc"] = "A" if share <= 0.8 or running == p["rev90"] else "B" if share <= 0.95 else "C"
        p["rev_share"] = p["rev90"] / total_rev * 100
        p["turns"] = (p["units90"] * 4) / p["on_hand"] if p["on_hand"] else None  # annualised
    slow = sorted([p for p in products if p["on_hand"] > 0 and (p["days_of_cover"] is None or p["days_of_cover"] > 90)],
                  key=lambda p: -p["value"])
    cats_sorted = sorted(by_cat.values(), key=lambda d: -d["value"])
    return render_template("reports.html", by_cat=cats_sorted,
                           cat_chart=[{"label": d["category"], "value": round(d["value"], 2)} for d in cats_sorted],
                           by_loc=by_loc, abc=abc, slow=slow, total_value=sum(p["value"] for p in products),
                           total_rev=total_rev if total_rev != 1 else 0)


@app.get("/activity")
@login_required()
def activity():
    audit = db.query("SELECT a.*, u.name AS user_name FROM audit_log a LEFT JOIN users u ON u.id = a.user_id "
                     "ORDER BY a.id DESC LIMIT 100")
    moves = db.query("SELECT m.*, p.name, p.sku, l.code AS loc, u.name AS user_name FROM movements m "
                     "JOIN products p ON p.id = m.product_id JOIN locations l ON l.id = m.location_id "
                     "LEFT JOIN users u ON u.id = m.user_id WHERE m.ref_type IS NULL OR m.ref_type <> 'pos' "
                     "ORDER BY m.id DESC LIMIT 100")
    return render_template("activity.html", audit=audit, moves=moves)


# ---------------------------------------------------------------------------
# Admin
# ---------------------------------------------------------------------------

@app.route("/users", methods=["GET", "POST"])
@login_required("admin")
def users():
    if request.method == "POST":
        f = request.form
        uname = f.get("username", "").strip().lower()
        if not uname or not f.get("name", "").strip() or len(f.get("password", "")) < 8 or f.get("role") not in ROLES:
            flash("Username, name, a role and a password of at least 8 characters are required.", "error")
        elif db.one("SELECT id FROM users WHERE username = ?", (uname,)):
            flash("That username is taken.", "error")
        else:
            with db.tx() as c:
                uid = c.one("INSERT INTO users (username, name, password_hash, role) VALUES (?, ?, ?, ?) RETURNING id",
                            (uname, f["name"].strip(), generate_password_hash(f["password"]), f["role"]))["id"]
                db.audit(c, g.user["id"], "create", "user", uid, f"{uname} ({f['role']})")
            flash(f"User {uname} created.", "ok")
        return redirect(url_for("users"))
    return render_template("users.html", rows=db.query("SELECT id, username, name, role FROM users ORDER BY id"))


@app.post("/users/<int:uid>/role")
@login_required("admin")
def user_role(uid):
    role = request.form.get("role")
    if role not in ROLES or uid == g.user["id"]:
        flash("You can't change your own role.", "error")
    else:
        with db.tx() as c:
            c.execute("UPDATE users SET role = ? WHERE id = ?", (role, uid))
            db.audit(c, g.user["id"], "role", "user", uid, role)
        flash("Role updated.", "ok")
    return redirect(url_for("users"))


@app.post("/admin/reset")
@login_required("admin")
def reset_demo():
    db.reset_demo()
    session.clear()
    flash("Demo data reset. Sign in again.", "ok")
    return redirect(url_for("login"))


# ---------------------------------------------------------------------------
# Restock planner ("How it works")
# ---------------------------------------------------------------------------

MAX_ACTIVE_RUNS = 8


@app.get("/planner")
@login_required()
def planner():
    return render_template("planner.html")


@app.get("/api/meta")
@login_required()
def api_meta():
    return {"steps": [{"key": k, "title": t, "description": d, "touches": touches}
                      for k, t, d, _f, touches in pipeline.STEPS],
            "lease_seconds": runner.LEASE_S, "heartbeat_seconds": runner.HEARTBEAT_S,
            "step_pause_seconds": runner.STEP_PAUSE_S, "db": "PostgreSQL" if db.IS_PG else "SQLite",
            "can_run": can("manager")}


@app.get("/api/runs")
@login_required()
def api_runs():
    rows = db.query("SELECT r.id, r.status, r.options, r.created_at, r.started_at, r.finished_at, r.workers_used, "
                    "r.error, u.name AS user_name FROM runs r LEFT JOIN users u ON u.id = r.created_by "
                    "ORDER BY r.id DESC LIMIT 15")
    for r in rows:
        r["options"] = json.loads(r["options"])
        r["chaos"] = runner.describe_options(r["options"])
    return jsonify(rows)


@app.post("/api/runs")
@login_required("manager")
def api_start_run():
    body = request.get_json(force=True) or {}
    if db.one("SELECT COUNT(*) AS n FROM runs WHERE status IN ('queued', 'running')")["n"] >= MAX_ACTIVE_RUNS:
        abort(429, "Too many runs in progress. Try again in a few seconds.")
    crash = body.get("crash", "none")
    options = {"flaky": bool(body.get("flaky")), "primary_down": bool(body.get("primary_down")),
               "outage": bool(body.get("outage")), "crash": crash if crash in ("none", "quote", "draft_po") else "none"}
    rid = runner.create_run(options, g.user["id"])
    db.execute("INSERT INTO audit_log (ts, user_id, action, entity, entity_id, detail) VALUES (?, ?, 'start', 'restock_run', ?, ?)",
               (time.time(), g.user["id"], rid, runner.describe_options(options)))
    return {"id": rid}, 201


@app.post("/api/runs/<int:run_id>/resume")
@login_required("manager")
def api_resume(run_id):
    if not runner.resume_run(run_id):
        abort(409, "Only failed runs can be resumed")
    return {"ok": True}


def run_snapshot(run_id, after_event=0):
    run = db.one("SELECT * FROM runs WHERE id = ?", (run_id,))
    if not run:
        return None
    run["options"] = json.loads(run["options"])
    run["chaos"] = runner.describe_options(run["options"])
    run["now"] = time.time()
    steps = db.query("SELECT * FROM run_steps WHERE run_id = ? ORDER BY position", (run_id,))
    for s in steps:
        out = json.loads(s.pop("output")) if s["output"] else None
        s["summary"] = out and out.get("summary")
        if s["step"] == "report" and out:
            run["plan"] = out["data"]
    events = db.query("SELECT * FROM run_events WHERE run_id = ? AND id > ? ORDER BY id", (run_id, after_event))
    return {"run": run, "steps": steps, "events": events}


@app.get("/api/runs/<int:run_id>")
@login_required()
def api_run(run_id):
    snap = run_snapshot(run_id, request.args.get("after", 0, type=int))
    return jsonify(snap) if snap else abort(404)


@app.get("/api/runs/<int:run_id>/stream")
@login_required()
def api_stream(run_id):
    """Server-Sent Events. The database is the source of truth, so the stream polls it;
    it works whichever process is running the run."""
    if not db.one("SELECT id FROM runs WHERE id = ?", (run_id,)):
        abort(404)

    def gen():
        last_event, last_sig, idle = 0, None, 0
        deadline = time.time() + 600
        while time.time() < deadline:
            snap = run_snapshot(run_id, last_event)
            if snap["events"]:
                last_event = snap["events"][-1]["id"]
            sig = json.dumps([snap["run"]["status"], snap["run"]["lease_owner"], snap["steps"]], default=str)
            terminal = snap["run"]["status"] in ("succeeded", "failed")
            if sig != last_sig or snap["events"] or not terminal:
                yield f"data: {json.dumps(snap, default=str)}\n\n"
                last_sig = sig
            if terminal:
                idle += 1
                if idle > 4:
                    yield "event: done\ndata: {}\n\n"
                    return
            time.sleep(0.3)

    return Response(gen(), mimetype="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/healthz")
def healthz():
    db.one("SELECT 1 AS ok")
    return {"ok": True, "db": "postgres" if db.IS_PG else "sqlite"}


@app.errorhandler(400)
@app.errorhandler(401)
@app.errorhandler(403)
@app.errorhandler(404)
@app.errorhandler(409)
@app.errorhandler(429)
def http_error(e):
    if request.path.startswith("/api/"):
        return {"error": e.description}, e.code
    return render_template("error.html", e=e), e.code


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), threaded=True, use_reloader=False)
