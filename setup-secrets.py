#!/usr/bin/env python3
"""setup-secrets.py — generate the secret lines for tunes-add's `.env`.

Run it, type a passcode when asked, paste the printed lines into `.env`.
It prints secrets to your terminal only; it never writes a file, and it
never writes anything to this repo. Keep the output private — treat it
like a password, because that is what it is.
"""
import getpass
import hashlib
import secrets

pw = getpass.getpass("passcode for this tunes-add instance: ")
pw2 = getpass.getpass("type it again to confirm: ")
if pw != pw2:
    raise SystemExit("passcodes did not match — run it again.")
if len(pw) < 8:
    raise SystemExit("passcode too short — use at least 8 characters.")

print()
print("# paste these lines into .env (next to app.py):")
print("PASSCODE_SHA256=" + hashlib.sha256(pw.encode()).hexdigest())
print("SESSION_SECRET=" + secrets.token_hex(32))
print("ACOUSTID_KEY=")
print()
print("# ACOUSTID_KEY stays blank unless you have an acoustid api key;")
print("# tagging falls back to musicbrainz without one.")
