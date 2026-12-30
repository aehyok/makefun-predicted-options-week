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
BTC_PUT = "BTC_USDC-29JAN27-50000-P"


def quote(now=NOW, bid: float = 99, ask: float = 101, index: float = 50000,
          iv: float = 60, delta: float = 0.5):
    return bot.Quote(bid, ask, now.timestamp(), index, iv, delta)


def trend_history(direction=1, count=32, interval: float = 60, rate=0.002):
    return [[NOW.timestamp() - (count - 1 - i) * interval, 100,
             50000 * (1 + direction * rate) ** i, 60] for i in range(count)]


def trend_closes(direction=1, count=320):
    return [50000 * (1 + direction * 0.001) ** i for i in range(count)]


class FakeMarket:
    def __init__(self):
        self.quotes = {BTC: quote(), ETH: quote(index=1600, delta=-0.5),
                       US: quote(bid=1.99, ask=2.01, index=600)}
        self.contracts = []
        self.closes = {}

    def ticker(self, symbol, now):
        return self.quotes[symbol]

    def candles(self, underlying, now):
        if underlying not in self.closes:
            raise bot.TransportError()  # Missing history unless a test supplies it.
        return self.closes[underlying]

    def dvol(self, underlying, now):
        return 0.3  # Deterministic annualized fraction, not a live quote.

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
        history = trend_history()
        self.assertEqual(bot.signal(history, quote(), bot.contract(BTC), NOW), 1)
        self.assertEqual(bot.signal(history, quote(iv=80), bot.contract(BTC), NOW), 0)
        self.assertEqual(bot.signal(history[:3], quote(), bot.contract(BTC), NOW), 0)
        stale = [[t - 86400, m, p, v] for t, m, p, v in history[:-1]] + [history[-1]]
        self.assertEqual(bot.signal(stale, quote(), bot.contract(BTC), NOW), 0)
        down = trend_history(direction=-1)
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


class CandleTests(unittest.TestCase):
    def setUp(self):
        self.market = bot.Market(bot.Config(deribit="https://deribit.invalid/api/v2/public"))
        network = patch.object(bot, "build_opener", side_effect=AssertionError("offline tests only"))
        network.start()
        self.addCleanup(network.stop)

    def test_public_url_and_finite_positive_float_closes(self):
        doc = {"result": {"status": "ok", "close": ["50000", 50001, 0, -1, None,
                                                     "bad", "nan", math.inf, -math.inf]}}
        with patch.object(bot, "request", return_value=doc) as request:
            closes = self.market.candles("BTC", NOW)
        self.assertEqual(closes, [50000.0, 50001.0])
        self.assertTrue(all(isinstance(value, float) and math.isfinite(value) for value in closes))
        url = urlsplit(request.call_args.args[0])
        self.assertEqual((url.scheme, url.netloc, url.path),
                         ("https", "deribit.invalid", "/api/v2/public/get_tradingview_chart_data"))
        self.assertEqual(parse_qs(url.query), {
            "instrument_name": ["BTC_USDC-PERPETUAL"], "resolution": ["5"],
            "start_timestamp": [str(int((NOW.timestamp() - 600 * 300) * 1000))],
            "end_timestamp": [str(int(NOW.timestamp() * 1000))]})
        request.assert_called_once_with(request.call_args.args[0])
        self.assertEqual(self.market.candle_cache["BTC"], (NOW.timestamp(), closes))

    def test_cache_is_per_underlying_and_expires_at_240_seconds(self):
        docs = [{"result": {"status": "ok", "close": values}}
                for values in ([50000], [1600], [50001])]
        with patch.object(bot, "request", side_effect=docs) as request:
            btc = self.market.candles("BTC", NOW)
            self.assertIs(self.market.candles("BTC", NOW + timedelta(seconds=239.999)), btc)
            self.assertEqual(request.call_count, 1)
            self.assertEqual(self.market.candles("ETH", NOW + timedelta(seconds=120)), [1600.0])
            self.assertEqual(request.call_count, 2)
            self.assertEqual(self.market.candles("BTC", NOW + timedelta(seconds=240)), [50001.0])
            self.assertEqual(request.call_count, 3)
            self.assertEqual(self.market.candles("ETH", NOW + timedelta(seconds=359)), [1600.0])
            self.assertEqual(request.call_count, 3)
        self.assertEqual(parse_qs(urlsplit(request.call_args_list[1].args[0]).query)["instrument_name"],
                         ["ETH_USDC-PERPETUAL"])
        refreshed = parse_qs(urlsplit(request.call_args_list[2].args[0]).query)
        self.assertEqual(refreshed["end_timestamp"], [str(int((NOW.timestamp() + 240) * 1000))])

    def test_malformed_and_empty_responses_raise_transport_error(self):
        for doc in ({}, {"result": None}, {"result": []}, {"result": "ok"},
                    {"result": {"close": [1]}}, {"result": {"status": "no_data", "close": [1]}},
                    {"result": {"status": "ok"}},
                    *({"result": {"status": "ok", "close": values}} for values in
                      ([], None, "50000", {}, [0, -1, "nan", "inf", None, "bad"]))):
            with self.subTest(doc=doc), patch.object(bot, "request", return_value=doc):
                with self.assertRaises(bot.TransportError):
                    self.market.candles("BTC", NOW)
                self.assertNotIn("BTC", self.market.candle_cache)

    def test_transport_failure_does_not_cache_or_serve_expired_data(self):
        with patch.object(bot, "request", return_value={"result": {"status": "ok", "close": [50000]}}):
            self.market.candles("BTC", NOW)
        with patch.object(bot, "request", side_effect=bot.TransportError(503)) as request:
            for seconds in (240, 241):
                with self.assertRaises(bot.TransportError) as error:
                    self.market.candles("BTC", NOW + timedelta(seconds=seconds))
                self.assertEqual(error.exception.status, 503)
            self.assertEqual(request.call_count, 2)
        self.assertEqual(self.market.candle_cache["BTC"][0], NOW.timestamp())


class BreakoutSignalTests(unittest.TestCase):
    def test_call_and_put_breakouts_and_opposite_kind_rejection(self):
        for direction, symbol, opposite in ((1, BTC, BTC_PUT), (-1, BTC_PUT, BTC)):
            with self.subTest(direction=direction):
                closes = trend_closes(direction)
                q = quote(delta=direction * 0.5)
                original = closes[:]
                self.assertEqual(bot.breakout_signal(closes, q, bot.contract(symbol), NOW), 1)
                self.assertEqual(bot.breakout_signal(closes, q, bot.contract(opposite), NOW), 0)
                self.assertEqual(closes, original)

    def test_flat_and_counter_trend_breakouts_are_rejected(self):
        for direction, symbol in ((1, BTC), (-1, BTC_PUT)):
            with self.subTest(direction=direction):
                c = bot.contract(symbol)
                self.assertEqual(bot.breakout_signal([50000.0] * 320, quote(), c, NOW), 0)
                closes = trend_closes(-direction)
                boundary = max(closes[-145:-1]) if direction == 1 else min(closes[-145:-1])
                closes[-1] = boundary * (1 + direction * 0.001)
                trend = bot.ema(closes[-300:], 72) / bot.ema(closes[-300:], 288) - 1
                self.assertLess(direction * trend, 0)
                self.assertEqual(bot.breakout_signal(closes, quote(), c, NOW), 0)

    def test_requires_at_least_289_bars(self):
        for count in (0, 1, 144, 288, 289, 320):
            with self.subTest(count=count):
                self.assertEqual(bot.breakout_signal(trend_closes(count=count), quote(),
                                                     bot.contract(BTC), NOW), int(count >= 289))

    def test_range_uses_only_144_previous_bars_and_breakout_is_strict(self):
        for direction, symbol in ((1, BTC), (-1, BTC_PUT)):
            closes = trend_closes(direction)
            boundary = max(closes[-145:-1]) if direction == 1 else min(closes[-145:-1])
            closes[-1] = boundary
            self.assertEqual(bot.breakout_signal(closes, quote(), bot.contract(symbol), NOW), 0)
            closes = trend_closes(direction)
            # An extreme just outside the 12h window must not enter the range.
            closes[-146] = closes[-1] * (2 if direction == 1 else 0.5)
            with patch.object(bot, "ema", side_effect=[100 * (1 + direction * 0.01), 100]):
                self.assertEqual(bot.breakout_signal(closes, quote(), bot.contract(symbol), NOW), 1)
            closes[-145] = closes[-146]
            with patch.object(bot, "ema", side_effect=[100 * (1 + direction * 0.01), 100]):
                self.assertEqual(bot.breakout_signal(closes, quote(), bot.contract(symbol), NOW), 0)

    def test_ema_periods_last_300_bars_and_trend_threshold(self):
        closes = trend_closes(count=321)
        with patch.object(bot, "ema", wraps=bot.ema) as ema:
            self.assertEqual(bot.breakout_signal(closes, quote(), bot.contract(BTC), NOW), 1)
            self.assertEqual([call.args for call in ema.call_args_list],
                             [(closes[-300:], 72), (closes[-300:], 288)])
        for direction, symbol in ((1, BTC), (-1, BTC_PUT)):
            for trend, expected in ((0, 0), (0.0049, 0), (0.0051, 1), (-0.01, 0)):
                with self.subTest(direction=direction, trend=trend), \
                        patch.object(bot, "ema", side_effect=[100 * (1 + direction * trend), 100]):
                    self.assertEqual(bot.breakout_signal(trend_closes(direction), quote(),
                                                         bot.contract(symbol), NOW), expected)

    def test_spread_delta_iv_index_and_freshness_gates(self):
        closes, c = trend_closes(), bot.contract(BTC)
        for bid, ask, expected in ((98.75, 101.25, 1), (98.749, 101.251, 0), (0, 101, 0)):
            with self.subTest(bid=bid):
                self.assertEqual(bot.breakout_signal(closes, quote(bid=bid, ask=ask), c, NOW), expected)
        self.assertEqual(bot.breakout_signal(closes, quote(bid=97.75, ask=102.25), c, NOW,
                                             maximum=bot.MAX_SPREAD), 1)
        for delta, expected in ((0.249, 0), (0.25, 1), (0.75, 1), (0.751, 0),
                                (-0.25, 1), (-0.75, 1), (-0.751, 0)):
            with self.subTest(delta=delta):
                self.assertEqual(bot.breakout_signal(closes, quote(delta=delta), c, NOW), expected)
        for iv, expected in ((-1, 0), (0, 0), (60, 1), (80, 1)):
            self.assertEqual(bot.breakout_signal(closes, quote(iv=iv), c, NOW), expected)
        for index, expected in ((-1, 0), (0, 0), (50000, 1)):
            self.assertEqual(bot.breakout_signal(closes, quote(index=index), c, NOW), expected)
        for age, expected in ((-6, 0), (-5, 1), (120, 1), (121, 0)):
            self.assertEqual(bot.breakout_signal(closes, quote(now=NOW - timedelta(seconds=age)),
                                                 c, NOW), expected)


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
        self.state.data["history"][BTC] = trend_history(rate=0)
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
        for bid, expected in ((140, True), (86, True), (139, False), (100, False)):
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
        self.state.data["history"][BTC] = trend_history(rate=0)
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
        self.state.data["history"][BTC] = trend_history(rate=0)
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
        self.assertEqual(len(runner.posts), 1)
        self.assertEqual(runner.posts[0]["side"], "sell")
        self.assertNotEqual(runner.posts[0]["symbol"], ETH)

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


class ConvictionSignalTests(unittest.TestCase):
    def test_real_aligned_up_and_down_trends_and_opposite_kind(self):
        for direction, symbol, opposite in ((1, BTC, BTC_PUT), (-1, BTC_PUT, BTC)):
            history = trend_history(direction)
            prices = [t[2] for t in history]
            fast = bot.ema(prices, 4) / bot.ema(prices, 12) - 1
            slow = bot.ema(prices, 12) / bot.ema(prices, 32) - 1
            full = prices[-1] / prices[0] - 1
            self.assertGreater(direction * fast, 0.004)
            self.assertGreater(direction * slow, 0.002)
            self.assertGreater(direction * full, 0.004)
            self.assertEqual(bot.signal(history, quote(), bot.contract(symbol), NOW), 1)
            self.assertEqual(bot.signal(history, quote(), bot.contract(opposite), NOW), 0)

    def test_five_bps_noise_and_each_unconfirmed_horizon_are_rejected(self):
        # Isolate each ratio so a strong fast move cannot hide weak slow/full trend.
        for direction, symbol in ((1, BTC), (-1, BTC_PUT)):
            for fast, slow, full, expected in ((0.0005, 0.003, 0.01, 0),
                                               (0.00399, 0.003, 0.01, 0),
                                               (0.00401, 0.00199, 0.01, 0),
                                               (0.00401, 0.00201, 0.00399, 0),
                                               (0.00401, -0.003, 0.01, 0),
                                               (0.00401, 0.00201, 0.00401, 1)):
                with self.subTest(direction=direction, fast=fast, slow=slow, full=full):
                    history = trend_history(direction)
                    history[-1][2] = history[0][2] * (1 + direction * full)
                    with patch.object(bot, "ema", side_effect=[100 * (1 + direction * fast), 100,
                                                              100 * (1 + direction * slow), 100]):
                        self.assertEqual(bot.signal(history, quote(), bot.contract(symbol), NOW), expected)
        for direction, symbol in ((1, BTC), (-1, BTC_PUT)):
            self.assertEqual(bot.signal(trend_history(direction, rate=0.0001), quote(),
                                        bot.contract(symbol), NOW), 0)

    def test_warmup_requires_twenty_ticks_and_fifteen_minutes(self):
        c = bot.contract(BTC)
        self.assertEqual(bot.signal(trend_history(count=19), quote(), c, NOW), 0)
        self.assertEqual(bot.signal(trend_history(count=20, interval=47), quote(), c, NOW), 0)
        for count in (20, 32, 64):
            with self.subTest(count=count):
                history = trend_history(count=count, interval=900 / (count - 1))
                self.assertEqual(bot.signal(history, quote(), c, NOW), 1)
                with patch.object(bot, "ema", wraps=bot.ema) as ema:
                    bot.signal(history, quote(), c, NOW)
                    self.assertEqual(ema.call_args_list[-1].args[1], min(32, count))

    def test_deribit_spread_boundary_and_freshness(self):
        history, c = trend_history(), bot.contract(BTC)
        for bid, ask, expected in ((98.75, 101.25, 1), (98.749, 101.251, 0),
                                   (97.75, 102.25, 0), (99, 101, 1)):
            with self.subTest(bid=bid):
                self.assertEqual(bot.signal(history, quote(bid=bid, ask=ask), c, NOW), expected)
        for age, expected in ((-6, 0), (-5, 1), (120, 1), (121, 0)):
            self.assertEqual(bot.signal(history, quote(now=NOW - timedelta(seconds=age)), c, NOW), expected)
        stale = [[t - 121, m, p, v] for t, m, p, v in history]
        self.assertEqual(bot.signal(stale, quote(), c, NOW), 0)

    def test_delta_and_iv_boundaries_still_apply(self):
        history, c = trend_history(), bot.contract(BTC)
        for delta, expected in ((0.249, 0), (0.25, 1), (0.75, 1), (0.751, 0), (-0.5, 1)):
            self.assertEqual(bot.signal(history, quote(delta=delta), c, NOW), expected)
        for iv, expected in ((0, 0), (64.8, 1), (64.801, 0)):
            self.assertEqual(bot.signal(history, quote(iv=iv), c, NOW), expected)


class DeribitRiskTests(StateCase):
    def setUp(self):
        super().setUp()
        network = patch.object(bot, "build_opener", side_effect=AssertionError("offline tests only"))
        network.start()
        self.addCleanup(network.stop)

    @staticmethod
    def position(symbol=BTC, qty="1", mark="100", cost="100"):
        return {"asset_class": "option", "symbol": symbol, "qty": qty,
                "mark_price": mark, "avg_cost": cost}

    def runner(self):
        runner = Harness(self.state)
        self.state.data.update(universe=[], universe_at=NOW.timestamp(), us_fill_seen=True)
        self.state.data["last_micro"] = NOW.timestamp()
        return runner

    def test_entry_guard_blocks_same_root_calls_puts_and_different_strikes(self):
        for held_symbol, candidate in ((BTC, BTC_PUT), (BTC_PUT, BTC),
                                        (BTC, "BTC_USDC-29JAN27-51000-C"), (BTC, BTC)):
            with self.subTest(held=held_symbol, candidate=candidate):
                runner = self.runner()
                runner.positions = [self.position(held_symbol)]
                self.assertFalse(runner.submit(bot.contract(candidate), "buy", 0.01, quote(), NOW, "micro"))
                self.assertEqual(runner.posts, [])
        runner = self.runner()
        runner.positions = [self.position()]
        self.assertTrue(runner.submit(bot.contract(ETH), "buy", 0.1, quote(), NOW, "micro"))

    def test_total_two_position_cap_includes_legacy_duplicates_but_not_zero_qty(self):
        runner = self.runner()
        runner.positions = [self.position(), self.position(BTC_PUT)]
        self.assertFalse(runner.submit(bot.contract(ETH), "buy", 0.1, quote(), NOW, "micro"))
        self.assertFalse(bot.deribit_slot_available(bot.contract(ETH),
                                                   [bot.contract(BTC), bot.contract(BTC_PUT)]))
        runner.positions = [self.position(qty="0"), self.position(US, mark="2", cost="2")]
        self.assertTrue(runner.submit(bot.contract(ETH), "buy", 0.1, quote(), NOW, "micro"))

    def test_cycle_never_opens_opposite_side_or_third_position(self):
        runner = self.runner()
        runner.positions = [self.position(), self.position(ETH)]
        runner.market.quotes[BTC_PUT] = quote(delta=-0.5)
        self.state.data.update(universe=[BTC_PUT], last_micro=0)
        self.state.data["history"][BTC_PUT] = trend_history(-1)
        runner.cycle()
        self.assertEqual(runner.posts, [])

    def test_momentum_cycle_sizes_at_seven_tenths_percent_and_selects_only_one_side(self):
        runner = self.runner()
        runner.market.quotes[BTC_PUT] = quote(delta=-0.5)
        runner.market.closes = {"BTC": trend_closes(count=600), "ETH": trend_closes(-1, count=600)}
        self.state.data["universe"] = [BTC, BTC_PUT, ETH]
        self.state.data["history"].update({BTC: trend_history(), BTC_PUT: trend_history(-1),
                                            ETH: trend_history(-1)})
        runner.cycle()
        self.assertEqual(len(runner.posts), 1)
        body = runner.posts[0]
        self.assertEqual(self.state.data["pending"]["purpose"], "momentum")
        self.assertEqual(bot.DERIBIT_ENTRY_FRACTION, 0.007)
        self.assertEqual(float(body["qty"]), bot.floor_step(700 / 101, 0.01))
        self.assertLessEqual(float(body["qty"]) * float(body["limit_price"]), 700)
        runner.reconcile(NOW)
        runner.positions = [self.position(body["symbol"], qty=body["qty"])]
        runner.cycle()
        self.assertEqual(len(runner.posts), 2)
        self.assertEqual(runner.posts[1]["symbol"], ETH)
        self.assertEqual(sum(p["symbol"].startswith("BTC_") for p in runner.posts), 1)

    def test_cycle_uses_candle_breakout_without_live_tick_warmup(self):
        runner = self.runner()
        self.state.data["universe"] = [BTC]
        closes = trend_closes(count=600)
        with patch.object(runner.market, "candles", return_value=closes) as candles, \
                patch.object(bot, "breakout_signal", wraps=bot.breakout_signal) as breakout, \
                patch.object(bot, "signal", side_effect=AssertionError("no tick fallback")):
            runner.cycle()
        candles.assert_called_once_with("BTC", NOW)
        breakout.assert_called_once_with(closes, runner.market.quotes[BTC], bot.contract(BTC), NOW)
        self.assertEqual(len(self.state.data["history"][BTC]), 1)
        self.assertEqual(len(runner.posts), 1)
        self.assertEqual((runner.posts[0]["symbol"], runner.posts[0]["side"]), (BTC, "buy"))
        self.assertEqual(float(runner.posts[0]["qty"]), bot.floor_step(700 / 101, 0.01))
        self.assertEqual(self.state.data["pending"]["purpose"], "momentum")

    def test_cycle_does_not_fall_back_when_candles_reject_breakout(self):
        runner = self.runner()
        self.state.data["universe"] = [BTC]
        self.state.data["history"][BTC] = trend_history()
        with patch.object(runner.market, "candles", return_value=[50000.0] * 320), \
                patch.object(bot, "breakout_signal", wraps=bot.breakout_signal) as breakout, \
                patch.object(bot, "signal", side_effect=AssertionError("no fallback on zero signal")):
            runner.cycle()
        breakout.assert_called_once()
        self.assertEqual(runner.posts, [])

    def test_cycle_falls_back_to_live_ticks_on_candle_transport_error(self):
        runner = self.runner()
        self.state.data["universe"] = [BTC]
        self.state.data["history"][BTC] = trend_history()
        # Isolate fallback routing here; test_vrp_gate covers missing-RV rejection.
        with patch.object(runner.market, "candles", side_effect=bot.TransportError(503)) as candles, \
                patch.object(runner, "deribit_volatility_allowed", return_value=True) as gate, \
                patch.object(bot, "breakout_signal", side_effect=AssertionError("no candles")), \
                patch.object(bot, "signal", wraps=bot.signal) as signal:
            runner.cycle()
        candles.assert_called_once_with("BTC", NOW)
        signal.assert_called_once_with(self.state.data["history"][BTC], runner.market.quotes[BTC],
                                       bot.contract(BTC), NOW)
        gate.assert_called_once_with(bot.contract(BTC), None, NOW)
        self.assertEqual(len(runner.posts), 1)
        self.assertEqual(self.state.data["pending"]["purpose"], "momentum")

    def test_cycle_falls_back_when_candles_have_fewer_than_289_bars(self):
        runner = self.runner()
        self.state.data["universe"] = [BTC]
        self.state.data["history"][BTC] = trend_history()
        closes = trend_closes(count=288)
        # Preserve this routing test independently of the fail-closed RV gate.
        with patch.object(runner.market, "candles", return_value=closes), \
                patch.object(runner, "deribit_volatility_allowed", return_value=True) as gate, \
                patch.object(bot, "breakout_signal", side_effect=AssertionError("insufficient bars")), \
                patch.object(bot, "signal", wraps=bot.signal) as signal:
            runner.cycle()
        signal.assert_called_once()
        gate.assert_called_once_with(bot.contract(BTC), closes, NOW)
        self.assertEqual(len(runner.posts), 1)

    def test_wide_spread_records_history_without_entry_or_warmup_reset(self):
        runner = self.runner()
        self.state.data.update(universe=[BTC], last_micro=0)
        self.state.data["history"][BTC] = trend_history()[:-1]
        original = [tick[:] for tick in self.state.data["history"][BTC]]
        with patch.object(runner.market, "candles", return_value=trend_closes(count=600)) as candles, \
                patch.object(bot, "breakout_signal", wraps=bot.breakout_signal) as breakout, \
                patch.object(bot, "signal", wraps=bot.signal) as signal:
            for minutes in range(7):
                later = NOW + timedelta(minutes=minutes)
                runner.clock = lambda later=later: later
                runner.market.quotes[BTC] = quote(now=later, bid=98.749, ask=101.251)
                runner.cycle()
                history = self.state.data["history"][BTC]
                self.assertEqual(history[:len(original)], original)
                self.assertEqual(len(history), len(original) + minutes + 1)
                self.assertEqual(history[-1], [later.timestamp(), 100, 50000, 60])
                self.assertEqual(json.loads(self.path.read_text())["history"][BTC], history)
                self.assertEqual(runner.posts, [])
            candles.assert_not_called()
            breakout.assert_not_called()
            signal.assert_not_called()
            later = NOW + timedelta(minutes=7)
            runner.clock = lambda: later
            runner.market.quotes[BTC] = quote(now=later)
            runner.cycle()
            breakout.assert_called_once()
        self.assertEqual(len(runner.posts), 1)
        self.assertEqual(runner.posts[0]["side"], "buy")

    def test_deribit_gross_cap_uses_greater_of_mark_and_cost(self):
        runner = self.runner()
        for mark, cost in (("100", "190"), ("190", "100")):
            with self.subTest(mark=mark, cost=cost):
                runner.positions = [self.position(qty="10", mark=mark, cost=cost)]
                self.assertFalse(runner.deribit_entry_allowed(bot.contract(ETH), 1.1, 100, NOW, "momentum"))
                self.assertTrue(runner.deribit_entry_allowed(bot.contract(ETH), 1, 100, NOW, "momentum"))
        runner.positions = [self.position(qty="20")]
        self.assertFalse(runner.deribit_entry_allowed(bot.contract(ETH), 0.1, 100, NOW, "momentum"))

    def test_reserve_overall_cap_cash_and_deribit_fraction_all_bind(self):
        runner = self.runner()
        runner.positions = [self.position(US, qty="50", mark="2", cost="2")]
        self.state.data["us_fill_seen"] = False
        self.assertFalse(runner.deribit_entry_allowed(bot.contract(BTC), 0.01, 100, NOW, "momentum"))
        self.state.data["us_fill_seen"] = True
        self.assertTrue(runner.deribit_entry_allowed(bot.contract(BTC), 7, 100, NOW, "momentum"))
        self.assertFalse(runner.deribit_entry_allowed(bot.contract(BTC), 7.01, 100, NOW, "momentum"))
        runner.positions = [self.position(US, qty="75", mark="2", cost="2")]
        self.assertFalse(runner.deribit_entry_allowed(bot.contract(BTC), 0.01, 100, NOW, "momentum"))
        runner.positions = []
        runner.account.update(cash="100", buying_power="100")
        self.assertTrue(runner.deribit_entry_allowed(bot.contract(BTC), 0.98, 100, NOW, "momentum"))
        self.assertFalse(runner.deribit_entry_allowed(bot.contract(BTC), 0.99, 100, NOW, "momentum"))

    def test_entry_and_close_cooldowns_persist_and_expire_at_sixty_minutes(self):
        runner = self.runner()
        self.assertTrue(runner.submit(bot.contract(BTC), "buy", 0.01, quote(), NOW, "micro"))
        self.assertEqual(json.loads(self.path.read_text())["cooldowns"]["BTC"], NOW.timestamp())
        runner.reconcile(NOW)
        for seconds, expected in ((3599, False), (3600, True)):
            later = NOW + timedelta(seconds=seconds)
            runner.clock = lambda later=later: later
            self.assertEqual(runner.deribit_entry_allowed(bot.contract(BTC_PUT), 0.01, 101,
                                                          later, "micro"), expected)
        # A close must never be blocked by the entry cooldown and restarts its timer.
        runner.clock = lambda: NOW + timedelta(seconds=300)
        self.assertTrue(runner.submit(bot.contract(BTC), "sell", 0.01, None, runner.clock(), "risk_close"))
        runner.reconcile(runner.clock())
        self.state.close()
        reloaded = bot.State(self.path)
        self.addCleanup(reloaded.close)
        restarted = Harness(reloaded)
        last = NOW + timedelta(seconds=300)
        self.assertEqual(reloaded.data["cooldowns"]["BTC"], last.timestamp())
        self.assertFalse(restarted.deribit_cooldown_ready(bot.contract(BTC_PUT), last + timedelta(seconds=3599)))
        self.assertTrue(restarted.deribit_cooldown_ready(bot.contract(BTC_PUT), last + timedelta(seconds=3600)))
        self.assertTrue(restarted.deribit_cooldown_ready(bot.contract(ETH), last))

    def test_cooldown_blocks_cycle_and_survives_refused_or_ambiguous_entry(self):
        runner = self.runner()
        runner.submit_error = bot.TransportError(422)
        runner.submit(bot.contract(BTC), "buy", 0.01, quote(), NOW, "micro")
        self.assertNotIn("pending", self.state.data)
        runner.submit_error = False
        self.state.data.update(universe=[BTC_PUT], last_micro=0)
        self.state.data["history"][BTC_PUT] = trend_history(-1)
        runner.market.quotes[BTC_PUT] = quote(delta=-0.5)
        runner.cycle()
        self.assertEqual(len(runner.posts), 1)

    def test_missing_legacy_cooldowns_migrate_without_resetting_other_state(self):
        self.state.data.pop("cooldowns")
        self.state.data["entries"][BTC] = {"purpose": "momentum", "time": NOW.timestamp() - 100}
        self.state.data["seq"] = 123
        self.state.save()
        self.state.close()
        reloaded = bot.State(self.path)
        self.addCleanup(reloaded.close)
        self.assertEqual(reloaded.data["cooldowns"], {})
        self.assertEqual(reloaded.data["seq"], 123)
        self.assertEqual(reloaded.data["entries"][BTC]["purpose"], "momentum")

    def test_replay_revalidates_conflict_spread_premium_and_later_cooldown(self):
        runner = self.runner()
        self.state.data["history"][ETH] = trend_history(-1)
        runner.submit_error = True
        runner.submit(bot.contract(ETH), "buy", 0.1, quote(), NOW, "micro")
        runner.submit_error = False
        body = runner.posts[0].copy()
        for reason in ("root", "total", "gross", "spread", "cooldown", "delta", "iv", "index", "iv_jump"):
            with self.subTest(reason=reason):
                runner.positions = []
                self.state.data["cooldowns"]["ETH"] = NOW.timestamp()
                runner.market.quotes[ETH] = quote(index=1600, delta=-0.5)
                if reason == "root":
                    runner.positions = [self.position("ETH_USDC-29JAN27-1600-C")]
                elif reason == "total":
                    runner.positions = [self.position(), self.position(BTC_PUT)]
                elif reason == "gross":
                    runner.positions = [self.position(qty="20")]
                elif reason == "spread":
                    runner.market.quotes[ETH] = quote(bid=97, ask=103)
                elif reason == "cooldown":
                    self.state.data["cooldowns"]["ETH"] += 1
                elif reason == "delta":
                    runner.market.quotes[ETH] = quote(delta=0.8)
                elif reason == "iv":
                    runner.market.quotes[ETH] = quote(iv=0)
                elif reason == "index":
                    runner.market.quotes[ETH] = quote(index=0)
                else:
                    runner.market.quotes[ETH] = quote(iv=65)
                self.assertFalse(runner.reconcile(NOW))
                self.assertEqual(len(runner.posts), 1)
                self.assertEqual(self.state.data["pending"]["body"], body)
        runner.positions = []
        runner.market.quotes[ETH] = quote(index=1600, delta=-0.5)
        self.state.data["cooldowns"]["ETH"] = NOW.timestamp()
        self.assertFalse(runner.reconcile(NOW))
        self.assertEqual(runner.posts, [body, body])
        self.assertTrue(runner.reconcile(NOW))

    def test_spread_guard_at_submit_applies_to_momentum_and_micro(self):
        runner = self.runner()
        for purpose in ("momentum", "micro"):
            self.assertFalse(runner.submit(bot.contract(BTC), "buy", 0.01,
                                          quote(bid=98.749, ask=101.251), NOW, purpose))
        self.assertEqual(runner.posts, [])

    def test_take_profit_stop_loss_and_twenty_four_hour_boundaries(self):
        for bid, age, expected in ((139.99, 10, False), (140, 10, True),
                                    (86.01, 10, False), (86, 10, True),
                                    (100, 86399, False), (100, 86400, True)):
            with self.subTest(bid=bid, age=age):
                self.state.data.pop("pending", None)
                runner = self.runner()
                runner.positions = [self.position(mark=str(bid))]
                runner.market.quotes[BTC] = quote(bid=bid, ask=bid + 1)
                self.state.data["entries"] = {BTC: {"purpose": "momentum", "time": NOW.timestamp() - age}}
                runner.cycle()
                self.assertEqual(bool(runner.posts), expected)
                if expected:
                    self.assertEqual(len(runner.posts), 1)
                    self.assertEqual(runner.posts[0]["side"], "sell")

    def test_trailing_arms_at_twenty_percent_and_exits_at_seven_point_pullback(self):
        for peak, bid, expected in ((0.08, 105, False), (0.1999, 112.99, False),
                                    (0.20, 113.01, False), (0.20, 113, True),
                                    (0.30, 123.01, False), (0.30, 123, True)):
            with self.subTest(peak=peak, bid=bid):
                self.state.data.pop("pending", None)
                runner = self.runner()
                runner.positions = [self.position(mark=str(bid))]
                runner.market.quotes[BTC] = quote(bid=bid, ask=bid + 1)
                self.state.data["entries"] = {
                    BTC: {"purpose": "momentum", "time": NOW.timestamp(), "peak_pnl": peak}}
                runner.cycle()
                self.assertEqual(bool(runner.posts), expected)

    def test_peak_is_updated_for_all_positions_even_while_order_is_pending(self):
        runner = self.runner()
        runner.positions = [self.position(mark="108"), self.position(ETH, mark="110")]
        runner.market.quotes[BTC] = quote(bid=108, ask=109)
        runner.market.quotes[ETH] = quote(bid=110, ask=111, index=1600, delta=-0.5)
        runner.submit(bot.contract(BTC), "sell", 0.01, None, NOW, "risk_close")
        runner.orders[0].update(status="accepted", filled_qty="0")
        runner.cycle()
        saved = json.loads(self.path.read_text())["entries"]
        self.assertAlmostEqual(saved[BTC]["peak_pnl"], 0.08)
        self.assertAlmostEqual(saved[ETH]["peak_pnl"], 0.10)
        self.assertEqual(len(runner.posts), 1)

    def test_peak_survives_restart_and_partial_close_then_trails(self):
        runner = self.runner()
        runner.positions = [self.position()]
        runner.market.quotes[BTC] = quote(bid=120, ask=121)
        self.state.data["entries"][BTC] = {"purpose": "momentum", "time": NOW.timestamp() - 100}
        runner.cycle()
        self.assertEqual(runner.posts, [])
        runner.submit(bot.contract(BTC), "sell", 0.5, None, NOW, "risk_close")
        runner.orders[0].update(status="cancelled", filled_qty="0.2")
        runner.reconcile(NOW)
        self.state.close()
        reloaded = bot.State(self.path)
        self.addCleanup(reloaded.close)
        restarted = Harness(reloaded)
        restarted.positions = [self.position(qty="0.8")]
        restarted.market.quotes[BTC] = quote(bid=113, ask=114)
        restarted.cycle()
        self.assertAlmostEqual(reloaded.data["entries"][BTC]["peak_pnl"], 0.20)
        self.assertEqual(float(restarted.posts[0]["qty"]), 0.8)

    def test_partial_buy_peak_survives_filled_or_cancelled_terminal_readback(self):
        for terminal in ("filled", "cancelled"):
            with self.subTest(terminal=terminal):
                self.state.data.pop("pending", None)
                self.state.data["entries"] = {}
                self.state.data["cooldowns"] = {}
                self.state.data["history"][BTC] = trend_history()
                runner = self.runner()
                self.assertTrue(runner.submit(bot.contract(BTC), "buy", 1, quote(), NOW, "momentum"))
                runner.orders[0].update(status="accepted", filled_qty="0.5")
                runner.positions = [self.position(qty="0.5", mark="120")]
                runner.cycle()
                self.assertAlmostEqual(self.state.data["entries"][BTC]["peak_pnl"], 0.20)
                runner.orders[0].update(status=terminal, filled_qty="0.5")
                runner.clock = lambda: NOW + timedelta(seconds=60)
                runner.market.quotes[BTC] = quote(now=runner.clock(), bid=113, ask=114)
                runner.positions[0]["mark_price"] = "113"
                runner.cycle()
                self.assertAlmostEqual(self.state.data["entries"][BTC]["peak_pnl"], 0.20)
                self.assertEqual(len(runner.posts), 2)
                self.assertEqual((runner.posts[-1]["symbol"], runner.posts[-1]["side"]), (BTC, "sell"))

    def test_momentum_replay_requires_current_conviction_and_warmup(self):
        runner = self.runner()
        runner.market.closes["BTC"] = trend_closes(count=600)
        self.state.data["history"][BTC] = trend_history()
        runner.submit_error = True
        runner.submit(bot.contract(BTC), "buy", 1, quote(), NOW, "momentum")
        runner.submit_error = False
        for history in (trend_history(count=19), trend_history(rate=0.0001),
                         trend_history(-1), []):
            self.state.data["history"][BTC] = history
            self.assertFalse(runner.reconcile(NOW))
            self.assertEqual(len(runner.posts), 1)
        self.state.data["history"][BTC] = trend_history()
        self.assertFalse(runner.reconcile(NOW))
        self.assertEqual(runner.posts[0], runner.posts[1])

    def test_invalid_cost_does_not_update_peak_or_trigger_false_trailing_exit(self):
        runner = self.runner()
        runner.positions = [self.position(cost="0")]
        self.state.data["entries"][BTC] = {"purpose": "momentum", "time": NOW.timestamp(), "peak_pnl": 0.20}
        runner.cycle()
        self.assertEqual(self.state.data["entries"][BTC]["peak_pnl"], 0.20)
        self.assertEqual(runner.posts, [])

    def test_risk_exit_accepts_ten_percent_spread_and_falls_back_on_feed_failure(self):
        for unavailable in (False, True):
            with self.subTest(unavailable=unavailable):
                self.state.data.pop("pending", None)
                self.state.data["entries"] = {}
                runner = self.runner()
                runner.positions = [self.position(mark="100")]
                runner.market.quotes[BTC] = quote(bid=86, ask=86 * 2.1 / 1.9)
                if unavailable:
                    runner.positions[0]["mark_price"] = "86"
                with patch.object(runner.market, "ticker", side_effect=bot.TransportError()) if unavailable else \
                        patch.object(runner.market, "ticker", wraps=runner.market.ticker):
                    runner.cycle()
                self.assertEqual((runner.posts[0]["side"], runner.posts[0]["type"]), ("sell", "market"))

    def test_contradictory_legacy_positions_close_worst_excess_before_other_deribit(self):
        runner = self.runner()
        runner.positions = [self.position(mark="105"), self.position(ETH, mark="80"),
                            self.position(BTC_PUT, mark="95")]
        runner.market.quotes.update({BTC: quote(bid=105, ask=106), ETH: quote(bid=80, ask=81),
                                     BTC_PUT: quote(bid=95, ask=96)})
        runner.cycle()
        self.assertEqual(len(runner.posts), 1)
        self.assertEqual((runner.posts[0]["symbol"], runner.posts[0]["side"]), (BTC_PUT, "sell"))
        self.assertEqual(self.state.data["pending"]["purpose"], "risk_close")
        # Repeated polling cannot close a second leg until exact readback resolves the first.
        runner.orders[0].update(status="accepted", filled_qty="0")
        runner.cycle()
        self.assertEqual(len(runner.posts), 1)

    def test_legacy_cleanup_unwinds_one_per_cycle_until_one_per_root(self):
        runner = self.runner()
        symbols = [BTC, BTC_PUT, "BTC_USDC-29JAN27-51000-C", ETH]
        runner.positions = [self.position(s) for s in symbols]
        for symbol, bid in zip(symbols, (103, 97, 98, 100)):
            runner.market.quotes[symbol] = quote(bid=bid, ask=bid + 1)
        for expected in (BTC_PUT, symbols[2]):
            before = len(runner.posts)
            runner.cycle()
            self.assertEqual(len(runner.posts), before + 1)
            self.assertEqual(runner.posts[-1]["symbol"], expected)
            runner.reconcile(NOW)
            runner.positions = [p for p in runner.positions if p["symbol"] != expected]
        runner.cycle()
        self.assertEqual(len(runner.posts), 2)
        self.assertEqual({p["symbol"] for p in runner.positions}, {BTC, ETH})

    def test_excess_deribit_premium_reduces_to_two_percent_without_touching_us(self):
        runner = self.runner()
        runner.positions = [self.position(US, mark="2", cost="2"), self.position(qty="25")]
        runner.market.quotes[BTC] = quote(bid=100, ask=101)
        runner.cycle()
        self.assertEqual(len(runner.posts), 1)
        self.assertEqual((runner.posts[0]["symbol"], runner.posts[0]["side"]), (BTC, "sell"))
        self.assertEqual(float(runner.posts[0]["qty"]), 5)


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
