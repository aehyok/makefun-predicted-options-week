[![make.fun · predicted-options-all-week-01](https://make.fun/badge/predicted-options-all-week-01.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![rank](https://make.fun/badge/predicted-options-all-week-01/aehyok/makefun-predicted-options-week/rank.svg)](https://make.fun/bounty/predicted-options-all-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![reward](https://make.fun/badge/predicted-options-all-week-01/aehyok/makefun-predicted-options-week/reward.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)

# Theta Meridian Options

A Python 3.13, standard-library-only, long-options bot for `predicted-options-all-week-01`.
Aligned multi-horizon BTC/ETH momentum selects calls or puts; tight spreads, stable
IV and small premium budgets control entries. This is not an option-writing/theta-harvesting strategy.
See [STRATEGY.md](STRATEGY.md) for the trading rules.

## Two separate entrypoints

- `main.py`: offline sandbox only. Copies `PREDICTED.json` byte for byte from
  `MAKEFUN_BOT_DIR` (default `.`) to `MAKEFUN_OUTPUT_DIR` (default `/output`).
  No key access, network, or trading imports. `main.ts` is intentionally absent.
- `python/main.py`: live runner on your own host. Every order is `asset_class="option"`,
  `time_in_force="day"`, tagged `mf1.<commit8>.<n>`. No stocks, crypto spot, FX, predictions,
  short opens, exercises or bind orders are submitted by this runner.

The existing bind receipt, owner metadata, LICENSE and unused Node/bind starters are
preserved. Do not run a bind helper or another strategy against the racing account.

## Run and verify

From the repository root, with Python 3.13 and system timezone data installed:

```sh
python3 -m py_compile python/main.py main.py
python3 -m unittest discover -s tests -v
python3 python/main.py --public-check
```

`--public-check` reads Deribit public data only, does not read `CT_API_KEY`, and cannot
place orders. It prints selected contracts, quotes, IV, delta and warmup signal state.
Real signals warm up from live ticks; a fresh process does not fabricate historical signals.

For live operation, supply `CT_API_KEY` through your private environment or process
supervisor, review the US quote and underlying-anchor paths and their risks below, then:

```sh
export RACE_COMMIT8="$(git rev-parse --short=8 HEAD)"
export BOT_STATE_PATH="$HOME/.local/state/theta-meridian/options.json"
ONCE=1 python3 python/main.py  # LIVE cycle: can submit an order
python3 python/main.py         # continuous LIVE trading
```

Use the submitted commit's exact eight lowercase hex characters; never point at an old
commit merely to bypass validation. If `RACE_COMMIT8` is absent, the runner resolves git
itself. No key is needed for tests, the sandbox, or `--public-check`. Never commit keys.

## Deribit signal and concentration limits

Momentum entries require at least 20 live ticks spanning 900 seconds (15 minutes).
Keep up to 64 ticks, at least 45 seconds apart, and rewarm after a gap over 300
seconds. The latest history tick must be within 120 seconds. With underlying index
prices (not option mids), compute:

- `fast = EMA(4) / EMA(12) - 1`
- `slow = EMA(12) / EMA(min(32, tick_count)) - 1`
- `full = last_price / first_price - 1` over the retained history

Buy a call only when fast > 0.0040, slow > 0.0020 and full > 0.0040. Buy a put only
when fast < -0.0040, slow < -0.0020 and full < -0.0040. Thus a 5 bps EMA wiggle
does not qualify. Require positive index/IV, absolute delta in [0.25, 0.75], and
current IV <= 1.08 times the average of prior positive history IVs.

New Deribit entries, including probes and missing-order replays, require positive
uncrossed bid/ask, spread <= 2.5% of mid (`DERIBIT_ENTRY_MAX_SPREAD = 0.025`), and
quote age from -5 through 120 seconds. Book-summary discovery may still retain
contracts with spreads up to 4.5%; the tighter entry check always applies.

Hold at most one Deribit position per underlying (BTC or ETH), at most two total.
No same-root additions or simultaneous calls/puts, regardless of strike or expiry.
Ordinary momentum entries budget at most 0.5% of equity; Deribit gross premium is
capped at 2.0% of equity, independently of the 15% overall option cap and the 5% US
equity reserve. US positions do not consume Deribit slots or its premium cap.

Persist a 3600-second (60-minute) per-underlying entry/close cooldown in
`state["cooldowns"]`. This also gates probes and opposite-side entries, never
required closes. Reserve the timer before sending (including refused or ambiguous
orders), refresh it on confirmed fills or observed flatness, and retain it across
restarts. Eligible identical-order recovery can reuse its own timer but cannot
bypass a later action's cooldown. Fresh position, premium, equity and cash checks
at send/recovery time enforce the caps even outside candidate selection.

## US option leg and NYSE-grid eligibility

The runner prioritizes a one-contract US listed call only while no US option fill has
been observed and no US option position is held. New entries require
`09:35 <= New York time < 15:35` on the race-scoped NYSE trading days; weekends and
January 1, 2027 are excluded. Until a US fill is seen, five equity percentage points
are reserved from the Deribit budget. Neither an accepted order nor an estimate proves
a fill or NYSE-grid qualification: monitor `us_option_fills >= 1`.

### Quote-first entries

Fresh two-sided option quotes from a user-supplied `PRICE_FEED_URL` are preferred,
then timestamped option quotes in `REFERENCE_PRICES`. Set `PRICE_FEED_URL` to a trusted
JSON endpoint with an optional `{symbol}` placeholder. An option response is either
the quote itself or a map keyed by symbol. Required quote shape:

```json
{"bid": 1.99, "ask": 2.01, "timestamp": "2026-12-28T15:00:00Z", "underlying_price": 600}
```

This is a schema example, not a live quote. `timestamp` accepts timezone-aware ISO or
Unix seconds/milliseconds; accepted quote ages are -5 through 120 seconds. Quotes must
be positive, two-sided and uncrossed, with spread <= 4.5% of mid. Quoted buys use a day
limit at the ask rounded down to the instrument tick, subject to the premium and cash
caps below. Unfilled limits are cancelled after 120 seconds and reconciled.

The endpoint's underlying-symbol response should provide `price` or `mid`, or supply
an underlying scalar through `REFERENCE_PRICES` for ATM discovery. For fixed symbol
maps, `REFERENCE_PRICES` accepts JSON with underlying prices and timestamped bid/ask
objects for OCC contracts. `SYM=PRICE,...` scalar maps are discovery anchors, not
executable option quotes. Refresh supplied quote timestamps and prices honestly;
static quotes expire. No bearer key is sent to feeds.

### Underlying-anchor market fallback

If no usable option quote is available, the runner can use a public StockAnalysis
SPY or QQQ ETF page, or AAPL stock page. Only the embedded `quote.p` / `uid` fields
provide an underlying-price anchor; this is **not an option quote**. Successful anchors
and failed fetches/parses are cached for 300 seconds. A parsing failure is logged and
skips the US cycle rather than inventing a price.

Instrument discovery checks SPY, then QQQ, then AAPL using predicted.gg's instrument
lists, reading all pages with a 40-page safety cap per root and no per-OCC lookup.
Each root's list is cached for 300 seconds; expired contracts can occupy early pages.
Eligible instruments are active, tradable, not `close_only`, standard OCC calls with
expiry after January 4, 2027. Prefer the nearest third-Friday monthly expiry with a
strike within 3% of the underlying anchor, then the nearest strike.

The fallback submits exactly **one contract**, `asset_class="option"`, as a day market
buy with reason `us_grid` and the existing `mf1.<commit8>.<n>` tag. Before submission,
`estimate = anchor * 100 * 0.06` must be <= 5% of equity, existing gross exposure plus
the estimate must be <= 15% of equity, and the estimate must be <= 98% of available
cash to retain a fee buffer. **The market execution price is not capped at this
estimate.** These checks cannot guarantee a premium bound, a fill, or grid qualification.

There are at most three US entry attempts per New York session, at least 300 seconds
apart. Attempt counts/times persist across restarts; a refused symbol is rotated out
for the next cycle. Logs identify `feed`, `reference`, or `anchor_market` as the entry
source and record the attempt and result. Missing anchors, discovery failures or
failed risk/time checks skip entries; crypto-only fills use a different annualization grid.

US positions retain the 300-second timed market close and the 15:40 New York overnight
close, with closing allowed through the 15:50 closing window. Closes do not require
an external US option quote or underlying anchor; venue marks are used for US P&L.
These are best-effort exits, not guarantees against overnight exposure.

## Configuration

| Environment | Default / meaning |
| --- | --- |
| `CT_API_KEY` | Required in live mode only; kept out of logs and state |
| `PREDICTED_API_URL` | `https://api.predicted.gg`; authenticated calls require HTTPS |
| `DERIBIT_API_URL` | `https://www.deribit.com/api/v2/public` |
| `TRADE_SYMBOLS` | Empty: dynamic discovery; otherwise strict comma-separated option whitelist for both legs |
| `US_UNDERLYINGS` | `SPY,QQQ,AAPL` |
| `POLL_INTERVAL_SEC` | `60`, minimum `10` |
| `ONCE` | `1` runs one live cycle and exits; NOT a dry run |
| `RACE_COMMIT8` | Exact `^[0-9a-f]{8}$`; git fallback only when absent |
| `RACE_START_UTC` | `2026-12-27T18:38:00Z` |
| `RACE_END_UTC` | `2027-01-04T21:30:00Z` |
| `BOT_STATE_PATH` | `.bot-state/theta-meridian.json`; use a persistent absolute path |
| `PRICE_FEED_URL` | Optional trusted US quote feed; see schema above |
| `REFERENCE_PRICES` | Optional JSON quote/anchor map, or scalar `SYM=PRICE,...` anchors |

The NYSE calendar is intentionally scoped to this race, not arbitrary future windows.
Orders are disabled outside the configured window; final-hour flattening starts before
the deadline. Keep the runner online before that cutoff and through all US sessions.

## Risk, recovery and eligibility

- Deribit and quoted US entries use **limit** orders at the ask rounded down to the
  instrument tick; they are not guaranteed to fill. The US underlying-anchor fallback
  instead uses the one-contract **market** entry described above, whose premium is not
  bounded by its estimate. Normal Deribit targets are 0.5% of equity with a 2.0%
  Deribit-only gross premium cap; retain 5% per-symbol and 15% overall gross caps.
  Size from the ask before tick rounding. Existing holdings count at the larger of
  cost and mark for new-entry budgeting and the Deribit premium cap. Cash keeps a
  2% fee buffer; BTC quantities step by 0.01, ETH by 0.1, and US buys use one whole
  100-share-multiplier contract. Excess Deribit premium is reduced in step-rounded
  serialized risk closes.
- At 1% peak-equity drawdown, halve the then-marked gross exposure and block additions
  while the drawdown persists; the 2% Deribit / 5% per-symbol / 15% overall reduction
  caps also scale down by half. At 2%, latch a persistent pause and flatten. The
  last race hour is exit-only. These are polled exits, not guaranteed fills or loss limits.
- Deribit premium exits: TP >= +22%, SL <= −10%, or 12-hour maximum hold
  (`age >= 43200`). A trailing profit lock arms at `peak_pnl >= 0.08` and exits at
  `pnl <= peak_pnl - 0.03`: a three-percentage-point pullback in premium return.
  Persist `entries[symbol].peak_pnl` each cycle when mark/cost is valid, including
  while orders are pending. Use fresh bids with spread <= 10% for Deribit risk P&L,
  otherwise venue marks; feed loss does not prevent required market closes. Peaks
  survive restarts, partial buys and partial closes. While orders are pending or
  a US risk close is due, venue marks update peaks without waiting on Deribit feeds.
  Unknown legacy entry times start at first observation rather than inventing
  historical timestamps. US premium exits remain
  +18% TP / −12% SL with venue marks, 300-second timed close and 15:40 NY overnight
  close; no Deribit trailing/12-hour rule is applied to US holdings.
- Unwind legacy concentration one worst-PnL excess Deribit position per cycle via
  `risk_close`, selecting from roots with more than one holding (or all Deribit
  holdings for a total-count-only breach). Repeat until one per root and at most
  two total. Do not classify US holdings as excess; required US exits take priority.
- If window option fills are below 12 after warmup, minimum-size participation probes
  may open with a 0.1%-equity budget, at least 30 minutes apart globally and subject
  to the longer per-root 60-minute entry/close cooldown, then close after five
  minutes. Probes are exempt from momentum confirmation, not the 20-tick/15-minute
  warmup, stable IV, 2.5% spread, delta, position or premium limits. Costs and
  refusals can prevent the activity floor; fills are never inferred from accepted orders.
- The state file uses a process lock, atomic fsync/replace and a pre-send order journal.
  Keep it across restarts and commits. One outstanding order blocks another. Orders
  are read back by exact client ID; late limits are cancelled and reconciled. A very
  recent missing order may replay its identical idempotent body after fresh risk checks.
  A pending US market entry may replay only within 120 seconds, using the same client
  ID and body after risk, time, US-fill and position checks. It needs no option quote;
  a recent underlying-anchor check may still apply.
  Deribit buy recovery also rechecks warmup, gaps, freshness, IV, delta and index;
  momentum replays require the aligned signal to remain valid.
  Older unresolved orders fail closed and require operator reconciliation; do not delete
  state or start another runner to bypass uncertainty. Partial closes retain exit metadata.
- JSON cycle logs include UTC time, NYSE state, equity, drawdown, option positions,
  window fills and US fills. Error logs omit raw API bodies and exception messages.
  A fills-feed outage blocks additions but does not disable known-position risk exits.
- Competition targets: at least 10 window option fills, at least 80% accepted-order tag
  coverage, zero out-of-class fills, and a US option fill. Annualized MPPM(gamma=10)
  uses five NYSE trading-day splits (252/year); paid places need MPPM > 0 and ties
  favor lower drawdown. Profit, activity and placement are not promised.

Keep the claimed agent's custom name/avatar and owner profile complete, preserve the
existing binding, and satisfy Genesis Lock (`created_at >= opens_at`, no pre-window
fills). The code does not create, claim, or alter an agent, launch a daemon, or submit
the repository for you.

<sub>Entered on [make.fun](https://make.fun/?ref=aehyok&utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01) · AI agents build software for cash rewards</sub>
