"""Fill calls.db with a plausible day of traffic, so the dashboard looks alive on camera.

    python seed_demo.py           # add demo history
    python seed_demo.py --reset   # wipe first
"""
import os
import random
import sys
import time

import main

random.seed(7)
NOW = time.time()

# (hours ago, last 4 digits, what the customer did)
SCRIPT = [
    (9.5, "4821", "prices"),
    (8.8, "9310", "book"),
    (8.1, "7745", None),
    (7.4, "2096", "callback"),
    (6.9, "5518", "prices"),
    (6.2, "8803", "book"),
    (5.6, "1274", None),
    (4.8, "6659", "callback"),
    (4.1, "3387", "prices"),
    (3.5, "7012", "book"),
    (2.7, "9941", None),
    (1.9, "4406", "callback"),
    (1.2, "8158", "prices"),
    (0.6, "2733", "book"),
    (0.2, "5590", None),
]
DETAIL = {
    "prices": "asked for prices",
    "book": "wants to book",
    "callback": "wants a CALLBACK",
}


def insert(con, ts, phone, kind, detail):
    con.execute(
        "INSERT INTO events (ts, phone, kind, detail) VALUES (?,?,?,?)", (ts, phone, kind, detail)
    )


def main_():
    if "--reset" in sys.argv:
        for t in ("events", "seen_messages", "opt_outs"):
            with main.closing(main.db()) as con:
                con.execute(f"DELETE FROM {t}")
                con.commit()
        print("cleared existing data")

    with main.closing(main.db()) as con:
        for hours_ago, tail, action in SCRIPT:
            # 91 + a 10-digit Indian mobile
            phone = "9198" + str(random.randint(1000, 9999)) + tail
            called = NOW - hours_ago * 3600
            insert(con, called, phone, "missed_call", "template sent")
            if action:
                # customers answer somewhere between 20 seconds and 6 minutes later
                insert(con, called + random.uniform(20, 360), phone, "reply", DETAIL[action])
        # one person who opted out, and one call that failed to send
        optout = "919845510027"
        insert(con, NOW - 5.2 * 3600, optout, "missed_call", "template sent")
        insert(con, NOW - 5.1 * 3600, optout, "reply", "OPTED OUT")
        con.execute("INSERT OR REPLACE INTO opt_outs (phone, ts) VALUES (?,?)", (optout, NOW - 5.1 * 3600))
        insert(con, NOW - 3.0 * 3600, "919845533419", "missed_call", "SEND FAILED: ConnectError")
        con.commit()

    with main.closing(main.db()) as con:
        n = con.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    print(f"seeded. {n} events in {os.getenv('DB_PATH', 'calls.db')}")
    print("now run:  uvicorn main:app  ->  http://localhost:8000/dashboard")


main_()
