#!/usr/bin/env bash
# Writes ${STACK_ROOT}/secrets.env on the NAS (mode 600) from the macOS keychain, then restarts the app.
# Keychain: service "$KEYCHAIN_SERVICE" (default wealth-suite), one item per account below. Values are never printed.
#   security add-generic-password -s wealth-suite -a client-secret -w     (prompts for the value)
# Remote commands are built on purpose with local values (paths, host names): SC2029 is expected.
# shellcheck disable=SC2029
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=scripts/lib/ui.sh
. scripts/lib/ui.sh
# shellcheck source=deploy/env.sh
. deploy/env.sh

# keychain account -> variable in secrets.env
ITEMS="domain:POWENS_DOMAIN client-id:POWENS_CLIENT_ID client-secret:POWENS_CLIENT_SECRET webhook-secret:POWENS_WEBHOOK_SECRET"

content=""
missing=0
for item in $ITEMS; do
  account=${item%%:*} var=${item#*:}
  if value=$(security find-generic-password -s "$KEYCHAIN_SERVICE" -a "$account" -w 2>/dev/null); then
    value=$(printf '%s' "$value" | tr -d '\r\n')
    content+="${var}=${value}"$'\n'
    ok "$var (keychain $KEYCHAIN_SERVICE/$account)"
  else
    warn "$var missing: security add-generic-password -s $KEYCHAIN_SERVICE -a $account -w"
    missing=$((missing + 1))
  fi
done

# atomic replace, never world-readable; the value travels in the ssh stdin only
printf '%s' "$content" | ssh "$DEPLOY_HOST" "umask 077 && mkdir -p '$STACK_ROOT' \
  && cat > '$STACK_ROOT/secrets.env.new' && mv '$STACK_ROOT/secrets.env.new' '$STACK_ROOT/secrets.env'"
ok "secrets.env written on $DEPLOY_HOST ($((4 - missing))/4 values)"

if ssh "$DEPLOY_HOST" "$DOCKER ps -q -f name=^$PROJECT\$" | grep -q .; then
  spin "recreate app container" ssh "$DEPLOY_HOST" "cd '$STACK_ROOT/src' && $COMPOSE -f compose.yaml -p $PROJECT up -d --no-deps --force-recreate app"
fi
[ "$missing" -eq 0 ] || { warn "webhooks answer 503 until POWENS_WEBHOOK_SECRET is set"; exit 0; }
