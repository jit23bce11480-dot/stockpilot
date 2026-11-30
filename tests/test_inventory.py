import threading

import pytest

import db
import inventory

ORG = None


def setup_module():
    global ORG
    ORG = db.demo_org_id()


def pid_of(sku):
    return db.one("SELECT id FROM products WHERE sku = ? AND org_id = ?", (sku, ORG))["id"]


def loc_of(code):
    return db.one("SELECT id FROM locations WHERE code = ? AND org_id = ?", (code, ORG))["id"]
from conftest import login
from inventory import InventoryError


def ledger_matches_stock():
    rows = db.query("SELECT s.product_id, s.location_id, s.qty, "
                    "(SELECT COALESCE(SUM(qty_delta), 0) FROM movements m WHERE m.product_id = s.product_id "
                    " AND m.location_id = s.location_id) AS ledger FROM stock s")
    return all(r["qty"] == r["ledger"] for r in rows)


def stock(pid, loc):
    r = db.one("SELECT qty FROM stock WHERE product_id = ? AND location_id = ?", (pid, loc))
    return r["qty"] if r else 0


def test_seed_ledger_sums_to_stock():
    assert ledger_matches_stock()


def test_sale_deducts_and_rejects_overselling_atomically():
    a, b, main = pid_of("EL-LAP-15"), pid_of("EL-MON-27"), loc_of("MAIN")
    before = stock(a, main), stock(b, main)
    inventory.create_sale(ORG, 3, main, "Acme", [(a, 2), (b, 1)])
    assert (stock(a, main), stock(b, main)) == (before[0] - 2, before[1] - 1)
    with pytest.raises(InventoryError):  # second line is impossible -> whole sale rolls back
        inventory.create_sale(ORG, 3, main, None, [(a, 1), (b, 10**6)])
    assert (stock(a, main), stock(b, main)) == (before[0] - 2, before[1] - 1)
    assert ledger_matches_stock()


def test_concurrent_sales_never_go_negative():
    pid, city = pid_of("FU-DSK-ST"), loc_of("CITY")
    have = stock(pid, city)
    results = []

    def sell():
        try:
            inventory.create_sale(ORG, 3, city, None, [(pid, 1)])
            results.append(True)
        except InventoryError:
            results.append(False)

    threads = [threading.Thread(target=sell) for _ in range(have + 5)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results.count(True) == have
    assert stock(pid, city) == 0
    assert ledger_matches_stock()


def test_transfer_and_adjust():
    pid, m, cty = pid_of("PE-MOU-WL"), loc_of("MAIN"), loc_of("CITY")
    a, b = stock(pid, m), stock(pid, cty)
    inventory.transfer(ORG, 1, pid, m, cty, 5)
    assert (stock(pid, m), stock(pid, cty)) == (a - 5, b + 5)
    with pytest.raises(InventoryError):
        inventory.transfer(ORG, 1, pid, m, m, 1)
    delta = inventory.adjust(ORG, 1, pid, m, 3, "cycle count")
    assert stock(pid, m) == 3 and delta == 3 - (a - 5)
    with pytest.raises(InventoryError):
        inventory.adjust(ORG, 1, pid, m, 3, "  ")
    assert ledger_matches_stock()


def test_po_lifecycle_with_partial_receipt():
    pid, m = pid_of("ST-PEN-BX"), loc_of("MAIN")
    sup = db.one("SELECT id FROM suppliers WHERE org_id = ? AND name = 'PaperMills Ltd.'", (ORG,))["id"]
    before = stock(pid, m)
    po = inventory.create_manual_po(ORG, 2, sup, m, [(pid, 30, 3.5)], "test")
    with pytest.raises(InventoryError):
        inventory.receive_po(ORG, 2, po, {})  # draft can't be received
    inventory.transition_po(ORG, 2, po, "send")
    line = db.one("SELECT id FROM po_lines WHERE po_id = ?", (po,))["id"]
    with pytest.raises(InventoryError):
        inventory.receive_po(ORG, 2, po, {line: 31})
    assert inventory.receive_po(ORG, 2, po, {line: 10}) == "partial"
    assert inventory.receive_po(ORG, 2, po, {line: 20}) == "received"
    assert stock(pid, m) == before + 30
    with pytest.raises(InventoryError):
        inventory.transition_po(ORG, 2, po, "cancel")
    assert ledger_matches_stock()


def test_roles_and_csrf(client):
    assert client.get("/").status_code == 302  # login required
    token = login(client, "staff")
    assert client.get("/").status_code == 200
    pid = pid_of("EL-LAP-15")
    for page in ["/products", f"/products/{pid}", "/suppliers", "/purchase-orders", "/sales",
                 "/sales/new", "/reports", "/activity", "/planner", "/products.csv", "/settings", "/start"]:
        assert client.get(page).status_code == 200, page
    assert client.get("/products/new").status_code == 403
    assert client.get("/users").status_code == 403
    assert client.post("/api/runs", json={}, headers={"X-CSRF-Token": token}).status_code == 403
    assert client.post("/sales/new", data={"location_id": 1, "product_id": "1", "qty": "1"}).status_code == 400  # no CSRF
    r = client.post("/sales/new", data={"location_id": loc_of("MAIN"), "product_id": str(pid), "qty": "1", "_csrf": token})
    assert r.status_code == 302 and "/sales/" in r.headers["Location"]


def test_manager_can_create_product_and_import_csv(client):
    import io
    token = login(client, "manager")
    r = client.post("/products/new", data={"_csrf": token, "sku": "zz-new-1", "name": "Test Widget", "category": "Test",
                                           "cost": "1.5", "price": "4", "reorder_level": "3"})
    assert r.status_code == 302
    assert db.one("SELECT name FROM products WHERE sku = 'ZZ-NEW-1'")["name"] == "Test Widget"
    csv_bad = "sku,name,category,cost,price,reorder_level\nZZ-NEW-2,A,Test,1,2,3\nZZ-NEW-3,B,Test,abc,2,3\n"
    client.post("/products/import", data={"_csrf": token, "file": (io.BytesIO(csv_bad.encode()), "p.csv")})
    assert db.one("SELECT id FROM products WHERE sku = 'ZZ-NEW-2'") is None  # all-or-nothing
    csv_ok = "sku,name,category,cost,price,reorder_level\nZZ-NEW-2,A,Test,1,2,3\nZZ-NEW-1,Renamed,Test,1,2,3\n"
    client.post("/products/import", data={"_csrf": token, "file": (io.BytesIO(csv_ok.encode()), "p.csv")})
    assert db.one("SELECT name FROM products WHERE sku = 'ZZ-NEW-1'")["name"] == "Renamed"
    assert db.one("SELECT id FROM products WHERE sku = 'ZZ-NEW-2'")
