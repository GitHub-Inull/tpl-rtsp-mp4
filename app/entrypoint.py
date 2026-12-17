from __future__ import annotations

import logging
import os
import subprocess
import sys


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def main() -> None:
    from .config import load_settings
    from .recorder import run_recorder

    settings = load_settings()
    _configure_logging(settings.log_level)

    if settings.role == "recorder":
        run_recorder(settings)
        return

    if settings.role == "web":
        import uvicorn

        uvicorn.run(
            "app.web:app",
            host=settings.host,
            port=settings.port,
            log_level=settings.log_level.lower(),
        )
        return

    # role == "all": run the recorder in a child process and the web app in
    # this process. This is convenient for a single-container deployment.
    env = os.environ.copy()
    env["APP_ROLE"] = "recorder"
    child = subprocess.Popen([sys.executable, "-m", "app.entrypoint"], env=env)
    try:
        import uvicorn

        uvicorn.run(
            "app.web:app",
            host=settings.host,
            port=settings.port,
            log_level=settings.log_level.lower(),
        )
    finally:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=20)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


if __name__ == "__main__":
    main()
