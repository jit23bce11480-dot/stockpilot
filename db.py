"""Database layer: PostgreSQL when DATABASE_URL is set (Replit), SQLite otherwise.

    db.query(sql, params) -> list[dict]     db.one(...) -> dict | None
    db.execute(sql, params) -> rowcount     with db.tx() as c: (same methods, one transaction)

SQL uses `?` placeholders; they're rewritten to `%s` for Postgres.
"""

import contextlib
import os
import random
import sqlite3
import threading
import time

from werkzeug.security import generate_password_hash

DATABASE_URL = os.environ.get("DATABASE_URL", "")
IS_PG = DATABASE_URL.startswith(("postgres://", "postgresql://"))
SQLITE_PATH = os.environ.get("SQLITE_PATH", os.path.join(os.path.dirname(__file__), "stockpilot.db"))

_pool = None
_pool_lock = threading.Lock()


def _pg_pool():
    global _pool
    with _pool_lock:
        if _pool is None:
            from psycopg2.pool import ThreadedConnectionPool
            _pool = ThreadedConnectionPool(1, 20, DATABASE_URL)
        return _pool


class _Conn:
    def __init__(self, raw):
        self.raw = raw

    def _cur(self):
        if IS_PG:
            from psycopg2.extras import RealDictCursor
            return self.raw.cursor(cursor_factory=RealDictCursor)
        return self.raw.cursor()

    def query(self, sql, params=()):
        cur = self._cur()
        cur.execute(sql.replace("?", "%s") if IS_PG else sql, tuple(params))
        return [dict(r) for r in cur.fetchall()] if cur.description else []

    def one(self, sql, params=()):
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def execute(self, sql, params=()):
        cur = self._cur()
        cur.execute(sql.replace("?", "%s") if IS_PG else sql, tuple(params))
        return cur.rowcount


@contextlib.contextmanager
def tx():
    if IS_PG:
        pool = _pg_pool()
        raw = pool.getconn()
        try:
            yield _Conn(raw)
            raw.commit()
        except BaseException:
            raw.rollback()
            raise
        finally:
            pool.putconn(raw)
    else:
        raw = sqlite3.connect(SQLITE_PATH, timeout=15, isolation_level=None)
        raw.row_factory = sqlite3.Row
        raw.execute("PRAGMA busy_timeout = 15000")
        raw.execute("PRAGMA foreign_keys = ON")
        try:
            raw.execute("BEGIN IMMEDIATE")
            yield _Conn(raw)
            raw.execute("COMMIT")
        except BaseException:
            raw.execute("ROLLBACK")
            raise
        finally:
            raw.close()


def query(sql, params=()):
    with tx() as c:
        return c.query(sql, params)


def one(sql, params=()):
    with tx() as c:
        return c.one(sql, params)


def execute(sql, params=()):
    with tx() as c:
        return c.execute(sql, params)


# ---------------------------------------------------------------------------


PK = "SERIAL PRIMARY KEY" if IS_PG else "INTEGER PRIMARY KEY AUTOINCREMENT"
F = "DOUBLE PRECISION" if IS_PG else "REAL"
SCHEMA_VERSION = "2"

# Every business table carries org_id: each sign-up gets its own private workspace
# ("org"), and every query is filtered by it. Child tables (stock, po_lines, ...)
# are reached only through a parent that has already been checked.
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS orgs (
    id {PK}, name TEXT NOT NULL, is_demo INTEGER NOT NULL DEFAULT 0, created_at {F} NOT NULL
);
CREATE TABLE IF NOT EXISTS users (
    id {PK}, org_id INTEGER NOT NULL REFERENCES orgs(id), username TEXT NOT NULL UNIQUE,
    email TEXT UNIQUE, email_verified INTEGER NOT NULL DEFAULT 0, name TEXT NOT NULL,
    password_hash TEXT NOT NULL, role TEXT NOT NULL, created_at {F} NOT NULL
);
CREATE TABLE IF NOT EXISTS invites (
    id {PK}, org_id INTEGER NOT NULL REFERENCES orgs(id), email TEXT NOT NULL, role TEXT NOT NULL,
    nonce TEXT NOT NULL UNIQUE, invited_by INTEGER, created_at {F} NOT NULL, accepted_at {F}
);
CREATE TABLE IF NOT EXISTS locations (
    id {PK}, org_id INTEGER NOT NULL REFERENCES orgs(id), code TEXT NOT NULL, name TEXT NOT NULL,
    UNIQUE (org_id, code)
);
CREATE TABLE IF NOT EXISTS suppliers (
    id {PK}, org_id INTEGER NOT NULL REFERENCES orgs(id), name TEXT NOT NULL, contact TEXT, email TEXT,
    phone TEXT, lead_time_days INTEGER NOT NULL, price_factor {F} NOT NULL DEFAULT 1,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS products (
    id {PK}, org_id INTEGER NOT NULL REFERENCES orgs(id), sku TEXT NOT NULL, name TEXT NOT NULL,
    category TEXT NOT NULL, unit TEXT NOT NULL DEFAULT 'ea', cost {F} NOT NULL, price {F} NOT NULL,
    reorder_level INTEGER NOT NULL, primary_supplier_id INTEGER REFERENCES suppliers(id),
    backup_supplier_id INTEGER REFERENCES suppliers(id), active INTEGER NOT NULL DEFAULT 1,
    created_at {F} NOT NULL, UNIQUE (org_id, sku)
);
CREATE TABLE IF NOT EXISTS stock (
    product_id INTEGER NOT NULL REFERENCES products(id),
    location_id INTEGER NOT NULL REFERENCES locations(id),
    qty INTEGER NOT NULL CHECK (qty >= 0),
    PRIMARY KEY (product_id, location_id)
);
CREATE TABLE IF NOT EXISTS movements (
    id {PK}, org_id INTEGER NOT NULL REFERENCES orgs(id), ts {F} NOT NULL,
    product_id INTEGER NOT NULL REFERENCES products(id), location_id INTEGER NOT NULL REFERENCES locations(id),
    qty_delta INTEGER NOT NULL, kind TEXT NOT NULL, ref_type TEXT, ref_id INTEGER, user_id INTEGER, note TEXT
);
CREATE INDEX IF NOT EXISTS movements_product ON movements(product_id, ts);
CREATE INDEX IF NOT EXISTS movements_org_kind_ts ON movements(org_id, kind, ts);
CREATE TABLE IF NOT EXISTS purchase_orders (
    id {PK}, org_id INTEGER NOT NULL REFERENCES orgs(id), supplier_id INTEGER NOT NULL REFERENCES suppliers(id),
    location_id INTEGER NOT NULL REFERENCES locations(id), status TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'manual', run_id INTEGER, notes TEXT,
    created_at {F} NOT NULL, created_by INTEGER, sent_at {F}, expected_at {F}, closed_at {F},
    emailed_at {F}, UNIQUE (run_id, supplier_id)
);
CREATE TABLE IF NOT EXISTS po_lines (
    id {PK}, po_id INTEGER NOT NULL REFERENCES purchase_orders(id),
    product_id INTEGER NOT NULL REFERENCES products(id), qty INTEGER NOT NULL CHECK (qty > 0),
    received_qty INTEGER NOT NULL DEFAULT 0, unit_cost {F} NOT NULL,
    UNIQUE (po_id, product_id)
);
CREATE TABLE IF NOT EXISTS sales (
    id {PK}, org_id INTEGER NOT NULL REFERENCES orgs(id), customer TEXT,
    location_id INTEGER NOT NULL REFERENCES locations(id), ts {F} NOT NULL, user_id INTEGER, total {F} NOT NULL
);
CREATE TABLE IF NOT EXISTS sale_lines (
    id {PK}, sale_id INTEGER NOT NULL REFERENCES sales(id),
    product_id INTEGER NOT NULL REFERENCES products(id), qty INTEGER NOT NULL CHECK (qty > 0),
    unit_price {F} NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log (
    id {PK}, org_id INTEGER NOT NULL REFERENCES orgs(id), ts {F} NOT NULL, user_id INTEGER,
    action TEXT NOT NULL, entity TEXT, entity_id INTEGER, detail TEXT
);
CREATE INDEX IF NOT EXISTS audit_org ON audit_log(org_id, id);
CREATE TABLE IF NOT EXISTS runs (
    id {PK}, org_id INTEGER NOT NULL REFERENCES orgs(id), status TEXT NOT NULL, options TEXT NOT NULL,
    created_by INTEGER, created_at {F} NOT NULL, started_at {F}, finished_at {F},
    lease_owner TEXT, lease_expires {F}, workers_used INTEGER NOT NULL DEFAULT 0,
    crashed INTEGER NOT NULL DEFAULT 0, error TEXT
);
CREATE TABLE IF NOT EXISTS run_steps (
    run_id INTEGER NOT NULL REFERENCES runs(id), step TEXT NOT NULL, position INTEGER NOT NULL,
    status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, started_at {F}, finished_at {F},
    duration_ms {F}, output TEXT, error TEXT, PRIMARY KEY (run_id, step)
);
CREATE TABLE IF NOT EXISTS run_events (
    id {PK}, run_id INTEGER NOT NULL REFERENCES runs(id), step TEXT, ts {F} NOT NULL,
    level TEXT NOT NULL, worker TEXT, message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS run_events_run ON run_events(run_id, id);
CREATE TABLE IF NOT EXISTS quotes (
    run_id INTEGER NOT NULL REFERENCES runs(id), product_id INTEGER NOT NULL REFERENCES products(id),
    supplier_id INTEGER NOT NULL REFERENCES suppliers(id), qty INTEGER NOT NULL,
    unit_price {F} NOT NULL, lead_time_days INTEGER NOT NULL, calls INTEGER NOT NULL,
    used_fallback INTEGER NOT NULL, PRIMARY KEY (run_id, product_id)
)
"""

# Children first, so deletes never trip a foreign key.
ALL_TABLES = ["quotes", "run_events", "run_steps", "runs", "audit_log", "sale_lines", "sales", "po_lines",
              "purchase_orders", "movements", "stock", "products", "suppliers", "locations", "invites", "users",
              "orgs", "meta"]

DEMO_USERS = [
    ("admin", "Ava Admin", "admin123", "admin"),
    ("manager", "Max Manager", "manager123", "manager"),
    ("staff", "Sam Staff", "staff123", "staff"),
]
LOCATIONS = [("MAIN", "Main Warehouse"), ("CITY", "City Store")]
# name, contact, email, phone, lead days, price factor
SUPPLIERS = [
    ("TechWorld Inc.", "John Smith", "orders@techworld.example", "555-1001", 5, 1.00),
    ("Globex Electronics", "Mei Chen", "sales@globex.example", "555-1006", 7, 1.06),
    ("AccessPro Ltd.", "Emma Johnson", "emma@accesspro.example", "555-1002", 3, 1.00),
    ("CableCo Direct", "Raj Patel", "raj@cableco.example", "555-1007", 4, 1.09),
    ("OfficeFurn Co.", "Bob Williams", "bob@officefurn.example", "555-1003", 7, 1.00),
    ("SitWell Supply", "Lena Ortiz", "lena@sitwell.example", "555-1008", 9, 0.97),
    ("PaperMills Ltd.", "Alice Brown", "alice@papermills.example", "555-1004", 2, 1.00),
    ("QuickPaper", "Tom Reed", "tom@quickpaper.example", "555-1009", 3, 1.12),
    ("PeriphWorld", "Carlos Diaz", "carlos@periph.example", "555-1005", 4, 1.00),
    ("KeyMouse Hub", "Nora Kim", "nora@keymouse.example", "555-1010", 5, 1.04),
]
# sku, name, category, cost, price, reorder, primary, backup, MAIN stock, CITY stock, daily demand
PRODUCTS = [
    ("EL-LAP-15", 'Laptop 15" Pro', "Electronics", 980, 1299.99, 20, 1, 2, 110, 32, 3.1),
    ("EL-MON-27", 'Monitor 27" IPS', "Electronics", 290, 459.99, 10, 1, 2, 48, 15, 5.2),
    ("EL-CAM-HD", "Webcam 1080p", "Electronics", 41, 99.99, 15, 1, 2, 18, 8, 4.4),
    ("EL-SPK-BT", "Bluetooth Speaker", "Electronics", 33, 79.99, 12, 1, 2, 64, 22, 2.2),
    ("AC-HUB-07", "USB-C Hub 7-Port", "Accessories", 22, 49.99, 30, 3, 4, 170, 45, 6.5),
    ("AC-CAB-2M", "USB-C Cable 2m", "Accessories", 3.2, 15.99, 30, 3, 4, 2, 0, 5.0),
    ("AC-SLV-14", "Laptop Sleeve 14\"", "Accessories", 9, 29.99, 20, 3, 4, 55, 18, 1.8),
    ("FU-CHR-ER", "Office Chair Ergo", "Furniture", 210, 399.00, 15, 5, 6, 9, 3, 1.4),
    ("FU-DSK-ST", "Standing Desk", "Furniture", 380, 649.00, 5, 5, 6, 6, 2, 0.6),
    ("ST-PAP-A4", "Printer Paper A4 (ream)", "Stationery", 4.1, 12.50, 50, 7, 8, 14, 6, 9.5),
    ("ST-PEN-BX", "Gel Pens (box of 12)", "Stationery", 3.5, 9.99, 25, 7, 8, 120, 40, 2.0),
    ("PE-KEY-MX", "Mechanical Keyboard", "Peripherals", 61, 129.00, 25, 9, 10, 60, 27, 4.8),
    ("PE-MOU-WL", "Wireless Mouse", "Peripherals", 24, 59.99, 40, 9, 10, 100, 34, 7.9),
    ("PE-HDS-NC", "Noise-Cancelling Headset", "Peripherals", 72, 149.00, 10, 9, 10, 0, 0, 0.0),
]
HISTORY_DAYS = 90


def init():
    """Create tables; seed the public demo workspace on a fresh database.

    Version 1 (before workspaces existed) held demo data only, so upgrading
    rebuilds the database from scratch instead of migrating it."""
    with tx() as c:
        has_meta = c.one("SELECT 1 AS x FROM information_schema.tables WHERE table_name = 'meta'" if IS_PG else
                         "SELECT 1 AS x FROM sqlite_master WHERE type = 'table' AND name = 'meta'")
        version = c.one("SELECT value FROM meta WHERE key = 'schema'") if has_meta else None
        if not version or version["value"] != SCHEMA_VERSION:
            for t in ALL_TABLES:
                c.execute(f"DROP TABLE IF EXISTS {t}" + (" CASCADE" if IS_PG else ""))
        for stmt in SCHEMA.split(";"):
            if stmt.strip():
                c.execute(stmt)
        if not version or version["value"] != SCHEMA_VERSION:
            c.execute("INSERT INTO meta (key, value) VALUES ('schema', ?)", (SCHEMA_VERSION,))
        if not c.one("SELECT id FROM orgs WHERE is_demo = 1"):
            org = c.one("INSERT INTO orgs (name, is_demo, created_at) VALUES ('Demo Co.', 1, ?) RETURNING id",
                        (time.time(),))["id"]
            seed_demo_users(c, org)
            seed_sample_data(c, org)


def demo_org_id():
    row = one("SELECT id FROM orgs WHERE is_demo = 1")
    return row["id"] if row else None


def seed_demo_users(c, org):
    for u, name, pw, role in DEMO_USERS:
        c.execute("INSERT INTO users (org_id, username, email, email_verified, name, password_hash, role, created_at) "
                  "VALUES (?, ?, NULL, 1, ?, ?, ?, ?)", (org, u, name, generate_password_hash(pw), role, time.time()))


def seed_sample_data(c, org, user_id=None):
    """Fill a workspace with a realistic sample business: suppliers, products, 90 days of sales, a few POs."""
    now = time.time()
    loc = [c.one("INSERT INTO locations (org_id, code, name) VALUES (?, ?, ?) RETURNING id", (org, code, name))["id"]
           for code, name in LOCATIONS]
    sup = [c.one("INSERT INTO suppliers (org_id, name, contact, email, phone, lead_time_days, price_factor) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id", (org, *s))["id"] for s in SUPPLIERS]
    rng = random.Random(7)  # deterministic: every sample workspace looks the same
    pids = {}
    for sku, name, cat, cost, price, reorder, prim, back, main, city, demand in PRODUCTS:
        pid = c.one("INSERT INTO products (org_id, sku, name, category, cost, price, reorder_level, "
                    "primary_supplier_id, backup_supplier_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "RETURNING id", (org, sku, name, cat, cost, price, reorder, sup[prim - 1], sup[back - 1],
                                     now - 100 * 86400))["id"]
        pids[sku] = pid
        for lid, qty in ((loc[0], main), (loc[1], city)):
            c.execute("INSERT INTO stock (product_id, location_id, qty) VALUES (?, ?, ?)", (pid, lid, qty))
        sold = {loc[0]: 0, loc[1]: 0}
        # 90 days of point-of-sale history: one aggregated movement per product, location and day.
        for d in range(HISTORY_DAYS, 0, -1):
            day_ts = now - (d - 0.5) * 86400  # mid-bucket: day d lands in bucket d-1
            weekday = time.gmtime(day_ts).tm_wday
            factor = (0.55 if weekday >= 5 else 1.12) * (0.8 + 0.4 * (HISTORY_DAYS - d) / HISTORY_DAYS)
            for lid, share in ((loc[0], 0.65), (loc[1], 0.35)):
                q = max(0, round(rng.gauss(demand * share * factor, demand * share * 0.35)))
                if q:
                    sold[lid] += q
                    c.execute("INSERT INTO movements (org_id, ts, product_id, location_id, qty_delta, kind, "
                              "ref_type, note) VALUES (?, ?, ?, ?, ?, 'sale', 'pos', 'POS daily import')",
                              (org, day_ts, pid, lid, -q))
        # Opening balance, so the movement ledger always sums to the stock table.
        received = 20 if sku == "EL-MON-27" else 0
        for lid, qty in ((loc[0], main), (loc[1], city)):
            c.execute("INSERT INTO movements (org_id, ts, product_id, location_id, qty_delta, kind, note) "
                      "VALUES (?, ?, ?, ?, ?, 'opening', 'Opening balance')",
                      (org, now - (HISTORY_DAYS + 1) * 86400, pid, lid,
                       qty + sold[lid] - (received if lid == loc[0] else 0)))
    # A few purchase orders in different states, so the PO screens aren't empty.
    _seed_po(c, org, sup[0], loc[0], "received", [(pids["EL-MON-27"], 20, 290)], now - 20 * 86400, user_id)
    _seed_po(c, org, sup[4], loc[0], "sent", [(pids["FU-CHR-ER"], 10, 210)], now - 2 * 86400, user_id)
    _seed_po(c, org, sup[8], loc[0], "draft", [(pids["PE-MOU-WL"], 30, 24)], now - 3600, user_id)
    audit(c, org, user_id, "seed", "workspace", None, "Sample data added")


def _seed_po(c, org, supplier_id, location_id, status, lines, ts, user_id):
    po = c.one("INSERT INTO purchase_orders (org_id, supplier_id, location_id, status, created_at, sent_at, "
               "expected_at, closed_at, created_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
               (org, supplier_id, location_id, status, ts, ts if status != "draft" else None, ts + 5 * 86400,
                ts + 5 * 86400 if status == "received" else None, user_id))["id"]
    for pid, qty, cost in lines:
        if status == "received":
            c.execute("INSERT INTO movements (org_id, ts, product_id, location_id, qty_delta, kind, ref_type, ref_id, "
                      "note) VALUES (?, ?, ?, ?, ?, 'receive', 'po', ?, 'Received against PO')",
                      (org, ts + 5 * 86400, pid, location_id, qty, po))
        c.execute("INSERT INTO po_lines (po_id, product_id, qty, received_qty, unit_cost) VALUES (?, ?, ?, ?, ?)",
                  (po, pid, qty, qty if status == "received" else 0, cost))


def audit(c, org_id, user_id, action, entity, entity_id, detail=""):
    c.execute("INSERT INTO audit_log (org_id, ts, user_id, action, entity, entity_id, detail) "
              "VALUES (?, ?, ?, ?, ?, ?, ?)", (org_id, time.time(), user_id, action, entity, entity_id, detail))


def delete_org_data(c, org, keep_users=True):
    """Remove every business record of one workspace (children first)."""
    runs = "SELECT id FROM runs WHERE org_id = ?"
    for sql in [f"DELETE FROM quotes WHERE run_id IN ({runs})", f"DELETE FROM run_events WHERE run_id IN ({runs})",
                f"DELETE FROM run_steps WHERE run_id IN ({runs})", "DELETE FROM runs WHERE org_id = ?",
                "DELETE FROM audit_log WHERE org_id = ?",
                "DELETE FROM sale_lines WHERE sale_id IN (SELECT id FROM sales WHERE org_id = ?)",
                "DELETE FROM sales WHERE org_id = ?",
                "DELETE FROM po_lines WHERE po_id IN (SELECT id FROM purchase_orders WHERE org_id = ?)",
                "DELETE FROM purchase_orders WHERE org_id = ?", "DELETE FROM movements WHERE org_id = ?",
                "DELETE FROM stock WHERE product_id IN (SELECT id FROM products WHERE org_id = ?)",
                "DELETE FROM products WHERE org_id = ?", "DELETE FROM suppliers WHERE org_id = ?",
                "DELETE FROM locations WHERE org_id = ?", "DELETE FROM invites WHERE org_id = ?"]:
        c.execute(sql, (org,))
    if not keep_users:
        c.execute("DELETE FROM users WHERE org_id = ?", (org,))


def reset_demo():
    """Restore the public demo workspace. Other workspaces are untouched."""
    with tx() as c:
        org = c.one("SELECT id FROM orgs WHERE is_demo = 1")["id"]
        delete_org_data(c, org, keep_users=False)
        seed_demo_users(c, org)
        seed_sample_data(c, org)
