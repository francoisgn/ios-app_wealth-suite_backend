# Security

This backend holds bank data for one person. Reports are welcome and handled seriously.

## Supported versions
The `master` branch. There are no maintained releases yet.

## Reporting a vulnerability
**In private, never in an issue, a PR or a public discussion.**

- [Open a private report](https://github.com/francoisgn/ios-app_wealth-suite_backend/security/advisories/new)
  (Security tab → "Report a vulnerability").
- Include: the commit, the file, the steps to reproduce, the effect (what an attacker gets), a fix if you have one.
  No real secret, token or bank data in the report.

## What to expect
- Acknowledgement within **7 days**; then a confirmation or a reasoned refusal, a fix and an advisory (credited if
  you wish). Spare-time project: no guaranteed delay for the fix.
- Please disclose nothing before the fix is published.

## Scope
| In scope | Examples |
|---|---|
| Webhook | a forged or replayed Powens webhook accepted (`signature.py`, `server.py`) |
| API | `/api/*` reachable without a verified client certificate; `X-Mtls-Subject` spoofable |
| Data | a token, secret or bank data written to logs, the image or the repository |
| Deployment | a container running with more rights than `compose.yaml` states; a secret readable by another user |

Out of scope: Powens itself (report to Powens), your own host and network configuration, automated reports without
an exploitation scenario.
