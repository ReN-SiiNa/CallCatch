"""Missed call -> instant WhatsApp reply.

Flow:
  Android phone (MacroDroid/Tasker) POSTs /missed-call  -> we send a WhatsApp template
  Customer taps/replies 1, 2 or 3                        -> /whatsapp/webhook answers + alerts owner
  Owner gets Telegram alerts and can open /dashboard
"""
import asyncio
import base64
import hashlib
import hmac
import html
import json
import logging
import logging.handlers
import os
import random
import re
import sqlite3
import time
from contextlib import asynccontextmanager, closing
from datetime import datetime

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response

# ---------- config (env vars) ----------
WA_TOKEN = os.getenv("WA_TOKEN", "")
WA_PHONE_ID = os.getenv("WA_PHONE_ID", "")
WA_VERIFY_TOKEN = os.getenv("WA_VERIFY_TOKEN", "change-me")
WA_APP_SECRET = os.getenv("WA_APP_SECRET", "")  # Meta app secret; signs inbound webhooks
WA_TEMPLATE = os.getenv("WA_TEMPLATE", "missed_call_reply")
WA_LANG = os.getenv("WA_LANG", "en")  # must match the APPROVED template exactly, often "en_US"
GRAPH_VERSION = os.getenv("GRAPH_VERSION", "v21.0")
HTTP_TIMEOUT = float(os.getenv("HTTP_TIMEOUT", "15"))
MAX_RETRIES = int(os.getenv("MAX_RETRIES", "3"))
SHARED_SECRET = os.getenv("MISSED_CALL_SECRET", "change-me")
TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TG_CHAT = os.getenv("TELEGRAM_CHAT_ID", "")
DEFAULT_CC = os.getenv("DEFAULT_COUNTRY_CODE", "91")
DEDUPE_HOURS = float(os.getenv("DEDUPE_HOURS", "3"))
DRY_RUN = os.getenv("DRY_RUN", "0") == "1"  # print instead of calling APIs
DB_PATH = os.getenv("DB_PATH", "calls.db")

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
LOG_FILE = os.getenv("LOG_FILE", "")  # empty = console only

# Quiet hours in local time, as "22-8". Calls inside the window are recorded, not messaged.
QUIET_HOURS = os.getenv("QUIET_HOURS", "")
TIMEZONE = os.getenv("TIMEZONE", "Asia/Kolkata")

# Crude per-IP limit on /missed-call, in case the shared secret ever leaks.
RATE_LIMIT_PER_MIN = int(os.getenv("RATE_LIMIT_PER_MIN", "60"))

BUSINESS_NAME = os.getenv("BUSINESS_NAME", "Our Clinic")
PRICES_TEXT = os.getenv("PRICES_TEXT", "Consultation: Rs 500\nFollow-up: Rs 300\nFull checkup: Rs 1500")
BOOKING_LINK = os.getenv("BOOKING_LINK", "https://example.com/book")

# Dashboard is open unless a password is set (keeps DRY_RUN demos frictionless).
DASHBOARD_USER = os.getenv("DASHBOARD_USER", "owner")
DASHBOARD_PASSWORD = os.getenv("DASHBOARD_PASSWORD", "")

# WhatsApp policy: opt-out must be honoured or Meta downgrades the number's quality rating.
STOP_WORDS = {"stop", "unsubscribe", "stop promotions", "band karo", "band karein", "mat bhejo"}
OPT_OUT_REPLY = "You won't get any more messages from us. Reply START to turn them back on."
OPT_IN_REPLY = "You're subscribed again. We'll reply when we miss your call."

# ---------- logging ----------
_handlers: list[logging.Handler] = [logging.StreamHandler()]
if LOG_FILE:
    _handlers.append(
        logging.handlers.RotatingFileHandler(
            LOG_FILE, maxBytes=2_000_000, backupCount=5, encoding="utf-8"
        )
    )
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s %(levelname)-7s %(message)s",
    handlers=_handlers,
)
sys_log = logging.getLogger("callcatch")


# One pooled client for the process. Opening a fresh TLS connection per message adds
# ~300ms to every send, which matters when the promise is "instant reply".
_client: httpx.AsyncClient | None = None


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _client
    _client = httpx.AsyncClient(
        timeout=httpx.Timeout(HTTP_TIMEOUT, connect=5.0),
        limits=httpx.Limits(max_keepalive_connections=5, max_connections=10),
    )
    try:
        yield
    finally:
        if _pending:
            sys_log.info("waiting for %d in-flight send(s)", len(_pending))
            await asyncio.gather(*list(_pending), return_exceptions=True)
        await _client.aclose()
        _client = None


app = FastAPI(title="Missed Call Bot", lifespan=lifespan)


class WhatsAppError(RuntimeError):
    """A send that Meta rejected, with the bits worth logging."""

    def __init__(self, status: int, code, title: str, details: str = ""):
        self.status, self.code, self.title, self.details = status, code, title, details
        super().__init__(f"code {code}: {title}" + (f" - {details}" if details else ""))

    @property
    def retryable(self) -> bool:
        # 5xx and 429 are transient; 131056 is per-recipient pair rate limiting.
        return self.status >= 500 or self.status == 429 or self.code == 131056


# ---------- storage ----------
def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    with closing(db()) as con:
        con.execute(
            """CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                phone TEXT NOT NULL,
                kind TEXT NOT NULL,   -- missed_call | reply
                detail TEXT
            )"""
        )
        con.execute(
            """CREATE TABLE IF NOT EXISTS seen_messages (
                id TEXT PRIMARY KEY,
                ts REAL NOT NULL
            )"""
        )
        con.execute(
            """CREATE TABLE IF NOT EXISTS opt_outs (
                phone TEXT PRIMARY KEY,
                ts REAL NOT NULL
            )"""
        )
        con.execute("CREATE INDEX IF NOT EXISTS idx_events_phone_kind_ts ON events (phone, kind, ts)")
        con.commit()


init_db()

if not DRY_RUN:
    if not WA_APP_SECRET:
        sys_log.warning("WA_APP_SECRET is unset - inbound WhatsApp webhooks will all be rejected (403).")
    if SHARED_SECRET == "change-me":
        sys_log.warning("MISSED_CALL_SECRET is still the default - anyone can trigger /missed-call.")
    if not DASHBOARD_PASSWORD:
        sys_log.warning("DASHBOARD_PASSWORD is unset - /dashboard exposes customer numbers to anyone.")
    if not (WA_TOKEN and WA_PHONE_ID):
        sys_log.warning("WA_TOKEN / WA_PHONE_ID missing - every send will fail.")
    if WA_LANG == "en":
        sys_log.warning("WA_LANG is 'en'. Meta templates are usually approved as 'en_US';"
                        " a mismatch fails with error 132001.")


def log(phone: str, kind: str, detail: str = "") -> int:
    with closing(db()) as con:
        cur = con.execute(
            "INSERT INTO events (ts, phone, kind, detail) VALUES (?,?,?,?)",
            (time.time(), phone, kind, detail),
        )
        con.commit()
        return cur.lastrowid


def update_event(event_id: int, detail: str):
    with closing(db()) as con:
        con.execute("UPDATE events SET detail=? WHERE id=?", (detail, event_id))
        con.commit()


def recently_messaged(phone: str) -> bool:
    cutoff = time.time() - DEDUPE_HOURS * 3600
    with closing(db()) as con:
        row = con.execute(
            "SELECT 1 FROM events WHERE phone=? AND kind='missed_call' "
            "AND detail IN ('template sent','queued') AND ts>? LIMIT 1",
            (phone, cutoff),
        ).fetchone()
    return row is not None


def set_opt_out(phone: str, opted_out: bool):
    with closing(db()) as con:
        if opted_out:
            con.execute("INSERT OR REPLACE INTO opt_outs (phone, ts) VALUES (?,?)", (phone, time.time()))
        else:
            con.execute("DELETE FROM opt_outs WHERE phone=?", (phone,))
        con.commit()


def has_opted_out(phone: str) -> bool:
    with closing(db()) as con:
        return con.execute("SELECT 1 FROM opt_outs WHERE phone=? LIMIT 1", (phone,)).fetchone() is not None


# ---------- helpers ----------
def verify_signature(raw: bytes, header: str | None) -> bool:
    """Check Meta's X-Hub-Signature-256 over the raw request body."""
    if not WA_APP_SECRET:
        # Unsigned mode: fine for local DRY_RUN demos, refused in production below.
        return DRY_RUN
    if not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(WA_APP_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header[len("sha256=") :].strip())


def already_handled(message_id: str) -> bool:
    """True if we have processed this WhatsApp message id before (Meta retries)."""
    if not message_id:
        return False
    with closing(db()) as con:
        try:
            con.execute("INSERT INTO seen_messages (id, ts) VALUES (?,?)", (message_id, time.time()))
        except sqlite3.IntegrityError:
            return True
        con.execute("DELETE FROM seen_messages WHERE ts < ?", (time.time() - 7 * 86400,))
        con.commit()
    return False


def normalize(number: str) -> str | None:
    """Return digits with country code, or None for withheld/unknown numbers."""
    digits = re.sub(r"\D", "", number or "")
    if len(digits) < 7:
        return None
    if len(digits) == 10:  # local number, add default country code
        digits = DEFAULT_CC + digits
    return digits


def _parse_error(status: int, text: str) -> WhatsAppError:
    try:
        e = json.loads(text).get("error", {})
    except ValueError:
        return WhatsAppError(status, None, f"HTTP {status}", text[:200])
    data = e.get("error_data") or {}
    return WhatsAppError(
        status, e.get("code"), e.get("message") or f"HTTP {status}", data.get("details", "")
    )


async def wa_post(payload: dict) -> dict | None:
    """Send to the Cloud API, retrying transient failures with backoff."""
    if DRY_RUN:
        sys_log.info("[DRY_RUN] WhatsApp -> %s", payload)
        return None
    if _client is None:
        raise RuntimeError("HTTP client not started - call through the running app")

    url = f"https://graph.facebook.com/{GRAPH_VERSION}/{WA_PHONE_ID}/messages"
    last: Exception | None = None
    for attempt in range(MAX_RETRIES):
        if attempt:
            # exponential backoff with jitter, so retries don't sync up across callers
            await asyncio.sleep(min(2 ** attempt, 8) * (0.5 + random.random()))
        try:
            r = await _client.post(
                url,
                headers={"Authorization": f"Bearer {WA_TOKEN}"},
                json={"messaging_product": "whatsapp", **payload},
            )
        except httpx.HTTPError as exc:  # DNS, TLS, timeout, connection reset
            last = exc
            sys_log.warning("WhatsApp network error (attempt %d/%d): %r", attempt + 1, MAX_RETRIES, exc)
            continue

        if r.status_code < 400:
            return r.json()

        err = _parse_error(r.status_code, r.text)
        if "Retry-After" in r.headers:
            try:
                await asyncio.sleep(min(float(r.headers["Retry-After"]), 10))
            except ValueError:
                pass
        if not err.retryable:
            sys_log.error("WhatsApp rejected the message: %s", err)
            raise err
        last = err
        sys_log.warning("WhatsApp transient error (attempt %d/%d): %s", attempt + 1, MAX_RETRIES, err)

    sys_log.error("WhatsApp giving up after %d attempts: %s", MAX_RETRIES, last)
    raise last


async def send_template(to: str):
    await wa_post(
        {
            "to": to,
            "type": "template",
            "template": {
                "name": WA_TEMPLATE,
                "language": {"code": WA_LANG},
                "components": [
                    {"type": "body", "parameters": [{"type": "text", "text": BUSINESS_NAME}]},
                    *[
                        {
                            "type": "button",
                            "sub_type": "quick_reply",
                            "index": str(i),
                            "parameters": [{"type": "payload", "payload": str(i + 1)}],
                        }
                        for i in range(3)
                    ],
                ],
            },
        }
    )


async def send_text(to: str, body: str):
    await wa_post({"to": to, "type": "text", "text": {"body": body}})


async def alert_owner(text: str):
    if DRY_RUN or not (TG_TOKEN and TG_CHAT):
        sys_log.info("[OWNER ALERT] %s", text)
        return
    async with httpx.AsyncClient(timeout=10) as c:
        await c.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={"chat_id": TG_CHAT, "text": text},
        )


def in_quiet_hours(now: datetime | None = None) -> bool:
    """True inside the configured do-not-disturb window, e.g. QUIET_HOURS="22-8"."""
    if not QUIET_HOURS:
        return False
    try:
        start_s, _, end_s = QUIET_HOURS.partition("-")
        start, end = int(start_s), int(end_s)
    except ValueError:
        sys_log.warning("QUIET_HOURS=%r is not in 'HH-HH' form; ignoring it.", QUIET_HOURS)
        return False
    if now is None:
        try:
            # Windows ships no zone database; the tzdata package supplies it.
            now = datetime.now(ZoneInfo(TIMEZONE)) if ZoneInfo else datetime.now()
        except Exception:
            sys_log.warning(
                "TIMEZONE=%r unavailable (on Windows, pip install tzdata);"
                " using system local time.", TIMEZONE)
            now = datetime.now()
    hour = now.hour
    if start == end:
        return False
    if start < end:            # e.g. 1-6
        return start <= hour < end
    return hour >= start or hour < end  # window crosses midnight, e.g. 22-8


_hits: dict[str, list[float]] = {}


def rate_limited(key: str) -> bool:
    """Sliding one-minute window per caller IP. In-memory: resets on restart."""
    if RATE_LIMIT_PER_MIN <= 0:
        return False
    now = time.time()
    seen = [t for t in _hits.get(key, []) if now - t < 60]
    if len(seen) >= RATE_LIMIT_PER_MIN:
        _hits[key] = seen
        return True
    seen.append(now)
    _hits[key] = seen
    if len(_hits) > 1000:  # keep the dict from growing without bound
        for k in [k for k, v in _hits.items() if not v or now - v[-1] > 120]:
            _hits.pop(k, None)
    return False


# Background sends, tracked so shutdown can wait for them.
_pending: set[asyncio.Task] = set()


async def deliver_template(phone: str, event_id: int):
    """Send the opening template and write the real outcome back to its event row."""
    try:
        await send_template(phone)
    except Exception as exc:
        why = str(exc) if isinstance(exc, WhatsAppError) else f"{type(exc).__name__}: {exc}"
        update_event(event_id, f"SEND FAILED: {why}")
        sys_log.error("template send failed for %s: %s", phone, why)
        await alert_owner(f"Missed call from +{phone} but the WhatsApp reply FAILED: {why}")
        return
    update_event(event_id, "template sent")
    await alert_owner(f"Missed call from +{phone}. Instant WhatsApp reply sent.")


def spawn(coro):
    task = asyncio.create_task(coro)
    _pending.add(task)
    task.add_done_callback(_pending.discard)
    return task


# ---------- missed call endpoint ----------
@app.post("/missed-call")
async def missed_call(request: Request, x_secret: str | None = Header(default=None)):
    # MacroDroid can send JSON, form data or query params; accept all.
    data = {}
    try:
        data = await request.json()
    except Exception:
        try:
            data = dict(await request.form())
        except Exception:
            pass
    data = {**dict(request.query_params), **(data if isinstance(data, dict) else {})}

    client_ip = (request.client.host if request.client else "?") or "?"
    if rate_limited(client_ip):
        sys_log.warning("rate limited /missed-call from %s", client_ip)
        raise HTTPException(status_code=429, detail="too many requests")

    secret = x_secret or data.get("secret", "")
    if not hmac.compare_digest(str(secret), SHARED_SECRET):
        sys_log.warning("bad secret on /missed-call from %s", client_ip)
        raise HTTPException(status_code=401, detail="bad secret")

    phone = normalize(str(data.get("number", "")))
    if not phone:
        return {"status": "ignored", "reason": "withheld or invalid number"}
    if has_opted_out(phone):
        log(phone, "missed_call", "opted out, not messaged")
        return {"status": "ignored", "reason": "customer opted out"}
    if recently_messaged(phone):
        log(phone, "missed_call", "duplicate, not messaged")
        return {"status": "ignored", "reason": "already messaged recently"}
    if in_quiet_hours():
        log(phone, "missed_call", "quiet hours, not messaged")
        sys_log.info("quiet hours: not messaging %s", phone)
        return {"status": "ignored", "reason": "quiet hours"}

    # Answer the phone's automation immediately and send in the background: a slow Meta
    # response must not make MacroDroid time out and re-POST the same call.
    event_id = log(phone, "missed_call", "queued")
    spawn(deliver_template(phone, event_id))
    return {"status": "queued", "to": phone}


# ---------- WhatsApp webhook ----------
@app.get("/whatsapp/webhook")
async def wa_verify(request: Request):
    q = request.query_params
    if q.get("hub.mode") == "subscribe" and q.get("hub.verify_token") == WA_VERIFY_TOKEN:
        return PlainTextResponse(q.get("hub.challenge", ""))
    raise HTTPException(status_code=403)


def extract_choice(msg: dict) -> str:
    t = msg.get("type")
    if t == "button":
        return (msg["button"].get("payload") or msg["button"].get("text") or "").strip()
    if t == "interactive":
        i = msg["interactive"]
        r = i.get("button_reply") or i.get("list_reply") or {}
        return (r.get("id") or r.get("title") or "").strip()
    if t == "text":
        return msg["text"]["body"].strip()
    return ""


@app.post("/whatsapp/webhook")
async def wa_inbound(
    request: Request,
    x_hub_signature_256: str | None = Header(default=None),
):
    raw = await request.body()
    if not verify_signature(raw, x_hub_signature_256):
        raise HTTPException(status_code=403, detail="bad signature")
    try:
        body = json.loads(raw)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad json")
    for entry in body.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})

            # Delivery receipts. A message Meta "accepted" can still fail here, and this
            # is the only place the reason is ever reported.
            for st in value.get("statuses", []) or []:
                state = st.get("status", "")
                phone = st.get("recipient_id", "")
                if state == "failed":
                    errs = st.get("errors") or [{}]
                    e = errs[0]
                    why = f"code {e.get('code')}: {e.get('title') or e.get('message') or 'unknown'}"
                    if det := (e.get("error_data") or {}).get("details"):
                        why += f" - {det}"
                    log(phone, "status", f"DELIVERY FAILED ({why})")
                    sys_log.error("WhatsApp delivery failed -> %s %s", phone, why)
                    await alert_owner(f"WhatsApp to +{phone} FAILED: {why}")
                elif state in ("delivered", "read"):
                    log(phone, "status", state)

            for msg in value.get("messages", []) or []:
                if already_handled(msg.get("id", "")):
                    continue
                # One bad message must not fail the whole batch: returning 5xx makes Meta
                # redeliver everything, and the ids are already marked as handled.
                try:
                    await handle_message(msg)
                except Exception as exc:
                    phone = msg.get("from", "")
                    log(phone, "reply", f"HANDLER FAILED: {exc}")
                    sys_log.exception("webhook handler failed for %s", phone)
    return {"ok": True}


async def handle_message(msg: dict):
    phone = msg.get("from", "")
    choice = extract_choice(msg).lower()
    if choice in STOP_WORDS:
        set_opt_out(phone, True)
        log(phone, "reply", "OPTED OUT")
        await send_text(phone, OPT_OUT_REPLY)
        await alert_owner(f"+{phone} opted out of messages.")
        return
    if choice in ("start", "unstop", "resume"):
        set_opt_out(phone, False)
        log(phone, "reply", "opted back in")
        await send_text(phone, OPT_IN_REPLY)
        return
    if choice in ("1", "prices", "price"):
        reply, label = f"Our prices:\n{PRICES_TEXT}", "asked for prices"
    elif choice in ("2", "book", "to book", "booking"):
        reply, label = f"Book here: {BOOKING_LINK}", "wants to book"
    elif choice in ("3", "callback", "call back", "a callback"):
        reply, label = "Got it! We'll call you back shortly.", "wants a CALLBACK"
    else:
        reply = "Reply 1 for prices, 2 to book, 3 for a callback."
        label = f"sent: {choice[:80]!r}"
    log(phone, "reply", label)
    await send_text(phone, reply)
    await alert_owner(f"+{phone} {label}")


# ---------- dashboard ----------
def dashboard_authorized(header: str | None) -> bool:
    if not DASHBOARD_PASSWORD:
        return True
    if not header or not header.lower().startswith("basic "):
        return False
    try:
        user, _, pw = base64.b64decode(header.split(None, 1)[1]).decode().partition(":")
    except Exception:
        return False
    return hmac.compare_digest(user, DASHBOARD_USER) and hmac.compare_digest(pw, DASHBOARD_PASSWORD)


@app.get("/healthz")
async def healthz():
    return {"ok": True, "dry_run": DRY_RUN}


@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard(authorization: str | None = Header(default=None)):
    if not dashboard_authorized(authorization):
        return Response(
            status_code=401,
            content="Authentication required.",
            headers={"WWW-Authenticate": 'Basic realm="dashboard"'},
        )
    with closing(db()) as con:
        rows = con.execute("SELECT * FROM events ORDER BY ts DESC LIMIT 100").fetchall()
        missed = con.execute(
            "SELECT COUNT(DISTINCT phone) FROM events WHERE kind='missed_call' AND detail='template sent'"
        ).fetchone()[0]
        repliers = con.execute(
            "SELECT COUNT(DISTINCT phone) FROM events WHERE kind='reply'"
        ).fetchone()[0]
        callbacks = con.execute(
            "SELECT COUNT(DISTINCT phone) FROM events WHERE kind='reply' AND detail LIKE '%CALLBACK%'"
        ).fetchone()[0]
        bookings = con.execute(
            "SELECT COUNT(DISTINCT phone) FROM events WHERE kind='reply' AND detail='wants to book'"
        ).fetchone()[0]
    rate = f"{round(100 * repliers / missed)}%" if missed else "0%"
    tiles = "".join(
        f"<div class=t><b>{v}</b><span>{k}</span></div>"
        for k, v in [
            ("Missed calls", missed),
            ("Customers replied", repliers),
            ("Reply rate", rate),
            ("Want to book", bookings),
            ("Want callback", callbacks),
        ]
    )
    tr = "".join(
        f"<tr><td>{time.strftime('%d %b %H:%M:%S', time.localtime(r['ts']))}</td>"
        f"<td>+{html.escape(r['phone'])}</td>"
        f"<td>{ {'missed_call': 'Missed call', 'reply': 'Customer reply'}.get(r['kind'], 'Delivery') }</td>"
        f"<td>{html.escape(r['detail'] or '')}</td></tr>"
        for r in rows
    )
    return f"""<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
<meta http-equiv=refresh content=5><title>Missed Calls</title>
<style>body{{font:16px system-ui;margin:24px;background:#0f1115;color:#e8e8e8}}
table{{border-collapse:collapse;width:100%}}td,th{{padding:10px;border-bottom:1px solid #2a2d35;text-align:left}}
th{{color:#8a8f98}}
.tiles{{display:flex;gap:12px;flex-wrap:wrap;margin:16px 0 24px}}
.t{{background:#181b22;border-radius:10px;padding:14px 18px;min-width:120px}}
.t b{{display:block;font-size:28px}}.t span{{color:#8a8f98;font-size:13px}}</style>
<h2>{html.escape(BUSINESS_NAME)}: missed calls</h2>
<div class=tiles>{tiles}</div>
<table><tr><th>Time</th><th>Number</th><th>Event</th><th>Detail</th></tr>{tr}</table>"""
