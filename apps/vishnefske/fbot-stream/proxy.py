"""fbot-stream: an owner-only, OIDC-gated (Dex) reverse proxy for one live HLS stream.

The factorio-bot host serves its screen as HLS over plain HTTP on the LAN
(live/stream.py in jvishnefske/factorio-bot). That server has no login, so
nothing but this proxy is allowed to reach it from the internet. The proxy:

- logs the owner in through the OIDC provider at OIDC_ISSUER (Dex on this
  site: authorization-code flow with PKCE S256, state and nonce; confidential
  client `fbot-stream`), the same way pomodoro and admin do, and lets in only
  the owner (the ID token's verified e-mail must be OWNER_EMAIL). The
  provider's endpoints come from its discovery document
  (<issuer>/.well-known/openid-configuration), fetched at the first login;
- keeps the login in an HMAC-signed, HttpOnly, Secure, SameSite=Lax cookie
  (keyed on SESSION_SECRET), with an expiry inside the signed payload;
- forwards, for a valid session only, GET/HEAD of exactly `/`, `/stream.m3u8`
  and `/<name>.ts` to BACKEND_URL, streaming the answer through. Nothing else
  is ever forwarded, and nothing from the browser except a Range header.

The ID token's signature is not re-verified: it comes straight from the
provider's token endpoint over TLS in answer to our client secret, which OpenID Connect
Core 3.1.3.7 accepts in place of a signature check. iss, aud, exp and nonce
are checked.

Standard library only (the pod runs a stock python image); see test_proxy.py.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import sys
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SESSION_COOKIE = "__Host-fbot_session"
LOGIN_COOKIE = "__Host-fbot_login"
LOGIN_TTL = 600  # seconds the browser has to get through the login provider
SEGMENT = re.compile(r"/[A-Za-z0-9_-]{1,64}\.ts")
FORWARD_PATHS = ("/", "/stream.m3u8")
# Response headers the browser's player needs; everything else is dropped.
PASS_HEADERS = (
    "Content-Type",
    "Content-Length",
    "Content-Range",
    "Accept-Ranges",
    "Cache-Control",
    "ETag",
    "Last-Modified",
)


class Config:
    def __init__(
        self,
        public_url: str,
        owner_email: str,
        oidc_issuer: str,
        client_id: str,
        client_secret: str,
        session_secret: str,
        backend_url: str,
        session_ttl: int = 24 * 3600,
        upstream_timeout: float = 10.0,
    ):
        if not owner_email:
            raise ValueError("OWNER_EMAIL is empty: refusing to run with nobody allowed in")
        if len(session_secret) < 16:
            raise ValueError("SESSION_SECRET is missing or too short")
        self.public_url = public_url.rstrip("/")
        self.owner_email = owner_email.strip().lower()
        issuer = urllib.parse.urlsplit(oidc_issuer)
        if issuer.scheme not in ("https", "http") or not issuer.hostname:
            raise ValueError(f"OIDC_ISSUER must be an http(s) URL, got {oidc_issuer!r}")
        self.issuer = oidc_issuer.rstrip("/")
        self.issuer_origin = f"{issuer.scheme}://{issuer.netloc}"
        self.endpoints: dict | None = None  # filled by discover() at the first login
        self.client_id = client_id
        self.client_secret = client_secret
        self.key = session_secret.encode()
        backend = urllib.parse.urlsplit(backend_url)
        if backend.scheme != "http" or not backend.hostname:
            raise ValueError(f"BACKEND_URL must be http://host[:port], got {backend_url!r}")
        self.backend = (backend.hostname, backend.port or 80)
        self.session_ttl = session_ttl
        self.upstream_timeout = upstream_timeout

    @property
    def redirect_uri(self) -> str:
        return f"{self.public_url}/auth/callback"

    @classmethod
    def from_env(cls, env=os.environ) -> Config:
        return cls(
            public_url=env["PUBLIC_URL"],
            owner_email=env.get("OWNER_EMAIL", ""),
            oidc_issuer=env["OIDC_ISSUER"],
            client_id=env.get("OIDC_CLIENT_ID", "fbot-stream"),
            client_secret=env["OIDC_CLIENT_SECRET"],
            session_secret=env.get("SESSION_SECRET", ""),
            backend_url=env["BACKEND_URL"],
            session_ttl=int(env.get("SESSION_TTL", 24 * 3600)),
            upstream_timeout=float(env.get("UPSTREAM_TIMEOUT", 10)),
        )


# -- signed cookies --------------------------------------------------------------


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign(key: bytes, payload: dict) -> str:
    body = b64(json.dumps(payload, separators=(",", ":")).encode())
    return f"{body}.{b64(hmac.new(key, body.encode(), hashlib.sha256).digest())}"


def unsign(key: bytes, value: str, now: float | None = None) -> dict | None:
    """The payload of a cookie we signed and that has not expired, else None."""
    try:
        body, mac = value.split(".")
        good = hmac.new(key, body.encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(good, unb64(mac)):
            return None
        payload = json.loads(unb64(body))
        if not isinstance(payload, dict) or payload["exp"] <= (now or time.time()):
            return None
        return payload
    except (ValueError, KeyError, TypeError):
        return None


def parse_cookies(header: str | None) -> dict[str, str]:
    out = {}
    for part in (header or "").split(";"):
        name, sep, value = part.strip().partition("=")
        if sep:
            out[name] = value
    return out


def cookie(name: str, value: str, max_age: int) -> str:
    return f"{name}={value}; Path=/; Max-Age={max_age}; Secure; HttpOnly; SameSite=Lax"


# -- OIDC ---------------------------------------------------------------------------


def pkce_challenge(verifier: str) -> str:
    return b64(hashlib.sha256(verifier.encode()).digest())


def id_token_claims(token: str) -> dict:
    return json.loads(unb64(token.split(".")[1]))


def endpoint(cfg: Config, name: str, value) -> str:
    """One endpoint of the discovery document, rebuilt from the issuer's origin
    and its own percent-quoted path (raises ValueError when it is not on that
    origin, or has a query or a fragment)."""
    if not isinstance(value, str):
        raise ValueError(f"{name} is not a URL")
    url = urllib.parse.urlsplit(value)
    if f"{url.scheme}://{url.netloc}" != cfg.issuer_origin or not url.path.startswith("/"):
        raise ValueError(f"{name} is not on the issuer's origin")
    if url.query or url.fragment:
        raise ValueError(f"{name} has a query or a fragment")
    return cfg.issuer_origin + urllib.parse.quote(url.path, safe="/")


def discover(cfg: Config) -> dict:
    """The provider's authorization and token endpoints, from its discovery document.

    Fetched once and kept. Raises (OSError, ValueError, KeyError) when the
    document cannot be had or does not describe cfg.issuer: its `issuer` must be
    ours exactly (OpenID Connect Discovery 4.3), and both endpoints must be on
    the issuer's own origin, so a wrong document cannot send the browser, or
    the client secret, anywhere else. Each endpoint is rebuilt (endpoint()), so
    nothing else from the document reaches a header or a URL.
    """
    if cfg.endpoints is None:
        url = f"{cfg.issuer}/.well-known/openid-configuration"
        with urllib.request.urlopen(url, timeout=10) as res:
            doc = json.load(res)
        if not isinstance(doc, dict) or doc.get("issuer") != cfg.issuer:
            raise ValueError("the discovery document is for another issuer")
        names = ("authorization_endpoint", "token_endpoint")
        cfg.endpoints = {name: endpoint(cfg, name, doc[name]) for name in names}
    return cfg.endpoints


def check_id_token(cfg: Config, claims: dict, nonce: str, now: float | None = None) -> str | None:
    """Why this ID token must not log anyone in, or None when it is the owner's."""
    aud = claims.get("aud")
    if claims.get("iss") != cfg.issuer:
        return "wrong issuer"
    if cfg.client_id not in (aud if isinstance(aud, list) else [aud]):
        return "wrong audience"
    if not isinstance(claims.get("exp"), int | float) or claims["exp"] <= (now or time.time()):
        return "expired"
    if not hmac.compare_digest(str(claims.get("nonce", "")), nonce):
        return "wrong nonce"
    # Dex always sends the claim with the email scope (its GitHub connector
    # uses the account's primary e-mail, which GitHub has verified, and sets it
    # true); absent or anything but true is a refusal, so an owner-only gate
    # never rests on an unchecked address.
    if claims.get("email_verified") is not True:
        return "e-mail not verified"
    if str(claims.get("email", "")).strip().lower() != cfg.owner_email:
        return "not the owner"
    return None


def exchange_code(cfg: Config, code: str, verifier: str) -> dict:
    """The token endpoint's answer to the authorization code (raises on failure)."""
    form = urllib.parse.urlencode(
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": cfg.redirect_uri,
            "client_id": cfg.client_id,
            "client_secret": cfg.client_secret,
            "code_verifier": verifier,
        }
    ).encode()
    req = urllib.request.Request(discover(cfg)["token_endpoint"], data=form)
    with urllib.request.urlopen(req, timeout=10) as res:
        return json.load(res)


# -- the server ------------------------------------------------------------------------


class Handler(BaseHTTPRequestHandler):
    server_version = "fbot-stream"
    sys_version = ""
    cfg: Config  # set on the subclass by make_server

    # -- plumbing
    def log_message(self, fmt, *args):  # no query strings (they hold codes) in the log
        sys.stderr.write(f"{self.address_string()} {self.command} {self.path.split('?')[0]} -> {args[1:2]}\n")

    def reply(self, status: int, body: str = "", headers: dict | None = None, ctype="text/plain"):
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", f"{ctype}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def redirect(self, location: str, cookies: list[str] = ()):
        self.send_response(302)
        self.send_header("Location", location)
        for c in cookies:
            self.send_header("Set-Cookie", c)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def session(self) -> dict | None:
        value = parse_cookies(self.headers.get("Cookie")).get(SESSION_COOKIE)
        sess = unsign(self.cfg.key, value) if value else None
        if sess and str(sess.get("email", "")).lower() == self.cfg.owner_email:
            return sess
        return None

    # -- routing
    def handle_any(self):
        # Not urlsplit: it reads "//host/x.ts" as a host and a path.
        path, _, query = self.path.partition("?")
        if self.command not in ("GET", "HEAD"):
            return self.reply(405, "method not allowed\n", {"Allow": "GET, HEAD"})
        if path == "/healthz":
            return self.reply(200, "ok\n")
        if path == "/auth/login":
            return self.login()
        if path == "/auth/callback":
            return self.callback(urllib.parse.parse_qs(query))
        if path == "/auth/logout":
            return self.reply(200, "logged out\n", {"Set-Cookie": cookie(SESSION_COOKIE, "", 0)})
        if path in FORWARD_PATHS or SEGMENT.fullmatch(path):
            if not self.session():
                if path == "/":
                    return self.redirect("/auth/login")
                return self.reply(401, "login required\n")
            return self.forward(path)
        return self.reply(404, "not found\n")

    do_GET = do_HEAD = do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = handle_any

    # -- login
    def login(self):
        cfg = self.cfg
        try:
            auth_url = discover(cfg)["authorization_endpoint"]
        except (OSError, ValueError, KeyError) as exc:
            sys.stderr.write(f"discovery failed: {exc!r}\n")
            self.reply(502, "login is unavailable: the login provider did not answer\n")
            return
        state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
        pending = sign(
            cfg.key,
            {"state": state, "nonce": nonce, "verifier": verifier, "exp": time.time() + LOGIN_TTL},
        )
        query = urllib.parse.urlencode(
            {
                "client_id": cfg.client_id,
                "response_type": "code",
                "scope": "openid email profile",
                "redirect_uri": cfg.redirect_uri,
                "state": state,
                "nonce": nonce,
                "code_challenge": pkce_challenge(verifier),
                "code_challenge_method": "S256",
            }
        )
        self.redirect(
            f"{auth_url}?{query}",
            [cookie(LOGIN_COOKIE, pending, LOGIN_TTL)],
        )

    def callback(self, query: dict):
        cfg = self.cfg
        done = cookie(LOGIN_COOKIE, "", 0)
        value = parse_cookies(self.headers.get("Cookie")).get(LOGIN_COOKIE)
        pending = unsign(cfg.key, value) if value else None
        state = (query.get("state") or [""])[0]
        code = (query.get("code") or [""])[0]
        if not pending or not code or not hmac.compare_digest(pending["state"], state):
            self.reply(400, "login failed: start again at /\n", {"Set-Cookie": done})
            return
        try:
            tokens = exchange_code(cfg, code, pending["verifier"])
            claims = id_token_claims(tokens["id_token"])
        except (OSError, ValueError, KeyError, IndexError) as exc:
            sys.stderr.write(f"token exchange failed: {exc!r}\n")
            self.reply(502, "login failed: the login provider did not answer\n", {"Set-Cookie": done})
            return
        why = check_id_token(cfg, claims, pending["nonce"])
        if why:
            sys.stderr.write(f"login refused: {why}\n")
            status = 403 if why in ("not the owner", "e-mail not verified") else 400
            self.reply(status, f"login refused: {why}\n", {"Set-Cookie": done})
            return
        session = sign(
            cfg.key,
            {"email": cfg.owner_email, "exp": time.time() + cfg.session_ttl},
        )
        self.redirect("/", [cookie(SESSION_COOKIE, session, cfg.session_ttl), done])

    # -- the backend
    def forward(self, path: str):
        cfg = self.cfg
        headers = {"Accept-Encoding": "identity", "Connection": "close"}
        if self.headers.get("Range"):
            headers["Range"] = self.headers["Range"]
        conn = http.client.HTTPConnection(*cfg.backend, timeout=cfg.upstream_timeout)
        try:
            conn.request(self.command, path, headers=headers)
            up = conn.getresponse()
        except (OSError, http.client.HTTPException) as exc:
            conn.close()
            sys.stderr.write(f"backend unreachable: {exc!r}\n")
            self.reply(502, "the stream source is not reachable\n")
            return
        try:
            self.send_response(up.status)
            for name in PASS_HEADERS:
                if up.getheader(name):
                    self.send_header(name, up.getheader(name))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Connection", "close")
            self.close_connection = True
            self.end_headers()
            if self.command == "HEAD":
                return
            while chunk := up.read(64 * 1024):
                self.wfile.write(chunk)
        except (OSError, http.client.HTTPException) as exc:
            sys.stderr.write(f"stream interrupted: {exc!r}\n")  # headers are out: just stop
        finally:
            conn.close()


def make_server(cfg: Config, host: str = "0.0.0.0", port: int = 8080) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"cfg": cfg})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server


def main() -> int:
    cfg = Config.from_env()
    server = make_server(cfg, port=int(os.environ.get("PORT", 8080)))
    sys.stderr.write(f"fbot-stream on :{server.server_port} -> {cfg.backend}\n")
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
