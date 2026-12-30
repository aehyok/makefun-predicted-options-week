"""Offline US participation fixtures: network and venue writes are always mocked."""
from datetime import timedelta
from email.message import Message
from http.client import IncompleteRead
import io
import json
import math
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

from tests.test_options_bot import BTC, ETH, NOW, US, Harness, StateCase, bot, trend_closes, trend_history


def anchor_html(price="600", uid="SPY"):
    return ('<script>data:{quote:{e:false,p:' + price + ',cp:.79,'
            'u:"Dec 24, 2026, 1:00 PM EST",td:"2026-12-24",ms:"closed",'
            'ts:1798135200000,uid:"' + uid + '"},uid:"OTHER"}</script>')


def instrument(symbol=US, **fields):
    return {"symbol": symbol, "asset_class": "option", "status": "active", "tradable": True,
            "close_only": False, "price_increment": "0.01", **fields}


def reference(age=0, bid=1.99, ask=2.01, index=600):
    return {"bid": bid, "ask": ask, "timestamp": (NOW - timedelta(seconds=age)).isoformat(),
            "underlying_price": index}


class AnchorTests(StateCase):
    def test_parse_embedded_price_not_last_trade_or_outer_uid(self):
        self.assertEqual(bot.parse_anchor(anchor_html("740.23"), "SPY"), 740.23)
        self.assertEqual(bot.parse_anchor(anchor_html("2.5e2", "AAPL"), "AAPL"), 250)
        self.assertEqual(bot.parse_anchor(anchor_html(".5"), "SPY"), 0.5)

    def test_parser_rejects_missing_bad_nonfinite_nonpositive_and_mismatched_fields(self):
        for html in ("", 'quote:{p:600}', 'quote:{uid:"SPY"}', 'quote:{p:600,uid:"QQQ"}',
                     'quote:{p:600,p:601,uid:"SPY"}', 'quote:{p:600,uid:"SPY",broken}',
                     'quote:{u:"p:600,uid:\\"SPY\\""}',
                     *(anchor_html(p) for p in ("0", "-1", "NaN", "Infinity", '"600"', "1e999"))):
            with self.subTest(html=html), self.assertRaises(bot.TransportError):
                bot.parse_anchor(html, "SPY")

    def test_fetch_uses_only_public_underlying_paths_no_authorization(self):
        with patch.object(bot, "build_opener") as http:
            for underlying in ("SPY", "QQQ", "AAPL"):
                http.return_value.open.return_value = io.BytesIO(anchor_html(uid=underlying).encode())
                self.assertEqual(bot.fetch_anchor(underlying), 600)
                req = http.return_value.open.call_args.args[0]
                self.assertEqual(req.full_url, bot.ANCHOR_URLS[underlying])
                self.assertEqual(req.get_method(), "GET")
                self.assertIsNone(req.get_header("Authorization"))
            self.assertIsInstance(http.call_args.args[0], bot.NoRedirects)
            with self.assertRaises(bot.TransportError):
                bot.fetch_anchor("MSFT")
            self.assertEqual(http.return_value.open.call_count, 3)

    def test_network_decode_and_shape_failures_are_sanitized(self):
        errors = (URLError("offline"), TimeoutError(), IncompleteRead(b"{"),
                  HTTPError("https://example.invalid", 403, "Forbidden", Message(), None))
        with patch.object(bot, "build_opener") as http:
            for error in errors:
                http.return_value.open.side_effect = error
                with self.subTest(error=type(error).__name__), self.assertRaises(bot.TransportError):
                    bot.fetch_anchor("SPY")
            http.return_value.open.side_effect = None
            for body in (b"bad", b"\xff", b"x" * 4_000_001):
                http.return_value.open.return_value = io.BytesIO(body)
                with self.assertRaises(bot.TransportError):
                    bot.fetch_anchor("SPY")

    def test_cache_per_underlying_five_minutes_and_failure_cache(self):
        market = bot.Market(bot.Config())
        with patch.object(bot, "fetch_anchor", return_value=600) as fetch, \
                patch.object(bot.time, "monotonic", return_value=100) as clock:
            self.assertEqual(market.anchor("SPY"), 600)
            clock.return_value = 399.9
            self.assertEqual(market.anchor("SPY"), 600)
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(market.anchor("QQQ"), 600)
            clock.return_value = 400
            self.assertEqual(market.anchor("SPY"), 600)
            self.assertEqual(fetch.call_count, 3)
        market = bot.Market(bot.Config())
        with patch.object(bot, "fetch_anchor", side_effect=bot.TransportError(503)) as fetch, \
                patch.object(bot.time, "monotonic", return_value=100) as clock:
            for _ in range(2):
                with self.assertRaises(bot.TransportError):
                    market.anchor("SPY")
            self.assertEqual(fetch.call_count, 1)
            clock.return_value = 400
            with self.assertRaises(bot.TransportError):
                market.anchor("SPY")
            self.assertEqual(fetch.call_count, 2)


class USCase(StateCase):
    def runner(self, config=None, real_market=False):
        config = config or bot.Config(underlyings=("SPY",))
        runner = Harness(self.state, config, bot.Market(config) if real_market else None)
        runner.instruments = [instrument()]
        self.state.data.update(universe=[], universe_at=NOW.timestamp())
        return runner


class ParticipationTests(USCase):
    def test_nearest_strike_nearest_monthly_expiry_and_contract_filters(self):
        runner = self.runner()
        runner.instruments = [instrument("SPY270108C00600000"), instrument("SPY270219C00600000"),
                              instrument("SPY270115C00590000"), instrument("SPY270115C00601000"),
                              instrument("SPY270115C00610000"), instrument("SPY270115C00700000"),
                              instrument("SPY270104C00600000"), instrument("SPY270115P00600000"),
                              instrument("SPY270115C00600000", close_only=True),
                              instrument("SPY270115C00599000", tradable=False),
                              instrument("SPY270115C00602000", status="inactive"),
                              instrument("QQQ270115C00600000"), instrument("SPY"),
                              instrument("SPY279915C00600000")]
        candidates = runner.discover_us(NOW)
        self.assertEqual(candidates[0].contract.symbol, "SPY270115C00601000")
        self.assertTrue(all(c.quote is None for c in candidates))
        runner.cycle()
        self.assertEqual(runner.posts[0]["symbol"], "SPY270115C00601000")

    def test_weekly_used_when_no_monthly_within_three_percent(self):
        runner = self.runner()
        runner.instruments = [instrument("SPY270115C00700000"), instrument("SPY270108C00600000")]
        self.assertEqual(runner.discover_us(NOW)[0].contract.symbol, "SPY270108C00600000")

    def test_three_percent_boundary_is_inclusive(self):
        for symbol in ("SPY270115C00618000", "SPY270115C00582000"):
            self.assertTrue(bot.near_anchor(bot.contract(symbol), 600))
        self.assertFalse(bot.near_anchor(bot.contract("SPY270115C00618010"), 600))

    def test_one_market_contract_exact_wire_and_source_logging(self):
        runner = self.runner()
        runner.cycle()
        self.assertEqual(len(runner.posts), 1)
        body = runner.posts[0]
        for key, value in {"symbol": US, "qty": "1", "type": "market", "asset_class": "option",
                           "time_in_force": "day", "client_order_id": "mf1.abcdef12.1",
                           "position_effect": "open", "side": "buy", "extended_hours": False}.items():
            self.assertEqual(body[key], value)
        self.assertNotIn("limit_price", body)
        self.assertEqual(self.state.data["pending"]["purpose"], "us_grid")
        events = [json.loads(line) for line in self.log.getvalue().splitlines()]
        self.assertTrue(any(e["event"] == "us_grid_attempt" and e["source"] == "anchor_market" for e in events))
        self.assertTrue(any(e["event"] == "us_grid_result" for e in events))
        self.assertEqual(self.state.data["us_attempts"]["symbols"], [US])

    def test_premium_estimate_caps_boundaries_fee_buffer_and_invalid_values(self):
        self.assertTrue(bot.anchor_fits(600, 72000, 7200, 4000))
        for anchor, equity, gross, cash in ((600, 71999, 0, 100000), (600, 100000, 11401, 100000),
                                          (600, 100000, 0, 3600), (0, 100000, 0, 100000),
                                          (math.inf, 100000, 0, 100000), (600, 0, 0, 100000)):
            with self.subTest(values=(anchor, equity, gross, cash)):
                self.assertFalse(bot.anchor_fits(anchor, equity, gross, cash))

    def test_fresh_account_risk_checked_at_send_not_just_discovery(self):
        runner = self.runner()
        for equity, cash in ((71999, 100000), (100000, 3600)):
            runner.account.update(equity=str(equity), cash=str(cash), buying_power=str(cash))
            self.assertFalse(runner.submit(bot.contract(US), "buy", 1, None, NOW, "us_grid", anchor=600))
        runner.account.update(equity="100000", cash="100000", buying_power="100000")
        runner.positions = [{"symbol": BTC, "asset_class": "option", "qty": "120",
                             "mark_price": "90", "avg_cost": "100"}]
        self.assertFalse(runner.submit(bot.contract(US), "buy", 1, None, NOW, "us_grid", anchor=600))
        self.assertEqual(runner.posts, [])

    def test_market_buy_only_one_call_us_grid_and_no_existing_us_fill_or_position(self):
        runner = self.runner()
        for symbol, qty, purpose in ((US, 2, "us_grid"), (US, 0.5, "us_grid"),
                                     (US, 1, "momentum"), ("SPY270115P00600000", 1, "us_grid")):
            self.assertFalse(runner.submit(bot.contract(symbol), "buy", qty, None, NOW, purpose, anchor=600))
        runner.positions = [{"symbol": "AAPL270115C00250000", "asset_class": "option", "qty": "1",
                             "mark_price": "2", "avg_cost": "2"}]
        self.assertFalse(runner.submit(bot.contract(US), "buy", 1, None, NOW, "us_grid", anchor=600))
        runner.positions = []
        runner.fill_rows = [{"id": "one", "seq": 1, "symbol": US, "asset_class": "option",
                             "filled_at": NOW.isoformat()}]
        self.assertFalse(runner.submit(bot.contract(US), "buy", 1, None, NOW, "us_grid", anchor=600))
        self.assertEqual(runner.posts, [])

    def test_entry_window_refresh_and_holiday(self):
        runner = self.runner()
        for stamp in ("2026-12-28T14:34:59Z", "2026-12-28T20:35:00Z", "2027-01-01T15:00:00Z",
                      "2027-01-02T15:00:00Z"):
            runner.clock = lambda stamp=stamp: bot.instant(stamp)
            self.assertFalse(runner.submit(bot.contract(US), "buy", 1, None, NOW, "us_grid", anchor=600))
        runner.clock = iter((NOW, bot.instant("2026-12-28T20:35:00Z"))).__next__
        self.assertFalse(runner.submit(bot.contract(US), "buy", 1, None, NOW, "us_grid", anchor=600))
        self.assertEqual(runner.posts, [])

    def test_anchor_failure_logs_and_retries_later_without_order(self):
        runner = self.runner(real_market=True)
        with patch.object(bot, "fetch_anchor", side_effect=bot.TransportError()) as fetch, \
                patch.object(bot.time, "monotonic", return_value=100) as clock:
            runner.cycle()
            runner.cycle()
            self.assertEqual(fetch.call_count, 1)
            clock.return_value = 400
            runner.cycle()
            self.assertEqual(fetch.call_count, 2)
        self.assertEqual(runner.posts, [])
        self.assertIn("anchor_unavailable", self.log.getvalue())

    def test_refusals_rotate_next_cycle_with_cooldown_and_three_session_attempts(self):
        runner = self.runner()
        runner.instruments = [instrument(f"SPY270115C00{strike}000") for strike in (600, 601, 602, 603)]
        runner.submit_error = bot.TransportError(422)
        runner.cycle()
        self.assertNotIn("pending", self.state.data)
        runner.cycle()
        self.assertEqual(len(runner.posts), 1)
        for seconds in (300, 600, 900):
            runner.clock = lambda seconds=seconds: NOW + timedelta(seconds=seconds)
            runner.cycle()
        self.assertEqual([p["symbol"] for p in runner.posts],
                         ["SPY270115C00600000", "SPY270115C00601000", "SPY270115C00602000"])
        self.assertEqual(len(json.loads(self.path.read_text())["us_attempts"]["symbols"]), 3)
        restarted = Harness(self.state, runner.config)
        self.assertFalse(restarted.us_attempt_ready(runner.clock()))
        self.assertTrue(restarted.us_attempt_ready(NOW + timedelta(days=1)))
        self.assertIn("http_422", self.log.getvalue())

    def test_terminal_venue_rejection_is_reconciled_then_next_candidate_later(self):
        runner = self.runner()
        runner.cycle()
        runner.orders[0].update(status="rejected", filled_qty="0")
        self.assertTrue(runner.reconcile(NOW))
        self.assertNotIn(US, self.state.data["entries"])
        self.assertFalse(runner.us_attempt_ready(NOW))
        self.assertIn('"status": "rejected"', self.log.getvalue())

    def test_pending_market_buy_replays_same_body_without_quote_revalidation(self):
        runner = self.runner()
        runner.submit_error = True
        runner.cycle()
        runner.submit_error = False
        with patch.object(runner.market, "us_quote", side_effect=AssertionError("no option quote")):
            self.assertFalse(runner.reconcile(NOW))
            self.assertEqual(runner.posts[0], runner.posts[1])
            self.assertTrue(runner.reconcile(NOW))
        self.assertEqual(self.state.data["seq"], 1)
        self.assertEqual(self.state.data["entries"][US]["purpose"], "us_grid")
        self.assertEqual(len(self.state.data["us_attempts"]["symbols"]), 1)

    def test_market_replay_rechecks_risk_age_window_and_fills(self):
        runner = self.runner()
        runner.submit_error = True
        runner.cycle()
        runner.submit_error = False
        runner.account["cash"] = "1"
        self.assertFalse(runner.reconcile(NOW))
        runner.account["cash"] = "100000"
        runner.clock = lambda: NOW + timedelta(seconds=121)
        self.assertFalse(runner.reconcile(runner.clock()))
        runner.clock = lambda: bot.instant("2026-12-28T20:36:00Z")
        self.assertFalse(runner.reconcile(runner.clock()))
        runner.clock = lambda: NOW
        runner.fill_rows = [{"id": "one", "seq": 1, "symbol": US, "asset_class": "option",
                             "filled_at": NOW.isoformat()}]
        self.assertFalse(runner.reconcile(NOW))
        self.assertEqual(len(runner.posts), 1)
        self.assertIn("pending", self.state.data)

    def test_replay_definitive_refusal_clears_journal_after_exact_readback(self):
        runner = self.runner()
        runner.submit_error = True
        runner.cycle()
        runner.submit_error = bot.TransportError(422)
        self.assertFalse(runner.reconcile(NOW))
        self.assertEqual(runner.posts[0], runner.posts[1])
        self.assertNotIn("pending", self.state.data)
        self.assertFalse(runner.us_attempt_ready(NOW))

    def test_order_fill_latch_blocks_repeat_if_fills_and_positions_lag(self):
        runner = self.runner()
        runner.instruments.append(instrument("SPY270115C00601000"))
        runner.cycle()
        runner.reconcile(NOW)
        self.assertTrue(json.loads(self.path.read_text())["us_fill_seen"])
        runner.clock = lambda: NOW + timedelta(seconds=300)
        runner.cycle()
        self.assertEqual(len(runner.posts), 1)
        self.assertEqual(runner.fill_rows, [])
        self.assertEqual(runner.positions, [])

    def test_timed_market_sell_needs_neither_us_quote_nor_anchor(self):
        runner = self.runner()
        runner.cycle()
        runner.reconcile(NOW)
        runner.positions = [{"symbol": US, "asset_class": "option", "qty": "1",
                             "mark_price": "2", "avg_cost": "2"}]
        runner.clock = lambda: NOW + timedelta(seconds=300)
        with patch.object(runner.market, "us_quote", side_effect=AssertionError("no quote")), \
                patch.object(runner.market, "anchor", side_effect=AssertionError("no anchor")):
            runner.cycle()
        self.assertEqual((runner.posts[-1]["side"], runner.posts[-1]["type"],
                          runner.posts[-1]["position_effect"]), ("sell", "market", "close"))

    def test_overnight_market_close_at_1540_without_external_prices(self):
        runner = self.runner()
        runner.clock = lambda: bot.instant("2026-12-28T20:40:00Z")
        runner.positions = [{"symbol": US, "asset_class": "option", "qty": "1",
                             "mark_price": "2", "avg_cost": "2"}]
        with patch.object(runner.market, "us_quote", side_effect=AssertionError("no quote")), \
                patch.object(runner.market, "anchor", side_effect=AssertionError("no anchor")):
            runner.cycle()
        self.assertEqual((runner.posts[0]["side"], runner.posts[0]["type"]), ("sell", "market"))

    def test_instrument_lists_cached_and_pagination_bounded_without_per_occ_lookup(self):
        runner = self.runner()
        with patch.object(runner, "api", wraps=runner.api) as api, \
                patch.object(bot.time, "monotonic", return_value=100) as clock:
            runner.discover_us(NOW)
            runner.discover_us(NOW)
            self.assertEqual(api.call_count, 1)
            self.assertIn("underlying=SPY", api.call_args.args[0])
            runner.us_rows("QQQ")
            self.assertEqual(api.call_count, 2)
            runner.discover_us(NOW)
            self.assertEqual(api.call_count, 2)
            clock.return_value = 400
            runner.discover_us(NOW)
            self.assertEqual(api.call_count, 3)
        runner.us_instrument_cache.clear()
        docs = [{"items": [], "has_more": True, "next_cursor": str(i)} for i in range(40)]
        with patch.object(runner, "api", side_effect=docs) as api:
            self.assertEqual(runner.us_rows("SPY"), [])
            self.assertEqual(api.call_count, 40)

    def test_discovery_reaches_post_race_spy_calls_on_page_seven_and_reads_all_pages(self):
        runner = self.runner()
        docs = [{"items": [instrument("SPY261221C00600000" if i < 6 else
                                      "SPY270115C00700000") for _ in range(500)],
                 "has_more": i < 16, "next_cursor": str(i + 1)} for i in range(17)]
        docs[6]["items"][0] = instrument(US)
        with patch.object(runner, "api", side_effect=docs * 2) as api, \
                patch.object(bot.time, "monotonic", return_value=100) as clock:
            candidates = runner.discover_us(NOW)
            self.assertEqual([c.contract.symbol for c in candidates], [US])
            self.assertTrue(bot.near_anchor(candidates[0].contract, candidates[0].anchor))
            self.assertGreater(candidates[0].contract.expiry, runner.config.end.date())
            self.assertEqual(api.call_count, len(docs))
            for i, call in enumerate(api.call_args_list):
                url = urlsplit(call.args[0])
                self.assertEqual(url.path, "/v1/instruments")
                self.assertEqual(parse_qs(url.query), {"asset_class": ["option"],
                                 "underlying": ["SPY"], "limit": ["500"],
                                 **({"cursor": [str(i)]} if i else {})})
            clock.return_value = 399.9
            self.assertEqual(runner.discover_us(NOW), candidates)
            self.assertEqual(api.call_count, len(docs))
            clock.return_value = 400
            self.assertEqual(runner.discover_us(NOW), candidates)
            self.assertEqual(api.call_count, len(docs) * 2)
        self.assertEqual(runner.posts, [])

    def test_explicit_symbol_whitelist_kept(self):
        runner = self.runner(bot.Config(symbols=(US,), underlyings=("QQQ", "SPY", "AAPL")))
        with patch.object(runner.market, "anchor", wraps=runner.market.anchor) as anchor:
            runner.cycle()
            anchor.assert_called_once_with("SPY")
        self.assertEqual(runner.posts[0]["symbol"], US)


class USRegressionTests(USCase):
    def setUp(self):
        super().setUp()
        network = patch.object(bot, "build_opener", side_effect=AssertionError("offline tests only"))
        network.start()
        self.addCleanup(network.stop)

    def test_four_point_five_percent_us_quotes_still_enter_from_feed_and_reference(self):
        doc = reference(bid=1.955, ask=2.045)
        for source in ("feed", "reference"):
            with self.subTest(source=source):
                self.state.data.pop("pending", None)
                self.state.data.pop("us_attempts", None)
                config = bot.Config(underlyings=("SPY",), references={"SPY": 600, US: doc},
                                    price_feed="https://feed.invalid/{symbol}" if source == "feed" else "")
                runner = self.runner(config, real_market=True)
                with patch.object(bot, "request", return_value={US: doc}) as request, \
                        patch.object(bot, "fetch_anchor", side_effect=AssertionError("use US quote")):
                    q = runner.market.us_quote(US, NOW)
                    self.assertIsNotNone(q)
                    assert q is not None
                    self.assertAlmostEqual(q.spread, 0.045)
                    self.assertTrue(q.usable(NOW))
                    self.assertFalse(q.usable(NOW, maximum=0.025))
                    runner.cycle()
                self.assertEqual(len(runner.posts), 1)
                self.assertEqual((runner.posts[0]["symbol"], runner.posts[0]["side"],
                                  runner.posts[0]["type"], runner.posts[0]["qty"]),
                                 (US, "buy", "limit", "1"))
                self.assertEqual(self.state.data["pending"]["source"], source)
                if source == "reference":
                    request.assert_not_called()
        too_wide = reference(bid=1.9549, ask=2.0451)
        self.assertIsNone(bot.Market(bot.Config(references={US: too_wide})).us_quote(US, NOW))

    def test_us_premium_exits_keep_eighteen_percent_profit_and_twelve_percent_loss(self):
        for mark, expected in (("2.3598", False), ("2.3602", True),
                               ("1.7602", False), ("1.7598", True)):
            with self.subTest(mark=mark):
                self.state.data.pop("pending", None)
                runner = self.runner()
                runner.positions = [{"symbol": US, "asset_class": "option", "qty": "1",
                                     "mark_price": mark, "avg_cost": "2"}]
                self.state.data["entries"] = {US: {"purpose": "us_grid", "time": NOW.timestamp()}}
                with patch.object(runner.market, "us_quote", side_effect=AssertionError("no quote")), \
                        patch.object(runner.market, "anchor", side_effect=AssertionError("no anchor")):
                    runner.cycle()
                self.assertEqual(bool(runner.posts), expected)
                if expected:
                    self.assertEqual(len(runner.posts), 1)
                    self.assertEqual((runner.posts[0]["symbol"], runner.posts[0]["side"],
                                      runner.posts[0]["type"], float(runner.posts[0]["qty"]),
                                      runner.posts[0]["position_effect"]),
                                     (US, "sell", "market", 1, "close"))

    def test_us_timed_exit_waits_until_exactly_three_hundred_seconds(self):
        for age, expected in ((299, False), (300, True), (301, True)):
            with self.subTest(age=age):
                self.state.data.pop("pending", None)
                runner = self.runner()
                runner.positions = [{"symbol": US, "asset_class": "option", "qty": "1",
                                     "mark_price": "2", "avg_cost": "2"}]
                self.state.data["entries"] = {
                    US: {"purpose": "us_grid", "time": (NOW - timedelta(seconds=age)).timestamp()}}
                with patch.object(runner.market, "us_quote", side_effect=AssertionError("no quote")), \
                        patch.object(runner.market, "anchor", side_effect=AssertionError("no anchor")):
                    runner.cycle()
                self.assertEqual(bool(runner.posts), expected)
                if expected:
                    self.assertEqual((runner.posts[0]["symbol"], runner.posts[0]["side"],
                                      runner.posts[0]["type"]), (US, "sell", "market"))

    def test_us_overnight_exit_boundary_is_exactly_1540_new_york(self):
        for stamp, expected in (("2026-12-28T20:39:59Z", False),
                                ("2026-12-28T20:40:00Z", True),
                                ("2026-12-28T20:40:01Z", True)):
            with self.subTest(stamp=stamp):
                self.state.data.pop("pending", None)
                self.state.data["entries"] = {}
                runner = self.runner()
                runner.clock = lambda stamp=stamp: bot.instant(stamp)
                runner.positions = [{"symbol": US, "asset_class": "option", "qty": "1",
                                     "mark_price": "2", "avg_cost": "2"}]
                with patch.object(runner.market, "us_quote", side_effect=AssertionError("no quote")), \
                        patch.object(runner.market, "anchor", side_effect=AssertionError("no anchor")):
                    runner.cycle()
                self.assertEqual(bool(runner.posts), expected)
                if expected:
                    self.assertEqual((runner.posts[0]["symbol"], runner.posts[0]["side"],
                                      runner.posts[0]["type"]), (US, "sell", "market"))

    def test_deribit_cooldowns_do_not_block_or_change_on_us_entry(self):
        for quoted in (False, True):
            with self.subTest(quoted=quoted):
                self.state.data.pop("pending", None)
                self.state.data.pop("us_attempts", None)
                self.state.data.pop("us_fill_seen", None)
                cooldowns = {"BTC": NOW.timestamp(), "ETH": NOW.timestamp()}
                self.state.data["cooldowns"] = cooldowns.copy()
                self.state.data["last_micro"] = NOW.timestamp()
                refs = {"SPY": 600, US: reference()} if quoted else None
                runner = self.runner(bot.Config(underlyings=("SPY",), references=refs))
                runner.cycle()
                self.assertEqual(len(runner.posts), 1)
                self.assertEqual((runner.posts[0]["symbol"], runner.posts[0]["side"],
                                  runner.posts[0]["type"]),
                                 (US, "buy", "limit" if quoted else "market"))
                self.assertEqual(self.state.data["cooldowns"], cooldowns)
                self.assertTrue(runner.reconcile(NOW))
                self.assertEqual(self.state.data["cooldowns"], cooldowns)

    def test_two_deribit_positions_do_not_cap_us_entry(self):
        runner = self.runner()
        runner.positions = [{"symbol": symbol, "asset_class": "option", "qty": "1",
                             "mark_price": "100", "avg_cost": "100"} for symbol in (BTC, ETH)]
        runner.cycle()
        self.assertEqual(len(runner.posts), 1)
        self.assertEqual((runner.posts[0]["symbol"], runner.posts[0]["side"],
                          runner.posts[0]["qty"]), (US, "buy", "1"))

    def test_us_closing_window_cannot_be_consumed_by_slow_deribit_feed(self):
        runner = self.runner()
        current = bot.instant("2026-12-28T20:49:59Z")
        runner.clock = lambda: current
        runner.positions = [{"symbol": BTC, "asset_class": "option", "qty": "1",
                             "mark_price": "108", "avg_cost": "100"},
                            {"symbol": US, "asset_class": "option", "qty": "1",
                             "mark_price": "2", "avg_cost": "2"}]

        def slow_deribit(symbol, now):
            nonlocal current
            current += timedelta(seconds=20)
            raise bot.TransportError()

        with patch.object(runner.market, "ticker", side_effect=slow_deribit) as ticker, \
                patch.object(runner.market, "us_quote", side_effect=AssertionError("no quote")), \
                patch.object(runner.market, "anchor", side_effect=AssertionError("no anchor")):
            runner.cycle()
        ticker.assert_not_called()
        self.assertEqual((runner.posts[0]["symbol"], runner.posts[0]["side"]), (US, "sell"))
        self.assertAlmostEqual(self.state.data["entries"][BTC]["peak_pnl"], 0.08)

    def test_us_position_does_not_consume_deribit_total_position_cap(self):
        runner = self.runner()
        runner.market.closes["ETH"] = trend_closes(-1, count=600)
        runner.positions = [{"symbol": US, "asset_class": "option", "qty": "1",
                             "mark_price": "2", "avg_cost": "2"},
                            {"symbol": BTC, "asset_class": "option", "qty": "1",
                             "mark_price": "100", "avg_cost": "100"}]
        self.state.data["entries"][US] = {"purpose": "us_grid", "time": NOW.timestamp()}
        self.state.data.update(universe=[ETH], universe_at=NOW.timestamp())
        self.state.data["history"][ETH] = trend_history(direction=-1)
        runner.cycle()
        self.assertEqual(len(runner.posts), 1)
        self.assertEqual((runner.posts[0]["symbol"], runner.posts[0]["side"]), (ETH, "buy"))
        self.assertEqual(self.state.data["pending"]["purpose"], "momentum")

    def test_us_entry_window_retains_0935_inclusive_and_1535_exclusive(self):
        for stamp, expected in (("2026-12-28T14:34:59Z", False),
                                ("2026-12-28T14:35:00Z", True),
                                ("2026-12-28T20:34:59Z", True),
                                ("2026-12-28T20:35:00Z", False)):
            with self.subTest(stamp=stamp):
                self.state.data.pop("pending", None)
                self.state.data.pop("us_attempts", None)
                runner = self.runner()
                runner.clock = lambda stamp=stamp: bot.instant(stamp)
                self.assertEqual(runner.submit(bot.contract(US), "buy", 1, None,
                                               runner.clock(), "us_grid", anchor=600), expected)
                self.assertEqual(bool(runner.posts), expected)


class QuotePrecedenceTests(USCase):
    def test_feed_then_reference_precede_anchor_and_buy_at_ask(self):
        doc = reference()
        for source in ("feed", "reference"):
            with self.subTest(source=source):
                self.state.data.pop("pending", None)
                self.state.data.pop("us_attempts", None)
                config = bot.Config(underlyings=("SPY",), references={"SPY": 600, US: doc},
                                    price_feed="https://feed.invalid/{symbol}" if source == "feed" else "")
                runner = self.runner(config, real_market=True)
                with patch.object(bot, "request", return_value={US: doc}) as req, \
                        patch.object(bot, "fetch_anchor", side_effect=AssertionError("quote has priority")):
                    runner.cycle()
                self.assertEqual(runner.posts[0]["type"], "limit")
                self.assertEqual(runner.posts[0]["limit_price"], "2.01")
                self.assertEqual(self.state.data["pending"]["source"], source)
                if source == "reference":
                    req.assert_not_called()

    def test_unusable_feed_falls_back_to_timestamped_reference_before_anchor(self):
        config = bot.Config(price_feed="https://feed.invalid/{symbol}", references={US: reference()})
        for result in ({US: reference(age=121)}, {US: 2}, {US: reference(bid=0)}):
            with patch.object(bot, "request", return_value=result):
                q = bot.Market(config).us_quote(US, NOW)
                self.assertIsNotNone(q)
                assert q is not None
                self.assertEqual(q.source, "reference")
        with patch.object(bot, "request", side_effect=bot.TransportError()):
            q = bot.Market(config).us_quote(US, NOW)
            assert q is not None
            self.assertEqual(q.source, "reference")

    def test_all_quotes_keep_120_second_freshness_and_spread_rule(self):
        for age, expected in ((-6, False), (-5, True), (120, True), (121, False), (900, False)):
            with self.subTest(age=age):
                market = bot.Market(bot.Config(references={US: reference(age=age)}))
                self.assertEqual(market.us_quote(US, NOW) is not None, expected)
        for doc in (reference(bid=0), reference(bid=2, ask=1), reference(bid=1, ask=2),
                    {"bid": 1.99, "ask": 2.01}):
            self.assertIsNone(bot.Market(bot.Config(references={US: doc})).us_quote(US, NOW))

    def test_stale_configured_quotes_fall_back_to_anchor_market(self):
        config = bot.Config(underlyings=("SPY",), references={"SPY": 600, US: reference(age=121)})
        runner = self.runner(config, real_market=True)
        with patch.object(bot, "fetch_anchor", return_value=600):
            runner.cycle()
        self.assertEqual(runner.posts[0]["type"], "market")
        self.assertEqual(self.state.data["pending"]["source"], "anchor_market")

    def test_reference_on_later_underlying_precedes_spy_anchor(self):
        symbol = "QQQ270115C00500000"
        config = bot.Config(underlyings=("SPY", "QQQ"), references={symbol: reference(index=500)})
        runner = self.runner(config, real_market=True)
        runner.instruments.append(instrument(symbol))
        with patch.object(bot, "fetch_anchor", side_effect=AssertionError("reference has priority")):
            runner.cycle()
        self.assertEqual(runner.posts[0]["symbol"], symbol)
        self.assertEqual(runner.posts[0]["type"], "limit")
