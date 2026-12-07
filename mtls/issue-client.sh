#!/usr/bin/env bash
# Issues a client certificate (2 years) for one device and packs it as a .p12 for the iPhone app.
#   mtls/issue-client.sh <device-name> <output-dir>
# The .p12 password is random and stored in the keychain (service wealth-suite-mtls-p12, account <device>).
# A cert installed through a configuration profile is NOT usable by a third-party app: the app imports the
# .p12 itself (SecPKCS12Import) and answers the client-certificate challenge.
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=scripts/lib/ui.sh
. scripts/lib/ui.sh
# same keychain service as deploy/ (only KEYCHAIN_SERVICE is read from it here)
# shellcheck source=/dev/null
[ ! -f deploy/env.local.sh ] || . deploy/env.local.sh
[ $# -eq 2 ] || { echo "usage: $0 <device-name> <output-dir>" >&2; exit 2; }
device=$1 out=$2
case $device in *[!A-Za-z0-9._-]*) ko "device name: letters, digits, . _ - only"; exit 2 ;; esac
CA_SERVICE=${KEYCHAIN_SERVICE:-wealth-suite}-mtls-ca P12_SERVICE=${KEYCHAIN_SERVICE:-wealth-suite}-mtls-p12

tmp=$(mktemp -d)
chmod 700 "$tmp"
trap 'rm -rf "$tmp"' EXIT
security find-generic-password -s "$CA_SERVICE" -a "$USER" >/dev/null 2>&1 \
  || { ko "no CA key in the keychain ($CA_SERVICE/$USER): run mtls/make-ca.sh, or set KEYCHAIN_SERVICE"; exit 1; }
security find-generic-password -s "$CA_SERVICE" -a "$USER" -w | base64 -d >"$tmp/ca.key"
cat >"$tmp/ext.cnf" <<'CNF'
[v3_client]
basicConstraints = critical, CA:FALSE
keyUsage = critical, digitalSignature
extendedKeyUsage = clientAuth
CNF
openssl ecparam -name prime256v1 -genkey -noout -out "$tmp/client.key"
openssl req -new -key "$tmp/client.key" -subj "/CN=$device" -out "$tmp/client.csr"
openssl x509 -req -in "$tmp/client.csr" -CA mtls/client-ca.pem -CAkey "$tmp/ca.key" -CAcreateserial \
  -CAserial "$tmp/ca.srl" -days 730 -sha256 -extfile "$tmp/ext.cnf" -extensions v3_client \
  -out "$tmp/client.crt" 2>/dev/null
pass=$(openssl rand -base64 24 | tr -d '/+=\n')
mkdir -p "$out"
# legacy PBE/MAC: SecPKCS12Import on iOS does not read every modern PKCS#12 encryption
printf '%s' "$pass" | openssl pkcs12 -export -inkey "$tmp/client.key" -in "$tmp/client.crt" -name "$device" \
  -certpbe PBE-SHA1-3DES -keypbe PBE-SHA1-3DES -macalg sha1 -passout stdin -out "$out/$device.p12"
chmod 600 "$out/$device.p12"
security delete-generic-password -s "$P12_SERVICE" -a "$device" >/dev/null 2>&1 || true
printf 'add-generic-password -s %s -a %s -w %s\n' "$P12_SERVICE" "$device" "$pass" | security -i >/dev/null
ok "$out/$device.p12 (valid 2 years, CN=$device)"
ok "password in keychain: security find-generic-password -s $P12_SERVICE -a $device -w"
