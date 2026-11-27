"""Client for MetaTrader 5's built-in MCP server (Tools > Options > MCP), for the MCP Terminal app.

Only a server on this computer (127.0.0.1 / localhost / ::1) is accepted, so the API key never
leaves the machine. The key is read from MT5_MCP_TOKEN or from this app's own DPAPI-encrypted file
(~/.mcp-terminal/mt5_mcp_token.dpapi). Credentials from other applications are never imported
automatically. Existing app-scoped keys remain in place. The key is never
returned, logged or echoed in errors.

Every tool goes through `call`, which refuses anything not on ALLOWED: market data and account
reads, plus the five order tools the trading panel needs. Tester, chart, file, web-request and
Market Watch-removal tools are never called.
"""

from __future__ import annotations

import ctypes
import copy
import json
import os
import re
import sys
import threading
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

DEFAULT_URL = "http://127.0.0.1:22346/mcp"
TOKEN_ENV = "MT5_MCP_TOKEN"
APP_HOME = Path(os.environ.get("MCP_TERMINAL_HOME") or Path.home() / ".mcp-terminal")
SECRET_PATH = APP_HOME / "mt5_mcp_token.dpapi"
SHARED_PATH = Path.home() / ".tradingagents" / "secrets" / "mt5_mcp_token.dpapi"   # TradingAgents web app's key
SHARED_CHECKED = APP_HOME / ".shared_key_copied"     # the one-time copy happened (or a reset declined it)
LOOPBACK = {"127.0.0.1", "localhost", "::1"}

READ_TOOLS = frozenset({
    "get_chart_history", "get_marketwatch_symbols", "get_trading_account_info", "get_trading_open_positions",
    "get_trading_history_positions", "get_trading_history_orders", "get_time_information"})
TRADE_TOOLS = frozenset({
    "trade_send_market_order", "trade_send_pending_order", "trade_modify_sl_tp",
    "trade_close_single_position", "trade_delete_order"})
# Showing a symbol in Market Watch is needed before its quotes stream; removing is never called.
WATCH_TOOLS = frozenset({"add_marketwatch_symbol"})
ALLOWED = READ_TOOLS | TRADE_TOOLS | WATCH_TOOLS
ACCEPTED_RETCODES = {10008, 10009, 10010}      # placed, done, done partially
REJECTED_RETCODES = {10004, 10006, 10007, 10011, *range(10013, 10040), *range(10041, 10047)}
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_TICKET = 2**64 - 1


class Refused(Exception):
    """A call this client will not make."""


class BadUrl(ValueError):
    pass


# --- the key (Windows DPAPI, current user) ------------------------------------------------------

class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi(function: str, data: bytes) -> bytes:
    if sys.platform != "win32":
        raise OSError("DPAPI exists only on Windows")
    buffer = ctypes.create_string_buffer(data, len(data))
    given, out = _Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))), _Blob()
    if not getattr(ctypes.windll.crypt32, function)(ctypes.byref(given), None, None, None, None, 0x1,
                                                    ctypes.byref(out)):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))


def clean_token(raw: str) -> str:
    """The key alone, also when a copied settings line (`"Authorization": "Bearer <key>"`) was pasted."""
    if not isinstance(raw, str) or any(ord(c) < 32 or ord(c) == 127 for c in raw):
        return ""
    text = (raw or "").strip().strip("'\",")
    found = re.search(r"bearer\s+([^\s\"',]+)", text, re.IGNORECASE)
    token = found.group(1) if found else text
    return token if token and all(33 <= ord(c) <= 126 for c in token) else ""


def store_token(token: str) -> None:
    cleaned = clean_token(token)
    if not 8 <= len(cleaned) <= 400:
        raise ValueError("The API key must be a single line of 8 to 400 characters")
    SECRET_PATH.parent.mkdir(parents=True, exist_ok=True)
    encrypted = _dpapi("CryptProtectData", cleaned.encode("utf-8"))
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=SECRET_PATH.parent, prefix=".key-", suffix=".tmp", delete=False) as f:
            temporary = Path(f.name)
            f.write(encrypted)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, SECRET_PATH)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def saved_token() -> str:
    try:
        return _dpapi("CryptUnprotectData", SECRET_PATH.read_bytes()).decode("utf-8")
    except (OSError, ValueError, UnicodeError):
        return ""


def copy_shared_once() -> None:
    """Compatibility no-op: each application must receive its own key explicitly."""


def forget_token() -> bool:
    """Delete this app's saved key (the web app's key is left alone). True when a file was removed."""
    APP_HOME.mkdir(parents=True, exist_ok=True)
    SHARED_CHECKED.write_text("1", encoding="utf-8")       # do not copy the web app's key back in
    if SECRET_PATH.exists():
        SECRET_PATH.unlink()
        return True
    return False


def find_token() -> str:
    return clean_token(os.environ.get(TOKEN_ENV, "")) or clean_token(saved_token())


def key_status() -> dict:
    if clean_token(os.environ.get(TOKEN_ENV, "")):
        return {"set": True, "source": "environment variable MT5_MCP_TOKEN"}
    if saved_token():
        return {"set": True, "source": "saved on this computer (encrypted, this app only)"}
    return {"set": False, "source": None}


def check_url(url: str | None) -> str:
    if url is not None and not isinstance(url, str):
        raise BadUrl("The MCP server URL must be text")
    url = url or DEFAULT_URL
    if any(ord(c) < 32 or ord(c) == 127 for c in url):
        raise BadUrl("Control characters are not allowed in the MCP URL")
    url = url.strip()
    try:
        parsed = urlparse(url)
        host, port = parsed.hostname, parsed.port
    except ValueError:
        raise BadUrl("Invalid MCP server address or port") from None
    if parsed.scheme not in ("http", "https") or host not in LOOPBACK:
        raise BadUrl("Only a loopback MCP server is allowed (127.0.0.1, localhost or ::1)")
    if parsed.username is not None or parsed.password is not None or "?" in url or "#" in url:
        raise BadUrl("Credentials, query strings and fragments are not allowed in the MCP URL")
    if parsed.path not in ("/mcp", "/mcp/") or parsed.params or port is None or not 1 <= port <= 65535:
        raise BadUrl("Use an explicit loopback port and the /mcp endpoint")
    # Do not trust DNS/proxy configuration to keep a hostname on this computer.
    netloc = f"[::1]:{port}" if host == "::1" else f"127.0.0.1:{port}"
    return urlunparse((parsed.scheme, netloc, "/mcp", "", "", ""))


def port_owner(port: int) -> str | None:
    """Install folder of the program listening on 127.0.0.1:<port> (Windows), e.g. 'MetaTrader 5 EXNESS'.

    Several MT5 terminals can be open, but only the first one gets the MCP port; the others log a bind error.
    A key copied from another terminal is then refused, so name the one that answers."""
    import subprocess
    try:
        out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True, timeout=5, check=False).stdout
        pid = next((ln.split()[-1] for ln in out.splitlines()
                    if f":{port} " in ln and "LISTEN" in ln.upper()), None)
        if not pid or not pid.isdigit():
            return None
        ps = subprocess.run(["powershell", "-NoProfile", "-Command", f"(Get-Process -Id {pid}).Path"],
                            capture_output=True, text=True, timeout=8, check=False).stdout.strip()
        return Path(ps).parent.name if ps else f"process {pid}"
    except (OSError, subprocess.SubprocessError, StopIteration):
        return None


# --- the client ------------------------------------------------------------------------------------

class McpError(RuntimeError):
    """Safe diagnostic plus dispatch metadata; an uncertain write must never be resent."""

    def __init__(self, message: str, *, dispatch_uncertain: bool = False,
                 reason_code: str = "mcp_error", retryable_read: bool = False) -> None:
        super().__init__(message)
        self.dispatch_uncertain = dispatch_uncertain
        self.reason_code = reason_code
        self.retryable_read = retryable_read


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _unique_members(pairs: list[tuple[str, Any]]) -> dict:
    """Duplicate JSON members must not turn contradictory evidence into success."""
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate JSON member")
        value[key] = item
    return value


def _decode_json(text: str) -> Any:
    return json.loads(text, object_pairs_hook=_unique_members,
                      parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))


def _json_object(raw: bytes) -> dict:
    try:
        value = _decode_json(raw.decode("utf-8"))
    except (ValueError, UnicodeError, RecursionError):
        raise McpError("MT5 returned an invalid JSON response", reason_code="invalid_json") from None
    if not isinstance(value, dict):
        raise McpError("MT5 returned a non-object JSON-RPC response", reason_code="invalid_envelope")
    return value


def _response_chunks(response, deadline: float):
    """read1 avoids waiting for a full buffer on a continuously open SSE stream."""
    used = 0
    read = getattr(response, "read1", response.read)
    while True:
        if time.monotonic() >= deadline:
            raise McpError("MT5 response exceeded the time limit", reason_code="response_timeout")
        chunk = read(min(65536, MAX_RESPONSE_BYTES - used + 1))
        if time.monotonic() >= deadline:
            raise McpError("MT5 response exceeded the time limit", reason_code="response_timeout")
        if not chunk:
            return
        used += len(chunk)
        if used > MAX_RESPONSE_BYTES:
            raise McpError("MT5 response exceeded the size limit", reason_code="response_too_large")
        yield chunk


def _sse_lines(chunks):
    buffer = b""
    for chunk in chunks:
        buffer += chunk
        while b"\n" in buffer:
            line, buffer = buffer.split(b"\n", 1)
            yield line.rstrip(b"\r")
    if buffer:
        yield buffer.rstrip(b"\r")
    yield b""  # Flush an event whose response ended without a final empty line.


def _response_body(response, expected_id: int | None, deadline: float) -> dict | None:
    """Bound bytes/time and finish SSE on the matching response, not stream EOF."""
    kind = response.headers.get("Content-Type", "").lower()
    chunks = _response_chunks(response, deadline)
    if "text/event-stream" not in kind:
        body = b"".join(chunks)
        return _json_object(body) if body.strip() else None
    data = []
    for line in _sse_lines(chunks):
        if not line:
            if data:
                event = _json_object(b"\n".join(data))
                data = []
                # Notifications can precede a response; never mistake them for its result.
                if expected_id is not None and type(event.get("id")) is int and event["id"] == expected_id:
                    return event
                if "id" in event:
                    raise McpError("MT5 response ID does not match the request", reason_code="response_id_mismatch")
        elif line.startswith(b"data:"):
            data.append(line[6:] if line.startswith(b"data: ") else line[5:])
    return None


class Client:
    """One MCP session, reused across calls; calls are serialised (MT5 handles one at a time well)."""

    def __init__(self, url: str | None = None, timeout: float = 20) -> None:
        self.url = check_url(url)
        self.timeout = timeout
        self.session: str | None = None
        self.server: dict = {}
        self._id = 0
        self._lock = threading.Lock()
        self._schemas: dict[str, dict] = {}
        self._initialized = False
        self.protocol_version = "2025-03-26"
        # A private opener also protects callers that never use the local launcher.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirects())

    def _safe(self, text: str) -> str:
        token = find_token()
        return text.replace(token, "***") if token else text

    @contextmanager
    def _admission(self):
        """Bound queue time independently of the network response timeout.

        Refusing admission is definitive pre-dispatch evidence: no initialize,
        schema lookup or trade request has been sent by this caller.
        """
        if not self._lock.acquire(timeout=self.timeout):
            raise McpError("MT5 MCP is busy; this request was not sent.", reason_code="mcp_busy")
        try:
            yield
        finally:
            self._lock.release()

    def _post(self, payload: dict) -> dict | None:
        token = find_token()
        if not token:
            raise McpError("No API key yet: open Settings, paste the key from MT5 Tools > Options > MCP and save.",
                           reason_code="key_missing")
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": self.protocol_version}
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        try:
            encoded = json.dumps(payload, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError, RecursionError):
            raise McpError("Invalid MCP request arguments", reason_code="invalid_request") from None
        req = urllib.request.Request(self.url, data=encoded, headers=headers, method="POST")
        name = (payload.get("params") or {}).get("name")
        write = payload.get("method") == "tools/call" and name not in READ_TOOLS
        deadline = time.monotonic() + self.timeout
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                session = resp.headers.get("Mcp-Session-Id")
                if session is not None:
                    if not 1 <= len(session) <= 512 or any(ord(c) < 33 or ord(c) > 126 for c in session):
                        raise McpError("Invalid MCP session header", reason_code="invalid_session")
                    if session != self.session:
                        self._schemas = {}
                    self.session = session
                return _response_body(resp, payload.get("id"), deadline)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                self._clear_session()
                raise McpError(f"MT5 refused authentication (HTTP {exc.code}). Check this terminal's MCP key in Settings.",
                               reason_code="authentication_refused") from None
            if exc.code == 404:
                self._clear_session()
            raise McpError(f"MT5 answered HTTP {exc.code}; do not repeat an uncertain trade request.",
                           dispatch_uncertain=write, reason_code=f"http_{exc.code}",
                           retryable_read=exc.code == 404) from None
        except (urllib.error.URLError, OSError) as exc:
            raise McpError("The MT5 MCP connection failed or timed out. Check connectivity; do not resend an uncertain trade.",
                           dispatch_uncertain=write, reason_code="transport_error") from None
        except McpError as exc:
            exc.dispatch_uncertain = exc.dispatch_uncertain or write
            raise

    def _request(self, method: str, params: dict | None = None) -> dict:
        self._id += 1
        request_id = self._id
        write = method == "tools/call" and (params or {}).get("name") not in READ_TOOLS
        reply = self._post({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}})
        if not reply or reply.get("jsonrpc") != "2.0":
            raise McpError(f"{method}: missing or invalid JSON-RPC response", dispatch_uncertain=write,
                           reason_code="invalid_envelope")
        if type(reply.get("id")) is not int or reply["id"] != request_id:
            raise McpError("MT5 response ID does not match the request", dispatch_uncertain=write,
                           reason_code="response_id_mismatch")
        if ("error" in reply) == ("result" in reply):
            raise McpError("MT5 response must contain either result or error", dispatch_uncertain=write,
                           reason_code="invalid_envelope")
        if "error" in reply:
            # Do not echo arbitrary remote error payloads, which may contain credentials/arguments.
            raise McpError(f"{method}: MT5 returned a protocol error", dispatch_uncertain=write,
                           reason_code="rpc_error")
        result = reply["result"]
        if not isinstance(result, dict):
            raise McpError("MT5 returned an invalid result object", dispatch_uncertain=write,
                           reason_code="invalid_result")
        return result

    def _ensure(self) -> None:
        if not self._initialized:
            info = self._request("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                                "clientInfo": {"name": "mcp-terminal", "version": "1"}})
            self.server = info.get("serverInfo") or {}
            version = info.get("protocolVersion", "2025-03-26")
            if not isinstance(version, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", version):
                self._clear_session()
                raise McpError("MT5 returned an invalid protocol version", reason_code="invalid_protocol")
            self.protocol_version = version
            self._post({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
            self._initialized = True

    def schemas(self) -> dict[str, dict]:
        """inputSchema of each allowed tool the server offers (read once per session)."""
        with self._admission():
            for attempt in (1, 2):
                self._ensure()
                if self._schemas:
                    return copy.deepcopy(self._schemas)
                schemas, seen_names, cursors, cursor = {}, set(), set(), None
                try:
                    for _ in range(20):
                        result = self._request("tools/list", {"cursor": cursor} if cursor else None)
                        tools = result.get("tools")
                        if not isinstance(tools, list):
                            raise McpError("MT5 returned invalid tool schemas", reason_code="invalid_schema_list")
                        for tool in tools:
                            name = tool.get("name") if isinstance(tool, dict) else None
                            schema = tool.get("inputSchema") if isinstance(tool, dict) else None
                            if not isinstance(name, str) or name in seen_names or not isinstance(schema, dict):
                                raise McpError("MT5 returned ambiguous tool schemas", reason_code="invalid_schema_list")
                            seen_names.add(name)
                            if name in ALLOWED:
                                schemas[name] = schema
                        cursor = result.get("nextCursor")
                        if cursor is None:
                            self._schemas = schemas
                            return copy.deepcopy(schemas)
                        if not isinstance(cursor, str) or not 1 <= len(cursor) <= 512 or cursor in cursors:
                            raise McpError("MT5 returned an invalid schema cursor", reason_code="invalid_schema_list")
                        cursors.add(cursor)
                    raise McpError("MT5 tool schema pagination exceeded the limit", reason_code="invalid_schema_list")
                except McpError as exc:
                    if attempt == 2 or not exc.retryable_read:
                        raise
            raise McpError("unreachable")

    def call(self, name: str, arguments: dict | None = None) -> dict:
        if name not in ALLOWED:
            raise Refused(f"{name} is not on this app's list")
        with self._admission():
            for attempt in (1, 2):
                self._ensure()
                try:
                    return self._request("tools/call", {"name": name, "arguments": arguments or {}})
                except McpError as exc:
                    # A write is never retried, even when a server says its session has expired.
                    if attempt == 2 or name not in READ_TOOLS or not exc.retryable_read:
                        raise
            raise McpError("unreachable")

    def reset(self) -> None:
        with self._admission():
            self._clear_session()

    def _clear_session(self) -> None:
        self.session, self._schemas, self.server = None, {}, {}
        self._initialized = False


def value_of(result: dict) -> Any:
    """MCP structured data is authoritative; support legacy content.text responses too."""
    if not isinstance(result, dict):
        return None
    if "structuredContent" in result:
        structured = result["structuredContent"]
        return structured if isinstance(structured, (dict, list)) else None
    content = result.get("content")
    if not isinstance(content, list):
        return None
    text = "\n".join(c["text"] for c in content if isinstance(c, dict) and c.get("type") == "text"
                     and isinstance(c.get("text"), str))
    try:
        return _decode_json(text)
    except (ValueError, RecursionError):
        return text[:800]


def rows_of(value: Any) -> list:
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        return next((v for v in value.values() if isinstance(v, list)), [])
    return []


def _exact_integer(value: Any, maximum: int) -> int | None:
    """Never pass ticket identities through floating point, including integral floats."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value):
        number = int(value)
    else:
        return None
    return number if 0 < number <= maximum else None


def classify_outcome(result: dict, tool: str | None = None) -> dict:
    """Classify broker acknowledgement, not proof of a position/deal read-back.

    An unknown/contradictory result must remain unknown; a caller must reconcile it
    before admitting another intent. A successful creation requires an exact ticket.
    """
    value = value_of(result)
    classified = {"state": "unknown", "accepted": False, "ticket": None, "reply": value,
                  "retcode": None, "reason_code": "unverified_reply"}
    if not isinstance(result, dict) or not isinstance(value, dict):
        return classified
    inner = value.get("result") if isinstance(value.get("result"), dict) else {}
    containers = [value, inner]
    codes = [_exact_integer(v["retcode"], 99999) for v in containers if "retcode" in v]
    if not codes or any(c is None or c != codes[0] for c in codes):
        classified["reason_code"] = "missing_or_invalid_retcode"
        return classified
    code = codes[0]
    classified["retcode"] = code
    if code in REJECTED_RETCODES:
        classified.update(state="rejected", reason_code="broker_rejected")
        return classified
    if code not in ACCEPTED_RETCODES:
        classified["reason_code"] = "broker_outcome_unknown"
        return classified
    if result.get("isError") or any(v.get("ok") is False or v.get("success") is False or v.get("error")
                                    or str(v.get("status", "")).lower() in {"error", "failed", "rejected"}
                                    for v in containers):
        classified["reason_code"] = "contradictory_success"
        return classified
    # Different identity types (order/deal/position) can legitimately differ.
    # Repeated values of the *same* identity must agree exactly across wrappers.
    tickets = {}
    for key in ("order", "deal", "position", "ticket", "order_ticket", "position_ticket"):
        supplied = [v[key] for v in containers if key in v and v[key] not in (None, 0, "0", "")]
        numbers = [_exact_integer(v, MAX_TICKET) for v in supplied]
        if any(n is None or n != numbers[0] for n in numbers):
            classified["reason_code"] = "invalid_ticket_evidence"
            return classified
        if numbers:
            tickets[key] = str(numbers[0])
    for first, second in (("order", "order_ticket"), ("position", "position_ticket")):
        if first in tickets and second in tickets and tickets[first] != tickets[second]:
            classified["reason_code"] = "invalid_ticket_evidence"
            return classified
    ticket = next(iter(tickets.values()), None)
    classified["ticket"] = ticket
    classified["tickets"] = tickets
    if tool in {"trade_send_market_order", "trade_send_pending_order"} and ticket is None:
        classified["reason_code"] = "creation_ticket_missing"
        return classified
    classified.update(state={10008: "placed", 10009: "filled", 10010: "partial"}[code], accepted=True,
                      reason_code="broker_acknowledged")
    return classified


def outcome(result: dict) -> tuple[bool, Any, Any]:
    """Compatibility tuple. Acceptance never implies a verified position lifecycle."""
    classified = classify_outcome(result)
    return classified["accepted"], classified["reply"], classified["ticket"]
