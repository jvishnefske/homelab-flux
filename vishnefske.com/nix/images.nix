# Every vishnefske.com service as a layered Docker image built from nixpkgs.
#
# Conventions for all images:
#   - name vishnefske/<name>, tag = git rev of this repo
#   - run as uid/gid 1000 ("app"); writable state only under the paths the
#     manifests mount (PVCs / emptyDirs), the image itself is read-only
#   - no shell entrypoint unless the service needs first-start setup
{ pkgs, tag, rev ? tag, src, middleware }:
let
  inherit (pkgs) lib dockerTools;

  nss = pkgs.fakeNss.override {
    extraPasswdLines = [ "app:x:1000:1000:app:/home/app:/bin/sh" ];
    extraGroupLines = [ "app:x:1000:" ];
  };

  mkImage = name: { contents ? [ ], config, extraCommands ? "" }:
    dockerTools.buildLayeredImage {
      name = "vishnefske/${name}";
      inherit tag;
      contents = [ nss pkgs.cacert ] ++ contents;
      # /tmp for everything; the manifests mount an emptyDir over it anyway.
      extraCommands = ''
        mkdir -p -m 1777 tmp
        mkdir -p home/app
        ${extraCommands}
      '';
      fakeRootCommands = "chown 1000:1000 home/app";
      config = {
        User = "1000:1000";
        Env = [ "HOME=/home/app" "SSL_CERT_FILE=/etc/ssl/certs/ca-bundle.crt" ] ++ (config.Env or [ ]);
        Labels = {
          "org.opencontainers.image.source" = "https://github.com/jvishnefske/homelab-flux";
          "org.opencontainers.image.revision" = rev;
          "org.opencontainers.image.title" = "vishnefske-${name}";
        } // (config.Labels or { });
      } // builtins.removeAttrs config [ "Env" "Labels" ];
    };

  script = name: file: pkgs.writeShellApplication {
    inherit name;
    text = builtins.readFile file;
    # The entrypoints pick their tools from the image's PATH.
    checkPhase = "";
  };

  # ------------------------------------------------------------ site
  www = builtins.path { path = src + "/www"; name = "vishnefske-www"; };

  # -------------------------------------------------------- pomodoro
  pomodoroApp = builtins.path { path = src + "/pomodoro/app"; name = "pomodoro-app"; };

  # ---------------------------------------------------------- admin
  adminApp = builtins.path { path = src + "/admin/app"; name = "admin-app"; };

  # mw-pki signs enrolment CSRs with the CA key on the TPM. Linked against
  # glibc: cryptoki dlopen()s the PKCS#11 module, which a static musl binary
  # cannot. The middleware flake's package if it has one, else built here
  # from its source (the cargo workspace, its Cargo.lock).
  mwPki = middleware.packages.${pkgs.stdenv.hostPlatform.system}.mw-pki or (pkgs.rustPlatform.buildRustPackage {
    pname = "mw-pki";
    version = (lib.importTOML "${middleware}/tools/mw-pki/Cargo.toml").package.version;
    src = middleware.outPath;
    cargoLock.lockFile = "${middleware}/Cargo.lock";
    cargoBuildFlags = [ "-p" "mw-pki" "--bin" "mw-pki" ];
    doCheck = false;
    meta.mainProgram = "mw-pki";
  });

  # tpm2-pkcs11 without FAPI and without abrmd: the esysdb store
  # (TPM2_PKCS11_STORE) on the kernel resource manager, /dev/tpmrm0.
  tpm2Pkcs11 = pkgs.tpm2-pkcs11-esapi;

  # ----------------------------------------------------------------- mesh
  # OpenSSL 3 configuration shared by mesh-haproxy and mesh-pki, so the two
  # images cannot drift: the default provider for hashes, EC and the chain,
  # pkcs11-provider for the one key that lives in the TPM. Modelled on
  # modules/edge-ca.nix in nixos-x86-squashfs, minus pkcs11-module-token-pin:
  # the PIN is a run-time mount, not a store path, and the key's pkcs11: URI
  # carries pin-source=file:... instead.
  meshOpensslConf = pkgs.writeText "mesh-openssl.cnf" ''
    openssl_conf = openssl_init
    [openssl_init]
    providers = provider_sect
    [provider_sect]
    default = default_sect
    pkcs11 = pkcs11_sect
    [default_sect]
    activate = 1
    [pkcs11_sect]
    module = ${pkgs.pkcs11-provider}/lib/ossl-modules/pkcs11.so
    pkcs11-module-path = ${tpm2Pkcs11}/lib/libtpm2_pkcs11.so
    activate = 1
  '';

  # TPM2_PKCS11_BACKEND/LOG_LEVEL silence the FAPI probe tpm2-pkcs11 makes on
  # every module load; esysdb (sqlite) is the only store the esapi build has.
  meshEnv = [
    "OPENSSL_CONF=${meshOpensslConf}"
    "PKCS11_MODULE=${tpm2Pkcs11}/lib/libtpm2_pkcs11.so"
    "TPM2_PKCS11_TCTI=device:/dev/tpmrm0"
    "TPM2_PKCS11_BACKEND=esysdb"
    "TPM2_PKCS11_LOG_LEVEL=0"
  ];

  # -------------------------------------------------------- keycloak
  # Build-time options are baked in with `kc.sh build`; `start --optimized`
  # then skips the slow augmentation on every start.
  keycloak = pkgs.keycloak.override {
    confFile = pkgs.writeText "keycloak.conf" ''
      db=postgres
      health-enabled=true
      cache=local
    '';
  };

  # --------------------------------------------------------- gerrit
  # OAuth login (Dex or Keycloak provider, picked by DEX_URL in the entrypoint). Not part of gerrit.war.
  gerritOauth = pkgs.fetchurl {
    url = "https://gerrit-ci.gerritforge.com/job/plugin-oauth-bazel-stable-3.13/1/artifact/bazel-bin/plugins/oauth/oauth.jar";
    hash = "sha256-k1f3PkOb0+k1WQp/QZljKUbOg24mqHUP3hb3JEzXtbk=";
  };
  gerritWar = "${pkgs.gerrit}/webapps/gerrit-${pkgs.gerrit.version}.war";

  base = with pkgs; [ bashInteractive coreutils ];
in
{
  site = mkImage "site" {
    contents = [ pkgs.static-web-server ];
    config = {
      Cmd = [ "static-web-server" "--port" "8080" "--root" "${www}" "--health" "true" ];
      ExposedPorts."8080/tcp" = { };
    };
  };

  pomodoro = mkImage "pomodoro" {
    contents = [ pkgs.nodejs-slim_22 ];
    config = {
      Cmd = [ "node" "${pomodoroApp}/server.js" ];
      Env = [ "PORT=8080" "DATA_DIR=/data" ];
      ExposedPorts."8080/tcp" = { };
    };
  };

  admin = mkImage "admin" {
    contents = [ pkgs.nodejs-slim_22 mwPki tpm2Pkcs11 ];
    config = {
      Cmd = [ "node" "${adminApp}/server.js" ];
      Env = [
        "PORT=8080"
        "DATA_DIR=/data"
        "MW_PKI_BIN=${lib.getExe mwPki}"
        "PKCS11_MODULE=${tpm2Pkcs11}/lib/libtpm2_pkcs11.so"
        "TPM2_PKCS11_TCTI=device:/dev/tpmrm0"
      ];
      ExposedPorts."8080/tcp" = { };
    };
  };

  postgres = mkImage "postgres" {
    contents = base ++ [ pkgs.postgresql_17 (script "postgres-entrypoint" ./postgres-entrypoint.sh) ];
    config = {
      Entrypoint = [ "postgres-entrypoint" ];
      Env = [ "PGDATA=/var/lib/postgresql/data/pgdata" ];
      ExposedPorts."5432/tcp" = { };
    };
  };

  keycloak = mkImage "keycloak" {
    contents = base ++ (with pkgs; [ gnugrep gnused findutils ]) ++ [
      keycloak (script "keycloak-entrypoint" ./keycloak-entrypoint.sh)
    ];
    config = {
      Entrypoint = [ "keycloak-entrypoint" ];
      Env = [ "KC_BUILD=${keycloak}" ];
      ExposedPorts = { "8080/tcp" = { }; "9000/tcp" = { }; };
    };
  };

  gitea = mkImage "gitea" {
    contents = base ++ [ pkgs.gitea pkgs.gitMinimal (script "gitea-entrypoint" ./gitea-entrypoint.sh) ];
    config = {
      Entrypoint = [ "gitea-entrypoint" ];
      Env = [ "GITEA_WORK_DIR=/data" "GITEA_CUSTOM=/data/custom" ];
      ExposedPorts."3000/tcp" = { };
    };
  };

  gerrit = mkImage "gerrit" {
    contents = base ++ (with pkgs; [ openjdk21_headless gitMinimal openssh gnugrep gnused findutils ])
      ++ [ (script "gerrit-entrypoint" ./gerrit-entrypoint.sh) ];
    config = {
      Entrypoint = [ "gerrit-entrypoint" ];
      Env = [
        # The JDK's bin/ entries are symlinks the image's /bin doesn't pick up.
        "PATH=/bin:${pkgs.openjdk21_headless}/bin"
        "GERRIT_WAR=${gerritWar}"
        "GERRIT_VERSION=${pkgs.gerrit.version}"
        "GERRIT_OAUTH_JAR=${gerritOauth}"
        "GERRIT_SITE=/var/gerrit"
      ];
      ExposedPorts."8080/tcp" = { };
    };
  };

  # The mesh's mTLS terminator. The router key is an RSA-2048 key generated
  # inside the Wyse's TPM and never extractable, so haproxy signs the
  # handshake through pkcs11-provider -> tpm2-pkcs11 -> /dev/tpmrm0. RSA-2048
  # because that Nuvoton TPM has no rsa3072/rsa4096 (tpm2_testparms); the
  # image itself is key-size agnostic, 2048 and 3072 were both proven. haproxy
  # must be >= 3.3 for `ssl-load-extra-files key` to accept a provider URI as
  # the key half of a `crt` file; this pin is 3.3.17, against OpenSSL 3.6.5
  # (not LibreSSL/AWS-LC, which have no provider API at all).
  mesh-haproxy = mkImage "mesh-haproxy" {
    contents = base ++ [ pkgs.haproxy pkgs.openssl.bin pkgs.openssl pkgs.pkcs11-provider tpm2Pkcs11 ];
    config = {
      # -db: foreground, no daemon fork, so the kubelet sees the real process.
      # The config is a ConfigMap mount: the ACLs and the backends are the
      # cluster's business, not the image's.
      Cmd = [ "haproxy" "-f" "/etc/mesh/haproxy/haproxy.cfg" "-db" ];
      Env = meshEnv;
      ExposedPorts."7447/tcp" = { };
    };
  };

  # What the mesh provisioning Job and the renew CronJob run. No entrypoint:
  # the script is a ConfigMap, so changing it does not mean a new image.
  # tpm2_ptool (creates the token and the key) comes from the *esapi* build's
  # bin output, the same 1.10.0 as the module this image loads -- mixing
  # tpm2-pkcs11 versions migrates the store's sqlite schema and locks the
  # host's own tooling out of it (homelab-flux apps/vishnefske/ADMIN-TPM.md).
  mesh-pki = mkImage "mesh-pki" {
    # gawk and opensc are the provisioning script's, not tpm2-pkcs11's:
    # `awk` splits ca.crt's first PEM block out, and `pkcs11-tool` is how the
    # script asks the *module* whether the token and the key already exist --
    # the one existence check that reads the same on a TPM and on SoftHSM, so
    # the offline test exercises the same code path (homelab-flux
    # apps/vishnefske/mesh/provision-test.sh).
    contents = base ++ (with pkgs; [ gawk gnugrep gnused diffutils kubectl opensc openssl.bin openssl pkcs11-provider ])
      ++ [ mwPki tpm2Pkcs11 tpm2Pkcs11.bin ];
    config = {
      Env = meshEnv ++ [ "MW_PKI_BIN=${lib.getExe mwPki}" ];
    };
  };

  nats = mkImage "nats" {
    contents = [ pkgs.nats-server ];
    config = {
      Cmd = [ "nats-server" "--config" "/etc/nats/nats-server.conf" ];
      ExposedPorts = { "4222/tcp" = { }; "8000/tcp" = { }; "8222/tcp" = { }; };
    };
  };
}
