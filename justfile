kubeconfig := env_var_or_default("KUBECONFIG", env_var("HOME") + "/.kube/homelab.yaml")
kubectl := "kubectl --kubeconfig " + kubeconfig + " -n vishnefske"

# Rerun the Jobs that make Dex's client secrets and the admin console's Secrets
# (only what is missing; apps/vishnefske/admin-secrets.yaml).
admin-secrets:
    {{kubectl}} delete job dex-secrets admin-secrets --ignore-not-found
    flux --kubeconfig {{kubeconfig}} reconcile kustomization apps --with-source

# Rerun the Job that makes equus-express's Secret (only what is missing; apps/vishnefske/express-secrets.yaml).
express-secrets:
    {{kubectl}} delete job express-secrets --ignore-not-found
    flux --kubeconfig {{kubeconfig}} reconcile kustomization apps --with-source

# Rerun the Job that makes fbot-stream's Secret (only what
# is missing; apps/vishnefske/fbot-stream-secrets.yaml).
fbot-stream-secrets:
    {{kubectl}} delete job fbot-stream-secrets --ignore-not-found
    flux --kubeconfig {{kubeconfig}} reconcile kustomization apps --with-source

# Rerun the Job that makes Secret pond (only what is missing;
# apps/vishnefske/pond-secrets.yaml).
pond-secrets:
    {{kubectl}} delete job pond-secrets --ignore-not-found
    flux --kubeconfig {{kubeconfig}} reconcile kustomization apps --with-source

# Rerun the Job that makes Pond's database, keeps the owner its only user
# and syncs the connections from Secret pond-connections
# (apps/vishnefske/pond-db.yaml, POND.md). Run the playbook first
# when pond-connections.json changed.
pond-db:
    {{kubectl}} delete job pond-db --ignore-not-found
    flux --kubeconfig {{kubeconfig}} reconcile kustomization apps --with-source
    # The log either way: a failing Job retries for longer than the wait.
    -{{kubectl}} wait --for=condition=complete job/pond-db --timeout=3m
    {{kubectl}} logs job/pond-db

# The pond-db Job's SQL against a throwaway PostgreSQL 17 and
# Guacamole's schema (the CI job pond-db). Needs initdb/pg_ctl/psql and
# curl: `nix shell nixpkgs#postgresql_17 nixpkgs#curl`.
pond-db-test:
    apps/vishnefske/pond/db-test.sh

# The Wyse's TPM token PIN into Secret admin (MW_PKI_PIN, for admin-tpm/),
# piped from the host: it is never written to a file here. WYSE: ssh target.
admin-tpm-pin wyse="j@192.168.1.143":
    ssh -o BatchMode=yes {{wyse}} sudo cat /persist/secrets/edge-ca.pin | tr -d '\n' | base64 -w0 \
      | sed 's/.*/{"data":{"MW_PKI_PIN":"&"}}/' \
      | {{kubectl}} patch secret admin --type merge --patch-file /dev/stdin >/dev/null
    @echo "Secret admin: MW_PKI_PIN set"

# What the `validate` PR check runs (kustomize, kubeconform, shellcheck,
# python3 + PyYAML, ansible).
validate:
    scripts/validate.sh

# The other PR check: the mesh router's provisioning script against SoftHSM2
# instead of the Wyse's TPM. Needs openssl with pkcs11-provider, softhsm2 and
# pkcs11-tool (`nix shell nixpkgs#{openssl,softhsm,opensc,pkcs11-provider}`).
mesh-provision-test:
    apps/vishnefske/mesh/provision-test.sh

# Rerun the Job that issues the mesh router's certificate (MESH.md). Before
# the root ceremony it logs "waiting for the root ceremony" and exits 0.
mesh-pki:
    {{kubectl}} delete job mesh-pki --ignore-not-found
    flux --kubeconfig {{kubeconfig}} reconcile kustomization apps --with-source
    {{kubectl}} logs job/mesh-pki --follow

# The OCI artifact Flux is on, and the latest publish runs.
publish-status:
    flux --kubeconfig {{kubeconfig}} get sources oci -A
    gh run list --workflow publish.yml --limit 5

# dex.yaml's config run for real against the Dex binary it pins (mock
# connector instead of GitHub; apps/vishnefske/dex-test.py, CI job dex).
# Needs python3 with PyYAML and crane, or DEX_BIN pointing at a dex binary.
# It also logs in to the pinned pomodoro and gerrit images: under docker if
# its daemon runs, else from a crane export in a user namespace (port 8080
# must be free for Gerrit; about two minutes).
dex-test:
    python3 apps/vishnefske/dex-test.py
