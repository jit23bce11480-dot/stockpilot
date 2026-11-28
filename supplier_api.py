"""Simulated supplier quote service.

This is the app's one "external" dependency, and it misbehaves on purpose.
It acts like a remote API: it has latency and timeouts, and it returns
errors when the visitor switches on chaos options. The planner has to cope
with that.
"""

import random
import time

TIMEOUT_S = 0.8


class SupplierError(Exception):
    """A failed call that might succeed if tried again (5xx, 429, timeout)."""

    def __init__(self, code, message, retry_after=None):
        super().__init__(f"{code} {message}")
        self.code = code
        self.retry_after = retry_after


def request_quote(supplier, product, qty, chaos, is_primary, rng=random):
    """Return {'unit_price', 'lead_time_days'} or raise SupplierError."""
    if chaos.get("outage") and product["category"] == "Electronics":
        time.sleep(0.05)
        raise SupplierError(503, "Service Unavailable (regional outage)")

    if chaos.get("primary_down") and is_primary:
        time.sleep(TIMEOUT_S)  # caller waited the full timeout for nothing
        raise SupplierError("timeout", f"no response after {TIMEOUT_S}s")

    if chaos.get("flaky") and rng.random() < 0.35:
        kind = rng.choice(["503", "429", "timeout"])
        if kind == "503":
            time.sleep(0.06)
            raise SupplierError(503, "Service Unavailable")
        if kind == "429":
            time.sleep(0.03)
            raise SupplierError(429, "Too Many Requests", retry_after=0.25)
        time.sleep(TIMEOUT_S)
        raise SupplierError("timeout", f"no response after {TIMEOUT_S}s")

    time.sleep(rng.uniform(0.08, 0.3))
    discount = 0.05 if qty >= 100 else 0.02 if qty >= 40 else 0.0
    return {
        "unit_price": round(product["cost"] * supplier["price_factor"] * (1 - discount), 2),
        "lead_time_days": supplier["lead_time_days"],
    }
