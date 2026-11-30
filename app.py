import csv
import io
import json
import os
import secrets
import time

from flask import Flask, Response, abort, flash, g, jsonify, redirect, render_template, request, url_for
from werkzeug.middleware.proxy_fix import ProxyFix

import accounts
import auth
import db
import inventory
import mailer
import pipeline
import runner
from auth import can, is_demo, login_required
from inventory import InventoryError, owned

APP_NAME = "StockPilot"

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)  # correct https links behind Render/Replit
app.config.update(
    SECRET_KEY=os.environ.get("SESSION_SECRET") or os.environ.get("SECRET_KEY") or secrets.token_hex(32),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    # HTTPS-only cookies on real hosts (Render sets RENDER, Replit deployments set REPLIT_DEPLOYMENT).
    SESSION_COOKIE_SECURE=bool(os.environ.get("COOKIE_SECURE") or os.environ.get("RENDER")
                               or os.environ.get("REPLIT_DEPLOYMENT")),
    PERMANENT_SESSION_LIFETIME=14 * 86400,
    MAX_CONTENT_LENGTH=2 * 1024 * 1024,  # CSV uploads
)

db.init()
runner.start_reaper()  # also resumes planner runs a previous process left unfinished


@app.before_request
def before():
    auth.load_user()
    auth.check_csrf()


@app.after_request
def security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    return resp


@app.context_processor
def globals_():
    return {"csrf_token": auth.csrf_token, "can": can, "APP_NAME": APP_NAME, "user": g.get("user"),
            "is_demo": is_demo(), "mail_on": mailer.configured(),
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


accounts.register(app)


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


def audit(action, entity, entity_id=None, detail=""):
    with db.tx() as c:
        db.audit(c, g.org, g.user["id"], action, entity, entity_id, detail)


def locations():
    return db.query("SELECT * FROM locations WHERE org_id = ? ORDER BY id", (g.org,))


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------

@app.get("/")
@login_required()
def dashboard():
    now = time.time()
    with db.tx() as c:
        products = inventory.product_rows(g.org, c)
        sales = c.query("SELECT m.ts, -m.qty_delta AS qty, p.price FROM movements m JOIN products p "
                        "ON p.id = m.product_id WHERE m.org_id = ? AND m.kind = 'sale' AND m.ts >= ?",
                        (g.org, now - 30 * 86400))
        open_pos = c.one("SELECT COUNT(DISTINCT o.id) AS n, COALESCE(SUM((l.qty - l.received_qty) * l.unit_cost), 0) AS v "
                         "FROM purchase_orders o JOIN po_lines l ON l.po_id = o.id "
                         "WHERE o.org_id = ? AND o.status IN ('sent', 'partial')", (g.org,))
        drafts = c.one("SELECT COUNT(*) AS n FROM purchase_orders WHERE org_id = ? AND status = 'draft'", (g.org,))["n"]
        late = c.query("SELECT o.id, o.expected_at, s.name AS supplier FROM purchase_orders o JOIN suppliers s "
                       "ON s.id = o.supplier_id WHERE o.org_id = ? AND o.status IN ('sent', 'partial') "
                       "AND o.expected_at < ?", (g.org, now))
        activity = c.query("SELECT a.*, u.name AS user_name FROM audit_log a LEFT JOIN users u ON u.id = a.user_id "
                           "WHERE a.org_id = ? ORDER BY a.id DESC LIMIT 8", (g.org,))
    if not products:
        return redirect(url_for("getting_started"))
    days = [0.0] * 30
    for s in sales:
        days[29 - min(29, int((now - s["ts"]) // 86400))] += s["qty"] * s["price"]
    by_cat = {}
    for p in products:
        by_cat[p["category"]] = by_cat.get(p["category"], 0) + p["value"]
    attention = sorted([p for p in products if p["health"] in ("out", "low")],
                       key=lambda p: (p["health"] != "out", p["days_of_cover"] if p["days_of_cover"] is not None else 0))
    for p in attention:
        p["suggest"] = inventory.suggested_qty(p["daily_demand"], p["lead_time_days"] or 7, p["on_hand"],
                                               p["on_order"], p["reorder_level"])
    kpis = {
        "value": sum(p["value"] for p in products), "skus": len(products),
        "units": sum(p["on_hand"] for p in products),
        "out": sum(p["health"] == "out" for p in products), "low": sum(p["health"] == "low" for p in products),
        "revenue7": sum(days[-7:]), "revenue_prev7": sum(days[-14:-7]),
        "open_pos": open_pos["n"], "open_po_value": open_pos["v"], "drafts": drafts,
        "stockout7": sum(1 for p in products if p["days_of_cover"] is not None and p["days_of_cover"] < 7),
    }
    chart_days = [{"label": time.strftime("%b %d", time.localtime(now - (29 - i) * 86400)), "value": round(days[i], 2)}
                  for i in range(30)]
    chart_cat = [{"label": k, "value": round(v, 2)} for k, v in sorted(by_cat.items(), key=lambda kv: -kv[1])]
    return render_template("dashboard.html", kpis=kpis, attention=attention, late=late, activity=activity,
                           chart_days=chart_days, chart_cat=chart_cat)


# ---------------------------------------------------------------------------
# Products
# ---------------------------------------------------------------------------

@app.get("/products")
@login_required()
def products():
    rows = inventory.product_rows(g.org, where="1 = 1")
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
    rows = inventory.product_rows(g.org, where="1 = 1")
    buf = io.StringIO()
    w = csv.writer(buf)
    cols = ["sku", "name", "category", "unit", "cost", "price", "reorder_level", "on_hand", "on_order",
            "daily_demand", "days_of_cover", "supplier", "active"]
    w.writerow(cols)
    for r in rows:
        # Neutralise spreadsheet formulas in user-entered text (CSV injection).
        w.writerow([("'" + str(r[c])) if isinstance(r[c], str) and r[c][:1] in "=+-@" else r[c] for c in cols])
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=stockpilot-products.csv"})


@app.get("/products-template.csv")
@login_required()
def products_template():
    return Response("sku,name,category,unit,cost,price,reorder_level,opening_stock\n"
                    "ABC-001,Example product,General,ea,4.50,9.99,10,25\n", mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=stockpilot-import-template.csv"})


@app.post("/products/import")
@login_required("manager")
def products_import():
    f = request.files.get("file")
    if not f:
        flash("Choose a CSV file first.", "error")
        return redirect(url_for("products"))
    try:
        reader = csv.DictReader(io.StringIO(f.read().decode("utf-8-sig")))
        need = {"sku", "name", "category", "cost", "price", "reorder_level"}
        if not reader.fieldnames or not need <= {h.strip() for h in reader.fieldnames}:
            raise InventoryError("CSV needs the columns: " + ", ".join(sorted(need)))
        created = updated = 0
        with db.tx() as c:
            first_loc = c.one("SELECT id FROM locations WHERE org_id = ? ORDER BY id LIMIT 1", (g.org,))
            for i, r in enumerate(reader, start=2):
                r = {(k or "").strip(): (v or "").strip() for k, v in r.items()}
                try:
                    vals = (r["name"][:150], r["category"][:60], (r.get("unit") or "ea")[:12],
                            float(r["cost"]), float(r["price"]), int(float(r["reorder_level"])))
                    opening = int(float(r.get("opening_stock") or 0))
                except ValueError:
                    raise InventoryError(f"Row {i}: cost, price, reorder_level and opening_stock must be numbers")
                sku = r["sku"].upper()[:40]
                if not sku or not vals[0] or not vals[1]:
                    raise InventoryError(f"Row {i}: sku, name and category are required")
                if min(vals[3], vals[4], vals[5], opening) < 0:
                    raise InventoryError(f"Row {i}: numbers can't be negative")
                if c.execute("UPDATE products SET name = ?, category = ?, unit = ?, cost = ?, price = ?, "
                             "reorder_level = ? WHERE sku = ? AND org_id = ?", (*vals, sku, g.org)):
                    updated += 1
                else:
                    pid = c.one("INSERT INTO products (org_id, sku, name, category, unit, cost, price, reorder_level, "
                                "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                                (g.org, sku, *vals, time.time()))["id"]
                    if opening and first_loc:
                        inventory.apply_movement(c, g.org, pid, first_loc["id"], opening, "opening", g.user["id"],
                                                 note="Opening stock (CSV import)")
                    created += 1
            db.audit(c, g.org, g.user["id"], "import", "product", None, f"{created} created, {updated} updated")
        flash(f"Import done: {created} created, {updated} updated.", "ok")
    except InventoryError as e:
        flash(str(e) + ". Nothing was imported.", "error")
    except UnicodeDecodeError:
        flash("That file isn't UTF-8 text. Save it as CSV (UTF-8) and try again.", "error")
    return redirect(url_for("products"))


def _supplier_or_none(c, sid):
    return owned(c, g.org, "suppliers", sid, "supplier")["id"] if sid else None


def _product_form_values(c):
    f = request.form
    try:
        vals = {
            "sku": f["sku"].strip().upper()[:40], "name": f["name"].strip()[:150], "category": f["category"].strip()[:60],
            "unit": (f.get("unit", "ea").strip() or "ea")[:12], "cost": float(f["cost"]), "price": float(f["price"]),
            "reorder_level": int(f["reorder_level"]),
            "primary_supplier_id": _supplier_or_none(c, f.get("primary_supplier_id")),
            "backup_supplier_id": _supplier_or_none(c, f.get("backup_supplier_id")),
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


def _form_lists():
    suppliers = db.query("SELECT id, name FROM suppliers WHERE org_id = ? AND active = 1 ORDER BY name", (g.org,))
    cats = [r["category"] for r in db.query("SELECT DISTINCT category FROM products WHERE org_id = ? ORDER BY category",
                                             (g.org,))]
    return suppliers, cats


@app.route("/products/new", methods=["GET", "POST"])
@login_required("manager")
def product_new():
    suppliers, cats = _form_lists()
    if request.method == "POST":
        try:
            with db.tx() as c:
                v = _product_form_values(c)
                if c.one("SELECT id FROM products WHERE sku = ? AND org_id = ?", (v["sku"], g.org)):
                    raise InventoryError(f"SKU {v['sku']} already exists")
                pid = c.one("INSERT INTO products (org_id, sku, name, category, unit, cost, price, reorder_level, "
                            "primary_supplier_id, backup_supplier_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                            "RETURNING id", (g.org, *v.values(), time.time()))["id"]
                opening = int(request.form.get("opening_stock") or 0)
                if opening < 0:
                    raise InventoryError("Opening stock can't be negative")
                if opening:
                    loc = owned(c, g.org, "locations", request.form.get("opening_location"), "location")
                    inventory.apply_movement(c, g.org, pid, loc["id"], opening, "opening", g.user["id"],
                                             note="Opening stock")
                db.audit(c, g.org, g.user["id"], "create", "product", pid, v["sku"])
            flash(f"Created {v['name']}.", "ok")
            return redirect(url_for("product", pid=pid))
        except (InventoryError, ValueError) as e:
            flash(str(e) if isinstance(e, InventoryError) else "Opening stock must be a whole number", "error")
    return render_template("product_form.html", p=request.form or {}, suppliers=suppliers, cats=cats, new=True,
                           locations=locations())


@app.route("/products/<int:pid>/edit", methods=["GET", "POST"])
@login_required("manager")
def product_edit(pid):
    p = db.one("SELECT * FROM products WHERE id = ? AND org_id = ?", (pid, g.org)) or abort(404)
    suppliers, cats = _form_lists()
    if request.method == "POST":
        try:
            with db.tx() as c:
                v = _product_form_values(c)
                if c.one("SELECT id FROM products WHERE sku = ? AND org_id = ? AND id <> ?", (v["sku"], g.org, pid)):
                    raise InventoryError(f"SKU {v['sku']} is used by another product")
                c.execute("UPDATE products SET sku = ?, name = ?, category = ?, unit = ?, cost = ?, price = ?, "
                          "reorder_level = ?, primary_supplier_id = ?, backup_supplier_id = ? WHERE id = ? AND org_id = ?",
                          (*v.values(), pid, g.org))
                db.audit(c, g.org, g.user["id"], "update", "product", pid, v["sku"])
            flash("Saved.", "ok")
            return redirect(url_for("product", pid=pid))
        except InventoryError as e:
            flash(str(e), "error")
            p = {**p, **request.form}
    return render_template("product_form.html", p=p, suppliers=suppliers, cats=cats, new=False)


@app.post("/products/<int:pid>/archive")
@login_required("manager")
def product_archive(pid):
    p = db.one("SELECT active FROM products WHERE id = ? AND org_id = ?", (pid, g.org)) or abort(404)
    db.execute("UPDATE products SET active = ? WHERE id = ?", (0 if p["active"] else 1, pid))
    audit("archive" if p["active"] else "restore", "product", pid)
    flash("Product archived. It's hidden from lists and the planner." if p["active"] else "Product restored.", "ok")
    return redirect(url_for("product", pid=pid))


@app.get("/products/<int:pid>")
@login_required()
def product(pid):
    with db.tx() as c:
        rows = inventory.product_rows(g.org, c, "p.id = ?", (pid,))
        if not rows:
            abort(404)
        p = rows[0]
        stock = c.query("SELECT l.id, l.name, l.code, COALESCE(s.qty, 0) AS qty FROM locations l "
                        "LEFT JOIN stock s ON s.location_id = l.id AND s.product_id = ? WHERE l.org_id = ? ORDER BY l.id",
                        (pid, g.org))
        moves = c.query("SELECT m.*, l.code AS loc, u.name AS user_name FROM movements m JOIN locations l "
                        "ON l.id = m.location_id LEFT JOIN users u ON u.id = m.user_id WHERE m.product_id = ? "
                        "AND m.org_id = ? AND NOT (m.kind = 'sale' AND m.ref_type = 'pos') ORDER BY m.id DESC LIMIT 40",
                        (pid, g.org))
        backup = c.one("SELECT name, lead_time_days FROM suppliers WHERE id = ? AND org_id = ?",
                       (p["backup_supplier_id"], g.org)) if p["backup_supplier_id"] else None
        open_lines = c.query("SELECT o.id, o.status, o.expected_at, l.qty - l.received_qty AS remaining "
                             "FROM po_lines l JOIN purchase_orders o ON o.id = l.po_id WHERE l.product_id = ? "
                             "AND o.org_id = ? AND o.status IN ('draft', 'sent', 'partial') ORDER BY o.id DESC", (pid, g.org))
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
    return run_action(lambda: inventory.adjust(g.org, g.user["id"], pid, request.form.get("location_id"),
                                               request.form.get("counted"), request.form.get("reason")),
                      lambda d: f"Stock count saved ({d:+d}).", url_for("product", pid=pid))


@app.post("/products/<int:pid>/transfer")
@login_required()
def product_transfer(pid):
    return run_action(lambda: inventory.transfer(g.org, g.user["id"], pid, request.form.get("from_loc"),
                                                 request.form.get("to_loc"), request.form.get("qty")),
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
        "FROM suppliers s WHERE s.org_id = ? ORDER BY s.active DESC, s.name", (g.org,))
    return render_template("suppliers.html", rows=rows)


def _supplier_values():
    f = request.form
    try:
        v = {"name": f["name"].strip()[:150], "contact": f.get("contact", "").strip()[:100],
             "email": f.get("email", "").strip()[:254], "phone": f.get("phone", "").strip()[:40],
             "lead_time_days": int(f["lead_time_days"]), "price_factor": float(f.get("price_factor") or 1)}
    except (KeyError, ValueError):
        raise InventoryError("Lead time must be a whole number of days")
    if not v["name"]:
        raise InventoryError("Name is required")
    if v["email"] and not auth.valid_email(v["email"]):
        raise InventoryError("That email address doesn't look right")
    if not 0 <= v["lead_time_days"] <= 365:
        raise InventoryError("Lead time must be between 0 and 365 days")
    if not 0.1 <= v["price_factor"] <= 10:
        raise InventoryError("Price index must be between 0.1 and 10")
    return v


@app.route("/suppliers/new", methods=["GET", "POST"])
@app.route("/suppliers/<int:sid>/edit", methods=["GET", "POST"])
@login_required("manager")
def supplier_form(sid=None):
    s = db.one("SELECT * FROM suppliers WHERE id = ? AND org_id = ?", (sid, g.org)) if sid else {}
    if sid and not s:
        abort(404)
    if request.method == "POST":
        try:
            v = _supplier_values()
            with db.tx() as c:
                if sid:
                    c.execute("UPDATE suppliers SET name = ?, contact = ?, email = ?, phone = ?, lead_time_days = ?, "
                              "price_factor = ? WHERE id = ? AND org_id = ?", (*v.values(), sid, g.org))
                    db.audit(c, g.org, g.user["id"], "update", "supplier", sid, v["name"])
                else:
                    sid = c.one("INSERT INTO suppliers (org_id, name, contact, email, phone, lead_time_days, price_factor) "
                                "VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id", (g.org, *v.values()))["id"]
                    db.audit(c, g.org, g.user["id"], "create", "supplier", sid, v["name"])
            flash("Supplier saved.", "ok")
            return redirect(url_for("suppliers"))
        except InventoryError as e:
            flash(str(e), "error")
            s = {**s, **request.form}
    return render_template("supplier_form.html", s=s)


@app.post("/suppliers/<int:sid>/toggle")
@login_required("manager")
def supplier_toggle(sid):
    s = db.one("SELECT active FROM suppliers WHERE id = ? AND org_id = ?", (sid, g.org)) or abort(404)
    db.execute("UPDATE suppliers SET active = ? WHERE id = ?", (0 if s["active"] else 1, sid))
    audit("deactivate" if s["active"] else "activate", "supplier", sid)
    return redirect(url_for("suppliers"))


# ---------------------------------------------------------------------------
# Purchase orders
# ---------------------------------------------------------------------------

@app.get("/purchase-orders")
@login_required()
def pos():
    status = request.args.get("status", "")
    where, params = ("AND o.status = ?", (g.org, status)) if status else ("", (g.org,))
    rows = db.query(
        "SELECT o.*, s.name AS supplier, l.name AS location, "
        "(SELECT COALESCE(SUM(qty * unit_cost), 0) FROM po_lines WHERE po_id = o.id) AS total, "
        "(SELECT COUNT(*) FROM po_lines WHERE po_id = o.id) AS lines "
        f"FROM purchase_orders o JOIN suppliers s ON s.id = o.supplier_id JOIN locations l ON l.id = o.location_id "
        f"WHERE o.org_id = ? {where} ORDER BY o.id DESC LIMIT 200", params)
    counts = {r["status"]: r["n"] for r in db.query(
        "SELECT status, COUNT(*) AS n FROM purchase_orders WHERE org_id = ? GROUP BY status", (g.org,))}
    return render_template("pos.html", rows=rows, status=status, counts=counts, now=time.time())


@app.route("/purchase-orders/new", methods=["GET", "POST"])
@login_required("manager")
def po_new():
    if request.method == "POST":
        f = request.form
        lines = list(zip(f.getlist("product_id"), f.getlist("qty"), f.getlist("unit_cost")))
        try:
            po_id = inventory.create_manual_po(g.org, g.user["id"], f.get("supplier_id"), f.get("location_id"), lines,
                                               f.get("notes", "").strip() or None)
            flash("Draft created. Check it over, then send it to the supplier.", "ok")
            return redirect(url_for("po", po_id=po_id))
        except InventoryError as e:
            flash(str(e), "error")
    products_ = db.query("SELECT id, sku, name, cost, primary_supplier_id FROM products WHERE org_id = ? AND active = 1 "
                         "ORDER BY name", (g.org,))
    suppliers_ = db.query("SELECT id, name, lead_time_days FROM suppliers WHERE org_id = ? AND active = 1 ORDER BY name",
                          (g.org,))
    return render_template("po_new.html", products=products_, suppliers=suppliers_, locations=locations(),
                           preselect=request.args.get("product", type=int),
                           preselect_qty=request.args.get("qty", type=int))


def _po(po_id):
    return db.one("SELECT o.*, s.name AS supplier, s.email, s.contact, s.lead_time_days, l.name AS location, "
                  "u.name AS creator FROM purchase_orders o JOIN suppliers s ON s.id = o.supplier_id "
                  "JOIN locations l ON l.id = o.location_id LEFT JOIN users u ON u.id = o.created_by "
                  "WHERE o.id = ? AND o.org_id = ?", (po_id, g.org))


def _po_lines(po_id):
    return db.query("SELECT l.*, p.name, p.sku, p.unit FROM po_lines l JOIN products p ON p.id = l.product_id "
                    "WHERE l.po_id = ? ORDER BY p.name", (po_id,))


@app.get("/purchase-orders/<int:po_id>")
@login_required()
def po(po_id):
    o = _po(po_id) or abort(404)
    lines = _po_lines(po_id)
    history = db.query("SELECT a.*, u.name AS user_name FROM audit_log a LEFT JOIN users u ON u.id = a.user_id "
                       "WHERE a.org_id = ? AND a.entity = 'purchase_order' AND a.entity_id = ? ORDER BY a.id",
                       (g.org, po_id))
    return render_template("po.html", o=o, lines=lines, history=history,
                           total=sum(l["qty"] * l["unit_cost"] for l in lines), now=time.time())


def email_po(o, lines):
    """Email a sent PO to the supplier. Returns a message for the user."""
    if not o["email"]:
        return "No email on file for this supplier, so nothing was emailed."
    if is_demo():
        return "Emails are switched off in the shared demo, so nothing was emailed."
    if not mailer.configured():
        return "Email isn't set up on this server, so nothing was emailed."
    total = sum(l["qty"] * l["unit_cost"] for l in lines)
    body = [f"Hello {o['contact'] or o['supplier']},", "",
            f"Please supply the following for {g.user['org_name']}, purchase order PO-{o['id']:05d}:", ""]
    body += [f"  {l['qty']:>6} {l['unit']:<4} {l['name']} ({l['sku']}) @ ${l['unit_cost']:,.2f} = "
             f"${l['qty'] * l['unit_cost']:,.2f}" for l in lines]
    body += ["", f"Total: ${total:,.2f}", f"Deliver to: {o['location']}",
             f"Requested by: {time.strftime('%b %d, %Y', time.localtime(time.time() + o['lead_time_days'] * 86400))}"]
    if o["notes"]:
        body += ["", f"Notes: {o['notes']}"]
    body += ["", f"Please reply to confirm. Thank you,", g.user["name"], g.user["org_name"]]
    try:
        mailer.send(o["email"], f"Purchase order PO-{o['id']:05d} from {g.user['org_name']}", "\n".join(body))
    except mailer.MailError as e:
        return f"The order is marked as sent, but the email failed: {e}"
    db.execute("UPDATE purchase_orders SET emailed_at = ? WHERE id = ?", (time.time(), o["id"]))
    audit("email", "purchase_order", o["id"], o["email"])
    return f"Emailed to {o['email']}."


@app.post("/purchase-orders/<int:po_id>/<action>")
@login_required()
def po_action(po_id, action):
    if action == "receive":
        qty = {k.split("_", 1)[1]: v for k, v in request.form.items() if k.startswith("recv_")}
        return run_action(lambda: inventory.receive_po(g.org, g.user["id"], po_id, qty),
                          lambda st: "Received. Stock updated." + (" Some lines are still open." if st == "partial" else ""),
                          url_for("po", po_id=po_id))
    if action in ("send", "cancel"):
        if not can("manager"):
            abort(403, "This needs the manager role.")
        try:
            inventory.transition_po(g.org, g.user["id"], po_id, action)
        except InventoryError as e:
            flash(str(e), "error")
            return redirect(url_for("po", po_id=po_id))
        msg = "Order sent." if action == "send" else "Order cancelled."
        if action == "send" and request.form.get("email"):
            msg += " " + email_po(_po(po_id), _po_lines(po_id))
        flash(msg, "ok")
        return redirect(url_for("po", po_id=po_id))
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
                    "WHERE s.org_id = ? ORDER BY s.id DESC LIMIT 200", (g.org,))
    return render_template("sales.html", rows=rows)


@app.route("/sales/new", methods=["GET", "POST"])
@login_required()
def sale_new():
    if request.method == "POST":
        f = request.form
        try:
            sid = inventory.create_sale(g.org, g.user["id"], f.get("location_id"), f.get("customer"),
                                        list(zip(f.getlist("product_id"), f.getlist("qty"))))
            flash("Sale recorded and stock deducted.", "ok")
            return redirect(url_for("sale", sid=sid))
        except InventoryError as e:
            flash(str(e) + ". Nothing was saved.", "error")
    rows = db.query("SELECT p.id, p.sku, p.name, p.price, s.location_id, s.qty FROM products p "
                    "LEFT JOIN stock s ON s.product_id = p.id WHERE p.org_id = ? AND p.active = 1 ORDER BY p.name",
                    (g.org,))
    stock, catalog = {}, {}
    for r in rows:
        catalog[r["id"]] = {"id": r["id"], "name": r["name"], "sku": r["sku"], "price": r["price"]}
        if r["location_id"]:
            stock.setdefault(r["id"], {})[r["location_id"]] = r["qty"]
    return render_template("sale_new.html", catalog=list(catalog.values()), stock=stock, locations=locations())


@app.get("/sales/<int:sid>")
@login_required()
def sale(sid):
    s = db.one("SELECT s.*, l.name AS location, u.name AS user_name FROM sales s JOIN locations l "
               "ON l.id = s.location_id LEFT JOIN users u ON u.id = s.user_id WHERE s.id = ? AND s.org_id = ?",
               (sid, g.org)) or abort(404)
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
        products_ = inventory.product_rows(g.org, c)
        by_loc = c.query("SELECT l.name, COALESCE(SUM(s.qty * p.cost), 0) AS value, COALESCE(SUM(s.qty), 0) AS units "
                         "FROM locations l LEFT JOIN stock s ON s.location_id = l.id LEFT JOIN products p "
                         "ON p.id = s.product_id AND p.active = 1 WHERE l.org_id = ? GROUP BY l.id, l.name ORDER BY l.id",
                         (g.org,))
        rev90 = {r["product_id"]: r for r in c.query(
            "SELECT m.product_id, -SUM(m.qty_delta) AS units, -SUM(m.qty_delta * p.price) AS revenue, "
            "-SUM(m.qty_delta * (p.price - p.cost)) AS margin FROM movements m JOIN products p ON p.id = m.product_id "
            "WHERE m.org_id = ? AND m.kind = 'sale' AND m.ts >= ? GROUP BY m.product_id",
            (g.org, time.time() - 90 * 86400))}
    by_cat = {}
    for p in products_:
        d = by_cat.setdefault(p["category"], {"category": p["category"], "value": 0, "units": 0, "skus": 0})
        d["value"] += p["value"]
        d["units"] += p["on_hand"]
        d["skus"] += 1
        r = rev90.get(p["id"], {})
        p["rev90"] = r.get("revenue") or 0
        p["margin90"] = r.get("margin") or 0
        p["units90"] = r.get("units") or 0
    # ABC analysis: A = top 80% of revenue, B = next 15%, C = the rest.
    total_rev = sum(p["rev90"] for p in products_) or 1
    running = 0
    abc = sorted(products_, key=lambda p: -p["rev90"])
    for p in abc:
        running += p["rev90"]
        share = running / total_rev
        p["abc"] = "A" if share <= 0.8 or running == p["rev90"] else "B" if share <= 0.95 else "C"
        p["rev_share"] = p["rev90"] / total_rev * 100
        p["turns"] = (p["units90"] * 4) / p["on_hand"] if p["on_hand"] else None  # annualised
    slow = sorted([p for p in products_ if p["on_hand"] > 0 and (p["days_of_cover"] is None or p["days_of_cover"] > 90)],
                  key=lambda p: -p["value"])
    cats_sorted = sorted(by_cat.values(), key=lambda d: -d["value"])
    return render_template("reports.html", by_cat=cats_sorted,
                           cat_chart=[{"label": d["category"], "value": round(d["value"], 2)} for d in cats_sorted],
                           by_loc=by_loc, abc=abc, slow=slow, total_value=sum(p["value"] for p in products_),
                           total_rev=total_rev if total_rev != 1 else 0)


@app.get("/activity")
@login_required()
def activity():
    audit_rows = db.query("SELECT a.*, u.name AS user_name FROM audit_log a LEFT JOIN users u ON u.id = a.user_id "
                          "WHERE a.org_id = ? ORDER BY a.id DESC LIMIT 100", (g.org,))
    moves = db.query("SELECT m.*, p.name, p.sku, l.code AS loc, u.name AS user_name FROM movements m "
                     "JOIN products p ON p.id = m.product_id JOIN locations l ON l.id = m.location_id "
                     "LEFT JOIN users u ON u.id = m.user_id WHERE m.org_id = ? AND (m.ref_type IS NULL OR m.ref_type <> 'pos') "
                     "ORDER BY m.id DESC LIMIT 100", (g.org,))
    return render_template("activity.html", audit=audit_rows, moves=moves)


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
                    "WHERE r.org_id = ? ORDER BY r.id DESC LIMIT 15", (g.org,))
    for r in rows:
        r["options"] = json.loads(r["options"])
        r["chaos"] = runner.describe_options(r["options"])
    return jsonify(rows)


@app.post("/api/runs")
@login_required("manager")
def api_start_run():
    body = request.get_json(force=True, silent=True) or {}
    if db.one("SELECT COUNT(*) AS n FROM runs WHERE status IN ('queued', 'running')")["n"] >= MAX_ACTIVE_RUNS:
        abort(429, "Too many runs in progress. Try again in a few seconds.")
    if db.one("SELECT COUNT(*) AS n FROM runs WHERE org_id = ? AND status IN ('queued', 'running')", (g.org,))["n"] >= 2:
        abort(429, "Your workspace already has runs in progress. Let them finish first.")
    crash = body.get("crash", "none")
    options = {"flaky": bool(body.get("flaky")), "primary_down": bool(body.get("primary_down")),
               "outage": bool(body.get("outage")), "crash": crash if crash in ("none", "quote", "draft_po") else "none"}
    rid = runner.create_run(options, g.user["id"], g.org)
    audit("start", "restock_run", rid, runner.describe_options(options))
    return {"id": rid}, 201


@app.post("/api/runs/<int:run_id>/resume")
@login_required("manager")
def api_resume(run_id):
    if not runner.resume_run(run_id, g.org):
        abort(409, "Only failed runs can be resumed")
    return {"ok": True}


def run_snapshot(run_id, after_event=0):
    run = db.one("SELECT * FROM runs WHERE id = ? AND org_id = ?", (run_id, g.org))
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
    if not db.one("SELECT id FROM runs WHERE id = ? AND org_id = ?", (run_id, g.org)):
        abort(404)
    org = g.org

    def gen():
        g.org = org  # the generator runs after the request context's g is torn down in some servers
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

    from flask import stream_with_context
    return Response(stream_with_context(gen()), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/healthz")
def healthz():
    db.one("SELECT 1 AS ok")
    return {"ok": True, "db": "postgres" if db.IS_PG else "sqlite", "mail": mailer.backend() or "off"}


@app.errorhandler(400)
@app.errorhandler(401)
@app.errorhandler(403)
@app.errorhandler(404)
@app.errorhandler(409)
@app.errorhandler(413)
@app.errorhandler(429)
def http_error(e):
    if request.path.startswith("/api/"):
        return {"error": e.description}, e.code
    return render_template("error.html", e=e), e.code


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), threaded=True, use_reloader=False)
