"""Local, integrity-checked web assets shared by every launch path."""
from __future__ import annotations

import base64
import hashlib
import html
import re
from pathlib import Path

from fastapi.responses import HTMLResponse, Response
from starlette.middleware.trustedhost import TrustedHostMiddleware

CHART_SHA256 = "46fc69534ec098f095bbcd1d9a26d693d39a8b9eeff7343536765b3dd28c2bdf"
CHART_CDN = "https://unpkg.com/lightweight-charts@4.2.0/dist/lightweight-charts.standalone.production.js"
CHART_ROUTE = "/assets/lightweight-charts.js"


def page_content(root: Path) -> tuple[str, dict[str, str]]:
    source = (root / "index.html").read_text(encoding="utf-8")
    source = source.replace(CHART_CDN, CHART_ROUTE)
    if source.count(CHART_ROUTE) != 1:
        raise RuntimeError("Expected one local chart script; refusing unreviewed web assets")
    inline = re.findall(r"<script\s*>(.*?)</script\s*>", source, re.DOTALL | re.IGNORECASE)
    if not inline:
        raise RuntimeError("Application script missing")
    hashes = " ".join("'sha256-" + base64.b64encode(hashlib.sha256(s.encode()).digest()).decode() + "'" for s in inline)
    notice = (root / "assets" / "licenses" / "NOTICE.lightweight-charts.txt").read_text(encoding="utf-8").strip()
    if 'id="chart-attribution"' not in source:
        source = source.replace('<span id="conn">', '<span id="chart-attribution" class="mu">' + html.escape(notice) + '</span><span id="conn">', 1)
    csp = ("default-src 'none'; script-src 'self' " + hashes + "; connect-src 'self'; "
           "style-src 'unsafe-inline'; img-src 'self' data:; base-uri 'none'; "
           "form-action 'none'; frame-ancestors 'none'; object-src 'none'")
    return source, {"Content-Security-Policy": csp, "Cache-Control": "no-store",
                    "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"}


def install_web_security(app, root: Path) -> None:
    if getattr(app.state, "local_web_security", False):
        return
    chart = (root / "assets" / "lightweight-charts.js").read_bytes()
    if hashlib.sha256(chart).hexdigest() != CHART_SHA256:
        raise RuntimeError("Chart asset integrity check failed")
    page_content(root)

    @app.middleware("http")
    async def local_assets(request, call_next):
        if request.method in {"GET", "HEAD"} and request.url.path == "/":
            page, headers = page_content(root)
            return HTMLResponse(page if request.method == "GET" else "", headers=headers)
        if request.method in {"GET", "HEAD"} and request.url.path == CHART_ROUTE:
            return Response(chart if request.method == "GET" else b"", media_type="text/javascript",
                            headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-cache"})
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "no-store"
        return response

    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    app.state.local_web_security = True
