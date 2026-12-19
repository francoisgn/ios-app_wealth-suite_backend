# CLAUDE.md

Instructions for coding agents (Claude Code reads this file; other agents read `AGENTS.md`). Product details: [README.md](README.md).

<!-- harness:begin harness -->
## Shared harness: Belayline 0.9.0

This block is managed by `scripts/harness-sync.sh`, which lives in the [Belayline](https://github.com/francoisgn/belayline-agentic-harness) harness repository, not in this repository: do not edit it here (propose changes in the harness). To update: skill `/harness-update`, or, from the root of this repository, clone the harness at the wanted tag next to it (`git clone --depth 1 --branch vX.Y.Z https://github.com/francoisgn/belayline-agentic-harness.git ../belayline`) then run `../belayline/scripts/harness-sync.sh --target .` (`.harness/docs/ADOPTION.md` §Updates).

**Precedence**: the project rules win over the harness. The project records each deviation from the harness, with its reason, in the "Harness overrides" section of its `AGENTS.md`; its settings go in `.harness/config.json`; everything outside this block belongs to the project. Order on a conflict: "Harness overrides" section, then the rest of the project rules (`AGENTS.md`, `CLAUDE.md`), then `.harness/config.json`, then `.harness/docs/`. Report an unresolved conflict in an issue of the project.

@.harness/docs/ESSENTIALS.md

Read as the task requires (not loaded by default): method `.harness/docs/METHODOLOGY.md`, conventions `.harness/docs/CONVENTIONS.md`, lessons `.harness/docs/LESSONS.md` (self-review before every PR), reviews `.harness/docs/REVIEW-ROUNDS.md`, orchestration and model choice `.harness/docs/ORCHESTRATION.md`, branches and releases `.harness/docs/BRANCHING-RELEASE.md`, CI budget and security `.harness/docs/CI-BUDGET.md`, project README `.harness/docs/README-STANDARD.md`, Mac handoff `.harness/docs/MAC-HANDOFF.md`.
Skills: `/intent`, `/lot-start`, `/lot-finish`, `/local-check`, `/review-round`, `/feedback-triage`, `/lessons-check`, `/readme-update`, `/status-report`, `/compliance-review`, `/lesson-propose`, `/harness-update`.
<!-- harness:end harness -->

## The project
Backend of the Personal wealth suite: a single-user, self-hosted wealth tracker. Runs on a home Docker host
(Synology NAS here): Powens webhooks in (HMAC), SQLite state, mTLS `/api` for the iPhone app
([ios-app_wealth-suite](https://github.com/francoisgn/ios-app_wealth-suite)). Code in `app/powens_webhook/`,
stack in `compose.yaml` + `Caddyfile`, ops in `deploy/` and `mtls/`. Details: README.md.

## Build and tests
- `pre-commit run --all-files` = the CI (ShellCheck, ruff check/format, pytest, hadolint, actionlint, zizmor, gitleaks).
- Tests only: `python3 -m venv .venv && .venv/bin/pip install -r app/requirements-dev.txt && .venv/bin/pytest`.
- The image is built on the host by `deploy/deploy.sh` (needs ssh to the host), which ends with a smoke test
  (`/api` 403 without cert, unsigned webhook refused, `/` 404).

## Project conventions
- **Every operator request becomes an issue** (immutable, decision `operator.requests-to-issues` in the app repository's `docs/DECISIONS.md`): one issue per request or piece of feedback, in the repository it concerns, before any work, quoting the request and its date; nothing is handled in chat alone.
- **Public repository**: no host-specific value in git. Hostname, ssh alias, host paths, IPs, router and port-forward
  details go in `deploy/env.local.sh` (git-ignored, from `deploy/env.local.sh.example`). The client CA
  (`mtls/client-ca.pem`), `.p12`, keys and `secrets.env` are never committed.
- Secrets: macOS keychain only (services `wealth-suite`, `wealth-suite-mtls-ca`, `wealth-suite-mtls-p12`), pushed
  by `deploy/set-secrets.sh`. Never print them, never log a webhook body or a token.
  Where each secret lives and under which name (keychain, KeePass archive, host): `docs/SECRETS.md`.
- Synology DSM quirks: no scp (tar/cat over ssh), `sudo /usr/local/bin/docker{,-compose}`, compose 1.28 (`version:`
  key kept, `-f compose.yaml`, build with the docker CLI), restart Caddy after replacing `src/`.
- Deploying, network changes (router port-forward, DNS) and Powens console changes need the operator's explicit yes.
- Scripts: bash `set -euo pipefail`, output in English via `scripts/lib/ui.sh` (ok/warn/ko/spin).

## Branches and CI
Model B: single integration branch `master` (protected, PR only, the operator merges). CI: `.github/workflows/ci.yml`
(pre-commit + gitleaks full history), weekly pre-commit autoupdate, Dependabot (actions, pip, docker).
`.harness/config.json` declares `master` in `integration_branch` and `protected_branches`, and keeps
`default_branch_check` on (harness default): the session start warns if `integration_branch` drifts from the
repository's default branch again (#67, where `main` was declared and `guard-git` left `master` unguarded).
CodeRabbit: `.github/workflows/coderabbit-trigger.yml` posts `@coderabbitai review` once when a PR to the default
branch becomes ready (under 10 stars CodeRabbit does not review on its own); later heads on request. It needs the
Actions secret `CODERABBIT_TRIGGER_TOKEN` (`docs/SECRETS.md` §4); without it the job prints a notice, with an expired one a warning (it never fails).
The free tier allows about 1 review per hour (CodeRabbit's review footer): the allowance, like the chat-message limit, is shared by all the owner's repositories, and a request over it is dropped, not queued; ask again with `@coderabbitai review` after the time CodeRabbit gives.

## Project-specific labels
None beyond the harness labels.
