#!/usr/bin/env python3
"""Signs queued client CSRs with the edge CA on the Wyse.

Runs on the Wyse (where edge-ca and the TPM are). Polls the admin console for
pending requests, claims each one, signs its CSR through the root-owned
wrapper `edge-ca-issue-device` (which runs only `edge-ca issue <id> <csr>`),
and posts the certificate back. It never sees a private key: the CSR was made
on the requester's machine, and the CA key stays in the TPM.

Each request is signed at most once:
  1. claim     POST /api/signer/claim moves it from pending to signing; only
               the signer that claimed it gets the CSR.
  2. sign      checks below, then the wrapper.
  3. journal   the result (certificate or error) is written to SIGNER_JOURNAL
               before it is posted.
  4. post      POST /api/signer/result. If that fails, the next pass posts the
               journalled result again instead of signing again.

When the outcome is not known (the wrapper timed out, exited with a code it
does not document, or printed a certificate that fails the checks below), the
result is journalled as "unknown" and NOT posted: the request stays `signing`
on the console, which blocks a second request for the identity until the owner
has checked the Wyse (`sudo edge-ca list`) and cancelled it. A certificate that
edge-ca wrote before failing later (its broker sync) is posted as issued, with
a note.

Checks before signing (edge-ca sets the certificate's subject itself and
copies no extensions, so these refuse requests that ask for more than a
device certificate rather than trusting the CA to ignore them):
  - identity matches IDENTITY_RE (no shell metacharacters reach edge-ca)
  - the CSR is one PEM block whose self-signature verifies
  - its subject is exactly one RDN, CN=<identity>
  - it carries no attributes at all (so no requested extensions)
After signing: the certificate's subject is CN=<identity>,OU=device,... and
its public key is the CSR's.

Config (environment, e.g. /etc/edge-ca-signer.env, mode 0600):
  ADMIN_URL       https://admin.<SITE_HOST> (http:// only for localhost)
  SIGNER_TOKEN    same value as the admin Secret's SIGNER_TOKEN
  POLL_SECONDS    default 15
  SIGNER_JOURNAL  default /var/lib/edge-ca-signer/journal.json
  SIGNER_CSR_DIR  default /var/lib/edge-ca-signer/csr (must match CSR_DIR in
                  the wrapper)
  SIGNER_SUDO     default /run/wrappers/bin/sudo (NixOS; /usr/bin/sudo elsewhere)
  SIGNER_WRAPPER  default /usr/local/bin/edge-ca-issue-device
  SIGNER_OPENSSL  default openssl (from PATH)
  SIGNER_ISSUE_TIMEOUT  seconds, default 600; a backstop only, the wrapper has
                  its own (shorter) limit around edge-ca

Stdlib and the openssl CLI only. The only sudo rule it needs:
  signer ALL=(root) NOPASSWD: /usr/local/bin/edge-ca-issue-device
"""

import base64
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ADMIN_URL = os.environ.get("ADMIN_URL", "").rstrip("/")
SIGNER_TOKEN = os.environ.get("SIGNER_TOKEN", "")
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "15"))
JOURNAL = os.environ.get("SIGNER_JOURNAL", "/var/lib/edge-ca-signer/journal.json")
CSR_DIR = os.environ.get("SIGNER_CSR_DIR", "/var/lib/edge-ca-signer/csr")
SUDO = os.environ.get("SIGNER_SUDO", "/run/wrappers/bin/sudo")
WRAPPER = os.environ.get("SIGNER_WRAPPER", "/usr/local/bin/edge-ca-issue-device")
OPENSSL = os.environ.get("SIGNER_OPENSSL", "openssl")
ISSUE_TIMEOUT = int(os.environ.get("SIGNER_ISSUE_TIMEOUT", "600"))

# Always used with fullmatch: `$` would also accept a trailing newline.
IDENTITY_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
RID_RE = re.compile(r"[0-9a-f-]{36}")
PEM_RE = re.compile(
    r"\A\s*-----BEGIN CERTIFICATE REQUEST-----\r?\n([A-Za-z0-9+/=\r\n]+)-----END CERTIFICATE REQUEST-----\s*\Z"
)
CN_OID = bytes.fromhex("550403")  # 2.5.4.3

# The wrapper takes exactly <identity> <csr path in CSR_DIR> and prints the
# certificate on stdout. edge-ca itself writes it to
# /persist/edge-ca/bundles/<id>/<id>.crt, which only root can reach.
ISSUE_CMD = [SUDO, "-n", WRAPPER, "{identity}", "{csr}"]
# The wrapper's exit codes. Anything else means the outcome is unknown.
ISSUED, NOT_ISSUED, REFUSED, ISSUED_THEN_FAILED = 0, 1, 2, 3


class Rejected(Exception):
    """The CSR may not be signed; the message goes back to the console."""


def log(msg):
    print(time.strftime("%Y-%m-%dT%H:%M:%S"), msg, file=sys.stderr, flush=True)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is an error: following it would carry the bearer token elsewhere."""

    def redirect_request(self, *args, **kwargs):
        return None  # urllib then raises HTTPError for the 3xx


OPENER = urllib.request.build_opener(NoRedirect)


def check_admin_url(url):
    """https://, or http:// to this host only; anything else would send the token in clear.

    No user info, no malformed port and no whitespace or control characters either: urllib
    connects to the netloc as written (for http://evil@localhost it would look up the host
    "evil@localhost"), while urlsplit drops tabs and newlines that urllib keeps, so the URL
    checked here and the one opened could differ.
    """
    if any(c <= " " or c == "\x7f" for c in url):
        raise ValueError("ADMIN_URL must not contain whitespace or control characters")
    u = urllib.parse.urlsplit(url)
    if "@" in u.netloc:
        raise ValueError("ADMIN_URL must not carry user info")
    if u.port == 0:  # reading .port raises ValueError for a malformed or out-of-range port
        raise ValueError("ADMIN_URL has no usable port")
    if u.scheme == "https" and u.hostname:
        return
    if u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1", "::1"):
        return
    raise ValueError("ADMIN_URL must be https:// (http:// only for localhost)")


def api(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        ADMIN_URL + path,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {SIGNER_TOKEN}",
            "Content-Type": "application/json",
            "User-Agent": "edge-ca-signer",
        },
    )
    with OPENER.open(req, timeout=20) as resp:
        return json.loads(resp.read().decode() or "null")


# ---------------------------------------------------------------------------
# CSR checks
# ---------------------------------------------------------------------------


def der_items(buf):
    """The (tag, value) pairs in a DER buffer. Enough of DER for a CSR."""
    items, i = [], 0
    while i < len(buf):
        if i + 2 > len(buf):
            raise Rejected("CSR is not valid DER")
        tag, n = buf[i], buf[i + 1]
        i += 2
        if n & 0x80:
            k = n & 0x7F
            if k == 0 or k > 3 or i + k > len(buf):
                raise Rejected("CSR is not valid DER")
            n = int.from_bytes(buf[i : i + k], "big")
            i += k
        if i + n > len(buf):
            raise Rejected("CSR is not valid DER")
        items.append((tag, buf[i : i + n]))
        i += n
    return items


def check_structure(der, identity):
    """Subject is exactly CN=<identity>; the attribute set is empty.

    CertificationRequestInfo ::= SEQUENCE { version, subject Name,
    subjectPKInfo, attributes [0] } (RFC 2986). Requested extensions live in
    the attributes, so an empty set means none were asked for.
    """
    top = der_items(der)
    if len(top) != 1 or top[0][0] != 0x30:
        raise Rejected("CSR is not valid DER")
    parts = der_items(top[0][1])
    if len(parts) != 3 or parts[0][0] != 0x30:
        raise Rejected("CSR is not valid DER")
    info = der_items(parts[0][1])
    if len(info) != 4 or [t for t, _ in info] != [0x02, 0x30, 0x30, 0xA0]:
        raise Rejected("CSR is not valid DER")
    rdns = der_items(info[1][1])
    avas = der_items(rdns[0][1]) if len(rdns) == 1 and rdns[0][0] == 0x31 else []
    pair = der_items(avas[0][1]) if len(avas) == 1 and avas[0][0] == 0x30 else []
    if not (
        len(pair) == 2
        and pair[0] == (0x06, CN_OID)
        and pair[1][0] in (0x0C, 0x13, 0x16)
        and pair[1][1] == identity.encode()
    ):
        raise Rejected(f"CSR subject must be exactly CN={identity}")
    if info[3][1]:
        raise Rejected("CSR must not request extensions or carry attributes")


def openssl(*args, data=None):
    return subprocess.run([OPENSSL, *args], input=data, capture_output=True, text=True, check=False)


def check_csr(csr_text, identity):
    """The CSR as one clean PEM block, or Rejected."""
    m = PEM_RE.match(csr_text)
    if not m:
        raise Rejected("CSR must be exactly one PEM certificate request")
    try:
        der = base64.b64decode("".join(m.group(1).split()), validate=True)
    except ValueError:
        raise Rejected("CSR is not valid base64") from None
    check_structure(der, identity)
    pem = (
        "-----BEGIN CERTIFICATE REQUEST-----\n"
        + m.group(1).replace("\r", "").strip()
        + "\n-----END CERTIFICATE REQUEST-----\n"
    )
    # OpenSSL 3.0's `req -verify` exits 0 even when the signature fails, so read its verdict.
    verify = openssl("req", "-noout", "-verify", data=pem)
    if verify.returncode != 0 or "verify OK" not in verify.stdout + verify.stderr:
        raise Rejected("CSR self-signature does not verify")
    subject = openssl("req", "-noout", "-subject", "-nameopt", "RFC2253", data=pem).stdout.strip()
    if subject != f"subject=CN={identity}":  # openssl's own reading agrees with ours
        raise Rejected(f"CSR subject must be exactly CN={identity}")
    return pem


def check_certificate(cert, csr_pem, identity):
    """The issued certificate is a device certificate for this CSR's key; returns its serial."""
    subject = openssl("x509", "-noout", "-subject", "-nameopt", "RFC2253", data=cert)
    if subject.returncode != 0 or not subject.stdout.strip().startswith(
        f"subject=CN={identity},OU=device,"
    ):
        raise Rejected("edge-ca returned an unexpected certificate")
    cert_key = openssl("x509", "-noout", "-pubkey", data=cert).stdout
    csr_key = openssl("req", "-noout", "-pubkey", data=csr_pem).stdout
    if not cert_key or cert_key != csr_key:
        raise Rejected("edge-ca returned a certificate for another key")
    out = openssl("x509", "-noout", "-serial", data=cert).stdout.strip()
    return out.split("=", 1)[1] if "=" in out else out


# ---------------------------------------------------------------------------
# Signing
# ---------------------------------------------------------------------------


def unknown(why):
    """A result that is not posted: the request stays `signing` for the owner to check."""
    log(f"outcome unknown, left in signing for a manual check: {why}")
    return {"status": "unknown", "error": why}


def write_csr(rid, identity, csr_text):
    """The checked CSR in CSR_DIR (Rejected or OSError before anything runs)."""
    if not IDENTITY_RE.fullmatch(identity):
        raise Rejected("identity rejected by signer")
    csr_pem = check_csr(csr_text, identity)
    os.makedirs(CSR_DIR, mode=0o700, exist_ok=True)
    csr_path = os.path.join(CSR_DIR, f"{rid}.csr")
    fd = os.open(csr_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(csr_pem)
    return csr_pem, csr_path


def run_wrapper(identity, csr_path):
    """The wrapper's CompletedProcess, or None if it may still be running."""
    cmd = [part.format(identity=identity, csr=csr_path) for part in ISSUE_CMD]
    try:
        # A backstop only: killing sudo cannot stop the root wrapper, so a timeout here
        # leaves the outcome unknown. The wrapper limits edge-ca itself.
        return subprocess.run(
            cmd, capture_output=True, text=True, timeout=ISSUE_TIMEOUT, check=False
        )
    except subprocess.TimeoutExpired:
        return None
    finally:
        try:
            os.unlink(csr_path)
        except OSError:  # the wrapper has run; a stale CSR file must not hide its outcome
            pass


def sign(rid, identity, csr_text):
    """The result for one claimed request: issued, failed, or unknown (not posted)."""
    try:
        csr_pem, csr_path = write_csr(rid, identity, csr_text)
    except Rejected as err:
        return {"status": "failed", "error": str(err)}
    except OSError as err:
        return {"status": "failed", "error": f"signer error: {type(err).__name__}"}
    try:
        run = run_wrapper(identity, csr_path)
    except OSError as err:  # sudo could not be started: nothing ran
        return {"status": "failed", "error": f"signer error: {type(err).__name__}"}
    if run is None:
        return unknown(f"the wrapper did not finish within {ISSUE_TIMEOUT} s")
    if run.returncode in (NOT_ISSUED, REFUSED):
        log(f"edge-ca did not issue for {identity}: {run.stderr.strip()[-300:]}")
        return {"status": "failed", "error": "edge-ca did not issue a certificate"}
    if run.returncode not in (ISSUED, ISSUED_THEN_FAILED):
        return unknown(f"the wrapper exited {run.returncode}: {run.stderr.strip()[-200:]}")
    try:
        serial = check_certificate(run.stdout, csr_pem, identity)
    except Rejected as err:
        return unknown(str(err))
    result = {"status": "issued", "serial": serial, "certificate": run.stdout}
    if run.returncode == ISSUED_THEN_FAILED:
        log(f"edge-ca issued {identity} but then failed: {run.stderr.strip()[-300:]}")
        result["note"] = "issued, but edge-ca failed afterwards (broker sync?); check the Wyse"
    return result


# ---------------------------------------------------------------------------
# Journal: results produced but not yet acknowledged by the console
# ---------------------------------------------------------------------------


def journal_load():
    # A journal that does not parse stops the pass (ValueError) instead of being
    # dropped: it may hold an issued certificate, and the console will not hand
    # out a claimed request again.
    try:
        with open(JOURNAL) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def journal_save(entries):
    os.makedirs(os.path.dirname(JOURNAL) or ".", mode=0o700, exist_ok=True)
    tmp = f"{JOURNAL}.tmp"
    if os.path.lexists(tmp):
        os.unlink(tmp)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(entries, f, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, JOURNAL)


def post_result(entries, rid):
    """Posts one journalled result; drops it once the console has answered."""
    entry = entries[rid]
    if entry["result"]["status"] == "unknown":
        return  # never posted; stays here as the record of what happened
    try:
        api("POST", "/api/signer/result", {"rid": rid, **entry["result"]})
        log(f"{entry['identity']}: {entry['result']['status']}")
    except urllib.error.HTTPError as err:
        if err.code not in (404, 409):
            raise
        # The console will never take it (cancelled by the owner, or unknown).
        # An issued certificate is still in edge-ca's issued/ directory.
        log(
            f"{entry['identity']}: console refused the {entry['result']['status']} result (HTTP {err.code}); dropped"
        )
    del entries[rid]
    journal_save(entries)


def run_once():
    entries = journal_load()
    for rid in list(entries):  # first, results an earlier pass could not post
        post_result(entries, rid)
    for item in api("GET", "/api/signer/pending") or []:
        rid = item.get("rid")
        if not isinstance(rid, str) or not RID_RE.fullmatch(rid) or rid in entries:
            continue
        try:
            claim = api("POST", "/api/signer/claim", {"rid": rid})
        except urllib.error.HTTPError as err:
            if err.code in (404, 409):  # someone else claimed it, or it was cancelled
                continue
            raise
        result = sign(rid, claim["identity"], claim["csr"])
        entries[rid] = {
            "identity": claim["identity"],
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "result": result,
        }
        journal_save(entries)
        post_result(entries, rid)


def main():
    if not ADMIN_URL or not SIGNER_TOKEN:
        sys.exit("ADMIN_URL and SIGNER_TOKEN must be set")
    try:
        check_admin_url(ADMIN_URL)
    except ValueError as err:
        sys.exit(str(err))
    if "--once" in sys.argv:
        run_once()
        return
    while True:
        try:
            run_once()
        except (urllib.error.URLError, OSError, ValueError) as err:
            log(f"poll failed: {type(err).__name__}: {err}")
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
