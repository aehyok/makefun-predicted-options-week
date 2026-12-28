# Theta Meridian Options

Spread-aware directional long options, not short-volatility carry. Optimize for small,
repeatable risk rather than chasing raw P&L; a positive MPPM score is not guaranteed.

## Universe and signal

- Discover USDC-settled BTC/ETH options from Deribit's public book summaries; retain
  contracts expiring after the race deadline, favoring January 2027. Rank near-ATM
  strikes by spread, moneyness and open interest; keep both calls and puts. Refresh
  hourly to let selected contracts accumulate usable history. Overrides are strict
  option-only symbol whitelists, including the US leg.
- Deribit book-summary discovery allows spreads up to 4.5% of mid. New entries,
  including participation probes and recovered entries, require spread <= 2.5%
  (`DERIBIT_ENTRY_MAX_SPREAD = 0.025`), positive uncrossed bid/ask, quote age from
  -5 through 120 seconds, absolute delta 0.25–0.75 and positive mark IV/index.
- Persist up to 64 time-spaced ticks of option mid, underlying index and IV per
  contract, at least 45 seconds apart. Warmup requires at least 20 observations
  spanning at least 900 seconds (15 minutes); reset on gaps exceeding 300 seconds.
  The latest history tick must be no older than 120 seconds. No synthetic or
  option-price-based spot history.
- Momentum uses underlying index prices, with all three horizons confirming:
  `fast = EMA(4) / EMA(12) - 1`,
  `slow = EMA(12) / EMA(min(32, tick_count)) - 1`, and
  `full = last_price / first_price - 1` over the retained history.
  Buy calls only if fast > 0.0040, slow > 0.0020 and full > 0.0040; buy puts only
  if fast < -0.0040, slow < -0.0020 and full < -0.0040. A 5 bps wiggle is not a
  momentum entry. Current IV must be <= 1.08 times the average of prior positive
  history IVs. Never open a short option.

## Execution and risk

- Ordinary Deribit momentum entries target at most 0.5% of current equity
  (`fraction=0.005`). Deribit gross premium is capped at 2.0% of equity; at most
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
  position-reducing day market orders. Deribit premium exits are TP >= +22%,
  SL <= −10%, or a trailing lock: arm at `peak_pnl >= 0.08`, close when
  `pnl <= peak_pnl - 0.03` (three percentage points of premium return, not 3% of
  the peak). Maximum hold is 43200 seconds (12 hours); probes also retain their
  earlier 300-second exit. Persist `entries[symbol].peak_pnl` on each cycle with
  valid mark/cost, retaining peaks through restarts and partial closes. Use a fresh
  Deribit bid with spread <= 10% for risk P&L, otherwise the venue mark; missing
  external quotes do not gate market closes. Use venue marks without waiting on
  Deribit feeds while an order is pending or a US risk close is due. Legacy positions
  without entry timing start aging at first observation, since their true entry time
  cannot be inferred.
  US premium exits remain TP +18% / SL −12%, based only on venue marks, with no
  Deribit trailing or 12-hour rule. No external US quote or anchor is required for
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
  probes do not require momentum confirmation, but still require 20 ticks spanning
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
- Missing Deribit buys must also revalidate warmup, gap/freshness, IV, delta and
  index eligibility; momentum replays require the aligned trend to still qualify.
  A partial buy's terminal readback preserves any peak already observed while it
  was working, just as a partial close preserves exit metadata.
- Sequence-paginated fills are filtered locally by race timestamps and asset class.
  A US fill anchors NYSE-grid eligibility; crypto-only options use a different venue
  grid. No strategy can promise the 10-fill gate, positive MPPM, or a paid place.
