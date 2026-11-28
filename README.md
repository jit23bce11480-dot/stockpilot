# StockPilot

A smart inventory system that plans its own restocking, and shows you how it did it.

StockPilot tracks stock across locations, records sales and purchase orders, and forecasts demand.
Its **restock planner** takes the weekly reordering job off your plate: it works out what will
run out before a delivery could arrive, gets supplier quotes, and drafts the purchase orders. A
live **How it works** diagram shows every step as it runs, including what happens when a supplier
API fails or the worker crashes halfway through.

## Features

| Area | What you get |
|---|---|
| **Dashboard** | Inventory value, 7-day revenue trend, stock-outs, open POs, revenue chart, value by category, a "needs attention" list with suggested order quantities, overdue POs, recent activity |
| **Products** | Search, filter by category and stock status, sort by days of cover. Per-product demand forecast, sales chart, stock by location, full movement history. CSV export, plus all-or-nothing CSV import |
| **Multi-location stock** | Stock per location, transfers between locations, stock counts that require a reason |
| **Movement ledger** | Every change (sale, receipt, transfer, count) is an append-only movement written in the same transaction as the stock update, so the ledger always sums to what's on the shelf |
| **Purchase orders** | Draft → sent → partially received → received (or cancelled). Partial deliveries, expected dates, overdue flags |
| **Sales** | Multi-line sales checked against stock at the chosen location. Overselling is impossible even with concurrent sales |
| **Suppliers** | Lead times, contacts, primary and backup supplier per product, on-time delivery rate |
| **Restock planner** | Demand forecast (EWMA + 7-day mean) → reorder picks → supplier quotes with retries, circuit breaker and fallback → draft POs, all shown live |
| **Reports** | Valuation by category and location, ABC analysis, gross margin, stock turns, slow movers |
| **Users & roles** | Staff / manager / admin, hashed passwords, CSRF protection, audit log of who did what |

## Run it

**On Replit:** import this repo and press **Run**. For data that survives redeploys, add
Replit's PostgreSQL database; the app picks up `DATABASE_URL` automatically and uses SQLite
without it. Add a `SESSION_SECRET` secret so sign-ins survive restarts. Publish as a
**Reserved VM** so the background planner worker stays alive.

**Locally:**

```bash
pip install -r requirements.txt
python app.py            # http://localhost:5000
python -m pytest -q      # 12 tests: inventory rules, roles, CSRF, planner crash recovery
```

Demo logins: `admin / admin123`, `manager / manager123`, `staff / staff123`. They're also
one-click buttons on the sign-in page.

## How the planner survives failure

| Failure | What StockPilot does |
|---|---|
| Supplier call fails (503/429/timeout) | Retries with exponential backoff + jitter, honoring `Retry-After` |
| Supplier keeps failing | After 3 failures in a row a circuit breaker opens and the backup supplier is used |
| Worker dies mid-step | Its heartbeat stops and the 4 s lease expires. The reaper hands the run to a new worker, which skips checkpointed steps and reuses quotes already saved |
| Worker dies after writing POs | The step re-runs, and `UNIQUE(run_id, supplier_id)` + `ON CONFLICT DO NOTHING` prevents duplicates |
| No supplier reachable | The step fails loudly instead of producing a plan with gaps. Saved quotes are kept, and **Resume** continues from the failed step |
| Server restarts | Run state lives only in the database, and on boot the reaper resumes runs whose leases have expired |
| Stale worker wakes up | Fencing: checkpoints commit only `WHERE lease_owner = me` |

New runs and recovered runs start through the same code path (the reaper's claim), so recovery
runs on every run, not only when something breaks. Every failure above can be triggered from the
planner page.

## Code map

```
app.py            routes, auth, roles, CSRF, SSE stream
inventory.py      stock movements, sales, POs, receiving, forecasting
pipeline.py       the six planner steps (each returns a checkpoint)
runner.py         leases, heartbeats, reaper, retries, fencing, resume
supplier_api.py   simulated supplier quote API (latency, 503s, 429s, timeouts)
db.py             SQLite/Postgres layer, schema, demo data
templates/        server-rendered pages (Jinja)
static/           CSS, dependency-free SVG charts, live planner diagram
tests/            pytest suite
```
