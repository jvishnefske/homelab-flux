#!/usr/bin/env python3
"""Manage SOPS + age encrypted Kubernetes Secrets under secrets/.

Subcommands:
  sops-config [--check]
      Generate .sops.yaml from secrets/recipients.txt (or check if up to date).
  encrypt [--secrets-dir DIR] [--only NAME ...]
      Encrypt Ansible-managed Secrets from SECRETS_DIR into secrets/<ns>/<name>.sops.yaml.
  export-generated [--kubeconfig PATH] [--only NAME ...]
      Export cluster-generated/hand-made Secrets via kubectl and encrypt them.
  check [--decrypt]
      Verify required Secrets exist, SECRETS.md documents all expected Secrets,
      lint passes, and (with --decrypt or SOPS_AGE_KEY_FILE) every file decrypts.
  lint
      Offline CI check: no plaintext Secrets outside secrets/, valid SOPS format,
      matching kustomization.yaml resources, up-to-date .sops.yaml.
  unsops
      Filter multi-document YAML on stdin, removing top-level `sops` from v1 Secrets.
"""
import argparse
import base64
import difflib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import yaml

GENERATED = [
    ("vishnefske", "admin"),
    ("vishnefske", "prometheus-scrape"),
    ("vishnefske", "express"),
    ("vishnefske", "fbot-stream"),
    ("vishnefske", "pond"),
    ("vishnefske", "mesh-router-pin"),
    ("vishnefske", "google-oauth"),
    ("vishnefske", "pubsub-tls"),
    ("vishnefske", "pubsub-users"),
    ("vishnefske", "zenohd-tls"),
]

SOPS_PATH_REGEX = r"(^|/)secrets/[^/]+/[^/]+\.sops\.yaml$"
SOPS_ENCRYPTED_REGEX = r"^(data|stringData)$"
ALLOWED_SOPS_SECRET_KEYS = frozenset(
    {"apiVersion", "kind", "metadata", "type", "data", "stringData", "immutable", "sops"}
)
AGE_RECIPIENT_RE = re.compile(r"^age1[0-9a-z]{20,}$")
FALLBACK_SECRET_RE = re.compile(r"^kind:\s*Secret\s*$", re.MULTILINE)
SOPS_ENC_PREFIX = "ENC[AES256_GCM,"
IGNORED_IN_SECRETS = frozenset({"README.md", ".gitkeep", "kustomization.yaml"})


def default_repo() -> Path:
    return Path(__file__).resolve().parent.parent


def parse_recipients(repo: Path) -> list[tuple[str, str]]:
    path = repo / "secrets" / "recipients.txt"
    if not path.is_file():
        raise FileNotFoundError(f"missing {path.relative_to(repo)}")
    recipients: list[tuple[str, str]] = []
    for lineno, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) != 2:
            raise ValueError(
                f"secrets/recipients.txt:{lineno}: expected '<label> <age public key>'"
            )
        recipients.append((parts[0], parts[1]))
    return recipients


def render_sops_config(recipients: list[tuple[str, str]]) -> str:
    keys = ",".join(key for _, key in recipients)
    return (
        "# Generated from secrets/recipients.txt by scripts/secrets.py sops-config.\n"
        "# Do not edit by hand; update secrets/recipients.txt and run `just secrets-recipients`.\n"
        "creation_rules:\n"
        f"  - path_regex: {SOPS_PATH_REGEX}\n"
        f"    encrypted_regex: {SOPS_ENCRYPTED_REGEX}\n"
        f"    age: {keys}\n"
    )


def ensure_real_recipients(repo: Path) -> list[tuple[str, str]]:
    try:
        recipients = parse_recipients(repo)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(2)
    if len(recipients) < 2:
        print(
            f"error: secrets/recipients.txt must have at least 2 recipients (found {len(recipients)})",
            file=sys.stderr,
        )
        sys.exit(2)
    for label, key in recipients:
        if "REPLACE" in key.upper() or not AGE_RECIPIENT_RE.match(key):
            print(
                f"error: secrets/recipients.txt recipient '{label}' is a placeholder or not a valid age public key",
                file=sys.stderr,
            )
            sys.exit(2)
    expected = render_sops_config(recipients)
    sops_yaml = repo / ".sops.yaml"
    if not sops_yaml.is_file() or sops_yaml.read_text(encoding="utf-8") != expected:
        print(
            "error: .sops.yaml is missing or out of date with secrets/recipients.txt; "
            "run `scripts/secrets.py sops-config` first",
            file=sys.stderr,
        )
        sys.exit(2)
    return recipients


def load_ansible_secrets(repo: Path) -> tuple[str, list[dict]]:
    cluster_yml = repo / "ansible" / "cluster.yml"
    plays = yaml.safe_load(cluster_yml.read_text(encoding="utf-8"))
    if not isinstance(plays, list) or not plays or not isinstance(plays[0], dict):
        raise ValueError("ansible/cluster.yml: expected a list of plays")
    play_vars = plays[0].get("vars")
    if not isinstance(play_vars, dict) or "ns" not in play_vars or "secrets" not in play_vars:
        raise ValueError("ansible/cluster.yml: missing vars.ns or vars.secrets")
    return str(play_vars["ns"]), list(play_vars["secrets"])


def parse_secrets_env(path: Path) -> dict[str, str]:
    if not path.is_file():
        raise FileNotFoundError(f"missing {path}")
    senv: dict[str, str] = {}
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if re.match(r"^\s*(#|$)", line):
            continue
        if "=" not in line:
            raise ValueError(f"{path.name}:{lineno}: expected KEY=value line")
        key, value = line.split("=", 1)
        senv[key] = value
    return senv


def sops_decrypt_yaml(path: Path) -> tuple[int, str, str]:
    proc = subprocess.run(
        ["sops", "decrypt", "--output-type", "yaml", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def sops_encrypt_yaml(repo: Path, rel_dest: Path, manifest: dict) -> str:
    plaintext = yaml.safe_dump(manifest, sort_keys=False, width=1 << 30)
    proc = subprocess.run(
        [
            "sops",
            "encrypt",
            "--filename-override",
            rel_dest.as_posix(),
            "--input-type",
            "yaml",
            "--output-type",
            "yaml",
            "/dev/stdin",
        ],
        input=plaintext,
        capture_output=True,
        text=True,
        cwd=str(repo),
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.strip() or f"sops encrypt exited {proc.returncode}"
        raise RuntimeError(f"sops encrypt failed for {rel_dest.as_posix()}: {err}")
    return proc.stdout


def encrypt_manifest(repo: Path, ns: str, name: str, manifest: dict) -> str:
    rel_dest = Path("secrets") / ns / f"{name}.sops.yaml"
    dest = repo / rel_dest
    if dest.exists():
        rc, stdout, _ = sops_decrypt_yaml(dest)
        if rc == 0:
            try:
                existing = yaml.safe_load(stdout)
            except yaml.YAMLError:
                existing = None
            if existing == manifest:
                return "unchanged"
    dest.parent.mkdir(parents=True, exist_ok=True)
    encrypted = sops_encrypt_yaml(repo, rel_dest, manifest)
    dest.write_text(encrypted, encoding="utf-8")
    return "encrypted"


def update_kustomization(ns_dir: Path) -> None:
    files = sorted(
        p.name for p in ns_dir.iterdir() if p.is_file() and p.name.endswith(".sops.yaml")
    )
    doc = {
        "apiVersion": "kustomize.config.k8s.io/v1beta1",
        "kind": "Kustomization",
        "resources": files,
    }
    (ns_dir / "kustomization.yaml").write_text(
        yaml.safe_dump(doc, sort_keys=False), encoding="utf-8"
    )


def matches_only(only: set[str] | None, ns: str, name: str) -> bool:
    if not only:
        return True
    return name in only or f"{ns}/{name}" in only


def validate_only(only: list[str] | None, known: list[tuple[str, str]]) -> set[str] | None:
    if not only:
        return None
    valid = {name for _, name in known} | {f"{ns}/{name}" for ns, name in known}
    unknown = [x for x in only if x not in valid]
    if unknown:
        print(f"error: unknown secret name(s) in --only: {', '.join(unknown)}", file=sys.stderr)
        sys.exit(1)
    return set(only)


def cmd_sops_config(repo: Path, args: argparse.Namespace) -> int:
    try:
        recipients = parse_recipients(repo)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    rendered = render_sops_config(recipients)
    sops_yaml = repo / ".sops.yaml"
    if args.check:
        current = sops_yaml.read_text(encoding="utf-8") if sops_yaml.is_file() else ""
        if current != rendered:
            diff = difflib.unified_diff(
                current.splitlines(keepends=True),
                rendered.splitlines(keepends=True),
                fromfile=".sops.yaml (current)",
                tofile=".sops.yaml (expected)",
            )
            sys.stdout.writelines(diff)
            return 1
        return 0
    sops_yaml.write_text(rendered, encoding="utf-8")
    return 0


def cmd_encrypt(repo: Path, args: argparse.Namespace) -> int:
    ensure_real_recipients(repo)
    secrets_dir = Path(
        args.secrets_dir
        or os.environ.get("SECRETS_DIR")
        or os.path.expanduser("~/backup/vishnefske-server/k8s-secrets")
    )
    default_ns, items = load_ansible_secrets(repo)
    known = [(str(item.get("namespace") or default_ns), str(item["name"])) for item in items]
    only = validate_only(args.only, known)

    try:
        senv = parse_secrets_env(secrets_dir / "secrets.env")
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    touched_dirs: set[Path] = set()
    for item in items:
        name = str(item["name"])
        ns = str(item.get("namespace") or default_ns)
        if not matches_only(only, ns, name):
            continue

        if_file = item.get("if_file")
        if if_file and not (secrets_dir / if_file).is_file():
            print(f"skipped {ns}/{name} (no {if_file})")
            continue

        if_env = item.get("if_env")
        if if_env and if_env not in senv:
            print(f"skipped {ns}/{name} (no {if_env})")
            continue

        data: dict[str, str] = {}
        for sk, env_name in (item.get("env") or {}).items():
            if env_name not in senv:
                print(
                    f"error: {ns}/{name}: missing required env key {env_name} (for Secret key {sk})",
                    file=sys.stderr,
                )
                return 1
            data[sk] = base64.b64encode(senv[env_name].encode("utf-8")).decode("ascii")

        for sk, env_name in (item.get("optional_env") or {}).items():
            if env_name in senv:
                data[sk] = base64.b64encode(senv[env_name].encode("utf-8")).decode("ascii")

        for sk, fname in (item.get("files") or {}).items():
            fpath = secrets_dir / fname
            if not fpath.is_file():
                print(
                    f"error: {ns}/{name}: missing file {fname} (for Secret key {sk})",
                    file=sys.stderr,
                )
                return 1
            data[sk] = base64.b64encode(fpath.read_bytes()).decode("ascii")

        manifest = {
            "apiVersion": "v1",
            "kind": "Secret",
            "type": "Opaque",
            "metadata": {"name": name, "namespace": ns},
            "data": {k: data[k] for k in sorted(data)},
        }
        try:
            status = encrypt_manifest(repo, ns, name, manifest)
        except RuntimeError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(f"{status} {ns}/{name}")
        touched_dirs.add(repo / "secrets" / ns)

    for ns_dir in sorted(touched_dirs):
        if ns_dir.is_dir():
            update_kustomization(ns_dir)
    return 0


def cmd_export_generated(repo: Path, args: argparse.Namespace) -> int:
    ensure_real_recipients(repo)
    kubeconfig = (
        args.kubeconfig
        or os.environ.get("KUBECONFIG")
        or os.path.expanduser("~/.kube/homelab.yaml")
    )
    only = validate_only(args.only, GENERATED)

    touched_dirs: set[Path] = set()
    for ns, name in GENERATED:
        if not matches_only(only, ns, name):
            continue
        try:
            proc = subprocess.run(
                [
                    "kubectl",
                    "--kubeconfig",
                    kubeconfig,
                    "get",
                    "secret",
                    "-n",
                    ns,
                    name,
                    "-o",
                    "json",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
        except FileNotFoundError:
            print("error: kubectl not found on PATH", file=sys.stderr)
            return 1
        if proc.returncode != 0:
            stderr_lower = proc.stderr.lower()
            if "notfound" in stderr_lower or "not found" in stderr_lower:
                print(f"not in cluster: {ns}/{name}")
                continue
            err = proc.stderr.strip() or f"kubectl exited {proc.returncode}"
            print(f"error: kubectl get secret -n {ns} {name}: {err}", file=sys.stderr)
            return 1

        try:
            obj = json.loads(proc.stdout)
        except json.JSONDecodeError:
            print(f"error: {ns}/{name}: kubectl returned invalid JSON", file=sys.stderr)
            return 1

        meta = obj.get("metadata") or {}
        raw_data = obj.get("data") or {}
        manifest = {
            "apiVersion": obj.get("apiVersion", "v1"),
            "kind": obj.get("kind", "Secret"),
            "type": obj.get("type", "Opaque"),
            "metadata": {
                "name": meta.get("name", name),
                "namespace": meta.get("namespace", ns),
            },
            "data": {k: raw_data[k] for k in sorted(raw_data)},
        }
        try:
            status = encrypt_manifest(repo, ns, name, manifest)
        except RuntimeError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(f"{status} {ns}/{name}")
        touched_dirs.add(repo / "secrets" / ns)

    for ns_dir in sorted(touched_dirs):
        if ns_dir.is_dir():
            update_kustomization(ns_dir)
    return 0


def lint_sops_file(repo: Path, path: Path) -> list[str]:
    problems: list[str] = []
    rel = path.relative_to(repo)
    rel_s = rel.as_posix()
    try:
        docs = [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d is not None]
    except (OSError, yaml.YAMLError):
        return [f"{rel_s}: invalid YAML"]

    if len(docs) != 1 or not isinstance(docs[0], dict):
        return [f"{rel_s}: must contain exactly one YAML mapping"]

    doc = docs[0]
    if doc.get("apiVersion") != "v1" or doc.get("kind") != "Secret":
        problems.append(f"{rel_s}: must be apiVersion v1, kind Secret")

    extra_keys = sorted(set(doc.keys()) - ALLOWED_SOPS_SECRET_KEYS)
    if extra_keys:
        problems.append(f"{rel_s}: disallowed top-level key(s): {', '.join(extra_keys)}")

    sops_meta = doc.get("sops")
    if not isinstance(sops_meta, dict):
        problems.append(f"{rel_s}: missing sops metadata block")
    else:
        mac = sops_meta.get("mac")
        if not isinstance(mac, str) or not mac:
            problems.append(f"{rel_s}: missing sops.mac")
        age_entries = sops_meta.get("age")
        if not isinstance(age_entries, list) or len(age_entries) == 0:
            problems.append(f"{rel_s}: missing or empty sops.age")

    for field in ("data", "stringData"):
        if field in doc and doc[field] is not None:
            if not isinstance(doc[field], dict):
                problems.append(f"{rel_s}: {field} must be a mapping")
            else:
                for key, val in doc[field].items():
                    if not isinstance(val, str) or not val.startswith(SOPS_ENC_PREFIX):
                        problems.append(f"{rel_s}: {field}.{key} is not SOPS-encrypted")

    meta = doc.get("metadata") if isinstance(doc.get("metadata"), dict) else {}
    name = meta.get("name")
    ns = meta.get("namespace")
    parts = rel.parts
    if len(parts) != 3 or parts[0] != "secrets" or parts[1] != ns or parts[2] != f"{name}.sops.yaml":
        problems.append(
            f"{rel_s}: metadata {ns}/{name} does not match path secrets/<namespace>/<name>.sops.yaml"
        )
    return problems


def run_lint(repo: Path) -> list[str]:
    problems: list[str] = []

    # (a) and (b) under any directory named `secrets`, and (d) outside `secrets/`
    for root, dirs, files in os.walk(repo):
        dirs[:] = sorted(d for d in dirs if d != ".git")
        root_path = Path(root)
        rel_root = root_path.relative_to(repo)
        in_secrets = "secrets" in rel_root.parts

        for fname in sorted(files):
            fpath = root_path / fname
            rel = fpath.relative_to(repo)
            rel_s = rel.as_posix()

            if in_secrets:
                if rel_s == "secrets/recipients.txt" or fname in IGNORED_IN_SECRETS:
                    continue
                if fname.endswith(".sops.yaml"):
                    problems.extend(lint_sops_file(repo, fpath))
                else:
                    problems.append(
                        f"{rel_s}: unexpected file under secrets/ (must be kustomization.yaml or *.sops.yaml)"
                    )
                continue

            # (d) outside secrets/
            if ".github" in rel.parts or rel_s == ".sops.yaml":
                continue
            if not (fname.endswith((".yaml", ".yml")) or fname == "Kustomization"):
                continue

            try:
                text = fpath.read_text(encoding="utf-8", errors="replace")
            except OSError:
                problems.append(f"{rel_s}: unreadable file")
                continue

            try:
                docs = list(yaml.safe_load_all(text))
            except yaml.YAMLError:
                if FALLBACK_SECRET_RE.search(text):
                    problems.append(f"{rel_s}: unparseable YAML matches kind: Secret")
                continue

            for doc in docs:
                if not isinstance(doc, dict):
                    continue
                if doc.get("kind") == "Secret" and (doc.get("data") or doc.get("stringData")):
                    problems.append(
                        f"{rel_s}: Secret with non-empty data/stringData outside secrets/"
                    )
                if fname in ("kustomization.yaml", "kustomization.yml", "Kustomization") and (
                    "secretGenerator" in doc
                ):
                    problems.append(f"{rel_s}: secretGenerator is forbidden")

    # (c) secrets/<ns>/kustomization.yaml resources == sorted *.sops.yaml
    secrets_root = repo / "secrets"
    if secrets_root.is_dir():
        for ns_dir in sorted(p for p in secrets_root.iterdir() if p.is_dir()):
            expected = sorted(
                p.name for p in ns_dir.iterdir() if p.is_file() and p.name.endswith(".sops.yaml")
            )
            kpath = ns_dir / "kustomization.yaml"
            rel_k = kpath.relative_to(repo).as_posix()
            if not kpath.is_file():
                problems.append(f"{rel_k}: missing kustomization.yaml")
                continue
            try:
                kdoc = yaml.safe_load(kpath.read_text(encoding="utf-8"))
            except (OSError, yaml.YAMLError):
                problems.append(f"{rel_k}: invalid YAML")
                continue
            resources = kdoc.get("resources") if isinstance(kdoc, dict) else None
            if resources != expected:
                problems.append(
                    f"{rel_k}: resources {resources!r} != sorted *.sops.yaml {expected!r}"
                )

    # (e) .sops.yaml matches secrets/recipients.txt
    try:
        recipients = parse_recipients(repo)
    except (OSError, ValueError) as exc:
        problems.append(f"secrets/recipients.txt: {exc}")
    else:
        expected_sops = render_sops_config(recipients)
        sops_yaml = repo / ".sops.yaml"
        current_sops = sops_yaml.read_text(encoding="utf-8") if sops_yaml.is_file() else ""
        if current_sops != expected_sops:
            problems.append(
                ".sops.yaml: out of date with secrets/recipients.txt (run scripts/secrets.py sops-config)"
            )

    return problems


def cmd_lint(repo: Path, _args: argparse.Namespace) -> int:
    problems = run_lint(repo)
    for problem in problems:
        print(problem)
    return 1 if problems else 0


def cmd_check(repo: Path, args: argparse.Namespace) -> int:
    problems = run_lint(repo)

    default_ns, ansible_items = load_ansible_secrets(repo)
    expected: list[tuple[str, str, bool]] = []
    for item in ansible_items:
        ns = str(item.get("namespace") or default_ns)
        name = str(item["name"])
        optional = ("if_file" in item) or ("if_env" in item)
        expected.append((ns, name, optional))
    for ns, name in GENERATED:
        expected.append((ns, name, True))

    secrets_md_path = repo / "apps" / "vishnefske" / "SECRETS.md"
    secrets_md = secrets_md_path.read_text(encoding="utf-8") if secrets_md_path.is_file() else ""

    for ns, name, optional in expected:
        enc_path = repo / "secrets" / ns / f"{name}.sops.yaml"
        if not enc_path.is_file():
            if optional:
                print(f"optional missing: {ns}/{name}")
            else:
                problems.append(f"missing required encrypted Secret: secrets/{ns}/{name}.sops.yaml")
        if f"`{name}`" not in secrets_md:
            problems.append(
                f"expected Secret `{name}` is not documented in apps/vishnefske/SECRETS.md"
            )

    do_decrypt = args.decrypt or bool(os.environ.get("SOPS_AGE_KEY_FILE"))
    if do_decrypt:
        secrets_root = repo / "secrets"
        if secrets_root.is_dir():
            for path in sorted(secrets_root.rglob("*.sops.yaml")):
                rel = path.relative_to(repo)
                rel_s = rel.as_posix()
                rc, stdout, stderr = sops_decrypt_yaml(path)
                if rc != 0:
                    err = stderr.strip().splitlines()[0] if stderr.strip() else f"exit {rc}"
                    problems.append(f"{rel_s}: sops decrypt failed: {err}")
                    continue
                try:
                    docs = [d for d in yaml.safe_load_all(stdout) if d is not None]
                except yaml.YAMLError:
                    problems.append(f"{rel_s}: decrypted output is not valid YAML")
                    continue
                if len(docs) != 1 or not isinstance(docs[0], dict):
                    problems.append(f"{rel_s}: decrypted output is not a single YAML mapping")
                    continue
                doc = docs[0]
                meta = doc.get("metadata") if isinstance(doc.get("metadata"), dict) else {}
                name = meta.get("name")
                ns = meta.get("namespace")
                parts = rel.parts
                if doc.get("apiVersion") != "v1" or doc.get("kind") != "Secret":
                    problems.append(f"{rel_s}: decrypted object is not a v1 Secret")
                elif (
                    len(parts) != 3
                    or parts[0] != "secrets"
                    or parts[1] != ns
                    or parts[2] != f"{name}.sops.yaml"
                ):
                    problems.append(
                        f"{rel_s}: decrypted Secret {ns}/{name} does not match path"
                    )

    for problem in problems:
        print(problem)
    return 1 if problems else 0


def cmd_unsops(_repo: Path, _args: argparse.Namespace) -> int:
    docs = []
    for doc in yaml.safe_load_all(sys.stdin):
        if doc is None:
            continue
        if (
            isinstance(doc, dict)
            and doc.get("apiVersion") == "v1"
            and doc.get("kind") == "Secret"
        ):
            doc.pop("sops", None)
        docs.append(doc)
    if docs:
        yaml.safe_dump_all(docs, sys.stdout, sort_keys=False, width=1 << 30)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="SOPS + age Secret management tooling")
    parser.add_argument(
        "--repo",
        type=Path,
        default=default_repo(),
        help="Path to the repository root (default: repo containing this script)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_cfg = sub.add_parser("sops-config", help="Generate or check .sops.yaml from recipients.txt")
    p_cfg.add_argument("--check", action="store_true", help="Exit 1 with diff if out of date")
    p_cfg.set_defaults(func=cmd_sops_config)

    p_enc = sub.add_parser("encrypt", help="Encrypt Ansible-managed Secrets from SECRETS_DIR")
    p_enc.add_argument("--secrets-dir", help="Path to plaintext secrets directory")
    p_enc.add_argument(
        "--only",
        nargs="+",
        action="extend",
        help="Encrypt only the named Secret(s)",
    )
    p_enc.set_defaults(func=cmd_encrypt)

    p_exp = sub.add_parser(
        "export-generated",
        help="Export and encrypt cluster-generated Secrets via kubectl",
    )
    p_exp.add_argument("--kubeconfig", help="Path to kubeconfig")
    p_exp.add_argument(
        "--only",
        nargs="+",
        action="extend",
        help="Export only the named Secret(s)",
    )
    p_exp.set_defaults(func=cmd_export_generated)

    p_chk = sub.add_parser("check", help="Check encrypted Secrets, docs, lint, and optional decrypt")
    p_chk.add_argument(
        "--decrypt",
        action="store_true",
        help="Decrypt every *.sops.yaml and verify v1 Secret metadata",
    )
    p_chk.set_defaults(func=cmd_check)

    p_lint = sub.add_parser("lint", help="Offline CI lint for SOPS encryption and plaintext Secrets")
    p_lint.set_defaults(func=cmd_lint)

    p_unsops = sub.add_parser("unsops", help="Strip top-level `sops` key from v1 Secrets on stdin")
    p_unsops.set_defaults(func=cmd_unsops)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args.repo.resolve(), args)


if __name__ == "__main__":
    sys.exit(main())
