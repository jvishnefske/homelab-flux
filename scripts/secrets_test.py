#!/usr/bin/env python3
"""Offline tests for scripts/secrets.py using real sops and age-keygen."""
import base64
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

REAL_REPO = Path(__file__).resolve().parent.parent
SECRETS_PY = REAL_REPO / "scripts" / "secrets.py"


class SecretsToolingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        assert shutil.which("sops"), "sops must be on PATH"
        assert shutil.which("age-keygen"), "age-keygen must be on PATH"

    def _clean_env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = dict(os.environ)
        for k in ("SOPS_AGE_KEY_FILE", "SOPS_AGE_KEY", "SECRETS_DIR", "KUBECONFIG"):
            env.pop(k, None)
        if extra:
            env.update(extra)
        return env

    def _run_cli(
        self,
        repo: Path,
        *args: str,
        env: dict[str, str] | None = None,
        stdin: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SECRETS_PY), "--repo", str(repo), *args],
            input=stdin,
            capture_output=True,
            text=True,
            env=self._clean_env(env),
            check=False,
        )

    def _keygen(self, dest: Path) -> str:
        # Never print private key material.
        proc = subprocess.run(
            ["age-keygen", "-o", str(dest)],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(proc.returncode, 0)
        pub = subprocess.run(
            ["age-keygen", "-y", str(dest)],
            capture_output=True,
            text=True,
            check=True,
        )
        return pub.stdout.strip()

    def _make_temp_repo(self, with_real_keys: bool = True) -> tuple[Path, Path | None, Path | None]:
        tmp = Path(tempfile.mkdtemp(prefix="secrets-test-"))
        self.addCleanup(shutil.rmtree, tmp, True)

        repo = tmp / "repo"
        (repo / "ansible").mkdir(parents=True)
        (repo / "apps" / "vishnefske").mkdir(parents=True)
        (repo / "secrets" / "flux-system").mkdir(parents=True)
        (repo / "secrets" / "vishnefske").mkdir(parents=True)

        shutil.copy2(REAL_REPO / "ansible" / "cluster.yml", repo / "ansible" / "cluster.yml")
        shutil.copy2(
            REAL_REPO / "apps" / "vishnefske" / "SECRETS.md",
            repo / "apps" / "vishnefske" / "SECRETS.md",
        )
        shutil.copy2(
            REAL_REPO / "secrets" / "recipients.txt",
            repo / "secrets" / "recipients.txt",
        )
        shutil.copy2(
            REAL_REPO / "secrets" / "flux-system" / "kustomization.yaml",
            repo / "secrets" / "flux-system" / "kustomization.yaml",
        )
        shutil.copy2(
            REAL_REPO / "secrets" / "vishnefske" / "kustomization.yaml",
            repo / "secrets" / "vishnefske" / "kustomization.yaml",
        )
        shutil.copy2(REAL_REPO / ".sops.yaml", repo / ".sops.yaml")

        if not with_real_keys:
            return repo, None, None

        keys_dir = tmp / "keys"
        keys_dir.mkdir(mode=0o700)
        key1 = keys_dir / "cluster.agekey"
        key2 = keys_dir / "recovery.agekey"
        pub1 = self._keygen(key1)
        pub2 = self._keygen(key2)

        (repo / "secrets" / "recipients.txt").write_text(
            f"# throwaway test recipients\ncluster {pub1}\nrecovery {pub2}\n",
            encoding="utf-8",
        )
        res = self._run_cli(repo, "sops-config")
        self.assertEqual(res.returncode, 0, res.stderr)
        return repo, key1, key2

    def _build_fake_secrets_dir(
        self,
        repo: Path,
        *,
        skip_if_files: set[str] | None = None,
        skip_if_envs: set[str] | None = None,
    ) -> tuple[Path, dict[str, str], dict[str, bytes], list[str]]:
        skip_if_files = skip_if_files or set()
        skip_if_envs = skip_if_envs or set()

        plays = yaml.safe_load((repo / "ansible" / "cluster.yml").read_text(encoding="utf-8"))
        items = plays[0]["vars"]["secrets"]

        sdir = Path(tempfile.mkdtemp(prefix="secrets-dir-"))
        self.addCleanup(shutil.rmtree, sdir, True)

        env_values: dict[str, str] = {}
        file_bytes: dict[str, bytes] = {}
        all_dummies: list[str] = []

        for item in items:
            if_env = item.get("if_env")
            if if_env and if_env in skip_if_envs:
                continue
            if_file = item.get("if_file")
            if if_file and if_file in skip_if_files:
                continue

            for env_name in (item.get("env") or {}).values():
                if env_name not in env_values:
                    # Include `=` and quotes to verify ansible byte-exact semantics
                    # (split on first `=`, no quote stripping, no trimming).
                    val = f'"dummy-{env_name}=part1=part2 "'
                    env_values[env_name] = val
                    all_dummies.append(val)
            for env_name in (item.get("optional_env") or {}).values():
                if env_name not in env_values:
                    val = f"opt-{env_name}=val"
                    env_values[env_name] = val
                    all_dummies.append(val)
            for fname in (item.get("files") or {}).values():
                if fname not in file_bytes:
                    raw = f"dummy-file-{fname}\nline2=keep-trailing-newline\n".encode("utf-8")
                    file_bytes[fname] = raw
                    (sdir / fname).write_bytes(raw)
                    all_dummies.append(f"dummy-file-{fname}")

        env_lines = [
            "# leading comment",
            "",
            "   # indented comment with = sign",
            "   ",
        ]
        # Add a commented line for a real key to make sure comments are skipped.
        first_key = next(iter(env_values))
        env_lines.append(f"  # {first_key}=COMMENTED_OUT_SENTINEL")
        for k, v in sorted(env_values.items()):
            env_lines.append(f"{k}={v}")
        env_lines.append(f"# {first_key}=TRAILING_COMMENT_SENTINEL")
        (sdir / "secrets.env").write_text("\n".join(env_lines) + "\n", encoding="utf-8")

        return sdir, env_values, file_bytes, all_dummies

    def _sops_decrypt(self, path: Path, key_file: Path) -> dict:
        proc = subprocess.run(
            ["sops", "decrypt", "--output-type", "yaml", str(path)],
            capture_output=True,
            text=True,
            env=self._clean_env({"SOPS_AGE_KEY_FILE": str(key_file)}),
            check=True,
        )
        return yaml.safe_load(proc.stdout)

    def test_placeholder_and_recipient_count_refusal(self) -> None:
        repo, _, _ = self._make_temp_repo(with_real_keys=False)
        sdir = Path(tempfile.mkdtemp(prefix="empty-sdir-"))
        self.addCleanup(shutil.rmtree, sdir, True)
        (sdir / "secrets.env").write_text("", encoding="utf-8")

        res = self._run_cli(repo, "encrypt", "--secrets-dir", str(sdir))
        self.assertEqual(res.returncode, 2)
        self.assertIn("placeholder", res.stderr.lower())

        res_exp = self._run_cli(repo, "export-generated", "--kubeconfig", str(sdir / "none"))
        self.assertEqual(res_exp.returncode, 2)

        # Fewer than 2 real recipients must also exit 2.
        tmp_key = sdir / "one.agekey"
        pub1 = self._keygen(tmp_key)
        (repo / "secrets" / "recipients.txt").write_text(f"cluster {pub1}\n", encoding="utf-8")
        self.assertEqual(self._run_cli(repo, "sops-config").returncode, 0)
        res_one = self._run_cli(repo, "encrypt", "--secrets-dir", str(sdir))
        self.assertEqual(res_one.returncode, 2)
        self.assertIn("at least 2", res_one.stderr)

    def test_encrypt_roundtrip_idempotency_and_tamper(self) -> None:
        repo, key1, key2 = self._make_temp_repo(with_real_keys=True)
        assert key1 is not None and key2 is not None

        # Omit vishnefske-realm.json to verify if_file skipping.
        sdir, env_values, file_bytes, all_dummies = self._build_fake_secrets_dir(
            repo, skip_if_files={"vishnefske-realm.json"}
        )

        res = self._run_cli(repo, "encrypt", "--secrets-dir", str(sdir))
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertIn("skipped vishnefske/keycloak-realm (no vishnefske-realm.json)", res.stdout)
        self.assertIn("encrypted flux-system/cluster-vars", res.stdout)
        self.assertIn("encrypted vishnefske/gitea", res.stdout)
        self.assertFalse((repo / "secrets" / "vishnefske" / "keycloak-realm.sops.yaml").exists())

        # No dummy value may appear in stdout/stderr or any encrypted file.
        for dummy in all_dummies:
            self.assertNotIn(dummy, res.stdout)
            self.assertNotIn(dummy, res.stderr)

        enc_files = sorted((repo / "secrets").rglob("*.sops.yaml"))
        self.assertGreater(len(enc_files), 5)
        for p in enc_files:
            raw_text = p.read_text(encoding="utf-8")
            for dummy in all_dummies:
                self.assertNotIn(dummy, raw_text, f"plaintext leaked in {p}")
                b64 = base64.b64encode(dummy.encode("utf-8")).decode("ascii")
                self.assertNotIn(b64, raw_text, f"base64 plaintext leaked in {p}")

        # lint passes.
        lint_res = self._run_cli(repo, "lint")
        self.assertEqual(lint_res.returncode, 0, lint_res.stdout + lint_res.stderr)

        # kustomization.yaml resources match sorted *.sops.yaml.
        for ns in ("flux-system", "vishnefske"):
            ns_dir = repo / "secrets" / ns
            kdoc = yaml.safe_load((ns_dir / "kustomization.yaml").read_text(encoding="utf-8"))
            expected_files = sorted(f.name for f in ns_dir.glob("*.sops.yaml"))
            self.assertEqual(kdoc["resources"], expected_files)

        # Both keys decrypt every file, and decrypted data matches ansible semantics.
        plays = yaml.safe_load((repo / "ansible" / "cluster.yml").read_text(encoding="utf-8"))
        default_ns = plays[0]["vars"]["ns"]
        for item in plays[0]["vars"]["secrets"]:
            if item.get("if_file") == "vishnefske-realm.json":
                continue
            ns = item.get("namespace") or default_ns
            name = item["name"]
            p = repo / "secrets" / ns / f"{name}.sops.yaml"
            self.assertTrue(p.is_file(), f"missing {p}")
            dec1 = self._sops_decrypt(p, key1)
            dec2 = self._sops_decrypt(p, key2)
            self.assertEqual(dec1, dec2)
            self.assertEqual(dec1["apiVersion"], "v1")
            self.assertEqual(dec1["kind"], "Secret")
            self.assertEqual(dec1["type"], "Opaque")
            self.assertEqual(dec1["metadata"], {"name": name, "namespace": ns})
            for sk, env_name in (item.get("env") or {}).items():
                decoded = base64.b64decode(dec1["data"][sk]).decode("utf-8")
                self.assertEqual(decoded, env_values[env_name])
                self.assertNotIn("COMMENTED_OUT_SENTINEL", decoded)
            for sk, fname in (item.get("files") or {}).items():
                decoded_bytes = base64.b64decode(dec1["data"][sk])
                self.assertEqual(decoded_bytes, file_bytes[fname])
                self.assertTrue(decoded_bytes.endswith(b"\n"))

        # check --decrypt passes with key1 and prints no secret values.
        chk = self._run_cli(repo, "check", "--decrypt", env={"SOPS_AGE_KEY_FILE": str(key1)})
        self.assertEqual(chk.returncode, 0, chk.stdout + chk.stderr)
        self.assertIn("optional missing: vishnefske/keycloak-realm", chk.stdout)
        for dummy in all_dummies:
            self.assertNotIn(dummy, chk.stdout)
            self.assertNotIn(dummy, chk.stderr)

        # Re-running encrypt with key available leaves all files byte-identical.
        before = {p: p.read_bytes() for p in enc_files}
        res2 = self._run_cli(
            repo,
            "encrypt",
            "--secrets-dir",
            str(sdir),
            env={"SOPS_AGE_KEY_FILE": str(key1)},
        )
        self.assertEqual(res2.returncode, 0, res2.stderr)
        self.assertIn("unchanged vishnefske/gitea", res2.stdout)
        self.assertNotIn("encrypted ", res2.stdout)
        for p, orig in before.items():
            self.assertEqual(p.read_bytes(), orig, f"{p.name} was needlessly re-encrypted")

        # Tampering with ciphertext must fail `check --decrypt`.
        target = repo / "secrets" / "vishnefske" / "gitea.sops.yaml"
        doc = yaml.safe_load(target.read_text(encoding="utf-8"))
        first_data_key = next(iter(doc["data"]))
        val = doc["data"][first_data_key]
        # Flip a character in the tag/data inside ENC[AES256_GCM,...]
        marker = "data:"
        idx = val.index(marker) + len(marker)
        flipped = "B" if val[idx] != "B" else "C"
        doc["data"][first_data_key] = val[:idx] + flipped + val[idx + 1 :]
        target.write_text(yaml.safe_dump(doc, sort_keys=False, width=1 << 30), encoding="utf-8")

        tampered_chk = self._run_cli(
            repo, "check", "--decrypt", env={"SOPS_AGE_KEY_FILE": str(key1)}
        )
        self.assertEqual(tampered_chk.returncode, 1)
        self.assertIn("sops decrypt failed", tampered_chk.stdout)

    def test_lint_catches_violations(self) -> None:
        repo, _, _ = self._make_temp_repo(with_real_keys=True)
        self.assertEqual(self._run_cli(repo, "lint").returncode, 0)

        # 1. Plaintext Secret under apps/
        leak = repo / "apps" / "vishnefske" / "leak.yaml"
        leak.write_text(
            "apiVersion: v1\nkind: Secret\nmetadata:\n  name: leak\nstringData:\n  k: supersecret\n",
            encoding="utf-8",
        )
        res = self._run_cli(repo, "lint")
        self.assertEqual(res.returncode, 1)
        self.assertIn("apps/vishnefske/leak.yaml", res.stdout)
        self.assertNotIn("supersecret", res.stdout)
        leak.unlink()

        # 2. Unparseable YAML containing kind: Secret
        bad_yaml = repo / "apps" / "vishnefske" / "broken.yaml"
        bad_yaml.write_text("kind: Secret\n  bad: [unclosed\n", encoding="utf-8")
        res = self._run_cli(repo, "lint")
        self.assertEqual(res.returncode, 1)
        self.assertIn("apps/vishnefske/broken.yaml", res.stdout)
        bad_yaml.unlink()

        # 3. secretGenerator in kustomization.yaml
        kgen = repo / "apps" / "vishnefske" / "kustomization.yaml"
        kgen.write_text(
            "apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\n"
            "secretGenerator:\n  - name: bad\n    literals: [a=b]\n",
            encoding="utf-8",
        )
        res = self._run_cli(repo, "lint")
        self.assertEqual(res.returncode, 1)
        self.assertIn("secretGenerator", res.stdout)
        kgen.unlink()

        # 4. Non-sops file under secrets/
        stray = repo / "secrets" / "vishnefske" / "plaintext.yaml"
        stray.write_text("foo: bar\n", encoding="utf-8")
        res = self._run_cli(repo, "lint")
        self.assertEqual(res.returncode, 1)
        self.assertIn("secrets/vishnefske/plaintext.yaml", res.stdout)
        stray.unlink()

        # 5. Stale .sops.yaml
        orig_sops = (repo / ".sops.yaml").read_text(encoding="utf-8")
        (repo / ".sops.yaml").write_text("# stale\n", encoding="utf-8")
        res = self._run_cli(repo, "lint")
        self.assertEqual(res.returncode, 1)
        self.assertIn(".sops.yaml", res.stdout)
        chk_cfg = self._run_cli(repo, "sops-config", "--check")
        self.assertEqual(chk_cfg.returncode, 1)
        self.assertIn("---", chk_cfg.stdout)
        (repo / ".sops.yaml").write_text(orig_sops, encoding="utf-8")

        # 6. Stale kustomization.yaml
        kpath = repo / "secrets" / "vishnefske" / "kustomization.yaml"
        orig_k = kpath.read_text(encoding="utf-8")
        kpath.write_text(
            "apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\n"
            "resources:\n  - nonexistent.sops.yaml\n",
            encoding="utf-8",
        )
        res = self._run_cli(repo, "lint")
        self.assertEqual(res.returncode, 1)
        self.assertIn("secrets/vishnefske/kustomization.yaml", res.stdout)
        kpath.write_text(orig_k, encoding="utf-8")

        # Clean again.
        self.assertEqual(self._run_cli(repo, "lint").returncode, 0)

    def test_unsops_drops_sops_key(self) -> None:
        repo, _, _ = self._make_temp_repo(with_real_keys=False)
        stream = (
            "apiVersion: v1\n"
            "kind: Secret\n"
            "type: Opaque\n"
            "metadata:\n"
            "  name: s1\n"
            "  namespace: vishnefske\n"
            "data:\n"
            "  K: ENC[AES256_GCM,data:abc,iv:123,tag:456,type:str]\n"
            "sops:\n"
            "  mac: ENC[AES256_GCM,data:xyz]\n"
            "---\n"
            "apiVersion: v1\n"
            "kind: ConfigMap\n"
            "metadata:\n"
            "  name: cm1\n"
            "data:\n"
            "  hello: world\n"
        )
        res = self._run_cli(repo, "unsops", stdin=stream)
        self.assertEqual(res.returncode, 0, res.stderr)
        docs = list(yaml.safe_load_all(res.stdout))
        self.assertEqual(len(docs), 2)
        self.assertNotIn("sops", docs[0])
        self.assertEqual(docs[0]["metadata"]["name"], "s1")
        self.assertEqual(docs[1]["kind"], "ConfigMap")

        # Empty input stays empty.
        empty = self._run_cli(repo, "unsops", stdin="")
        self.assertEqual(empty.returncode, 0)
        self.assertEqual(empty.stdout, "")

    def test_export_generated_with_fake_kubectl(self) -> None:
        repo, key1, key2 = self._make_temp_repo(with_real_keys=True)
        assert key1 is not None and key2 is not None

        bin_dir = Path(tempfile.mkdtemp(prefix="fake-kubectl-"))
        self.addCleanup(shutil.rmtree, bin_dir, True)
        fake_kubeconfig = bin_dir / "kube.yaml"
        fake_kubeconfig.write_text("fake: true\n", encoding="utf-8")

        admin_obj = {
            "apiVersion": "v1",
            "kind": "Secret",
            "type": "Opaque",
            "metadata": {
                "name": "admin",
                "namespace": "vishnefske",
                "uid": "12345-should-be-dropped",
                "resourceVersion": "999",
                "creationTimestamp": "2026-01-01T00:00:00Z",
                "annotations": {"kubectl.kubernetes.io/last-applied-configuration": "drop-me"},
            },
            "data": {
                "SESSION_SECRET": base64.b64encode(b"fake-admin-session").decode("ascii"),
                "METRICS_TOKEN": base64.b64encode(b"fake-metrics-token").decode("ascii"),
            },
        }
        tls_obj = {
            "apiVersion": "v1",
            "kind": "Secret",
            "type": "kubernetes.io/tls",
            "metadata": {
                "name": "pubsub-tls",
                "namespace": "vishnefske",
                "resourceVersion": "1000",
            },
            "data": {
                "tls.crt": base64.b64encode(b"FAKE-CERT\n").decode("ascii"),
                "tls.key": base64.b64encode(b"FAKE-KEY\n").decode("ascii"),
                "ca.crt": base64.b64encode(b"FAKE-CA\n").decode("ascii"),
            },
        }
        fixtures = {"vishnefske/admin": admin_obj, "vishnefske/pubsub-tls": tls_obj}
        fixtures_path = bin_dir / "fixtures.json"
        fixtures_path.write_text(json.dumps(fixtures), encoding="utf-8")

        kubectl_script = bin_dir / "kubectl"
        kubectl_script.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            f"fixtures = json.loads(open({str(fixtures_path)!r}).read())\n"
            "args = sys.argv[1:]\n"
            "ns = args[args.index('-n') + 1]\n"
            "name = args[args.index('-n') + 2]\n"
            "key = f'{ns}/{name}'\n"
            "if key not in fixtures:\n"
            "    print(f'Error from server (NotFound): secrets \"{name}\" not found', file=sys.stderr)\n"
            "    sys.exit(1)\n"
            "print(json.dumps(fixtures[key]))\n",
            encoding="utf-8",
        )
        kubectl_script.chmod(kubectl_script.stat().st_mode | stat.S_IXUSR)

        env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
        res = self._run_cli(
            repo,
            "export-generated",
            "--kubeconfig",
            str(fake_kubeconfig),
            env=env,
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertIn("encrypted vishnefske/admin", res.stdout)
        self.assertIn("encrypted vishnefske/pubsub-tls", res.stdout)
        self.assertIn("not in cluster: vishnefske/pond", res.stdout)
        self.assertNotIn("fake-admin-session", res.stdout)
        self.assertNotIn("FAKE-KEY", res.stdout)

        # lint passes.
        lint_res = self._run_cli(repo, "lint")
        self.assertEqual(lint_res.returncode, 0, lint_res.stdout + lint_res.stderr)

        # Decrypted manifests keep only allowed fields and preserve type.
        admin_path = repo / "secrets" / "vishnefske" / "admin.sops.yaml"
        tls_path = repo / "secrets" / "vishnefske" / "pubsub-tls.sops.yaml"
        self.assertNotIn("fake-admin-session", admin_path.read_text(encoding="utf-8"))
        dec_admin = self._sops_decrypt(admin_path, key2)
        self.assertEqual(
            set(dec_admin.keys()), {"apiVersion", "kind", "type", "metadata", "data"}
        )
        self.assertEqual(dec_admin["metadata"], {"name": "admin", "namespace": "vishnefske"})
        self.assertEqual(
            base64.b64decode(dec_admin["data"]["SESSION_SECRET"]), b"fake-admin-session"
        )

        dec_tls = self._sops_decrypt(tls_path, key1)
        self.assertEqual(dec_tls["type"], "kubernetes.io/tls")
        self.assertEqual(base64.b64decode(dec_tls["data"]["tls.key"]), b"FAKE-KEY\n")

        # kustomization.yaml updated.
        kdoc = yaml.safe_load(
            (repo / "secrets" / "vishnefske" / "kustomization.yaml").read_text(encoding="utf-8")
        )
        self.assertEqual(kdoc["resources"], ["admin.sops.yaml", "pubsub-tls.sops.yaml"])

        # Second export with key available is a no-op.
        orig_admin = admin_path.read_bytes()
        env_with_key = dict(env, SOPS_AGE_KEY_FILE=str(key1))
        res2 = self._run_cli(
            repo,
            "export-generated",
            "--kubeconfig",
            str(fake_kubeconfig),
            env=env_with_key,
        )
        self.assertEqual(res2.returncode, 0, res2.stderr)
        self.assertIn("unchanged vishnefske/admin", res2.stdout)
        self.assertEqual(admin_path.read_bytes(), orig_admin)


if __name__ == "__main__":
    unittest.main()
