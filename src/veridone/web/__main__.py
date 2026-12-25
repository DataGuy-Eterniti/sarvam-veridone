"""Starts the public web app: `python -m veridone.web`. Listens on $PORT, or 8000."""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

import uvicorn

from veridone.web.app import create_app
from veridone.web.settings import WebSettings

UNPRIVILEGED = 10001  # The user in the Dockerfile.


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    port = int(os.environ.get("PORT", "8000"))
    site = WebSettings()
    give_up_root(site.data_dir)
    uvicorn.run(
        create_app(site),
        host=os.environ.get("HOST", "127.0.0.1"),
        port=port,
        log_level="info",
        access_log=False,  # It would record addresses.
        proxy_headers=False,  # See WebSettings.address_header.
        server_header=False,
        limit_concurrency=200,
        timeout_graceful_shutdown=5,
    )


def give_up_root(data_dir: Path) -> None:
    """Some hosts mount disks that only root may write to, and so start the container as root.
    Take over the data folder, then continue as an ordinary user."""
    if sys.platform == "win32" or os.getuid() != 0:
        return
    data_dir.mkdir(parents=True, exist_ok=True)
    for path in (data_dir, *data_dir.rglob("*")):
        os.chown(path, UNPRIVILEGED, UNPRIVILEGED, follow_symlinks=False)
    os.setgroups([])
    os.setgid(UNPRIVILEGED)
    os.setuid(UNPRIVILEGED)


if __name__ == "__main__":
    main()
