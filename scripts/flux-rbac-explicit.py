#!/usr/bin/env python3
"""Explicit RBAC lists for the Flux ClusterRoles in gotk-components.yaml.

`flux install --export` writes ClusterRoles whose rules for the Flux API groups
grant resources '*' (and, for the controllers, verbs '*'). This script
replaces each such wildcard with the explicit list it stands for, so that the
roles grant the same access without a wildcard (SonarCloud kubernetes:S6867):

  * resources '*' becomes every Flux custom resource of the rule's API group,
    each with its /status and /finalizers subresources. The resource names
    are the plurals of the CRDs in the file plus UPSTREAM_PLURALS, the CRDs
    of the Flux release in the file header, so that a component installed
    later (image automation, source-watcher) keeps its access;
  * verbs '*' becomes every verb a Kubernetes API request on a resource can
    have (ALL_VERBS);
  * a rule naming several API groups is split into one rule per group, so
    that a resource name is never granted in a group it does not belong to.

Only the rules section of each ClusterRole changes; the rest of the file is
left byte for byte as flux wrote it.

  flux-rbac-explicit.py write FILE   rewrite FILE in place (idempotent)
  flux-rbac-explicit.py check FILE   exit 1 if FILE still has a wildcard in a
                                     ClusterRole rule for a Flux group, or a
                                     role misses a Flux resource
"""
import sys

import yaml

FLUX_VERSION = "v2.9.5"

# The CRDs of every Flux component at FLUX_VERSION, by API group: the
# CustomResourceDefinitions in
# https://github.com/fluxcd/flux2/releases/download/v2.9.5/install.yaml
UPSTREAM_PLURALS = {
    "source.toolkit.fluxcd.io": [
        "buckets",
        "externalartifacts",
        "gitrepositories",
        "helmcharts",
        "helmrepositories",
        "ocirepositories",
    ],
    "kustomize.toolkit.fluxcd.io": ["kustomizations"],
    "helm.toolkit.fluxcd.io": ["helmreleases"],
    "notification.toolkit.fluxcd.io": ["alerts", "providers", "receivers"],
    "image.toolkit.fluxcd.io": [
        "imagepolicies",
        "imagerepositories",
        "imageupdateautomations",
    ],
    "source.extensions.fluxcd.io": ["artifactgenerators"],
}

SUBRESOURCES = ("finalizers", "status")

# What verbs '*' allows on a resource: every verb of a resource request.
ALL_VERBS = [
    "get",
    "list",
    "watch",
    "create",
    "update",
    "patch",
    "delete",
    "deletecollection",
]

WILDCARD = "*"
API_GROUPS, RESOURCES, VERBS = "apiGroups", "resources", "verbs"
NOTE = [
    "# RBAC: the Flux ClusterRoles' wildcard resources and verbs were replaced",
    "# with explicit lists by scripts/flux-rbac-explicit.py (same access, no",
    "# wildcard). After regenerating this file with `flux install --export`, run",
    "# `scripts/flux-rbac-explicit.py write` on it again; validate.sh checks it.",
]
HEADER_MARK = "# Components:"
RULE_KEYS = (API_GROUPS, RESOURCES, "resourceNames", "nonResourceURLs", VERBS)


def documents(text):
    """Split a YAML stream into documents, each a list of lines with its ---."""
    docs, cur = [], []
    for line in text.splitlines():
        if line == "---" and cur:
            docs.append(cur)
            cur = []
        cur.append(line)
    if cur:
        docs.append(cur)
    return docs


def parse(lines):
    return yaml.safe_load("\n".join(lines))


def flux_plurals(docs):
    """Resource plurals by Flux API group: UPSTREAM_PLURALS plus the file's CRDs."""
    plurals = {g: set(p) for g, p in UPSTREAM_PLURALS.items()}
    for lines in docs:
        doc = parse(lines)
        if isinstance(doc, dict) and doc.get("kind") == "CustomResourceDefinition":
            spec = doc["spec"]
            plurals.setdefault(spec["group"], set()).add(spec["names"]["plural"])
    return plurals


def resources_for(plurals):
    out = []
    for plural in sorted(plurals):
        out.append(plural)
        out.extend(f"{plural}/{sub}" for sub in SUBRESOURCES)
    return out


def explicit_rules(rules, plurals):
    """The rules with every wildcard for a Flux group replaced; raise on others."""
    out = []
    for rule in rules:
        groups = rule.get(API_GROUPS) or []
        wild = WILDCARD in (rule.get(RESOURCES) or [])
        if wild and not all(g in plurals for g in groups):
            raise ValueError(f"resources '*' for groups {groups} that are not Flux's")
        verbs = ALL_VERBS if WILDCARD in (rule.get(VERBS) or []) else rule[VERBS]
        if not wild:
            out.append({**rule, VERBS: list(verbs)})
            continue
        for group in groups:
            new = dict(rule)
            new.update({API_GROUPS: [group], RESOURCES: resources_for(plurals[group]),
                        VERBS: list(verbs)})
            out.append(new)
    return out


def scalar(value):
    if value == "":
        return '""'
    if value == WILDCARD:
        return "'*'"
    return value


def emit_rules(rules):
    lines = ["rules:"]
    for rule in rules:
        prefix = "- "
        for key in RULE_KEYS:
            if key not in rule:
                continue
            lines.append(f"{prefix}{key}:")
            lines.extend(f"  - {scalar(v)}" for v in rule[key])
            prefix = "  "
    return lines


def rewrite_role(lines, plurals):
    """The ClusterRole document with its rules section regenerated."""
    start = lines.index("rules:")
    end = start + 1
    while end < len(lines) and (lines[end].startswith((" ", "-")) or not lines[end]):
        end += 1
    rules = explicit_rules(parse(lines)["rules"], plurals)
    return lines[:start] + emit_rules(rules) + lines[end:]


def is_role(lines):
    doc = parse(lines)
    return isinstance(doc, dict) and doc.get("kind") == "ClusterRole"


def add_note(lines):
    if NOTE[0] in lines:
        return lines
    at = next((i for i, line in enumerate(lines) if line.startswith(HEADER_MARK)), None)
    if at is None:
        raise ValueError(f"no '{HEADER_MARK}' line in the file header")
    return lines[: at + 1] + NOTE + lines[at + 1:]


def write(path):
    with open(path, encoding="utf-8") as f:
        docs = documents(f.read())
    plurals = flux_plurals(docs)
    docs = [rewrite_role(d, plurals) if is_role(d) else d for d in docs]
    docs[0] = add_note(docs[0])
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(line for d in docs for line in d) + "\n")


def role_problems(name, rules, plurals):
    problems, granted = [], {}
    for rule in rules:
        for key in (RESOURCES, VERBS):
            if WILDCARD in (rule.get(key) or []):
                problems.append(f"ClusterRole {name}: {key} '*' for {rule.get('apiGroups')}")
        resources = rule.get(RESOURCES) or []
        for group in rule.get(API_GROUPS) or []:
            if group in plurals:
                # A wildcard is reported above; it misses no resource.
                full = resources_for(plurals[group]) if WILDCARD in resources else resources
                granted.setdefault(group, set()).update(full)
    for group, have in sorted(granted.items()):
        missing = sorted(set(resources_for(plurals[group])) - have)
        if missing:
            problems.append(f"ClusterRole {name}: {group} lacks {', '.join(missing)}")
    return problems


def check(path):
    with open(path, encoding="utf-8") as f:
        text = f.read()
    docs = documents(text)
    plurals = flux_plurals(docs)
    problems = [] if NOTE[0] in text else ["the header lacks the RBAC note"]
    roles = 0
    for lines in docs:
        if is_role(lines):
            doc = parse(lines)
            roles += 1
            problems += role_problems(doc["metadata"]["name"], doc["rules"], plurals)
    if roles == 0:
        problems.append("no ClusterRole found, which means this check stopped working")
    for p in problems:
        print("   " + p)
    if problems:
        print(f"   run: scripts/flux-rbac-explicit.py write {path}")
    return 1 if problems else 0


def main(argv):
    if len(argv) != 3 or argv[1] not in ("write", "check"):
        sys.exit(__doc__)
    if argv[1] == "write":
        write(argv[2])
        return 0
    return check(argv[2])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
