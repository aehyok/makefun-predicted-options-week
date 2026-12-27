"""Deterministic tests. Fake API/market fixtures never send real orders."""
from contextlib import redirect_stdout
from datetime import timedelta
import io
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from python import main as bot

NOW = bot.instant("2026-12-28T15:00:00Z")
BTC = "BTC_USDC-29JAN27-50000-C"
ETH = "ETH_USDC-29JAN27-1600-P"
US = "SPY270115C00600000"


def quote(now=NOW, bid: float = 99, ask: float = 101, index: float = 50000,
          iv: float = 60, delta: float = 0.5):
    return bot.Quote(bid, ask, now.timestamp(), index, iv, delta)


class FakeMarket:
    def __init__(self):
        self.quotes = {BTC: quote(), ETH: quote(index=1600, delta=-0.5),
                       US: quote(bid=1.99, ask=2.01, index=600)}
        self.contracts = []

    def ticker(self, symbol, now):
        return self.quotes[symbol]

    def us_quote(self, symbol, now):
        return self.quotes.get(symbol)

    def universe(self, now):
        return [bot.contract(s) for s in self.contracts]

    def anchor(self, underlying):
        return {"SPY": 600, "QQQ": 500, "AAPL": 250}[underlying]


class Harness(bot.Bot):
    market: Any  # Tests inject either the deterministic fake or the real public-data adapter.

    def __init__(self, state, config=None, market=None):
        super().__init__(config or bot.Config(), state, "abcdef12", "test-placeholder",
                         market or FakeMarket(), clock=lambda: NOW)
        self.account = {"agent_id": "test-agent", "equity": "100000", "cash": "100000",
                        "buying_power": "100000"}
        self.positions = []
        self.fill_rows = []
        self.orders = []
        self.posts = []
        self.instruments = []
        self.fills_error = False
        self.submit_error: bool | Exception = False

    def api(self, path, payload=None, method=None):
        url = urlsplit(path)
        params = parse_qs(url.query)
        if url.path == "/v1/account":
            return self.account.copy()
        if url.path == "/v1/positions":
            return {"items": self.positions}
        if url.path == "/v1/fills":
            if self.fills_error:
                raise bot.TransportError(503)
            after = int(params.get("after", [0])[0])
            return {"items": [f for f in self.fill_rows if f["seq"] > after], "has_more": False}
        if url.path == "/v1/instruments":
            return {"items": self.instruments, "has_more": False}
        if url.path.startswith("/v1/instruments/"):
            return {"asset_class": "option", "status": "active", "tradable": True,
                    "price_increment": "0.01", "close_only": False}
        if payload is not None:
            self.posts.append(payload.copy())
            if self.submit_error:
                raise self.submit_error if isinstance(self.submit_error, Exception) else bot.TransportError()
            order = {**payload, "id": "test-order", "status": "filled", "filled_qty": payload["qty"]}
            self.orders.append(order)
            return {"order": order, "receipt": {}}
        if url.path == "/v1/orders":
            rows = self.orders
            if "client_order_id" in params:
                rows = [o for o in rows if o["client_order_id"] == params["client_order_id"][0]]
            if params.get("status") == ["open"]:
                rows = [o for o in rows if o["status"] not in bot.TERMINAL]
            return {"items": rows, "has_more": False}
        if method == "DELETE":
            self.orders[0]["status"] = "cancelled"
            return self.orders[0]
        if url.path.startswith("/v1/orders/"):
            return self.orders[0]
        raise AssertionError("Unexpected fake API route")


class StateCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "state.json"
        self.state = bot.State(self.path)
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.state.close)
        self.log = io.StringIO()
        context = redirect_stdout(self.log)
        context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)


class IdentityTests(StateCase):
    def test_commit_exact(self):
        self.assertEqual(bot.commit8("0123abcd"), "0123abcd")
        for value in ("ABCDEF12", "abcdef1", "abcdef123", "abcdef12\n", " abcdef12", "ghijkl12", ""):
            with self.subTest(value=value), self.assertRaises(ValueError):
                bot.commit8(value)

    def test_git_fallback(self):
        with patch.object(bot.subprocess, "check_output", return_value="abcdef12\n"):
            self.assertEqual(bot.commit8(), "abcdef12")
        with patch.object(bot.subprocess, "check_output", return_value="abcdef123\n"):
            with self.assertRaises(ValueError):
                bot.commit8()

    def test_monotonic_restart(self):
        self.assertEqual(self.state.next_id("abcdef12"), "mf1.abcdef12.1")
        self.state.close()
        state = bot.State(self.path)
        try:
            self.assertEqual(state.next_id("12345678"), "mf1.12345678.2")
        finally:
            state.close()

    def test_exclusive_lock(self):
        with self.assertRaises(BlockingIOError):
            bot.State(self.path)

    def test_corrupt_state_not_reset(self):
        self.state.close()
        self.path.write_text('{"version":1,"seq":-1}')
        with self.assertRaises(ValueError):
            bot.State(self.path)

    def test_option_symbol_whitelist(self):
        for symbol in ("BTC-USD", "SPY", "EUR-USD", "BTC-PERP", "BTC-29JAN27-50000-C"):
            with self.assertRaises(ValueError):
                bot.contract(symbol)
        self.assertEqual(bot.contract(BTC).step, 0.01)
        self.assertEqual(bot.contract(ETH).step, 0.1)
        self.assertEqual(bot.contract(US).multiplier, 100)


class MarketTests(unittest.TestCase):
    def test_nyse_boundaries_and_holiday(self):
        for value, expected in (("2026-12-28T14:34:59Z", False), ("2026-12-28T14:35:00Z", True),
                                ("2026-12-28T20:49:59Z", True), ("2026-12-28T20:50:00Z", False),
                                ("2027-01-01T15:00:00Z", False), ("2027-01-02T15:00:00Z", False),
                                ("2027-01-04T15:00:00Z", True), ("2027-01-05T15:00:00Z", False)):
            with self.subTest(value=value):
                self.assertEqual(bot.nyse_open(bot.instant(value)), expected)
        self.assertTrue(bot.nyse_open(bot.instant("2026-12-28T14:30:00Z"), regular=True))
        self.assertFalse(bot.nyse_open(bot.instant("2026-12-28T21:00:00Z"), regular=True))

    def test_spread_freshness(self):
        self.assertTrue(quote(bid=97.75, ask=102.25).usable(NOW))
        for q in (quote(bid=97, ask=103), quote(bid=0), quote(bid=102),
                  quote(bid=math.nan), quote(now=NOW - timedelta(seconds=121)),
                  quote(now=NOW + timedelta(seconds=6))):
            self.assertFalse(q.usable(NOW))

    def test_ticker_parse(self):
        q = bot.parse_quote({"best_bid_price": 99, "best_ask_price": 101,
                             "timestamp": NOW.timestamp() * 1000, "index_price": 50000,
                             "mark_iv": 60, "greeks": {"delta": 0.5}}, NOW, True)
        self.assertEqual(q, quote())
        self.assertFalse(bot.parse_quote({"mark_price": 100}, NOW, True).usable(NOW))

    def test_quote_requires_timestamp(self):
        self.assertFalse(bot.parse_quote({"bid": 99, "ask": 101}, NOW).usable(NOW))
        self.assertTrue(bot.parse_quote({"bid": 99, "ask": 101, "timestamp": NOW.isoformat()}, NOW).usable(NOW))

    def test_momentum_iv_and_gap(self):
        history = [[NOW.timestamp() - (11 - i) * 60, 100, 49000 + i * 100, 60] for i in range(12)]
        self.assertEqual(bot.signal(history, quote(), bot.contract(BTC), NOW), 1)
        self.assertEqual(bot.signal(history, quote(iv=80), bot.contract(BTC), NOW), 0)
        self.assertEqual(bot.signal(history[:3], quote(), bot.contract(BTC), NOW), 0)
        stale = [[t - 86400, m, p, v] for t, m, p, v in history[:-1]] + [history[-1]]
        self.assertEqual(bot.signal(stale, quote(), bot.contract(BTC), NOW), 0)
        down = [[t, m, 51000 - i * 100, v] for i, (t, m, p, v) in enumerate(history)]
        self.assertEqual(bot.signal(down, quote(delta=-0.5), bot.contract("BTC_USDC-29JAN27-50000-P"), NOW), 1)

    def test_universe_selection(self):
        def row(symbol, bid=99, ask=101, index=50000):
            return {"instrument_name": symbol, "bid_price": bid, "ask_price": ask,
                    "underlying_price": index, "open_interest": 100}
        items = [row(BTC), row(ETH, index=1600), row("BTC_USDC-1JAN27-50000-C"),
                 row("BTC_USDC-8JAN27-50000-P", ask=150), row("BTC_USDC-8JAN27-80000-C"),
                 row("BTC_USDC-8JAN27-50000-C", bid=0), row("BTC-USD")]
        with patch.object(bot, "request", return_value={"result": items}):
            selected = bot.Market(bot.Config()).universe(NOW)
        self.assertEqual({c.symbol for c in selected}, {BTC, ETH})

    def test_override_rejects_nonoption(self):
        with patch.dict(os.environ, {"TRADE_SYMBOLS": "BTC-USD", "REFERENCE_PRICES": ""}):
            with self.assertRaises(ValueError):
                bot.Config.env()


class RiskTests(unittest.TestCase):
    def test_sizes_limits_and_steps(self):
        for symbol, ask in ((BTC, 3333), (ETH, 103), (US, 3)):
            c = bot.contract(symbol)
            qty = bot.size(c, ask, 10000, 1400, fraction=0.99)
            self.assertLessEqual(qty * ask * c.multiplier, 100 + 1e-9)
            self.assertEqual(qty, bot.floor_step(qty, c.step))
            if c.multiplier == 100:
                self.assertLessEqual(qty, 1)
        self.assertEqual(bot.size(bot.contract(US), 6, 10000, 0, fraction=0.05), 0)
        self.assertEqual(bot.size(bot.contract(BTC), 100, 10000, 1500), 0)
        self.assertEqual(bot.size(bot.contract(BTC), 100, 10000, 0, scale=0), 0)
        self.assertEqual(bot.size(bot.contract(BTC), 100, 10000, 0, cash=0), 0)
        self.assertEqual(bot.size(bot.contract(BTC), 100, 10000, 0, current=501), 0)

    def test_drawdown_scale(self):
        for dd, expected in ((0, 1), (0.0099, 1), (0.01, 0.5), (0.0199, 0.5), (0.02, 0), (0.1, 0)):
            self.assertEqual(bot.risk_scale(dd), expected)


class ExecutionTests(StateCase):
    def position(self, symbol=BTC, qty="1", mark="100", cost="100"):
        return {"asset_class": "option", "symbol": symbol, "qty": qty, "mark_price": mark, "avg_cost": cost}

    def test_tagged_option_only_request_and_readback(self):
        runner = Harness(self.state)
        self.assertTrue(runner.submit(bot.contract(BTC), "buy", 0.01, quote(), NOW, "micro"))
        body = runner.posts[0]
        self.assertEqual(body["client_order_id"], "mf1.abcdef12.1")
        self.assertEqual(body["asset_class"], "option")
        self.assertEqual(body["time_in_force"], "day")
        self.assertEqual(body["position_effect"], "open")
        self.assertEqual(body["type"], "limit")
        self.assertEqual(body["limit_price"], "101")
        self.assertFalse(runner.submit(bot.contract(BTC), "buy", 0.01, quote(), NOW, "micro"))
        self.assertTrue(runner.reconcile(NOW))
        self.assertEqual(self.state.data["entries"][BTC]["purpose"], "micro")

    def test_submission_refreshes_clock_and_us_cap(self):
        runner = Harness(self.state)
        runner.clock = lambda: bot.instant("2026-12-28T20:51:00Z")
        self.assertFalse(runner.submit(bot.contract(US), "buy", 1, quote(), NOW, "us_grid"))
        runner.clock = lambda: NOW
        self.assertFalse(runner.submit(bot.contract(US), "buy", 2, quote(), NOW, "us_grid"))
        self.assertFalse(runner.submit(bot.contract(BTC), "buy", 0.001, quote(), NOW, "micro"))
        self.assertEqual(runner.posts, [])

    def test_ambiguous_post_retains_journal_and_blocks_new_id(self):
        runner = Harness(self.state)
        runner.submit_error = True
        self.assertFalse(runner.submit(bot.contract(BTC), "buy", 0.01, quote(), NOW, "micro"))
        saved = json.loads(self.path.read_text())
        self.assertEqual(saved["pending"]["body"]["client_order_id"], "mf1.abcdef12.1")
        self.assertFalse(runner.submit(bot.contract(ETH), "buy", 0.1, quote(), NOW, "micro"))
        self.assertEqual(len(runner.posts), 1)

    def test_restart_replays_same_identity_without_new_sequence(self):
        runner = Harness(self.state)
        runner.submit_error = True
        runner.submit(bot.contract(BTC), "buy", 0.01, quote(), NOW, "micro")
        runner.submit_error = False
        self.assertFalse(runner.reconcile(NOW))
        self.assertEqual(runner.posts[0], runner.posts[1])
        self.assertEqual(self.state.data["seq"], 1)
        self.assertTrue(runner.reconcile(NOW))

    def test_partial_close_keeps_entry_metadata(self):
        runner = Harness(self.state)
        self.state.data["entries"][BTC] = {"purpose": "micro", "time": NOW.timestamp() - 1000}
        runner.submit(bot.contract(BTC), "sell", 1, quote(), NOW, "risk_close")
        runner.orders[0].update(status="cancelled", filled_qty="0.2")
        runner.reconcile(NOW)
        self.assertEqual(self.state.data["entries"][BTC]["purpose"], "micro")

    def test_missing_buy_not_replayed_when_risk_no_longer_fits(self):
        runner = Harness(self.state)
        runner.submit_error = True
        runner.submit(bot.contract(BTC), "buy", 0.01, quote(), NOW, "micro")
        runner.submit_error = False
        runner.account["equity"] = "10"
        self.assertFalse(runner.reconcile(NOW))
        self.assertEqual(len(runner.posts), 1)
        self.assertIn("pending", self.state.data)

    def test_old_ambiguous_buy_requires_operator_not_duplicate(self):
        runner = Harness(self.state)
        runner.submit_error = True
        runner.submit(bot.contract(BTC), "buy", 0.01, quote(), NOW, "micro")
        runner.submit_error = False
        runner.clock = lambda: NOW + timedelta(seconds=121)
        runner.market.quotes[BTC] = quote(now=runner.clock())
        self.assertFalse(runner.reconcile(runner.clock()))
        self.assertEqual(len(runner.posts), 1)

    def test_drawdown_cancels_pending_buy_before_adding(self):
        runner = Harness(self.state)
        runner.submit(bot.contract(BTC), "buy", 0.01, quote(), NOW, "micro")
        runner.orders[0].update(status="accepted", filled_qty="0")
        self.state.data["peak"] = 103000
        runner.cycle()
        self.assertEqual(runner.orders[0]["status"], "cancelled")
        self.assertEqual(len(runner.posts), 1)

    def test_us_no_late_new_position(self):
        runner = Harness(self.state)
        runner.clock = lambda: bot.instant("2026-12-28T20:36:00Z")
        self.assertFalse(runner.submit(bot.contract(US), "buy", 1,
                                      quote(now=runner.clock()), NOW, "us_grid"))
        self.assertEqual(runner.posts, [])

    def test_drawdown_hard_stop_closes_and_latches(self):
        runner = Harness(self.state)
        self.state.data["peak"] = 103000
        runner.positions = [self.position()]
        runner.cycle()
        self.assertTrue(self.state.data["paused"])
        self.assertEqual(runner.posts[0]["side"], "sell")
        self.assertEqual(runner.posts[0]["position_effect"], "close")
        runner.reconcile(NOW)
        runner.positions = []
        runner.account["equity"] = "104000"
        runner.cycle()
        self.assertTrue(self.state.data["paused"])
        self.assertEqual(len(runner.posts), 1)

    def test_fills_outage_does_not_block_hard_stop(self):
        runner = Harness(self.state)
        self.state.data["peak"] = 103000
        runner.positions = [self.position()]
        runner.fills_error = True
        runner.cycle()
        self.assertTrue(json.loads(self.path.read_text())["paused"])
        self.assertEqual(runner.posts[0]["side"], "sell")

    def test_soft_stop_halves_marked_exposure_not_cost(self):
        runner = Harness(self.state)
        self.state.data["peak"] = 101100
        runner.positions = [self.position(qty="10", mark="95", cost="100")]
        runner.market.quotes[BTC] = quote(bid=95, ask=96)
        runner.cycle()
        self.assertEqual(self.state.data["half_target"], 475)
        self.assertEqual(float(runner.posts[0]["qty"]), 5)

    def test_take_profit_and_stop_loss(self):
        for bid, expected in ((119, True), (87, True), (100, False)):
            with self.subTest(bid=bid):
                runner = Harness(self.state)
                self.state.data.pop("pending", None)
                self.state.data["entries"] = {}
                runner.positions = [self.position(mark=str(bid))]
                runner.market.quotes[BTC] = quote(bid=bid, ask=bid + 1)
                runner.cycle()
                self.assertEqual(bool(runner.posts), expected)
                if expected:
                    self.assertEqual(runner.posts[0]["side"], "sell")

    def test_us_discovery_one_contract_then_timed_close(self):
        runner = Harness(self.state, bot.Config(references={"SPY": 600, US: {"bid": 1.99, "ask": 2.01,
                                                                            "timestamp": NOW.isoformat()}}))
        runner.instruments = [{"symbol": US, "asset_class": "option", "status": "active", "tradable": True,
                               "price_increment": "0.01", "strike": "600"}]
        runner.cycle()
        self.assertEqual(runner.posts[0]["symbol"], US)
        self.assertEqual(runner.posts[0]["qty"], "1")
        runner.reconcile(NOW)
        runner.positions = [self.position(US, "1", "2", "2")]
        self.state.data["entries"][US]["time"] -= 301
        runner.cycle()
        self.assertEqual(runner.posts[-1]["side"], "sell")
        self.assertEqual(runner.posts[-1]["symbol"], US)

    def test_missing_us_contract_does_not_order(self):
        runner = Harness(self.state)
        runner.cycle()
        self.assertEqual(runner.posts, [])
        self.assertIn("us_grid_pending", self.log.getvalue())

    def test_no_orders_outside_race(self):
        runner = Harness(self.state)
        runner.clock = lambda: bot.instant("2026-12-27T18:00:00Z")
        self.assertFalse(runner.submit(bot.contract(BTC), "buy", 0.01, quote(), NOW, "micro"))
        runner.clock = lambda: bot.instant("2027-01-05T00:00:00Z")
        runner.positions = [self.position()]
        runner.cycle()
        self.assertEqual(runner.posts, [])

    def test_fill_window_class_filter_dedup_restart(self):
        runner = Harness(self.state)
        for i, (symbol, asset, when) in enumerate(((BTC, "option", NOW), (US, "option", NOW),
                                                  ("BTC-USD", "crypto", NOW),
                                                  (BTC, "option", bot.instant("2026-12-27T18:00:00Z"))), 1):
            runner.fill_rows.append({"id": str(i), "seq": i, "symbol": symbol, "asset_class": asset,
                                     "filled_at": when.isoformat()})
        self.assertEqual(runner.fills(), (2, 1, 1))
        self.assertEqual(runner.fills(), (2, 1, 1))
        self.assertEqual(self.state.data["fill_cursor"], 4)

    def test_micro_floor_cooldown(self):
        runner = Harness(self.state)
        runner.market.contracts = [BTC]
        self.state.data["history"][BTC] = [[NOW.timestamp() - (12 - i) * 60, 100, 50000, 60] for i in range(12)]
        runner.cycle()
        self.assertEqual(runner.posts[0]["qty"], "0.01")
        self.assertEqual(self.state.data["pending"]["purpose"], "micro")
        runner.reconcile(NOW)
        runner.cycle()
        self.assertEqual(len(runner.posts), 1)

    def test_history_gap_rewarms(self):
        runner = Harness(self.state)
        runner.market.contracts = [BTC]
        self.state.data["history"][BTC] = [[NOW.timestamp() - 86400 + i * 60, 100, 50000, 60] for i in range(12)]
        runner.cycle()
        self.assertEqual(len(self.state.data["history"][BTC]), 1)
        self.assertEqual(runner.posts, [])

    def test_participation_stops_at_twelve_real_option_fills(self):
        runner = Harness(self.state)
        runner.market.contracts = [BTC]
        self.state.data["history"][BTC] = [[NOW.timestamp() - (12 - i) * 60, 100, 50000, 60] for i in range(12)]
        runner.fill_rows = [{"id": str(i), "seq": i, "symbol": BTC, "asset_class": "option",
                             "filled_at": NOW.isoformat()} for i in range(1, 13)]
        runner.cycle()
        self.assertEqual(runner.posts, [])

    def test_us_budget_reservation_blocks_excess_deribit_risk(self):
        runner = Harness(self.state)
        runner.market.contracts = [ETH]
        for strike in (49000, 50000, 51000, 52000):
            symbol = f"BTC_USDC-29JAN27-{strike}-C"
            runner.positions.append(self.position(symbol, qty="25"))
            runner.market.quotes[symbol] = quote()
        self.state.data["history"][ETH] = [[NOW.timestamp() - (12 - i) * 60, 100, 1600, 60] for i in range(12)]
        runner.cycle()
        self.assertEqual(runner.posts, [])

    def test_pagination_and_nonadvancing_cursor(self):
        runner = Harness(self.state)
        docs = [{"items": [{"seq": 1}], "has_more": True, "next_cursor": 1},
                {"items": [{"seq": 2}], "has_more": False}]
        with patch.object(runner, "api", side_effect=docs) as api:
            self.assertEqual(len(list(runner.pages("/v1/fills"))), 2)
            self.assertIn("after=1", api.call_args_list[1].args[0])
        with patch.object(runner, "api", return_value={"items": [], "has_more": True, "next_cursor": 1}):
            with self.assertRaises(ValueError):
                list(runner.pages("/v1/fills"))


class SandboxTests(unittest.TestCase):
    def test_exact_offline_copy_with_defaults_and_overrides(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "out"
            env = {**os.environ, "MAKEFUN_OUTPUT_DIR": str(out)}
            env.pop("MAKEFUN_BOT_DIR", None)
            subprocess.run(["python3", str(root / "main.py")], cwd=root, env=env, check=True, capture_output=True)
            self.assertEqual((root / "PREDICTED.json").read_bytes(), (out / "PREDICTED.json").read_bytes())
            source = Path(directory) / "input"
            source.mkdir()
            (source / "PREDICTED.json").write_bytes(b'{"copy":"byte exact"}\n')
            env["MAKEFUN_BOT_DIR"] = str(source)
            subprocess.run(["python3", str(root / "main.py")], env=env, check=True, capture_output=True)
            self.assertEqual((source / "PREDICTED.json").read_bytes(), (out / "PREDICTED.json").read_bytes())


if __name__ == "__main__":
    unittest.main()
