"""Tests for edge-ca-signer.py and edge-ca-issue-device.

Run from this directory:  python3 -I -m unittest -v
Stdlib and the openssl CLI only. A fake admin console (http.server in a
thread) and a fake edge-ca stand in for the real ones; the wrapper under test
is the real edge-ca-issue-device with its constants pointed at a temp dir.
"""

import base64
import http.server
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.dont_write_bytecode = True
_spec = importlib.util.spec_from_file_location(
    "edge_ca_signer", os.path.join(HERE, "edge-ca-signer.py")
)
signer = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(signer)

TOKEN = "test-signer-token-" + uuid.uuid4().hex


def openssl(*args, data=None):
    return subprocess.run(
        ["openssl", *args], input=data, capture_output=True, text=True, check=True
    ).stdout


class Keys:
    """Key, CA and CSRs made with the openssl CLI in a temp dir."""

    def __init__(self, tmp):
        self.tmp = tmp
        self.key = os.path.join(tmp, "dev.key")
        openssl(
            "genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256", "-out", self.key
        )
        self.ca_key = os.path.join(tmp, "ca.key")
        self.ca_crt = os.path.join(tmp, "ca.crt")
        openssl(
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=test edge CA",
            "-keyout",
            self.ca_key,
            "-out",
            self.ca_crt,
        )

    def csr(self, subj, *extra):
        return openssl("req", "-new", "-key", self.key, "-subj", subj, *extra)


def bad_signature(pem):
    body = "".join(pem.strip().splitlines()[1:-1])
    der = bytearray(base64.b64decode(body))
    der[-1] ^= 0x01  # the last byte of the ECDSA signature's s
    b64 = base64.b64encode(bytes(der)).decode()
    lines = "\n".join(b64[i : i + 64] for i in range(0, len(b64), 64))
    return f"-----BEGIN CERTIFICATE REQUEST-----\n{lines}\n-----END CERTIFICATE REQUEST-----\n"


class FakeConsole:
    """The admin server's signer API: pending, claim, result."""

    def __init__(self, events):
        self.events = events
        self.requests = {}
        self.fail_results = 0
        self.refuse_claims = False  # pending lists a request that another signer then claims
        self.redirect_to = None  # answer every request with a redirect there
        console = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, status, obj):
                body = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def authorized(self):
                if self.headers.get("Authorization") == f"Bearer {TOKEN}":
                    return True
                self.reply(401, {"error": "unauthorized"})
                return False

            def do_GET(self):
                if console.redirect_to:
                    self.send_response(302)
                    # http.server already refuses a request line with a line break in it;
                    # strip any anyway so the fake can never split its own headers.
                    location = (console.redirect_to + self.path).replace("\r", "").replace("\n", "")
                    self.send_header("Location", location)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if not self.authorized():
                    return
                if self.path == "/api/signer/pending":
                    self.reply(
                        200,
                        [
                            {"rid": rid, "identity": r["identity"]}
                            for rid, r in console.requests.items()
                            if r["status"] == "pending"
                        ],
                    )
                    return
                self.reply(404, {})

            def do_POST(self):
                if not self.authorized():
                    return
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                r = console.requests.get(body.get("rid"))
                if r is None:
                    self.reply(404, {"error": "no request"})
                    return
                if self.path == "/api/signer/claim":
                    if r["status"] != "pending" or console.refuse_claims:
                        self.reply(409, {"error": "not pending"})
                        return
                    r["status"] = "signing"
                    console.event(f"claim {body['rid']}")
                    self.reply(
                        200, {"rid": body["rid"], "identity": r["identity"], "csr": r["csr"]}
                    )
                    return
                if self.path == "/api/signer/result":
                    if console.fail_results:
                        console.fail_results -= 1
                        self.reply(503, {"error": "unavailable"})
                        return
                    if r["status"] != "signing":
                        same = r["status"] == body["status"] and r.get("serial") == body.get(
                            "serial"
                        )
                        self.reply(200 if same else 409, {})
                        return
                    if body["status"] not in ("issued", "failed"):
                        self.reply(400, {"error": "bad status"})
                        return
                    r.update(
                        status=body["status"],
                        serial=body.get("serial"),
                        error=body.get("error"),
                        certificate=body.get("certificate"),
                        note=body.get("note"),
                    )
                    console.event(f"result {body['rid']} {body['status']}")
                    self.reply(200, {"status": r["status"]})
                    return
                self.reply(404, {})

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def event(self, line):
        with open(self.events, "a") as f:
            f.write(line + "\n")

    def add(self, identity, csr):
        rid = str(uuid.uuid4())
        self.requests[rid] = {"identity": identity, "csr": csr, "status": "pending"}
        return rid

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class SignerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="signer-test-")
        cls.keys = Keys(cls.tmp)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=self.tmp)
        self.events = os.path.join(self.dir, "events")
        open(self.events, "w").close()
        self.csr_dir = os.path.join(self.dir, "csr")
        self.bundles = os.path.join(self.dir, "bundles")
        # A fake edge-ca: logs its argv, then writes the cert where the real one does.
        # FAKE_EDGE_CA_MODE picks a failure: refuse, sync-fail, hang, nocert, wrong-cn.
        self.edge_ca = os.path.join(self.dir, "edge-ca")
        with open(self.edge_ca, "w") as f:
            f.write(f"""#!/bin/sh
set -eu
echo "issue-args $*" >> '{self.events}'
[ "$1" = issue ] && [ $# = 3 ]
mode=${{FAKE_EDGE_CA_MODE:-ok}}
case $mode in refuse) echo "bad CSR signature" >&2; exit 1 ;; hang) exec sleep 3 ;; nocert) exit 0 ;; esac
cn=$2; [ "$mode" = wrong-cn ] && cn=someone-else
mkdir -p '{self.bundles}'/"$2"
openssl x509 -req -in "$3" -CA '{self.keys.ca_crt}' -CAkey '{self.keys.ca_key}' -days 1 \\
  -subj "/O=vishnefske-edge/OU=device/CN=$cn" -set_serial 0x$(openssl rand -hex 8) \\
  -out '{self.bundles}'/"$2"/"$2".crt 2>/dev/null
echo "device $2 until tomorrow"
[ "$mode" != sync-fail ] || {{ echo "kubectl: connection refused" >&2; exit 1; }}
""")
        os.chmod(self.edge_ca, 0o700)
        # The real wrapper, with its root-owned constants pointed here.
        with open(os.path.join(HERE, "edge-ca-issue-device")) as f:
            text = f.read()
        for name, value in (
            ("EDGE_CA", self.edge_ca),
            ("CSR_DIR", self.csr_dir),
            ("BUNDLES", self.bundles),
            ("ISSUE_TIMEOUT", "1"),
            ("TOOL_PATH", os.environ.get("PATH", "/usr/bin:/bin")),
        ):
            text, n = re.subn(rf"^{name}=\S+", f"{name}={value}", text, flags=re.MULTILINE)
            self.assertEqual(n, 1, name)
        self.wrapper = os.path.join(self.dir, "edge-ca-issue-device")
        with open(self.wrapper, "w") as f:
            f.write(text)
        os.chmod(self.wrapper, 0o700)

        self.console = FakeConsole(self.events)
        self.addCleanup(self.console.close)
        signer.ADMIN_URL = self.console.url
        signer.SIGNER_TOKEN = TOKEN
        signer.JOURNAL = os.path.join(self.dir, "state", "journal.json")
        signer.CSR_DIR = self.csr_dir
        signer.ISSUE_CMD = [self.wrapper, "{identity}", "{csr}"]
        signer.ISSUE_TIMEOUT = 60
        self.addCleanup(os.environ.pop, "FAKE_EDGE_CA_MODE", None)

    def event_lines(self):
        with open(self.events) as f:
            return [
                line.split(" ", 2)[0] if line.startswith("issue-args") else line.strip()
                for line in f
            ]

    def issues(self):
        return sum(1 for e in self.event_lines() if e == "issue-args")

    # --- CSR checks ---------------------------------------------------------

    def test_clean_csr_accepted(self):
        pem = signer.check_csr(self.keys.csr("/CN=dev-1"), "dev-1")
        self.assertTrue(pem.startswith("-----BEGIN CERTIFICATE REQUEST-----\n"))

    def test_two_cn_csr_rejected(self):
        for subj in (
            "/CN=dev-1/CN=backend",
            "/CN=backend/CN=dev-1",
            "/CN=dev-1/O=evil",
            "/CN=dev-1+O=evil",
        ):
            with (
                self.subTest(subj=subj),
                self.assertRaisesRegex(signer.Rejected, "exactly CN=dev-1"),
            ):
                signer.check_csr(self.keys.csr(subj, "-multivalue-rdn"), "dev-1")

    def test_extension_csr_rejected(self):
        for ext in (
            "basicConstraints=critical,CA:TRUE",
            "subjectAltName=DNS:evil.test",
            "extendedKeyUsage=serverAuth",
        ):
            with self.subTest(ext=ext), self.assertRaisesRegex(signer.Rejected, "extensions"):
                signer.check_csr(self.keys.csr("/CN=dev-1", "-addext", ext), "dev-1")

    def test_other_bad_csrs_rejected(self):
        clean = self.keys.csr("/CN=dev-1")
        for name, csr in (
            ("other CN", self.keys.csr("/CN=dev-2")),
            ("bad signature", bad_signature(clean)),
            ("two PEM blocks", clean + clean),
            ("not PEM", "hello"),
        ):
            with self.subTest(name), self.assertRaises(signer.Rejected):
                signer.check_csr(csr, "dev-1")

    # --- claim, sign, post --------------------------------------------------

    def test_claims_before_signing_and_posts_the_certificate(self):
        rid = self.console.add("dev-1", self.keys.csr("/CN=dev-1"))
        signer.run_once()
        self.assertEqual(self.event_lines(), [f"claim {rid}", "issue-args", f"result {rid} issued"])
        r = self.console.requests[rid]
        self.assertEqual(r["status"], "issued")
        subject = openssl(
            "x509", "-noout", "-subject", "-nameopt", "RFC2253", data=r["certificate"]
        ).strip()
        self.assertEqual(subject, "subject=CN=dev-1,OU=device,O=vishnefske-edge")
        self.assertEqual(
            r["serial"],
            openssl("x509", "-noout", "-serial", data=r["certificate"]).strip().split("=")[1],
        )
        self.assertEqual(os.listdir(self.csr_dir), [], "the CSR file is removed")
        self.assertEqual(signer.journal_load(), {})

    def test_no_signing_without_a_claim(self):
        rid = self.console.add("dev-1", self.keys.csr("/CN=dev-1"))
        self.console.refuse_claims = True  # listed as pending, but the claim answers 409
        signer.run_once()
        self.assertEqual(self.issues(), 0)
        self.assertEqual(self.console.requests[rid]["status"], "pending")
        self.assertEqual(signer.journal_load(), {})

    def test_rejected_csr_is_reported_failed_without_issuing(self):
        rid = self.console.add("dev-1", self.keys.csr("/CN=dev-1/CN=backend"))
        rid2 = self.console.add(
            "dev-3", self.keys.csr("/CN=dev-3", "-addext", "basicConstraints=critical,CA:TRUE")
        )
        signer.run_once()
        self.assertEqual(self.issues(), 0)
        self.assertEqual(self.console.requests[rid]["status"], "failed")
        self.assertIn("exactly CN=dev-1", self.console.requests[rid]["error"])
        self.assertEqual(self.console.requests[rid2]["status"], "failed")

    def test_failed_post_is_retried_from_the_journal_without_signing_again(self):
        rid = self.console.add("dev-1", self.keys.csr("/CN=dev-1"))
        self.console.fail_results = 1
        with self.assertRaises(urllib.error.HTTPError):
            signer.run_once()
        self.assertEqual(self.issues(), 1)
        self.assertEqual(self.console.requests[rid]["status"], "signing")
        self.assertEqual(stat.S_IMODE(os.stat(signer.JOURNAL).st_mode), 0o600)
        journalled = signer.journal_load()[rid]["result"]
        self.assertEqual(journalled["status"], "issued")

        # The console is unreachable for a pass: nothing is signed, the journal is kept.
        signer.ADMIN_URL = "http://127.0.0.1:9"
        with self.assertRaises(urllib.error.URLError):
            signer.run_once()
        self.assertIn(rid, signer.journal_load())

        signer.ADMIN_URL = self.console.url
        signer.run_once()
        self.assertEqual(self.issues(), 1, "edge-ca ran once")
        self.assertEqual(self.console.requests[rid]["status"], "issued")
        self.assertEqual(self.console.requests[rid]["serial"], journalled["serial"])
        self.assertEqual(signer.journal_load(), {})

    def test_journal_entry_the_console_refuses_is_dropped(self):
        rid = self.console.add("dev-1", self.keys.csr("/CN=dev-1"))
        self.console.fail_results = 1
        with self.assertRaises(urllib.error.HTTPError):
            signer.run_once()
        self.console.requests[rid]["status"] = "failed"  # the owner cancelled it meanwhile
        signer.run_once()
        self.assertEqual(signer.journal_load(), {})
        self.assertEqual(self.issues(), 1)

    # --- the wrapper --------------------------------------------------------

    def wrap(self, *args):
        return subprocess.run([self.wrapper, *args], capture_output=True, text=True, check=False)

    def test_wrapper_runs_only_the_device_form(self):
        os.makedirs(self.csr_dir, exist_ok=True)
        csr = os.path.join(self.csr_dir, "r1.csr")
        with open(csr, "w") as f:
            f.write(self.keys.csr("/CN=dev-1"))
        run = self.wrap("dev-1", csr)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertTrue(run.stdout.startswith("-----BEGIN CERTIFICATE-----"))
        with open(self.events) as f:
            args = f.read().split()
        self.assertEqual(args[:3], ["issue-args", "issue", "dev-1"])
        self.assertEqual(len(args), 4, "issue <id> <csr> and nothing else")
        self.assertFalse(
            args[3].startswith(self.csr_dir), "edge-ca reads root's copy, not the signer's file"
        )

        outside = os.path.join(self.dir, "r2.csr")
        shutil.copy(csr, outside)
        with open(os.path.join(self.csr_dir, "junk.csr"), "w") as f:
            f.write("not a csr\n")
        with open(os.path.join(self.csr_dir, "badsig.csr"), "w") as f:
            f.write(bad_signature(self.keys.csr("/CN=dev-1")))
        for args in (
            ("--backend", csr),
            ("dev-1\n--backend", csr),
            ("Dev-1", csr),
            ("-x", csr),
            ("dev-1", outside),
            ("dev-1", "/etc/passwd"),
            ("dev-1", f"{self.csr_dir}/../r2.csr"),
            ("dev-1", f"{self.csr_dir}/.hidden.csr"),
            ("dev-1", f"{self.csr_dir}/sub/r1.csr"),
            ("dev-1", os.path.join(self.csr_dir, "junk.csr")),
            ("dev-1", os.path.join(self.csr_dir, "badsig.csr")),
            ("dev-1", csr, "extra"),
            ("dev-1",),
        ):
            with self.subTest(args=args):
                run = self.wrap(*args)
                self.assertNotEqual(run.returncode, 0)
                self.assertEqual(run.stdout, "")
        self.assertEqual(self.issues(), 1)

    # --- review fixes: outcomes, timeouts, redirects, URL, regexes -----------

    def mode(self, mode):
        os.environ["FAKE_EDGE_CA_MODE"] = mode

    def assert_unknown(self, rid):
        self.assertEqual(self.console.requests[rid]["status"], "signing", "left for a manual check")
        self.assertEqual(signer.journal_load()[rid]["result"]["status"], "unknown")
        self.assertNotIn(f"result {rid}", " ".join(self.event_lines()))
        signer.run_once()  # a later pass neither posts it nor signs again
        self.assertEqual(self.console.requests[rid]["status"], "signing")
        self.assertEqual(self.issues(), 1)

    def test_issued_then_sync_failed_is_posted_as_issued_with_a_note(self):
        rid = self.console.add("dev-1", self.keys.csr("/CN=dev-1"))
        self.mode("sync-fail")
        signer.run_once()
        r = self.console.requests[rid]
        self.assertEqual(r["status"], "issued")
        self.assertIn("check the Wyse", r["note"])
        self.assertTrue(r["certificate"].startswith("-----BEGIN CERTIFICATE-----"))

    def test_edge_ca_refusal_is_failed(self):
        rid = self.console.add("dev-1", self.keys.csr("/CN=dev-1"))
        os.makedirs(os.path.join(self.bundles, "dev-1"))
        with open(os.path.join(self.bundles, "dev-1", "dev-1.crt"), "w") as f:
            f.write("an old bundle from an earlier issue\n")  # must not be taken for this run's
        self.mode("refuse")
        signer.run_once()
        self.assertEqual(self.console.requests[rid]["status"], "failed")

    def test_wrapper_timeout_leaves_the_request_signing(self):
        rid = self.console.add("dev-1", self.keys.csr("/CN=dev-1"))
        self.mode("hang")  # the wrapper's own limit (1 s here) stops edge-ca
        signer.run_once()
        self.assert_unknown(rid)

    def test_signer_timeout_leaves_the_request_signing(self):
        rid = self.console.add("dev-1", self.keys.csr("/CN=dev-1"))
        self.mode("hang")
        signer.ISSUE_CMD = ["sh", "-c", "exec sleep 3", "{identity}", "{csr}"]
        signer.ISSUE_TIMEOUT = 1
        signer.run_once()
        self.assertEqual(self.console.requests[rid]["status"], "signing")
        self.assertEqual(signer.journal_load()[rid]["result"]["status"], "unknown")

    def test_no_certificate_or_a_wrong_one_is_unknown(self):
        for i, mode in enumerate(("nocert", "wrong-cn")):
            with self.subTest(mode):
                rid = self.console.add(f"dev-{i}", self.keys.csr(f"/CN=dev-{i}"))
                self.mode(mode)
                signer.run_once()
                self.assertEqual(self.console.requests[rid]["status"], "signing")
                self.assertEqual(signer.journal_load()[rid]["result"]["status"], "unknown")

    def test_redirects_are_not_followed(self):
        seen = []

        class Elsewhere(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                seen.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"[]")

        other = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Elsewhere)
        threading.Thread(target=other.serve_forever, daemon=True).start()
        self.addCleanup(other.server_close)
        self.addCleanup(other.shutdown)
        self.console.redirect_to = f"http://127.0.0.1:{other.server_address[1]}"
        with self.assertRaises(urllib.error.HTTPError) as caught:
            signer.run_once()
        self.assertEqual(caught.exception.code, 302)
        self.assertEqual(seen, [], "the token went nowhere else")

    def test_admin_url_must_be_https_except_localhost(self):
        for url in ("https://admin.example.test", "http://127.0.0.1:8080", "http://localhost"):
            signer.check_admin_url(url)
        for url in (
            "http://admin.example.test",
            "ftp://admin.example.test",
            "admin.example.test",
            "https://",
            # Found by fuzz/fuzz_signer.py: urllib connects to the netloc as written, so these
            # passed the check but would not have gone to this host (or anywhere usable).
            "http://@127.0.0.1",
            "http://evil.example@localhost",
            "https://user:pw@admin.example.test",
            "http://localhost:8080:9090",
            "http://localhost:0",
            "http://localhost:99999",
            "http:\n//127.0.0.1",
            "http://local\thost",
            " https://admin.example.test",
            "https://admin.example.test\x7f",
        ):
            with self.subTest(url), self.assertRaises(ValueError):
                signer.check_admin_url(url)

    def test_trailing_newlines_are_rejected(self):
        self.assertEqual(
            signer.sign(str(uuid.uuid4()), "dev-1\n", self.keys.csr("/CN=dev-1"))["status"],
            "failed",
        )
        bad_rid = str(uuid.uuid4()) + "\n"
        self.console.requests[bad_rid] = {
            "identity": "dev-1",
            "csr": self.keys.csr("/CN=dev-1"),
            "status": "pending",
        }
        signer.run_once()
        self.assertEqual(self.event_lines(), [], "not claimed")


if __name__ == "__main__":
    unittest.main()
