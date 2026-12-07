# shellcheck shell=bash
# Deployment settings shared by the scripts (no secret here). Host-specific values (NAS ssh alias, public name,
# directory on the NAS) live in deploy/env.local.sh, which is NOT versioned: copy deploy/env.local.sh.example.
# Precedence: deploy/env.local.sh, then the environment, then the defaults below.
if [ -f "$(dirname "${BASH_SOURCE[0]}")/env.local.sh" ]; then
  # shellcheck source=/dev/null
  . "$(dirname "${BASH_SOURCE[0]}")/env.local.sh"
fi
: "${DEPLOY_HOST:?set DEPLOY_HOST (ssh alias of the Docker host) in deploy/env.local.sh}"
: "${PUBLIC_HOST:?set PUBLIC_HOST (public DNS name of the backend) in deploy/env.local.sh}"
: "${STACK_ROOT:?set STACK_ROOT (directory of the stack on the host) in deploy/env.local.sh}"
: "${PUBLIC_PORT:=8443}"                     # host port Caddy listens on (router forwards public 443 to it)
PROJECT=wealth-suite                         # compose project, container and image names: fixed, compose.yaml hardcodes them
: "${KEYCHAIN_SERVICE:=wealth-suite}"        # macOS keychain service of the Powens secrets
: "${DOCKER:=sudo /usr/local/bin/docker}"    # Synology DSM: sudo is limited to docker
: "${COMPOSE:=sudo /usr/local/bin/docker-compose}"
export DEPLOY_HOST STACK_ROOT PUBLIC_HOST PUBLIC_PORT PROJECT KEYCHAIN_SERVICE DOCKER COMPOSE
