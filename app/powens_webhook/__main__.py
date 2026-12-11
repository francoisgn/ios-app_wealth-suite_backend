"""CLI: python -m powens_webhook {serve|init-user|status}."""

from __future__ import annotations

import argparse
import json
import logging
import sys

from .config import Settings
from .powens import PowensClient, PowensError
from .store import Store


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="powens_webhook")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="run the HTTP app (port 8000, behind Caddy)")
    sub.add_parser("init-user", help="create the permanent Powens user (once)")
    sub.add_parser("status", help="configuration and store summary, no secret printed")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    s = Settings.from_env()

    if args.cmd == "serve":
        import uvicorn

        from .server import create_app

        uvicorn.run(create_app(s), host="0.0.0.0", port=8000, proxy_headers=False, access_log=False)  # noqa: S104
        return 0
    if args.cmd == "init-user":
        try:
            print(json.dumps(PowensClient(s).init_user()))
        except PowensError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        return 0
    # status
    configured = {
        "POWENS_DOMAIN": bool(s.powens_domain),
        "POWENS_CLIENT_ID": bool(s.client_id),
        "POWENS_CLIENT_SECRET": bool(s.client_secret),
        "POWENS_WEBHOOK_SECRET": bool(s.webhook_secret),
        "powens_user": s.user_file.exists(),
    }
    from .server import configured_user

    store = Store(s.db_path, current_user=lambda: configured_user(PowensClient(s)))
    print(
        json.dumps(
            {
                "configured": configured,
                "store": store.summary(),
                "counts": store.counts(),
                "set_aside": store.set_aside(),
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
