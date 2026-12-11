"""Machine bearer auth for casu-mcp (Dec 11, 2026)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app


class FakeHandler:
    def __init__(self, headers):
        self.headers = headers


class MachineTokenTest(unittest.TestCase):
    def setUp(self):
        self.old = app.POND_MACHINE_TOKEN
        app.POND_MACHINE_TOKEN = "test-machine-token"

    def tearDown(self):
        app.POND_MACHINE_TOKEN = self.old

    def test_bearer_accepted(self):
        h = FakeHandler({"Authorization": "Bearer test-machine-token"})
        self.assertTrue(app.authed(h))

    def test_wrong_bearer_rejected(self):
        h = FakeHandler({"Authorization": "Bearer nope"})
        self.assertFalse(app.authed(h))

    def test_disabled_when_unset(self):
        app.POND_MACHINE_TOKEN = ""
        h = FakeHandler({"Authorization": "Bearer test-machine-token"})
        self.assertFalse(app.authed(h))

    def test_cookie_still_works(self):
        h = FakeHandler(
            {"Cookie": app.COOKIE_NAME + "=" + app.session_token()})
        self.assertTrue(app.authed(h))


if __name__ == "__main__":
    unittest.main()
