"""Check WhatsApp Cloud API credentials and send one real test message.

    python preflight.py 919876543210      # your recipient, country code, digits only

Reads .env (or the environment). Prints Meta's real error code and what it means,
instead of the vague toast the API Setup page shows.
"""
import json
import os
import pathlib
import sys
import urllib.error
import urllib.request

GRAPH = "https://graph.facebook.com/v21.0"

# The errors that actually come up during first-time setup.
HINTS = {
    190: "Access token is expired or invalid. The token on the API Setup page lasts 24 HOURS.\n"
         "       Reload that page and copy a fresh one, or create a permanent System User token.",
    131030: "Recipient is not in your allowed list. A test number can only message numbers you\n"
            "       added under 'To' -> 'Manage phone number list' AND verified with the OTP.",
    131026: "Message undeliverable. Usually: that number has no active WhatsApp account, or it is\n"
            "       the same number as your sender, or it's a landline/VoIP number.",
    100: "Invalid parameter. Most often a wrong WA_PHONE_ID (use the Phone number ID, NOT the\n"
         "       phone number itself, and NOT the WhatsApp Business Account ID).",
    133010: "The sender number isn't registered yet on the Cloud API.",
    132001: "Template not found. Check the name and language match exactly what was approved.",
    132000: "Template parameter count doesn't match the approved template's variables.",
    131047: "Outside the 24-hour window - you must use an approved template, not free text.",
    131056: "Rate limited between this sender and recipient. Wait a bit.",
    368:    "Sender temporarily blocked for policy violations.",
}


def load_env():
    f = pathlib.Path(".env")
    if not f.exists():
        return
    for line in f.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, _, v = line.partition("=")
            os.environ.setdefault(k.strip(), v.split("#")[0].strip())


def call(method, path, body=None):
    req = urllib.request.Request(
        f"{GRAPH}/{path}",
        method=method,
        data=json.dumps(body).encode() if body else None,
        headers={
            "Authorization": f"Bearer {os.environ['WA_TOKEN']}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read()), None
    except urllib.error.HTTPError as e:
        try:
            return None, json.loads(e.read())
        except Exception:
            return None, {"error": {"message": f"HTTP {e.code}", "code": e.code}}
    except Exception as e:
        return None, {"error": {"message": str(e), "code": 0}}


def show_error(err):
    e = err.get("error", {})
    code = e.get("code")
    print(f"  FAILED  code {code}  {e.get('message', '')}")
    if e.get("error_data", {}).get("details"):
        print(f"          details: {e['error_data']['details']}")
    if code in HINTS:
        print(f"  ----->  {HINTS[code]}")
    elif sub := e.get("error_subcode"):
        print(f"          subcode {sub}")


def main():
    load_env()
    missing = [k for k in ("WA_TOKEN", "WA_PHONE_ID") if not os.environ.get(k)]
    if missing:
        sys.exit(f"Set these in .env first: {', '.join(missing)}")
    if len(sys.argv) < 2:
        sys.exit("Usage: python preflight.py <recipient, digits only, e.g. 919876543210>")
    to = "".join(c for c in sys.argv[1] if c.isdigit())

    print("\n1. Checking token and phone number ID")
    data, err = call("GET", f"{os.environ['WA_PHONE_ID']}?fields=display_phone_number,verified_name,quality_rating")
    if err:
        show_error(err)
        sys.exit(1)
    print(f"  OK      sending as {data.get('verified_name')} ({data.get('display_phone_number')})"
          f"  quality={data.get('quality_rating', 'n/a')}")

    print("\n2. Sending the built-in hello_world template")
    body = {
        "messaging_product": "whatsapp",
        "to": to,
        "type": "template",
        "template": {"name": "hello_world", "language": {"code": "en_US"}},
    }
    data, err = call("POST", f"{os.environ['WA_PHONE_ID']}/messages", body)
    if err:
        show_error(err)
        sys.exit(1)
    print(f"  OK      accepted by Meta, id {data['messages'][0]['id']}")
    print(f"          status: {data['messages'][0].get('message_status', 'accepted')}")

    print("\nMeta accepted the message. If it does NOT arrive on the phone:")
    print("  - the number is not verified in the 'To' list (add it, enter the OTP)")
    print("  - that number has no active WhatsApp")
    print("  - 'accepted' only means queued; delivery failures arrive on your webhook\n")


main()
