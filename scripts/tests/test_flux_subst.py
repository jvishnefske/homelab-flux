"""Tests for scripts/flux-subst.py, the offline kustomize-controller stand-in."""

import io
import runpy
import sys
import textwrap

import pytest
import yaml

from helpers import SCRIPTS, load

fs = load("flux-subst.py", "flux_subst")

KS = textwrap.dedent(
    """\
    apiVersion: kustomize.toolkit.fluxcd.io/v1
    kind: Kustomization
    metadata: {name: apps}
    spec:
      path: ./apps
      postBuild:
        substituteFrom: [{kind: Secret, name: cluster-vars}]
    ---
    apiVersion: kustomize.toolkit.fluxcd.io/v1
    kind: Kustomization
    metadata: {name: infra}
    spec: {path: ./infrastructure}
    ---
    apiVersion: kustomize.config.k8s.io/v1beta1
    kind: Kustomization
    resources: [a.yaml]
    ---
    """
)

DEPLOYMENT = textwrap.dedent(
    """\
    apiVersion: apps/v1
    kind: Deployment
    metadata: {name: web}
    spec:
      template:
        spec:
          initContainers:
          - {name: init, image: busybox:1, imagePullPolicy: Never}
          containers:
          - {name: app, image: local/app:2, imagePullPolicy: Never}
          - {name: side, image: nginx:1, imagePullPolicy: IfNotPresent}
          - not-a-mapping
    ---
    apiVersion: batch/v1
    kind: CronJob
    metadata: {name: job}
    spec:
      jobTemplate:
        spec:
          template:
            spec:
              containers: [{name: c, image: local/app:2, imagePullPolicy: Never}]
    """
)


def run_cli(monkeypatch, *args, stdin=""):
    monkeypatch.setattr(sys, "argv", ["flux-subst.py", *args])
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    runpy.run_path(str(SCRIPTS / "flux-subst.py"), run_name="__main__")


def test_kustomizations_lists_flux_ones_only(tmp_path, capsys):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "ks.yaml").write_text(KS)
    (tmp_path / "notes.txt").write_text("kind: Kustomization")
    fs.kustomizations(str(tmp_path))
    assert capsys.readouterr().out == "apps\t./apps\t1\ninfra\t./infrastructure\t0\n"


def test_kustomizations_matches_the_api_group_exactly(tmp_path, capsys):
    # Only the group before the "/" counts: a look-alike group or a group that merely
    # contains Flux's is not a Flux Kustomization.
    (tmp_path / "ks.yaml").write_text(
        textwrap.dedent(
            """\
            apiVersion: example.com/kustomize.toolkit.fluxcd.io/v1
            kind: Kustomization
            metadata: {name: nested}
            spec: {path: ./nested}
            ---
            apiVersion: kustomize.toolkit.fluxcd.io.example.com/v1
            kind: Kustomization
            metadata: {name: lookalike}
            spec: {path: ./lookalike}
            ---
            apiVersion: kustomize.toolkit.fluxcd.io/v1beta2
            kind: Kustomization
            metadata: {name: flux}
            spec: {path: ./flux}
            """
        )
    )
    fs.kustomizations(str(tmp_path))
    assert capsys.readouterr().out == "flux\t./flux\t0\n"


def test_generate_writes_the_kustomization_flux_would(tmp_path):
    (tmp_path / "a.yaml").write_text("apiVersion: v1\nkind: ConfigMap\nmetadata: {name: a}\n")
    (tmp_path / "values.yaml").write_text("replicas: 2\n")
    (tmp_path / "empty.yml").write_text("---\n")
    (tmp_path / "README.md").write_text("docs\n")
    own = tmp_path / "own"
    own.mkdir()
    (own / "kustomization.yaml").write_text("resources: []\n")
    nested = tmp_path / "nested" / "deeper"
    nested.mkdir(parents=True)
    (nested / "svc.yml").write_text("apiVersion: v1\nkind: Service\nmetadata: {name: s}\n")

    fs.generate(str(tmp_path))

    generated = yaml.safe_load((tmp_path / "kustomization.yaml").read_text())
    assert generated == {
        "apiVersion": "kustomize.config.k8s.io/v1beta1",
        "kind": "Kustomization",
        "resources": ["a.yaml", "nested/deeper/svc.yml", "own"],
    }
    # A directory that already has one is left alone.
    (own / "kustomization.yaml").write_text("resources: [keep]\n")
    fs.generate(str(own))
    assert (own / "kustomization.yaml").read_text() == "resources: [keep]\n"


def test_objects_and_neverpull(monkeypatch, capsys):
    for command, stdin, out in (
        ("objects", DEPLOYMENT + "---\n", "Deployment/web\nCronJob/job\n"),
        ("neverpull", DEPLOYMENT, "busybox:1\nlocal/app:2\n"),
    ):
        with pytest.raises(SystemExit) as exit_info:
            run_cli(monkeypatch, command, stdin=stdin)
        assert exit_info.value.code == 0
        assert capsys.readouterr().out == out


def test_subst_replaces_defaults_escapes_and_skips_disabled(tmp_path, monkeypatch, capsys):
    variables = tmp_path / "vars.env"
    variables.write_text("# comment\n\nSITE_HOST=example.org\nEMPTY=\n")
    stream = textwrap.dedent(
        """\
        apiVersion: v1
        kind: ConfigMap
        metadata: {name: c}
        data:
          host: ${SITE_HOST}
          port: ${PORT:=8443}
          mode: ${MODE:-fast}
          empty: x${EMPTY}y
          literal: $${SITE_HOST}
        ---
        ---
        apiVersion: v1
        kind: ConfigMap
        metadata:
          name: raw
          annotations: {kustomize.toolkit.fluxcd.io/substitute: disabled}
        data: {keep: "${SITE_HOST}"}
        """
    )
    run_cli(monkeypatch, "subst", str(variables), stdin=stream)
    first, second = yaml.safe_load_all(capsys.readouterr().out)
    assert first["data"] == {
        "host": "example.org",
        "port": 8443,
        "mode": "fast",
        "empty": "xy",
        "literal": "${SITE_HOST}",
    }
    assert second["data"] == {"keep": "${SITE_HOST}"}


def test_subst_rejects_undefined_variables(tmp_path, monkeypatch):
    variables = tmp_path / "vars.env"
    variables.write_text("A=1\n")
    stream = "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: c}\ndata: {x: '${B}${C}${A}'}\n"
    with pytest.raises(SystemExit) as exit_info:
        run_cli(monkeypatch, "subst", str(variables), stdin=stream)
    assert exit_info.value.code == "undefined substitution variables: B, C"


def test_cli_dispatch_and_usage(tmp_path, monkeypatch, capsys):
    (tmp_path / "ks.yaml").write_text(KS)
    run_cli(monkeypatch, "kustomizations", str(tmp_path))
    assert capsys.readouterr().out.startswith("apps\t./apps\t1\n")
    for argv in ([], ["objects", "extra"], ["unknown", "x"]):
        with pytest.raises(SystemExit) as exit_info:
            run_cli(monkeypatch, *argv)
        assert exit_info.value.code == fs.__doc__
