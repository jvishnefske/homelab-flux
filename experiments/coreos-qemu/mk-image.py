#!/usr/bin/env python3
"""Build a docker-archive tar of a tiny static HTTP server (busybox httpd).

  mk-image.py BUSYBOX OUT.tar NAME:TAG

The edge's `site` Deployment runs vishnefske/site:<rev> with imagePullPolicy
Never: a Nix-built image preloaded on the real node, published nowhere. A
Fedora CoreOS node has no such image, so this builds a stand-in that satisfies
the Deployment's contract (uid 1000, :8080, GET /health, read-only rootfs) and
k3s imports it from its images directory. Test fixture only.
"""
import hashlib
import io
import json
import sys
import tarfile


def add(tf, name, data, mode, kind=tarfile.REGTYPE):
    ti = tarfile.TarInfo(name)
    ti.size = len(data)
    ti.mode = mode
    ti.type = kind
    ti.mtime = 0  # reproducible
    tf.addfile(ti, io.BytesIO(data))


def main(busybox, out, ref):
    layer = io.BytesIO()
    with tarfile.open(fileobj=layer, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for d in ("bin", "www"):
            ti = tarfile.TarInfo(d)
            ti.type = tarfile.DIRTYPE
            ti.mode = 0o755
            tf.addfile(ti)
        with open(busybox, "rb") as f:
            add(tf, "bin/busybox", f.read(), 0o755)
        add(tf, "www/health", b"ok\n", 0o644)
        add(tf, "www/index.html", b"homelab-edge stand-in site (coreos-qemu experiment)\n", 0o644)
    layer_bytes = layer.getvalue()
    diff_id = "sha256:" + hashlib.sha256(layer_bytes).hexdigest()
    config = json.dumps({
        "architecture": "amd64",
        "os": "linux",
        "config": {
            "User": "1000",
            "Entrypoint": ["/bin/busybox", "httpd", "-f", "-p", "8080", "-h", "/www"],
            "ExposedPorts": {"8080/tcp": {}},
        },
        "rootfs": {"type": "layers", "diff_ids": [diff_id]},
    }).encode()
    manifest = json.dumps([{
        "Config": "config.json",
        "RepoTags": [ref],
        "Layers": ["layer.tar"],
    }]).encode()
    with tarfile.open(out, "w") as tf:
        add(tf, "config.json", config, 0o644)
        add(tf, "layer.tar", layer_bytes, 0o644)
        add(tf, "manifest.json", manifest, 0o644)


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    main(*sys.argv[1:])
