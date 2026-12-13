"""HTTP app, behind Caddy (see Caddyfile).

- POST /webhook/{EVENT}: public, Powens HMAC signature required. After a stored sync event, once the answer
  is sent: the full investment list is read from the Powens API, then missing unit-value histories are pulled.
- /api/*: Caddy only forwards it with a verified client certificate (mTLS) and sets X-Mtls-Subject;
  the app checks that header too (defense in depth: the app port is never published).
- GET /healthz: container healthcheck, not routed by Caddy.
"""

from __future__ import annotations

import gzip
import io
import json
import logging
import re
import threading
import zlib
from collections.abc import Callable
from datetime import UTC, datetime

from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Route

from . import signature
from .config import Settings
from .powens import PowensClient, PowensError
from .store import Store, UnusableList

log = logging.getLogger("powens_webhook")
# what happens after the webhook was answered: its own name, one webhook = one line in the parent logger
follow_log = logging.getLogger("powens_webhook.investments")
EVENT_RE = re.compile(r"^[A-Z_]{1,64}$")
MAX_BODY = 64 * 1024 * 1024
MAX_GUNZIP = 256 * 1024 * 1024
# an id in a path: ASCII digits only, at most 18 (same rule as `_cursor`)
ID_RE = re.compile(r"[0-9]{1,18}")
# one pass of the unit-value backfill stops after this many failed positions (Powens down: do not insist);
# the next pass starts with the positions this one did not reach (`Store.pending_unitvalues`)
BACKFILL_MAX_FAILURES = 3
MAX_EDITS = 500
MAX_EDITS_BODY = 1024 * 1024
EDIT_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _cursor(request: Request) -> tuple[int, int] | None:
    """(after, limit) of a feed, or None if invalid. ASCII digits only: int() would accept "+1", "1_0",
    spaces and non-ASCII digits; 18 digits fit SQLite."""
    after_s = request.query_params.get("after", "0")
    limit_s = request.query_params.get("limit", "1000")
    if not re.fullmatch(r"[0-9]{1,18}", after_s) or not re.fullmatch(r"[0-9]{1,4}", limit_s):
        return None
    limit = int(limit_s)
    return (int(after_s), limit) if 1 <= limit <= 5000 else None


def configured_user(powens: PowensClient) -> int | None:
    """The configured Powens user's id (user file), or None: no user yet (tests, first run), or an unreadable file.
    None means no filtering, as before #54; an unreadable file is logged (its content never is)."""
    try:
        user = powens.user()
    except (OSError, ValueError) as e:
        log.error("Powens user file unreadable (%s): data of every user is served", type(e).__name__)
        return None
    uid = user.get("id_user") if isinstance(user, dict) else None
    return uid if type(uid) is int else None


def create_app(settings: Settings | None = None, client: PowensClient | None = None) -> Starlette:
    s = settings or Settings.from_env()
    powens = client or PowensClient(s)
    store = Store(s.db_path, current_user=lambda: configured_user(powens))
    follow_up_lock = threading.Lock()

    def follow_up(event: str, payload: dict) -> None:
        """After a stored sync webhook: full investment list from the API, then the unit-value backfill.

        The webhook lists are documented as "the new investments that were found"; only the API list tells that
        a position is gone. Nothing here can fail the webhook: it runs after the answer, errors are logged
        (route and status, never a body) and everything is tried again after the next sync webhook.
        """
        with follow_up_lock:  # one at a time: an older API answer must not land after a newer one
            if powens.user() is None:
                follow_log.warning("no Powens user: investments not refreshed after %s", event)
                return
            try:
                if event == "CONNECTION_SYNCED":
                    conn_id = (payload.get("connection") or {}).get("id")
                    if isinstance(conn_id, int):
                        store.replace_investments(powens.investments("connections", conn_id), connection=conn_id)
                elif isinstance(payload.get("id"), int):
                    store.replace_investments(powens.investments("accounts", payload["id"]), account=payload["id"])
            except (PowensError, UnusableList) as e:
                follow_log.error("investments refresh after %s failed: %s", event, e)
            failures = 0
            for inv_id in store.pending_unitvalues():
                store.unitvalues_attempted(inv_id)
                try:
                    store.save_unitvalues(inv_id, powens.investment_unitvalues(inv_id))
                except PowensError as e:
                    follow_log.error("unit-value backfill failed: %s", e)
                    failures += 1
                    if failures >= BACKFILL_MAX_FAILURES:
                        break

    async def webhook(request: Request) -> PlainTextResponse:
        event = request.path_params["event"]
        if not EVENT_RE.match(event):
            return PlainTextResponse("unknown event\n", status_code=404)
        if not s.webhook_secret:
            # fail closed; Powens retries later
            log.error("webhook %s refused: POWENS_WEBHOOK_SECRET is not set", event)
            return PlainTextResponse("not configured\n", status_code=503)
        raw = await request.body()
        if len(raw) > MAX_BODY:
            return PlainTextResponse("too large\n", status_code=413)
        body = raw
        if request.headers.get("content-encoding", "").lower() == "gzip":
            try:
                with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
                    body = gz.read(MAX_GUNZIP + 1)
            except (OSError, EOFError, zlib.error):
                return PlainTextResponse("bad gzip\n", status_code=400)
            if len(body) > MAX_GUNZIP:
                return PlainTextResponse("too large\n", status_code=413)
        now = datetime.now(UTC)
        date = request.headers.get("bi-signature-date")
        sent = request.headers.get("bi-signature")
        candidate = signature.match(
            secret=s.webhook_secret,
            method=request.method,
            # #3: Powens signs the request path (every real delivery); the full URL is not accepted
            endpoints={"path": request.url.path},
            date=date,
            bodies={"raw": raw} if body is raw else {"raw": raw, "gunzipped": body},
            signature=sent,
            now=now,
            max_skew_seconds=s.max_skew_seconds,
        )
        if candidate is None:
            # #53: the reason is one of five fixed phrases; the signature, the date and the body are never logged
            log.warning(
                "webhook %s refused: %s",
                event,
                signature.refusal(date=date, signature=sent, now=now, max_skew_seconds=s.max_skew_seconds),
            )
            return PlainTextResponse("bad signature\n", status_code=401)
        try:
            payload = json.loads(body)
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            log.warning("webhook %s refused: bad json signature=%s", event, candidate)
            return PlainTextResponse("bad json\n", status_code=400)
        if aside := store.refuse_other_user(event, payload):
            # acknowledged (2xx): Powens stops retrying; nothing stored; ids and counts only, never the body (#54)
            log.warning(
                "webhook %s id=%s ignored: id_user=%s is not the configured Powens user;"
                " set aside in the store: connections=%d accounts=%d transactions=%d signature=%s",
                event,
                payload.get("id_webhook_data"),
                aside["id_user"],
                aside["connections"],
                aside["accounts"],
                aside["transactions"],
                candidate,
            )
            return PlainTextResponse("ok\n")
        new = store.ingest(event, payload, s.event_retention_days)
        log.info(
            "webhook %s id=%s %s signature=%s",
            event,
            payload.get("id_webhook_data"),
            "stored" if new else "duplicate",
            candidate,
        )
        if new and event in ("CONNECTION_SYNCED", "ACCOUNT_SYNCED"):
            return PlainTextResponse("ok\n", background=BackgroundTask(follow_up, event, payload))
        return PlainTextResponse("ok\n")

    def require_mtls(request: Request) -> JSONResponse | None:
        if not request.headers.get("x-mtls-subject"):
            return JSONResponse({"error": "client certificate required"}, status_code=403)
        return None

    async def api_summary(request: Request) -> JSONResponse:
        if denied := require_mtls(request):
            return denied
        # #53: Powens' list decides which connections the store has not seen yet (syncing, case a). Powens down or no
        # token: the answer comes from the store alone; the log has the route and status, never a body or a token
        try:
            listed = await run_in_threadpool(powens.connections)
        except PowensError as e:
            log.warning("summary: Powens connections not listed, answering from the store: %s", e)
            listed = None
        except Exception as e:  # noqa: BLE001 - an unreadable user file or token: type only, never its content
            log.warning("summary: Powens connections not listed (%s), answering from the store", type(e).__name__)
            listed = None
        return JSONResponse(store.summary() | {"connections": store.connections(listed)})

    async def api_accounts(request: Request) -> JSONResponse:
        return require_mtls(request) or JSONResponse({"accounts": store.accounts()})

    async def api_transactions(request: Request) -> JSONResponse:
        if denied := require_mtls(request):
            return denied
        q = request.query_params
        try:
            limit = min(max(int(q.get("limit", "200")), 1), 1000)
            account = int(q["account"]) if "account" in q else None
        except ValueError:
            return JSONResponse({"error": "limit and account must be integers"}, status_code=400)
        since = q.get("since")
        if since and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", since):
            return JSONResponse({"error": "since must be YYYY-MM-DD"}, status_code=400)
        return JSONResponse({"transactions": store.transactions(since, account, limit)})

    def history(request: Request, read: Callable[[int, int], dict]) -> JSONResponse:
        """One page of a history or feed read by cursor: `?after=SEQ&limit=N`."""
        if denied := require_mtls(request):
            return denied
        cursor = _cursor(request)
        if cursor is None:
            return JSONResponse({"error": "after must be 0 or more, limit 1 to 5000"}, status_code=400)
        return JSONResponse(read(*cursor))

    async def api_transactions_feed(request: Request) -> JSONResponse:
        return history(request, store.transactions_feed)

    async def api_balance_history(request: Request) -> JSONResponse:
        return history(request, store.balance_history)

    async def api_investment_history(request: Request) -> JSONResponse:
        return history(request, store.investment_history)

    async def api_investment_unitvalues(request: Request) -> JSONResponse:
        if denied := require_mtls(request):
            return denied
        inv_id = request.path_params["id"]
        if not ID_RE.fullmatch(inv_id):
            return JSONResponse({"error": "investment id must be an integer"}, status_code=404)
        return JSONResponse(store.unitvalues(int(inv_id)))

    async def api_edits(request: Request) -> JSONResponse:
        if denied := require_mtls(request):
            return denied
        raw = await request.body()
        if len(raw) > MAX_EDITS_BODY:
            return JSONResponse({"error": "body too large"}, status_code=413)
        try:
            body = json.loads(raw)
        except (ValueError, RecursionError):  # RecursionError: deeply nested arrays
            return JSONResponse({"error": "body must be JSON"}, status_code=400)
        edits = body.get("edits") if isinstance(body, dict) else None
        if not isinstance(edits, list):
            return JSONResponse({"error": 'body must be {"edits": [...]}'}, status_code=400)
        if len(edits) > MAX_EDITS:
            return JSONResponse({"error": f"at most {MAX_EDITS} edits per batch"}, status_code=413)
        if not all(
            isinstance(e, dict) and isinstance(e.get("id"), str) and EDIT_ID_RE.fullmatch(e["id"]) for e in edits
        ):
            return JSONResponse({"error": "each edit needs an id: 1 to 64 of A-Z a-z 0-9 _ -"}, status_code=400)
        return JSONResponse({"results": store.apply_edits(edits)})

    async def api_user_data(request: Request) -> JSONResponse:
        if denied := require_mtls(request):
            return denied
        cursor = _cursor(request)
        if cursor is None:
            return JSONResponse({"error": "after must be 0 or more, limit 1 to 5000"}, status_code=400)
        return JSONResponse(store.user_data(*cursor))

    async def api_user_data_history(request: Request) -> JSONResponse:
        if denied := require_mtls(request):
            return denied
        cursor = _cursor(request)
        if cursor is None:
            return JSONResponse({"error": "after must be 0 or more, limit 1 to 5000"}, status_code=400)
        return JSONResponse(store.user_data_history(*cursor))

    async def api_investments(request: Request) -> JSONResponse:
        return require_mtls(request) or JSONResponse({"investments": store.investments()})

    async def api_pockets(request: Request) -> JSONResponse:
        return require_mtls(request) or JSONResponse({"pockets": store.pockets()})

    async def api_webview(request: Request) -> JSONResponse:
        if denied := require_mtls(request):
            return denied
        flow = request.path_params["flow"]
        if flow not in ("connect", "reconnect", "manage"):
            return JSONResponse({"error": "flow must be connect, reconnect or manage"}, status_code=404)
        try:
            conn = int(request.query_params["connection_id"]) if flow == "reconnect" else None
            return JSONResponse({"url": powens.webview_url(flow, conn)})
        except (KeyError, ValueError):
            return JSONResponse({"error": "reconnect needs an integer connection_id"}, status_code=400)
        except PowensError as e:
            log.error("webview: %s", e)
            return JSONResponse({"error": "Powens call failed"}, status_code=502)

    async def api_sync(request: Request) -> JSONResponse:
        if denied := require_mtls(request):
            return denied
        asked = datetime.now(UTC)  # before the call: its webhook can land before it returns
        try:
            ids = powens.sync_all()
            store.mark_sync_requested(ids, asked)
            return JSONResponse({"syncing": ids}, status_code=202)
        except PowensError as e:
            log.error("sync: %s", e)
            return JSONResponse({"error": "Powens call failed"}, status_code=502)

    async def healthz(request: Request) -> PlainTextResponse:
        return PlainTextResponse("ok\n")

    return Starlette(
        routes=[
            Route("/webhook/{event}", webhook, methods=["POST"]),
            Route("/api/summary", api_summary),
            Route("/api/accounts", api_accounts),
            Route("/api/transactions", api_transactions),
            Route("/api/transactions/feed", api_transactions_feed),
            Route("/api/investments", api_investments),
            Route("/api/investments/history", api_investment_history),
            Route("/api/investments/{id}/unitvalues", api_investment_unitvalues),
            Route("/api/balances/history", api_balance_history),
            Route("/api/edits", api_edits, methods=["POST"]),
            Route("/api/user-data", api_user_data),
            Route("/api/user-data/history", api_user_data_history),
            Route("/api/pockets", api_pockets),
            Route("/api/webview/{flow}", api_webview, methods=["POST"]),
            Route("/api/sync", api_sync, methods=["POST"]),
            Route("/healthz", healthz),
        ]
    )
