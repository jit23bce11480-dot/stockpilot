"""Inventory domain logic. Every stock change goes through `apply_movement`.

Stock is never edited directly. Each change is written as an immutable
movement (receive, sale, adjust, transfer, ...) in the same transaction that
updates the `stock` table. That gives a full audit trail, and the ledger
always sums to what's on the shelf (tests/test_inventory.py checks it).
"""

import math
import time

import db

DAY = 86400


class InventoryError(Exception):
    """A business-rule violation shown to the user (e.g. not enough stock)."""


def owned(c, org, table, row_id, what="record"):
    """Fetch a row only if it belongs to this workspace. Another workspace's id looks like 'not found'."""
    try:
        row_id = int(row_id)
    except (TypeError, ValueError):
        raise InventoryError(f"Pick a {what}")
    row = c.one(f"SELECT * FROM {table} WHERE id = ? AND org_id = ?", (row_id, org))
    if not row:
        raise InventoryError(f"That {what} doesn't exist")
    return row


def apply_movement(c, org, product_id, location_id, delta, kind, user_id=None,
                   ref_type=None, ref_id=None, note=None):
    """Callers must already have checked that the product and location belong to `org`."""
    if delta == 0:
        return
    if delta < 0:
        # The WHERE clause makes "check stock, then subtract" a single atomic
        # statement, so two people selling the last unit can't both succeed.
        n = c.execute("UPDATE stock SET qty = qty + ? WHERE product_id = ? AND location_id = ? "
                      "AND qty + ? >= 0", (delta, product_id, location_id, delta))
        if n == 0:
            p = c.one("SELECT name FROM products WHERE id = ?", (product_id,))
            have = c.one("SELECT qty FROM stock WHERE product_id = ? AND location_id = ?",
                         (product_id, location_id))
            loc = c.one("SELECT name FROM locations WHERE id = ?", (location_id,))
            raise InventoryError(f"Not enough {p['name'] if p else 'stock'} at "
                                 f"{loc['name'] if loc else 'that location'}: have "
                                 f"{have['qty'] if have else 0}, need {-delta}")
    else:
        c.execute("INSERT INTO stock (product_id, location_id, qty) VALUES (?, ?, ?) "
                  "ON CONFLICT (product_id, location_id) DO UPDATE SET qty = stock.qty + excluded.qty",
                  (product_id, location_id, delta))
    c.execute("INSERT INTO movements (org_id, ts, product_id, location_id, qty_delta, kind, ref_type, ref_id, "
              "user_id, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
              (org, time.time(), product_id, location_id, delta, kind, ref_type, ref_id, user_id, note))


def _int(v, name, minimum=None):
    try:
        v = int(v)
    except (TypeError, ValueError):
        raise InventoryError(f"{name} must be a whole number")
    if minimum is not None and v < minimum:
        raise InventoryError(f"{name} must be at least {minimum}")
    return v


# ---------------------------------------------------------------------------
# Stock operations
# ---------------------------------------------------------------------------

def adjust(org, user_id, product_id, location_id, counted, reason, kind="adjust"):
    counted = _int(counted, "Counted quantity", 0)
    if not (reason or "").strip():
        raise InventoryError("Give a reason for the adjustment (e.g. cycle count, damaged)")
    with db.tx() as c:
        product_id = owned(c, org, "products", product_id, "product")["id"]
        location_id = owned(c, org, "locations", location_id, "location")["id"]
        row = c.one("SELECT qty FROM stock WHERE product_id = ? AND location_id = ?", (product_id, location_id))
        delta = counted - (row["qty"] if row else 0)
        apply_movement(c, org, product_id, location_id, delta, kind, user_id, note=reason.strip())
        db.audit(c, org, user_id, "adjust", "product", product_id, f"{delta:+d} ({reason.strip()})")
    return delta


def transfer(org, user_id, product_id, from_loc, to_loc, qty):
    qty = _int(qty, "Quantity", 1)
    with db.tx() as c:
        product_id = owned(c, org, "products", product_id, "product")["id"]
        a = owned(c, org, "locations", from_loc, "location")
        b = owned(c, org, "locations", to_loc, "location")
        if a["id"] == b["id"]:
            raise InventoryError("Pick two different locations")
        apply_movement(c, org, product_id, a["id"], -qty, "transfer_out", user_id, note=f"to {b['code']}")
        apply_movement(c, org, product_id, b["id"], qty, "transfer_in", user_id, note=f"from {a['code']}")
        db.audit(c, org, user_id, "transfer", "product", product_id, f"{qty} from {a['code']} to {b['code']}")


def create_sale(org, user_id, location_id, customer, lines):
    try:
        lines = [(int(p), _int(q, "Quantity", 1)) for p, q in lines if p and str(q).strip()]
    except ValueError:
        raise InventoryError("Pick a product for every line")
    if not lines:
        raise InventoryError("Add at least one product")
    merged = {}
    for p, q in lines:
        merged[p] = merged.get(p, 0) + q
    with db.tx() as c:
        location_id = owned(c, org, "locations", location_id, "location")["id"]
        prices = {r["id"]: r["price"] for r in c.query(
            f"SELECT id, price FROM products WHERE org_id = ? AND id IN ({','.join('?' * len(merged))})",
            [org, *merged])}
        if set(prices) != set(merged):
            raise InventoryError("One of the products doesn't exist")
        total = round(sum(prices[p] * q for p, q in merged.items()), 2)
        sale_id = c.one("INSERT INTO sales (org_id, customer, location_id, ts, user_id, total) VALUES (?, ?, ?, ?, ?, ?) "
                        "RETURNING id", (org, (customer or "").strip()[:120] or None, location_id, time.time(), user_id,
                                         total))["id"]
        for p, q in merged.items():
            c.execute("INSERT INTO sale_lines (sale_id, product_id, qty, unit_price) VALUES (?, ?, ?, ?)",
                      (sale_id, p, q, prices[p]))
            apply_movement(c, org, p, location_id, -q, "sale", user_id, "sale", sale_id)
        db.audit(c, org, user_id, "create", "sale", sale_id, f"${total:,.2f}")
    return sale_id


# ---------------------------------------------------------------------------
# Purchase orders: draft -> sent -> partial -> received   (or -> cancelled)
# ---------------------------------------------------------------------------

def create_po(c, org, user_id, supplier_id, location_id, lines, notes=None, source="manual", run_id=None):
    """lines: [(product_id, qty, unit_cost)]. Uses the caller's transaction."""
    supplier_id = owned(c, org, "suppliers", supplier_id, "supplier")["id"]
    location_id = owned(c, org, "locations", location_id, "location")["id"]
    ids = {int(p) for p, _q, _c in lines}
    if ids and c.one(f"SELECT COUNT(*) AS n FROM products WHERE org_id = ? AND id IN ({','.join('?' * len(ids))})",
                     [org, *ids])["n"] != len(ids):
        raise InventoryError("One of the products doesn't exist")
    po = c.one("INSERT INTO purchase_orders (org_id, supplier_id, location_id, status, source, run_id, notes, "
               "created_at, created_by) VALUES (?, ?, ?, 'draft', ?, ?, ?, ?, ?) "
               "ON CONFLICT DO NOTHING RETURNING id",
               (org, supplier_id, location_id, source, run_id, notes, time.time(), user_id))
    if po is None:  # planner re-ran after a crash: the PO already exists
        po = c.one("SELECT id FROM purchase_orders WHERE run_id = ? AND supplier_id = ?", (run_id, supplier_id))
        created = False
    else:
        created = True
    for pid, qty, cost in lines:
        c.execute("INSERT INTO po_lines (po_id, product_id, qty, unit_cost) VALUES (?, ?, ?, ?) "
                  "ON CONFLICT DO NOTHING", (po["id"], pid, qty, cost))
    if created:
        db.audit(c, org, user_id, "create", "purchase_order", po["id"], source)
    return po["id"], created


def create_manual_po(org, user_id, supplier_id, location_id, lines, notes):
    parsed = []
    for p, q, cost in lines:
        if not p or not str(q).strip():
            continue
        try:
            cost = float(cost)
        except (TypeError, ValueError):
            raise InventoryError("Unit cost must be a number")
        if cost < 0:
            raise InventoryError("Unit cost can't be negative")
        try:
            parsed.append((int(p), _int(q, "Quantity", 1), cost))
        except ValueError:
            raise InventoryError("Pick a product for every line")
    if not parsed:
        raise InventoryError("Add at least one line")
    if len({p for p, _, _ in parsed}) != len(parsed):
        raise InventoryError("Each product can appear only once per PO")
    with db.tx() as c:
        po_id, _ = create_po(c, org, user_id, supplier_id, location_id, parsed, (notes or "")[:1000] or None)
    return po_id


def transition_po(org, user_id, po_id, action):
    with db.tx() as c:
        po = c.one("SELECT po.*, s.lead_time_days FROM purchase_orders po JOIN suppliers s "
                   "ON s.id = po.supplier_id WHERE po.id = ? AND po.org_id = ?", (po_id, org))
        if not po:
            raise InventoryError("Purchase order not found")
        if action == "send":
            if po["status"] != "draft":
                raise InventoryError("Only draft orders can be sent")
            now = time.time()
            c.execute("UPDATE purchase_orders SET status = 'sent', sent_at = ?, expected_at = ? WHERE id = ?",
                      (now, now + po["lead_time_days"] * DAY, po_id))
        elif action == "cancel":
            if po["status"] not in ("draft", "sent"):
                raise InventoryError("Only draft or sent orders can be cancelled")
            c.execute("UPDATE purchase_orders SET status = 'cancelled', closed_at = ? WHERE id = ?",
                      (time.time(), po_id))
        else:
            raise InventoryError("Unknown action")
        db.audit(c, org, user_id, action, "purchase_order", po_id)


def receive_po(org, user_id, po_id, quantities):
    """quantities: {line_id: qty_received_now}"""
    with db.tx() as c:
        po = c.one("SELECT * FROM purchase_orders WHERE id = ? AND org_id = ?", (po_id, org))
        if not po or po["status"] not in ("sent", "partial"):
            raise InventoryError("Only sent or partially received orders can be received")
        lines = {l["id"]: l for l in c.query("SELECT * FROM po_lines WHERE po_id = ?", (po_id,))}
        got_any = False
        for line_id, qty in quantities.items():
            qty = _int(qty or 0, "Received quantity", 0)
            try:
                line = lines.get(int(line_id))
            except ValueError:
                continue
            if not line or qty == 0:
                continue
            remaining = line["qty"] - line["received_qty"]
            if qty > remaining:
                raise InventoryError(f"Line {line_id}: only {remaining} left to receive")
            c.execute("UPDATE po_lines SET received_qty = received_qty + ? WHERE id = ?", (qty, line["id"]))
            apply_movement(c, org, line["product_id"], po["location_id"], qty, "receive", user_id, "po", po_id)
            got_any = True
        if not got_any:
            raise InventoryError("Enter a quantity for at least one line")
        open_left = c.one("SELECT COUNT(*) AS n FROM po_lines WHERE po_id = ? AND received_qty < qty", (po_id,))["n"]
        status = "partial" if open_left else "received"
        c.execute("UPDATE purchase_orders SET status = ?, closed_at = ? WHERE id = ?",
                  (status, time.time() if status == "received" else None, po_id))
        db.audit(c, org, user_id, "receive", "purchase_order", po_id, status)
    return status


# ---------------------------------------------------------------------------
# Read models
# ---------------------------------------------------------------------------

def product_rows(org, c=None, where="p.active = 1", params=()):
    """Products with on-hand, on-order and demand figures, as used by every list screen."""
    def run(c):
        rows = c.query(
            "SELECT p.*, ps.name AS supplier, ps.lead_time_days, "
            "COALESCE((SELECT SUM(qty) FROM stock s WHERE s.product_id = p.id), 0) AS on_hand, "
            "COALESCE((SELECT SUM(l.qty - l.received_qty) FROM po_lines l JOIN purchase_orders o "
            "  ON o.id = l.po_id WHERE l.product_id = p.id AND o.status IN ('sent', 'partial')), 0) AS on_order "
            f"FROM products p LEFT JOIN suppliers ps ON ps.id = p.primary_supplier_id "
            f"WHERE p.org_id = ? AND ({where}) ORDER BY p.name", (org, *params))
        demand = demand_by_product(c, org)
        for r in rows:
            d = demand.get(r["id"], {"daily": 0.0, "trend": 0.0, "history": []})
            r["daily_demand"] = d["daily"]
            r["trend_pct"] = d["trend"]
            r["history"] = d["history"]
            r["days_of_cover"] = round(r["on_hand"] / d["daily"], 1) if d["daily"] > 0.05 else None
            r["value"] = r["on_hand"] * r["cost"]
            lead = r["lead_time_days"] or 7
            if r["on_hand"] == 0:
                r["health"] = "out"
            elif r["on_hand"] <= r["reorder_level"] or (r["days_of_cover"] is not None and r["days_of_cover"] < lead):
                r["health"] = "low"
            elif r["days_of_cover"] is not None and r["days_of_cover"] > 120:
                r["health"] = "excess"
            else:
                r["health"] = "ok"
        return rows
    if c is not None:
        return run(c)
    with db.tx() as c:
        return run(c)


def daily_sales(c, org, days=28, product_id=None):
    """{product_id: [units sold per day, oldest first]} for the last `days` days."""
    now = time.time()
    sql = "SELECT product_id, ts, qty_delta FROM movements WHERE org_id = ? AND kind = 'sale' AND ts >= ?"
    params = [org, now - days * DAY]
    if product_id:
        sql += " AND product_id = ?"
        params.append(product_id)
    out = {}
    for r in c.query(sql, params):
        idx = days - 1 - min(days - 1, int((now - r["ts"]) // DAY))
        out.setdefault(r["product_id"], [0] * days)[idx] += -r["qty_delta"]
    return out


def forecast(history):
    """Daily demand from a sales history: EWMA blended with the 7-day mean, plus trend."""
    if not history:
        return 0.0, 0.0
    ewma = history[0]
    for q in history[1:]:
        ewma = 0.25 * q + 0.75 * ewma
    last7 = sum(history[-7:]) / max(1, len(history[-7:]))
    prior = sum(history[:-7]) / max(1, len(history[:-7]))
    trend = (last7 - prior) / prior * 100 if prior else 0.0
    return round(max(0.0, (ewma + last7) / 2), 2), round(trend, 1)


def demand_by_product(c, org):
    out = {}
    for pid, hist in daily_sales(c, org).items():
        daily, trend = forecast(hist)
        out[pid] = {"daily": daily, "trend": trend, "history": hist}
    return out


def suggested_qty(daily, lead, on_hand, on_order, reorder_level, target_days=14, pack=5):
    need = daily * (lead + target_days) - on_hand - on_order
    return max(reorder_level, math.ceil(max(need, 0) / pack) * pack)
