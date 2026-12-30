# Theta Meridian Options

Spread-aware directional long options, not short-volatility carry. Optimize for small,
repeatable risk rather than chasing raw P&L; a positive MPPM score is not guaranteed.

## Round 4 universe and signal retained by Round 5

- Discover USDC-settled BTC/ETH options from Deribit's public book summaries; retain
  contracts expiring after the race deadline, favoring January 2027. Rank near-ATM
  strikes by spread, moneyness and open interest; keep both calls and puts. Refresh
  hourly; the primary history is per underlying, so strike rotation does not restart
  breakout warmup. Overrides are strict
  option-only symbol whitelists, including the US leg.
- Deribit book-summary discovery allows spreads up to 4.5% of mid. New entries,
  including participation probes and recovered entries, require spread <= 2.5%
  (`DERIBIT_ENTRY_MAX_SPREAD = 0.025`), positive uncrossed bid/ask, quote age from
  -5 through 120 seconds, absolute delta 0.25–0.75 and positive mark IV/index.
- Primary history comes from Deribit's public `get_tradingview_chart_data`, with
  `resolution=5`, for `BTC_USDC-PERPETUAL` / `ETH_USDC-PERPETUAL`. Request from
  `now - 600 * 300` seconds through `now` (timestamps in milliseconds). Retain
  finite positive float closes only after `result.status == "ok"`; malformed or
  empty responses raise `TransportError`. Cache successes per underlying for 240
  seconds. No credentials, order calls, external dependencies or synthetic bars.
- With at least 289 closes, use a 12-hour Donchian range over the 144 preceding
  five-minute bars: `window = closes[-145:-1]`, `px = closes[-1]`,
  `hi = max(window)`, `lo = min(window)`. The latest comparison price is excluded
  from its reference range. Calculate `e72 = EMA(closes[-300:], 72)` and
  `e288 = EMA(closes[-300:], 288)`, then `trend = e72 / e288 - 1`.
  Buy calls only if `px > hi` and `trend > 0.005`; buy puts only if `px < lo` and
  `trend < -0.005`. Flat or counter-trend moves are rejected. Require usable
  option quotes, positive IV/index and absolute delta 0.25–0.75, but not the
  per-option tick warmup or relative-IV cap used by the fallback. A zero breakout
  result does not fall back to the short-horizon signal. Never open a short option.
  The live adapter uses the latest returned close without independently filtering
  candle-completion timestamps; the strict one-bar delay below describes research
  execution, not an added delay in the live loop.
- When fetching candles raises `TransportError`, or fewer than 289 bars are
  available, retain the existing live-tick `signal()` unchanged to form a candidate;
  the Round 5 volatility gate below still applies. Persist up to 64
  ticks of option mid, underlying index and IV per contract, at least 45 seconds
  apart. Record positive index/IV observations even during temporarily wide spreads
  or out-of-band delta; entry spread/delta gates still apply. Fallback warmup needs
  at least 20 observations spanning 900 seconds (15 minutes); reset on actual gaps
  exceeding 300 seconds. The latest tick must be no older than 120 seconds. No
  synthetic or option-price-based spot history.
- Fallback momentum uses underlying index prices, with all three horizons confirming:
  `fast = EMA(4) / EMA(12) - 1`,
  `slow = EMA(12) / EMA(min(32, tick_count)) - 1`, and
  `full = last_price / first_price - 1` over the retained history.
  Buy calls only if fast > 0.0040, slow > 0.0020 and full > 0.0040; buy puts only
  if fast < -0.0040, slow < -0.0020 and full < -0.0040. A 5 bps wiggle is not a
  momentum entry. Current IV must be <= 1.08 times the average of prior positive
  history IVs. Never open a short option.

## Round 5 realized-versus-implied volatility entry gate

- Compute annualized realized volatility from the latest 577 finite positive
  perpetual closes: 576 five-minute log returns over 48 hours.
  `RV = sqrt(mean(log(close[i] / close[i-1]) ** 2)) * sqrt(365 * 288)`.
  This is RMS log-return volatility, without demeaning the returns. The 600-bar
  request supplies history for this gate without changing the breakout's 300-bar
  EMA inputs, the existing candle filtering, or its per-underlying 240-second cache.
- Only when a directional signal exists, fetch public, unauthenticated Deribit
  `get_volatility_index_data`, using `currency=c.underlying` (`BTC` or `ETH`),
  `start_timestamp` / `end_timestamp` for the last four hours in milliseconds, and
  `resolution=3600`. From `result.data` OHLC rows, select the latest completed hour:
  `timestamp_ms + 3600000 <= now_ms`. Require finite positive values, and use
  `DVOL = close / 100` to match RV's annualized fractional units.
- Reject a selected DVOL candle if it ended more than two hours ago. Cache
  successful values per underlying for 240 seconds and failures for 60 seconds;
  cache hits must still satisfy candle freshness. Incomplete candles are never
  used, and an invalid latest completed close cannot be replaced by an older one.
- A directional entry is allowed only when `RV >= 0.85 * DVOL`; equality passes.
  Apply this to both primary breakout and fallback momentum candidates, and to
  recovery retransmission of pending Deribit `momentum` buys. If the gate rejects
  or required data are missing, malformed or stale, set directional action to zero.
  A blocked primary signal must not retry the fallback directional signal.
- The existing fallback still forms a signal on candle loss or fewer than 289
  bars, but cannot authorize a directional entry without the 577 closes needed
  for RV. Live ticks are not substituted for 48-hour candle history.
- This gate is entry-only: leave existing exits, open-position management, sizing,
  risk limits, US participation and persistent state unchanged. Minimum-size
  `micro` participation probes remain exempt from RV/DVOL, subject to their own
  unchanged warmup, spread, IV, delta, size, cooldown and risk checks. A rejected
  directional candidate may still qualify for such a separately checked probe.

## Round 5 chronological backtest

The supplied candidate improved daily MPPM(gamma=10) against the baseline on each
of three chronological splits. Values below are baseline -> Round 5:

| Split | Daily MPPM(gamma=10) | Return | Max drawdown | Fills |
| --- | --- | --- | --- | --- |
| Train | -0.04133 -> +0.01604 | -0.6803% -> +0.3445% | 1.624% -> 0.901% | 144 -> 114 |
| Validation | +0.03598 -> +0.06030 | +0.4207% -> +0.6393% | 1.031% -> 1.031% | 104 -> 100 |
| Holdout | +0.22369 -> +0.28151 | +2.2748% -> +2.7729% | 1.262% -> 0.978% | 130 -> 100 |

Option prices in this backtest were Black-Scholes approximations, not executable
historical option bid/ask quotes. These are user-supplied research figures, not
results reproduced by the unit tests or `--public-check`; no Round 5 split dates
or backtest artifacts were supplied. Backtests do not guarantee live results,
fills, execution costs or a positive competition score.

## Earlier Round 4 validation and live diagnosis

The supplied research covered 56 chronological days of Deribit five-minute data,
split into 28 days Train followed by 28 days OOS, with a strict one-bar execution
delay and option-spread costs stressed at 1x, 2x and 3x. The short-horizon one-minute
EMA(4)/EMA(12) approach lost money OOS: MPPM(gamma=10) = −0.0096, attributed in the
diagnosis to approximately 1.4% option spread and short-term mean reversion.

Reported results for the 12-hour breakout plus 6h/24h trend filter and asymmetric
premium exits were:

| Evaluation | Reported MPPM(gamma=10) / observation |
| --- | --- |
| Train, 28 chronological days | +0.0105 |
| OOS, subsequent 28 days, 1x spread | +0.0360 at 0.8% sizing; MaxDD < 1.0% |
| OOS, 2x spread stress | +0.0260 |
| OOS, 3x spread stress | +0.0159 |
| Individual underlyings | BTC and ETH independently positive |

The deployed entry fraction is conservatively 0.7%, inside the unchanged 2% gross
cap; do not present the quoted 0.8%-sizing OOS result as a measurement of this exact
live setting. These are user-supplied historical findings, not results reproduced
by this repository's unit tests or `--public-check`. No backtest artifacts or date
bounds were supplied here. Historical results do not guarantee live performance,
fills, execution costs or a positive competition score.

Live diagnosis also found that per-option ticks were skipped above the 2.5% entry
spread threshold. Gaps over 300 seconds cleared those histories, and hourly strike
rotation left symbols with only 1–3 ticks versus the 20 required, blocking entries
for more than 17 hours. Round 4 records positive index/IV ticks regardless of spread
and makes the primary signal depend on shared perpetual history instead of waiting
for a newly selected option to warm up. Wide-spread quotes still cannot open trades.

## Execution and risk

- Ordinary Deribit directional entries target at most 0.7% of current equity
  (`DERIBIT_ENTRY_FRACTION = 0.007`), whether selected by the primary breakout or
  fallback signal. Deribit gross premium is capped at 2.0% of equity; at most
  one open Deribit position per underlying (BTC or ETH), at most two total. No
  same-root additions, different-strike overlaps, or simultaneous calls and puts.
  These limits also apply to probes, send-time checks and missing-order recovery;
  US holdings do not consume Deribit position slots or the Deribit-only premium cap.
- Preserve the 5% per-symbol and 15% overall gross premium caps, available-cash
  limit with a 2% fee buffer, and the separate 5% US equity reserve. Size at the
  quoted ask before tick rounding; existing exposure counts at the greater of cost
  and mark for additions and the Deribit premium cap. Excess Deribit premium is
  reduced through serialized risk closes, rounded up to the venue quantity step.
  BTC steps 0.01, ETH steps 0.1; US multiplier 100 and exactly one whole contract.
  The US anchor-market path uses an estimate, not a price cap, as described below.
- Persist each underlying's last Deribit entry/close action timestamp under
  `cooldowns`. Block new entries for 3600 seconds (60 minutes) afterward, including
  probes and opposite-side entries. Reserve that timer before sending even if an
  order is refused or ambiguous, refresh it on a confirmed fill or observed flat
  position, and preserve it across restarts. Closes never wait for cooldown. An
  eligible replay of the identical pending order can use its own reserved timer,
  but not bypass a later action's cooldown.
- Deribit and quoted US opens are day limits at the ask rounded down to the venue
  tick. Budget the limit against premium/cash caps before entering. Unfilled limits
  are cancelled after 120 seconds and reconciled. The US underlying-anchor fallback
  is a day market buy, without a guaranteed execution-price bound. Closes are
  position-reducing day market orders. Deribit premium exits are TP >= +40%,
  SL <= −14%, or a trailing lock: arm at `peak_pnl >= 0.20`, close when
  `pnl <= peak_pnl - 0.07` (seven percentage points of premium return, not 7% of
  the peak). Return comparisons use a `1e-12` tolerance. Maximum hold is 86400
  seconds (24 hours); probes also retain their
  earlier 300-second exit. Persist `entries[symbol].peak_pnl` on each cycle with
  valid mark/cost, retaining peaks through restarts and partial closes. Use a fresh
  Deribit bid with spread <= 10% for risk P&L, otherwise the venue mark; missing
  external quotes do not gate market closes. Use venue marks without waiting on
  Deribit feeds while an order is pending or a US risk close is due. Legacy positions
  without entry timing start aging at first observation, since their true entry time
  cannot be inferred.
  US premium exits remain TP +18% / SL −12%, based only on venue marks, with no
  Deribit trailing or 24-hour rule. No external US quote or anchor is required for
  a close. Exit fills can differ materially from an observed bid or mark.
- Legacy concentration is unwound one position per cycle via `risk_close`. When
  any Deribit root holds more than one position, close the worst-PnL position
  among those over-concentrated roots first; a total-count-only breach similarly
  selects the worst Deribit leg. Keep reducing until one per root and at most two
  total, without treating US holdings as excess. US required exits take priority;
  pending/unmanaged option orders still block another order.
- Peak-equity DD >= 1% snapshots half the current marked gross as a reduction target
  and disables new risk while DD persists. DD >= 2% latches a persistent flatten/pause.
  The 2% Deribit and 5% per-symbol / 15% overall reduction caps scale down by half
  during the soft-stop regime, alongside the snapshotted marked-gross half target.
  Whole-lot reduction rounds toward less exposure. Risk controls are polled/best-effort,
  not guaranteed execution, stop prices, or loss bounds.
- The last race hour is exit-only. US positions retain their 300-second timed market
  close and 15:40 New York overnight close, with closing allowed through the 15:50
  closing window. New US entries require `09:35 <= New York time < 15:35` on the
  race-scoped NYSE trading days, excluding January 1, 2027 and weekends. These
  best-effort exits cannot guarantee a roundtrip or prevent overnight exposure.

## Participation and venue grid

- Prioritize the one-contract US leg only while no real US option fill has been
  observed and no US option position is held. Reserve 5% equity from the Deribit
  gross budget until a US fill is observed.
- Prefer fresh two-sided `PRICE_FEED_URL` option quotes, then timestamped
  `REFERENCE_PRICES` option quotes. Accepted quote ages are -5 through 120 seconds;
  require positive uncrossed bid/ask and spread <= 4.5% of mid. Buy at the ask rounded
  down to the tick using a day limit. Scalar reference prices are underlying discovery
  anchors, never executable option quotes.
- If there is no usable option quote, use a public StockAnalysis SPY/QQQ ETF page or
  AAPL stock page's embedded `quote.p` / `uid` as an underlying anchor only. Cache
  successful anchors and failures for 300 seconds. Log parsing failures and skip that
  US cycle; never substitute invented option prices.
- Discover instruments in root order SPY, QQQ, AAPL via instrument lists cached for
  300 seconds, reading all pages with a 40-page safety cap per root and no per-OCC
  lookup. Expired contracts can occupy early pages. Keep active,
  tradable, not `close_only` OCC calls expiring after January 4, 2027. Prefer the
  nearest third-Friday monthly expiry with a strike within 3% of the anchor, then
  the nearest strike.
- The anchor fallback buys exactly one day market contract with reason `us_grid`
  and the existing `mf1` tag. Require `estimate = anchor * 100 * 0.06` <= 5% equity,
  existing gross plus estimate <= 15% equity, and estimate <= 98% available cash for
  the fee buffer. Market execution is **not capped at the estimate**: these checks
  cannot guarantee the actual premium bound, a fill, or NYSE-grid qualification.
- Permit at most three US entry attempts per New York session, at least 300 seconds
  apart. Persist attempt counts/times across restarts and rotate a refused symbol
  for the next cycle. Log entry source `feed`, `reference`, or `anchor_market` and
  each attempt/result. Failed discovery, missing anchors and failed risk/time checks
  skip entries. Monitor actual fills, not accepted orders, for US participation.
- With fewer than 12 real window option fills after warmup, minimum-size Deribit
  probes may use <= 0.1% equity, at least 30 minutes apart globally, with the longer
  60-minute per-root entry/close cooldown also binding. These participation-only
  probes do not require momentum confirmation or the Round 5 RV/DVOL gate, but
  still require 20 ticks spanning
  15 minutes, stable IV, spread <= 2.5%, delta bounds and all position/premium caps.
  Probes close after five minutes. Spread/fees and quantity minima
  can block participation; no fill is fabricated and cash preservation takes priority.
- Every submission uses `mf1.<strict-lowercase-commit8>.<durable-monotonic-n>` and
  `asset_class=option`, `time_in_force=day`. Locked atomic state journals before POST;
  exact-ID readback, idempotent recovery, stale-order cancellation and serialization
  prevent blind duplicate orders. A pending US market entry may replay only within
  120 seconds with the same client ID and body, after fresh risk, time, US-fill and
  position checks. No option quote is required for this replay; a recent anchor
  check may still apply. Keep persistent state across restarts.
- Missing Deribit buys retain conservative live-tick warmup, gap/freshness, IV,
  delta and index eligibility checks; `momentum` replays require the unchanged
  fallback `signal()` to still qualify, even if candle data selected the original
  entry, and must also pass the Round 5 RV/DVOL gate with available, fresh data.
  Candle availability alone cannot bypass recovery warmup.
  A partial buy's terminal readback preserves any peak already observed while it
  was working, just as a partial close preserves exit metadata.
- Sequence-paginated fills are filtered locally by race timestamps and asset class.
  A US fill anchors NYSE-grid eligibility; crypto-only options use a different venue
  grid. No strategy can promise the 10-fill gate, positive MPPM, or a paid place.
