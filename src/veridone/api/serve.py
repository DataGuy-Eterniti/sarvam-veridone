"""Starts the workspace on this computer: `veridone-workspace`."""

from __future__ import annotations

import argparse
import secrets
import sys

import uvicorn
from pydantic import SecretStr

from veridone.api.app import create_app
from veridone.config import E004_CANDIDATE, Settings
from veridone.errors import LiveAccessDisabledError


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the VERIDONE workspace on localhost.")
    parser.add_argument("--port", type=int, default=8321)
    parser.add_argument(
        "--live",
        action="store_true",
        help="plan with Sarvam 105B and check with Prism. Uses credits, up to the set budget",
    )
    parser.add_argument(
        "--experimental",
        action="store_true",
        help="with --live: use the E004 candidate instead of the default checks",
    )
    args = parser.parse_args()
    if args.experimental and not args.live:
        parser.error("--experimental only makes sense with --live")
    port = args.port
    settings = Settings()
    if args.live:
        chosen: dict[str, object] = {"workspace_planner": "sarvam"}
        settings = settings.model_copy(
            update=chosen | (E004_CANDIDATE if args.experimental else {})
        )
    if not settings.approver_token.get_secret_value():
        # One token for this process. It lets the person at this screen approve, and nobody else.
        settings = settings.model_copy(
            update={"approver_token": SecretStr(secrets.token_urlsafe(24))}
        )
    try:
        app = create_app(settings)
    except LiveAccessDisabledError as exc:
        parser.exit(2, f"{exc.message}\n")
    token = settings.approver_token.get_secret_value()
    # A URL fragment stays in the browser and is never sent to a server or written to its log.
    sys.stdout.write(f"\nVERIDONE workspace: http://127.0.0.1:{port}/#approver={token}\n\n")
    sys.stdout.flush()
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
