# Publishing images to ghcr.io

    export GHCR_USER=jvishnefske GHCR_TOKEN=<PAT with write:packages>
    scripts/publish-image.sh site-image ghcr.io/jvishnefske/vishnefske-site
    # cosign: browser OIDC prompt, or COSIGN_KEY=cosign.key

Verify (keyless, from CI):

    cosign verify ghcr.io/jvishnefske/vishnefske-site@sha256:... \
      --certificate-identity-regexp '^https://github.com/jvishnefske/vishnefske.com/' \
      --certificate-oidc-issuer https://token.actions.githubusercontent.com

(Local keyless runs have the signer's own identity; local `COSIGN_KEY` runs use
`cosign verify --key cosign.pub`.)

Anonymous pull needs the package set Public once (GitHub > Packages > Package
settings > Change visibility). Otherwise use an imagePullSecret:
`kubectl create secret docker-registry ghcr --docker-server=ghcr.io --docker-username=... --docker-password=<PAT read:packages>`.
