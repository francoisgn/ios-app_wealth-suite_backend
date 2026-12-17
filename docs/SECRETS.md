# Secrets: where each one lives

Names only. **No value ever goes in this file, an issue, a PR, a commit, a log or a chat.**

A cloud agent (Linux) has none of these stores: no macOS keychain, no KeePass base, no access to the host. It never
asks for a value. When a step needs a secret, it labels the issue `needs: host` and writes the commands for the Mac
agent, which reads the secrets by name.

## 1. KeePass base: the archive (#22)

As stated by the operator (#27); agents cannot open it to check.

- File `wealth-suite.kdbx`, on the operator's Mac only (a synced folder of the operator's; not in any repository, not on the host). The password is the operator's: agents never have it.
- Group **Powens**: `domain` (with the API URL), `client-id`, `client-secret`, `webhook-secret` (HMAC provider id 1), `config-token`, `monitoring-token`, `user-token`, `public-key` (JWK), `ip-addresses` (notes).
- Group **mTLS**: `client-ca-key`.

## 2. macOS keychain: the working reference, read by the scripts
| Service | Account | Read by |
|---|---|---|
| `wealth-suite` | `domain`, `client-id`, `client-secret`, `webhook-secret` | `deploy/set-secrets.sh` (`domain` also read, and `webhook-secret` written, by `deploy/powens-hmac.sh`) |
| `wealth-suite` | `config-token` | `deploy/powens-hmac.sh` (Powens configuration API: creates the HMAC provider and writes `webhook-secret`) |
| `wealth-suite-mtls-ca` | the macOS user name | `mtls/make-ca.sh`, `mtls/issue-client.sh` (client CA key, base64) |
| `wealth-suite-mtls-p12` | the device name | `mtls/issue-client.sh` (password of each device's `.p12`) |

The service prefix is `$KEYCHAIN_SERVICE`, default `wealth-suite` (`deploy/env.local.sh` can change it). The old item `powens-webhook-mtls-ca` (operator, #27; read by nothing in this repository) is kept from the former install: do not delete it without the operator.

Read one without displaying it or putting it in argv: `v=$(security find-generic-password -s SERVICE -a ACCOUNT -w)`.
Write one:
- by hand (the operator): `security add-generic-password -s SERVICE -a ACCOUNT -w` with no value, so `security` prompts
  for it (nothing in argv, `ps` or the shell history);
- from a script: the bash **builtin** `printf` piped into `security -i`, as `mtls/make-ca.sh` and
  `mtls/issue-client.sh:43` do (`printf 'add-generic-password -s %s -a %s -w %s\n' … | security -i`). Never
  `/bin/echo`, `env printf` or the value typed on the command line: those put it in argv or the history. A value with a
  space, quote or backslash needs quoting inside `security -i`.

## 3. On the host
- `${STACK_ROOT}/secrets.env` (mode 600), written by `deploy/set-secrets.sh`: `POWENS_DOMAIN`, `POWENS_CLIENT_ID`, `POWENS_CLIENT_SECRET`, `POWENS_WEBHOOK_SECRET`. `POWENS_REDIRECT_URI` and `POWENS_WEBVIEW_LANG` are settings, not secrets.
- The Powens user (`id_user` and its `auth_token`) sits in the app's data volume, in a file created by `python -m powens_webhook init-user` (mode 600). `status` reports only whether it exists (`powens_user: true`).

## 4. GitHub Actions secrets of this repository
- `CODERABBIT_TRIGGER_TOKEN`: one fine-grained token of the owner, shared by the owner's public repositories that use
  the CodeRabbit trigger, "Pull requests: read and write" only. Kept in the macOS keychain (service
  `github-coderabbit-trigger`) and the operator's KeePass. Read by `.github/workflows/coderabbit-trigger.yml` to post `@coderabbitai review` (CodeRabbit ignores a
  comment from `github-actions[bot]`). Set by the operator: `gh secret set CODERABBIT_TRIGGER_TOKEN -R
  francoisgn/ios-app_wealth-suite_backend` (paste when prompted). Missing: the job prints a notice; expired or
  revoked: a warning (renew it, then re-run the job). The job never fails; either way no review is requested (#65).

## Rules
- Never display, log or paste a value, and never pass one as a command argument. Masked output only.
- After any change (operator decision, 2026-12-09): **the keychain first** (the scripts read it), **then the KeePass base** as the archive (the operator does it, or the Mac agent with the operator present), then `deploy/set-secrets.sh` if a host secret changed.

Source: issue #27 (operator request, 2026-12-09); related: #14 (Powens setup), #22 (KeePass archive).
