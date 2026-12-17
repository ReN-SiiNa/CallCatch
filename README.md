# CallCatch

Turn a missed call into an instant WhatsApp conversation.

A customer calls your business, nobody picks up, and they call your competitor instead.
CallCatch catches that call and sends an automatic WhatsApp message within seconds:

> Sorry we missed your call! Reply **1** for prices, **2** to book, **3** for a callback.

Whatever they tap, the answer goes out instantly and you get a Telegram alert.
Every call and reply lands in a local dashboard.

## How it works

```
Android phone              CallCatch (this app)           Customer
  missed call  ──POST──▶   /missed-call  ──WhatsApp──▶  template + 3 buttons
  (MacroDroid)                   │                             │
                                 │                          taps "2"
                                 ▼                             │
   Telegram alert  ◀──────  /whatsapp/webhook  ◀───────────────┘
                                 │
                                 ▼
                            calls.db  ──▶  /dashboard
```

Everything runs on one machine with SQLite. No Twilio, no CRM, no monthly SaaS bill.

**Setting it up for real?** [SETUP.md](SETUP.md) walks through Meta credentials, the
template, the webhook, MacroDroid and production, with a troubleshooting section.

## Try it without any credentials

```bash
python -m venv .venv && .venv/Scripts/activate     # Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env                               # DRY_RUN=1 is already set
DRY_RUN=1 uvicorn main:app --reload
```

In `DRY_RUN` mode every WhatsApp and Telegram call is printed to the console instead of sent,
so you can demo the whole flow offline:

```bash
curl -X POST localhost:8000/missed-call -H "X-Secret: change-me" -d '{"number":"9876543210"}' -H "Content-Type: application/json"
```

Then open http://localhost:8000/dashboard.

### Demo data

An empty dashboard is a bad first impression. To fill it with a plausible day of traffic:

```bash
python seed_demo.py          # 16 missed calls, 75% reply rate, one opt-out, one failed send
python seed_demo.py --reset  # wipe and reseed
```

Run the end-to-end check with `python smoke_test.py` (26 assertions, no credentials needed).

## Going live

1. **WhatsApp Cloud API** — create a Meta app, get `WA_TOKEN` and `WA_PHONE_ID`, and approve a
   template named `missed_call_reply` with one body variable (your business name) and three
   quick-reply buttons.
2. **Expose the server** — point a domain or tunnel at it, then register
   `https://your-host/whatsapp/webhook` in the Meta dashboard using your `WA_VERIFY_TOKEN`.
3. **Set `WA_APP_SECRET`** to your Meta App Secret. Inbound webhooks are rejected without it —
   it is what stops a stranger from forging customer replies.
4. **Phone side** — in MacroDroid or Tasker, trigger on "Call Missed" and POST
   `{"number": "[call_number]"}` to `/missed-call` with your `MISSED_CALL_SECRET`
   as the `X-Secret` header.
5. **Set `DASHBOARD_PASSWORD`** — the dashboard lists customer phone numbers.

The app prints a warning at startup for each of these left unset outside `DRY_RUN`.

## Endpoints

| Route | Purpose |
|---|---|
| `POST /missed-call` | Phone reports a missed call. Accepts JSON, form data or query params. Auth: `X-Secret`. |
| `GET /whatsapp/webhook` | Meta's subscription handshake. |
| `POST /whatsapp/webhook` | Customer replies. Verifies `X-Hub-Signature-256`, ignores duplicate message ids. |
| `GET /dashboard` | Stats tiles + last 100 events. HTTP Basic auth when a password is set. |
| `GET /healthz` | Liveness, and whether `DRY_RUN` is on. |

## Opt-out

A customer replying STOP, UNSUBSCRIBE or "band karo" is recorded in `opt_outs` and never
messaged again; replying START re-subscribes them. This is not optional politeness — WhatsApp
rates your number on how you handle opt-out, and ignoring it gets the number throttled or banned.

## Notes

- The same caller is only messaged once per `DEDUPE_HOURS` (default 3), so a customer
  redialling three times gets one message, not three.
- 10-digit numbers get `DEFAULT_COUNTRY_CODE` (default `91`) prepended; withheld and
  malformed numbers are ignored.
- WhatsApp only allows free-form replies inside a 24-hour window after the customer writes
  first, which is why the opening message must be an approved template.
- A send that fails is logged as `SEND FAILED` rather than counted as delivered, and does not
  open a dedupe window, so the next call to the same number is retried rather than swallowed.

## Talking to the Meta Cloud API

- One pooled `httpx` client for the process, opened and closed with the app, rather than a
  new TLS connection per message.
- Transient failures (5xx, 429, network errors, error 131056) are retried up to `MAX_RETRIES`
  with exponential backoff and jitter, honouring `Retry-After`. Policy errors such as an
  expired token or a message outside the 24-hour window fail immediately - retrying those
  just burns time.
- Rejections surface as `WhatsAppError` carrying Meta's numeric code, so a failure is logged
  as `code 190: Invalid OAuth access token`, not `HTTPStatusError`.
- Delivery receipts arrive on the webhook. A message Meta accepted can still fail later, and
  that webhook is the only place the reason is ever reported.
- One failing message cannot fail the whole webhook batch - returning 5xx would make Meta
  redeliver messages whose ids are already marked handled, so they would be dropped.

`python preflight.py <recipient>` checks a token and phone number ID and sends one real
`hello_world`, translating Meta's error codes into plain English.

**Most common setup mistake:** `WA_LANG`. Templates are usually approved as `en_US`, not
`en`, and a mismatch fails with error 132001.

## Not done yet

Known gaps, roughly in the order they will matter:

- **Single-tenant.** One set of credentials, one `calls.db`. Serving several businesses
  needs per-tenant storage and Meta Embedded Signup - an architectural change, not a
  feature.
- No automated backup of `calls.db` (see SETUP.md for the manual command).
- No CI, and `smoke_test.py` is assertions rather than pytest.
- Quiet hours skip the message entirely rather than queueing it for the morning.
