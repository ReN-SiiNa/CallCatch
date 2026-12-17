# CallCatch setup

Getting from a fresh clone to real WhatsApp messages reaching real customers.

Work through it in order. Each stage is testable on its own, so when something breaks
you know which stage broke it.

- [Stage 0 - Run it locally](#stage-0---run-it-locally-10-minutes)
- [Stage 1 - WhatsApp credentials](#stage-1---whatsapp-credentials-30-minutes)
- [Stage 2 - The template](#stage-2---the-template-10-minutes-plus-approval)
- [Stage 3 - Expose the webhook](#stage-3---expose-the-webhook)
- [Stage 4 - The phone](#stage-4---the-phone-5-minutes)
- [Stage 5 - Production](#stage-5---production)
- [Troubleshooting](#troubleshooting)

---

## Stage 0 - Run it locally (10 minutes)

```bash
python -m venv .venv
.venv/Scripts/activate          # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env            # DRY_RUN=1 is already set
```

In `DRY_RUN` nothing is sent anywhere - outbound messages are logged instead, so you can
exercise the whole flow with no credentials.

```bash
python seed_demo.py             # optional: a day of demo history
uvicorn main:app --reload
```

Open <http://localhost:8000/dashboard>, then trigger a call:

```bash
curl -X POST localhost:8000/missed-call \
  -H "X-Secret: change-me" -H "Content-Type: application/json" \
  -d '{"number":"9876543210"}'
```

A row appears within five seconds and the console shows the WhatsApp payload that *would*
have gone out. Run `python smoke_test.py` for the full 46-assertion check.

**Done when:** the dashboard shows your test call.

---

## Stage 1 - WhatsApp credentials (30 minutes)

You need a Meta developer account. No business documents or card at this stage.

1. **developers.facebook.com** -> log in -> **My Apps** -> **Create App**
   -> use case **Other** -> type **Business**. Create a Meta Business Account when asked.
2. On the app dashboard find **WhatsApp** -> **Set up**. You land on **API Setup**.
3. Copy into `.env`:

   | API Setup page | `.env` |
   |---|---|
   | Temporary access token | `WA_TOKEN` |
   | Phone number ID | `WA_PHONE_ID` |

   The **Phone number ID** is a long number, not the phone number itself, and not the
   WhatsApp Business Account ID. Mixing these up is the most common Stage 1 mistake.

4. **App Settings -> Basic -> App Secret -> Show** -> `WA_APP_SECRET`.
5. Invent two random strings for `WA_VERIFY_TOKEN` and `MISSED_CALL_SECRET`.
6. Still on API Setup: **To** -> **Manage phone number list** -> add your test recipient
   -> **enter the OTP**. Added-but-unverified numbers silently fail. Max 5 recipients.

> **The temporary token expires in 24 hours.** Fine for testing. See
> [Stage 5](#stage-5---production) for a permanent one before you depend on it.

Verify before going further:

```bash
python preflight.py 919876543210      # country code, digits only, no +
```

It checks the token and phone ID, then sends a real `hello_world`, and translates Meta's
error codes into plain English.

**Done when:** `hello_world` arrives on the recipient phone. Nothing downstream can work
until it does - see [Troubleshooting](#troubleshooting) if it doesn't.

---

## Stage 2 - The template (10 minutes, plus approval)

WhatsApp does not let a business start a conversation with free text. The opening message
must be a pre-approved template. Submit this early - approval is usually minutes but can
take hours.

**WhatsApp Manager -> Message templates -> Create template**

| Field | Value |
|---|---|
| Category | **Utility** (not Marketing: cheaper, faster to approve, honest for this use) |
| Name | `missed_call_reply` - must match `WA_TEMPLATE` exactly |
| Language | note what you pick, usually **English (US)** |
| Body | `Sorry we missed your call at {{1}}! Reply 1 for prices, 2 to book, 3 for a callback.` |
| Buttons | **Quick Reply** x3 |

Exactly **one** body variable - the app passes one (your business name).

Then set `WA_LANG` to the template's language code, **exactly**. A template approved as
`en_US` with `WA_LANG=en` fails with error 132001. This catches almost everyone.

**Done when:** the template shows **Approved** in WhatsApp Manager.

---

## Stage 3 - Expose the webhook

Customer replies and delivery receipts arrive as HTTP callbacks *from Meta*, so Meta must
be able to reach your server. For testing, a tunnel is enough:

```bash
cloudflared tunnel --url http://localhost:8000
```

Copy the `https://....trycloudflare.com` URL it prints. Then in
**WhatsApp -> Configuration -> Webhook -> Edit**:

- **Callback URL**: `https://....trycloudflare.com/whatsapp/webhook`
- **Verify token**: your `WA_VERIFY_TOKEN`

Your server must already be running or verification fails.

Then click **Manage** next to Webhook fields and subscribe to **messages**. *This step is
easy to miss and nothing is delivered without it.* Delivery receipts come through the same
subscription.

> Quick tunnel URLs change every restart. For production use a real domain
> ([Stage 5](#stage-5---production)).

**Done when:** replying to the template produces a response, and the reply appears on
the dashboard.

---

## Stage 4 - The phone (5 minutes)

Install **MacroDroid** (or Tasker) on the Android phone that receives business calls.

New macro:

- **Trigger**: Call -> Missed Call
- **Action**: HTTP Request
  - Method `POST`
  - URL `https://<your-url>/missed-call`
  - Content type `application/json`
  - Body `{"number": "[call_number]"}`
  - Header `X-Secret: <your MISSED_CALL_SECRET>`

On the same WiFi you can skip the tunnel for this half and POST to
`http://<laptop-lan-ip>:8000/missed-call` - run uvicorn with `--host 0.0.0.0`. The tunnel
is only needed for Meta's inbound callbacks.

**Done when:** a genuine missed call produces a WhatsApp message.

---

## Stage 5 - Production

### A permanent token

The 24-hour token will expire mid-service. At **business.facebook.com -> Business Settings
-> Users -> System Users**: add a system user (Admin), **Assign Assets** -> your app ->
full control, then **Generate New Token** with `whatsapp_business_messaging` and
`whatsapp_business_management`. It is shown **once**.

### What Meta requires before real customers

| Requirement | Notes |
|---|---|
| A phone number not already on WhatsApp | If the business uses it in WhatsApp Business, they must delete that account first **and lose their chat history**. Usually the hardest part of onboarding a real client. |
| Display name approval | Must match the real business name. |
| Business verification | Registration / GST / utility bill. Days to weeks. Without it you are capped at 250 unique customers per 24h. |
| Payment method | On the WhatsApp Business Account. Sends fail without it once you leave the test number. |
| A real HTTPS domain | Quick tunnels change URL on restart. |

### Settings to change before going live

```bash
DRY_RUN=0
WA_APP_SECRET=...         # without it every inbound webhook is rejected
DASHBOARD_PASSWORD=...    # the dashboard lists customer phone numbers
MISSED_CALL_SECRET=...    # not the default
QUIET_HOURS=22-8          # do not message customers at 3am
LOG_FILE=callcatch.log
```

The app logs a warning at startup for each of these left unset.

### Running it

```bash
docker compose up -d        # reads .env, keeps calls.db in a named volume
docker compose logs -f
```

Put a reverse proxy (Caddy or nginx) in front for TLS on your own domain.

### Back up `calls.db`

It holds your entire lead history and opt-out list, in one file, unreplicated. Losing the
opt-out table means messaging people who asked you to stop.

```bash
sqlite3 calls.db ".backup backup-$(date +%F).db"
```

---

## Troubleshooting

### "Success" but no message arrives

The API returning success means Meta **queued** it, not that it was delivered. In order of
likelihood:

1. **Recipient not OTP-verified.** Added to the list is not the same as verified.
2. **Sending to the sender's own number.** WhatsApp drops this silently.
3. **It arrived and you missed it.** The test sender is a US `+1` number, so it shows as
   an unknown foreign contact. Search for it, and check **Archived**.
4. **Recipient number registered in the WhatsApp Business app**, so it went there.
5. Check **WhatsApp Manager -> Insights** for sent vs delivered - a straight answer with
   no webhook needed.

Once Stage 3 is done, delivery failures appear in the log, on the dashboard as `Delivery`
rows, and as a Telegram alert, with Meta's reason code.

### Common error codes

| Code | Meaning |
|---|---|
| 190 | Token expired or invalid - the API Setup token lasts 24h |
| 131030 | Recipient not in the allowed list (test numbers only) |
| 131026 | Undeliverable - no WhatsApp on that number, or sending to yourself |
| 132001 | Template not found - name or **language** mismatch (`en` vs `en_US`) |
| 132000 | Template variable count does not match the approved template |
| 131047 | Outside the 24-hour window - requires a template, not free text |
| 100 | Invalid parameter - usually the wrong `WA_PHONE_ID` |

`preflight.py` prints these with explanations.

### Webhook verification fails

Server not running, URL missing `/whatsapp/webhook`, or `WA_VERIFY_TOKEN` not matching
what you typed in the Meta dashboard.

### Replies arrive but nothing happens

You likely never subscribed to the **messages** field in Webhook -> Manage. Also check
`WA_APP_SECRET` is correct - a wrong secret makes every callback fail signature
verification with 403, which the log will show.

### The same caller gets no second message

By design: `DEDUPE_HOURS` (default 3) means one message per caller per window. Lower it
while testing.

### Nothing sends at night

`QUIET_HOURS` is working. Calls are still recorded, just not messaged.
