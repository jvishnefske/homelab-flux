kubeconfig := env_var_or_default("KUBECONFIG", env_var("HOME") + "/.kube/homelab.yaml")
kubectl := "kubectl --kubeconfig " + kubeconfig + " -n vishnefske"

# Artifactory (hub.<SITE_HOST>) admin password, generated in-cluster.
artifactory-password:
    @{{kubectl}} get secret artifactory -o jsonpath='{.data.admin-password}' | base64 -d; echo

# Rerun the Job that creates the Artifactory Secret (if missing) and database.
artifactory-db:
    {{kubectl}} delete job artifactory-secrets --ignore-not-found
    flux --kubeconfig {{kubeconfig}} reconcile kustomization apps --with-source

# Rerun the Job that makes the admin console's Secrets and Keycloak clients
# (only what is missing; apps/vishnefske/admin-secrets.yaml).
admin-secrets:
    {{kubectl}} delete job admin-secrets --ignore-not-found
    flux --kubeconfig {{kubeconfig}} reconcile kustomization apps --with-source

# The Wyse's TPM token PIN into Secret admin (MW_PKI_PIN, for admin-tpm/),
# piped from the host: it is never written to a file here. WYSE: ssh target.
admin-tpm-pin wyse="j@192.168.1.143":
    ssh -o BatchMode=yes {{wyse}} sudo cat /persist/secrets/edge-ca.pin | tr -d '\n' | base64 -w0 \
      | sed 's/.*/{"data":{"MW_PKI_PIN":"&"}}/' \
      | {{kubectl}} patch secret admin --type merge --patch-file /dev/stdin >/dev/null
    @echo "Secret admin: MW_PKI_PIN set"

# What the `validate` PR check runs (kustomize, kubeconform, python3 + PyYAML, ansible).
validate:
    scripts/validate.sh

# The OCI artifact Flux is on, and the latest publish runs.
publish-status:
    flux --kubeconfig {{kubeconfig}} get sources oci -A
    gh run list --workflow publish.yml --limit 5
