import os
import sys
import tempfile

os.environ.setdefault("SQLITE_PATH", os.path.join(tempfile.mkdtemp(), "test.db"))
os.environ["LEASE_SECONDS"] = "1"
os.environ["STEP_PAUSE_SECONDS"] = "0"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

import app as app_module  # noqa: E402  (initialises the DB and starts the reaper)
import db  # noqa: E402

app_module.app.config["TESTING"] = True  # disables rate limits unless a test turns them on


@pytest.fixture
def client():
    app_module.app.config["TESTING"] = True
    return app_module.app.test_client()


def login(client, username):
    client.get("/login")
    with client.session_transaction() as s:
        token = s["csrf"]
    pw = {u: p for u, _n, p, _r in db.DEMO_USERS}[username]
    r = client.post("/login", data={"username": username, "password": pw, "_csrf": token})
    assert r.status_code == 302
    return token
