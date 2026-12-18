"""Top-level launcher: opens native glassmorphic Desktop App on Windows or headless daemon in cloud."""

from __future__ import annotations

import os
import sys


def _is_headless_requested() -> bool:
    cli_flags = {"--run", "--menu", "--setup", "--search-games", "-h", "--help"}
    if any(arg in cli_flags for arg in sys.argv[1:]):
        return True
    return bool(
        os.environ.get("PORT")
        or os.environ.get("RENDER")
        or os.environ.get("KOYEB_APP_NAME")
        or os.environ.get("SPACE_ID")
    )


def main() -> None:
    if _is_headless_requested():
        from app.main import main as cli_main

        cli_main()
        return

    from app.desktop_app import run_desktop_app

    autostart = "--autostart" in sys.argv[1:]
    run_desktop_app(autostart=autostart)


if __name__ == "__main__":
    main()
