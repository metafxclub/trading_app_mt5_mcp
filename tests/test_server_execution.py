"""Mocked terminal contract tests. No credentials, HTTP transport or real MT5 are used."""
import asyncio
import copy
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from pydantic import ValidationError

import mcp_client as mc
import server as s


def schema(*names, required=()):
    return {"type": "object", "properties": {name: {"type": "number" if "ticket" in name else "string"}
                                              for name in names}, "required": list(required)}


class FakeTerminal:
    def __init__(self):
        self.now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
        self.broker = self.now + timedelta(hours=2)
        self.acc = {"login": 12345, "server": "Unit-Demo", "type": "demo", "currency": "USD",
                    "balance": 10000, "read_only": False}
        self.term = {"server_connected": True, "mcp_trade_allowed": True, "experts_trade_allowed": True}
        self.row = {"symbol": "XAUUSD", "bid": 2500.0, "ask": 2500.2, "digits": 2, "point": .01,
                    "tick_size": .01, "contract_size": 100, "currency_profit": "USD", "currency_base": "XAU",
                    "trade_calculation_mode": "forex", "trade_mode": 4, "volume_min": .01,
                    "volume_max": 100, "volume_step": .01, "trade_stops_level": 0, "trade_freeze_level": 0,
                    "update_time": self.broker.isoformat()}
        self.positions, self.orders, self.closed, self.old_orders, self.bars = [], [], [], [], []
        self.writes, self.reads = [], []
        self.reply_code = 10009
        self.uncertain = False
        self.apply_write = True
        self.change_account_on_write = False
        self.server = {"name": "Mock MT5"}
        self._schemas = {
            "trade_send_market_order": schema("symbol", "type", "volume", "sl", "tp", "comment", required=("symbol", "type", "volume")),
            "trade_send_pending_order": schema("symbol", "type", "volume", "price", "sl", "tp", "comment", required=("symbol", "type", "volume", "price")),
            "trade_modify_sl_tp": schema("symbol", "position_ticket", "order_ticket", "sl", "tp", required=("symbol",)),
            "trade_close_single_position": schema("symbol", "position_ticket", required=("symbol", "position_ticket")),
            "trade_delete_order": schema("symbol", "order_ticket", required=("symbol", "order_ticket")),
        }

    def schemas(self):
        return copy.deepcopy(self._schemas)

    def reset(self):
        pass

    def raw(self, name, args=None):
        self.reads.append(name)
        if name == "get_trading_account_info":
            return {"account": copy.deepcopy(self.acc), "terminal": copy.deepcopy(self.term)}
        if name == "get_time_information":
            return {"utc_time": self.now.isoformat() + "Z", "trade_server_last_known_time": self.broker.isoformat()}
        if name == "get_marketwatch_symbols":
            return [copy.deepcopy(self.row)] if not args.get("symbol") or args["symbol"] == self.row["symbol"] else []
        if name == "get_trading_open_positions":
            return {"positions": copy.deepcopy(self.positions), "orders": copy.deepcopy(self.orders)}
        if name == "get_trading_history_positions":
            return copy.deepcopy(self.closed)
        if name == "get_trading_history_orders":
            return copy.deepcopy(self.old_orders)
        if name == "get_chart_history":
            return copy.deepcopy(self.bars)
        raise AssertionError("unexpected read: " + name)

    def call(self, name, args=None):
        if name not in self._schemas:
            return {"structuredContent": self.raw(name, args or {})}
        self.writes.append((name, copy.deepcopy(args)))
        # The write-ahead record must already be durable at the moment of dispatch.
        self.assert_reserved()
        ticket = "500000000001"
        if self.apply_write and self.reply_code in (10008, 10009, 10010):
            if name in ("trade_send_market_order", "trade_send_pending_order"):
                row = {"position_id": ticket, "order_id": ticket, "symbol": args["symbol"], "action": args["type"],
                       "volume": args["volume"], "price_open": args.get("price", self.row["ask"]),
                       "stop_loss": args.get("sl", 0), "take_profit": args.get("tp", 0),
                       "create_time": self.broker.isoformat(), "comment": args["comment"]}
                (self.positions if name.endswith("market_order") else self.orders).append(row)
            elif name == "trade_modify_sl_tp":
                rows = self.orders if "order_ticket" in args else self.positions
                for row in rows:
                    if "sl" in args:
                        row["stop_loss"] = args["sl"]
                    if "tp" in args:
                        row["take_profit"] = args["tp"]
            elif name == "trade_close_single_position":
                row = self.positions.pop(0)
                self.closed.append({**row, "close_volume": row["volume"], "open_time": row["create_time"],
                                    "close_time": self.broker.isoformat(), "profit": 2.0})
            elif name == "trade_delete_order":
                row = self.orders.pop(0)
                self.old_orders.append({**row, "state": "canceled", "time_done": self.broker.isoformat()})
        if self.change_account_on_write:
            self.acc["login"] += 1
        if self.uncertain:
            raise mc.McpError("response interrupted", dispatch_uncertain=True, reason_code="transport_interrupted")
        return {"structuredContent": {"retcode": self.reply_code, "order": ticket}}

    def assert_reserved(self):
        identity = s.fingerprint([str(self.acc["login"]), self.acc["server"], self.acc["type"]])
        if not s.execution_store().pending(identity):
            raise AssertionError("trade dispatched without durable reservation")


async def api(path, body=None, method="POST", headers=None):
    events = []
    payload = json.dumps(body).encode() if body is not None else b""
    first = True
    async def receive():
        nonlocal first
        if first:
            first = False
            return {"type": "http.request", "body": payload, "more_body": False}
        await asyncio.sleep(1)
        return {"type": "http.disconnect"}
    async def send(event):
        events.append(event)
    head = {"host": "127.0.0.1:8790", "content-type": "application/json", "x-mcp-terminal": "1", **(headers or {})}
    await s.app({"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"}, "http_version": "1.1",
                 "method": method, "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"",
                 "root_path": "", "headers": [(k.encode(), v.encode()) for k, v in head.items()],
                 "client": ("127.0.0.1", 45000), "server": ("127.0.0.1", 8790)}, receive, send)
    code = next(e["status"] for e in events if e["type"] == "http.response.start")
    raw = b"".join(e.get("body", b"") for e in events)
    return code, json.loads(raw)


class ServerExecutionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.mt = FakeTerminal()
        for name, value in (("HOME", self.home), ("SETTINGS", self.home / "settings.json"),
                            ("JOURNAL", self.home / "journal.jsonl")):
            p = patch.object(s, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(s, "client", return_value=self.mt)
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(mc, "key_status", return_value={"set": True, "source": "mock"})
        p.start()
        self.addCleanup(p.stop)
        self.identity = s.account()["identity"]

    def market(self, **kw):
        return s.MarketIn(**{"request_id": "unit-test-0001", "expected_account": self.identity,
                             "symbol": "XAUUSD", "side": "buy", "volume": .01, "sl": 2490, "tp": 2520, **kw})

    def target_body(self, **kw):
        return {"request_id": "unit-modify-01", "expected_account": self.identity,
                "ticket": "500000000001", "symbol": "XAUUSD", **kw}

    def seed_position(self):
        return s.order_market(self.market())

    def test_creation_reads_back_and_exact_repeat_never_dispatches_twice(self):
        out = self.seed_position()
        self.assertTrue(out["verified"])
        self.assertEqual(out["execution_state"], "completed")
        self.assertEqual(out["ticket"], "500000000001")
        replay = s.order_market(self.market())
        self.assertTrue(replay["replayed"])
        self.assertEqual(len(self.mt.writes), 1)

    def test_unknown_no_evidence_blocks_new_id_and_survives_new_store_instance(self):
        self.mt.uncertain, self.mt.apply_write = True, False
        out = self.seed_position()
        self.assertEqual(out["execution_state"], "unknown")
        for _ in range(2):
            self.assertFalse(s.execution_view("unit-test-0001")["verified"])
        self.assertTrue(s.order_market(self.market())["replayed"])
        with self.assertRaises(HTTPException) as ctx:
            s.order_market(self.market(request_id="unit-test-0002"))
        self.assertEqual(ctx.exception.detail["blocking_request_id"], "unit-test-0001")
        self.assertEqual(len(self.mt.writes), 1)

    def test_unknown_applied_order_reconciles_by_exact_comment_account_and_volume(self):
        self.mt.uncertain = True
        out = self.seed_position()
        self.assertTrue(out["verified"])
        self.assertEqual(out["evidence"]["source"], "open_positions")
        self.assertEqual(len(self.mt.writes), 1)

    def test_unknown_cannot_use_manual_position_or_wrong_volume_as_evidence(self):
        self.mt.uncertain, self.mt.apply_write = True, False
        self.seed_position()
        self.mt.positions = [{"position_id": "500000000001", "symbol": "XAUUSD", "action": "buy", "volume": 1,
                              "comment": "manual", "create_time": self.mt.broker.isoformat()}]
        self.assertFalse(s.execution_view("unit-test-0001")["verified"])
        self.assertEqual(len(self.mt.writes), 1)

    def test_partial_ack_does_not_claim_full_fill(self):
        self.mt.reply_code = 10010
        out = self.seed_position()
        self.assertEqual(out["execution_state"], "partial")
        self.assertFalse(out["verified"])
        self.assertTrue(s.status()["execution"]["blocked"])

    def test_partial_reconciles_only_after_filled_order_links_exact_position(self):
        self.mt.reply_code = 10010
        self.seed_position()
        position = self.mt.positions[0]
        position["position_id"] = "500000000999"
        self.mt.old_orders = [{"order_id": "500000000001", "position_id": "500000000999", "state": "filled",
                               "volume_initial": .01, "volume_current": 0, "symbol": "XAUUSD", "comment": position["comment"]}]
        out = s.execution_view("unit-test-0001")
        self.assertTrue(out["verified"])
        self.assertEqual(out["evidence"]["position_ticket"], "500000000999")
        self.assertEqual(len(self.mt.writes), 1)

    def test_pending_filled_before_readback_uses_order_position_link(self):
        original_call = self.mt.call
        def immediate_fill(name, args=None):
            result = original_call(name, args)
            if name == "trade_send_pending_order":
                position = self.mt.orders.pop()
                position["position_id"] = "500000000999"
                position["action"] = "buy"
                self.mt.positions.append(position)
                self.mt.old_orders.append({"order_id": "500000000001", "position_id": "500000000999", "state": "filled",
                                           "volume_initial": .01, "volume_current": 0, "symbol": "XAUUSD", "comment": position["comment"]})
            return result
        with patch.object(self.mt, "call", side_effect=immediate_fill):
            out = s.order_pending(s.PendingIn(**self.market().model_dump(), price=2495))
        self.assertTrue(out["verified"])
        self.assertEqual(out["evidence"]["source"], "filled_order_and_position")

    def test_fill_with_wrong_protection_stays_blocked_until_readback_matches(self):
        original_call = self.mt.call
        def wrong_sl(name, args=None):
            result = original_call(name, args)
            if name == "trade_send_market_order":
                self.mt.positions[0]["stop_loss"] = 0
            return result
        with patch.object(self.mt, "call", side_effect=wrong_sl):
            out = self.seed_position()
        self.assertFalse(out["verified"])
        self.assertTrue(out["fill_verified"])
        self.assertEqual(out["reason_code"], "execution_protection_mismatch")
        self.assertTrue(s.status()["execution"]["blocked"])
        self.mt.positions[0]["stop_loss"] = 2490
        self.assertTrue(s.execution_view("unit-test-0001")["verified"])

    def test_expired_prepared_quote_rejected_after_reservation_without_dispatch(self):
        original_check = s.check_demo
        checks = 0
        with patch.object(s.time, "monotonic", return_value=0) as monotonic:
            def check(expected=None):
                nonlocal checks
                checks += 1
                result = original_check(expected)
                if checks == 2:
                    monotonic.return_value = 6
                return result
            with patch.object(s, "check_demo", side_effect=check):
                out = self.seed_position()
        self.assertEqual(out["execution_state"], "rejected")
        self.assertFalse(out["dispatched"])
        self.assertEqual(self.mt.writes, [])

    def test_positive_ack_without_broker_readback_stays_unverified(self):
        self.mt.apply_write = False
        out = self.seed_position()
        self.assertEqual(out["execution_state"], "filled")
        self.assertFalse(out["verified"])

    def test_account_change_during_dispatch_remains_unknown(self):
        self.mt.change_account_on_write = True
        out = self.seed_position()
        self.assertEqual(out["execution_state"], "unknown")
        self.assertFalse(out["verified"])
        with self.assertRaises(HTTPException):
            s.execution_view("unit-test-0001")

    def test_account_hash_is_stable_opaque_and_changes_with_login_server_type(self):
        self.assertRegex(self.identity, r"^[a-f0-9]{64}$")
        self.assertNotIn("login", s.account())
        for key, value in (("login", 789), ("server", "Different"), ("type", "real")):
            saved = self.mt.acc[key]
            self.mt.acc[key] = value
            self.assertNotEqual(s.account()["identity"], self.identity)
            self.mt.acc[key] = saved

    def test_wrong_or_missing_account_identity_never_dispatches(self):
        with self.assertRaises(HTTPException):
            s.order_market(self.market(expected_account="a" * 64))
        self.mt.acc.pop("login")
        with self.assertRaises(HTTPException):
            self.seed_position()
        self.assertEqual(self.mt.writes, [])

    def test_permissions_are_fail_closed_and_explicit_false_is_not_truthy(self):
        for key in ("server_connected", "experts_trade_allowed", "mcp_trade_allowed"):
            for value in (None, False, "true", 1):
                self.mt.term[key] = value
                with self.assertRaises(HTTPException):
                    self.seed_position()
            self.mt.term[key] = True
        self.mt.acc["read_only"] = None
        with self.assertRaises(HTTPException):
            self.seed_position()
        self.assertEqual(self.mt.writes, [])

    def test_stale_quote_or_unproven_clock_prevents_dispatch(self):
        self.mt.row["update_time"] = (self.mt.broker - timedelta(minutes=1)).isoformat()
        with self.assertRaises(HTTPException):
            self.seed_position()
        self.mt.row["update_time"] = self.mt.broker.isoformat()
        self.mt.now -= timedelta(minutes=2)
        with self.assertRaises(HTTPException):
            self.seed_position()
        self.assertEqual(self.mt.writes, [])

    def test_quote_uses_broker_time_domain_not_system_utc_or_local_offset(self):
        q = s.quote("XAUUSD")
        self.assertTrue(q["quote_fresh"])
        self.assertEqual(q["quote_age_seconds"], 0)
        self.assertEqual(q["account_identity"], self.identity)
        self.assertEqual(s.status()["clock"]["broker_utc_offset_seconds"], 7200)

    def test_ticket_precision_and_schema_representability(self):
        for value in (True, 500000000001.0, "1e10", "-1", str(2**64)):
            with self.assertRaises(ValidationError):
                s.CloseIn(**self.target_body(ticket=value))
        self.assertEqual(s.CloseIn(**self.target_body(ticket=500000000001)).ticket, "500000000001")
        with self.assertRaises(HTTPException):
            s.mcp_ticket(str(2**53 + 1), {"type": "number"})
        self.assertEqual(s.mcp_ticket(str(2**64 - 1), {"type": "string"}), str(2**64 - 1))

    def test_null_and_omitted_sl_preserve_current_sl_explicit_zero_clears(self):
        self.seed_position()
        s.position_modify(s.ModifyIn(**self.target_body(tp=2530, sl=None)))
        self.assertNotIn("sl", self.mt.writes[-1][1])
        self.assertEqual(self.mt.positions[0]["stop_loss"], 2490)
        s.position_modify(s.ModifyIn(**self.target_body(request_id="unit-modify-02", sl=0)))
        self.assertEqual(self.mt.positions[0]["stop_loss"], 0)
        self.assertNotIn("tp", self.mt.writes[-1][1])

    def test_partial_close_and_ticket_symbol_mismatch_rejected_before_dispatch(self):
        self.seed_position()
        for extra in ({"volume": .005}, {"symbol": "EURUSD"}):
            with self.assertRaises(HTTPException):
                s.position_close(s.CloseIn(**self.target_body(**extra)))
        self.assertEqual(len(self.mt.writes), 1)

    def test_close_replay_returns_cached_receipt_after_position_disappears(self):
        self.seed_position()
        body = s.CloseIn(**self.target_body())
        out = s.position_close(body)
        self.assertTrue(out["verified"])
        self.assertEqual(out["evidence"]["source"], "closed_positions")
        self.assertTrue(s.position_close(body)["replayed"])
        self.assertEqual(len(self.mt.writes), 2)

    def test_pending_modify_delete_preserve_guard_and_reconcile_history(self):
        body = s.PendingIn(**self.market().model_dump(), price=2495)
        out = s.order_pending(body)
        self.assertTrue(out["verified"])
        self.assertEqual(self.mt.writes[-1][1]["type"], "buy_limit")
        self.assertNotIn("order_type", self.mt.writes[-1][1])
        s.order_modify(s.ModifyIn(**self.target_body(tp=2530)))
        self.assertEqual(self.mt.orders[0]["stop_loss"], 2490)
        deleted = s.order_delete(s.DeleteIn(**self.target_body(request_id="unit-delete-01")))
        self.assertTrue(deleted["verified"])
        self.assertEqual(deleted["evidence"]["source"], "order_history")

    def test_request_id_cannot_be_reused_with_changed_payload(self):
        self.seed_position()
        with self.assertRaises(HTTPException) as ctx:
            s.order_market(self.market(volume=.02))
        self.assertEqual(ctx.exception.detail["detail"], "request_id_conflict")
        self.assertEqual(len(self.mt.writes), 1)

    def test_journal_failure_does_not_lose_execution_receipt(self):
        with patch.object(s, "journal", side_effect=OSError("disk error")):
            out = self.seed_position()
        self.assertTrue(out["verified"])
        self.assertIn("journal_warning", out)
        self.assertTrue(s.order_market(self.market())["replayed"])
        self.assertEqual(len(self.mt.writes), 1)

    def test_nonzero_magic_and_unsupported_important_args_are_rejected(self):
        with self.assertRaises(HTTPException):
            s.set_settings(s.SettingsIn(magic=123))
        with self.assertRaises(HTTPException):
            s.fit_args("trade_close_single_position", {"symbol": "XAUUSD", "position_ticket": "123", "volume": .01})

    def test_price_digits_zero_and_tick_quantization(self):
        self.assertEqual(s.round_price(123.6, {"digits": 0, "point": 1}), 124)
        self.assertEqual(s.round_price(1.13, {"digits": 2, "point": .01, "tick_size": .25}), 1.25)
        self.assertEqual(s.round_price(1.12, {"digits": 2, "point": .01, "tick_size": .25}), 1.0)

    def test_sizing_reads_fresh_balance_and_rejects_unsupported_mode(self):
        risk = s.SizeIn(symbol="XAUUSD", side="buy", sl=2490, risk={"mode": "percent", "value": 1})
        first = s.size(risk)
        self.mt.acc["balance"] = 20000
        second = s.size(risk)
        self.assertGreater(second["volume"], first["volume"])
        self.assertFalse(second["costs_included"])
        self.mt.row["trade_calculation_mode"] = "futures"
        with self.assertRaises(HTTPException):
            s.size(risk)

    def test_history_costs_are_null_without_evidence_not_invented_zero(self):
        row = s.norm_closed({"position_id": "500000000001", "profit": 3, "commission": -1})
        self.assertEqual(row["commission"], -1)
        self.assertIsNone(row["swap"])
        self.assertIsNone(row["net_profit"])
        self.assertFalse(row["net_profit_verified"])
        self.assertFalse(row["costs_complete"])

    def test_closed_candles_exclude_forming_and_preserve_clock_domain(self):
        start = self.mt.broker.replace(minute=0, second=0, microsecond=0)
        self.mt.bars = [{"time": (start - timedelta(hours=i)).isoformat(), "open": 2, "high": 4, "low": 1, "close": 3}
                        for i in (0, 1, 2)]
        out = s.candles("XAUUSD", tf="H1", closed_only=True)
        self.assertEqual(len(out["bars"]), 2)
        self.assertTrue(all(b["closed"] for b in out["bars"]))
        self.assertEqual(out["time_domain"], "broker_wall_clock_encoded_as_utc")
        self.assertEqual(out["account_identity"], self.identity)

    def test_conflicting_duplicate_or_malformed_candles_are_not_silently_selected(self):
        start = self.mt.broker - timedelta(hours=2)
        good = {"time": start.isoformat(), "open": 2, "high": 4, "low": 1, "close": 3}
        for bad in ({**good, "close": 2.5}, {**good, "low": 10}):
            self.mt.bars = [good, bad]
            with self.assertRaises(HTTPException):
                s.candles("XAUUSD", tf="H1", closed_only=True)

    def test_history_exposes_truncation(self):
        self.mt.closed = [{"position_id": str(1000 + i), "profit": 1} for i in range(301)]
        out = s.history()
        self.assertTrue(out["has_more"])
        self.assertTrue(out["truncated"])
        self.assertEqual(out["count"], 300)
        self.assertEqual(out["available_count"], 301)

    def test_diagnostics_never_emit_account_login_or_name(self):
        self.mt.acc["name"] = "Private Customer"
        out = s.diagnostics("XAUUSD")
        text = json.dumps(out)
        self.assertIn("login", out["account_fields"])
        self.assertNotIn("12345", text)
        self.assertNotIn("Private Customer", text)

    def test_api_validation_error_is_definitely_unsent_and_has_request_id(self):
        body = self.market().model_dump()
        body["volume"] = -1
        status, out = asyncio.run(api("/api/order/market", body))
        self.assertEqual(status, 422)
        self.assertFalse(out["dispatched"])
        self.assertEqual(out["request_id"], body["request_id"])
        self.assertEqual(self.mt.writes, [])

    def test_api_preflight_rejection_and_origin_protection(self):
        body = self.market(sl=2600).model_dump()
        status, out = asyncio.run(api("/api/order/market", body))
        self.assertEqual(status, 400)
        self.assertFalse(out["dispatched"])
        self.assertEqual(out["execution_state"], "rejected")
        status, _ = asyncio.run(api("/api/order/market", self.market().model_dump(), headers={"origin": "https://evil.example"}))
        self.assertEqual(status, 403)
        self.assertEqual(self.mt.writes, [])

    def test_api_post_and_get_reconciliation_never_send_again(self):
        body = self.market().model_dump()
        status, out = asyncio.run(api("/api/order/market", body))
        self.assertEqual(status, 200)
        self.assertTrue(out["verified"])
        status, out = asyncio.run(api("/api/execution/" + body["request_id"], method="GET"))
        self.assertEqual(status, 200)
        self.assertTrue(out["verified"])
        self.assertEqual(len(self.mt.writes), 1)


if __name__ == "__main__":
    unittest.main()
