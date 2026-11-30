"""Durable step runner for the restock planner.

How work survives failure:

* Every run lives in the database, not in memory. A worker may only write to a
  run while it holds the run's *lease*, and it renews the lease with a
  heartbeat every second.
* Each process runs a *reaper* loop. It claims any run that is queued, or that
  is running under an expired lease, using one conditional UPDATE, so two
  workers can never both win. Brand-new runs and crashed runs go through the
  same claim path, so recovery isn't a special case that only runs when
  things break.
* Steps checkpoint their output. A worker that picks up a run skips every step
  already marked succeeded and carries on from the first one that isn't.
* Transient errors are retried with backoff. Permanent ones fail the run, which
  keeps its checkpoints, and "Resume" carries on from the failed step.
"""

import json
import os
import threading
import time
import uuid

import db
import pipeline

LEASE_S = float(os.environ.get("LEASE_SECONDS", "4"))
HEARTBEAT_S = LEASE_S / 4
STEP_PAUSE_S = float(os.environ.get("STEP_PAUSE_SECONDS", "0.7"))
MAX_STEP_ATTEMPTS = 3
MAX_WORKERS = 6

_active = set()
_active_lock = threading.Lock()
_kick = threading.Event()


class LostLease(Exception):
    pass


def _is_transient_db_error(e):
    name = type(e).__name__
    return name in ("OperationalError", "InterfaceError") or "locked" in str(e).lower()


def log(run_id, message, level="info", step=None, worker=None):
    db.execute("INSERT INTO run_events (run_id, step, ts, level, worker, message) "
               "VALUES (?, ?, ?, ?, ?, ?)", (run_id, step, time.time(), level, worker, message))


# ---------------------------------------------------------------------------
# Creating / resuming runs
# ---------------------------------------------------------------------------

def create_run(options, user_id, org_id):
    with db.tx() as c:
        run_id = c.one("INSERT INTO runs (org_id, status, options, created_by, created_at) VALUES (?, 'queued', ?, ?, ?) "
                       "RETURNING id", (org_id, json.dumps(options), user_id, time.time()))["id"]
        for i, key in enumerate(pipeline.STEP_KEYS):
            c.execute("INSERT INTO run_steps (run_id, step, position, status) "
                      "VALUES (?, ?, ?, 'pending')", (run_id, key, i))
        c.execute("INSERT INTO run_events (run_id, ts, level, message) VALUES (?, ?, 'info', ?)",
                  (run_id, time.time(), "run queued: " + describe_options(options)))
    _kick.set()
    return run_id


def resume_run(run_id, org_id):
    """Re-queue a failed run. Its checkpoints stay, and chaos is switched off (the outage is over)."""
    with db.tx() as c:
        run = c.one("SELECT * FROM runs WHERE id = ? AND org_id = ?", (run_id, org_id))
        if not run or run["status"] != "failed":
            return False
        opts = json.loads(run["options"])
        opts.update({"outage": False, "flaky": False, "primary_down": False, "crash": "none"})
        c.execute("UPDATE runs SET status = 'queued', error = NULL, finished_at = NULL, "
                  "options = ?, lease_owner = NULL, lease_expires = NULL WHERE id = ?",
                  (json.dumps(opts), run_id))
        c.execute("UPDATE run_steps SET status = 'pending', error = NULL "
                  "WHERE run_id = ? AND status <> 'succeeded'", (run_id,))
        c.execute("INSERT INTO run_events (run_id, ts, level, message) VALUES (?, ?, 'recover', ?)",
                  (run_id, time.time(), "resume requested: chaos switched off, keeping all "
                   "checkpoints, continuing from the first unfinished step"))
    _kick.set()
    return True


def describe_options(o):
    parts = []
    if o.get("flaky"):
        parts.append("flaky supplier API")
    if o.get("primary_down"):
        parts.append("primary suppliers down")
    if o.get("outage"):
        parts.append("Electronics suppliers outage")
    if o.get("crash") == "quote":
        parts.append("worker crash mid-quote")
    if o.get("crash") == "draft_po":
        parts.append("worker crash after writing POs")
    return "chaos = " + (", ".join(parts) if parts else "none")


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------

class Ctx:
    """What a step function gets to use."""

    def __init__(self, run_id, worker, step, options, outputs, user_id=None, org_id=None):
        self.run_id, self.worker, self.step, self.user_id, self.org_id = run_id, worker, step, user_id, org_id
        self.options, self._outputs = options, outputs
        self._state = "running"

    def output(self, step):
        return self._outputs[step]

    def log(self, message, level="info"):
        log(self.run_id, message, level, self.step, self.worker)

    def _set(self, status):
        if self._state != status:
            self._state = status
            db.execute("UPDATE run_steps SET status = ? WHERE run_id = ? AND step = ?",
                       (status, self.run_id, self.step))

    def mark_retrying(self):
        self._set("retrying")

    def mark_running(self):
        self._set("running")

    def crash(self):
        # Record the crash first so the worker that takes over doesn't crash too,
        # then die without any cleanup: no status update, no lease release.
        if db.execute("UPDATE runs SET crashed = 1 WHERE id = ? AND crashed = 0",
                      (self.run_id,)):
            self.log(f"worker {self.worker} died (simulated crash). It released nothing "
                     "and updated nothing; its heartbeat just stops", "error")
            raise pipeline.SimulatedCrash()


class Heartbeat(threading.Thread):
    def __init__(self, run_id, worker):
        super().__init__(daemon=True)
        self.run_id, self.worker = run_id, worker
        self.stop = threading.Event()
        self.lost = False

    def run(self):
        while not self.stop.wait(HEARTBEAT_S):
            try:
                n = db.execute("UPDATE runs SET lease_expires = ? WHERE id = ? AND lease_owner = ?",
                               (time.time() + LEASE_S, self.run_id, self.worker))
                if n == 0:
                    self.lost = True
                    return
            except Exception:
                pass  # a missed beat isn't fatal; the lease has slack


def _owns(run_id, worker):
    row = db.one("SELECT lease_owner FROM runs WHERE id = ?", (run_id,))
    if not row or row["lease_owner"] != worker:
        raise LostLease()


def _execute(run_id, worker):
    hb = Heartbeat(run_id, worker)
    hb.start()
    try:
        _run_steps(run_id, worker, hb)
    except pipeline.SimulatedCrash:
        pass  # the "process" is gone; the heartbeat stops in finally and the lease expires
    except LostLease:
        log(run_id, f"{worker} lost its lease and stopped writing", "warn", worker=worker)
    except Exception as e:  # bug in the runner itself: fail the run loudly
        db.execute("UPDATE runs SET status = 'failed', error = ?, finished_at = ?, "
                   "lease_owner = NULL WHERE id = ? AND lease_owner = ?",
                   (f"internal error: {e}", time.time(), run_id, worker))
    finally:
        hb.stop.set()
        with _active_lock:
            _active.discard(run_id)


def _run_steps(run_id, worker, hb):
    run = db.one("SELECT * FROM runs WHERE id = ?", (run_id,))
    options = json.loads(run["options"])
    db.execute("UPDATE runs SET status = 'running', started_at = COALESCE(started_at, ?), "
               "workers_used = workers_used + 1 WHERE id = ? AND lease_owner = ?",
               (time.time(), run_id, worker))
    rows = {r["step"]: r for r in db.query("SELECT * FROM run_steps WHERE run_id = ?", (run_id,))}
    outputs = {k: json.loads(r["output"]) for k, r in rows.items() if r["status"] == "succeeded"}
    resumed = bool(outputs) or run["workers_used"] > 0
    if resumed:
        log(run_id, f"{worker} picked up the run; {len(outputs)} of {len(rows)} steps already "
            "checkpointed", "recover", worker=worker)

    first = True
    for key, _title, _desc, fn, _touches in pipeline.STEPS:
        if key in outputs:
            continue
        if not first and STEP_PAUSE_S:
            time.sleep(STEP_PAUSE_S)  # slow-motion between steps so visitors can watch; not timed
        first = False
        _owns(run_id, worker)
        if hb.lost:
            raise LostLease()

        attempt_no = rows[key]["attempts"]
        for attempt in range(1, MAX_STEP_ATTEMPTS + 1):
            attempt_no += 1
            db.execute("UPDATE run_steps SET status = 'running', attempts = ?, error = NULL, "
                       "started_at = COALESCE(started_at, ?) WHERE run_id = ? AND step = ?",
                       (attempt_no, time.time(), run_id, key))
            ctx = Ctx(run_id, worker, key, options, outputs, run["created_by"], run["org_id"])
            t0 = time.perf_counter()
            try:
                out = fn(ctx)
                break
            except pipeline.StepFailed as e:
                _fail(run_id, worker, key, str(e), t0)
                return
            except Exception as e:
                if _is_transient_db_error(e) and attempt < MAX_STEP_ATTEMPTS:
                    ctx.log(f"transient error: {e}. Retrying step ({attempt}/"
                            f"{MAX_STEP_ATTEMPTS - 1})", "warn")
                    db.execute("UPDATE run_steps SET status = 'retrying' "
                               "WHERE run_id = ? AND step = ?", (run_id, key))
                    time.sleep(0.3 * 2 ** attempt)
                    continue
                _fail(run_id, worker, key, f"{type(e).__name__}: {e}", t0)
                return

        ms = (time.perf_counter() - t0) * 1000
        with db.tx() as c:
            # Fencing: only commit the checkpoint if we still hold the lease.
            if c.execute("UPDATE run_steps SET status = 'succeeded', finished_at = ?, "
                         "duration_ms = ?, output = ? WHERE run_id = ? AND step = ? AND EXISTS "
                         "(SELECT 1 FROM runs WHERE id = ? AND lease_owner = ?)",
                         (time.time(), ms, json.dumps(out), run_id, key, run_id, worker)) == 0:
                raise LostLease()
        outputs[key] = out

    db.execute("UPDATE runs SET status = 'succeeded', finished_at = ?, lease_owner = NULL, "
               "lease_expires = NULL WHERE id = ? AND lease_owner = ?",
               (time.time(), run_id, worker))
    log(run_id, "run finished", worker=worker)


def _fail(run_id, worker, step, message, t0):
    ms = (time.perf_counter() - t0) * 1000
    with db.tx() as c:
        c.execute("UPDATE run_steps SET status = 'failed', error = ?, finished_at = ?, "
                  "duration_ms = ? WHERE run_id = ? AND step = ?",
                  (message, time.time(), ms, run_id, step))
        c.execute("UPDATE runs SET status = 'failed', error = ?, finished_at = ?, "
                  "lease_owner = NULL, lease_expires = NULL WHERE id = ? AND lease_owner = ?",
                  (message, time.time(), run_id, worker))
        c.execute("INSERT INTO run_events (run_id, step, ts, level, worker, message) "
                  "VALUES (?, ?, ?, 'error', ?, ?)",
                  (run_id, step, time.time(), worker, f"step failed: {message}"))


# ---------------------------------------------------------------------------
# Reaper: the single entry point for starting work
# ---------------------------------------------------------------------------

def claim_available():
    now = time.time()
    candidates = db.query(
        "SELECT id, lease_owner, lease_expires, status FROM runs WHERE status IN ('queued', 'running') "
        "AND (lease_owner IS NULL OR lease_expires < ?) ORDER BY id", (now,))
    started = []
    for cand in candidates:
        with _active_lock:
            if len(_active) >= MAX_WORKERS:
                break
        worker = "w-" + uuid.uuid4().hex[:6]
        claimed = db.execute(
            "UPDATE runs SET lease_owner = ?, lease_expires = ? WHERE id = ? "
            "AND status IN ('queued', 'running') AND (lease_owner IS NULL OR lease_expires < ?)",
            (worker, time.time() + LEASE_S, cand["id"], now))
        if not claimed:
            continue  # another worker won the race. That's fine.
        if cand["lease_owner"]:
            late = now - cand["lease_expires"]
            log(cand["id"], f"lease held by {cand['lease_owner']} expired {late:.1f}s ago "
                f"(no heartbeat). {worker} took over the run", "recover", worker=worker)
        with _active_lock:
            _active.add(cand["id"])
        threading.Thread(target=_execute, args=(cand["id"], worker), daemon=True).start()
        started.append(cand["id"])
    return started


def _reaper_loop():
    while True:
        try:
            claim_available()
        except Exception as e:
            print("reaper error:", e, flush=True)
        _kick.wait(0.5)
        _kick.clear()


_started = False


def start_reaper():
    global _started
    if not _started:
        _started = True
        threading.Thread(target=_reaper_loop, daemon=True, name="reaper").start()
