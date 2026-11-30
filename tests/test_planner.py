import time

import pytest

import db
import runner

ORG = None


def setup_module():
    global ORG
    ORG = db.demo_org_id()


def wait(run_id, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        run = db.one("SELECT * FROM runs WHERE id = ?", (run_id,))
        if run["status"] in ("succeeded", "failed"):
            return run
        time.sleep(0.1)
    raise AssertionError("run did not finish")


def steps(run_id):
    return {s["step"]: s for s in db.query("SELECT * FROM run_steps WHERE run_id = ?", (run_id,))}


def plan(run_id):
    return db.query("SELECT o.supplier_id, l.product_id, l.qty FROM purchase_orders o JOIN po_lines l ON l.po_id = o.id "
                    "WHERE o.run_id = ? ORDER BY l.product_id", (run_id,))


def opts(**kw):
    return {"flaky": False, "primary_down": False, "outage": False, "crash": "none", **kw}


def test_clean_run_drafts_purchase_orders():
    rid = runner.create_run(opts(), 2, ORG)
    run = wait(rid)
    assert run["status"] == "succeeded", run["error"]
    assert plan(rid), "expected the seed data to need some reordering"
    assert {r["status"] for r in db.query("SELECT status FROM purchase_orders WHERE run_id = ?", (rid,))} == {"draft"}


@pytest.mark.parametrize("point", ["quote", "draft_po"])
def test_crash_is_recovered_without_duplicates(point):
    clean = runner.create_run(opts(), 2, ORG)
    wait(clean)
    rid = runner.create_run(opts(crash=point), 2, ORG)
    run = wait(rid)
    assert run["status"] == "succeeded", run["error"]
    assert run["crashed"] == 1 and run["workers_used"] == 2
    assert [(r["product_id"], r["qty"]) for r in plan(rid)] == [(r["product_id"], r["qty"]) for r in plan(clean)]
    s = steps(rid)
    assert s["snapshot"]["attempts"] == 1
    assert s[point]["attempts"] == 2


def test_outage_fails_then_resume_reuses_saved_quotes():
    rid = runner.create_run(opts(outage=True), 2, ORG)
    run = wait(rid)
    assert run["status"] == "failed" and steps(rid)["quote"]["status"] == "failed"
    assert db.one("SELECT COUNT(*) AS n FROM quotes WHERE run_id = ?", (rid,))["n"] > 0
    assert runner.resume_run(rid, ORG)
    assert wait(rid)["status"] == "succeeded"
    msgs = [e["message"] for e in db.query("SELECT message FROM run_events WHERE run_id = ?", (rid,))]
    assert any("quotes saved by an earlier attempt" in m for m in msgs)


def test_primary_down_uses_backup_suppliers():
    rid = runner.create_run(opts(primary_down=True), 2, ORG)
    assert wait(rid)["status"] == "succeeded"
    q = db.query("SELECT used_fallback FROM quotes WHERE run_id = ?", (rid,))
    assert q and all(r["used_fallback"] for r in q)
