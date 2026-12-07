#!/usr/bin/env bash
# Creates the client-certificate CA for /api (once). The CA private key goes to the macOS keychain
# (service wealth-suite-mtls-ca, base64 PEM) and never touches the disk outside a 700 temp dir;
# the CA certificate (public) is written to mtls/client-ca.pem (git-ignored: one CA per installation,
# deploy/deploy.sh sends it to the host).
# Rotating the CA (lost phone): delete the keychain item, rerun, reissue, redeploy.
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=scripts/lib/ui.sh
. scripts/lib/ui.sh
# same keychain service as deploy/ (only KEYCHAIN_SERVICE is read from it here)
# shellcheck source=/dev/null
[ ! -f deploy/env.local.sh ] || . deploy/env.local.sh
CA_SERVICE=${KEYCHAIN_SERVICE:-wealth-suite}-mtls-ca

if security find-generic-password -s "$CA_SERVICE" -a "$USER" >/dev/null 2>&1; then
  ko "a CA key already exists in the keychain ($CA_SERVICE); delete it first to rotate"
  exit 1
fi
tmp=$(mktemp -d)
chmod 700 "$tmp"
trap 'rm -rf "$tmp"' EXIT

cat >"$tmp/ext.cnf" <<'CNF'
[v3_ca]
basicConstraints = critical, CA:TRUE, pathlen:0
keyUsage = critical, keyCertSign, cRLSign
subjectKeyIdentifier = hash
CNF
openssl ecparam -name prime256v1 -genkey -noout -out "$tmp/ca.key"
openssl req -new -key "$tmp/ca.key" -subj "/CN=wealth-suite client CA" -out "$tmp/ca.csr"
openssl x509 -req -in "$tmp/ca.csr" -signkey "$tmp/ca.key" -days 3650 -sha256 \
  -extfile "$tmp/ext.cnf" -extensions v3_ca -out mtls/client-ca.pem 2>/dev/null
# security -i reads the command on stdin: the key never appears in argv (ps)
printf 'add-generic-password -s %s -a %s -l "wealth-suite mTLS CA key" -w %s\n' \
  "$CA_SERVICE" "$USER" "$(base64 <"$tmp/ca.key" | tr -d '\n')" | security -i >/dev/null
ok "CA key stored in keychain ($CA_SERVICE/$USER)"
ok "CA certificate: mtls/client-ca.pem (then deploy/deploy.sh)"
