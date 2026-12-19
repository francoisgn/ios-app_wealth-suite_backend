# Contributing

Contributions are welcome, from humans and coding agents alike. Both follow the same path; agents also read
[AGENTS.md](AGENTS.md). The method comes from the [Belayline](https://github.com/francoisgn/belayline-agentic-harness)
harness, vendored in `.harness/`.

## The path, in six steps

```text
 issue (intent) ──▶ claim ──▶ branch ──▶ test first (red) ──▶ code (green) ──▶ draft PR ──▶ review ──▶ merge
```

1. **An issue first.** Search for a duplicate, then open one with a template. It carries the **intent**:
   - the user story (*as … I want … so that …*);
   - the error behaviours (what happens when Powens is down, a signature is wrong, a field is missing…);
   - the **definition of done**: testable acceptance criteria;
   - how we will know it works in production.

   A missing product decision → label `status: needs-decision`, no code yet. A typo-sized fix can skip the issue:
   `Direct-PR: <reason>` in the PR.
2. **Claim it**: a comment whose first line is `/claim <your-id>`, then your plan in 3 to 5 bullets. First claim
   wins; `/release` hands it back.
3. **A branch** `<type>/<short-name>` (`feat`, `fix`, `chore`, `docs`) from an up-to-date `master`. Atomic commits,
   in English, `<area>: <what>`.
4. **TDD**: write the test first and see it fail for the right reason, then write the code. Every new test must
   fail without the change. All logic lives in `app/powens_webhook/`, tested offline in `tests/`.
5. **Local checks**, the same as CI:
   ```bash
   python3 -m venv .venv && .venv/bin/pip install -r app/requirements-dev.txt
   .venv/bin/pytest                 # tests only
   pre-commit run --all-files       # everything CI runs: ruff, pytest, ShellCheck, hadolint, actionlint, zizmor, gitleaks
   ```
6. **A draft PR** from the first push, with `Closes #n`, problem / cause / change / tests, and a `Docs:` line.
   Move it to "Ready for review" only when it is finished and self-reviewed against
   [.harness/docs/LESSONS.md](.harness/docs/LESSONS.md). Review is done by someone other than the author (another
   model for an agent); every finding gets an answer. The maintainer merges.

## What a PR must keep true

- Tests pass; each new test fails without the change.
- The webhook still fails closed and `/api` still needs a verified client certificate.
- The README is still true (endpoints, diagram, quick start).
- No secret, token, bank data, hostname, IP or host path anywhere (code, tests, logs, PR text). gitleaks runs on
  every commit and on the full history in CI; never bypass it (`--no-verify` is not an option).

## Reading the project state

Labels say where each issue stands: type, priority, difficulty, status (`status: needs-triage`,
`status: needs-decision`, `status: ready`, `status: claimed`, `status: blocked`).

## License of contributions

The project is under [PolyForm Noncommercial 1.0.0](LICENSE.md). By opening a pull request you agree that your
contribution is licensed under the same terms.

## Reporting a flaw

Never in a public issue: see [SECURITY.md](SECURITY.md).
