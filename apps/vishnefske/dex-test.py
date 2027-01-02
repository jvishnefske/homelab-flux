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
  discovery, logs the owner in through it and refuses anyone else;
- pomodoro, run from the image pomodoro.yaml pins with the Deployment's env,
  logs the owner in through Dex and refuses anyone else;
- Gerrit, run from the image gerrit.yaml pins with the Deployment's env, logs
  in through Dex: its oauth plugin asks for <DEX_URL>/dex/auth and
  /dex/token, which Dex does not serve, so the login goes through a stand-in
  for the Traefik route in gerrit.yaml (IngressRoute gerrit-dex, Middleware
  gerrit-dex-prefix) built from those two objects.

Needs python3 with PyYAML and the Dex binary: DEX_BIN, or `crane` on PATH to
extract it from the image dex.yaml pins. The two app images run under docker
when its daemon answers (CI), otherwise from a `crane export` of the image
in a user namespace (`unshare -Urm` + chroot; needs crane and a free port
8080 for Gerrit, which listens nowhere else). `just dex-test`; CI job `dex`.
"""

import base64
import hashlib
import json
import os
import pathlib
import re
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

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


def docs(manifest=MANIFEST):
    return [d for d in yaml.safe_load_all(manifest.read_text()) if d]


def find(kind, name, manifest=MANIFEST):
    for d in docs(manifest):
        if d["kind"] == kind and d["metadata"]["name"] == name:
            return d
    raise SystemExit(f"{manifest.name} has no {kind}/{name}")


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


# ---------------------------------------------------------------------------
# The app images (pomodoro, gerrit), run as their Deployments run them
# ---------------------------------------------------------------------------


def app_container(manifest, name):
    """The Deployment's one container, and its image (which must be pinned)."""
    container = find("Deployment", name, HERE / manifest)["spec"]["template"]["spec"][
        "containers"
    ][0]
    image = container["image"]
    check(
        f"{name}'s image is a registry image pinned by digest, pulled if absent",
        re.fullmatch(
            r"ghcr\.io/[a-z0-9./-]+:[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}", image
        )
        is not None
        and container.get("imagePullPolicy") == "IfNotPresent",
        f"{image} {container.get('imagePullPolicy')}",
    )
    return container, image


def app_env(container, values, secret_values):
    """The container's env with ${SITE_HOST}-style values replaced by the
    test's (`values`, keyed by the manifest's literal value) and Secret
    references by `secret_values` (keyed by (secret name, key)). A value or
    reference this test does not know is an error: the manifest changed."""
    env = {}
    for e in container["env"]:
        if "valueFrom" in e:
            ref = e["valueFrom"]["secretKeyRef"]
            env[e["name"]] = secret_values[(ref["name"], ref["key"])]
        else:
            env[e["name"]] = values.get(e["value"], e["value"])
            if "${" in env[e["name"]]:
                raise SystemExit(f"{e['name']}={e['value']}: no test value for it")
    return env


def docker_usable():
    docker = shutil.which("docker")
    if not docker:
        return None
    try:
        up = subprocess.run([docker, "info"], capture_output=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return docker if up.returncode == 0 else None


def image_rootfs(image, work, name):
    """`crane export` of the image, unpacked, and the image's config."""
    crane = shutil.which("crane")
    if not crane:
        raise SystemExit(f"{name}: no docker daemon, so crane must be on PATH")
    config = json.loads(
        subprocess.run(
            [crane, "config", "--platform", "linux/amd64", image],
            capture_output=True,
            check=True,
        ).stdout
    )["config"]
    root = work / f"rootfs-{name}"
    root.mkdir()
    export = subprocess.Popen(
        [crane, "export", "--platform", "linux/amd64", image, "-"],
        stdout=subprocess.PIPE,
    )
    # tar, not tarfile: the images are Nix closures, full of absolute symlinks.
    untar = subprocess.run(["tar", "-x", "-C", str(root)], stdin=export.stdout)
    if export.wait() != 0 or untar.returncode != 0:
        raise SystemExit(f"{name}: could not export {image}")
    return root, config


def start_image(image, name, env, writable, work, log):
    """Start the image as the pod would: its entrypoint, the given env, a
    read-only root with tmpfs on the `writable` paths (the PVC and emptyDir
    mounts), the host's network. Returns a function that stops it."""
    docker = docker_usable()
    if docker:
        cname = f"dex-test-{name}-{os.getpid()}"
        argv = [docker, "run", "--rm", "--name", cname, "--network", "host"]
        argv += ["--read-only", "--user", "1000:1000"]
        for path in writable:
            argv += ["--tmpfs", f"{path}:exec,uid=1000,gid=1000"]
        for k in env:
            argv += ["-e", k]  # value from this process's environment, not argv
        proc = subprocess.Popen(
            argv + [image],
            env={**os.environ, **env},
            stdout=log,
            stderr=subprocess.STDOUT,
        )

        def stop():
            subprocess.run([docker, "kill", cname], capture_output=True)
            proc.wait(30)

        return proc, stop

    root, config = image_rootfs(image, work, name)
    image_env = dict(e.split("=", 1) for e in config.get("Env") or [])
    command = (config.get("Entrypoint") or []) + (config.get("Cmd") or [])
    mounts = "".join(
        f"mkdir -p {shlex.quote(str(root) + p)} && mount -t tmpfs tmpfs {shlex.quote(str(root) + p)} && "
        for p in writable
    )
    # The mounts need the host's tools, the image's command the image's PATH.
    run_env = {**image_env, **env}
    image_path = run_env.get("PATH", "/bin")
    run_env["PATH"] = os.environ.get("PATH", "/usr/bin:/bin")
    script = (
        f"mkdir -p {shlex.quote(str(root))}/proc {shlex.quote(str(root))}/dev && "
        f"mount --rbind /proc {shlex.quote(str(root))}/proc && "
        f"mount --rbind /dev {shlex.quote(str(root))}/dev && "
        f"{mounts}chroot=$(command -v chroot) && "
        f'PATH={shlex.quote(image_path)} exec "$chroot" {shlex.quote(str(root))} {shlex.join(command)}'
    )
    proc = subprocess.Popen(
        [shutil.which("unshare") or "unshare", "-Urm", "sh", "-c", script],
        env=run_env,
        stdout=log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )

    def stop():
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass  # the process group has already exited: nothing left to stop
        try:
            proc.wait(30)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(10)

    return proc, stop


def wait_http(url, proc, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline and proc.poll() is None:
        try:
            if request(url)[0] == 200:
                return True
        except OSError:
            pass  # not listening yet: poll again until the deadline
        time.sleep(0.5)
    return False


def get_with_cookies(url, cookies, host=None):
    """One GET, no redirects followed; `cookies` (a dict) is sent and updated
    by hand, because the apps set Secure cookies and the test speaks http."""
    req = urllib.request.Request(url)
    if cookies:
        req.add_header("Cookie", "; ".join(f"{k}={v}" for k, v in cookies.items()))
    if host:
        req.add_header("Host", host)
        req.add_header("X-Forwarded-Proto", "https")
    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=60) as r:
            status, headers, body = r.status, r.headers, r.read().decode()
    except urllib.error.HTTPError as e:
        status, headers, body = e.code, e.headers, e.read().decode()
    for c in headers.get_all("Set-Cookie") or []:
        k, _, v = c.split(";")[0].partition("=")
        if v and "max-age=0" not in c.lower():
            cookies[k.strip()] = v
        else:
            cookies.pop(k.strip(), None)
    return status, headers, body


def pomodoro_login(base, issuer, public):
    """/login on the running pomodoro, Dex's redirects, then the callback.
    Returns (status of the callback, cookies the browser would then hold)."""
    import http.cookiejar

    cookies = {}
    status, headers, _ = get_with_cookies(f"{base}/login", cookies)
    if status != 302 or not headers["Location"].startswith(f"{issuer}/auth?"):
        return f"/login answered {status} to {headers.get('Location')}", cookies
    _, landed, body = follow(headers["Location"], issuer, http.cookiejar.CookieJar())
    if not landed.startswith(f"{public}/auth/callback?"):
        return f"ended at {landed}: {body[:200]}", cookies
    status, _, _ = get_with_cookies(base + landed.removeprefix(public), cookies)
    return status, cookies


def pomodoro_checks(issuer, secret, work):
    container, image = app_container("pomodoro.yaml", "pomodoro")
    public = f"https://timer.{SITE_HOST}"
    for owner, expect in ((OWNER, 302), ("someone@else.example", 403)):
        port = free_port()
        env = app_env(
            container,
            {
                "https://timer.${SITE_HOST}": public,
                "${POMODORO_OWNER_EMAIL}": owner,
                "https://auth.${SITE_HOST}": issuer,
            },
            {
                ("pomodoro", "SESSION_SECRET"): secrets.token_hex(16),
                ("dex-clients", "pomodoro"): secret,
            },
        )
        env["PORT"] = str(port)  # the image's default is 8080, Gerrit's too
        logfile = work / f"pomodoro-{expect}.log"
        proc, stop = start_image(
            image, f"pomodoro-{expect}", env, ["/data", "/tmp"], work, logfile.open("w")
        )
        try:
            base = f"http://127.0.0.1:{port}"
            if not wait_http(f"{base}/healthz", proc, 120):
                bad(f"pomodoro's image starts: {logfile.read_text()[-1500:]}")
                return
            status, cookies = pomodoro_login(base, issuer, public)
            if expect == 302:
                check(
                    "pomodoro (the pinned image) logs the owner in through Dex",
                    status == 302 and "pomodoro_session" in cookies,
                    f"{status} {sorted(cookies)} {logfile.read_text()[-500:]}",
                )
                status, _, _ = get_with_cookies(f"{base}/app", cookies)
                check("the session opens the owner's page", status == 200, str(status))
            else:
                check(
                    "pomodoro refuses a Dex login that is not the owner's",
                    status == 403 and "pomodoro_session" not in cookies,
                    f"{status} {sorted(cookies)}",
                )
        finally:
            stop()


def gerrit_route():
    """What gerrit.yaml's Traefik route does, read from its two objects:
    (the paths IngressRoute gerrit-dex matches, the prefix its Middleware
    strips, the Service it forwards to)."""
    manifest = HERE / "gerrit.yaml"
    route = find("IngressRoute", "gerrit-dex", manifest)["spec"]
    strip = find("Middleware", "gerrit-dex-prefix", manifest)["spec"]["stripPrefix"]
    (rule,) = route["routes"]
    check(
        "gerrit-dex routes auth.<site> through the gerrit-dex-prefix middleware to Dex",
        rule["match"].startswith("Host(`auth.${SITE_HOST}`) && ")
        and rule["middlewares"] == [{"name": "gerrit-dex-prefix"}]
        and rule["services"] == [{"name": "dex", "port": 80}]
        and route["tls"] == {"secretName": "dex-tls"},
        str(route),
    )
    (prefix,) = strip["prefixes"]
    return set(re.findall(r"Path\(`([^`]+)`\)", rule["match"])), prefix


# An origin-form request target: an absolute path (never "//", which names a host) with an
# optional query, in the characters RFC 3986 allows there.
ORIGIN_FORM = re.compile(r"/(?!/)[A-Za-z0-9\-._~!$&'()*+,;=:@%/]*(\?[A-Za-z0-9\-._~!$&'()*+,;=:@%/?]*)?")


def start_front(dex, paths, prefix):
    """auth.<site> as Traefik serves it: everything goes to Dex unchanged
    (Ingress dex), except `paths`, which lose `prefix` first (gerrit-dex)."""

    class Front(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def forward(self):
            target = self.path
            if not ORIGIN_FORM.fullmatch(target):
                # Only an origin-form request target (RFC 9112 3.2.1) goes on to Dex, so a
                # request can never make this front reach another host.
                self.send_error(400, "bad request target")
                return
            path, _, query = target.partition("?")
            self.seen.append(path)
            if path in paths:
                path = path.removeprefix(prefix)
            length = int(self.headers.get("Content-Length") or 0)
            req = urllib.request.Request(
                dex + path + ("?" + query if query else ""),
                data=self.rfile.read(length) if length else None,
                method=self.command,
            )
            for h in ("Authorization", "Content-Type", "Cookie", "Accept"):
                if self.headers.get(h):
                    req.add_header(h, self.headers[h])
            try:
                res = urllib.request.build_opener(NoRedirect).open(req, timeout=30)
            except urllib.error.HTTPError as e:
                res = e
            body = res.read()
            self.send_response(res.status)
            for k, v in res.headers.items():
                if k.lower() in (
                    "content-type",
                    "location",
                    "set-cookie",
                    "cache-control",
                ):
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = forward

    Front.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), Front)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, Front.seen


def gerrit_login(base, front, issuer, public):
    """/login on the running Gerrit, on through Dex, then Gerrit's /oauth
    callback. Returns (what went wrong or None, the account Gerrit made)."""
    import http.cookiejar

    host = urllib.parse.urlparse(public).netloc
    cookies = {}
    url = f"{base}/login/"
    for _ in range(5):  # Gerrit's own hops (/login -> the provider)
        status, headers, body = get_with_cookies(url, cookies, host)
        if status not in (302, 303) or not headers["Location"].startswith(public):
            break
        url = base + headers["Location"].removeprefix(public.rstrip("/"))
    if status not in (302, 303):
        return f"Gerrit's {url} answered {status}: {body[:200]}", None
    to_dex = headers["Location"]
    if not to_dex.startswith(f"{front}/dex/auth?"):
        return f"Gerrit sent the browser to {to_dex}", None
    # Dex's side of it, in the browser: through the front, then Dex's own pages.
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        NoRedirect, urllib.request.HTTPCookieProcessor(jar)
    )
    url = to_dex
    for _ in range(10):
        status, headers, body = request(url, opener=opener)
        if status not in (302, 303):
            return f"Dex answered {status} at {url}: {body[:200]}", None
        url = urllib.parse.urljoin(url, headers["Location"])
        if not url.startswith((front, issuer)):
            break
    if not url.startswith(f"{public}oauth?"):
        return f"the login ended at {url}", None
    status, headers, body = get_with_cookies(
        base + "/" + url.removeprefix(public), cookies, host
    )
    if status not in (302, 303) or "GerritAccount" not in cookies:
        return (
            f"Gerrit's /oauth answered {status} {sorted(cookies)}: {body[:300]}",
            None,
        )
    status, _, body = get_with_cookies(f"{base}/accounts/self", cookies, host)
    if status != 200:
        return f"/accounts/self answered {status}: {body[:200]}", None
    return None, json.loads(body.removeprefix(")]}'"))


def gerrit_checks(issuer, secret, work):
    container, image = app_container("gerrit.yaml", "gerrit")
    paths, prefix = gerrit_route()
    public = f"https://git.{SITE_HOST}/"
    status, _, _ = request(f"{issuer}/dex/auth")
    check(
        "Dex itself has nothing under /dex (why Gerrit needs the route)",
        status == 404,
        str(status),
    )
    server, seen = start_front(issuer, paths, prefix)
    front = f"http://127.0.0.1:{server.server_port}"
    env = app_env(
        container,
        {"https://git.${SITE_HOST}/": public, "https://auth.${SITE_HOST}": front},
        {("dex-clients", "gerrit"): secret},
    )
    ports = [p["containerPort"] for p in container["ports"]]
    base = f"http://127.0.0.1:{ports[0]}"
    logfile = work / "gerrit.log"
    proc, stop = start_image(
        image, "gerrit", env, ["/var/gerrit", "/tmp"], work, logfile.open("w")
    )
    try:
        probe = container["readinessProbe"]["httpGet"]["path"]
        if not wait_http(base + probe, proc, 420):
            bad(
                f"Gerrit's image starts and its readinessProbe answers: {logfile.read_text()[-3000:]}"
            )
            return
        ok(f"Gerrit's image starts and its readinessProbe ({probe}) answers 200")
        err, account = gerrit_login(base, front, issuer, public)
        check(
            "Gerrit (the pinned image) logs in through Dex",
            err is None,
            f"{err}\n{logfile.read_text()[-1500:]}",
        )
        if account is not None:
            check(
                "the Gerrit account is the Dex identity",
                account.get("email") == OWNER,
                str(account),
            )
        check(
            "the plugin used exactly the paths the route matches",
            {p for p in seen if p.startswith(prefix + "/")} == paths,
            f"{sorted(set(seen))} vs {sorted(paths)}",
        )
    finally:
        stop()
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

        pomodoro_checks(issuer, client_secrets["pomodoro"], work)
        gerrit_checks(issuer, client_secrets["gerrit"], work)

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
