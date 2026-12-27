"""python -m unittest discover tests      (no network; everything in a throwaway data folder)"""
import http.client
import io
import json
import os
import re
import socket
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

PORT = 18765
os.environ.update(NTU_BOOKING_DATA=tempfile.mkdtemp(prefix="nb-test-"), PORT=str(PORT))
for name in ("PUBLIC_URL", "REDIRECT_URL", "REDIRECT_FILE", "DISCORD_TOKEN"):
    os.environ.pop(name, None)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402
import manage  # noqa: E402
import notify  # noqa: E402
import server  # noqa: E402
import session  # noqa: E402

LOCAL = f"127.0.0.1:{PORT}"
ALICE, BOB = "111111111111111111", "222222222222222222"


def request(method, path, body=None, token=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=20)
    h = {"Host": LOCAL, "Origin": f"http://{LOCAL}", **(headers or {})}
    if token:
        h["Cookie"] = f"{server.COOKIE}={token}"
    c.request(method, path, None if method == "GET" else json.dumps(body or {}), h)
    r = c.getresponse()
    text = r.read().decode("utf-8")
    c.close()
    return r, text


def raw(data: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", PORT)) as s:
        s.sendall(data)
        s.settimeout(1.5)
        out = b""
        try:
            while d := s.recv(65536):
                out += d
        except OSError:
            pass
        return out


def person(discord_id):
    acct = session.account(config.discord_account(discord_id))
    acct.dir.mkdir(parents=True, exist_ok=True)
    server.set_discord(acct, discord_id)
    return acct, server.new_web_session(acct.name)


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        config.init_dirs()
        config.save({**config.load(), "allowed": ["b00000001"], "admins": ["b00000009"], "discord_token": "x",
                     "public_url": "https://now.trycloudflare.com"})
        cls.httpd = server.ThreadingHTTPServer(("127.0.0.1", PORT), server.Handler)
        cls.httpd.daemon_threads = True
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def setUp(self):
        server._fails.clear()
        server._fixed_page["ok"] = True


class Http(Base):
    def test_a_get_body_is_not_taken_for_a_second_request(self):
        inner = f"GET /api/venues HTTP/1.1\r\nHost: {LOCAL}\r\n\r\n".encode()
        out = raw(f"GET /api/login/options HTTP/1.1\r\nHost: {LOCAL}\r\nContent-Length: {len(inner)}\r\n\r\n".encode() + inner)
        self.assertEqual(out.count(b"HTTP/1.1 "), 1)

    def test_unreadable_bodies_close_the_connection(self):
        inner = f"GET /api/venues HTTP/1.1\r\nHost: {LOCAL}\r\n\r\n".encode()
        for head in ("Content-Length: 99999999", "Content-Length: abc", "Content-Length: -1",
                     "Content-Length: 0\r\nContent-Length: 9", "Transfer-Encoding: chunked"):
            with self.subTest(head):
                out = raw(f"POST /api/logout HTTP/1.1\r\nHost: {LOCAL}\r\n{head}\r\n\r\n".encode() + inner)
                self.assertLessEqual(out.count(b"HTTP/1.1 "), 1)

    def test_connection_is_still_reused_for_ordinary_requests(self):
        one = f"GET /api/venues HTTP/1.1\r\nHost: {LOCAL}\r\n\r\n".encode()
        self.assertEqual(raw(one + one).count(b"HTTP/1.1 200"), 2)

    def test_other_sites_are_refused(self):
        _, token = person(ALICE)
        self.assertEqual(request("POST", "/api/logout", token=token, headers={"Origin": "https://evil.example"})[0].status, 403)
        self.assertEqual(request("GET", "/api/me", token=token, headers={"Host": "evil.example"})[0].status, 403)

    def test_page_script_is_the_only_one_allowed(self):
        r, body = request("GET", "/")
        csp = r.getheader("Content-Security-Policy")
        script = re.search(r"<script>(.*?)</script>", body, re.S).group(1)
        self.assertIn(f"script-src {server._script_hash(script)};", csp)
        self.assertNotIn("script-src 'unsafe-inline'", csp)
        self.assertEqual(len(r.headers.get_all("Cache-Control")), 1)


class Accounts(Base):
    def test_nobody_can_claim_a_discord_id_by_typing_it(self):
        (_, alice), (bob, _) = person(ALICE), person(BOB)
        r, _ = request("POST", "/api/me/discord", {"discord_id": BOB}, alice)
        self.assertEqual(r.status, 404)
        self.assertIs(server._account_by_discord(BOB), bob)

    def test_token_given_to_another_application_is_refused(self):
        def answer(app_id):
            data = {"application": {"id": app_id}, "user": {"id": BOB, "username": "bob"}}
            return mock.patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(data).encode()))
        with mock.patch.object(notify, "application", return_value={"id": "42"}), \
                mock.patch.object(server, "_is_member", return_value=True):
            for app_id, status in (("666", 502), ("42", 200)):
                with self.subTest(app_id), answer(app_id):
                    state = server._new_code(server._oauth_states, "")
                    r, _ = request("POST", "/api/login/oauth", {"state": state, "access_token": "t"})
                    self.assertEqual(r.status, status)
                    self.assertEqual(bool(r.getheader("Set-Cookie")), status == 200)

    def test_parallel_guesses_stay_under_the_limit(self):
        tried = []

        def wrong(self, *a, **k):
            tried.append(1)
            time.sleep(0.05)
            raise session.NotLoggedIn("no")
        body = {"account": "b00000001", "password": "x"}
        with mock.patch.object(session.Account, "sso_login", wrong):
            ts = [threading.Thread(target=request, args=("POST", "/api/login", body)) for _ in range(30)]
            [t.start() for t in ts]
            [t.join() for t in ts]
        self.assertEqual(len(tried), server.LOGIN_FAILS_MAX["a"])

    def test_good_logins_do_not_count_as_failures(self):
        body = {"account": "b00000001", "password": "x", "remember": False}
        with mock.patch.object(session.Account, "sso_login"), mock.patch.object(server, "start_orders"):
            for _ in range(8):
                self.assertEqual(request("POST", "/api/login", body)[0].status, 200)

    def test_deleting_an_account_deletes_its_saved_pages(self):
        (alice, token), (bob, _) = person(ALICE), person(BOB)
        mine, other = (config.SNAPSHOT_DIR / f"_orders_{a.name}.html" for a in (alice, bob))
        mine.write_text("x"), other.write_text("x")
        self.assertEqual(request("DELETE", "/api/me", token=token)[0].status, 200)
        self.assertFalse(mine.exists())
        self.assertTrue(other.exists())

    def test_pay_link_of_somebody_turned_away(self):
        path = f"/pay/123?a=b99999999&s={server.pay_signature('b99999999', '123')}"
        with mock.patch.object(server.orders, "start_payment") as pay:
            self.assertEqual(request("GET", path)[0].status, 302)
            self.assertEqual(request("GET", "/pay/123?a=b00000001&s=%E5%81%87")[0].status, 302)
        pay.assert_not_called()


class FixedAddress(Base):
    FIXED, NOW = "https://www.example.edu/~me/nb/", "https://now.trycloudflare.com"

    def serve(self, answer):
        return mock.patch("urllib.request.urlopen", **answer)

    def test_state(self):
        down = notify.urllib.error.HTTPError(self.FIXED, 502, "", {}, None)
        for answer, ok in (({"return_value": io.BytesIO(self.NOW.encode() + b"\n")}, True),
                           ({"return_value": io.BytesIO(b"https://old.trycloudflare.com\n")}, False),
                           ({"side_effect": down}, False), ({"side_effect": TimeoutError()}, False)):
            with self.subTest(answer), self.serve(answer):
                self.assertEqual(notify.fixed_page_state(self.FIXED, self.NOW)[0], ok)

    def test_button_hides_while_the_fixed_address_is_down(self):
        with mock.patch.dict(os.environ, REDIRECT_URL=self.FIXED):
            for ok in (False, True):
                with mock.patch.object(notify, "fixed_page_state", return_value=(ok, "HTTP 502")):
                    server._check_fixed_page()
                self.assertEqual(json.loads(request("GET", "/api/login/options")[1])["discord_oauth"], ok)

    def test_without_a_fixed_address(self):
        with mock.patch.object(notify, "fixed_page_state") as state:
            server._check_fixed_page()
        state.assert_not_called()
        self.assertFalse(json.loads(request("GET", "/api/login/options")[1])["discord_oauth"])
        sent = []
        with mock.patch.object(manage, "_discord_setup"), redirect_stdout(io.StringIO()), \
                mock.patch.object(manage, "_notify_everybody", lambda *a: sent.append(a)):
            manage.main(["set-public-url", "https://other.trycloudflare.com", "--notify"])
        self.assertEqual(len(sent), 1)
        self.assertIn("https://other.trycloudflare.com", sent[0][0])

    def test_page_is_written(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, REDIRECT_FILE=f"{d}/nb/index.html"), \
                redirect_stdout(io.StringIO()):
            self.assertTrue(manage._write_redirect(self.NOW))
            self.assertEqual(Path(d, "nb/url.txt").read_text(), self.NOW + "\n")
            self.assertIn(self.NOW, Path(d, "nb/index.html").read_text(encoding="utf-8"))

    def test_new_address_still_goes_out_when_the_web_space_is_gone(self):
        sent = []
        with tempfile.TemporaryDirectory() as d:
            blocker = Path(d, "file")
            blocker.write_text("")
            with mock.patch.dict(os.environ, REDIRECT_FILE=f"{blocker}/nb/index.html", REDIRECT_URL=self.FIXED), \
                    mock.patch.object(manage, "_discord_setup"), redirect_stdout(io.StringIO()), \
                    mock.patch.object(notify, "fixed_page_state", return_value=(False, "HTTP 502")), \
                    mock.patch.object(manage, "_notify_everybody", lambda *a: sent.append(a)):
                manage.main(["set-public-url", "https://new.trycloudflare.com", "--notify"])
        self.assertEqual(len(sent), 1)
        self.assertIn("https://new.trycloudflare.com", sent[0][0])


if __name__ == "__main__":
    unittest.main()
