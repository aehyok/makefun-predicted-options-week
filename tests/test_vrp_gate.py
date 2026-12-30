"""Round 5 volatility-risk-premium gate: deterministic, offline fixtures only."""
from datetime import timedelta
import io
import json
import math
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from tests.test_options_bot import (
    BTC, ETH, NOW, US, Harness, StateCase, bot, quote, trend_closes, trend_history,
)


def dvol_row(start, close: object = 60):
    return [start.timestamp() * 1000, 60, 65, 55, close]


def dvol_document(*rows):
    return {"result": {"data": list(rows)}}


class RealizedVolatilityTests(unittest.TestCase):
    def test_latest_577_closes_use_576_log_returns_and_rms_not_standard_deviation(self):
        closes = trend_closes(count=600)
        expected = math.sqrt(sum(math.log(b / a) ** 2
                                 for a, b in zip(closes[-577:], closes[-576:])) / 576)
        expected *= math.sqrt(365 * 288)
        realized = bot.realized_volatility(closes)
        self.assertIsNotNone(realized)
        assert realized is not None
        self.assertAlmostEqual(realized, expected, places=12)
        # Constant nonzero returns have zero demeaned variance, but positive RMS.
        self.assertAlmostEqual(realized,
                               math.log(1.001) * math.sqrt(365 * 288), places=12)
        self.assertEqual(bot.realized_volatility([math.nan] * 23 + closes[-577:]),
                         bot.realized_volatility(closes))
        self.assertEqual(bot.realized_volatility(closes[-577:]),
                         bot.realized_volatility(closes))
        self.assertEqual(bot.realized_volatility([50000] * 577), 0)

    def test_mixed_up_and_down_returns_match_independent_formula(self):
        closes = [50000 * math.exp((i % 7 - 3) * 0.002) for i in range(577)]
        squared = [math.log(closes[i] / closes[i - 1]) ** 2 for i in range(1, 577)]
        realized = bot.realized_volatility(closes)
        self.assertIsNotNone(realized)
        assert realized is not None
        self.assertAlmostEqual(realized,
                               math.sqrt(sum(squared) / 576) * math.sqrt(365 * 288), places=12)

    def test_missing_insufficient_and_malformed_prices_fail_closed(self):
        samples = [None, {}, "bad", [], [1] * 576]
        samples += [[1] * 576 + [bad] for bad in
                    (0, -1, None, "bad", math.nan, math.inf, -math.inf)]
        for closes in samples:
            with self.subTest(closes=closes):
                self.assertIsNone(bot.realized_volatility(closes))


class DvolTests(unittest.TestCase):
    def setUp(self):
        self.market = bot.Market(bot.Config(deribit="https://deribit.invalid/api/v2/public"))
        network = patch.object(bot, "build_opener", side_effect=AssertionError("offline tests only"))
        network.start()
        self.addCleanup(network.stop)

    def test_public_url_btc_eth_and_latest_completed_unsorted_candle(self):
        response = dvol_document(dvol_row(NOW - timedelta(hours=2), 45),
                                 dvol_row(NOW, 99), dvol_row(NOW - timedelta(hours=1), 70),
                                 dvol_row(NOW - timedelta(hours=3), 55))
        with patch.object(bot, "request", return_value=response) as request:
            for underlying in ("BTC", "ETH"):
                self.assertEqual(self.market.dvol(underlying, NOW), 0.7)
                url = urlsplit(request.call_args.args[0])
                self.assertEqual((url.scheme, url.netloc, url.path),
                                 ("https", "deribit.invalid", "/api/v2/public/get_volatility_index_data"))
                self.assertEqual(parse_qs(url.query), {
                    "currency": [underlying], "resolution": ["3600"],
                    "start_timestamp": [str(int((NOW.timestamp() - 4 * 3600) * 1000))],
                    "end_timestamp": [str(int(NOW.timestamp() * 1000))]})
            self.assertEqual(request.call_count, 2)
            for call in request.call_args_list:
                self.assertEqual(len(call.args), 1)  # Public request: no bearer key/payload.
                self.assertEqual(call.kwargs, {})

    def test_http_is_unauthenticated_get(self):
        response = dvol_document(dvol_row(NOW - timedelta(hours=1)))
        with patch.object(bot, "build_opener") as http:
            http.return_value.open.return_value = io.BytesIO(json.dumps(response).encode())
            self.assertEqual(self.market.dvol("BTC", NOW), 0.6)
            req = http.return_value.open.call_args.args[0]
            self.assertIsNone(req.get_header("Authorization"))
            self.assertEqual(req.get_method(), "GET")
            self.assertIsNone(req.data)
            self.assertIsInstance(http.call_args.args[0], bot.NoRedirects)

    def test_completion_boundary_and_incomplete_close_are_not_lookahead(self):
        completed = dvol_row(NOW - timedelta(hours=1), 50)
        just_incomplete = dvol_row(NOW - timedelta(hours=1) + timedelta(milliseconds=1), 95)
        response = dvol_document(completed, just_incomplete, dvol_row(NOW, None))
        with patch.object(bot, "request", return_value=response):
            self.assertEqual(self.market.dvol("BTC", NOW), 0.5)
        with patch.object(bot, "request", return_value=dvol_document(just_incomplete)), \
                self.assertRaises(bot.TransportError):
            self.market.dvol("ETH", NOW)

    def test_staleness_exactly_two_hours_allowed_but_not_one_ms_more(self):
        response = dvol_document(dvol_row(NOW - timedelta(hours=3)))
        with patch.object(bot, "request", return_value=response) as request:
            self.assertEqual(self.market.dvol("BTC", NOW), 0.6)
            with self.assertRaises(bot.TransportError):
                self.market.dvol("BTC", NOW + timedelta(milliseconds=1))
            request.assert_called_once()  # Cached values must still pass freshness.
        self.market.dvol_cache.clear()
        response = dvol_document(dvol_row(NOW - timedelta(hours=3, milliseconds=1)))
        with patch.object(bot, "request", return_value=response), self.assertRaises(bot.TransportError):
            self.market.dvol("BTC", NOW)

    def test_per_underlying_success_cache_expires_at_240_seconds(self):
        response = dvol_document(dvol_row(NOW - timedelta(hours=1)))
        with patch.object(bot, "request", return_value=response) as request:
            self.market.dvol("BTC", NOW)
            self.market.dvol("BTC", NOW + timedelta(seconds=239.999))
            self.assertEqual(request.call_count, 1)
            self.market.dvol("ETH", NOW)
            self.assertEqual(request.call_count, 2)
            self.market.dvol("BTC", NOW + timedelta(seconds=240))
            self.assertEqual(request.call_count, 3)

    def test_failures_cached_for_60_seconds_without_serving_expired_success(self):
        response = dvol_document(dvol_row(NOW - timedelta(hours=1)))
        with patch.object(bot, "request", return_value=response):
            self.market.dvol("BTC", NOW)
        with patch.object(bot, "request", side_effect=bot.TransportError(503)) as request:
            for seconds in (240, 299.999, 300):
                with self.assertRaises(bot.TransportError) as raised:
                    self.market.dvol("BTC", NOW + timedelta(seconds=seconds))
                self.assertEqual(raised.exception.status, 503)
            self.assertEqual(request.call_count, 2)

    def test_missing_bad_shapes_and_nonfinite_values_rejected(self):
        responses = [None, [], {}, {"result": None}, {"result": []}, dvol_document(),
                     {"result": {"data": {}}}, dvol_document([1]), dvol_document(dvol_row(NOW))]
        for field in range(5):
            for bad in (None, "bad", "nan", math.inf, -math.inf, 0, -1):
                row = dvol_row(NOW - timedelta(hours=1))
                row[field] = bad
                responses.append(dvol_document(row))
        for response in responses:
            with self.subTest(response=response):
                self.market.dvol_cache.clear()
                with patch.object(bot, "request", return_value=response), self.assertRaises(bot.TransportError):
                    self.market.dvol("BTC", NOW)

    def test_invalid_latest_completed_does_not_select_older_valid_close(self):
        response = dvol_document(dvol_row(NOW - timedelta(hours=2)),
                                 dvol_row(NOW - timedelta(hours=1), 0))
        with patch.object(bot, "request", return_value=response), self.assertRaises(bot.TransportError):
            self.market.dvol("BTC", NOW)

    def test_invalid_underlying_never_fetches(self):
        with patch.object(bot, "request") as request, self.assertRaises(bot.TransportError):
            self.market.dvol("USDC", NOW)
        request.assert_not_called()


class VrpGateTests(StateCase):
    def setUp(self):
        super().setUp()
        network = patch.object(bot, "build_opener", side_effect=AssertionError("offline tests only"))
        network.start()
        self.addCleanup(network.stop)

    def runner(self, symbol=BTC, history=True):
        runner = Harness(self.state)
        self.state.data.update(universe=[symbol], universe_at=NOW.timestamp(),
                               last_micro=NOW.timestamp(), us_fill_seen=True)
        if history:
            self.state.data["history"][symbol] = trend_history(-1 if symbol == ETH else 1)
        runner.market.candles = Mock(return_value=trend_closes(-1 if symbol == ETH else 1, count=600))
        runner.market.dvol = Mock(return_value=0.3)
        return runner

    def test_exact_point_85_boundary_is_inclusive_without_extra_tolerance(self):
        runner = self.runner()
        runner.market.dvol.return_value = 1.0
        for realized, expected in ((math.nextafter(0.85, 0), False), (0.85, True),
                                   (math.nextafter(0.85, math.inf), True)):
            with self.subTest(realized=realized), \
                    patch.object(bot, "realized_volatility", return_value=realized):
                self.assertEqual(runner.deribit_volatility_allowed(bot.contract(BTC), [1] * 577, NOW),
                                 expected)

    def test_passing_regime_opens_breakout_without_tick_warmup_and_keeps_size(self):
        runner = self.runner(history=False)
        with patch.object(bot, "signal", side_effect=AssertionError("no fallback")):
            runner.cycle()
        self.assertEqual(len(runner.posts), 1)
        self.assertEqual(self.state.data["pending"]["purpose"], "momentum")
        self.assertEqual(float(runner.posts[0]["qty"]), bot.floor_step(700 / 101, 0.01))
        runner.market.dvol.assert_called_once_with("BTC", NOW)

    def test_eth_put_uses_the_same_passing_gate(self):
        runner = self.runner(ETH)
        runner.cycle()
        self.assertEqual((runner.posts[0]["symbol"], runner.posts[0]["side"]), (ETH, "buy"))
        runner.market.dvol.assert_called_once_with("ETH", NOW)

    def test_rejecting_regime_does_not_fall_through_to_valid_fallback_momentum(self):
        runner = self.runner()
        self.assertEqual(bot.signal(self.state.data["history"][BTC], quote(), bot.contract(BTC), NOW), 1)
        runner.market.dvol.return_value = 0.8
        with patch.object(bot, "signal", side_effect=AssertionError("no fallback after rejected primary")):
            runner.cycle()
        self.assertEqual(runner.posts, [])
        self.assertNotIn("pending", self.state.data)
        runner.market.dvol.assert_called_once_with("BTC", NOW)

    def test_no_directional_signal_never_fetches_dvol(self):
        runner = self.runner()
        runner.market.candles.return_value = [50000] * 600
        runner.cycle()
        self.assertEqual(runner.posts, [])
        runner.market.dvol.assert_not_called()

    def test_candle_loss_and_short_histories_block_fallback_even_when_ticks_qualify(self):
        runner = self.runner()
        for closes in (None, trend_closes(count=288), trend_closes(count=576)):
            with self.subTest(count=None if closes is None else len(closes)):
                runner.market.candles.side_effect = bot.TransportError() if closes is None else None
                runner.market.candles.return_value = closes
                runner.cycle()
                self.assertEqual(runner.posts, [])
        runner.market.dvol.assert_not_called()

    def test_dvol_transport_loss_missing_and_invalid_values_block_entries(self):
        runner = self.runner()
        for bad in (None, 0, -1, "bad", math.nan, math.inf):
            with self.subTest(value=bad):
                runner.market.dvol.return_value = bad
                runner.cycle()
                self.assertEqual(runner.posts, [])
        runner.market.dvol.side_effect = bot.TransportError(503)
        runner.cycle()
        self.assertEqual(runner.posts, [])

    def test_incomplete_and_stale_dvol_responses_block_cycle_entries(self):
        runner = self.runner()
        market = bot.Market(runner.config)
        runner.market.dvol.side_effect = market.dvol
        for response in (dvol_document(dvol_row(NOW)),
                         dvol_document(dvol_row(NOW - timedelta(hours=4)))):
            market.dvol_cache.clear()
            with self.subTest(response=response), patch.object(bot, "request", return_value=response):
                runner.cycle()
                self.assertEqual(runner.posts, [])

    def test_rejected_direction_can_still_use_minimum_size_micro_probe(self):
        runner = self.runner()
        self.state.data["last_micro"] = 0
        runner.market.dvol.return_value = 0.8
        runner.cycle()
        self.assertEqual(self.state.data["pending"]["purpose"], "micro")
        self.assertEqual(float(runner.posts[0]["qty"]), bot.contract(BTC).step)

    def pending_momentum(self):
        runner = self.runner()
        runner.submit_error = True
        self.assertFalse(runner.submit(bot.contract(BTC), "buy", 0.01, quote(), NOW, "momentum"))
        runner.submit_error = False
        return runner

    def test_recovery_rechecks_gate_preserves_journal_and_replays_identical_body(self):
        runner = self.pending_momentum()
        body = self.state.data["pending"]["body"].copy()
        runner.market.dvol.return_value = 0.8
        self.assertFalse(runner.reconcile(NOW))
        self.assertEqual(len(runner.posts), 1)
        self.assertEqual(self.state.data["pending"]["body"], body)
        self.assertEqual(self.state.data["seq"], 1)
        runner.market.dvol.return_value = 0.3
        self.assertFalse(runner.reconcile(NOW))
        self.assertEqual(runner.posts, [body, body])
        self.assertEqual(self.state.data["seq"], 1)
        self.assertTrue(runner.reconcile(NOW))

    def test_recovery_missing_rv_or_dvol_blocks_retransmission(self):
        runner = self.pending_momentum()
        runner.market.candles.side_effect = bot.TransportError()
        self.assertFalse(runner.reconcile(NOW))
        runner.market.dvol.assert_not_called()
        runner.market.candles.side_effect = None
        runner.market.dvol.side_effect = bot.TransportError()
        self.assertFalse(runner.reconcile(NOW))
        self.assertEqual(len(runner.posts), 1)
        self.assertIn("pending", self.state.data)

    def test_recovery_stale_dvol_blocks_retransmission(self):
        runner = self.pending_momentum()
        market = bot.Market(runner.config)
        runner.market.dvol.side_effect = market.dvol
        response = dvol_document(dvol_row(NOW - timedelta(hours=4)))
        with patch.object(bot, "request", return_value=response):
            self.assertFalse(runner.reconcile(NOW))
        self.assertEqual(len(runner.posts), 1)
        self.assertIn("pending", self.state.data)

    def test_recovery_without_directional_conviction_never_fetches_dvol(self):
        runner = self.pending_momentum()
        self.state.data["history"][BTC] = trend_history(rate=0)
        self.assertFalse(runner.reconcile(NOW))
        runner.market.candles.assert_not_called()
        runner.market.dvol.assert_not_called()
        self.assertEqual(len(runner.posts), 1)

    def test_micro_recovery_never_requires_rv_or_dvol(self):
        runner = self.runner()
        runner.submit_error = True
        runner.submit(bot.contract(BTC), "buy", 0.01, quote(), NOW, "micro")
        runner.submit_error = False
        runner.market.candles.side_effect = AssertionError("micro has no RV dependency")
        runner.market.dvol.side_effect = AssertionError("micro has no DVOL dependency")
        self.assertFalse(runner.reconcile(NOW))
        self.assertEqual(len(runner.posts), 2)

    def test_existing_deribit_position_still_exits_without_volatility_data(self):
        runner = self.runner()
        runner.positions = [{"symbol": BTC, "asset_class": "option", "qty": "1",
                             "mark_price": "86", "avg_cost": "100"}]
        runner.market.ticker = Mock(side_effect=bot.TransportError())
        runner.market.candles.side_effect = AssertionError("exit has no RV dependency")
        runner.market.dvol.side_effect = AssertionError("exit has no DVOL dependency")
        runner.cycle()
        self.assertEqual((runner.posts[0]["symbol"], runner.posts[0]["side"], runner.posts[0]["type"]),
                         (BTC, "sell", "market"))
        self.assertEqual(self.state.data["pending"]["purpose"], "risk_close")

    def test_us_quoted_and_anchor_entries_do_not_require_volatility_data(self):
        for quoted in (False, True):
            with self.subTest(quoted=quoted):
                self.state.data.pop("pending", None)
                self.state.data.pop("us_attempts", None)
                self.state.data.pop("us_fill_seen", None)
                refs = {"SPY": 600, US: {"bid": 1.99, "ask": 2.01,
                                         "timestamp": NOW.isoformat()}} if quoted else None
                runner = Harness(self.state, bot.Config(underlyings=("SPY",), references=refs))
                runner.instruments = [{"symbol": US, "asset_class": "option", "status": "active",
                                       "tradable": True, "close_only": False, "price_increment": "0.01"}]
                self.state.data.update(universe=[], universe_at=NOW.timestamp())
                if not quoted:
                    runner.market.us_quote = Mock(return_value=None)
                runner.market.candles = Mock(side_effect=AssertionError("US has no RV dependency"))
                runner.market.dvol = Mock(side_effect=AssertionError("US has no DVOL dependency"))
                runner.cycle()
                self.assertEqual((runner.posts[0]["symbol"], runner.posts[0]["side"], runner.posts[0]["qty"]),
                                 (US, "buy", "1"))
                self.assertEqual(runner.posts[0]["type"], "limit" if quoted else "market")
                self.assertEqual(self.state.data["pending"]["purpose"], "us_grid")
                runner.market.candles.assert_not_called()
                runner.market.dvol.assert_not_called()

    def test_us_timed_exit_does_not_require_volatility_data(self):
        runner = self.runner()
        self.state.data["universe"] = []
        runner.positions = [{"symbol": US, "asset_class": "option", "qty": "1",
                             "mark_price": "2", "avg_cost": "2"}]
        self.state.data["entries"][US] = {"purpose": "us_grid", "time": NOW.timestamp() - 300}
        runner.market.candles.side_effect = AssertionError("US exit has no RV dependency")
        runner.market.dvol.side_effect = AssertionError("US exit has no DVOL dependency")
        runner.cycle()
        self.assertEqual((runner.posts[0]["symbol"], runner.posts[0]["side"], runner.posts[0]["type"]),
                         (US, "sell", "market"))


if __name__ == "__main__":
    unittest.main()
