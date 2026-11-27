"""Start the local terminal, preserving an existing install's private state."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys
import threading
import time
import webbrowser

ROOT = Path(__file__).resolve().parent


def state_directory(root: Path = ROOT) -> Path:
    configured = os.environ.get("MCP_TERMINAL_HOME")
    if configured:
        result = Path(configured).expanduser()
        if not result.is_absolute():
            raise ValueError("MCP_TERMINAL_HOME must be an absolute private directory")
        return result
    legacy = root / ".local" / "state"
    # Keep credentials and history in place; never copy a credential to a new home.
    if legacy.is_dir():
        return legacy
    return Path.home() / ".mcp-terminal"


def make_app():
    os.environ["MCP_TERMINAL_HOME"] = str(state_directory())
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    import server
    from web_security import install_web_security
    install_web_security(server.app, ROOT)
    return server.app


def main(argv=None):
    import uvicorn
    parser = argparse.ArgumentParser(description="MCP Terminal: loopback only")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args(argv)
    port = int(os.environ.get("MCP_TERMINAL_PORT", "8790"))
    if not 1024 <= port <= 65535:
        raise ValueError("MCP_TERMINAL_PORT must be between 1024 and 65535")
    server = uvicorn.Server(uvicorn.Config(make_app(), host="127.0.0.1", port=port,
                                          proxy_headers=False, access_log=False))
    if not args.no_browser:
        def open_when_ready():
            for _ in range(100):
                if server.started:
                    webbrowser.open(f"http://127.0.0.1:{port}/")
                    return
                if server.should_exit:
                    return
                time.sleep(.1)
        threading.Thread(target=open_when_ready, daemon=True).start()
    server.run()


if __name__ == "__main__":
    main()
