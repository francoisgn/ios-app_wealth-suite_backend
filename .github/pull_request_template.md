<!-- Title in the style of the previous PRs. PR opened as a draft from the first push, pushed often; "Ready for
     review" when everything is done and reviewed: the expensive CI runs then (CONVENTIONS.md §PR, CI-BUDGET.md §2). -->
<!-- LOT-XXX (only for a lot of the plan) -->
Closes #
<!-- One line per closed issue. Partial work: "Refs #n, left: …". Small fix without an issue: Direct-PR: <reason>. -->
Claim: <!-- identifier of the active /claim of the issue -->

**Problem**:

**Cause**:

**Change** (and why this wide, no wider):

**Tests**:
<!-- Names, what they check, shown failing without the change; commands run; Mac build; not tested / to
     validate on the device (e.g. app not buildable in the Linux container). -->

<!-- Reviews: each verdict (adversarial, compliance) is posted as a comment, the first negative one included
     (REVIEW-ROUNDS.md §Traceability). Settled findings, one per line, starting with [fixed],
     [declined: false positive], [declined: not worth it] or [deferred: #n] (REVIEW-ROUNDS.md §Convergence). A lot that stays big
     says why in one line (METHODOLOGY.md §5). -->

<!-- Doc impact (CONVENTIONS.md §Ledger): the doc files this change makes untrue, or "none (<reason>)". With a
     ledger (.harness/config.json → ledger.enabled), this line goes in the "### Ledger" section instead. The section
     is the entry, labels are bookkeeping done by the steward: one block per entry, in the format of the project's
     script; no entry: the line "None (<reason>)". No label to set. Never edit the ledger files directly. -->
Docs: <!-- e.g. README.md, docs/USAGE.md — or: none (internal refactor) -->

<!-- Lanes, only if the project turned them on (CONVENTIONS.md §Lanes; pr-hygiene `lanes: true`): one line
     Lane: roadmap <id> | improvement | nice-to-have | drift
     and for `drift`, this section with the five fields filled in:
### Drift brief
- **User story**: As a <who>, I want <X>, so that <benefit>
- **Serves**: <the intent, with a link>
- **Cost**:
- **Delays**: <roadmap ids that wait>
- **If refused**:
-->

<!-- Friction KPIs, only if the project turned them on (FINOPS.md §4; .harness/config.json › pr_kpis.enabled): one
     block, filled at the end of the lot; tokens and cost only when the tool reports them, else leave the lines out.
     Check: python3 .harness/scripts/pr-kpis.py --check <body file>
```kpis
review_rounds: 1
relaunches: 0
tokens: 0
cost_usd: 0.00
```
-->

<!-- Author / reviewer model (must differ; the merge gate checks the line), with the identifier of each agent (ORCHESTRATION.md §7): -->
Author model: … (<project>.<orc>.lot.<target>) · reviewer: … (<project>.<orc>.rev.<target>)
