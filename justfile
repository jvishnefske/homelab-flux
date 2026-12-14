kubeconfig := env_var_or_default("KUBECONFIG", env_var("HOME") + "/.kube/homelab.yaml")
kubectl := "kubectl --kubeconfig " + kubeconfig + " -n vishnefske"

# Rerun the Job that makes the admin console's Secrets and Keycloak clients
# (only what is missing; apps/vishnefske/admin-secrets.yaml).
admin-secrets:
    {{kubectl}} delete job admin-secrets --ignore-not-found
    flux --kubeconfig {{kubeconfig}} reconcile kustomization apps --with-source

# Rerun the Job that makes equus-express's Secret, Keycloak client and the
# express-admins group (only what is missing; apps/vishnefske/express-secrets.yaml).
express-secrets:
    {{kubectl}} delete job express-secrets --ignore-not-found
    flux --kubeconfig {{kubeconfig}} reconcile kustomization apps --with-source

# Rerun the Job that makes fbot-stream's Secret and Keycloak client (only what
# is missing; apps/vishnefske/fbot-stream-secrets.yaml).
fbot-stream-secrets:
    {{kubectl}} delete job fbot-stream-secrets --ignore-not-found
    flux --kubeconfig {{kubeconfig}} reconcile kustomization apps --with-source

# Rerun the Job that makes Guacamole's Keycloak client, its role
# guacamole:owner on the owner, and Secret guacamole (only what is missing;
# apps/vishnefske/guacamole-secrets.yaml).
guacamole-secrets:
    {{kubectl}} delete job guacamole-secrets --ignore-not-found
    flux --kubeconfig {{kubeconfig}} reconcile kustomization apps --with-source

# Rerun the Job that makes Guacamole's database, keeps the owner its only user
# and syncs the connections from Secret guacamole-connections
# (apps/vishnefske/guacamole-db.yaml, GUACAMOLE.md). Run the playbook first
# when guacamole-connections.json changed.
guacamole-db:
    {{kubectl}} delete job guacamole-db --ignore-not-found
    flux --kubeconfig {{kubeconfig}} reconcile kustomization apps --with-source
    # The log either way: a failing Job retries for longer than the wait.
    -{{kubectl}} wait --for=condition=complete job/guacamole-db --timeout=3m
    {{kubectl}} logs job/guacamole-db

# The guacamole-db Job's SQL against a throwaway PostgreSQL 17 and
# Guacamole's schema (the CI job guacamole-db). Needs initdb/pg_ctl/psql and
# curl: `nix shell nixpkgs#postgresql_17 nixpkgs#curl`.
guacamole-db-test:
    apps/vishnefske/guacamole/db-test.sh

# (The passwordless browser flow, the passkey policy, registration off, and
# the Google identity provider if Secret google-oauth exists;
# apps/vishnefske/keycloak-config.yaml.)
# Rerun the Job that applies Keycloak's realm settings
keycloak-config:
    {{kubectl}} delete job keycloak-config --ignore-not-found
    flux --kubeconfig {{kubeconfig}} reconcile kustomization apps --with-source

# (The id may be called GOOGLE_OAUTH_CLIENT_ID or the misspelled
# GOOGEL_OAUTH_CLIENT_ID; no new file is written and no value is printed.)
# Google sign-in: pipe the OAuth client from ~/.env (or ENVFILE) into the cluster, then configure Keycloak
google-oauth envfile=(env_var("HOME") + "/.env"):
    #!/usr/bin/env bash
    set -euo pipefail
    get() { # the first of the names that the file defines, quotes stripped
      local n v
      for n in "$@"; do
        v=$(sed -n -E "s/^(export +)?${n}=//p" "{{envfile}}" | head -1 | sed -E "s/^[\"']//; s/[\"']\$//")
        [ -n "$v" ] && { printf '%s' "$v"; return; }
      done
    }
    id=$(get GOOGLE_OAUTH_CLIENT_ID GOOGEL_OAUTH_CLIENT_ID)
    secret=$(get GOOGLE_OAUTH_CLIENT_SECRET GOOGEL_OAUTH_CLIENT_SECRET)
    [ -n "$id" ] && [ -n "$secret" ] || { echo "no Google OAuth client id and secret in {{envfile}}" >&2; exit 1; }
    printf 'client-id=%s\nclient-secret=%s\n' "$id" "$secret" \
      | {{kubectl}} create secret generic google-oauth --from-env-file=/dev/stdin --dry-run=client -o yaml \
      | {{kubectl}} apply -f - >/dev/null
    echo "Secret google-oauth set (id ${#id} chars, secret ${#secret} chars)"
    just keycloak-config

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
