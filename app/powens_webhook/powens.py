"""Minimal Powens API client: one permanent user, webview links, manual sync.

Endpoints: docs.powens.com, API reference "Authentication", "Webview", "Connections".
The user token is a secret: it lives in DATA_DIR/powens-user.json (mode 600) and is never logged.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode

import httpx

from .config import Settings


class PowensError(RuntimeError):
    pass


# docs.powens.com, API design, "Lists pagination": lists are paged, "limit has a maximum value of 1000"
PAGE_LIMIT = 1000
# #53: the connections list is read on every `GET /api/summary`, and the app's own request timeout is 30 s. httpx
# applies this timeout to each phase (connect, read, write, pool) separately, and DNS resolution is not covered: it is
# not a total deadline. The app polls every few seconds, so a success is kept briefly, per Powens user.
LIST_TIMEOUT_SECONDS = 3.0
LIST_TTL_SECONDS = 5.0


class PowensClient:
    def __init__(self, settings: Settings, transport: httpx.BaseTransport | None = None) -> None:
        self.s = settings
        self.http = httpx.Client(base_url=settings.api_base, timeout=30, transport=transport)
        self.list_ttl = LIST_TTL_SECONDS
        self.clock: Callable[[], float] = time.monotonic
        self._listed: tuple[Any, float, list[dict[str, Any]]] | None = None  # (user id, read at, list)

    # --- user token

    def user(self) -> dict[str, Any] | None:
        try:
            return json.loads(self.s.user_file.read_text())
        except FileNotFoundError:
            return None

    def _token(self) -> str:
        user = self.user()
        if not user:
            raise PowensError("no Powens user yet: run `python -m powens_webhook init-user`")
        return user["auth_token"]

    def init_user(self) -> dict[str, Any]:
        """Create the permanent Powens user (once). Refuses if one already exists."""
        if self.user():
            raise PowensError(f"a Powens user already exists in {self.s.user_file}")
        if not (self.s.client_id and self.s.client_secret):
            raise PowensError("POWENS_CLIENT_ID / POWENS_CLIENT_SECRET are not set")
        r = self.http.post("/auth/init", json={"client_id": self.s.client_id, "client_secret": self.s.client_secret})
        self._check(r)
        data = r.json()
        if data.get("type") != "permanent":
            raise PowensError(f"expected a permanent token, got {data.get('type')!r}")
        user = {"id_user": data["id_user"], "auth_token": data["auth_token"]}
        fd = os.open(self.s.user_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(user, f)
        return {"id_user": user["id_user"]}

    # --- webview

    def _temporary_code(self) -> str:
        r = self.http.get(
            "/auth/token/code", params={"type": "singleAccess"}, headers={"Authorization": f"Bearer {self._token()}"}
        )
        self._check(r)
        return r.json()["code"]

    def webview_url(self, flow: str, connection_id: int | None = None) -> str:
        params: dict[str, Any] = {
            "domain": f"{self.s.powens_domain}.biapi.pro",
            "client_id": self.s.client_id,
            "redirect_uri": self.s.redirect_uri,
            "code": self._temporary_code(),
        }
        if connection_id is not None:
            params["connection_id"] = connection_id
        return f"https://webview.powens.com/{self.s.webview_lang}/{flow}?{urlencode(params)}"

    # --- sync

    def sync_all(self) -> list[int]:
        """Ask Powens to refresh every connection; data comes back through CONNECTION_SYNCED."""
        auth = {"Authorization": f"Bearer {self._token()}"}
        r = self.http.get("/users/me/connections", headers=auth)
        self._check(r)
        ids = [c["id"] for c in r.json().get("connections", [])]
        for cid in ids:
            self._check(self.http.put(f"/users/me/connections/{cid}", headers=auth))
        return ids

    def connections(self) -> list[dict[str, Any]]:
        """The user's connections as Powens lists them (`id`, `state`, `last_update`, `connector.name`, ...); entries
        without an integer id are dropped. Timeout of 3 s per phase (no total deadline, DNS not covered); a success is
        kept `list_ttl` seconds for the Powens user it was read for (#53). An unreadable user file raises: the caller
        answers without Powens.

        docs.powens.com, API reference "Connections": `GET /users/{userId}/connections`, answer `connections`; the
        Connection object has no in-progress indicator (`state` is set after a failed update only, `last_update` is
        the last successful one). `expand=connector` adds the connector, name included: API design, "Responses
        expansion" (`expand` query parameter, comma-separated).
        """
        now = self.clock()
        user = self.user()
        uid = user.get("id_user") if isinstance(user, dict) else None
        if uid is not None and self._listed is not None:
            cached_uid, read_at, cached = self._listed
            if cached_uid == uid and now - read_at < self.list_ttl:
                return cached
        found = self._whole_list(
            "/users/me/connections", "connections", extra={"expand": "connector"}, timeout=LIST_TIMEOUT_SECONDS
        )
        ok = [c for c in found if isinstance(c, dict) and type(c.get("id")) is int]
        self._listed = (uid, now, ok)
        return ok

    # --- investments (docs.powens.com: API reference "Investments", guide "Wealth and loans")

    def _get(self, path: str, params: dict[str, Any] | None = None, timeout: float | None = None) -> Any:
        """GET with the user token. The error names the route and the status only: a body may carry bank data."""
        try:
            r = self.http.get(
                path,
                params=params,
                headers={"Authorization": f"Bearer {self._token()}"},
                **({} if timeout is None else {"timeout": timeout}),
            )
        except httpx.HTTPError as e:
            raise PowensError(f"Powens GET {path}: {type(e).__name__}") from None
        if r.is_error:
            raise PowensError(f"Powens GET {path}: {r.status_code}")
        try:
            return r.json()
        except ValueError:
            raise PowensError(f"Powens GET {path}: not JSON") from None

    def _whole_list(
        self, path: str, key: str, extra: dict[str, Any] | None = None, timeout: float | None = None
    ) -> list[Any]:
        """A list that is known to be complete, or an error: callers conclude from what is absent.

        Asks for the largest page; an answer that names a next page, or that fills the page, may be cut short.
        Following the next link is left out until a real answer shows one (the link is an absolute URL).
        """
        data = self._get(path, params={"limit": PAGE_LIMIT} | (extra or {}), timeout=timeout)
        items = data.get(key) if isinstance(data, dict) else None
        if not isinstance(items, list):
            # an unreadable answer must never be taken for an empty list
            raise PowensError(f"Powens GET {path}: unexpected shape")
        for name in ("_links", "_link"):  # the docs spell it both ways
            links = data.get(name)
            if links is not None and not isinstance(links, dict):
                raise PowensError(f"Powens GET {path}: unexpected shape")
            if links and links.get("next") is not None:
                raise PowensError(f"Powens GET {path}: more than one page")
        if len(items) >= PAGE_LIMIT:
            raise PowensError(f"Powens GET {path}: more than one page")
        return items

    def investments(self, scope: str, scope_id: int) -> list[dict[str, Any]]:
        """Every investment of one account or connection (`scope`: "accounts" or "connections")."""
        path = f"/users/me/{scope}/{scope_id}/investments"
        found = self._whole_list(path, "investments")
        if not all(isinstance(i, dict) and type(i.get("id")) is int for i in found):
            raise PowensError(f"Powens GET {path}: unexpected shape")
        return found

    def investment_unitvalues(self, investment_id: int) -> list[dict[str, Any]]:
        """Unit values Powens kept for one investment since it first collected it (`vdate`, `unitvalue`)."""
        return self._whole_list(f"/users/me/investments/{investment_id}/history", "investmentvalues")

    @staticmethod
    def _check(r: httpx.Response) -> None:
        if r.is_error:
            # body only: it carries Powens' error code, never our token
            raise PowensError(f"Powens {r.request.method} {r.request.url.path}: {r.status_code} {r.text[:300]}")
