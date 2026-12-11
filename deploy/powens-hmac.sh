#!/usr/bin/env bash
# Creates the Powens HMAC webhook auth provider (once) and stores its secret key in the macOS keychain.
#   POST https://<domain>.biapi.pro/2.0/webhooks/auth, Bearer <configuration token>, type hmac_signature
#   https://docs.powens.com/documentation/integration-guides/webhooks
# Reads keychain "$KEYCHAIN_SERVICE" (default wealth-suite) accounts "domain" (subdomain only, e.g. myproject-sandbox)
# and "config-token"; writes account "webhook-secret". Powens shows the key once: it goes straight to the keychain.
# No secret (configuration token, key) is printed or passed as a command argument: curl reads its config and security
# its command on stdin. On a network error curl may print the domain name, which is not a secret.
# Refuses to run if "webhook-secret" already exists. macOS only (security, plutil).
set +x # an inherited xtrace (bash -x) would print the token and the key
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=scripts/lib/ui.sh
. scripts/lib/ui.sh
if [ -f deploy/env.local.sh ]; then
  # shellcheck source=/dev/null
  . deploy/env.local.sh # only for KEYCHAIN_SERVICE; the host values are not needed here
fi
set +x # env.local.sh is shared with deploy.sh: a set -x left in it must not trace the token and the key
SERVICE=${KEYCHAIN_SERVICE:-wealth-suite}
PROVIDER_NAME=wealth-suite

if security find-generic-password -s "$SERVICE" -a webhook-secret >/dev/null 2>&1; then
  ko "keychain $SERVICE/webhook-secret already exists: a provider was already created, nothing done"
  exit 1
fi

read_item() { security find-generic-password -s "$SERVICE" -a "$1" -w 2>/dev/null | tr -d '\r\n'; }
domain=$(read_item domain) || true
token=$(read_item config-token) || true
[ -n "$domain" ] || { ko "missing: security add-generic-password -s $SERVICE -a domain -w"; exit 1; }
[ -n "$token" ] || { ko "missing: security add-generic-password -s $SERVICE -a config-token -w"; exit 1; }
# Both values go inside double quotes of a curl config: refuse anything that could break out of them.
[[ $domain =~ ^[A-Za-z0-9-]+$ ]] || { ko "keychain $SERVICE/domain must be the subdomain only (letters, digits, -)"; exit 1; }
case $token in *'"'* | *\\* | *' '*) ko "keychain $SERVICE/config-token has an unexpected character"; exit 1 ;; esac
ok "domain and configuration token read from keychain $SERVICE"

# curl config on stdin: the URL (domain) and the Authorization header never reach argv
response=$(printf 'url = "https://%s.biapi.pro/2.0/webhooks/auth"\nheader = "Authorization: Bearer %s"\n' \
  "$domain" "$token" |
  curl -q -K - -sS --max-time 30 -X POST -H 'Content-Type: application/json' \
    --data "{\"type\":\"hmac_signature\",\"name\":\"$PROVIDER_NAME\"}" -w '\n%{http_code}') || {
  ko "request failed (network, TLS or timeout): the provider may have been created; check the console before running again"
  exit 1
}
unset token
status=${response##*$'\n'}
body=${response%$'\n'*}
unset response
case $status in
  2??) ;;
  5??)
    ko "Powens answered HTTP $status: the provider may have been created; check the Powens console before running again"
    exit 1
    ;;
  *)
    ko "Powens answered HTTP $status: nothing created (check the configuration token and the domain)"
    exit 1
    ;;
esac

json() { printf '%s' "$body" | plutil -extract "$1" raw -o - - 2>/dev/null; }
id=$(json id) || id="?"
key=$(json config.secret_key) || key=""
unset body
lost() {
  ko "provider id $id created, but $1: its secret key is lost (Powens shows it once)"
  ko "delete provider $id in the Powens console, then run this script again"
  exit 1
}
[ -n "$key" ] || lost "the response has no config.secret_key"
case $key in *'"'* | *\\* | *$'\n'*) lost "the key has a character the keychain command cannot carry" ;; esac

# security -i reads the command on stdin: the key never reaches argv
printf 'add-generic-password -s "%s" -a webhook-secret -w "%s"\n' "$SERVICE" "$key" | security -i >/dev/null 2>&1 || true
unset key
security find-generic-password -s "$SERVICE" -a webhook-secret >/dev/null 2>&1 || lost "the keychain write failed"
ok "HMAC provider id $id ($PROVIDER_NAME) created, key stored in keychain $SERVICE/webhook-secret"
info "next: attach the provider to each webhook in the Powens console, then deploy/set-secrets.sh"
