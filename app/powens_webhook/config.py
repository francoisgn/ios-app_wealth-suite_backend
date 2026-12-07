"""Runtime settings, from the environment (secrets.env on the NAS, never committed)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    public_base_url: str
    powens_domain: str
    client_id: str
    client_secret: str
    webhook_secret: str
    redirect_uri: str
    webview_lang: str
    max_skew_seconds: int
    event_retention_days: int

    @property
    def api_base(self) -> str:
        return f"https://{self.powens_domain}.biapi.pro/2.0"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "powens.sqlite3"

    @property
    def user_file(self) -> Path:
        return self.data_dir / "powens-user.json"

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Settings:
        e = os.environ if env is None else env
        return cls(
            data_dir=Path(e.get("DATA_DIR", "/data")),
            public_base_url=e.get("PUBLIC_BASE_URL", "").rstrip("/"),
            powens_domain=e.get("POWENS_DOMAIN", ""),
            client_id=e.get("POWENS_CLIENT_ID", ""),
            client_secret=e.get("POWENS_CLIENT_SECRET", ""),
            webhook_secret=e.get("POWENS_WEBHOOK_SECRET", ""),
            redirect_uri=e.get("POWENS_REDIRECT_URI", "patrimoine://powens-callback"),
            webview_lang=e.get("POWENS_WEBVIEW_LANG", "fr"),
            max_skew_seconds=int(e.get("SIGNATURE_MAX_SKEW_SECONDS", "300")),
            event_retention_days=int(e.get("EVENT_RETENTION_DAYS", "90")),
        )
