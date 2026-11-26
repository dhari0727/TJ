"""
Email flows, end to end: sign-up confirmation, resend, forgot password, reset, admin test message.

  ml/venv/Scripts/python.exe tests/mail_test.py

A small SMTP server on 127.0.0.1 captures every message, so nothing leaves this machine. The site's SMTP
settings are pointed at it for the run and restored afterwards. Needs Apache + MySQL.
"""
import email
import os
import re
import secrets
import socket
import sys
import threading
from email.header import decode_header, make_header

import requests

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from ml.db import fetch_all, get_connection  # noqa: E402

BASE = os.environ.get("BASE_URL", "http://localhost/travel_journel").rstrip("/")
PORT = 2525
DOMAIN = "mailprobe-journeyai.com"          # only ever delivered to the capture server below
results, inbox = [], []


def check(name, cond, detail=""):
    results.append((name, bool(cond)))
    print(("  PASS  " if cond else "  FAIL  ") + name + (f"   [{detail}]" if detail and not cond else ""))
    return bool(cond)


def db(sql, params=None):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


def serve(sock):
    def handle(c):
        f = c.makefile("rb")
        say = lambda s: c.sendall((s + "\r\n").encode())
        say("220 capture")
        rcpt = None
        while True:
            line = f.readline()
            if not line:
                break
            cmd = line.decode(errors="replace").strip()
            up = cmd.upper()
            if up.startswith("EHLO"):
                say("250 capture")
            elif up.startswith("MAIL FROM"):
                say("250 ok")
            elif up.startswith("RCPT TO"):
                rcpt = cmd.split(":", 1)[1].strip(" <>")
                say("250 ok")
            elif up == "DATA":
                say("354 go")
                data = []
                while True:
                    d = f.readline()
                    if d in (b".\r\n", b""):
                        break
                    data.append(d[1:] if d.startswith(b"..") else d)
                inbox.append((rcpt, email.message_from_bytes(b"".join(data))))
                say("250 queued")
            elif up == "QUIT":
                say("221 bye")
                break
            else:
                say("250 ok")
        c.close()

    while True:
        try:
            c, _ = sock.accept()
        except OSError:
            return
        threading.Thread(target=handle, args=(c,), daemon=True).start()


def parts(msg):
    out = {}
    for p in msg.walk():
        if p.get_content_maintype() == "text":
            out[p.get_content_subtype()] = p.get_payload(decode=True).decode("utf-8", "replace")
    return out


def mails(addr):
    return [m for r, m in inbox if r == addr]


def csrf(html):
    m = re.search(r'JA_CSRF=("[a-f0-9]+")', html) or re.search(r'name="csrf" value="([a-f0-9]+)"', html)
    return m.group(1).strip('"') if m else ""


def post(s, path, data):
    token = csrf(s.get(f"{BASE}/{path.split('?')[0]}", timeout=30).text)
    return s.post(f"{BASE}/{path}", data={"csrf": token, **data}, timeout=60)


def link(msg, page):
    body = parts(msg)
    m = re.search(r'href="([^"]*%s\?token=[a-f0-9]{64})"' % re.escape(page), body.get("html", ""))
    return m.group(1) if m else ""


def main():
    sock = socket.socket()
    sock.bind(("127.0.0.1", PORT))
    sock.listen(8)
    threading.Thread(target=serve, args=(sock,), daemon=True).start()

    keys = ["smtp_enabled", "smtp_host", "smtp_port", "smtp_encryption", "smtp_user", "smtp_from_email"]
    saved = {r["skey"]: r["svalue"] for r in db("SELECT skey, svalue FROM settings WHERE skey LIKE 'smtp%%'")}
    temp = {"smtp_enabled": "1", "smtp_host": "127.0.0.1", "smtp_port": str(PORT), "smtp_encryption": "none",
            "smtp_user": "", "smtp_from_email": f"site@{DOMAIN}"}
    addr = f"probe-{secrets.token_hex(4)}@{DOMAIN}"
    pw, pw2 = "Mail-Test#2026a", "Mail-Test#2026b"
    try:
        for k in keys:
            db("REPLACE INTO settings (skey, svalue, is_secret) VALUES (%s,%s,0)", (k, temp[k]))
        db("DELETE FROM rate_limits WHERE bucket LIKE 'register:%%' OR bucket LIKE 'forgot:%%'")

        print("\n== sign-up")
        s = requests.Session()
        token = csrf(s.get(f"{BASE}/register.php", timeout=30).text)
        __import__("time").sleep(4)             # the form refuses instant (bot-like) submissions
        r = s.post(f"{BASE}/register.php", timeout=60, data={
            "csrf": token, "fname": "Mail", "lname": "Probe", "eml": addr, "psw": pw, "sn": "1"})
        got = mails(addr)
        check("sign-up sends one confirmation email", len(got) == 1, f"{len(got)} sent; {r.status_code} {r.url}")
        check("sign-up tells the user an email was sent", "sent a confirmation link" in r.text, r.url)
        first = got[0] if got else email.message_from_string("")
        subject = str(make_header(decode_header(first.get("Subject", ""))))
        check("subject, sender and recipient are correct",
              "confirm your email" in subject and addr in first.get("To", "") and DOMAIN in first.get("From", ""), subject)
        body = parts(first)
        check("message has plain-text and HTML parts", "plain" in body and "html" in body, list(body))
        url = link(first, "verify-email.php")
        check("confirmation link points at this site", url.startswith(BASE + "/verify-email.php"), url)

        print("\n== resend and confirm")
        r = post(s, "verify-email.php", {"resend": "1"})
        check("resend delivers a second message", len(mails(addr)) == 2 and "We sent a new link" in r.text)
        newest = link(mails(addr)[-1], "verify-email.php")
        anon = requests.Session()
        check("an older link stops working after a resend", "not valid" in anon.get(url, timeout=30).text)
        r = anon.get(newest, timeout=30)
        check("newest link confirms the address", "email is confirmed" in r.text)
        check("account is marked verified", db("SELECT email_verified v FROM signup WHERE eml=%s", (addr,))[0]["v"] == 1)
        r = s.get(newest, timeout=30)
        check("opening a used link again, signed in, says it is already confirmed",
              "already confirmed" in r.text and "not valid" not in r.text)

        print("\n== forgot password")
        f = requests.Session()
        r = post(f, "forgot-pswd.php", {"next": "1", "email": addr})
        got = mails(addr)
        check("reset email is delivered", len(got) == 3, len(got))
        rurl = link(got[-1], "reset-password.php") if got else ""
        check("reset link points at this site", rurl.startswith(BASE + "/reset-password.php"), rurl)
        check("the page never shows the link when email works", "token=" not in r.text)
        page = f.get(rurl, timeout=30).text
        check("reset link opens the new-password form", 'name="psw"' in page)
        r = f.post(rurl, data={"csrf": csrf(page), "token": rurl.split("token=")[1], "psw": pw2, "next": "1"}, timeout=30)
        check("password is changed", "Password updated" in r.text)
        check("the reset link cannot be used twice", 'name="psw"' not in f.get(rurl, timeout=30).text)
        n = requests.Session()
        r = n.post(f"{BASE}/login.php", timeout=30, allow_redirects=False, data={
            "csrf": csrf(n.get(f"{BASE}/login.php", timeout=30).text), "eml": addr, "password": pw2, "lgn": "1"})
        check("log in works with the new password", r.status_code == 302, r.status_code)
        before = len(inbox)
        post(requests.Session(), "forgot-pswd.php", {"next": "1", "email": f"nobody@{DOMAIN}"})
        check("no email for an address that has no account", len(inbox) == before)
    finally:
        for k in keys:
            if k in saved:
                db("UPDATE settings SET svalue=%s WHERE skey=%s", (saved[k], k))
            else:
                db("DELETE FROM settings WHERE skey=%s", (k,))
        for t in ("signup", "audit_log", "email_log"):
            col = {"signup": "eml", "audit_log": "actor", "email_log": "to_addr"}[t]
            try:
                db(f"DELETE FROM {t} WHERE {col} LIKE %s", (f"%@{DOMAIN}",))
            except Exception:
                pass
        db("DELETE FROM rate_limits WHERE bucket LIKE %s", (f"%{DOMAIN}%",))
        sock.close()

    failed = [n for n, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
