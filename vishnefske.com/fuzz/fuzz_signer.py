"""atheris target for admin/signer/edge-ca-signer.py: the DER walker, the CSR checks that run
before openssl, and the ADMIN_URL check. openssl is never run: the harness replaces the
signer's `openssl` helper with a stub.

Input: the first byte picks the entry point, the rest is its input.
  0  der_items + check_structure on raw DER (identity "dev-1")
  1  check_csr on PEM text, with an openssl stub that says the signature verifies
  2  check_admin_url on a URL

Oracles:
  * Only the documented errors escape: `Rejected` from the CSR checks, `ValueError` from
    check_admin_url.
  * An accepted structure really is a request whose subject is exactly CN=<identity> and whose
    attribute set is empty, re-derived with an independent BER reader.
  * check_csr hands openssl exactly the DER that check_structure accepted.
  * Security: an accepted ADMIN_URL never makes urllib send the bearer token in clear to a host
    other than this one (https, or http whose connection host is localhost / 127.0.0.1 / ::1).

Run:  python3 fuzz/fuzz_signer.py fuzz/corpus/signer
"""

import base64
import http.client
import subprocess
import sys
import urllib.request
from pathlib import Path

import atheris

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "admin" / "signer"))
with atheris.instrument_imports():
    import importlib

    signer = importlib.import_module("edge-ca-signer")

IDENTITY = "dev-1"
CN_OID = bytes.fromhex("550403")
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


def _no_openssl(*args, data=None):
    """Stands in for the signer's openssl helper: the signature verifies, the subject is ours."""
    if "-verify" in args:
        return subprocess.CompletedProcess(args, 0, "verify OK\n", "")
    return subprocess.CompletedProcess(args, 0, f"subject=CN={IDENTITY}\n", "")


signer.openssl = _no_openssl


def ber(buf):
    """Independent reader: a list of (tag, contents) covering `buf` exactly, or None."""
    out, i = [], 0
    while i < len(buf):
        if len(buf) - i < 2:
            return None
        tag, first = buf[i], buf[i + 1]
        i += 2
        if first < 0x80:
            length = first
        else:
            count = first - 0x80
            if count == 0 or count > len(buf) - i:
                return None
            length = 0
            for b in buf[i : i + count]:
                length = length * 256 + b
            i += count
        if length > len(buf) - i:
            return None
        out.append((tag, bytes(buf[i : i + length])))
        i += length
    return out


def assert_request_for(der, identity):
    """The DER is a CertificationRequest with subject exactly CN=<identity>, no attributes."""
    top = ber(der)
    assert top is not None and len(top) == 1 and top[0][0] == 0x30, "not one SEQUENCE"
    req = ber(top[0][1])
    assert req is not None and len(req) == 3, "not info, algorithm, signature"
    info = ber(req[0][1])
    assert info is not None and [t for t, _ in info] == [0x02, 0x30, 0x30, 0xA0], "bad info"
    rdns = ber(info[1][1])
    assert rdns is not None and len(rdns) == 1 and rdns[0][0] == 0x31, "subject is not one RDN"
    avas = ber(rdns[0][1])
    assert avas is not None and len(avas) == 1 and avas[0][0] == 0x30, "RDN is not one AVA"
    pair = ber(avas[0][1])
    assert pair is not None and len(pair) == 2 and pair[0] == (0x06, CN_OID), "AVA is not CN"
    assert pair[1][0] in (0x0C, 0x13, 0x16) and pair[1][1] == identity.encode(), "CN differs"
    assert info[3][1] == b"", "attributes present"


def fuzz_structure(der):
    try:
        signer.der_items(der)
    except signer.Rejected:
        pass  # refusing malformed DER is a correct outcome; only a crash is a finding here
    try:
        signer.check_structure(der, IDENTITY)
    except signer.Rejected:
        return
    assert_request_for(der, IDENTITY)


def fuzz_csr(text):
    checked = []
    real_check = signer.check_structure

    def recording_check(der, identity):
        real_check(der, identity)
        checked.append(der)

    signer.check_structure = recording_check
    try:
        pem = signer.check_csr(text, IDENTITY)
    except signer.Rejected:
        return
    finally:
        signer.check_structure = real_check
    assert len(checked) == 1, "check_csr accepted without checking the structure"
    lines = pem.split("\n")
    assert lines[0] == "-----BEGIN CERTIFICATE REQUEST-----" and lines[-2:] == [
        "-----END CERTIFICATE REQUEST-----",
        "",
    ], "not one clean PEM block"
    body = "".join(lines[1:-2])
    assert base64.b64decode(body, validate=True) == checked[0], "openssl gets other DER"
    assert_request_for(checked[0], IDENTITY)


def fuzz_url(url):
    try:
        signer.check_admin_url(url)
    except ValueError:
        return
    # Accepted means urllib opens exactly what the docstring allows: https to some host, or
    # http whose connection host is this one.
    req = urllib.request.Request(url + "/api/signer/pending")
    assert req.type in ("http", "https") and req.host, f"urllib cannot open {url!r}"
    host = http.client.HTTPConnection(req.host).host
    if req.type == "http" and host.lower() not in LOCAL_HOSTS:
        raise AssertionError(f"ADMIN_URL {url!r} sends the token in clear to {host!r}")


def test_one_input(data: bytes) -> None:
    if not data:
        return
    mode, rest = data[0] % 3, data[1:]
    if mode == 0:
        fuzz_structure(rest)
    elif mode == 1:
        fuzz_csr(rest.decode("utf-8", errors="replace"))
    else:
        fuzz_url(rest.decode("utf-8", errors="replace"))


def main() -> None:
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
