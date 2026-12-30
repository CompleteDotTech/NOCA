#!/usr/bin/env python3
"""
Launcher script for Browser Use service executable.
"""

import asyncio
import logging
import multiprocessing
import os
import sys
from pathlib import Path

from core.runtime import configure_logging, hide_console_window, log_runtime_context
from service_transport import listener_host, listener_port, uvicorn_tls_kwargs


LOG_FILE = configure_logging()
logger = logging.getLogger(__name__)
logger.info("Browser Use executable logging configured at %s", LOG_FILE)


def main():
    """Main entry point for the Browser Use service."""
    # CRITICAL: Required for multiprocessing to work with PyInstaller on Windows
    multiprocessing.freeze_support()

    # Set event loop policy for Windows
    if sys.platform == "win32":
        logger.info("Setting asyncio event loop policy for Windows")
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

    try:
        # browser-use can load a local .env while importing the application.
        # Select the listener from the launch environment before that happens.
        host = listener_host("BROWSER_HOST", "0.0.0.0")
        port = listener_port("BROWSER_PORT", 8001)

        # Handle PyInstaller bundled vs normal execution
        if getattr(sys, "frozen", False):
            # Running in PyInstaller bundle
            bundle_dir = sys._MEIPASS
            # Add the bundle directory to Python path
            sys.path.insert(0, bundle_dir)
        else:
            # Running in normal Python environment
            current_dir = Path(__file__).parent
            sys.path.insert(0, str(current_dir))

        browser_root = os.getenv("NOCA_BROWSER_ROOT") or (
            r"C:\noca-browsers"
            if sys.platform == "win32"
            else os.path.expanduser("~/.noca-browsers")
        )
        os.environ.setdefault("NOCA_BROWSER_ROOT", browser_root)
        os.environ.setdefault(
            "BROWSER_USER_DATA_DIR",
            os.path.join(browser_root, "profile", "default"),
        )

        hide_console_window(logger)
        log_runtime_context(logger)

        # Import and run the FastAPI app
        import uvicorn
        from main import app

        tls_kwargs = uvicorn_tls_kwargs()
        logger.info(
            "Starting Browser Use service on https://%s:%d...",
            f"[{host}]" if ":" in host else host,
            port,
        )

        if os.getenv("BROWSER_EXECUTABLE_PATH"):
            logger.info(
                "Using host browser executable: %s",
                os.getenv("BROWSER_EXECUTABLE_PATH"),
            )
        elif os.getenv("BROWSER_CDP_URL"):
            logger.info("Using shared browser CDP URL: %s", os.getenv("BROWSER_CDP_URL"))
        else:
            logger.info("Browser executable will be resolved by browser-use runtime")

        logger.info("Using browser profile: %s", os.getenv("BROWSER_USER_DATA_DIR"))

        # Run a single process for packaged executables. Uvicorn worker mode
        # can recursively spawn PyInstaller children and leave the port unbound.
        uvicorn.run(
            app,
            host=host,
            port=port,
            log_level="info",
            ws="websockets",
            ws_max_size=1024 * 1024 * 1024,
            **tls_kwargs,
        )

    except Exception as e:
        logger.error(f"Failed to start Browser Use service: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
