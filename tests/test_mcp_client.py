"""Protocol and execution-safety tests. All transport/key access is mocked."""
import io
import json
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock, patch

import mcp_client as mc


def tool_reply(value, **fields):
    return {"content": [{"type": "text", "text": json.dumps(value)}], **fields}


class Response(io.BytesIO):
    def __init__(self, payload=None, *, raw=None, headers=None):
        super().__init__(raw if raw is not None else json.dumps(payload).encode())
        self.headers = {"Content-Type": "application/json", **(headers or {})}


def rpc_response(request_id, result, **headers):
    return Response({"jsonrpc": "2.0", "id": request_id, "result": result}, headers=headers)


class UrlAndCredentialTests(unittest.TestCase):
    def test_only_exact_loopback_endpoint_is_allowed(self):
        for value in ("https://example.com/mcp", "http://127.0.0.1.evil.test:22346/mcp",
                      "http://127.0.0.1:22346/other", "http://127.0.0.1:22346/mcp?x=1",
                      "http://127.0.0.1:22346/mcp?", "http://127.0.0.1:22346/mcp#",
                      "http://u:p@127.0.0.1:22346/mcp", "http://127.0.0.1/mcp",
                      "http://127.0.0.1:0/mcp", "http://127.0.0.1:65536/mcp",
                      "http://127.0.0.1:22346/mcp\r\n", "file:///mcp", "http://[::1/mcp"):
            with self.subTest(value=value), self.assertRaises(mc.BadUrl):
                mc.check_url(value)

    def test_localhost_is_canonicalized_without_dns(self):
        self.assertEqual(mc.check_url("http://LOCALHOST:22346/mcp/"), mc.DEFAULT_URL)
        self.assertEqual(mc.check_url("https://[::1]:22346/mcp"), "https://[::1]:22346/mcp")

    def test_private_opener_disables_proxies_and_redirects(self):
        with patch.object(mc.urllib.request, "build_opener") as build:
            mc.Client()
        handlers = build.call_args.args
        self.assertEqual(handlers[0].proxies, {})
        self.assertIsNone(handlers[1].redirect_request(None, None, 302, "", {}, "https://outside.invalid/"))

    def test_no_implicit_credential_import(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            other = root / "other.dpapi"
            other.write_bytes(b"synthetic encrypted test data")
            with patch.object(mc, "APP_HOME", root / "app"), patch.object(mc, "SECRET_PATH", root / "app/key.dpapi"), \
                 patch.object(mc, "SHARED_PATH", other), patch.object(mc, "SHARED_CHECKED", root / "app/marker"):
                mc.copy_shared_once()
            self.assertFalse((root / "app").exists())
            self.assertTrue(other.exists())

    def test_control_characters_cannot_enter_auth_header(self):
        for raw in ("key\r\nInjected: bad", "key\x00bad", "key\tbad", "key with space", "key\u2603bad"):
            self.assertEqual(mc.clean_token(raw), "")

    def test_missing_key_is_definite_preflight_failure(self):
        client = mc.Client()
        client._opener = Mock()
        with patch.object(mc, "find_token", return_value=""), self.assertRaises(mc.McpError) as raised:
            client._post({"method": "tools/call", "params": {"name": "trade_send_market_order"}})
        self.assertFalse(raised.exception.dispatch_uncertain)
        self.assertEqual(raised.exception.reason_code, "key_missing")
        client._opener.open.assert_not_called()

    def test_key_write_atomic_and_app_scoped(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "key.dpapi"
            target.write_bytes(b"previous encrypted data")
            with patch.object(mc, "SECRET_PATH", target), patch.object(mc, "_dpapi", return_value=b"new encrypted data"):
                mc.store_token("synthetic-test-token")
            self.assertEqual(target.read_bytes(), b"new encrypted data")
            self.assertEqual([p.name for p in Path(directory).iterdir()], ["key.dpapi"])

    def test_failed_key_replace_preserves_previous_key(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "key.dpapi"
            target.write_bytes(b"previous encrypted data")
            with patch.object(mc, "SECRET_PATH", target), patch.object(mc, "_dpapi", return_value=b"new encrypted data"), \
                 patch.object(mc.os, "replace", side_effect=OSError("failure injection")), self.assertRaises(OSError):
                mc.store_token("synthetic-test-token")
            self.assertEqual(target.read_bytes(), b"previous encrypted data")
            self.assertEqual([p.name for p in Path(directory).iterdir()], ["key.dpapi"])


class OutcomeTests(unittest.TestCase):
    def test_unknown_reply_never_becomes_success(self):
        for value in ({}, {"retcode": "bad"}, {"status": "error", "message": "not executed"},
                      {"success": True}, {"retcode": True}, {"retcode": 10009.0},
                      {"retcode": 10012}, {"retcode": 12345}, "success", None):
            with self.subTest(value=value):
                out = mc.classify_outcome(tool_reply(value))
                self.assertFalse(out["accepted"])
                self.assertEqual(out["state"], "unknown")

    def test_known_broker_rejection(self):
        for code in (10006, 10016, 10031):
            out = mc.classify_outcome(tool_reply({"retcode": code, "comment": "refused"}))
            self.assertEqual(out["state"], "rejected")
            self.assertFalse(out["accepted"])

    def test_accepted_states_remain_distinct(self):
        for code, state in ((10008, "placed"), (10009, "filled"), (10010, "partial")):
            out = mc.classify_outcome(tool_reply({"retcode": code, "order": 500029817749}), "trade_send_market_order")
            self.assertEqual(out["state"], state)
            self.assertTrue(out["accepted"])
            self.assertEqual(out["ticket"], "500029817749")

    def test_creation_needs_ticket_but_targeted_mutation_does_not(self):
        reply = tool_reply({"retcode": 10009})
        for name in ("trade_send_market_order", "trade_send_pending_order"):
            self.assertEqual(mc.classify_outcome(reply, name)["state"], "unknown")
        for name in ("trade_modify_sl_tp", "trade_close_single_position", "trade_delete_order"):
            self.assertTrue(mc.classify_outcome(reply, name)["accepted"])

    def test_nested_result_and_structured_content(self):
        result = {"structuredContent": {"result": {"retcode": 10009, "order": "9007199254740993"}},
                  "content": [{"type": "text", "text": "presentation only"}]}
        out = mc.classify_outcome(result, "trade_send_market_order")
        self.assertTrue(out["accepted"])
        self.assertEqual(out["ticket"], "9007199254740993")

    def test_malformed_structured_data_does_not_fall_back_to_success_text(self):
        reply = tool_reply({"retcode": 10009, "order": 1}, structuredContent=None)
        self.assertEqual(mc.classify_outcome(reply)["state"], "unknown")

    def test_duplicate_json_evidence_never_becomes_success(self):
        reply = {"content": [{"type": "text", "text": '{"retcode":10006,"retcode":10009,"order":1}'}]}
        self.assertEqual(mc.classify_outcome(reply)["state"], "unknown")

    def test_ticket_never_rounds_through_float(self):
        for value in (9007199254740993, str(mc.MAX_TICKET)):
            out = mc.classify_outcome(tool_reply({"retcode": 10009, "order": value}), "trade_send_market_order")
            self.assertEqual(out["ticket"], str(value))
        for value in (float(9007199254740993), mc.MAX_TICKET + 1, True, -1, "1.2", "1e10"):
            out = mc.classify_outcome(tool_reply({"retcode": 10009, "order": value}), "trade_send_market_order")
            self.assertFalse(out["accepted"])

    def test_contradictory_wrapped_success_stays_unknown(self):
        replies = [tool_reply({"retcode": 10009, "order": 1}, isError=True),
                   tool_reply({"retcode": 10009, "success": False, "order": 1}),
                   tool_reply({"retcode": 10009, "error": {"message": "failure"}, "order": 1}),
                   tool_reply({"retcode": 10009, "result": {"retcode": 10006}, "order": 1}),
                   tool_reply({"retcode": 10009, "order": 1, "result": {"order": 2}}),
                   tool_reply({"retcode": 10009, "order": 1, "order_ticket": 2})]
        for reply in replies:
            with self.subTest(reply=reply):
                self.assertEqual(mc.classify_outcome(reply)["state"], "unknown")

    def test_distinct_order_and_deal_id_are_not_contradictory(self):
        out = mc.classify_outcome(tool_reply({"retcode": 10009, "order": 1, "deal": 2}))
        self.assertTrue(out["accepted"])
        self.assertEqual(out["tickets"], {"order": "1", "deal": "2"})

    def test_legacy_tuple_retains_strict_semantics(self):
        self.assertEqual(mc.outcome(tool_reply({})), (False, {}, None))
        self.assertEqual(mc.outcome(tool_reply({"retcode": 10009, "order": 123}))[2], "123")


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.key = patch.object(mc, "find_token", return_value="synthetic-test-token")
        self.key.start()
        self.addCleanup(self.key.stop)
        self.client = mc.Client()
        self.client._opener = Mock()

    def ready(self):
        self.client.session = "session-old"
        self.client._initialized = True

    def test_matched_json_response(self):
        self.client._opener.open.return_value = rpc_response(1, {"answer": 42})
        self.assertEqual(self.client._request("tools/list"), {"answer": 42})

    def test_mismatched_or_boolean_id_is_refused(self):
        for request_id in (99, True, "1"):
            with self.subTest(request_id=request_id):
                self.client._id = 0
                self.client._opener.open.return_value = rpc_response(request_id, {})
                with self.assertRaises(mc.McpError) as raised:
                    self.client._request("tools/call", {"name": "trade_send_market_order"})
                self.assertEqual(raised.exception.reason_code, "response_id_mismatch")
                self.assertTrue(raised.exception.dispatch_uncertain)

    def test_invalid_json_is_uncertain_for_write(self):
        self.client._opener.open.return_value = Response(raw=b"not JSON")
        with self.assertRaises(mc.McpError) as raised:
            self.client._request("tools/call", {"name": "trade_send_market_order"})
        self.assertTrue(raised.exception.dispatch_uncertain)
        self.assertEqual(raised.exception.reason_code, "invalid_json")

    def test_invalid_json_constants_are_refused(self):
        self.client._opener.open.return_value = Response(raw=b'{"jsonrpc":"2.0","id":1,"result":{"x":NaN}}')
        with self.assertRaises(mc.McpError):
            self.client._request("tools/list")

    def test_duplicate_json_rpc_keys_are_refused(self):
        self.client._opener.open.return_value = Response(raw=b'{"jsonrpc":"2.0","id":99,"id":1,"result":{}}')
        with self.assertRaises(mc.McpError) as raised:
            self.client._request("tools/list")
        self.assertEqual(raised.exception.reason_code, "invalid_json")

    def test_empty_write_response_is_uncertain(self):
        self.client._opener.open.return_value = Response(raw=b"")
        with self.assertRaises(mc.McpError) as raised:
            self.client._request("tools/call", {"name": "trade_send_market_order"})
        self.assertTrue(raised.exception.dispatch_uncertain)

    def test_conflicting_result_and_error_is_refused(self):
        self.client._opener.open.return_value = Response({"jsonrpc": "2.0", "id": 1, "result": {}, "error": {}})
        with self.assertRaises(mc.McpError) as raised:
            self.client._request("tools/list")
        self.assertEqual(raised.exception.reason_code, "invalid_envelope")

    def test_remote_error_cannot_echo_token(self):
        self.client._opener.open.return_value = Response({"jsonrpc": "2.0", "id": 1,
            "error": {"message": "synthetic-test-token and private request"}})
        with self.assertRaises(mc.McpError) as raised:
            self.client._request("tools/list")
        self.assertNotIn("synthetic-test-token", str(raised.exception))
        self.assertNotIn("private request", str(raised.exception))

    def test_sse_reads_matching_multiline_event_without_waiting_for_eof(self):
        raw = (b'data: {"jsonrpc":"2.0","method":"notifications/progress"}\n\n'
               b'data: {"jsonrpc":"2.0",\n'
               b'data: "id":1,"result":{"answer":42}}\n\n'
               b'data: malformed trailing event must never be read\n\n')
        self.client._opener.open.return_value = Response(raw=raw, headers={"Content-Type": "text/event-stream"})
        self.assertEqual(self.client._request("tools/list"), {"answer": 42})

    def test_response_size_limit_applies_to_json_and_sse(self):
        for kind in ("application/json", "text/event-stream"):
            self.client._opener.open.return_value = Response(raw=b"x" * 101, headers={"Content-Type": kind})
            with patch.object(mc, "MAX_RESPONSE_BYTES", 100), self.assertRaises(mc.McpError) as raised:
                self.client._request("tools/list")
            self.assertEqual(raised.exception.reason_code, "response_too_large")

    def test_continuous_sse_heartbeats_cannot_hold_call_forever(self):
        self.ready()
        self.client._opener.open.return_value = Response(raw=b": keep-alive\n\n", headers={"Content-Type": "text/event-stream"})
        with patch.object(mc.time, "monotonic", side_effect=[0, 0, 1, 21]), self.assertRaises(mc.McpError) as raised:
            self.client.call("trade_send_market_order", {})
        self.assertEqual(raised.exception.reason_code, "response_timeout")
        self.assertTrue(raised.exception.dispatch_uncertain)
        self.assertEqual(self.client._opener.open.call_count, 1)

    def test_json_drip_feed_cannot_extend_total_response_deadline(self):
        self.client._opener.open.return_value = rpc_response(1, {})
        with patch.object(mc.time, "monotonic", side_effect=[0, 0, 21]), self.assertRaises(mc.McpError) as raised:
            self.client._request("tools/list")
        self.assertEqual(raised.exception.reason_code, "response_timeout")

    def test_timeout_never_retries_write(self):
        self.ready()
        self.client._opener.open.side_effect = TimeoutError("synthetic-test-token")
        with self.assertRaises(mc.McpError) as raised:
            self.client.call("trade_send_market_order", {"symbol": "EURUSD"})
        self.assertTrue(raised.exception.dispatch_uncertain)
        self.assertNotIn("synthetic-test-token", str(raised.exception))
        self.assertEqual(self.client._opener.open.call_count, 1)

    def test_session_404_never_retries_write_and_clears_schema(self):
        self.ready()
        self.client._schemas = {"old": {}}
        self.client._opener.open.side_effect = urllib.error.HTTPError(mc.DEFAULT_URL, 404, "gone", {}, None)
        with self.assertRaises(mc.McpError) as raised:
            self.client.call("trade_send_market_order", {})
        self.assertTrue(raised.exception.dispatch_uncertain)
        self.assertEqual(self.client._opener.open.call_count, 1)
        self.assertEqual(self.client._schemas, {})
        self.assertIsNone(self.client.session)

    def test_session_404_can_retry_read_after_reinitializing(self):
        self.ready()
        self.client._schemas = {"old": {}}
        self.client._opener.open.side_effect = [urllib.error.HTTPError(mc.DEFAULT_URL, 404, "gone", {}, None),
            rpc_response(2, {"protocolVersion": "2025-03-26", "serverInfo": {"name": "test"}}, **{"Mcp-Session-Id": "new"}),
            Response(raw=b""), rpc_response(3, tool_reply({"balance": 100}))]
        out = self.client.call("get_trading_account_info")
        self.assertEqual(mc.value_of(out), {"balance": 100})
        self.assertEqual(self.client._schemas, {})
        self.assertEqual(self.client.session, "new")

    def test_auth_refusal_is_not_retried(self):
        self.ready()
        self.client._opener.open.side_effect = urllib.error.HTTPError(mc.DEFAULT_URL, 401, "no", {}, None)
        with self.assertRaises(mc.McpError) as raised:
            self.client.call("get_trading_account_info")
        self.assertFalse(raised.exception.dispatch_uncertain)
        self.assertEqual(self.client._opener.open.call_count, 1)

    def test_nonfinite_request_is_rejected_before_dispatch(self):
        with self.assertRaises(mc.McpError) as raised:
            self.client._request("tools/call", {"name": "trade_send_market_order", "arguments": {"volume": float("nan")}})
        self.assertFalse(raised.exception.dispatch_uncertain)
        self.client._opener.open.assert_not_called()

    def test_unsupported_tool_never_initializes_or_sends(self):
        with self.assertRaises(mc.Refused):
            self.client.call("run_backtest")
        self.client._opener.open.assert_not_called()

    def test_reset_clears_all_session_state(self):
        self.ready()
        self.client._schemas = {"old": {}}
        self.client.server = {"name": "previous"}
        self.client.reset()
        self.assertEqual(self.client._schemas, {})
        self.assertEqual(self.client.server, {})
        self.assertFalse(self.client._initialized)

    def test_lock_contention_is_bounded_and_definitively_not_dispatched(self):
        self.client.timeout = 0.02
        for operation in (self.client.schemas, self.client.reset,
                          lambda: self.client.call("get_time_information"),
                          lambda: self.client.call("trade_send_market_order", {"symbol": "EURUSD"})):
            with self.subTest(operation=operation):
                errors = []
                finished = threading.Event()
                def worker():
                    try:
                        operation()
                    except Exception as exc:
                        errors.append(exc)
                    finally:
                        finished.set()
                self.client._lock.acquire()
                thread = threading.Thread(target=worker, daemon=True)
                try:
                    thread.start()
                    completed_before_unlock = finished.wait(0.5)
                finally:
                    self.client._lock.release()
                    thread.join(timeout=0.5)
                self.assertTrue(completed_before_unlock, "request waited indefinitely for MCP admission")
                self.assertEqual(len(errors), 1)
                self.assertIsInstance(errors[0], mc.McpError)
                self.assertEqual(errors[0].reason_code, "mcp_busy")
                self.assertFalse(errors[0].dispatch_uncertain)
                self.assertFalse(errors[0].retryable_read)
                self.client._opener.open.assert_not_called()

    def test_admission_releases_lock_after_protocol_failure(self):
        self.ready()
        self.client._opener.open.return_value = Response(raw=b"bad JSON")
        with self.assertRaises(mc.McpError):
            self.client.call("get_time_information")
        self.assertTrue(self.client._lock.acquire(blocking=False))
        self.client._lock.release()

    def test_schema_pagination_is_complete_and_cache_cannot_be_mutated(self):
        self.ready()
        schema = {"type": "object", "properties": {"symbol": {"type": "string"}}}
        self.client._opener.open.side_effect = [
            rpc_response(1, {"tools": [{"name": "get_chart_history", "inputSchema": schema}], "nextCursor": "next"}),
            rpc_response(2, {"tools": [{"name": "trade_send_market_order", "inputSchema": schema}]})]
        schemas = self.client.schemas()
        self.assertEqual(set(schemas), {"get_chart_history", "trade_send_market_order"})
        schemas["get_chart_history"]["properties"].clear()
        self.assertIn("symbol", self.client.schemas()["get_chart_history"]["properties"])
        self.assertEqual(self.client._opener.open.call_count, 2)
        second_payload = json.loads(self.client._opener.open.call_args_list[1].args[0].data)
        self.assertEqual(second_payload["params"], {"cursor": "next"})

    def test_repeated_schema_cursor_never_caches_partial_list(self):
        self.ready()
        self.client._opener.open.side_effect = [rpc_response(1, {"tools": [], "nextCursor": "same"}),
                                                rpc_response(2, {"tools": [], "nextCursor": "same"})]
        with self.assertRaises(mc.McpError) as raised:
            self.client.schemas()
        self.assertEqual(raised.exception.reason_code, "invalid_schema_list")
        self.assertEqual(self.client._schemas, {})

    def test_schema_lookup_404_reconnects_without_using_stale_schema(self):
        self.ready()
        self.client._opener.open.side_effect = [urllib.error.HTTPError(mc.DEFAULT_URL, 404, "gone", {}, None),
            rpc_response(2, {"protocolVersion": "2025-03-26", "serverInfo": {"name": "test"}}, **{"Mcp-Session-Id": "new"}),
            Response(raw=b""), rpc_response(3, {"tools": [{"name": "get_chart_history", "inputSchema": {"type": "object"}}]})]
        self.assertEqual(self.client.schemas(), {"get_chart_history": {"type": "object"}})
        self.assertEqual(self.client.session, "new")

    def test_new_session_header_discards_cached_schema(self):
        self.ready()
        self.client._schemas = {"old": {}}
        self.client._opener.open.return_value = rpc_response(1, {}, **{"Mcp-Session-Id": "new"})
        self.client._request("tools/list")
        self.assertEqual(self.client._schemas, {})


if __name__ == "__main__":
    unittest.main()
