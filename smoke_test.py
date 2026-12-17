"""End-to-end smoke test: runs the whole flow in DRY_RUN with no real credentials."""
import hashlib
import hmac
import json
import os
import pathlib
import tempfile
import time

os.environ.update(
    DRY_RUN="1",
    DB_PATH=str(pathlib.Path(tempfile.mkdtemp()) / "t.db"),
    MISSED_CALL_SECRET="s3cret",
    WA_APP_SECRET="appsecret",
    DASHBOARD_PASSWORD="hunter2",
    BUSINESS_NAME="Test Clinic",
)

from fastapi.testclient import TestClient  # noqa: E402

import main  # noqa: E402

c = TestClient(main.app)
c.__enter__()  # run lifespan so the pooled client and background tasks exist


def wait_for(fn, timeout=5.0):
    """Background sends finish on the app's loop thread; poll for the result."""
    end = time.time() + timeout
    while time.time() < end:
        try:
            if (v := fn()):
                return v
        except Exception:
            pass
        time.sleep(0.05)
    return None
ok = fail = 0


def check(name, cond):
    global ok, fail
    print(("  PASS  " if cond else "  FAIL  ") + name)
    ok, fail = ok + bool(cond), fail + (not cond)


def signed(payload):
    raw = json.dumps(payload).encode()
    sig = hmac.new(b"appsecret", raw, hashlib.sha256).hexdigest()
    return c.post(
        "/whatsapp/webhook",
        content=raw,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": "sha256=" + sig},
    )


def inbound(msg_id, text):
    return signed({"entry": [{"changes": [{"value": {"messages": [
        {"id": msg_id, "from": "919876543210", "type": "text", "text": {"body": text}}]}}]}]})


print("\n-- missed call --")
check("rejects wrong secret", c.post("/missed-call", json={"number": "9876543210", "secret": "nope"}).status_code == 401)
r = c.post("/missed-call", json={"number": "9876543210", "secret": "s3cret"})
check("accepts good secret -> queued", r.json() == {"status": "queued", "to": "919876543210"})
check("background send completes and marks it sent", wait_for(
    lambda: main.db().execute(
        "SELECT 1 FROM events WHERE phone='919876543210' AND detail='template sent'").fetchone()))
check("dedupes repeat call", c.post("/missed-call", json={"number": "9876543210", "secret": "s3cret"}).json()["status"] == "ignored")
check("ignores withheld number", c.post("/missed-call", json={"number": "", "secret": "s3cret"}).json()["status"] == "ignored")
check("accepts query params (MacroDroid)", c.post("/missed-call?number=9000000001&secret=s3cret").json()["status"] == "queued")

print("\n-- rate limit --")
main._hits.clear()
limit, main.RATE_LIMIT_PER_MIN = main.RATE_LIMIT_PER_MIN, 3
codes = [c.post("/missed-call", json={"number": "9", "secret": "s3cret"}).status_code for _ in range(5)]
main.RATE_LIMIT_PER_MIN = limit
main._hits.clear()
check("blocks past the per-minute limit", codes.count(429) == 2)

print("\n-- quiet hours --")
from datetime import datetime as _dt  # noqa: E402
qh, main.QUIET_HOURS = main.QUIET_HOURS, "22-8"
check("23:00 is inside 22-8", main.in_quiet_hours(_dt(2026, 1, 1, 23, 0)))
check("03:00 is inside 22-8", main.in_quiet_hours(_dt(2026, 1, 1, 3, 0)))
check("14:00 is outside 22-8", not main.in_quiet_hours(_dt(2026, 1, 1, 14, 0)))
main.QUIET_HOURS = "1-6"
check("non-wrapping window works", main.in_quiet_hours(_dt(2026, 1, 1, 3, 0))
      and not main.in_quiet_hours(_dt(2026, 1, 1, 9, 0)))
main.QUIET_HOURS = "nonsense"
check("malformed QUIET_HOURS is ignored, not fatal", main.in_quiet_hours() is False)
main.QUIET_HOURS = qh
check("resolves a real timezone without crashing", isinstance(main.in_quiet_hours(), bool))

quiet, main.in_quiet_hours = main.in_quiet_hours, lambda *a: True
r = c.post("/missed-call", json={"number": "9811100022", "secret": "s3cret"})
main.in_quiet_hours = quiet
check("no message sent during quiet hours", r.json()["reason"] == "quiet hours")
row = main.db().execute("SELECT detail FROM events WHERE phone='919811100022'").fetchone()
check("quiet-hours call still recorded", row and row[0] == "quiet hours, not messaged")

print("\n-- webhook verification --")
check("GET verify handshake", c.get("/whatsapp/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "change-me", "hub.challenge": "42"}).text == "42")
check("GET rejects bad token", c.get("/whatsapp/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "bad"}).status_code == 403)
check("POST rejects missing signature", c.post("/whatsapp/webhook", json={"entry": []}).status_code == 403)
check("POST rejects forged signature", c.post("/whatsapp/webhook", json={"entry": []}, headers={"X-Hub-Signature-256": "sha256=" + "0" * 64}).status_code == 403)
check("POST accepts valid signature", signed({"entry": []}).status_code == 200)

print("\n-- replies --")
check("choice 1 accepted", inbound("wamid.1", "1").status_code == 200)
check("choice 2 accepted", inbound("wamid.2", "2").status_code == 200)
check("choice 3 accepted", inbound("wamid.3", "3").status_code == 200)
before = main.db().execute("SELECT COUNT(*) FROM events WHERE kind='reply'").fetchone()[0]
inbound("wamid.3", "3")  # Meta retry of an already-handled message
after = main.db().execute("SELECT COUNT(*) FROM events WHERE kind='reply'").fetchone()[0]
check("idempotent on retry (no double reply)", before == after)

print("\n-- delivery status --")
signed({"entry": [{"changes": [{"value": {"statuses": [
    {"id": "wamid.s1", "recipient_id": "919000000055", "status": "failed",
     "errors": [{"code": 131026, "title": "Message undeliverable"}]}]}}]}]})
row = main.db().execute("SELECT detail FROM events WHERE phone='919000000055'").fetchone()
check("failed delivery recorded with reason", row and "131026" in row[0])
signed({"entry": [{"changes": [{"value": {"statuses": [
    {"id": "wamid.s2", "recipient_id": "919000000056", "status": "delivered"}]}}]}]})
row = main.db().execute("SELECT detail FROM events WHERE phone='919000000056'").fetchone()
check("delivered status recorded", row and row[0] == "delivered")

print("\n-- opt-out --")
inbound("wamid.stop", "STOP")
check("STOP recorded", main.has_opted_out("919876543210"))
r = c.post("/missed-call", json={"number": "9876543210", "secret": "s3cret"})
check("opted-out number not messaged", r.json()["reason"] == "customer opted out")
inbound("wamid.start", "START")
check("START clears opt-out", not main.has_opted_out("919876543210"))

print("\n-- failed send --")
async def boom(to):
    raise RuntimeError("meta is down")
real, main.send_template = main.send_template, boom
r = c.post("/missed-call", json={"number": "9123456789", "secret": "s3cret"})
check("phone still gets an instant 200", r.status_code == 200)
d = wait_for(lambda: main.db().execute(
    "SELECT detail FROM events WHERE phone='919123456789'").fetchone()[0].startswith("SEND FAILED"))
check("failure written back to the event row", d)
main.send_template = real
check("retry after failure is not deduped",
      c.post("/missed-call", json={"number": "9123456789", "secret": "s3cret"}).json()["status"] == "queued")

print("\n-- meta api behaviour --")
import asyncio  # noqa: E402

import httpx as _httpx  # noqa: E402


class FakeClient:
    """Returns the queued responses in order, recording how many calls happened."""

    def __init__(self, *responses):
        self.queue, self.calls = list(responses), 0

    async def post(self, url, headers=None, json=None):
        self.calls += 1
        r = self.queue.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def run_post(*responses):
    main.DRY_RUN, main.MAX_RETRIES = False, 3
    main._client = fake = FakeClient(*responses)
    sleep, asyncio.sleep = asyncio.sleep, lambda *a, **k: asyncio.sleep(0)
    main.asyncio.sleep = lambda *a, **k: sleep(0)
    try:
        out, err = None, None
        try:
            out = asyncio.run(main.wa_post({"to": "1", "type": "text"}))
        except Exception as e:
            err = e
        return out, err, fake.calls
    finally:
        asyncio.sleep, main.asyncio.sleep = sleep, sleep
        main.DRY_RUN, main._client = True, None


ok_resp = lambda: _httpx.Response(200, json={"messages": [{"id": "wamid.x"}]})
err_resp = lambda code, msg, status=400: _httpx.Response(
    status, json={"error": {"code": code, "message": msg}})

out, err, calls = run_post(err_resp(190, "Invalid OAuth access token"))
check("bad token raises immediately, no retry", err is not None and calls == 1)
check("error carries Meta's code", getattr(err, "code", None) == 190)

out, err, calls = run_post(err_resp(0, "server error", 500), ok_resp())
check("retries a 500 then succeeds", err is None and calls == 2 and out["messages"][0]["id"] == "wamid.x")

out, err, calls = run_post(_httpx.ConnectError("dns"), _httpx.ConnectError("dns"), ok_resp())
check("retries network errors", err is None and calls == 3)

out, err, calls = run_post(*[err_resp(0, "down", 503)] * 3)
check("gives up after MAX_RETRIES", err is not None and calls == 3)

out, err, calls = run_post(err_resp(131047, "outside 24h window"))
check("non-retryable policy error stops at once", err is not None and calls == 1)

print("\n-- webhook resilience --")
real_send = main.send_text


async def exploding_send(to, body):
    raise RuntimeError("meta down")


main.send_text = exploding_send
r = inbound("wamid.boom", "1")
main.send_text = real_send
check("webhook still returns 200 when a send fails", r.status_code == 200)
row = main.db().execute(
    "SELECT detail FROM events WHERE detail LIKE 'HANDLER FAILED%' LIMIT 1").fetchone()
check("handler failure is logged, not swallowed", row is not None)

print("\n-- dashboard --")
check("401 without auth", c.get("/dashboard").status_code == 401)
check("401 with wrong password", c.get("/dashboard", auth=("owner", "wrong")).status_code == 401)
d = c.get("/dashboard", auth=("owner", "hunter2"))
check("200 with right password", d.status_code == 200)
check("shows business name", "Test Clinic" in d.text)
expected = main.db().execute(
    "SELECT COUNT(DISTINCT phone) FROM events WHERE kind='missed_call' AND detail='template sent'"
).fetchone()[0]
check(f"missed-call tile matches db ({expected})", f">{expected}<" in d.text)
check("healthz", c.get("/healthz").json()["ok"] is True)

print(f"\n{ok} passed, {fail} failed")
raise SystemExit(1 if fail else 0)
