# shellcheck shell=bash
# Copied from francoisgn/dotfiles lib/ui.sh: ok (green), warn (yellow), ko (red), info, spin.

if [ -t 1 ] && [ -z "${NO_COLOR:-}" ]; then
  C_GREEN=$'\033[32m' C_YELLOW=$'\033[33m' C_RED=$'\033[31m'
  C_BLUE=$'\033[34m' C_DIM=$'\033[2m' C_RESET=$'\033[0m'
else
  C_GREEN='' C_YELLOW='' C_RED='' C_BLUE='' C_DIM='' C_RESET=''
fi

# say <couleur> <label> <message> : ligne "label   message", label coloré sur 7 colonnes.
say()  { printf '%s%-7s%s %s\n' "$1" "$2" "$C_RESET" "$3"; }
ok()   { say "$C_GREEN" ok "$*"; }
warn() { say "$C_YELLOW" warn "$*"; }
ko()   { say "$C_RED" ko "$*" >&2; }
info() { say "$C_BLUE" info "$*"; }

# spin <message> <commande...> : lance la commande en arrière-plan avec un spinner,
# puis affiche ok (+ dernière ligne de sortie) ou ko (+ sortie complète).
spin() {
  local msg="$1" log pid f last rc=0
  shift
  log="$(mktemp)"
  "$@" >"$log" 2>&1 &
  pid=$!
  if [ -t 2 ]; then
    while kill -0 "$pid" 2>/dev/null; do
      for f in ⠋ ⠙ ⠹ ⠸ ⠼ ⠴ ⠦ ⠧ ⠇ ⠏; do
        kill -0 "$pid" 2>/dev/null || break
        printf '\r%s%s%s       %s' "$C_BLUE" "$f" "$C_RESET" "$msg" >&2
        sleep 0.08
      done
    done
    printf '\r\033[K' >&2
  fi
  wait "$pid" || rc=$?
  if [ "$rc" -eq 0 ]; then
    last="$(tail -n 1 "$log")"
    ok "$msg${last:+ ${C_DIM}($last)${C_RESET}}"
  else
    ko "$msg"
    sed 's/^/        /' "$log" >&2
  fi
  rm -f "$log"
  return "$rc"
}
