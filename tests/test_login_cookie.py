#!/usr/bin/env python3
"""login cookie test for retention-pond.

Starts the real app.py in a temp dir with test-only credentials
(the passcode and session secret below are invented for this test and
are never the live ones) and asserts the login Set-Cookie is usable
by a cross-site client: SameSite=None + Secure + HttpOnly.

Run:  python3 tests/test_login_cookie.py
"""
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
import urllib.error

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEST_PASSCODE = "test-passcode-only-for-tests"


def _free_port():
    # bind port 0: the kernel hands out a genuinely free port. binding
    # a fixed probe port fails while the previous run's socket is
    # still in TIME_WAIT (the probe socket has no SO_REUSEADDR).
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class LoginCookieTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="retention-pond-test-")
        shutil.copy(os.path.join(REPO, "app.py"),
                    os.path.join(cls.tmp, "app.py"))
        env = {
            "PASSCODE_SHA256":
                hashlib.sha256(TEST_PASSCODE.encode()).hexdigest(),
            "SESSION_SECRET": "test-session-secret-only-for-tests",
            "PORT": str(_free_port()),
            "AUDIO_ROOT": os.path.join(cls.tmp, "audio"),
        }
        with open(os.path.join(cls.tmp, ".env"), "w") as f:
            for k, v in env.items():
                f.write("%s=%s\n" % (k, v))
        cls.port = int(env["PORT"])
        cls.base = "http://127.0.0.1:%d" % cls.port
        cls.proc = subprocess.Popen(
            [sys.executable, "app.py"],
            cwd=cls.tmp,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(cls.base + "/api/status",
                                            timeout=2) as r:
                    if r.status == 200:
                        return
            except Exception:
                time.sleep(0.2)
        raise RuntimeError("test server did not come up")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            cls.proc.kill()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _post(self, path, obj):
        req = urllib.request.Request(
            self.base + path,
            data=json.dumps(obj).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def test_login_sets_cross_site_cookie(self):
        status, headers, _ = self._post(
            "/api/login", {"passcode": TEST_PASSCODE})
        self.assertEqual(status, 200)
        cookie = headers.get("Set-Cookie", "")
        self.assertIn("tunes-add-session=", cookie)
        self.assertIn("SameSite=None", cookie)
        self.assertIn("Secure", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertNotIn("SameSite=Lax", cookie)

    def test_wrong_passcode_gets_no_cookie(self):
        status, headers, _ = self._post(
            "/api/login", {"passcode": "wrong"})
        self.assertEqual(status, 401)
        self.assertNotIn("Set-Cookie", headers)

    def test_status_reports_version(self):
        with urllib.request.urlopen(self.base + "/api/status",
                                    timeout=5) as r:
            body = json.loads(r.read())
        with open(os.path.join(REPO, "app.py")) as f:
            for line in f:
                if line.startswith("VERSION = "):
                    version = line.split('"')[1]
                    break
        self.assertEqual(body.get("version"), version)


if __name__ == "__main__":
    unittest.main(verbosity=2)
