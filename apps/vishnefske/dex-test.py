#!/usr/bin/env python3
"""dex.yaml's Dex config, run for real: the pinned Dex binary serves it on
127.0.0.1 with the GitHub connector swapped for Dex's mockCallback connector
(the only change besides the issuer URL and the SQLite path), and the flows
the site depends on are driven over HTTP:

- it starts, and its discovery document offers no password grant;
- every static client's secretEnv is set by the Deployment, and the
  Deployment sets nothing else;
- every confidential client completes the code flow (PKCE) to its registered
  redirect URI and exchanges the code with its secret;
- `mwctl auth login` (the public client's device grant) completes, and with
  MW_AUTH_AUDIENCE=admin its access token carries aud admin, which the admin
  console's enrolment check requires (vishnefske.com/admin/app/server.js,
  enrollRefusal) -- checked through Dex's introspection, as admin does it;
- the fbot-stream proxy (fbot-stream/proxy.py, the real code) finds Dex by
  discovery, logs the owner in through it and refuses anyone else.

Needs python3 with PyYAML and the Dex binary: DEX_BIN, or `crane` on PATH to
extract it from the image dex.yaml pins. `just dex-test`; CI job `dex`.
"""

import base64
import hashlib
import json
import os
import pathlib
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

import yaml

HERE = pathlib.Path(__file__).resolve().parent
MANIFEST = HERE / "dex.yaml"
SITE_HOST = "example.test"
OWNER = "kilgore@kilgore.trout"  # what mockCallback signs in as

fails = 0


def ok(name):
    print(f"ok   {name}")


def bad(name):
    global fails
    fails += 1
    print(f"FAIL {name}")


def check(name, cond, detail=""):
    if cond:
        ok(name)
    else:
        bad(f"{name}{': ' + detail if detail else ''}")


def docs():
    return [d for d in yaml.safe_load_all(MANIFEST.read_text()) if d]


def find(kind, name):
    for d in docs():
        if d["kind"] == kind and d["metadata"]["name"] == name:
            return d
    raise SystemExit(f"{MANIFEST.name} has no {kind}/{name}")


def dex_binary(image, work):
    if os.environ.get("DEX_BIN"):
        return os.environ["DEX_BIN"]
    crane = shutil.which("crane")
    if not crane:
        raise SystemExit("set DEX_BIN or put crane on PATH")
    tar = work / "image.tar"
    with tar.open("wb") as f:
        subprocess.run(
            [crane, "export", "--platform", "linux/amd64", image, "-"],
            stdout=f,
            check=True,
        )
    with tarfile.open(tar) as t:
        member = t.getmember("usr/local/bin/dex")
        member.name = "dex"
        t.extract(member, work, filter="data")
    tar.unlink()
    return str(work / "dex")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def render(ports, work):
    """The ConfigMap's config.yaml as Flux hands it to Dex, then the test's
    substitutions: issuer, listen addresses, storage path, connector.
    `ports` maps the config's listen port to a free local one."""
    text = find("ConfigMap", "dex-config")["data"]["config.yaml"]
    text = text.replace("${SITE_HOST}", SITE_HOST).replace("$${", "${")
    cfg = yaml.safe_load(text)
    assert cfg["issuer"] == f"https://auth.{SITE_HOST}", cfg["issuer"]
    for section in ("web", "telemetry"):
        if section in cfg:
            cfg[section]["http"] = (
                f"127.0.0.1:{ports[int(cfg[section]['http'].rsplit(':', 1)[1])]}"
            )
    issuer = f"http://{cfg['web']['http']}"
    cfg["issuer"] = issuer
    cfg["storage"]["config"]["file"] = str(work / "dex.db")
    github = [c for c in cfg["connectors"] if c["type"] == "github"]
    check(
        "the only connector is GitHub",
        len(cfg["connectors"]) == 1 and len(github) == 1,
        str(cfg["connectors"]),
    )
    cfg["connectors"] = [{"type": "mockCallback", "id": "mock", "name": "Mock"}]
    return cfg, issuer


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def request(url, data=None, auth=None, opener=None):
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body)
    if auth:
        req.add_header(
            "Authorization", "Basic " + base64.b64encode(auth.encode()).decode()
        )
    try:
        with (opener or urllib.request.build_opener(NoRedirect)).open(
            req, timeout=10
        ) as r:
            return r.status, r.headers, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read().decode()


def follow(url, issuer, cookies):
    """Follow Dex's own redirects; stop at the first one that leaves it."""
    opener = urllib.request.build_opener(
        NoRedirect, urllib.request.HTTPCookieProcessor(cookies)
    )
    for _ in range(10):
        status, headers, body = request(url, opener=opener)
        if status not in (302, 303):
            return status, url, body
        url = urllib.parse.urljoin(url, headers["Location"])
        if not url.startswith(issuer):
            return status, url, body
    return 0, url, "too many redirects"


def claims(jwt):
    p = jwt.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)))


def code_flow(issuer, client, secret):
    import http.cookiejar

    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    redirect = client["redirectURIs"][0]
    q = urllib.parse.urlencode(
        {
            "client_id": client["id"],
            "redirect_uri": redirect,
            "response_type": "code",
            "scope": "openid email profile",
            "state": "st",
            "nonce": "n",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    _, landed, body = follow(f"{issuer}/auth?{q}", issuer, http.cookiejar.CookieJar())
    if not landed.startswith(redirect + "?"):
        return f"ended at {landed}: {body[:200]}"
    code = urllib.parse.parse_qs(urllib.parse.urlparse(landed).query).get("code", [""])[
        0
    ]
    status, _, body = request(
        f"{issuer}/token",
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect,
            "code_verifier": verifier,
        },
        auth=f"{client['id']}:{secret}",
    )
    if status != 200:
        return f"token endpoint answered {status}: {body[:200]}"
    idt = claims(json.loads(body)["id_token"])
    if (
        idt.get("aud") not in (client["id"], [client["id"]])
        or idt.get("email") != OWNER
        or idt.get("email_verified") is not True
    ):
        return f"id_token {idt}"
    return None


def device_grant(issuer, scope):
    import http.cookiejar

    status, _, body = request(
        f"{issuer}/device/code", {"client_id": "mwctl", "scope": scope}
    )
    if status != 200:
        return None, f"device/code answered {status}: {body[:200]}"
    dc = json.loads(body)
    cookies = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        NoRedirect, urllib.request.HTTPCookieProcessor(cookies)
    )
    status, headers, body = request(
        f"{issuer}/device/auth/verify_code",
        {"user_code": dc["user_code"]},
        opener=opener,
    )
    if status in (302, 303):
        status, landed, body = follow(
            urllib.parse.urljoin(issuer, headers["Location"]), issuer, cookies
        )
        if status != 200 or "/device/callback" not in landed:
            return None, f"the verification ended at {landed} ({status}): {body[:200]}"
    status, _, body = request(
        f"{issuer}/token",
        {
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": dc["device_code"],
            "client_id": "mwctl",
        },
    )
    if status != 200:
        return None, f"token endpoint answered {status}: {body[:200]}"
    return json.loads(body), None


def enroll_refusal(c, issuer):
    """server.js's flattenIntrospection + enrollRefusal, for the fields Dex sends."""
    ext = c.get("ext") or {}
    for k in ("email", "email_verified", "azp"):
        c.setdefault(k, ext.get(k))
    if c.get("active") is not True:
        return "not active"
    if c.get("iss") != issuer:
        return "another issuer"
    if c.get("azp") and c.get("client_id") and c["azp"] != c["client_id"]:
        return "two clients"
    if (c.get("azp") or c.get("client_id")) != "mwctl":
        return "not from mwctl"
    aud = c["aud"] if isinstance(c.get("aud"), list) else [c.get("aud")]
    if "admin" not in aud:
        return "not meant for admin"
    if c.get("email_verified") is not True or c.get("email") != OWNER:
        return "not the owner"
    return None


def fbot_stream_login(issuer, secret, owner):
    """fbot-stream/proxy.py, in this process, against this Dex: /auth/login,
    Dex's redirects, then the callback. Returns (status of the callback, its
    Set-Cookie names)."""
    import http.client
    import http.cookiejar
    import threading

    sys.path.insert(0, str(HERE / "fbot-stream"))
    sys.dont_write_bytecode = True  # no __pycache__ beside the ConfigMap's script
    import proxy

    proxy.Handler.log_message = lambda *a: None
    cfg = proxy.Config.from_env(
        {
            "PUBLIC_URL": f"https://fbot.{SITE_HOST}",
            "OWNER_EMAIL": owner,
            "OIDC_ISSUER": issuer,
            "OIDC_CLIENT_ID": "fbot-stream",
            "OIDC_CLIENT_SECRET": secret,
            "SESSION_SECRET": secrets.token_hex(16),
            "BACKEND_URL": "http://127.0.0.1:9",
        }
    )
    server = proxy.make_server(cfg, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def get(path, cookie=""):
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
        conn.request("GET", path, headers={"Cookie": cookie} if cookie else {})
        res = conn.getresponse()
        res.read()
        conn.close()
        return res

    try:
        res = get("/auth/login")
        if res.status != 302:
            return res.status, []
        login = res.getheader("Set-Cookie").split(";")[0]
        _, landed, body = follow(
            res.getheader("Location"), issuer, http.cookiejar.CookieJar()
        )
        callback = f"https://fbot.{SITE_HOST}/auth/callback?"
        if not landed.startswith(callback):
            return f"ended at {landed}: {body[:200]}", []
        res = get(landed.removeprefix(f"https://fbot.{SITE_HOST}"), login)
        names = [c.split("=", 1)[0] for c in res.msg.get_all("Set-Cookie") or []]
        return res.status, names
    finally:
        server.shutdown()
        server.server_close()


def main():
    work = pathlib.Path(tempfile.mkdtemp(prefix="dex-test-"))
    proc = None
    try:
        deploy = find("Deployment", "dex")
        container = deploy["spec"]["template"]["spec"]["containers"][0]
        image = container["image"]
        check(
            "the image is pinned by digest",
            re.search(r"@sha256:[0-9a-f]{64}$", image) is not None,
            image,
        )
        dex = dex_binary(image, work)

        named = {p["name"]: p["containerPort"] for p in container["ports"]}
        local = {n: free_port() for n in named.values()}
        cfg, issuer = render(local, work)
        clients = cfg["staticClients"]
        env_names = {
            e["name"]
            for e in container["env"]
            if "valueFrom" in e and "secretKeyRef" in e["valueFrom"]
        }
        wanted = {c["secretEnv"] for c in clients if "secretEnv" in c}
        check(
            "every client's secretEnv is set by the Deployment, and only those (plus GitHub's)",
            env_names == wanted | {"GITHUB_CLIENT_ID", "GITHUB_CLIENT_SECRET"},
            f"missing {wanted - env_names}, extra {env_names - wanted - {'GITHUB_CLIENT_ID', 'GITHUB_CLIENT_SECRET'}}",
        )
        check("no password database", cfg.get("enablePasswordDB") is False)

        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(work)}
        client_secrets = {}
        for c in clients:
            if "secretEnv" in c:
                client_secrets[c["id"]] = env[c["secretEnv"]] = secrets.token_hex(16)
        (work / "config.yaml").write_text(yaml.safe_dump(cfg))
        log = (work / "dex.log").open("w")
        proc = subprocess.Popen(
            [dex, "serve", str(work / "config.yaml")],
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        # The Deployment's own probes, path and port as the kubelet would use them.
        probes = {}
        for kind in ("readinessProbe", "livenessProbe"):
            get = container[kind]["httpGet"]
            port = named[get["port"]] if isinstance(get["port"], str) else get["port"]
            probes[kind] = f"http://127.0.0.1:{local[port]}{get['path']}"
        deadline = time.monotonic() + 30
        ready = False
        while time.monotonic() < deadline and proc.poll() is None:
            try:
                ready = request(probes["readinessProbe"])[0] == 200
            except OSError:
                ready = False
            if ready:
                break
            time.sleep(0.2)
        check(
            f"Dex starts and its readinessProbe ({probes['readinessProbe']}) answers 200",
            ready,
            (work / "dex.log").read_text()[-1500:],
        )
        if not ready:
            return
        warnings = [
            line
            for line in (work / "dex.log").read_text().splitlines()
            if re.search(r"level=(WARN|ERROR)", line)
        ]
        check(
            "Dex logs no warning or error for the config",
            not warnings,
            "\n".join(warnings),
        )
        status = request(probes["livenessProbe"])[0]
        check(
            f"its livenessProbe ({probes['livenessProbe']}) answers 200",
            status == 200,
            str(status),
        )

        status, _, body = request(f"{issuer}/.well-known/openid-configuration")
        disc = json.loads(body)
        check(
            "discovery names the issuer",
            disc.get("issuer") == issuer,
            str(disc.get("issuer")),
        )
        check(
            "no password grant is offered",
            "password" not in disc.get("grant_types_supported", []),
            str(disc.get("grant_types_supported")),
        )
        check(
            "introspection is at /token/introspect",
            disc.get("introspection_endpoint") == f"{issuer}/token/introspect",
        )
        check(
            "the device grant is at /device/code",
            disc.get("device_authorization_endpoint") == f"{issuer}/device/code",
        )

        for c in clients:
            if c.get("public"):
                continue
            err = code_flow(issuer, c, client_secrets[c["id"]])
            check(
                f"code flow with PKCE for {c['id']} ({c['redirectURIs'][0]})",
                err is None,
                err or "",
            )
            status, _, _ = request(
                f"{issuer}/token",
                {
                    "grant_type": "authorization_code",
                    "code": "x",
                    "redirect_uri": c["redirectURIs"][0],
                },
                auth=f"{c['id']}:wrong",
            )
            check(
                f"{c['id']}: a wrong client secret is refused",
                status in (400, 401),
                str(status),
            )

        status, cookies = fbot_stream_login(
            issuer, client_secrets["fbot-stream"], OWNER
        )
        check(
            "fbot-stream's proxy logs the owner in through Dex (discovery, PKCE)",
            status == 302 and "__Host-fbot_session" in cookies,
            f"{status} {cookies}",
        )
        status, cookies = fbot_stream_login(
            issuer, client_secrets["fbot-stream"], "someone@else.example"
        )
        check(
            "fbot-stream's proxy refuses a Dex login that is not the owner's",
            status == 403 and "__Host-fbot_session" not in cookies,
            f"{status} {cookies}",
        )

        tok, err = device_grant(
            issuer, "openid email offline_access audience:server:client_id:admin"
        )
        check(
            "mwctl auth login (device grant, MW_AUTH_AUDIENCE=admin) completes",
            tok is not None,
            err or "",
        )
        if tok:
            at = claims(tok["access_token"])
            check(
                "its access token is for admin and mwctl",
                sorted(at.get("aud") or []) == ["admin", "mwctl"],
                str(at.get("aud")),
            )
            check(
                "it has a refresh token (offline_access)",
                bool(tok.get("refresh_token")),
            )
            status, _, body = request(
                f"{issuer}/token/introspect",
                {"token": tok["access_token"], "token_type_hint": "access_token"},
                auth=f"admin:{client_secrets['admin']}",
            )
            check("admin can introspect it", status == 200, f"{status} {body[:200]}")
            if status == 200:
                why = enroll_refusal(json.loads(body), issuer)
                check(
                    "admin's enrolment check accepts it", why is None, f"{why}: {body}"
                )

        tok, err = device_grant(issuer, "openid email")
        check(
            "mwctl auth login without an audience completes", tok is not None, err or ""
        )
        if tok:
            status, _, body = request(
                f"{issuer}/token/introspect",
                {"token": tok["access_token"]},
                auth=f"admin:{client_secrets['admin']}",
            )
            why = (
                enroll_refusal(json.loads(body), issuer)
                if status == 200
                else f"HTTP {status}"
            )
            check(
                "admin refuses to enrol with a token not meant for it",
                why == "not meant for admin",
                str(why),
            )
    finally:
        if proc:
            proc.terminate()
            proc.wait(10)
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
    print("all passed" if not fails else f"{fails} failed")
    sys.exit(1 if fails else 0)
