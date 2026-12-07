#!/usr/bin/env bash
# Deploys HEAD of this repo to the NAS: uploads the tree (no scp on DSM: tar over ssh), sends the local client CA,
# a temporary self-signed server cert if the Let's Encrypt one is not there yet, builds and starts the stack,
# then checks it from the NAS itself.
#   deploy/deploy.sh            deploy
#   deploy/deploy.sh --status   containers + app status (no secret printed)
# Remote commands are built on purpose with local values (paths, host names): SC2029 is expected.
# shellcheck disable=SC2029
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=scripts/lib/ui.sh
. scripts/lib/ui.sh
# shellcheck source=deploy/env.sh
. deploy/env.sh

remote() { ssh "$DEPLOY_HOST" "$@"; }

if [ "${1:-}" = "--status" ]; then
  remote "$DOCKER ps -a -f name=$PROJECT --format '{{.Names}}\t{{.Status}}'; $DOCKER exec $PROJECT python -m powens_webhook status"
  exit 0
fi

[ -f mtls/client-ca.pem ] || { ko "mtls/client-ca.pem missing: run mtls/make-ca.sh first"; exit 1; }
[ -z "$(git status --porcelain)" ] || warn "uncommitted changes are NOT deployed (git archive HEAD)"
rev=$(git rev-parse --short HEAD)

upload() {
  git archive --format=tar HEAD | remote "set -e; mkdir -p '$STACK_ROOT'; cd '$STACK_ROOT'; rm -rf src.new; mkdir src.new; \
    tar -x -C src.new; printf 'STACK_ROOT=%s\nPUBLIC_HOST=%s\nPUBLIC_PORT=%s\nAPP_UID=%s\nAPP_GID=%s\n' \
      '$STACK_ROOT' '$PUBLIC_HOST' '$PUBLIC_PORT' \$(id -u) \$(id -g) > src.new/.env; rm -rf src; mv src.new src"
}
spin "upload $rev to $DEPLOY_HOST:$STACK_ROOT/src" upload

prepare() {
  # sudo on the NAS is limited to docker: files belong to the ssh user, both containers run with its uid/gid
  remote "set -e; cd '$STACK_ROOT'; mkdir -p data certs caddy; chmod 700 data caddy certs; \
    [ -f secrets.env ] || (umask 077; : > secrets.env); \
    if [ ! -f certs/fullchain.pem ]; then \
      openssl req -x509 -newkey rsa:2048 -nodes -days 30 -subj '/CN=$PUBLIC_HOST' \
        -keyout certs/privkey.pem -out certs/fullchain.pem 2>/dev/null; echo placeholder-cert; fi; \
    chmod 644 certs/fullchain.pem; chmod 600 certs/privkey.pem"
}
spin "directories, server cert" prepare
# the client CA is per installation (git-ignored): sent over ssh, like the tree. The redirection sits inside the
# function: spin runs its command in the background, whose stdin is /dev/null otherwise.
send_ca() {
  remote "cd '$STACK_ROOT/certs' && cat > client-ca.pem.new && chmod 644 client-ca.pem.new && mv client-ca.pem.new client-ca.pem" \
    <mtls/client-ca.pem
}
spin "client CA" send_ca

# docker-compose 1.28 builds through a `docker` it cannot find under sudo's PATH: build with the CLI first
spin "build image $PROJECT:local" remote "cd '$STACK_ROOT/src' && $DOCKER build -q -t $PROJECT:local ."
spin "start (docker-compose)" remote "cd '$STACK_ROOT/src' && $COMPOSE -f compose.yaml -p $PROJECT up -d --remove-orphans"
# the Caddyfile is a file bind mount and src/ is replaced on each deploy: restart to pick up the new inode
spin "restart caddy" remote "$DOCKER restart $PROJECT-caddy"

check() {
  remote "set -e; for i in 1 2 3 4 5 6 7 8 9 10; do \
      code=\$(curl -sk -o /dev/null -w '%{http_code}' --resolve '$PUBLIC_HOST:$PUBLIC_PORT:127.0.0.1' https://$PUBLIC_HOST:$PUBLIC_PORT/api/summary || true); \
      [ \"\$code\" = 403 ] && break; sleep 2; done; \
    [ \"\$code\" = 403 ] || { echo \"/api without client cert: got \$code, want 403\"; exit 1; }; \
    code=\$(curl -sk -o /dev/null -w '%{http_code}' --resolve '$PUBLIC_HOST:$PUBLIC_PORT:127.0.0.1' -X POST -d '{}' https://$PUBLIC_HOST:$PUBLIC_PORT/webhook/CONNECTION_SYNCED); \
    case \$code in 401|503) ;; *) echo \"unsigned webhook: got \$code, want 401/503\"; exit 1;; esac; \
    code=\$(curl -sk -o /dev/null -w '%{http_code}' --resolve '$PUBLIC_HOST:$PUBLIC_PORT:127.0.0.1' https://$PUBLIC_HOST:$PUBLIC_PORT/); \
    [ \"\$code\" = 404 ] || { echo \"/: got \$code, want 404\"; exit 1; }; echo 'api 403, webhook unsigned refused, / 404'"
}
spin "smoke test from the NAS" check
remote "$DOCKER exec $PROJECT python -m powens_webhook status" | sed 's/^/        /'
