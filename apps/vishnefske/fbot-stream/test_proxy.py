"""Tests for proxy.py: the real proxy over real sockets, against a fake Keycloak
token endpoint and a fake stream backend, both in this process.

    python3 -m unittest discover -s apps/vishnefske/fbot-stream
"""

import hashlib
import http.client
import json
import sys
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import proxy  # noqa: E402

OWNER = "owner@example.org"
CLIENT = "fbot-stream"
SECRET = "client-secret-of-fbot-stream"
KEY = "0123456789abcdef0123456789abcdef"
SEGMENT_CHUNKS = [bytes([i]) * 40000 for i in range(5)]  # 200 kB, longer than one read


def serve(handler) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class FakeKeycloak(BaseHTTPRequestHandler):
    """Just the token endpoint, with PKCE checked the way Keycloak checks it."""

    codes: dict = {}  # code -> what the "browser" asked for at /auth
    issuer = ""

    def log_message(self, *args):
        pass

    def do_POST(self):
        form = urllib.parse.parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        one = {k: v[0] for k, v in form.items()}
        grant = self.codes.pop(one.get("code"), None)
        challenge = proxy.pkce_challenge(one.get("code_verifier", ""))
        ok = (
            self.path.endswith("/protocol/openid-connect/token")
            and grant
            and one.get("client_secret") == SECRET
            and one.get("client_id") == CLIENT
            and one.get("grant_type") == "authorization_code"
            and one.get("redirect_uri") == "https://fbot.example.org/auth/callback"
            and challenge == grant["challenge"]
        )
        if not ok:
            body = b'{"error":"invalid_grant"}'
            self.send_response(400)
        else:
            claims = {
                "iss": self.issuer,
                "aud": CLIENT,
                "exp": time.time() + 300,
                "nonce": grant["nonce"],
                "email": grant["email"],
                "email_verified": True,  # what Keycloak sends for a verified address
                **grant.get("extra", {}),
            }
            body = json.dumps({"id_token": f"x.{proxy.b64(json.dumps(claims).encode())}.y"}).encode()
            self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class FakeBackend(BaseHTTPRequestHandler):
    hits: list = []

    def log_message(self, *args):
        pass

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/vnd.apple.mpegurl")
        self.end_headers()

    def do_GET(self):
        self.hits.append(self.path)
        if self.path == "/seg12.ts":
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.send_header("Content-Length", str(sum(map(len, SEGMENT_CHUNKS))))
            self.end_headers()
            for chunk in SEGMENT_CHUNKS:
                self.wfile.write(chunk)
                self.wfile.flush()
                time.sleep(0.01)
        elif self.path in ("/", "/stream.m3u8"):
            body = b"<video>" if self.path == "/" else b"#EXTM3U\n"
            self.send_response(200)
            self.send_header(
                "Content-Type", "text/html" if self.path == "/" else "application/vnd.apple.mpegurl"
            )
            self.send_header("Cache-Control", "no-store")
            self.send_header("Set-Cookie", "backend=leak")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()


class ProxyCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        FakeKeycloak.codes = {}
        proxy.Handler.log_message = lambda *args: None  # quiet test output
        cls.keycloak = serve(FakeKeycloak)
        kc = f"http://127.0.0.1:{cls.keycloak.server_port}"
        FakeKeycloak.issuer = f"{kc}/realms/vishnefske"
        cls.backend = serve(FakeBackend)
        cls.cfg = proxy.Config(
            public_url="https://fbot.example.org",
            owner_email=OWNER,
            keycloak_url=kc,
            realm="vishnefske",
            client_id=CLIENT,
            client_secret=SECRET,
            session_secret=KEY,
            backend_url=f"http://127.0.0.1:{cls.backend.server_port}",
            upstream_timeout=2,
        )
        cls.proxy = proxy.make_server(cls.cfg, "127.0.0.1", 0)
        threading.Thread(target=cls.proxy.serve_forever, daemon=True).start()
        cls.port = cls.proxy.server_port

    @classmethod
    def tearDownClass(cls):
        for s in (cls.proxy, cls.keycloak, cls.backend):
            s.shutdown()
            s.server_close()

    def setUp(self):
        FakeBackend.hits.clear()

    # -- helpers
    def get(self, path, cookies=None, method="GET", port=None):
        conn = http.client.HTTPConnection("127.0.0.1", port or self.port, timeout=5)
        headers = {"Cookie": cookies} if cookies else {}
        conn.request(method, path, headers=headers)
        res = conn.getresponse()
        body = res.read()
        out = (res.status, res, body)
        conn.close()
        return out

    @staticmethod
    def set_cookies(res):
        return {
            c.split("=", 1)[0]: c.split(";")[0].split("=", 1)[1] for c in res.msg.get_all("Set-Cookie") or []
        }

    def start_login(self):
        status, res, _ = self.get("/auth/login")
        self.assertEqual(status, 302)
        loc = urllib.parse.urlsplit(res.getheader("Location"))
        return loc, dict(urllib.parse.parse_qsl(loc.query)), self.set_cookies(res)

    def login(self, email=OWNER, extra=None, code="code-1"):
        """The whole dance up to the callback; returns the callback's response."""
        _, q, cookies = self.start_login()
        FakeKeycloak.codes[code] = {
            "nonce": q["nonce"],
            "challenge": q["code_challenge"],
            "email": email,
            "extra": extra or {},
        }
        cb = f"/auth/callback?code={code}&state={urllib.parse.quote(q['state'])}"
        return self.get(cb, cookies=f"{proxy.LOGIN_COOKIE}={cookies[proxy.LOGIN_COOKIE]}")

    def session(self):
        status, res, _ = self.login()
        self.assertEqual(status, 302)
        return f"{proxy.SESSION_COOKIE}={self.set_cookies(res)[proxy.SESSION_COOKIE]}"

    # -- login
    def test_login_redirects_to_keycloak_with_pkce_state_nonce(self):
        loc, q, cookies = self.start_login()
        self.assertEqual(
            f"{loc.scheme}://{loc.netloc}{loc.path}", f"{FakeKeycloak.issuer}/protocol/openid-connect/auth"
        )
        self.assertEqual(q["client_id"], CLIENT)
        self.assertEqual(q["response_type"], "code")
        self.assertEqual(q["redirect_uri"], "https://fbot.example.org/auth/callback")
        self.assertEqual(q["code_challenge_method"], "S256")
        self.assertIn("openid", q["scope"].split())
        self.assertIn("email", q["scope"].split())
        for name in ("state", "nonce", "code_challenge"):
            self.assertGreaterEqual(len(q[name]), 32)
        pending = proxy.unsign(self.cfg.key, cookies[proxy.LOGIN_COOKIE])
        self.assertEqual((pending["state"], pending["nonce"]), (q["state"], q["nonce"]))
        self.assertEqual(proxy.pkce_challenge(pending["verifier"]), q["code_challenge"])

    def test_login_cookie_flags(self):
        _, res, _ = self.get("/auth/login")
        for flag in ("Secure", "HttpOnly", "SameSite=Lax", "Path=/"):
            self.assertIn(flag, res.getheader("Set-Cookie"))

    def test_each_login_has_its_own_state_nonce_and_verifier(self):
        a, b = self.start_login()[1], self.start_login()[1]
        for name in ("state", "nonce", "code_challenge"):
            self.assertNotEqual(a[name], b[name])

    def test_unauthenticated_root_redirects_to_login(self):
        status, res, _ = self.get("/")
        self.assertEqual((status, res.getheader("Location")), (302, "/auth/login"))
        self.assertEqual(FakeBackend.hits, [])

    def test_callback_success_sets_a_session_and_the_root_is_served(self):
        status, res, _ = self.login()
        self.assertEqual((status, res.getheader("Location")), (302, "/"))
        cookies = self.set_cookies(res)
        for header in res.msg.get_all("Set-Cookie"):
            if header.startswith(proxy.SESSION_COOKIE):
                for flag in ("Secure", "HttpOnly", "SameSite=Lax", "Path=/", "Max-Age=86400"):
                    self.assertIn(flag, header)
        self.assertEqual(cookies[proxy.LOGIN_COOKIE], "")  # the login cookie is spent
        status, _, body = self.get("/", cookies=f"{proxy.SESSION_COOKIE}={cookies[proxy.SESSION_COOKIE]}")
        self.assertEqual((status, body), (200, b"<video>"))

    def test_callback_refuses_another_user(self):
        status, res, body = self.login(email="someone@else.example")
        self.assertEqual(status, 403)
        self.assertIn(b"not the owner", body)
        self.assertNotIn(proxy.SESSION_COOKIE, self.set_cookies(res))

    def test_callback_owner_email_is_case_insensitive_but_exact(self):
        self.assertEqual(self.login(email=OWNER.upper())[0], 302)
        self.assertEqual(self.login(email="x" + OWNER)[0], 403)
        self.assertEqual(self.login(email="")[0], 403)

    def test_callback_refuses_an_email_that_is_not_verified(self):
        for verified in (False, None, "true"):  # false, absent-as-null, and a string
            status, res, body = self.login(extra={"email_verified": verified})
            self.assertEqual(status, 403, verified)
            self.assertIn(b"not verified", body)
            self.assertNotIn(proxy.SESSION_COOKIE, self.set_cookies(res))

    def test_callback_refuses_wrong_issuer_audience_expiry_and_nonce(self):
        for extra, why in (
            ({"iss": "https://evil.example/realms/vishnefske"}, b"issuer"),
            ({"aud": "pomodoro"}, b"audience"),
            ({"exp": time.time() - 5}, b"expired"),
        ):
            status, _, body = self.login(extra=extra)
            self.assertEqual(status, 400, extra)
            self.assertIn(why, body)
        _, q, cookies = self.start_login()
        FakeKeycloak.codes["c"] = {"nonce": "other", "challenge": q["code_challenge"], "email": OWNER}
        status, _, body = self.get(
            f"/auth/callback?code=c&state={q['state']}",
            cookies=f"{proxy.LOGIN_COOKIE}={cookies[proxy.LOGIN_COOKIE]}",
        )
        self.assertEqual(status, 400)
        self.assertIn(b"nonce", body)

    def test_callback_refuses_a_bad_or_missing_state(self):
        _, q, cookies = self.start_login()
        login = f"{proxy.LOGIN_COOKIE}={cookies[proxy.LOGIN_COOKIE]}"
        FakeKeycloak.codes["c"] = {"nonce": q["nonce"], "challenge": q["code_challenge"], "email": OWNER}
        self.assertEqual(self.get("/auth/callback?code=c&state=forged", cookies=login)[0], 400)
        self.assertEqual(self.get("/auth/callback?code=c", cookies=login)[0], 400)
        self.assertEqual(self.get(f"/auth/callback?state={q['state']}", cookies=login)[0], 400)
        self.assertIn("c", FakeKeycloak.codes)  # no code was spent on a bad state

    def test_callback_without_the_login_cookie_or_with_a_tampered_one(self):
        _, q, cookies = self.start_login()
        cb = f"/auth/callback?code=c&state={q['state']}"
        self.assertEqual(self.get(cb)[0], 400)
        tampered = cookies[proxy.LOGIN_COOKIE][:-2] + "AA"
        self.assertEqual(self.get(cb, cookies=f"{proxy.LOGIN_COOKIE}={tampered}")[0], 400)

    def test_callback_with_a_wrong_pkce_verifier_is_rejected_by_keycloak(self):
        _, q, cookies = self.start_login()
        FakeKeycloak.codes["c"] = {"nonce": q["nonce"], "challenge": "not-this-one", "email": OWNER}
        status, _, _ = self.get(
            f"/auth/callback?code=c&state={q['state']}",
            cookies=f"{proxy.LOGIN_COOKIE}={cookies[proxy.LOGIN_COOKIE]}",
        )
        self.assertEqual(status, 502)

    def test_callback_when_keycloak_is_down(self):
        cfg = proxy.Config(
            "https://fbot.example.org", OWNER, "http://127.0.0.1:9", "vishnefske", CLIENT, SECRET, KEY,
            "http://127.0.0.1:9",
        )  # fmt: skip
        pending = proxy.sign(
            KEY.encode(), {"state": "s", "nonce": "n", "verifier": "v", "exp": time.time() + 99}
        )
        server = proxy.make_server(cfg, "127.0.0.1", 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            status, _, _ = self.get(
                "/auth/callback?code=c&state=s",
                cookies=f"{proxy.LOGIN_COOKIE}={pending}",
                port=server.server_port,
            )
            self.assertEqual(status, 502)
        finally:
            server.shutdown()
            server.server_close()

    # -- sessions
    def test_no_session_no_stream(self):
        for path in ("/stream.m3u8", "/seg12.ts"):
            status, _, _ = self.get(path)
            self.assertEqual(status, 401, path)
        self.assertEqual(FakeBackend.hits, [])  # the backend was never contacted

    def test_expired_tampered_wrong_key_and_wrong_user_sessions_are_refused(self):
        key = KEY.encode()
        good = proxy.sign(key, {"email": OWNER, "exp": time.time() + 60})
        self.assertEqual(self.get("/stream.m3u8", cookies=f"{proxy.SESSION_COOKIE}={good}")[0], 200)
        FakeBackend.hits.clear()
        bad = {
            "expired": proxy.sign(key, {"email": OWNER, "exp": time.time() - 1}),
            "other key": proxy.sign(b"another key entirely", {"email": OWNER, "exp": time.time() + 60}),
            "other user": proxy.sign(key, {"email": "x@else.example", "exp": time.time() + 60}),
            "no exp": proxy.sign(key, {"email": OWNER}),
            "tampered": good[:-3] + ("AAA" if not good.endswith("AAA") else "BBB"),
            "swapped body": proxy.sign(key, {"email": OWNER, "exp": 1})[:20] + "." + good.split(".")[1],
            "garbage": "not-a-cookie",
            "empty": "",
        }
        for name, value in bad.items():
            status, _, _ = self.get("/stream.m3u8", cookies=f"{proxy.SESSION_COOKIE}={value}")
            self.assertEqual(status, 401, name)
        self.assertEqual(FakeBackend.hits, [])

    def test_a_login_cookie_is_not_a_session(self):
        _, _, cookies = self.start_login()
        status, _, _ = self.get(
            "/stream.m3u8", cookies=f"{proxy.SESSION_COOKIE}={cookies[proxy.LOGIN_COOKIE]}"
        )
        self.assertEqual(status, 401)

    def test_logout_clears_the_session_cookie(self):
        status, res, _ = self.get("/auth/logout")
        self.assertEqual(status, 200)
        self.assertIn("Max-Age=0", res.getheader("Set-Cookie"))

    # -- forwarding
    def test_forwarded_paths(self):
        cookie = self.session()
        status, res, body = self.get("/stream.m3u8", cookies=cookie)
        self.assertEqual((status, body), (200, b"#EXTM3U\n"))
        self.assertEqual(res.getheader("Content-Type"), "application/vnd.apple.mpegurl")
        self.assertEqual(res.getheader("Cache-Control"), "no-store")
        self.assertIsNone(res.getheader("Set-Cookie"))  # the backend's headers are not all passed on
        self.assertEqual(self.get("/", cookies=cookie)[2], b"<video>")
        self.assertEqual(FakeBackend.hits, ["/stream.m3u8", "/"])

    def test_other_paths_are_404_and_never_reach_the_backend(self):
        cookie = self.session()
        for path in (
            "/admin", "/seg.ts/../x", "/../etc/passwd", "/a/b.ts", "/seg.ts.bak", "/x.m3u8",
            "/stream.m3u8/", "/index.html", "//evil.example/x.ts", "/seg%201.ts", "/.ts",
        ):  # fmt: skip
            self.assertEqual(self.get(path, cookies=cookie)[0], 404, path)
        self.assertEqual(FakeBackend.hits, [])

    def test_query_strings_are_not_forwarded(self):
        cookie = self.session()
        self.assertEqual(self.get("/stream.m3u8?x=1", cookies=cookie)[0], 200)
        self.assertEqual(FakeBackend.hits, ["/stream.m3u8"])

    def test_backend_404_is_passed_on(self):
        self.assertEqual(self.get("/missing.ts", cookies=self.session())[0], 404)

    def test_only_get_and_head(self):
        cookie = self.session()
        for method in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS"):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            conn.request(
                method, "/stream.m3u8", body=b"x" if method != "OPTIONS" else None, headers={"Cookie": cookie}
            )
            res = conn.getresponse()
            res.read()
            self.assertEqual(res.status, 405, method)
            self.assertEqual(res.getheader("Allow"), "GET, HEAD")
            conn.close()
        self.assertEqual(FakeBackend.hits, [])

    def test_head_is_forwarded_without_a_body(self):
        status, res, body = self.get("/stream.m3u8", cookies=self.session(), method="HEAD")
        self.assertEqual((status, body), (200, b""))
        self.assertEqual(res.getheader("Content-Type"), "application/vnd.apple.mpegurl")

    def test_a_multi_chunk_segment_is_passed_through_whole(self):
        status, res, body = self.get("/seg12.ts", cookies=self.session())
        self.assertEqual(status, 200)
        self.assertEqual(res.getheader("Content-Type"), "video/mp2t")
        self.assertEqual(body, b"".join(SEGMENT_CHUNKS))
        self.assertEqual(
            hashlib.sha256(body).hexdigest(), hashlib.sha256(b"".join(SEGMENT_CHUNKS)).hexdigest()
        )

    def test_the_body_is_streamed_not_buffered(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", "/seg12.ts", headers={"Cookie": self.session()})
        res = conn.getresponse()
        first = res.read(1000)  # arrives while the backend is still writing
        self.assertEqual(len(first), 1000)
        self.assertEqual(len(first + res.read()), sum(map(len, SEGMENT_CHUNKS)))
        conn.close()

    def test_dead_backend_is_a_502(self):
        cfg = proxy.Config(
            "https://fbot.example.org", OWNER, "http://127.0.0.1:9", "vishnefske", CLIENT, SECRET, KEY,
            "http://127.0.0.1:9", upstream_timeout=1,
        )  # fmt: skip
        server = proxy.make_server(cfg, "127.0.0.1", 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            session = proxy.sign(KEY.encode(), {"email": OWNER, "exp": time.time() + 60})
            status, _, body = self.get(
                "/stream.m3u8", cookies=f"{proxy.SESSION_COOKIE}={session}", port=server.server_port
            )
            self.assertEqual(status, 502)
            self.assertIn(b"not reachable", body)
        finally:
            server.shutdown()
            server.server_close()

    def test_healthz_needs_no_login_and_touches_nothing(self):
        status, _, body = self.get("/healthz")
        self.assertEqual((status, body), (200, b"ok\n"))
        self.assertEqual(FakeBackend.hits, [])


class ConfigCase(unittest.TestCase):
    ENV = {
        "PUBLIC_URL": "https://fbot.example.org/",
        "OWNER_EMAIL": OWNER,
        "KEYCLOAK_URL": "https://auth.example.org/",
        "OIDC_CLIENT_SECRET": SECRET,
        "SESSION_SECRET": KEY,
        "BACKEND_URL": "http://fbot-source:8097",
    }

    def test_from_env(self):
        cfg = proxy.Config.from_env(self.ENV)
        self.assertEqual(cfg.issuer, "https://auth.example.org/realms/vishnefske")
        self.assertEqual(cfg.redirect_uri, "https://fbot.example.org/auth/callback")
        self.assertEqual(cfg.backend, ("fbot-source", 8097))
        self.assertEqual(cfg.client_id, "fbot-stream")

    def test_a_generic_issuer_wins_and_has_dex_endpoints(self):
        env = {**self.ENV, "OIDC_ISSUER": "https://auth.example.org/"}
        del env["KEYCLOAK_URL"]
        cfg = proxy.Config.from_env(env)
        self.assertEqual(cfg.issuer, "https://auth.example.org")
        self.assertEqual(cfg.endpoint_base, "https://auth.example.org")
        kc = proxy.Config.from_env(self.ENV)
        self.assertEqual(kc.endpoint_base, kc.issuer + "/protocol/openid-connect")

    def test_it_refuses_to_run_open_or_unkeyed(self):
        for change in ({"OWNER_EMAIL": ""}, {"SESSION_SECRET": ""}, {"SESSION_SECRET": "short"}):
            with self.assertRaises(ValueError):
                proxy.Config.from_env({**self.ENV, **change})
        with self.assertRaises(ValueError):
            proxy.Config.from_env({**self.ENV, "BACKEND_URL": "https://fbot-source"})
        missing_secret = {k: v for k, v in self.ENV.items() if k != "OIDC_CLIENT_SECRET"}
        with self.assertRaises(KeyError):
            proxy.Config.from_env(missing_secret)

    def test_cookie_parsing_and_signing_edge_cases(self):
        self.assertEqual(proxy.parse_cookies("a=1; b=2=3; junk"), {"a": "1", "b": "2=3"})
        self.assertEqual(proxy.parse_cookies(None), {})
        key = b"k" * 16
        self.assertEqual(proxy.unsign(key, proxy.sign(key, {"exp": 10, "a": 1}), now=5)["a"], 1)
        self.assertIsNone(proxy.unsign(key, proxy.sign(key, {"exp": 10}), now=10))
        self.assertIsNone(proxy.unsign(key, "a.b.c"))
        self.assertIsNone(proxy.unsign(key, proxy.sign(key, ["list"])))


if __name__ == "__main__":
    unittest.main()
