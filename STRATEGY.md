# Theta Meridian Options

Spread-aware directional long options, not short-volatility carry. Optimize for small,
repeatable risk rather than chasing raw P&L; a positive MPPM score is not guaranteed.

## Universe and signal

- Discover USDC-settled BTC/ETH options from Deribit's public book summaries; retain
  contracts expiring after the race deadline, favoring January 2027. Rank near-ATM
  strikes by spread, moneyness and open interest; keep both calls and puts. Refresh
  hourly to let selected contracts accumulate usable history. Overrides are strict
  option-only symbol whitelists, including the US leg.
- Deribit live ticker checks require positive uncrossed bid/ask, spread <= 4.5% of mid,
  quote age <= 120 seconds, absolute delta 0.25–0.75 and positive mark IV/index.
- Persist up to 64 time-spaced ticks of option mid, underlying index and IV per
  contract. Warmup requires 12 observations spanning at least ten minutes; reset
  on gaps exceeding five minutes. No synthetic or option-price-based spot history.
- Buy calls when underlying EMA(4)/EMA(12) exceeds 1.0005; buy puts below 0.9995.
  IV must be no more than 8% above its recent average. Never open a short option.

## Execution and risk

- Ordinary entries target 1% of current equity. Quoted-entry caps are 5% per symbol,
  15% gross option premium, cash-limited with a 2% fee buffer. Use the tick-rounded
  limit times quantity times multiplier; count existing exposure at the greater of
  cost and mark for additions. BTC steps 0.01, ETH steps 0.1; US multiplier 100 and
  exactly one whole contract. The US anchor-market path uses an estimate, not a price
  cap, as described below.
- Deribit and quoted US opens are day limits at the ask rounded down to the venue
  tick. Budget the limit against premium/cash caps before entering. Unfilled limits
  are cancelled after 120 seconds and reconciled. The US underlying-anchor fallback
  is a day market buy, without a guaranteed execution-price bound. Closes are
  position-reducing day market orders. TP +18%, SL −12% use bid-based premium checks
  for Deribit and venue marks for US P&L. No external US quote or anchor is required
  for a close; feed loss never suppresses a required risk close. Exit fills can differ
  materially from an observed bid or mark.
- Peak-equity DD >= 1% snapshots half the current marked gross as a reduction target
  and disables new risk while DD persists. DD >= 2% latches a persistent flatten/pause.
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
  probes may use <= 0.1% equity, at least 30 minutes apart. Stable IV and tight spread
  checks still apply. Probes close after five minutes. Spread/fees and quantity minima
  can block participation; no fill is fabricated and cash preservation takes priority.
- Every submission uses `mf1.<strict-lowercase-commit8>.<durable-monotonic-n>` and
  `asset_class=option`, `time_in_force=day`. Locked atomic state journals before POST;
  exact-ID readback, idempotent recovery, stale-order cancellation and serialization
  prevent blind duplicate orders. A pending US market entry may replay only within
  120 seconds with the same client ID and body, after fresh risk, time, US-fill and
  position checks. No option quote is required for this replay; a recent anchor
  check may still apply. Keep persistent state across restarts.
- Sequence-paginated fills are filtered locally by race timestamps and asset class.
  A US fill anchors NYSE-grid eligibility; crypto-only options use a different venue
  grid. No strategy can promise the 10-fill gate, positive MPPM, or a paid place.
