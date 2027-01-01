<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/banner-dark.png">
    <img src="docs/assets/banner.png" width="100%" alt="Wealth SH : Backend, what grows slowly lasts long">
  </picture>
</p>

<h1 align="center">Personal wealth suite: backend</h1>

<p align="center">
  <strong>Self-hosted backend of the Personal wealth suite: receives Powens bank webhooks and serves them over mTLS to a single-user iPhone app.</strong><br>
  <sub>HMAC-verified webhooks · SQLite state at home · mTLS API · fail closed</sub>
</p>

<p align="center">
  <a href="https://buymeacoffee.com/francoisgn"><img alt="Buy me a coffee" src="https://img.shields.io/badge/Buy%20me%20a%20coffee-%E2%98%95-FFDD00?logo=buymeacoffee&amp;logoColor=black"></a>
</p>

<p align="center"><sub>English &nbsp;|&nbsp; license <a href="LICENSE.md">PolyForm Noncommercial 1.0.0</a></sub></p>

<!-- readme:profile tool -->
<p align="center">
  <a href="app/requirements.txt"><img alt="Python 3.15" src="https://img.shields.io/badge/Python-3.15-3776AB?logo=python&amp;logoColor=white"></a>
  <a href="app/requirements.txt"><img alt="Starlette 1.10" src="https://img.shields.io/badge/Starlette-1.10-009485"></a>
  <a href="Caddyfile"><img alt="Caddy 2.11 mTLS" src="https://img.shields.io/badge/Caddy-2.11_mTLS-1F88C0?logo=caddy&amp;logoColor=white"></a>
  <a href="app/powens_webhook/store.py"><img alt="SQLite WAL" src="https://img.shields.io/badge/SQLite-WAL-003B57?logo=sqlite&amp;logoColor=white"></a>
  <a href="compose.yaml"><img alt="Docker self-hosted" src="https://img.shields.io/badge/Docker-self--hosted-2496ED?logo=docker&amp;logoColor=white"></a>
  <a href="https://github.com/francoisgn/ios-app_wealth-suite_backend/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/francoisgn/ios-app_wealth-suite_backend/actions/workflows/ci.yml/badge.svg"></a>
  <a href="LICENSE.md"><img alt="license PolyForm Noncommercial 1.0.0" src="https://img.shields.io/badge/license-PolyForm%20Noncommercial%201.0.0-blue"></a>
  <a href="https://github.com/francoisgn/belayline-agentic-harness"><img alt="harness Belayline" src="https://img.shields.io/badge/harness-Belayline-111111"></a>
</p>

**TL;DR**: Powens pushes bank data to `/webhook/<EVENT>`. The app checks the HMAC signature, stores the raw event
(idempotent, 90 days) and the derived state in SQLite. The [iPhone app](https://github.com/francoisgn/ios-app_wealth-suite)
reads `/api/*` with a client certificate. The Powens `client_secret` and the user token go to Powens only, in the
backend's own API calls over HTTPS: the phone never receives them. One user, one host, no third-party hosting of bank
data.

- 🔒 **Fail closed**: no webhook secret → 503, bad signature or stale date → 401; `/api` without a verified client
  certificate → 403.
- 🏠 **Your data stays home**: SQLite on your own volume, no cloud database, no analytics.
- 📱 **Thin client**: the phone holds a client certificate, never a bank credential.
- 🤖 **Agent-ready**: issue-first workflow, TDD, adversarial review, via the
  [Belayline](https://github.com/francoisgn/belayline-agentic-harness) harness.

<a id="architecture"></a>

## How it works

**From your bank to your phone**

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/diagrams/functional-dark.svg">
    <img src="docs/diagrams/functional.svg" width="830" alt="How bank data reaches the iPhone: a Powens webhook is checked (signature, then Powens user) and stored in SQLite at home; the phone reads and edits that state through /api with a client certificate; the backend calls Powens for investments, refreshes and the link to add a bank">
  </picture>
</p>

| Step | What happens | Otherwise |
|---|---|---|
| Powens sends a webhook | the app checks its HMAC signature and its date (±5 min) | 401; 503 when the host has no webhook key |
| The event names a Powens user | it must be the one set up on this host ([One Powens user](#one-powens-user)) | answered `ok`, the event is not stored |
| The event is stored | raw, once, for 90 days, and applied to the state in SQLite: accounts, transactions, investments | a duplicate changes nothing |
| A sync ended | the backend reads the full investment list from Powens, with the user token kept at home | logged, tried again after the next sync |
| You open the iPhone app | Caddy verifies its client certificate, the app checks the header Caddy sets, then `/api` serves the state and takes your edits | 403 |
| You refresh your banks | `/api/sync` asks Powens; the data comes back by webhook | 502 when Powens answers an error |
| You add a bank | `/api/webview/connect` returns a link with a single-use code; you log in on the Powens page, never here | 502 when Powens answers an error |

**What it is made of**

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/diagrams/architecture-dark.svg">
    <img src="docs/diagrams/architecture.svg" width="830" alt="What the backend is made of: on a home Docker host, a Caddy container (TLS, client certificates) in front of the app container (server.py, signature.py, store.py, extras.py, powens.py), with certs/, secrets.env and data/ kept on the host; deploy/ and mtls/ scripts run on the operator's Mac with the macOS keychain; GitHub Actions checks and never deploys">
  </picture>
</p>

<!-- Sources: docs/diagrams/gen.py (layout as code), how to regenerate: docs/diagrams/README.md -->

| Path | Role |
|---|---|
| `app/powens_webhook/` | the app container (`Dockerfile`): `server.py` (routes), `signature.py` (HMAC), `store.py` (SQLite, event handlers, edits), `extras.py` (loans, pockets), `powens.py` (Powens API client), `config.py` (settings from the environment), `__main__.py` (CLI) |
| `Caddyfile`, `compose.yaml` | the stack: Caddy (TLS, client certificates, `/webhook` and `/api` only, else 404) in front of the app, whose port is never published; hardened containers (non-root, no capabilities, app filesystem read-only) |
| `certs/`, `secrets.env`, `data/` | on the host, never in git: server certificate and client CA; Powens client keys and webhook key (the app's environment); SQLite and the Powens user token |
| `deploy/` | run on the operator's Mac: `deploy.sh` (code and client CA over ssh, build on the host, smoke test), `set-secrets.sh` (macOS keychain → `secrets.env`), `powens-hmac.sh` (Powens HMAC webhook provider → keychain), `env.sh` + your `env.local.sh` |
| `mtls/` | run on the operator's Mac: `make-ca.sh` (client CA, key in the keychain), `issue-client.sh` (2-year `.p12` per device, imported by the [iPhone app](https://github.com/francoisgn/ios-app_wealth-suite)) |
| `.github/workflows/ci.yml` | linters, tests and a secret scan of the full history; it never deploys |

### Endpoints

| Route | Access | What |
|---|---|---|
| `POST /webhook/{EVENT}` | public, `BI-Signature` + `BI-Signature-Date` (±5 min) | a refused one answers 401 and logs why, never the signature or the body: `missing BI-Signature`, `missing BI-Signature-Date`, `unreadable date`, `stale date` or `HMAC mismatch`; store the event; `CONNECTION_SYNCED`, `ACCOUNTS_FETCHED`, `ACCOUNT_SYNCED`, `ACCOUNT_FOUND`, `ACCOUNT_ENABLED`, `CONNECTION_DELETED`, `ACCOUNT_DISABLED` update the state ([Account webhooks](#account-webhooks)), others are kept raw. After a new `CONNECTION_SYNCED` or `ACCOUNT_SYNCED`, once Powens is answered, the investments of that connection or account are read again from the Powens API ([Investments](#investments)) |
| `GET /api/summary` | mTLS | net worth per currency, account count, `connections` (their state, and which ones are syncing: [Connections syncing](#connections-syncing)), last webhook, `oldest_transaction_date` (ISO date or null: the earliest date among the live transactions of the accounts in the totals; disabled or deleted accounts and tombstoned transactions do not count) |
| `GET /api/accounts` | mTLS | accounts (balance, type, connector); an account Powens marks `deleted` (no longer found at the bank) is reported `disabled` and leaves the net worth, its positions are served `deleted` in `/api/investments`, its transactions stay; `display` is the Powens flag as sent (true, false or null: hidden in the Powens webview), the app decides, the totals ignore it; `loan` is `null`, or for a loan account the Powens loan details ([Loans and pockets](#loans-and-pockets)) |
| `GET /api/transactions?since=YYYY-MM-DD&account=ID&limit=N` | mTLS | latest first, `limit` ≤ 1000; each has `id`, `id_account`, `date`, `value`, `wording` and `type` (the Powens transaction type as received, `null` if absent; Powens may add values, keep a fallback) |
| `GET /api/transactions/feed?after=SEQ&limit=N` | mTLS | every insert, change or delete of a transaction, oldest first: one row per transaction id at its last change (`seq`, `id`, `id_account`, `date`, `value`, `wording`, `type`, `coming`, `deleted`); `type` is the Powens TransactionType or null (e.g. `summary_card`, the monthly debit of a deferred card; unknown values passed through), `coming` is true while not yet posted; a deleted one (account or connection gone, or the transaction removed from the bank) comes back with `deleted: true` and no date, value, wording or type; an identical re-send by Powens moves nothing; same cursor contract as `/api/balances/history` (the phone keeps its copy of the transactions from it) |
| `GET /api/investments` | mTLS | every position stored, with its last known values: `id`, `id_account`, `label`, `code` (ISIN), `quantity`, `unitvalue`, `valuation`, `diff`, `unitprice` (buy price of one unit), `vdate` (value date), `asset_category` (free text, `null` unless Powens provides it), `deleted` and `deleted_at`. A position that was sold or vanished **stays in the list** with `deleted: true` and `deleted_at` (UTC time this backend first saw it gone, else `null`): the app filters, a deleted position is never a live one. Its `id_account` may name an account that is disabled or no longer listed ([Investments](#investments)) |
| `GET /api/investments/history?after=SEQ&limit=N` | mTLS | position observations (one per change of quantity, unitprice, unitvalue, valuation or deleted, never deleted), oldest first, same contract as `/api/balances/history` (`rows`, `next`, `more`, `latest`, `limit` 1 to 5000, default 1000, else 400). A row: `seq`, `id_investment`, `id_account`, `observed_at`, `vdate`, `code`, `label`, `quantity`, `unitprice`, `unitvalue`, `valuation`, `currency` (the account's), `asset_category`, `deleted` ([Investments](#investments)) |
| `GET /api/investments/{id}/unitvalues` | mTLS | unit values Powens held before this backend first saw the position: `id_investment`, `backfilled` (`false` until the one-time pull succeeded) and `unitvalues` (`vdate`, `unitvalue`, oldest first). An unknown id answers an empty list, a malformed one 404 |
| `GET /api/balances/history?after=SEQ&limit=N` | mTLS | balance observations (one per change of balance, currency, type or disabled, never deleted), oldest first, `limit` 1 to 5000 (default 1000, else 400); returns `rows`, `next` (cursor), `more` and `latest` (highest seq: a cursor above it means a restored database, pull again from 0). The app computes days, totals and changes |
| `GET /api/pockets` | mTLS | employee-savings pockets (`id`, `id_investment`, `id_account`, `label`, `quantity`, `value`, `condition`, `availability_date`) of the accounts in the totals ([Loans and pockets](#loans-and-pockets)) |
| `POST /api/edits` | mTLS | the phone's edits, replayed from its offline queue: `{"edits": [{id, kind, item, field, op: set\|clear, value, made_at}]}`, at most 500 and 1 MiB; one result per edit (`applied`, `duplicate` on replay, `rejected` with a `reason`, also when an id comes back with other content), applied in order; a `set` pins the field (source `iphone`), `clear` unpins it; every change traced. Editable, each written whole so it is never incoherent: `account.assignment` `{owner, share}` (`me` 100, `partner` 0, `joint` strictly between), `account.loan_type` (the credit type the user sets, over Powens' `loan.type`: `mortgage`, `consumercredit`, `revolvingcredit` or `other`; only on a credit account, Powens type `loan`, `consumercredit` or `revolvingcredit`, else `not a credit`; `clear` gives Powens' type back; [Loans and pockets](#loans-and-pockets)), `rule.data` (an owner rule, below), `category.data`, `transaction.category` and `budget.data` ([Categories and budgets](#categories-and-budgets)), `category_rule.data` ([Category rules](#category-rules)), `property.data` ([Properties](#properties)) and `manual.data` (an asset or liability the banks do not see, item = a client id: `{type, label, currency, value, owner, share, as_of, mortgage?: {rate, monthly_payment, end_date}}` (`rate` = nominal yearly rate in percent, 3.5 = 3.5 %)); `as_of` and `made_at` may be up to one day ahead of UTC (a user east of UTC just after midnight) |
| `GET /api/user-data?after=SEQ&limit=N` | mTLS | current values of the edited fields (assignments, credit types, manual items, owner rules, categories, transaction categories, budgets, category rules, properties) and of the account assignments made by a rule (source `rule`), changed after the cursor; a cleared or deleted one comes back with a `null` value; same contract as `/api/balances/history` (the app's offline queue: [ios-app_wealth-suite#18](https://github.com/francoisgn/ios-app_wealth-suite/issues/18)) |
| `GET /api/user-data/history?after=SEQ&limit=N` | mTLS | every change of every edited field (value, actor, `made_at`), oldest first: the phone builds value histories (manual items, the market value of a property, the amount a budget had in a past month) from it; same cursor contract |
| `POST /api/webview/{connect,reconnect,manage}` | mTLS | Powens webview URL with a single-use code (`reconnect` needs `?connection_id=`) |
| `POST /api/sync` | mTLS | asks Powens to refresh every connection (data comes back by webhook); each connection then counts as syncing until its next `CONNECTION_SYNCED` ([Connections syncing](#connections-syncing)) |
| `GET /healthz` | container only | liveness |

### Account webhooks

Powens events that make accounts appear sooner and stay accurate. The payloads are those of the
[bank accounts reference](https://docs.powens.com/api-reference/products/data-aggregation/bank-accounts.md) (file read
2026-12-13, "Webhooks": `ACCOUNTS_FETCHED` lines 118-124, `ACCOUNT_ENABLED` 161-165, `ACCOUNT_FOUND` 167-173) and the
[webhooks guide](https://docs.powens.com/documentation/integration-guides/webhooks.md) ("Available webhook events",
line 24). Each is subscribed in the console like the others (`/webhook/<EVENT>`, HMAC provider). An event is applied
once per `id_webhook_data`; a payload without an integer `id` (the account's, or the connection's for
`ACCOUNTS_FETCHED`) is stored raw and changes nothing.

| Event | Payload (Powens) | Effect |
|---|---|---|
| `ACCOUNTS_FETCHED` | "emitted during a sync after bank accounts have been synchronized, but before the transactions are processed": `user`, `connection` (with `connector`, `sources`, `accounts`: the activated *BankAccount* objects that were synced) | the connection and its accounts are stored or updated in place, like `CONNECTION_SYNCED` minus the sync mark: `/api/accounts` lists them and `/api/summary` lists the connection before the first sync ends. A connection with no accepted `CONNECTION_SYNCED` yet and no Powens `state` is `syncing: true` until its first one or `SYNC_TIMEOUT_SECONDS` ([Connections syncing](#connections-syncing)); a list item without an integer `id` is skipped |
| `ACCOUNT_FOUND` | "emitted after a **new** bank account was discovered", with `id`, `id_user`, `id_connection`, `disabled` ("New accounts are disabled by default", so the discovery date) and `type` only | an account the store does not hold is added with those fields: listed in `/api/accounts` with `disabled: true`, so outside the totals, name and balance `null` until it is enabled (`ACCOUNT_ENABLED`): Powens does not synchronize a disabled account ([bank accounts](https://docs.powens.com/api-reference/products/data-aggregation/bank-accounts.md), "Life cycle", lines 92-113, the `disabled` property, line 183, and line 122, "the activated bank accounts"). An account already stored is left as it is (the event carries nothing the store lacks, and replaying it must not disable an enabled account) |
| `ACCOUNT_ENABLED` | "emitted after a bank account was enabled. The `disabled` property in the request will be `null`": a *BankAccount* object | the counterpart of `ACCOUNT_DISABLED`: the payload is applied like an `ACCOUNT_SYNCED` one (same upsert: name, balance, currency, type, `last_update`), so a stub from `ACCOUNT_FOUND` is filled and the account is enabled and counted in the net worth (a `deleted` one stays out). Its transactions and positions, which Powens deleted at the disabling, come back with its next `ACCOUNT_SYNCED` / `CONNECTION_SYNCED`. An unknown account, or a payload whose `disabled` is not null: nothing changes, one log line with the id |

### Connections syncing

`GET /api/summary` › `connections[]` has one entry per connection: `id`, `connector`, `state`, `error`, `last_update`
and, new and optional, `syncing`. `syncing: true` means a sync of that connection is in progress; a connection that
is not syncing sends `false`. An older backend sends no field: read a missing `syncing` as `false`. `state` stays the
Powens `state` (`null` after a successful sync), untouched: Powens has no "syncing" state to add.

Powens exposes no in-progress indicator on a connection. Its Connection object has `state` ("If the last update
failed, the state code. The `null` value indicates a successful sync."), `last_update` ("Last successful update."),
`next_try` and `active`; the `validating` state concerns a user validation, not a sync
([connections](https://docs.powens.com/api-reference/user-connections/connections)). So the backend decides, in two
cases:

| Case | When | Entry |
|---|---|---|
| (a) first sync | Powens lists the connection (`GET /users/me/connections?expand=connector`) with a null `state` and a null `last_update`, and this store has never received it: the first sync after an add | `id`, `connector` (the name Powens gives, else `null`), `state` as Powens gives it, `error: null`, `last_update: null`, `syncing: true` |
| (b) sync requested | `POST /api/sync` asked Powens to refresh the connection and no accepted `CONNECTION_SYNCED` has arrived for it since | the stored entry, plus `syncing: true` |

- (b) is bounded: it drops at the first accepted `CONNECTION_SYNCED`, or else after `SYNC_TIMEOUT_SECONDS` = 600
  (10 minutes, `store.py`). Powens documents no sync duration; 10 minutes covers a slow bank and keeps a lost webhook
  from showing a connection as syncing forever. (Powens' `background` option, which says to poll the connection,
  belongs to the update call, `POST`; this backend refreshes with `PUT`, "Sync a connection", so it is no basis for
  the timeout.)
- (a) ends when the first `CONNECTION_SYNCED` is accepted, or as soon as Powens sets a `state` or a `last_update`.
  Powens sets `state` "If the last update failed" and `last_update` is the "Last successful update"
  ([connections](https://docs.powens.com/api-reference/user-connections/connections)). So a connection Powens lists
  with any `state` (`wrongpass`, `validating`, an unknown one, ...) or with a `last_update` is not a first sync running:
  it is listed with Powens' `state` and `last_update` passed through and `syncing: false`, and the app shows its
  words and Repair, never "First sync running…" for good, even when its webhook was lost or refused. Only a
  connection with both null and no webhook yet is `syncing: true`, and it stays so until one of the above happens.
- Once a webhook is accepted, the connection is listed once, in its stored state, `syncing` false, with one exception:
  an `ACCOUNTS_FETCHED` ([Account webhooks](#account-webhooks)) makes the store know a connection whose first sync is
  still running (unless Powens gives it a `state`): it is stored with `syncing: true` from that moment, which ends at
  the first accepted `CONNECTION_SYNCED` or after `SYNC_TIMEOUT_SECONDS`, like (b). Case (a) is then over, and the
  accounts are already in `/api/accounts`.
- The webview `connect` flow is case (a). A `reconnect` ends in the app, which the backend never sees: the app calls
  `POST /api/sync` after a completed reconnect, and the connection is then case (b).
- Listing the connections calls Powens with the stored user token, with its own timeout of 3 s per phase
  (connect, read, write, pool; DNS resolution is not covered; there is no total deadline; the client's other calls
  keep 30 s), and keeps a success for 5 s for the Powens user it was read for (`LIST_TIMEOUT_SECONDS`,
  `LIST_TTL_SECONDS`, `powens.py`; a replaced user file never serves the old user's list): the app polls, Powens is
  asked at most once per 5 s. `expand=connector` is the documented way to get the connector name
  ([API design, "Responses expansion"](https://docs.powens.com/api-reference/overview/api-design)). If Powens fails,
  hangs, the user file is unreadable or the token is unavailable (no Powens user yet), the answer comes from the store alone, with no case (a)
  entry, and the failure is logged (route and status, or the error type alone; never a body, a file's content or a token); the app gets no error.

### Owner rules

Who owns an account (`me`, `partner`, `joint` with a share) is either pinned from the iPhone (`account.assignment`)
or given by a rule kept on the host. A rule is written whole through `POST /api/edits` as `rule.data`, item = a
client id: `{match: {connector?, iban?, name?}, owner, share}`. Every criterion present must hold: `connector` equal
to the account's connector as `/api/accounts` shows it, `iban` equal (spaces and case ignored), `name` contained in
the account name (case ignored). `op: clear` removes the rule.

- **Manual > rule**: a rule never changes an account pinned from the iPhone; clearing the pin gives the account
  back to the rules. A Powens sync never resets a pin.
- Rules run when a rule is set, changed or removed, when a pin is cleared, and each time an account is synced (a
  new account, a renamed one). They write `account.assignment` with source `rule` and actor `rule` in the trace.
- An account matched by no rule is unassigned (no value): the app shows it "to label" and counts it in the
  household only. Totals per person and household are computed on the phone.
- **An incoherent rule is never accepted**: the edit is `rejected` with its reason, the rest of the batch applied.
  There is no order between rules: an overlap is refused, not resolved.

| Refused | Reason |
|---|---|
| owner outside `me` / `partner` / `joint`, share outside 0 to 100, a criterion that is not text of at most 100 characters, an empty connector, a malformed IBAN | `bad value` |
| `me` without 100, `partner` without 0, `joint` not strictly between | `share does not match owner` |
| no criterion, or an empty name | `rule matches every account` |
| a connector no connection of the host has | `unknown connector` |
| same criteria as another rule, other outcome | `conflicts with rule <id>` |
| a current account matched by this rule and by another with a different outcome | `overlaps rule <id> on account <id>` |

An accepted rule may come back with `notes`: `matches 0 accounts` (kept for accounts to come) or
`n accounts pinned, not changed`. An overlap that appears later (an account renamed so that two rules with different
outcomes match it) leaves the account unassigned: never a guess.

### Categories and budgets

The backend stores the user's categories, the category chosen by hand for a transaction and the budgets, for the
whole history, and serves them back by `GET /api/user-data`. **It computes nothing**: no spending per category, no
remaining budget, no `/api/budget`; the phone does the sums from its copy of the transactions. The rules that
give a category to a transaction are stored the same way ([Category rules](#category-rules)).

| Kind and field | Item | Value (written whole) |
|---|---|---|
| `category.data` | a client id (1 to 64 of `A-Z a-z 0-9 _ -`) | `{label, kind: spending\|income, parent?}`: `parent` is the id of a top-level category, absent on a top-level one (`"parent": null` is refused as `bad value`). Two levels at most. Writing it again renames or moves it, the id stays |
| `transaction.category` | a transaction id | a category id. A `set` pins it (source `iphone`): no rule will change it; `clear` unpins it |
| `budget.data` | a category id | `{amount, currency, rollover}`: one standing monthly amount (0 or more), a three-letter currency, `rollover` true or false. A change applies from the month it is made in: the amounts of the past months are in `/api/user-data/history` (each change with its `made_at`). `clear` removes the budget |

| Refused | Reason |
|---|---|
| a label that is empty, blank or over 100 characters, a kind other than `spending` / `income`, a parent or a category that is not a well-formed id, an amount that is negative or not a number, a malformed currency, a `rollover` that is not a boolean | `bad value` (`missing key`, `unknown key` for the shape) |
| a parent that does not exist (or was deleted) | `unknown parent` |
| a parent that has a parent itself | `parent is itself a child` |
| a parent given to a category that has children | `more than two levels` |
| a category that is its own parent | `parent is the category itself` |
| a transaction or a budget on a category that does not exist | `unknown category` |
| a transaction this backend does not hold (never seen, or removed by the bank) | `unknown item` |
| `clear` of a category that a transaction, a child category, a budget or a category rule still uses | `category in use`, with `in_use: {transactions, children, budgets, rules}` (how many of each) |

A category in use is never deleted: the app lists what uses it (it holds the same data), moves the transactions
and the children elsewhere, removes the budget, changes or removes the rules, then sends the deletion again (the same edit id is accepted once
it applies). A transaction the bank removed does not count and cannot be edited any more: its pin is dropped with
the category (actor `backend` in the trace). Deleting a category that does not exist is applied and writes nothing.

### Category rules

A category rule says what to do with the transactions that meet its conditions. The backend **stores and serves**
the rules (`GET /api/user-data`), it never applies them: no transaction gets a category, a payee or a tag here, the
phone runs the rules over its copy of the transactions. The kind is `category_rule`, not `rule`: `rule.data` is the
[owner rule](#owner-rules), which the backend does run on accounts.

A rule is written whole through `POST /api/edits` as `category_rule.data`, item = a client id (as a category):
`{match, actions, position}`. `op: clear` removes it.

| Key | Content |
|---|---|
| `match` | the conditions, at least one, all of which must hold: `description` (a text of 1 to 100 characters, one visible, or `{text, regex?}`, see below), `amount` (`{over?, under?}`, at least one bound, numbers, inclusive and signed), `account` (an account id), `owner` (`me` / `partner` / `joint`) |
| `actions` | at least one of: `category` (a category id), `payee` (the clean name, a text of 1 to 100 characters, one visible), `tags` (1 to 20 texts of 1 to 100 characters, one visible, no duplicate), `transfer: true` (an internal transfer), `out_of_spending: true` |
| `position` | the rule's place in the order: 1 to 64 of `0-9 A-Z a-z`, compared as ASCII strings (`9` < `B` < `Z` < `a` < `a0`); the rule with the lowest position runs first (see "How the phone applies the rules") |

**The order is one key per rule**, not a list: moving a rule is one edit of that rule (a position between its two
new neighbours, e.g. `aV` between `a` and `b`), which touches no other rule, so an edit replayed late from the
offline queue cannot put the other rules back where they were. Two rules never share a position: the second is
refused, the order is never a guess. Unlike owner rules, two rules may have the same conditions: the order decides.

| Refused | Reason |
|---|---|
| a text that is empty, blank or over 100 characters, an amount bound that is not a number or is beyond ±10^12, `over` above `under`, a `description` regex that does not compile or is over 200 characters, an `amount` with no bound, an account that is not an integer, an owner outside the three, a `payee` condition (`unknown key`), a category that is not a well-formed id, tags that are empty, over 20 or repeated, a flag that is not `true`, a malformed position | `bad value` (`missing key`, `unknown key` for the shape) |
| no condition in `match` | `no condition` |
| nothing in `actions` | `no action` |
| a category that does not exist (or was deleted) | `unknown category` |
| an account this backend does not hold | `unknown account` |
| a position another rule already has | `position taken by rule <id>` |

A category named by a rule is in use: its deletion is refused until the rule is changed or removed
([Categories and budgets](#categories-and-budgets)). An account can vanish on the bank side (a connection deleted):
the rule that names it stays as written and matches nothing; writing it again, even only to move it, is refused as
`unknown account` until the condition is dropped.

**Conditions** (decided by the operator, 2026-12-11):

- `description` is compared with the transaction's `wording`. A plain text (`"description": "CARREFOUR"`) means
  "contains", ignoring case and accents. The object form `{"text": "...", "regex": true}` makes `text` a regular
  expression (`regex` is optional, `false` by default, which is the plain "contains"). Why an object and not a
  second key: the flag belongs to the text it qualifies, so a rule cannot carry a flag with no text; the plain string
  stays valid. A regex is 1 to 200 characters and the backend refuses one that does not compile (`bad value`). The
  backend checks it with Python's `re`, the phone matches it with its own engine (ICU, through `NSRegularExpression`):
  keep to the common syntax (classes, groups, alternation, quantifiers, anchors); a construct only one engine knows
  may pass here and not match there.
- `amount` is the signed value of the transaction, both bounds inclusive: `over` <= value <= `under`, and the sign
  counts (a debit of 30 is `-30`, so "between 10 and 50 spent" is `{over: -50, under: -10}`). `over` equal to `under`
  means exactly that amount; only `over` above `under` is refused.
- There is no `payee` condition: nothing the backend serves is a payee (the feed carries `wording` only), so it is
  refused as `unknown key` until a payee field exists. The `payee` action (a clean name) stays.

**How the phone applies the rules** (the backend does not, it only keeps them in order). For each transaction, the
rules are read in the order of their `position`, and field by field:

- the **category** is strict, one per transaction: the first rule that sets a `category` wins;
- **tags** stack: every matching rule adds its tags;
- the renamed **payee**, `transfer` and `out_of_spending`: the first matching rule that sets each one wins;
- a category the user chose by hand on a transaction (`transaction.category`) beats every rule.

Only `true` sets a flag, `false` is refused: a rule cannot say "not a transfer" to stop a later one.

**Replays and swaps.** Each rule is written whole, last writer wins per rule, as for the other kinds: a late replay of
an older move of the same rule applies as written (no `made_at` comparison). Swapping the positions of two rules takes
three edits (move one to a free position, move the other onto its old one, move the first onto the other's old one),
because the direct swap is refused with `position taken`.

### Properties

The backend stores the user's real-estate properties and the credits set against each, and serves them back by
`GET /api/user-data`; every value ever entered is in `/api/user-data/history` with its `made_at`, which is where the
phone reads the past market values. **It computes nothing**: no worth, no equity, no repayment progress, no price per
m², and `/api/summary` ignores properties. A property is written whole through `POST /api/edits`, kind `property`,
field `data`, item = a client id (1 to 64 of `A-Z a-z 0-9 _ -`):

| Key | Value |
|---|---|
| `label` | 1 to 100 characters, at least one visible |
| `currency` | three capital letters (`EUR`) |
| `purchase_value` | the purchase price, 0 or more, without works, notary or agency fees |
| `market_value` | optional: today's estimate, 0 or more |
| `surface_m2` | optional: above 0, at most 1 000 000 |
| `share` | optional: my own percentage of the property, 1 to 100, the co-owner holds the rest (as in `account.assignment`); absent = 100 |
| `credits_share` | optional: my own percentage of its credits, 1 to 100; absent = the same as `share` |
| `credits` | the ids of the credit accounts set against it, 0 to 50, no duplicate |

Values are those of the whole property: the phone applies the shares. An optional key that is unknown is absent: `null` is refused as `bad value`. `clear` deletes the property and frees its
credits; a repaid credit that Powens has disabled can stay on its property.

| Refused | Reason |
|---|---|
| a value outside the table above | `bad value` (`missing key`, `unknown key` for the shape) |
| an item that is not a well-formed client id | `unknown item` |
| a credit this backend does not hold, or that belongs to another Powens user | `unknown account`, with `credit` (its id) |
| an account that is not a credit (Powens type not `loan`, `consumercredit` or `revolvingcredit`) | `not a credit`, with `credit` |
| a credit already set against another property: a credit is on one property at most | `credit already on another property`, with `credit` and `property` (the id of the one that has it) |

To move a credit, write the property that has it without it first, then the other one: both edits can be in the same
batch. A mortgage or any other credit is accepted: which ones to offer is the phone's choice. When a connection is
deleted, a property that names one of its credits stays as written; writing it again is refused as `unknown account`
until that credit is dropped.

### Investments

- **History**: `investment_history` gets a row each time a position's quantity, unit price, unit value, valuation
  or deleted flag changes; `vdate`, `code`, `label`, `asset_category` and the account's currency are copied along
  (a change of those alone writes nothing). Rows are never deleted. At the first start of this version, each
  position already stored gets its first row (schema version 2 in SQLite's `user_version`, after version 1, the
  transactions feed with `type` and `coming`: a database of any earlier version is brought up in order when it
  is opened, nothing is dropped). A position the previous version kept for an account out of the totals enters
  the history `deleted`.
- **`deleted: true`** in a history row means the position is gone: Powens gave it a deletion date, its account was
  disabled or its connection deleted, or the full list read from the API no longer holds it. The row repeats the
  last known values. A position that comes back gets a new row with `deleted: false`.
- **Gone positions stay in `/api/investments`** (operator decision, 2026-12-08, recorded here: this repository
  has no `docs/DECISIONS.md`): a position is never removed from the current state, it is served with
  `deleted: true`, its last known values and `deleted_at`, the `observed_at` of the history row that first
  marked it gone (a later change of a deleted position does not move it). The flag comes from the history, so
  both routes always agree. The list only grows; a client that wants the live portfolio keeps
  `deleted: false`. Positions that an earlier version had already removed are not restored, and one stored
  with a Powens deletion date before this version gets the first start of this version as `deleted_at`.
- **A disabled account has no live position**: Powens deletes the investments of a disabled account
  ([bank accounts](https://docs.powens.com/api-reference/products/data-aggregation/bank-accounts)), so a sync
  payload whose account is `disabled`, or `deleted` (no longer found at the bank, out of the totals), marks its
  positions deleted, whatever it lists. A list item without an
  integer `id` is skipped in a webhook and refuses a list read from the API.
- **Webhook lists are not the whole portfolio**: Powens documents `investments` in `CONNECTION_SYNCED` and
  `ACCOUNT_SYNCED` as "the new investments that were found"
  ([connections](https://docs.powens.com/api-reference/user-connections/connections),
  [bank accounts](https://docs.powens.com/api-reference/products/data-aggregation/bank-accounts)), so a position
  missing from a webhook is kept. After each new sync webhook the backend reads
  `GET /users/me/connections/{id}/investments` or `GET /users/me/accounts/{id}/investments`
  ([investments](https://docs.powens.com/api-reference/products/wealth-aggregation/investments)) and only a
  position missing from that list is marked deleted. Whether these lists return positions with a deletion date is
  not documented: both cases are handled, to be confirmed on the first real delivery (#18).
- **Only a complete list proves an absence**: Powens lists are paginated
  ([API design](https://docs.powens.com/api-reference/overview/api-design), `limit` at most 1000). The backend
  asks for `limit=1000` and refuses an answer that names a next page or holds 1000 items; next pages are not
  followed. A list is also refused when one of its positions cannot be filed under an account (in a
  connection's list: no integer `id_account`; in an account's list: another account's id, a missing one being
  that account). A refused list changes nothing and is logged.
- **Unit values before the first sight**: for each live position, `GET /users/me/investments/{id}/history`
  ([wealth guide](https://docs.powens.com/documentation/integration-guides/wealth-and-loans)) is pulled once and
  served by `/api/investments/{id}/unitvalues`. Powens keeps these from its own first collection, often one month
  deep, sometimes a single day. A failed pull is tried again after the next sync webhook: a pass stops after
  three failures, and the next one starts with the positions never tried, then those tried longest ago. A
  history of 1000 values or more, or in several pages, is refused like the lists above. Values after the first
  sight are in the history rows (`vdate`, `unitvalue`).
- A Powens call that fails never fails the webhook: the state from the webhook is kept, the failure is logged
  with the route and the status only.
- `python -m powens_webhook status` prints counts (`counts`): `investments` (positions stored, gone ones
  included) should equal `investment_history_positions`; `investment_history_live_positions` counts those not
  deleted.

### One Powens user

The configured user is the `id_user` of `powens-user.json` (read at every request). Rows tied to another Powens
user (a user recreated at Powens leaves its old connection behind) stay in the SQLite file but are never served
by `/api/*` (data, `user-data` and its history), counted in the totals or counted by the rules: a connection
belongs to its `id_user`, an account to its connection, transactions, positions and histories to their account. A
webhook for another user (top-level `id_user` of the account events and `CONNECTION_DELETED`, `user.id` of
`CONNECTION_SYNCED`; when it names none, a stored or remembered connection or account of another user) is answered
200 so that Powens stops retrying and is not stored. Only the ids it names and their owner are remembered
(`other_user_ids`), so that the rest of that user's events is refused in any order. The log line gives the event,
the user id and how many connections, accounts and transactions are set aside, never the body; `status` prints
the same counts (`set_aside`). An edit on a hidden account is refused as an unknown item. A connection stored
without a user stays visible. With no user file nothing is filtered, and the same happens, with an error in the
log, if the file cannot be read: serving everything is chosen over answering 500 to the phone. Nothing is
deleted by any of this: removing the old rows is an explicit operator step.

<a id="run-your-own"></a>

## Quick start

Everyone runs their own copy with their own **free Powens sandbox** and their own host: one user, no paid plan.
What you need: a [Powens](https://www.powens.com/) console account, a Docker host you control (tested on a Synology NAS,
DSM 7, docker-compose 1.28), a DNS name such as `wealth.<domain>.<tld>` pointing to your public IP, a router that
forwards public port 443 to the host, a TLS certificate for that name, and a Mac (the scripts use the macOS
keychain).

**Decision** (2026-12-09): the project targets a Powens sandbox domain, single user, self-hosted. No production
domain is planned; each reader uses their own sandbox account (#21).

### 1. Powens console

Console: <https://console.budget-insight.com/>. Steps from the Powens
[quick start](https://docs.powens.com/documentation/integration-guides/quick-start):

1. Sign up, create the organization, then **register a domain**: it is created as a sandbox and "automatically
   suffixed with `-sandbox.biapi.pro`". Keep the part before `.biapi.pro` (e.g. `myproject-sandbox`): it is the
   `domain` value below.
2. **Register a client application**: it gives the *Client ID* and *Client secret*. Set its redirect URL to
   `patrimoine://powens-callback` (the iPhone app's URL scheme; Powens accepts "HTTPS protocol, or an
   app-specific scheme"). Not your backend's URL: the webview returns to the app.
3. **Configuration token**: "only available in the Settings section of the console"
   ([configuration API](https://docs.powens.com/api-reference/api-setup/configuration)). It is used once, to
   create the HMAC provider (step 3).

Do not add the webhooks yet: they need the HMAC provider (step 3).

### 2. Secrets in the macOS keychain

Service `wealth-suite` (or `$KEYCHAIN_SERVICE` from `deploy/env.local.sh`), one item per account. Each command
prompts for the value: it never goes in argv, a file or the shell history.

| Account | Value | Read by |
|---|---|---|
| `domain` | the subdomain only, e.g. `myproject-sandbox` | `deploy/set-secrets.sh`, `deploy/powens-hmac.sh` |
| `client-id`, `client-secret` | the client application | `deploy/set-secrets.sh` |
| `config-token` | the configuration token | `deploy/powens-hmac.sh` only |
| `webhook-secret` | the HMAC provider key: written by `deploy/powens-hmac.sh`, never by hand | `deploy/set-secrets.sh` |

```bash
cp deploy/env.local.sh.example deploy/env.local.sh && $EDITOR deploy/env.local.sh   # host values, never committed
for a in domain client-id client-secret config-token; do security add-generic-password -s wealth-suite -a $a -w; done
```

Where every secret lives, names only: [docs/SECRETS.md](docs/SECRETS.md).

### 3. HMAC webhook provider

```bash
deploy/powens-hmac.sh
```

It creates the provider (`POST /2.0/webhooks/auth`, type `hmac_signature`, Bearer configuration token,
[webhooks guide](https://docs.powens.com/documentation/integration-guides/webhooks)) and stores its
`config.secret_key` straight into `webhook-secret`. Powens shows that key once ("you will not be able to access it
anymore after this"): the script never prints it and refuses to run if `webhook-secret` already exists.

- HTTP 4xx (wrong token or domain): it prints the status only; nothing is created.
- HTTP 5xx, or no answer (network failure or timeout): the provider may have been created. Check the
  console before running it again, or a second provider is created.
- Provider created but the keychain write failed: the key is lost. Delete the provider whose id it prints in the
  console, then run it again.

### 4. Webhooks

Console → Webhooks: one per event, URL `https://wealth.<domain>.<tld>/webhook/<EVENT>`, each associated with the
HMAC provider (the association is made in the console, per the
[webhooks guide](https://docs.powens.com/documentation/integration-guides/webhooks)):
`CONNECTION_SYNCED`, `ACCOUNTS_FETCHED`, `ACCOUNT_SYNCED`, `ACCOUNT_FOUND`, `ACCOUNT_ENABLED`, `CONNECTION_DELETED`,
`ACCOUNT_DISABLED`, `USER_DELETED`.

### 5. Client CA, deploy, secrets, Powens user

```bash
# Client CA for /api (once): key in the keychain, certificate in mtls/client-ca.pem (git-ignored)
mtls/make-ca.sh

# Deploy (ssh to the host), push the 4 secrets, check
deploy/deploy.sh && deploy/set-secrets.sh && deploy/deploy.sh --status

# Powens user (once): permanent token stored on the host data volume (mode 600); refuses if one exists
ssh <host> 'sudo docker exec wealth-suite python -m powens_webhook init-user'

# A client certificate per device; the iPhone app imports the .p12 itself
mtls/issue-client.sh iphone ~/somewhere-private
```

The server certificate is read from `certs/fullchain.pem` and `certs/privkey.pem` in the stack directory: issue
it with your own ACME client (DNS-01 works behind a home router). Until then `deploy.sh` installs a 30-day
self-signed placeholder. Caddy never runs ACME itself.

### 6. Check

- An unsigned webhook is refused: `curl -s -o /dev/null -w '%{http_code}\n' -X POST
  https://wealth.<domain>.<tld>/webhook/ACCOUNT_SYNCED` prints `401` (`503` means `webhook-secret` is not on the
  host yet: `deploy/set-secrets.sh`).
- Add a bank **from the iPhone app** (webview). Powens provides a fake "Connecteur de test" in every domain (any
  username, password `1234`, [quick start](https://docs.powens.com/documentation/integration-guides/quick-start)).
- `deploy/deploy.sh --status` then shows every `configured` value `true` (`powens_user` included), `accounts`
  above 0 and `last_webhook_at` set. The container log has `webhook <EVENT> id=… stored signature=<candidate>`.

A connection added from the **Powens console** belongs to the console's test user, not to the backend's user:
its accounts still reach the webhooks, but the app cannot manage them. Add banks from the app.

### Powens sandbox: what is documented

| Question | Answer | Source |
|---|---|---|
| Rate limits | 30 calls/min, 86400 calls/day (default client) | [fair usage policy](https://docs.powens.com/api-reference/overview/fair-usage-policy) |
| Intended use | developing and testing an integration; "not intended for" production-like scenarios ("it does not contain real user data") | same page |
| Number of users and connections | not documented | open question for Powens |
| Connectors (real banks or test banks only) | not documented in the docs; "Connecteur de test" exists in all domains. **Observed on this install** (operator, 2026-12-09): real bank connectors work in the sandbox | [quick start](https://docs.powens.com/documentation/integration-guides/quick-start); operator observation |
| Data retention on a sandbox | not documented | open question for Powens |
| Personal use of a sandbox with real bank accounts | not documented in the docs: it works on this install (operator observation), what Powens permits is not sourced | open question for Powens |
| Production domain | not offered in the console of this account ("contact sales"): production goes through Powens sales (operator observation, 2026-12-09) | operator observation |

### Loans and pockets

Both come from what the sync webhooks already carry: the backend makes no extra call to Powens for them.

- **`loan`** in `/api/accounts`: the *Loan* object of the Powens
  [BankAccount](https://docs.powens.com/api-reference/products/data-aggregation/bank-accounts) ("For `loan`
  accounts, the loan details"), with every documented field as sent, `null` when Powens did not send it:
  `total_amount`, `available_amount`, `used_amount`, `subscription_date`, `maturity_date`, `start_repayment_date`,
  `deferred`, `next_payment_amount`, `next_payment_date`, `rate`, `nb_payments_left`, `nb_payments_done`,
  `nb_payments_total`, `last_payment_amount`, `last_payment_date`, `account_label`, `insurance_label`,
  `insurance_amount`, `insurance_rate` (between 0 and 1), `duration` (months), `type` (`mortgage`,
  `consumercredit`, `revolvingcredit` or `loan`). An account without a loan object has `"loan": null`. The
  amortisation schedule is not served (#25). The user can set a credit's type over Powens' (`account.loan_type`
  through `POST /api/edits`, served by `/api/user-data`, #71): the phone uses it to tell a mortgage from other
  credits; `/api/accounts` keeps Powens' `loan.type` as sent and the backend computes nothing from the user's. If
  Powens later reports the account as another type, the set type is kept and served, a new `set` is refused
  (`not a credit`) and a `clear` is accepted; once the connection is deleted, a `clear` answers `unknown item` and the
  value stays, as for `account.assignment`.
- **`/api/pockets`**: `{"pockets": [...]}`, ordered by account, position and id. The fields are those of the Powens
  [Pocket](https://docs.powens.com/api-reference/products/wealth-aggregation/pockets) object; `condition` is
  `unknown`, `date`, `acquired`, `available` or `retirement`, served as sent (Powens may add values: keep a
  fallback), `availability_date` is a date or `null`. Pockets arrive in `investments[].pockets` of the sync
  webhooks, documented as "the new pockets that were found": a pocket is kept until Powens sends it with a
  `deleted` date, its account is disabled or its connection is deleted. A pocket that vanishes at the bank without
  such a message stays listed (reading the full list from the Powens API is left to #25). Pockets of an account
  out of the totals (`disabled`) are not listed. Pockets dropped with a disabled account come back only when Powens sends them again; those of a position the
  account no longer holds (absent from the full list read from the Powens API, or dated `deleted` in it) go with it. After an upgrade, the first start fills the list from the latest stored payload
  of each position only.

### Migrating an existing install

From an install made before the `wealth-suite` names (other compose project, stack directory or keychain service):
stop and remove the old compose project first (it holds `PUBLIC_PORT`), move its `data/`, `certs/`, `caddy/` and
`secrets.env` into the new `STACK_ROOT`, then `deploy/deploy.sh`. Either copy the keychain items to the
`wealth-suite*` services, or set `KEYCHAIN_SERVICE` in `deploy/env.local.sh` to the old service (the `mtls/`
scripts read it too).

## Source map

<!-- readme:begin sitemap -->
```text
README.md       — this page
AGENTS.md       — rules for coding agents (imports the Belayline harness)
CLAUDE.md       — Claude Code entry point, project conventions and CI
CONTRIBUTING.md — how to contribute (issue, branch, checks, PR)
SECURITY.md     — how to report a vulnerability privately
LICENSE.md      — PolyForm Noncommercial 1.0.0
Caddyfile       — TLS and mTLS at the edge, routes to the app
Dockerfile      — the app image (non-root, pinned base)
compose.yaml    — the stack: Caddy and the app, hardened containers
pyproject.toml  — pytest configuration
app/            — the Python service, `powens_webhook/`: server, HMAC signature, SQLite store, Powens client
deploy/         — deploy, secrets and Powens HMAC provider scripts; copy env.local.sh.example to env.local.sh
mtls/           — client CA and per-device client certificate scripts
scripts/        — shared shell output helpers (`lib/ui.sh`)
tests/          — offline tests (pytest, mocked Powens)
docs/           — secrets reference (SECRETS.md), diagrams and their sources (diagrams/), banner images
```
<!-- readme:end sitemap -->

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -r app/requirements-dev.txt && .venv/bin/pytest
pre-commit run --all-files   # what CI runs: ruff, pytest, ShellCheck, hadolint, actionlint, zizmor, gitleaks
```

Everything is tested offline (`tests/`): signature, idempotency, state updates, balance and investment history,
schema versions, loans and pockets, Powens calls (mock transport), mTLS header checks.

## Security notes

- The signed string is `METHOD.endpoint.date.body`. The Powens docs do not say whether `endpoint` is the path or
  the full URL: the real deliveries sign the **path**, the only form accepted (#3). Whether a gzip body is signed
  compressed is not known yet (no gzip delivery seen): both forms are accepted, compared in constant time, and each
  accepted delivery logs which one matched.
- The app port is never published. Caddy strips any incoming `X-Mtls-Subject` and sets it only for a verified
  client certificate; the app refuses `/api` without it.
- Lost phone: delete the CA key from the keychain, `mtls/make-ca.sh`, reissue the other devices, redeploy.
- Logs carry event names and ids, never bodies or tokens.
- Found a flaw? [SECURITY.md](SECURITY.md), privately.

## Contributing

Contributions are welcome, through issues first: describe the intent and the definition of done, claim it, write
the test before the code, open a draft PR. The full path is in [CONTRIBUTING.md](CONTRIBUTING.md); coding agents
also read [AGENTS.md](AGENTS.md).

## License

[PolyForm Noncommercial 1.0.0](LICENSE.md): free to use, study, modify and share for any noncommercial purpose
(personal use, research, education, charities, public institutions), keeping the license and the `Required Notice`
line. Commercial use needs a separate license: open an issue to ask.

## Support

If this project saves you an afternoon, you can [buy me a coffee](https://buymeacoffee.com/francoisgn) ☕

<p align="center">
  <a href="https://buymeacoffee.com/francoisgn"><img alt="Buy me a coffee" src="https://img.shields.io/badge/Buy%20me%20a%20coffee-%E2%98%95-FFDD00?logo=buymeacoffee&amp;logoColor=black"></a>
</p>
