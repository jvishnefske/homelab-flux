#!/usr/bin/env python3
"""Offline stand-ins for what kustomize-controller does, for CI and dry runs.

  flux-subst.py kustomizations DIR
      Print "name<TAB>path<TAB>substitute" for every Flux Kustomization in the
      YAML files under DIR (substitute is 1 when it has postBuild.substituteFrom).

  flux-subst.py generate DIR
      If DIR has no kustomization.yaml, write the one Flux would generate: every
      YAML file holding Kubernetes objects, and every subdirectory that has its
      own kustomization.yaml (other subdirectories are searched the same way).

  flux-subst.py objects
      Read a multi-document YAML stream, print \"Kind/name\" per object.

  flux-subst.py neverpull
      Read a multi-document YAML stream, print every distinct image of a
      container or initContainer with imagePullPolicy: Never ("image" per
      line). Those images exist only if the node preloaded them.

  flux-subst.py subst VARS_FILE < built.yaml > substituted.yaml
      Flux postBuild substitution, object by object. ${VAR} is replaced from
      VARS_FILE (KEY=value lines), ${VAR:=default} and ${VAR:-default} fall
      back to the default, $${VAR} is a literal ${VAR}, and an object
      annotated kustomize.toolkit.fluxcd.io/substitute: disabled is left as it
      is. A variable that is neither defined nor defaulted is an error here,
      although Flux (without strict mode) would quietly make it empty.
"""
import os
import re
import sys

import yaml

DISABLED = "kustomize.toolkit.fluxcd.io/substitute"
FLUX_KUSTOMIZE_GROUP = "kustomize.toolkit.fluxcd.io"  # apiVersion is <group>/<version>
VAR = re.compile(r"(\$?)\$\{([A-Za-z_]\w*)(?::?[=-]([^}]*))?\}", re.ASCII)
KUSTOMIZATION_FILES = ("kustomization.yaml", "kustomization.yml", "Kustomization")


def yaml_files(d):
    for root, _, files in os.walk(d):
        for f in sorted(files):
            if f.endswith((".yaml", ".yml")):
                yield os.path.join(root, f)


def kustomizations(d):
    for path in yaml_files(d):
        with open(path) as f:
            for doc in yaml.safe_load_all(f):
                group = str((doc or {}).get("apiVersion", "")).partition("/")[0]
                if (doc or {}).get("kind") == "Kustomization" and group == FLUX_KUSTOMIZE_GROUP:
                    spec = doc["spec"]
                    sub = 1 if spec.get("postBuild", {}).get("substituteFrom") else 0
                    print(f"{doc['metadata']['name']}\t{spec['path']}\t{sub}")


def is_object_file(path):
    with open(path) as f:
        docs = [d for d in yaml.safe_load_all(f) if d]
    return bool(docs) and all(isinstance(d, dict) and "apiVersion" in d and "kind" in d for d in docs)


def has_kustomization(d):
    return any(os.path.exists(os.path.join(d, k)) for k in KUSTOMIZATION_FILES)


def resources(d):
    out = []
    for e in sorted(os.listdir(d)):
        p = os.path.join(d, e)
        if os.path.isdir(p):
            if has_kustomization(p):
                out.append(e)
            else:
                out += [os.path.join(e, r) for r in resources(p)]
        elif e.endswith((".yaml", ".yml")) and is_object_file(p):
            out.append(e)
    return out


def generate(d):
    if has_kustomization(d):
        return
    k = {"apiVersion": "kustomize.config.k8s.io/v1beta1", "kind": "Kustomization", "resources": resources(d)}
    with open(os.path.join(d, KUSTOMIZATION_FILES[0]), "w") as f:
        yaml.safe_dump(k, f)


def read_vars(vars_file):
    variables = {}
    with open(vars_file) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#"):
                key, _, value = line.partition("=")
                variables[key] = value
    return variables


def replacer(variables, missing):
    """The re.sub callback for VAR; undefined names without a default go in missing."""

    def repl(m):
        if m.group(1):  # $${VAR}: escaped, a literal ${VAR}
            return m.group(0)[1:]
        name, default = m.group(2), m.group(3)
        if name in variables:
            return variables[name]
        if default is not None:
            return default
        missing.add(name)
        return ""

    return repl


def subst(vars_file):
    missing = set()
    repl = replacer(read_vars(vars_file), missing)
    docs = []
    for doc in yaml.safe_load_all(sys.stdin):
        if not doc:
            continue
        ann = (doc.get("metadata") or {}).get("annotations") or {}
        if ann.get(DISABLED) != "disabled":
            doc = yaml.safe_load(VAR.sub(repl, yaml.safe_dump(doc, width=1 << 30)))
        docs.append(doc)
    if missing:
        sys.exit(f"undefined substitution variables: {', '.join(sorted(missing))}")
    yaml.safe_dump_all(docs, sys.stdout, width=1 << 30)


def objects(_=None):
    for doc in yaml.safe_load_all(sys.stdin):
        if doc:
            print(f"{doc['kind']}/{doc['metadata']['name']}")


def containers(node):
    """Every container/initContainer mapping anywhere under node."""
    if isinstance(node, dict):
        for key in ("containers", "initContainers"):
            for c in node.get(key) or []:
                if isinstance(c, dict):
                    yield c
        for v in node.values():
            yield from containers(v)
    elif isinstance(node, list):
        for v in node:
            yield from containers(v)


def neverpull(_=None):
    images = set()
    for doc in yaml.safe_load_all(sys.stdin):
        for c in containers(doc):
            if c.get("imagePullPolicy") == "Never":
                images.add(c["image"])
    for image in sorted(images):
        print(image)


if __name__ == "__main__":
    if sys.argv[1:2] in (["objects"], ["neverpull"]) and len(sys.argv) == 2:
        {"objects": objects, "neverpull": neverpull}[sys.argv[1]]()
        sys.exit(0)
    if len(sys.argv) != 3 or sys.argv[1] not in ("kustomizations", "generate", "subst"):
        sys.exit(__doc__)
    {"kustomizations": kustomizations, "generate": generate, "subst": subst}[sys.argv[1]](sys.argv[2])
