"""
Test helper: keep test runs from sending real email.

Importing this switches the site's SMTP off for the duration of the run (the pages then show the
reset/verify link on screen, which the tests read) and restores the previous setting on exit.
"""
import atexit
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from ml.db import fetch_all, get_connection  # noqa: E402


def _set(value):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE settings SET svalue=%s WHERE skey='smtp_enabled'", (value,))
        conn.commit()
    finally:
        conn.close()


_before = fetch_all("SELECT svalue FROM settings WHERE skey='smtp_enabled'")
if _before and _before[0]["svalue"] == "1":
    atexit.register(_set, "1")
    _set("0")
