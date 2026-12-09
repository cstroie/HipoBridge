"""A POST rejected as session-expired even with fresh tokens must force a re-login.

Hipocrate answers such a POST with 409 + X-Hipo-Session-Expired, not with the login page, so
the login-page check alone never noticed a dead session (seen live: every patient search
404 until the server was restarted)."""

import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import asyncio
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock

import hippoclient
from hippoclient import HippoClient


def _run(coro):
    with ThreadPoolExecutor(1) as ex:
        return ex.submit(asyncio.run, coro).result()


class _Resp:
    def __init__(self, status, headers):
        self.status, self.headers = status, headers

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _Session:
    """Rejects every POST as session-expired until the client has logged in again."""
    cookie_jar = None

    def __init__(self, state):
        self.state, self.posts = state, 0

    def post(self, url, data=None, headers=None):
        self.posts += 1
        if self.state["alive"]:
            return _Resp(200, {})
        return _Resp(409, {"X-Hipo-Session-Expired": "1"})


class TestDeadSessionRelogin(unittest.TestCase):
    def _client(self, heals):
        state = {"alive": False, "logins": 0}
        c = HippoClient("http://test.invalid", None)
        c.session = _Session(state)

        async def login(session, user, pw, force=False):
            if force:
                state["logins"] += 1
                state["alive"] = heals
            return True

        async def tokens(user, pw, refresh=False):
            return {"hdnAuthGeneration": "1", "hdnAuthUserId": "u"}

        async def body(resp):
            return "<html>ok</html>" if resp.status == 200 else "<html>expired</html>"

        c.login_if_needed = login
        c._get_auth_tokens = tokens
        c.handle_response_encoding = body
        return c, state

    def test_a_dead_session_logs_in_again_and_the_post_succeeds(self):
        c, state = self._client(heals=True)
        text, err = _run(c.make_authenticated_request(
            "http://test.invalid/x", method="POST", data={"a": "b"},
            username="user", password="pass"))
        self.assertIsNone(err)
        self.assertIn("ok", text)
        self.assertEqual(state["logins"], 1)

    def test_a_session_that_stays_dead_is_reported_not_looped(self):
        c, state = self._client(heals=False)
        text, err = _run(c.make_authenticated_request(
            "http://test.invalid/x", method="POST", data={"a": "b"},
            username="user", password="pass"))
        self.assertIsNone(text)
        self.assertIn("still invalid", err)
        self.assertEqual(state["logins"], 1)  # one fresh login, then it gives up


if __name__ == "__main__":
    unittest.main()
