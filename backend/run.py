"""CASE backend entrypoint.

Windows' default ProactorEventLoop cannot run psycopg's async mode, so the app
always runs on a SelectorEventLoop:

* reload off (default) — this file builds the loop and runs uvicorn.Server on
  it directly;
* reload on (`RELOAD=true` or `--reload`) — uvicorn's supervisor starts the app
  in a child process, where uvicorn's own `loop="asyncio"` factory already
  picks SelectorEventLoop on Windows (`use_subprocess=True`).
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import uvicorn

BACKEND_DIR = Path(__file__).resolve().parent
TRUE_VALUES = {"1", "true", "yes", "on"}


def reload_enabled() -> bool:
    if "--reload" in sys.argv[1:]:
        return True
    return os.getenv("RELOAD", "").strip().lower() in TRUE_VALUES


def main() -> None:
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "8000"))
    log_level = os.getenv("LOG_LEVEL", "info")

    if reload_enabled():
        uvicorn.run(
            "server:app",
            host=host,
            port=port,
            reload=True,
            reload_dirs=[str(BACKEND_DIR)],
            loop="asyncio",
            log_level=log_level,
        )
        return

    config = uvicorn.Config(
        "server:app",
        host=host,
        port=port,
        reload=False,
        loop="asyncio",
        log_level=log_level,
    )
    server = uvicorn.Server(config)
    if sys.platform == "win32":
        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
            runner.run(server.serve())
    else:
        server.run()


if __name__ == "__main__":
    main()
