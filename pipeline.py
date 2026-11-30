"""The restock planner: the job StockPilot takes off your plate.

Each step is `fn(ctx) -> {"summary": {...}, "data": ...}`. The return value is
the step's checkpoint: it's saved to the database, and later steps (and a
worker resuming after a crash) read it with `ctx.output(step)` instead of
redoing the work.
"""

import random
import time

import db
import inventory
import supplier_api

SAFETY_DAYS = 3
TARGET_COVER_DAYS = 14
MAX_CALLS_PER_SUPPLIER = 3
BREAKER_THRESHOLD = 3


class StepFailed(Exception):
    """Permanent failure: retrying right away won't help."""


class SimulatedCrash(BaseException):
    """Stands in for the process dying. BaseException so nothing swallows it."""


def snapshot(ctx):
    with db.tx() as c:  # one transaction = one consistent picture
        products = inventory.product_rows(ctx.org_id, c)
        suppliers = c.query("SELECT * FROM suppliers WHERE org_id = ? AND active = 1", (ctx.org_id,))
        main = c.one("SELECT id FROM locations WHERE org_id = ? ORDER BY id LIMIT 1", (ctx.org_id,))
    if not main:
        raise StepFailed("This workspace has no locations yet. Add one in Settings")
    keep = ("id", "sku", "name", "category", "cost", "reorder_level", "primary_supplier_id",
            "backup_supplier_id", "on_hand", "on_order", "history")
    rows = [{k: p[k] for k in keep} for p in products]
    ctx.log(f"read {len(rows)} products with stock across all locations, open PO quantities, "
            f"28 days of sales and {len(suppliers)} suppliers in one transaction")
    return {"summary": {"products": len(rows), "suppliers": len(suppliers),
                        "open_po_units": sum(r["on_order"] for r in rows)},
            "data": {"products": rows, "suppliers": suppliers, "deliver_to": main["id"]}}


def forecast(ctx):
    snap = ctx.output("snapshot")["data"]
    rows = []
    for p in snap["products"]:
        daily, trend = inventory.forecast(p["history"])
        avail = p["on_hand"] + p["on_order"]
        cover = round(avail / daily, 1) if daily > 0.05 else None
        rows.append({**{k: v for k, v in p.items() if k != "history"},
                     "daily_demand": daily, "trend_pct": trend, "days_of_cover": cover})
    tight = min((r for r in rows if r["days_of_cover"] is not None), key=lambda r: r["days_of_cover"],
                default={"name": "n/a", "days_of_cover": "-"})
    ctx.log(f"forecast {len(rows)} products; tightest is {tight['name']} at {tight['days_of_cover']} days "
            "of cover (counting stock already on order)")
    return {"summary": {"forecast": len(rows), "method": "EWMA α=0.25 + 7-day mean",
                        "tightest": f"{tight['name']} ({tight['days_of_cover']}d)"},
            "data": rows}


def prioritize(ctx):
    rows = ctx.output("forecast")["data"]
    sup = {s["id"]: s for s in ctx.output("snapshot")["data"]["suppliers"]}
    picks = []
    for r in rows:
        primary = sup.get(r["primary_supplier_id"])
        if not primary:
            continue
        lead = primary["lead_time_days"]
        avail = r["on_hand"] + r["on_order"]
        low_cover = r["days_of_cover"] is not None and r["days_of_cover"] < lead + SAFETY_DAYS
        if low_cover or avail <= r["reorder_level"]:
            if r["daily_demand"] < 0.05 and r["on_hand"] == 0 and r["on_order"] == 0:
                reason = "out of stock, no recent sales: restocking at the reorder level"
            elif avail <= r["reorder_level"]:
                reason = f"{avail} available incl. on order, reorder level is {r['reorder_level']}"
            else:
                reason = f"runs out in {r['days_of_cover']}d, lead time is {lead}d"
            qty = inventory.suggested_qty(r["daily_demand"], lead, r["on_hand"], r["on_order"],
                                          r["reorder_level"], TARGET_COVER_DAYS)
            picks.append({**r, "qty": qty, "reason": reason, "lead_time_days": lead})
    picks.sort(key=lambda r: (r["days_of_cover"] is not None, r["days_of_cover"] or 0))
    ctx.log(f"{len(picks)} of {len(rows)} products need reordering")
    return {"summary": {"to_reorder": len(picks), "fine": len(rows) - len(picks),
                        "rule": f"cover < lead + {SAFETY_DAYS}d or ≤ reorder level"},
            "data": picks}


def quote(ctx):
    picks = ctx.output("prioritize")["data"]
    sup = {s["id"]: s for s in ctx.output("snapshot")["data"]["suppliers"]}
    done = {q["product_id"] for q in db.query("SELECT product_id FROM quotes WHERE run_id = ?", (ctx.run_id,))}
    if done:
        ctx.log(f"found {len(done)} quotes saved by an earlier attempt, reusing them", "recover")
    rng = random.Random()
    failures = {}
    calls_total = retries = fallbacks = 0
    for i, item in enumerate(picks):
        if item["id"] in done:
            continue
        if ctx.options.get("crash") == "quote" and i >= len(picks) // 2:
            ctx.crash()
        candidates = [(sup.get(item["primary_supplier_id"]), True), (sup.get(item["backup_supplier_id"]), False)]
        got, calls = None, 0
        for supplier, is_primary in candidates:
            if not supplier:
                continue
            if failures.get(supplier["id"], 0) >= BREAKER_THRESHOLD:
                ctx.log(f"circuit open for {supplier['name']}, skipping it", "warn")
                continue
            for attempt in range(1, MAX_CALLS_PER_SUPPLIER + 1):
                calls += 1
                try:
                    got = supplier_api.request_quote(supplier, item, item["qty"], ctx.options, is_primary, rng)
                    failures[supplier["id"]] = 0
                    break
                except supplier_api.SupplierError as e:
                    failures[supplier["id"]] = failures.get(supplier["id"], 0) + 1
                    if failures[supplier["id"]] >= BREAKER_THRESHOLD:
                        ctx.log(f"{supplier['name']}: {e}. {BREAKER_THRESHOLD} failures in a row, opening circuit", "warn")
                        break
                    if attempt == MAX_CALLS_PER_SUPPLIER:
                        ctx.log(f"{supplier['name']}: {e}. Out of retries", "warn")
                        break
                    wait = e.retry_after or (0.15 * 2 ** (attempt - 1) + rng.uniform(0, 0.05))
                    retries += 1
                    ctx.log(f"{supplier['name']}: {e}. Retry {attempt}/{MAX_CALLS_PER_SUPPLIER - 1} in {wait:.2f}s", "warn")
                    ctx.mark_retrying()
                    time.sleep(wait)
            if got:
                fb = 0 if is_primary else 1
                fallbacks += fb
                db.execute("INSERT INTO quotes (run_id, product_id, supplier_id, qty, unit_price, lead_time_days, "
                           "calls, used_fallback) VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
                           (ctx.run_id, item["id"], supplier["id"], item["qty"], got["unit_price"],
                            got["lead_time_days"], calls, fb))
                ctx.log(f"{item['name']} × {item['qty']}: ${got['unit_price']:.2f} each from {supplier['name']}"
                        + (" (backup supplier)" if fb else "") + (f" after {calls} calls" if calls > 1 else ""))
                ctx.mark_running()
                break
        calls_total += calls
        if not got:
            raise StepFailed(f"no supplier could quote {item['name']} ({item['category']}). "
                             "Quotes so far are saved; resume once suppliers are back")
    saved = db.query("SELECT q.*, s.name AS supplier FROM quotes q JOIN suppliers s ON s.id = q.supplier_id "
                     "WHERE q.run_id = ? ORDER BY q.product_id", (ctx.run_id,))
    return {"summary": {"quotes": len(saved), "reused_from_checkpoint": len(done), "supplier_calls": calls_total,
                        "retries": retries, "backup_suppliers_used": fallbacks},
            "data": saved}


def draft_po(ctx):
    quotes = ctx.output("quote")["data"]
    deliver_to = ctx.output("snapshot")["data"]["deliver_to"]
    by_supplier = {}
    for q in quotes:
        by_supplier.setdefault(q["supplier_id"], []).append((q["product_id"], q["qty"], q["unit_price"]))
    new = 0
    po_ids = []
    with db.tx() as c:  # all POs or none
        for supplier_id, lines in sorted(by_supplier.items()):
            po_id, created = inventory.create_po(c, ctx.org_id, ctx.user_id, supplier_id, deliver_to, lines,
                                                 notes=f"Drafted by restock run #{ctx.run_id}",
                                                 source="planner", run_id=ctx.run_id)
            new += created
            po_ids.append(po_id)
    existing = len(po_ids) - new
    ctx.log(f"wrote {new} draft purchase orders ({len(quotes)} lines) in one transaction"
            + (f"; {existing} already existed from the crashed attempt, and UNIQUE(run_id, supplier_id) "
               "stopped duplicates" if existing else ""), "recover" if existing else "info")
    if ctx.options.get("crash") == "draft_po":
        ctx.crash()
    return {"summary": {"draft_pos": len(po_ids), "created_now": new, "already_existed": existing},
            "data": po_ids}


def report(ctx):
    po_ids = ctx.output("draft_po")["data"]
    picks = {p["id"]: p for p in ctx.output("prioritize")["data"]}
    rows = []
    if po_ids:
        rows = db.query(
            "SELECT l.po_id, l.product_id, l.qty, l.unit_cost, p.name, p.sku, s.name AS supplier, "
            "s.lead_time_days, q.used_fallback FROM po_lines l JOIN purchase_orders o ON o.id = l.po_id "
            "JOIN products p ON p.id = l.product_id JOIN suppliers s ON s.id = o.supplier_id "
            "LEFT JOIN quotes q ON q.run_id = o.run_id AND q.product_id = l.product_id "
            f"WHERE l.po_id IN ({','.join('?' * len(po_ids))}) ORDER BY l.qty * l.unit_cost DESC", po_ids)
    for r in rows:
        r["total"] = round(r["qty"] * r["unit_cost"], 2)
        r["reason"] = picks.get(r["product_id"], {}).get("reason")
    total = round(sum(r["total"] for r in rows), 2)
    ctx.log(f"plan ready: {len(rows)} lines on {len(po_ids)} draft POs, ${total:,.2f}. "
            "Review and send them from Purchase orders")
    return {"summary": {"lines": len(rows), "draft_pos": len(po_ids), "total_spend": total}, "data": rows}


STEPS = [
    ("snapshot", "Read inventory",
     "Reads on-hand stock across every location, units already on order, 28 days of sales and the supplier "
     "list in one transaction, so the plan is built from one consistent snapshot.", snapshot, ["db"]),
    ("forecast", "Forecast demand",
     "Estimates daily demand per product (EWMA blended with the 7-day mean) and how many days the stock "
     "on hand plus on order will last.", forecast, []),
    ("prioritize", "Pick what to reorder",
     "Flags products that will run out before a delivery could arrive (lead time + 3 safety days) or are at "
     "their reorder level, and sizes each order to cover 14 days after it lands.", prioritize, []),
    ("quote", "Get supplier quotes",
     "Asks each product's primary supplier for a price, retrying with exponential backoff. After 3 failures "
     "in a row a circuit breaker opens and the backup supplier is used instead. Each quote is saved the "
     "moment it arrives.", quote, ["supplier", "db"]),
    ("draft_po", "Draft purchase orders",
     "Groups lines by supplier and writes one draft PO each, all in one transaction. UNIQUE(run_id, supplier_id) "
     "makes it safe to re-run after a crash.", draft_po, ["db"]),
    ("report", "Summarize the plan",
     "Builds the restock plan: what to order, from whom, why, and the total spend. The drafts wait in "
     "Purchase orders for a person to review and send.", report, ["db"]),
]
STEP_KEYS = [s[0] for s in STEPS]
