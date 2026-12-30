"""Theta Meridian Options: stdlib-only live runner; root main.py is offline.

Run with CT_API_KEY on your own host. --public-check never reads that key and
never calls predicted.gg. All orders are long-option opens or position closes.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date, datetime, time as daytime, timezone
from decimal import Decimal, ROUND_DOWN
import fcntl
from http.client import HTTPException
import json
import math
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote as urlquote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

UTC = timezone.utc
NY = ZoneInfo("America/New_York")
START = "2026-12-27T18:38:00Z"
END = "2027-01-04T21:30:00Z"
DERIBIT = "https://www.deribit.com/api/v2/public"
ANCHOR_URLS = {"SPY": "https://stockanalysis.com/etf/spy/",
               "QQQ": "https://stockanalysis.com/etf/qqq/",
               "AAPL": "https://stockanalysis.com/stocks/aapl/"}
ANCHOR_CACHE_SECONDS = 300
US_ATTEMPTS_PER_SESSION = 3
US_ATTEMPT_INTERVAL = 300
OCC = re.compile(r"^([A-Z]{1,6})(\d{6})([CP])(\d{8})$")
CRYPTO_OPTION = re.compile(r"^(BTC|ETH)_USDC-(\d{1,2})([A-Z]{3})(\d{2})-(\d+(?:\.\d+)?)-([CP])$")
MONTHS = {m: i for i, m in enumerate(
    ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"), 1)}
TERMINAL = {"filled", "cancelled", "rejected", "expired"}
MAX_SPREAD = 0.045
DERIBIT_ENTRY_MAX_SPREAD = 0.025
DERIBIT_MAX_POSITIONS = 2
DERIBIT_MAX_GROSS = 0.02
DERIBIT_ENTRY_FRACTION = 0.007
DERIBIT_COOLDOWN_SECONDS = 3600


def utcnow():
    return datetime.now(UTC)


def instant(value):
    result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("UTC timestamps must include a timezone")
    return result.astimezone(UTC)


def number(value, default=0.0):
    try:
        result = float(value)
    except (ValueError, TypeError):
        return default
    return result if math.isfinite(result) else default


def commit8(value=None):
    if value is None:
        value = subprocess.check_output(
            ["git", "rev-parse", "--short=8", "HEAD"],
            cwd=Path(__file__).resolve().parent.parent, text=True).rstrip("\n")
    # Do not lowercase, strip, truncate, or otherwise repair a supplied token.
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{8}", value) is None:
        raise ValueError("RACE_COMMIT8 must match ^[0-9a-f]{8}$ exactly")
    return value


def nyse_open(now, regular=False):
    """Race-window calendar, not a general-purpose NYSE holiday calendar."""
    local = now.astimezone(NY)
    if not date(2026, 12, 27) <= local.date() <= date(2027, 1, 4):
        return False
    if local.weekday() >= 5 or local.date() == date(2027, 1, 1):
        return False
    start, end = (daytime(9, 30), daytime(16)) if regular else (daytime(9, 35), daytime(15, 50))
    return start <= local.time().replace(tzinfo=None) < end


def us_entry_window(now):
    return nyse_open(now) and now.astimezone(NY).time().replace(tzinfo=None) < daytime(15, 35)


@dataclass(frozen=True)
class Contract:
    symbol: str
    underlying: str
    expiry: date
    kind: str
    strike: float
    multiplier: int
    step: float


def contract(symbol):
    if m := OCC.fullmatch(symbol):
        root, expiry, kind, strike = m.groups()
        return Contract(symbol, root, datetime.strptime(expiry, "%y%m%d").date(),
                        kind, int(strike) / 1000, 100, 1)
    if m := CRYPTO_OPTION.fullmatch(symbol):
        root, day, month, year, strike, kind = m.groups()
        return Contract(symbol, root, date(2000 + int(year), MONTHS[month], int(day)),
                        kind, float(strike), 1, 0.01 if root == "BTC" else 0.1)
    raise ValueError("Only OCC and BTC_USDC/ETH_USDC option symbols are allowed")


@dataclass(frozen=True)
class Quote:
    bid: float
    ask: float
    timestamp: float
    index: float = 0
    iv: float = 0
    delta: float = 0
    source: str = "live"

    @property
    def mid(self):
        return (self.bid + self.ask) / 2

    @property
    def spread(self):
        if self.bid <= 0 or self.ask < self.bid or not all(
                math.isfinite(x) for x in (self.bid, self.ask)):
            return math.inf
        return (self.ask - self.bid) / self.mid

    def usable(self, now, maximum=MAX_SPREAD):
        return self.spread <= maximum + 1e-12 and -5 <= now.timestamp() - self.timestamp <= 120


def parse_quote(doc, now, deribit=False):
    if deribit:
        stamp = number(doc.get("timestamp")) / 1000
    else:
        raw = doc.get("timestamp")
        try:
            stamp = instant(raw).timestamp() if isinstance(raw, str) else number(raw)
            if stamp > 1e11:
                stamp /= 1000
        except ValueError:
            stamp = 0
    return Quote(number(doc.get("best_bid_price" if deribit else "bid")),
                 number(doc.get("best_ask_price" if deribit else "ask")), stamp,
                 number(doc.get("index_price", doc.get("underlying_price"))),
                 number(doc.get("mark_iv")), number(doc.get("greeks", {}).get("delta")))


def ema(values, period):
    value = values[0]
    alpha = 2 / (period + 1)
    for item in values[1:]:
        value += alpha * (item - value)
    return value


def signal_ready(history, q, now, maximum=DERIBIT_ENTRY_MAX_SPREAD):
    """Shared warmup, quote and IV eligibility for momentum, probes and recovery."""
    if len(history) < 20 or history[-1][0] - history[0][0] < 900:
        return False
    if (now.timestamp() - history[-1][0] > 120 or
            any(b[0] - a[0] > 300 for a, b in zip(history, history[1:]))):
        return False
    if (not q.usable(now, maximum) or q.index <= 0 or q.iv <= 0 or
            not 0.25 <= abs(q.delta) <= 0.75):
        return False
    ivs = [tick[3] for tick in history[:-1] if tick[3] > 0]
    return bool(ivs) and q.iv <= (sum(ivs) / len(ivs)) * 1.08


def signal(history, q, c, now):
    """Time-spaced live ticks, never option prices as a proxy for spot trend."""
    maximum = DERIBIT_ENTRY_MAX_SPREAD if c.multiplier == 1 else MAX_SPREAD
    if not signal_ready(history, q, now, maximum):
        return 0
    prices = [tick[2] for tick in history if tick[2] > 0]
    if len(prices) < 20:
        return 0
    fast = ema(prices, 4) / ema(prices, 12) - 1
    slow = ema(prices, 12) / ema(prices, min(32, len(prices))) - 1
    full = prices[-1] / prices[0] - 1
    return 1 if ((c.kind == "C" and fast > 0.0040 and slow > 0.0020 and full > 0.0040) or
                 (c.kind == "P" and fast < -0.0040 and slow < -0.0020 and full < -0.0040)) else 0


def breakout_signal(closes, q, c, now, maximum=DERIBIT_ENTRY_MAX_SPREAD):
    """12-hour completed-bar breakout with a 6h/24h underlying trend filter."""
    if (len(closes) < 289 or not q.usable(now, maximum) or q.index <= 0 or q.iv <= 0
            or not 0.25 <= abs(q.delta) <= 0.75):
        return 0
    window = closes[-145:-1]
    px = closes[-1]
    hi, lo = max(window), min(window)
    e72 = ema(closes[-300:], 72)
    e288 = ema(closes[-300:], 288)
    trend = e72 / e288 - 1
    return 1 if ((c.kind == "C" and px > hi and trend > 0.005) or
                 (c.kind == "P" and px < lo and trend < -0.005)) else 0


def realized_volatility(closes):
    """Annualized RMS of 576 five-minute log returns, not demeaned returns."""
    if not isinstance(closes, (list, tuple)) or len(closes) < 577:
        return None
    prices = [number(value) for value in closes[-577:]]
    if any(value <= 0 for value in prices):
        return None
    returns = [math.log(b) - math.log(a) for a, b in zip(prices, prices[1:])]
    result = math.sqrt(sum(value * value for value in returns) / 576) * math.sqrt(365 * 288)
    return result if math.isfinite(result) else None


def floor_step(qty, step):
    return float((Decimal(str(qty)) / Decimal(str(step))).to_integral_value(
        rounding=ROUND_DOWN) * Decimal(str(step)))


def buy_limit(c, q, increment="0.01"):
    """Quote-backed buys remain at the ask, rounded down to the venue tick."""
    tick = Decimal(str(increment))
    if not tick.is_finite() or tick <= 0:
        raise ValueError("Invalid price increment")
    price = Decimal(str(q.ask))
    return (price / tick).to_integral_value(rounding=ROUND_DOWN) * tick


def risk_scale(drawdown):
    return 0 if drawdown >= 0.02 - 1e-12 else (0.5 if drawdown >= 0.01 - 1e-12 else 1)


def size(c, ask, equity, gross, current=0, fraction=0.01, scale=1, cash=math.inf):
    if ask <= 0 or equity <= 0 or scale <= 0:
        return 0.0
    # Opening costs use the ask, not the mid; cash leaves a fee buffer.
    budget = max(0, min(equity * min(fraction, 0.05) * scale - current,
                        equity * 0.05 * scale - current,
                        equity * 0.15 * scale - gross, cash * 0.98))
    qty = floor_step(budget / (ask * c.multiplier), c.step)
    return min(qty, 1) if c.multiplier == 100 else qty


def deribit_size(c, ask, equity, gross, deribit_gross, cash, fraction=DERIBIT_ENTRY_FRACTION):
    """gross includes the US reserve; only Deribit premium consumes the 2% cap."""
    if ask <= 0:
        return 0.0
    room = max(0, equity * DERIBIT_MAX_GROSS - deribit_gross)
    return min(size(c, ask, equity, gross, fraction=fraction, cash=cash),
               floor_step(room / (ask * c.multiplier), c.step))


def deribit_slot_available(c, contracts):
    held = [pc for pc in contracts if pc.multiplier == 1]
    return (len(held) < DERIBIT_MAX_POSITIONS and
            not any(pc.underlying == c.underlying for pc in held))


class TransportError(RuntimeError):
    def __init__(self, status=None):
        self.status = status
        super().__init__(f"http_{status}" if status else "network_or_json_error")


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise TransportError(code)  # Never forward bearer credentials to another origin.


def request(url, key="", payload=None, method=None, headers=None):
    headers = {"Accept": "application/json", "User-Agent": "theta-meridian-options/1.0",
               **(headers or {})}
    if key:
        if urlsplit(url).scheme != "https":
            raise ValueError("Authenticated API requires HTTPS")
        headers["Authorization"] = "Bearer " + key
    if payload is not None:
        headers["Content-Type"] = "application/json"
    req = Request(url, data=None if payload is None else json.dumps(payload, allow_nan=False).encode(),
                  headers=headers, method=method or ("POST" if payload is not None else "GET"))
    try:
        with build_opener(NoRedirects()).open(req, timeout=20) as response:
            doc = json.load(response)
        if not isinstance(doc, dict) or "error" in doc:
            raise TransportError()
        return doc
    except HTTPError as exc:
        # Deliberately do not read or log API bodies, URLs, headers or credentials.
        raise TransportError(exc.code) from None
    except (URLError, TimeoutError, OSError, ValueError, HTTPException):
        raise TransportError() from None


def parse_anchor(html, underlying):
    """Read only p/uid from the embedded flat quote object; never execute JS."""
    match = re.search(r'\bquote:\{([^{}]*)\}', html)
    if not match:
        raise TransportError()
    # Tokenize fields rather than matching text inside quoted strings (u has commas).
    fields = {}
    token = re.compile(r'\s*([A-Za-z_][A-Za-z_0-9]*):("(?:[^"\\]|\\.)*"|[^,]+)(?:,|$)')
    offset = 0
    body = match.group(1)
    while offset < len(body):
        field = token.match(body, offset)
        if not field or field[1] in fields:
            raise TransportError()
        fields[field[1]] = field[2]
        offset = field.end()
    try:
        uid = json.loads(fields.get("uid", "null"))
    except ValueError:
        raise TransportError() from None
    price = number(fields.get("p"))
    if uid != underlying or price <= 0:
        raise TransportError()
    return price


def fetch_anchor(underlying):
    if underlying not in ANCHOR_URLS:
        raise TransportError()
    req = Request(ANCHOR_URLS[underlying], headers={"Accept": "text/html",
                  "User-Agent": "theta-meridian-options/1.0"}, method="GET")
    try:
        with build_opener(NoRedirects()).open(req, timeout=20) as response:
            html = response.read(4_000_001)
        if len(html) > 4_000_000:
            raise TransportError()
        return parse_anchor(html.decode("utf-8"), underlying)
    except HTTPError as exc:
        raise TransportError(exc.code) from None
    except (URLError, TimeoutError, OSError, ValueError, HTTPException):
        raise TransportError() from None


def anchor_fits(anchor, equity, gross, cash):
    """An estimate, not a market-order execution-price guarantee; retain fee buffer."""
    values = [number(v, -1) for v in (anchor, equity, gross, cash)]
    if min(values) < 0 or values[0] == 0 or values[1] == 0:
        return False
    price, equity, gross, cash = map(lambda v: Decimal(str(v)), values)
    cost = price * 100 * Decimal("0.06")
    return (cost <= equity * Decimal("0.05") and
            cost + gross <= equity * Decimal("0.15") and cost <= cash * Decimal("0.98"))


def near_anchor(c, anchor):
    anchor = number(anchor)
    return anchor > 0 and abs(Decimal(str(c.strike)) - Decimal(str(anchor))) <= Decimal(str(anchor)) * Decimal("0.03")


@dataclass(frozen=True)
class USCandidate:
    contract: Contract
    quote: Quote | None = None
    increment: str = "0.01"
    anchor: float = 0


class State:
    """Single-process lock and atomic, durable write-ahead order journal."""
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = open(str(self.path) + ".lock", "a")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if self.path.exists():
                self.data = json.loads(self.path.read_text())
                if (self.data.get("version") != 1 or type(self.data.get("seq")) is not int
                        or self.data["seq"] < 0):
                    raise ValueError("Invalid state; refusing to reset order sequence")
            else:
                self.data = {"version": 1, "seq": 0, "history": {}, "entries": {},
                             "fills": {}, "fill_cursor": 0, "paused": False}
            self.data.setdefault("cooldowns", {})  # Migrate existing v1 state in place.
        except Exception:
            self.lock.close()
            raise

    def close(self):
        self.lock.close()

    def save(self):
        fd, name = tempfile.mkstemp(prefix=self.path.name + ".", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w") as out:
                json.dump(self.data, out, allow_nan=False, separators=(",", ":"))
                out.flush()
                os.fsync(out.fileno())
            os.replace(name, self.path)
            directory = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def next_id(self, revision):
        revision = commit8(revision)
        self.data["seq"] += 1
        self.save()  # A crash may leave a gap, but never reuses a sequence.
        return f"mf1.{revision}.{self.data['seq']}"


@dataclass
class Config:
    base: str = "https://api.predicted.gg"
    deribit: str = DERIBIT
    start: datetime = instant(START)
    end: datetime = instant(END)
    symbols: tuple = ()
    underlyings: tuple = ("SPY", "QQQ", "AAPL")
    price_feed: str = ""
    references: dict | None = None

    @property
    def us_source(self):
        if self.price_feed:
            return "feed"
        if self.references:
            return "reference"
        return "anchor_market"

    @classmethod
    def env(cls):
        raw = os.environ.get("REFERENCE_PRICES", "")
        refs = json.loads(raw) if raw.startswith("{") else dict(
            pair.split("=", 1) for pair in raw.split(",") if pair)
        result = cls(base=os.environ.get("PREDICTED_API_URL", cls.base).rstrip("/"),
                     deribit=os.environ.get("DERIBIT_API_URL", DERIBIT).rstrip("/"),
                     start=instant(os.environ.get("RACE_START_UTC", START)),
                     end=instant(os.environ.get("RACE_END_UTC", END)),
                     symbols=tuple(s.strip() for s in os.environ.get("TRADE_SYMBOLS", "").split(",") if s.strip()),
                     underlyings=tuple(s.strip() for s in os.environ.get("US_UNDERLYINGS", "SPY,QQQ,AAPL").split(",") if s.strip()),
                     price_feed=os.environ.get("PRICE_FEED_URL", ""), references=refs)
        if result.end <= result.start:
            raise ValueError("Race end must follow race start")
        for symbol in result.symbols:
            contract(symbol)
        if not all(re.fullmatch(r"[A-Z]{1,6}", s) for s in result.underlyings):
            raise ValueError("Invalid US_UNDERLYINGS")
        return result


class Market:
    def __init__(self, config):
        self.config = config
        self.last_ticker = 0.0
        self.anchor_cache = {}
        self.candle_cache = {}
        self.dvol_cache = {}

    def anchor(self, underlying):
        cached = self.anchor_cache.get(underlying)
        if cached and time.monotonic() - cached[0] < ANCHOR_CACHE_SECONDS:
            result = cached[1]
        else:
            try:
                result = fetch_anchor(underlying)
            except TransportError as exc:
                result = exc
            self.anchor_cache[underlying] = (time.monotonic(), result)
        if isinstance(result, TransportError):
            raise TransportError(result.status)
        return result

    def ticker(self, symbol, now):
        delay = 1.05 - (time.monotonic() - self.last_ticker)
        if delay > 0:
            time.sleep(delay)
        self.last_ticker = time.monotonic()
        doc = request(self.config.deribit + "/ticker?" + urlencode({"instrument_name": symbol}))
        return parse_quote(doc["result"], now, True)

    def candles(self, underlying, now):
        cached = self.candle_cache.get(underlying)
        if cached and 0 <= now.timestamp() - cached[0] < 240:
            return cached[1]
        start_ms = int((now.timestamp() - 600 * 300) * 1000)
        end_ms = int(now.timestamp() * 1000)
        doc = request(self.config.deribit + "/get_tradingview_chart_data?" + urlencode({
            "instrument_name": underlying + "_USDC-PERPETUAL",
            "start_timestamp": start_ms, "end_timestamp": end_ms, "resolution": 5}))
        result = doc.get("result")
        if not isinstance(result, dict) or result.get("status") != "ok":
            raise TransportError()
        raw_closes = result.get("close", [])
        if not isinstance(raw_closes, list):
            raise TransportError()
        closes = [value for item in raw_closes if (value := number(item)) > 0]
        if not closes:
            raise TransportError()
        self.candle_cache[underlying] = (now.timestamp(), closes)
        return closes

    def dvol(self, underlying, now):
        """Public hourly DVOL close, with completion and freshness checked on cache hits."""
        if underlying not in {"BTC", "ETH"}:
            raise TransportError()
        stamp = now.timestamp()
        cached = self.dvol_cache.get(underlying)
        if cached and 0 <= stamp - cached[0] < (60 if isinstance(cached[1], TransportError) else 240):
            _, value, ended = cached
        else:
            try:
                doc = request(self.config.deribit + "/get_volatility_index_data?" + urlencode({
                    "currency": underlying, "start_timestamp": int((stamp - 4 * 3600) * 1000),
                    "end_timestamp": int(stamp * 1000), "resolution": 3600}))
                result = doc.get("result") if isinstance(doc, dict) else None
                rows = result.get("data") if isinstance(result, dict) else None
                if not isinstance(rows, list) or not rows:
                    raise TransportError()
                completed = []
                for row in rows:
                    if not isinstance(row, (list, tuple)) or len(row) != 5:
                        raise TransportError()
                    timestamp = number(row[0])
                    if timestamp <= 0:
                        raise TransportError()
                    if timestamp + 3600000 <= stamp * 1000:
                        completed.append((timestamp, row))
                if not completed:
                    raise TransportError()
                timestamp, row = max(completed, key=lambda item: item[0])
                if any(number(item) <= 0 for item in row[1:]):
                    raise TransportError()
                value, ended = number(row[4]) / 100, (timestamp + 3600000) / 1000
                if value <= 0 or stamp - ended > 2 * 3600:
                    raise TransportError()
            except TransportError as exc:
                value, ended = exc, 0
            self.dvol_cache[underlying] = (stamp, value, ended)
        if isinstance(value, TransportError):
            raise TransportError(value.status)
        if not 0 <= stamp - ended <= 2 * 3600:
            raise TransportError()
        return value

    def universe(self, now):
        if self.config.symbols:
            return [contract(s) for s in self.config.symbols if contract(s).multiplier == 1
                    and contract(s).expiry > self.config.end.date()]
        doc = request(self.config.deribit + "/get_book_summary_by_currency?currency=USDC&kind=option")
        groups = {}
        for row in doc.get("result", []):
            try:
                c = contract(row["instrument_name"])
            except (ValueError, KeyError):
                continue
            bid, ask = number(row.get("bid_price")), number(row.get("ask_price"))
            q = Quote(bid, ask, now.timestamp())
            index = number(row.get("underlying_price"))
            if (c.multiplier != 1 or c.expiry <= self.config.end.date() or index <= 0
                    or not q.usable(now) or not 0.85 <= c.strike / index <= 1.15):
                continue
            # Keep both directions and both coins. Jan expiries first, then spread/liquidity.
            rank = (c.expiry.year != 2027 or c.expiry.month != 1, q.spread,
                    abs(c.strike / index - 1), -number(row.get("open_interest")))
            groups.setdefault((c.underlying, c.kind), []).append((rank, c))
        return [c for rows in groups.values() for _, c in sorted(rows, key=lambda x: x[0])[:3]]

    def us_quote(self, symbol, now):
        if self.config.price_feed:
            url = self.config.price_feed.replace("{symbol}", urlquote(symbol, safe=""))
            try:
                body = request(url)
                doc = body.get(symbol, body)
                if isinstance(doc, dict):
                    q = parse_quote(doc, now)
                    if q.usable(now):
                        return Quote(q.bid, q.ask, q.timestamp, q.index, q.iv, q.delta, "feed")
            except TransportError:
                pass
        doc = (self.config.references or {}).get(symbol)
        if isinstance(doc, dict):
            q = parse_quote(doc, now)
            if q.usable(now):
                return Quote(q.bid, q.ask, q.timestamp, q.index, q.iv, q.delta, "reference")
        return None


def event(name, **fields):
    print(json.dumps({"utc": utcnow().isoformat(), "event": name, **fields}, allow_nan=False), flush=True)


class Bot:
    def __init__(self, config, state, revision, key, market=None, clock=utcnow):
        self.config, self.state = config, state
        self.revision, self.key = commit8(revision), key
        self.market = market or Market(config)
        self.clock = clock
        self.us_instrument_cache = {}

    def api(self, path, payload=None, method=None):
        return request(self.config.base + path, self.key, payload, method)

    def pages(self, path, query=None, instruments=False, max_pages=200):
        params = dict(query or {})
        params["limit"] = 500
        if not instruments:
            params.setdefault("after", 0)
        seen = set()
        for _ in range(max_pages):
            doc = self.api(path + "?" + urlencode(params))
            if not isinstance(doc.get("items"), list):
                raise ValueError("Invalid API page")
            yield from doc["items"]
            if not doc.get("has_more"):
                return
            cursor = doc.get("next_cursor")
            if cursor is None or str(cursor) in seen:
                raise ValueError("Non-advancing API pagination")
            seen.add(str(cursor))
            params["cursor" if instruments else "after"] = cursor
        raise ValueError("API pagination exceeded safety limit")

    def fills(self):
        data = self.state.data
        # /v1/fills has sequence pagination, NOT asset_class filtering. Filter locally.
        fresh = list(self.pages("/v1/fills", {"after": data["fill_cursor"]}))
        for fill in fresh:
            seq = int(fill["seq"])
            if seq <= data["fill_cursor"]:
                continue
            when = instant(fill["filled_at"])
            if self.config.start <= when <= self.config.end:
                data["fills"][fill["id"]] = {
                    "symbol": fill["symbol"], "asset_class": fill["asset_class"]}
            data["fill_cursor"] = seq
        self.state.save()
        rows = list(data["fills"].values())
        options = [f for f in rows if f["asset_class"] == "option"]
        if any(OCC.fullmatch(f["symbol"]) for f in options):
            data["us_fill_seen"] = True
            self.state.save()
        return len(options), sum(bool(OCC.fullmatch(f["symbol"])) for f in options), len(rows) - len(options)

    def us_session_attempts(self, now):
        attempts = self.state.data.get("us_attempts", {})
        if attempts.get("session") != now.astimezone(NY).date().isoformat():
            return {"session": now.astimezone(NY).date().isoformat(), "symbols": [], "last": 0}
        return attempts

    def us_attempt_ready(self, now):
        attempts = self.us_session_attempts(now)
        return (len(attempts["symbols"]) < US_ATTEMPTS_PER_SESSION and
                now.timestamp() - attempts["last"] >= US_ATTEMPT_INTERVAL)

    def us_market_allowed(self, c, anchor, now):
        """Recheck fill/position and conservative risk before initial POST or replay."""
        if (c.multiplier != 100 or c.kind != "C" or c.expiry <= self.config.end.date()
                or not near_anchor(c, anchor) or self.state.data.get("us_fill_seen")
                or not us_entry_window(now) or not self.config.start <= now <= self.config.end
                or (self.config.end - now).total_seconds() <= 3600
                or self.state.data["paused"] or self.state.data.get("entry_blocked")):
            return False
        try:
            _, us_fills, other_fills = self.fills()
            account = self.api("/v1/account")
            positions = self.api("/v1/positions")["items"]
        except (TransportError, ValueError, KeyError):
            return False
        if us_fills or other_fills or account.get("at_cost"):
            return False
        gross = 0
        for pos in positions:
            qty = number(pos.get("qty"))
            if not qty:
                continue
            if pos.get("asset_class") != "option" or qty < 0:
                return False
            pc = contract(pos["symbol"])
            if pc.multiplier == 100:
                return False
            mark = max(number(pos.get("mark_price")), number(pos.get("avg_cost")))
            if mark <= 0:
                return False
            gross += qty * mark * pc.multiplier
        equity = number(account.get("equity"))
        peak = max(equity, number(self.state.data.get("peak")))
        dd = 1 - equity / peak if peak > 0 else 1
        cash = min(number(account.get("cash")), number(account.get("buying_power")))
        return risk_scale(dd) == 1 and anchor_fits(anchor, equity, gross, cash)

    def deribit_cooldown_ready(self, c, now, replay_sent=None):
        last = self.state.data["cooldowns"].get(c.underlying)
        # Replaying the same journal is not a new entry. A later close still blocks it.
        return (last is None or last == replay_sent or
                now.timestamp() - number(last) >= DERIBIT_COOLDOWN_SECONDS)

    def deribit_volatility_allowed(self, c, closes, now):
        """Fail closed on unavailable RV/DVOL; callers must have a directional signal."""
        realized = realized_volatility(closes)
        if realized is None:
            return False
        try:
            implied = number(self.market.dvol(c.underlying, now))
        except TransportError:
            return False
        return implied > 0 and realized >= 0.85 * implied

    def deribit_entry_allowed(self, c, qty, ask, now, purpose, replay_sent=None):
        """Fresh send/replay checks; participation probes cannot bypass these caps."""
        data = self.state.data
        if (data["paused"] or data.get("entry_blocked") or
                not self.deribit_cooldown_ready(c, now, replay_sent)):
            return False
        try:
            account = self.api("/v1/account")
            positions = self.api("/v1/positions")["items"]
            contracts = []
            gross = deribit_gross = 0
            for pos in positions:
                pq = number(pos.get("qty"))
                if not pq:
                    continue
                if pos.get("asset_class") != "option" or pq < 0:
                    return False
                pc = contract(pos["symbol"])
                mark = max(number(pos.get("mark_price")), number(pos.get("avg_cost")))
                if mark <= 0:
                    return False
                contracts.append(pc)
                value = pq * mark * pc.multiplier
                gross += value
                if pc.multiplier == 1:
                    deribit_gross += value
        except (TransportError, ValueError, KeyError):
            return False
        if not deribit_slot_available(c, contracts):
            return False
        equity = number(account.get("equity"))
        peak = max(equity, number(data.get("peak")))
        dd = 1 - equity / peak if peak > 0 else 1
        cash = min(number(account.get("cash")), number(account.get("buying_power")))
        reserved = 0 if data.get("us_fill_seen") else equity * 0.05
        fraction = DERIBIT_ENTRY_FRACTION if purpose == "momentum" else 0.001
        allowed = deribit_size(c, ask, equity, gross + reserved, deribit_gross, cash, fraction)
        return (risk_scale(dd) == 1 and not account.get("at_cost") and
                0 < qty <= allowed)

    def reconcile(self, now):
        pending = self.state.data.get("pending")
        if not pending:
            return True
        body = pending["body"]
        rows = list(self.pages("/v1/orders", {"client_order_id": body["client_order_id"]}))
        if len(rows) != 1:
            # Recover a crash before POST using exactly the same idempotency key/body.
            # Market participation rechecks risk/time, not a nonexistent option quote.
            c = contract(body["symbol"])
            if not rows and self.config.start <= now <= self.config.end:
                eligible = c.multiplier == 1 or nyse_open(now)
                market_buy = body["side"] == "buy" and body["type"] == "market"
                if market_buy:
                    try:
                        anchor = self.market.anchor(c.underlying)
                    except TransportError:
                        anchor = 0
                    eligible = (pending["purpose"] == "us_grid" and number(body["qty"]) == 1
                                and now.timestamp() - pending["sent"] <= 120
                                and self.us_market_allowed(c, anchor, now))
                elif body["side"] == "buy":
                    try:
                        q = self.market.us_quote(c.symbol, now) if c.multiplier == 100 else self.market.ticker(c.symbol, now)
                    except TransportError:
                        q = None
                    eligible = (eligible and not self.state.data["paused"] and
                                not self.state.data.get("entry_blocked") and
                                q is not None and q.usable(self.clock(),
                                    DERIBIT_ENTRY_MAX_SPREAD if c.multiplier == 1 else MAX_SPREAD) and
                                now.timestamp() - pending["sent"] <= 120)
                    if eligible:
                        account = self.api("/v1/account")
                        equity = number(account.get("equity"))
                        positions = self.api("/v1/positions")["items"]
                        gross = 0
                        for pos in positions:
                            pc = contract(pos["symbol"])
                            pq = number(pos.get("qty"))
                            if (pos.get("asset_class") != "option" or pq < 0 or
                                    (pq and pc.symbol == c.symbol)):
                                eligible = False
                            gross += abs(pq) * max(number(pos.get("mark_price")), number(pos.get("avg_cost"))) * pc.multiplier
                        peak = max(equity, number(self.state.data.get("peak")))
                        dd = 1 - equity / peak if peak > 0 else 1
                        cash = min(number(account.get("cash")), number(account.get("buying_power")))
                        allowed = size(c, number(body.get("limit_price")), equity, gross,
                                       fraction=0.05, cash=cash)
                        eligible = (eligible and risk_scale(dd) == 1 and
                                    allowed >= number(body["qty"]) and not account.get("at_cost"))
                        if c.multiplier == 1 and q is not None:
                            history = self.state.data["history"].get(c.symbol, [])
                            conviction = (signal(history, q, c, self.clock()) if pending["purpose"] == "momentum"
                                          else signal_ready(history, q, self.clock()))
                            if conviction and pending["purpose"] == "momentum":
                                try:
                                    closes = self.market.candles(c.underlying, self.clock())
                                except TransportError:
                                    closes = None
                                if not self.deribit_volatility_allowed(c, closes, self.clock()):
                                    conviction = 0
                            eligible = (eligible and conviction and self.deribit_entry_allowed(
                                c, number(body["qty"]), max(q.ask, number(body.get("limit_price"))),
                                self.clock(), pending["purpose"], pending["sent"]))
                now = self.clock()
                eligible = (eligible and self.config.start <= now <= self.config.end
                            and (c.multiplier == 1 or nyse_open(now)))
                if body["side"] == "buy":
                    eligible = (eligible and (self.config.end - now).total_seconds() > 3600 and
                                (c.multiplier == 1 or now.astimezone(NY).time().replace(tzinfo=None) < daytime(15, 35)))
                if eligible:
                    if market_buy:
                        event("us_grid_attempt", source="anchor_market", symbol=c.symbol,
                              client_order_id=body["client_order_id"], retransmit=True)
                    try:
                        self.api("/v1/orders", body)
                    except TransportError as exc:
                        self.order_refused(pending, exc)
                        return False
                    # A retransmit is not evidence of acceptance; verify the exact target.
                    self.api("/v1/orders?" + urlencode({"client_order_id": body["client_order_id"]}))
            event("order_unresolved", client_order_id=body["client_order_id"],
                  action="await_readback_or_operator_recovery")
            return False
        order = rows[0]
        for field in ("client_order_id", "symbol", "asset_class", "side", "type", "time_in_force"):
            if order.get(field) != body[field]:
                raise ValueError("Order readback mismatch")
        if order.get("status") not in TERMINAL:
            if (now.timestamp() - pending["sent"] >= 120 or
                    (body["side"] == "buy" and self.state.data.get("entry_blocked"))):
                self.api("/v1/orders/" + urlquote(order["id"], safe=""), method="DELETE")
                # Cancellation is delayed: read it back, then wait for a terminal state.
                self.api("/v1/orders/" + urlquote(order["id"], safe=""))
            return False
        if number(order.get("filled_qty")) > 0:
            if OCC.fullmatch(body["symbol"]):
                # Order readback is fill evidence even while /fills or positions lag.
                self.state.data["us_fill_seen"] = True
            if body["side"] == "buy":
                entry = self.state.data["entries"].setdefault(body["symbol"], {})
                entry.update(purpose=pending["purpose"], time=pending["sent"])
                entry.setdefault("peak_pnl", 0)  # Partial buys may already have an armed peak.
            c = contract(body["symbol"])
            if c.multiplier == 1:
                self.state.data["cooldowns"][c.underlying] = self.clock().timestamp()
            # Keep close metadata until the position endpoint confirms flatness.
        if pending["purpose"] == "us_grid":
            event("us_grid_result", source=pending.get("source", "feed"), symbol=body["symbol"],
                  client_order_id=body["client_order_id"], status=order["status"],
                  filled_qty=order.get("filled_qty", "0"))
        del self.state.data["pending"]
        self.state.save()
        return True

    def order_refused(self, pending, exc):
        body = pending["body"]
        if exc.status in {400, 401, 403, 404, 422}:
            # Clear only after exact-ID readback proves a definitive refusal absent.
            rows = list(self.pages("/v1/orders", {"client_order_id": body["client_order_id"]}))
            if not rows:
                self.state.data.pop("pending", None)
                self.state.save()
        event("us_grid_result" if pending["purpose"] == "us_grid" else "order_error",
              source=pending.get("source", "live"), symbol=body["symbol"],
              client_order_id=body["client_order_id"], error=str(exc), status="refused_or_unresolved")

    def submit(self, c, side, qty, q, now, purpose, increment="0.01", anchor=0):
        now = self.clock()  # Requests/discovery can cross session or quote-age boundaries.
        if self.state.data.get("pending"):
            return False
        if side not in ("buy", "sell") or qty <= 0 or not self.config.start <= now <= self.config.end:
            return False
        if c.multiplier == 100 and not nyse_open(now):
            return False
        if (c.multiplier == 100 and side == "buy" and
                now.astimezone(NY).time().replace(tzinfo=None) >= daytime(15, 35)):
            return False  # Leave time for the five-minute roundtrip before the buffer closes.
        market_buy = side == "buy" and q is None and purpose == "us_grid" and c.multiplier == 100
        entry_spread = DERIBIT_ENTRY_MAX_SPREAD if c.multiplier == 1 else MAX_SPREAD
        if market_buy and (qty != 1 or not self.us_market_allowed(c, anchor, now)):
            return False
        if side == "buy" and not market_buy and (q is None or not q.usable(now, entry_spread)):
            return False
        if side == "buy" and c.expiry <= self.config.end.date():
            return False
        if side == "buy" and (qty < c.step or (c.multiplier == 100 and qty > 1)
                              or abs(qty - floor_step(qty, c.step)) > 1e-9):
            return False
        if side == "buy" and c.multiplier == 1 and (q is None or not self.deribit_entry_allowed(
                c, qty, q.ask, now, purpose)):
            return False
        now = self.clock()
        if (not self.config.start <= now <= self.config.end or
                (c.multiplier == 100 and not nyse_open(now)) or
                (side == "buy" and c.multiplier == 100 and not us_entry_window(now)) or
                (side == "buy" and (self.config.end - now).total_seconds() <= 3600) or
                (side == "buy" and q is not None and not q.usable(now, entry_spread))):
            return False
        if purpose == "us_grid" and (not self.us_attempt_ready(now) or
                                     c.symbol in self.us_session_attempts(now)["symbols"]):
            return False
        body = {"client_order_id": self.state.next_id(self.revision), "symbol": c.symbol,
                "asset_class": "option", "side": side, "type": "market", "qty": format(Decimal(str(qty)), "f"),
                "time_in_force": "day", "extended_hours": False,
                "position_effect": "open" if side == "buy" else "close"}
        if side == "buy" and not market_buy:
            # A marketable limit bounds premium/slippage even if the quote moves in flight.
            limit = buy_limit(c, q, increment)
            if limit <= 0:
                return False
            body.update(type="limit", limit_price=format(limit, "f"))
        source = "anchor_market" if market_buy else (q.source if q else "live")
        self.state.data["pending"] = {"body": body, "sent": now.timestamp(), "purpose": purpose,
                                      "source": source, "anchor": anchor}
        if purpose == "us_grid":
            attempts = self.us_session_attempts(now)
            attempts["symbols"].append(c.symbol)
            attempts["last"] = now.timestamp()
            self.state.data["us_attempts"] = attempts
        if purpose == "micro":
            self.state.data["last_micro"] = now.timestamp()
        if c.multiplier == 1:
            # Reserve the cooldown durably even if the POST outcome is ambiguous.
            self.state.data["cooldowns"][c.underlying] = now.timestamp()
        self.state.save()  # Persist before sending, including an ambiguous network outcome.
        if purpose == "us_grid":
            event("us_grid_attempt", source=source, symbol=c.symbol, qty=body["qty"],
                  type=body["type"], client_order_id=body["client_order_id"],
                  estimate=anchor * 100 * 0.06 if market_buy else None, retransmit=False)
        try:
            self.api("/v1/orders", body)
        except TransportError as exc:
            self.order_refused(self.state.data["pending"], exc)
            return False
        verified = list(self.pages("/v1/orders", {"client_order_id": body["client_order_id"]}))
        if len(verified) != 1 or verified[0].get("client_order_id") != body["client_order_id"]:
            raise ValueError("Order acceptance not verified")
        event("order_verified", symbol=c.symbol, side=side, qty=body["qty"],
              client_order_id=body["client_order_id"], status=verified[0]["status"], purpose=purpose)
        if purpose == "us_grid":
            event("us_grid_result", source=source, symbol=c.symbol,
                  client_order_id=body["client_order_id"], status=verified[0]["status"])
        return True

    def us_rows(self, underlying):
        cached = self.us_instrument_cache.get(underlying)
        if cached and time.monotonic() - cached[0] < 300:
            return cached[1]
        try:
            # Read every listing page (expired contracts come first); no per-OCC lookups.
            rows = list(self.pages("/v1/instruments", {"asset_class": "option",
                              "underlying": underlying}, True, max_pages=40))
        except (TransportError, ValueError):
            rows = []
            event("us_grid_pending", reason="instruments_unavailable", underlying=underlying)
        self.us_instrument_cache[underlying] = (time.monotonic(), rows)
        return rows

    @staticmethod
    def us_rank(c, anchor):
        monthly = c.expiry.weekday() == 4 and 15 <= c.expiry.day <= 21
        return (not monthly, c.expiry, abs(c.strike / anchor - 1) if anchor else 0, c.symbol)

    def discover_us(self, now):
        quoted, groups = [], []
        attempted = set(self.us_session_attempts(now)["symbols"])
        quote_checks = 0
        for underlying in self.config.underlyings:
            if self.config.symbols and not any(contract(s).underlying == underlying
                                               and contract(s).multiplier == 100 for s in self.config.symbols):
                continue
            eligible = []
            for row in self.us_rows(underlying):
                symbol = row.get("symbol", "")
                if (row.get("asset_class") != "option" or row.get("status") != "active"
                        or not row.get("tradable") or row.get("close_only") or not OCC.fullmatch(symbol)
                        or symbol in attempted):
                    continue
                try:
                    c = contract(symbol)
                except ValueError:
                    continue
                if (c.underlying != underlying or c.kind != "C" or c.expiry <= self.config.end.date()
                        or (self.config.symbols and symbol not in self.config.symbols)):
                    continue
                eligible.append((row, c))
            if not eligible:
                continue
            groups.append((underlying, eligible))
            refs = self.config.references or {}
            anchor = number(refs.get(underlying))
            if self.config.price_feed and not anchor:
                try:
                    body = request(self.config.price_feed.replace("{symbol}", urlquote(underlying, safe="")))
                    doc = body.get(underlying, body)
                    if isinstance(doc, dict):
                        anchor = number(doc.get("price", doc.get("mid", doc.get("index_price"))))
                except TransportError:
                    pass
            eligible.sort(key=lambda item: self.us_rank(item[1], anchor))
            for row, c in eligible:
                if not self.config.price_feed and not isinstance(refs.get(c.symbol), dict):
                    continue
                if quote_checks >= 12 or (anchor and not near_anchor(c, anchor)):
                    continue
                quote_checks += 1
                try:
                    q = self.market.us_quote(c.symbol, self.clock())
                except TransportError:
                    continue
                if not q or not q.usable(self.clock()):
                    continue
                index = q.index or anchor
                if near_anchor(c, index):
                    quoted.append(USCandidate(c, q, row["price_increment"]))
        if quoted:
            # Prefer any executable user quote to quote-free participation, across roots.
            return sorted(quoted, key=lambda candidate: (candidate.quote.source != "feed",
                          candidate.quote.ask, candidate.quote.spread))
        candidates = []
        for underlying, eligible in groups:
            try:
                anchor = self.market.anchor(underlying)
            except TransportError:
                event("us_grid_pending", source="anchor_market", underlying=underlying,
                      reason="anchor_unavailable")
                return []
            eligible = [(row, c) for row, c in eligible if near_anchor(c, anchor)]
            eligible.sort(key=lambda item: self.us_rank(item[1], anchor))
            candidates.extend(USCandidate(c, anchor=anchor) for _, c in eligible[:3])
        return candidates

    def cycle(self, now=None):
        now = now or self.clock()
        data = self.state.data
        account = self.api("/v1/account")
        identity = [account["agent_id"], self.config.start.isoformat(), self.config.end.isoformat()]
        if data.get("identity", identity) != identity:
            raise ValueError("State belongs to a different agent or race window")
        data["identity"] = identity
        equity = number(account.get("equity"))
        if equity <= 0:
            raise ValueError("Non-positive or unavailable equity")
        data["peak"] = max(number(data.get("peak")), equity)
        dd = max(0, 1 - equity / data["peak"])
        scale = risk_scale(dd)
        if scale == 0:
            data["paused"] = True
        data["entry_blocked"] = (scale < 1 or data["paused"] or
                                 (self.config.end - now).total_seconds() <= 3600)
        self.state.save()  # Persist the hard stop even if fills/positions feeds fail.
        ready = self.reconcile(self.clock())
        positions = self.api("/v1/positions")["items"]
        fills_ready = True
        try:
            window_fills, us_fills, other_fills = self.fills()
        except (TransportError, ValueError, KeyError):
            fills_ready = False
            rows = list(data["fills"].values())
            window_fills = sum(f["asset_class"] == "option" for f in rows)
            us_fills = sum(f["asset_class"] == "option" and bool(OCC.fullmatch(f["symbol"])) for f in rows)
            other_fills = len(rows) - window_fills
            event("fills_unavailable", action="risk_exits_only")
        held = {}
        gross = premium_gross = deribit_gross = 0
        for row in positions:
            if row.get("asset_class") != "option":
                if number(row.get("qty")) != 0:
                    raise ValueError("Out-of-class holding; manual intervention required")
                continue
            c = contract(row["symbol"])
            qty = number(row["qty"])
            if qty < 0:
                raise ValueError("Unexpected short option; manual intervention required")
            mark = number(row.get("mark_price")) or number(row.get("avg_cost"))
            if qty and mark <= 0:
                raise ValueError("Unvalued option position")
            if qty:
                held[c.symbol] = (c, row, mark * qty * c.multiplier)
                gross += mark * qty * c.multiplier
                premium = max(mark, number(row.get("avg_cost"))) * qty * c.multiplier
                premium_gross += premium
                if c.multiplier == 1:
                    deribit_gross += premium
        for symbol in list(data["entries"]):
            if symbol not in held and ready:
                c = contract(symbol)
                if c.multiplier == 1:
                    # Includes externally closed positions observed after a restart.
                    data["cooldowns"][c.underlying] = self.clock().timestamp()
                del data["entries"][symbol]
        if scale == 0.5 and "half_target" not in data:
            data["half_target"] = gross / 2
        elif scale == 1:
            data.pop("half_target", None)
        target = min(equity * 0.15 * scale, data.get("half_target", math.inf))
        observed = self.clock()
        flatten = data["paused"] or other_fills > 0 or (self.config.end - observed).total_seconds() <= 3600
        us_exit_pending = False
        for symbol, (c, pos, value) in held.items():
            if c.multiplier != 100 or not nyse_open(observed):
                continue
            entry = data["entries"].get(symbol, {})
            cost, mark = number(pos.get("avg_cost")), number(pos.get("mark_price"))
            pnl = mark / cost - 1 if cost > 0 and mark > 0 else 0
            age = observed.timestamp() - number(entry.get("time"), observed.timestamp())
            if (flatten or pnl >= 0.18 or pnl <= -0.12 or
                    (entry.get("purpose") in {"micro", "us_grid"} and age >= 300) or
                    observed.astimezone(NY).time().replace(tzinfo=None) >= daytime(15, 40) or
                    gross > target + 0.01 or value > equity * 0.05 * scale + 0.01):
                us_exit_pending = True
                break
        # Do not let Deribit latency consume the US closing window. Venue marks
        # still update every peak while US exits or a pending order take priority.
        fetch_deribit = (ready and self.config.start <= observed <= self.config.end and
                         not us_exit_pending)
        risk_metrics = {}
        for symbol, (c, pos, _) in held.items():
            observed = self.clock()
            try:
                # US closes never depend on an external US quote or anchor request.
                q = self.market.ticker(symbol, observed) if c.multiplier == 1 and fetch_deribit else None
            except TransportError:
                q = None
            cost = number(pos.get("avg_cost"))
            mark = q.bid if q and q.usable(self.clock(), 0.10) else number(pos.get("mark_price"))
            valid_pnl = cost > 0 and mark > 0
            pnl = mark / cost - 1 if valid_pnl else 0
            entry = data["entries"].setdefault(symbol, {"time": observed.timestamp()})
            entry.setdefault("time", observed.timestamp())
            if valid_pnl:
                entry["peak_pnl"] = max(number(entry.get("peak_pnl")), pnl)
            risk_metrics[symbol] = (q, pnl, valid_pnl)
        self.state.save()
        event("cycle", nyse_open=nyse_open(now, regular=True), us_order_window=nyse_open(now),
              equity=equity, drawdown_pct=round(dd * 100, 6),
              open_option_positions=[{"symbol": s, "qty": r[1]["qty"]} for s, r in held.items()],
              window_fills=window_fills, us_option_fills=us_fills, out_of_class_fills=other_fills,
              paused=data["paused"], pending=bool(data.get("pending")))
        now = self.clock()
        if not ready or not self.config.start <= now <= self.config.end:
            return
        # Serialize orders. Any unmanaged open option order blocks execution, including closes.
        if any(o.get("asset_class") == "option" for o in self.pages("/v1/orders", {"status": "open"})):
            event("unmanaged_open_option_order")
            return
        target = min(equity * 0.15 * scale, data.get("half_target", math.inf))
        flatten = data["paused"] or other_fills > 0 or (self.config.end - now).total_seconds() <= 3600
        deribit_held = [s for s, (c, _, _) in held.items() if c.multiplier == 1]
        counts = {}
        for symbol in deribit_held:
            root = held[symbol][0].underlying
            counts[root] = counts.get(root, 0) + 1
        excess = [s for s in deribit_held if counts[held[s][0].underlying] > 1]
        if not excess and len(deribit_held) > DERIBIT_MAX_POSITIONS:
            excess = deribit_held
        # Keep US mandatory exits ahead of concentration cleanup; only reorder Deribit.
        worst = min(excess, key=lambda s: (risk_metrics[s][1], s)) if excess else None
        exit_order = ([s for s in held if held[s][0].multiplier == 100] +
                      ([worst] if worst else []) + [s for s in deribit_held if s != worst])
        for symbol in exit_order:
            c, pos, value = held[symbol]
            if c.multiplier == 100 and not nyse_open(now):
                continue
            qty = number(pos["qty"])
            entry = data["entries"].get(symbol, {})
            q, pnl, valid_pnl = risk_metrics[symbol]
            age = now.timestamp() - number(entry.get("time"), now.timestamp())
            local = now.astimezone(NY)
            timed_exit = entry.get("purpose") in {"micro", "us_grid"} and age >= 300
            overnight = c.multiplier == 100 and local.time().replace(tzinfo=None) >= daytime(15, 40)
            reduce_qty = 0
            if c.multiplier == 1:
                peak_pnl = number(entry.get("peak_pnl"))
                trailing = peak_pnl >= 0.20 - 1e-12 and pnl <= peak_pnl - 0.07 + 1e-12
                premium_exit = (valid_pnl and (pnl >= 0.40 - 1e-12 or pnl <= -0.14 + 1e-12 or
                                              trailing)) or age >= 86400
            else:
                premium_exit = pnl >= 0.18 or pnl <= -0.12
            if flatten or premium_exit or timed_exit or overnight or symbol == worst:
                reduce_qty = qty
            elif c.multiplier == 1 and deribit_gross > equity * DERIBIT_MAX_GROSS * scale + 0.01:
                premium = max(number(pos.get("mark_price")), number(pos.get("avg_cost")))
                units = math.ceil((deribit_gross - equity * DERIBIT_MAX_GROSS * scale) /
                                  premium / c.step - 1e-12) * c.step
                reduce_qty = min(qty, round(units, 8))
            elif gross > target + 0.01 or value > equity * 0.05 * scale + 0.01:
                excess = max(gross - target, value - equity * 0.05 * scale)
                units = math.ceil(excess / (value / qty) / c.step - 1e-12) * c.step
                reduce_qty = min(qty, round(units, 8))
            if reduce_qty > 0:
                self.submit(c, "sell", reduce_qty, q, now, "risk_close")
                return
        if flatten or scale < 1 or other_fills or account.get("at_cost") or not fills_ready:
            return
        cash = min(number(account.get("cash")), number(account.get("buying_power")))
        if (us_entry_window(now) and self.us_attempt_ready(now)
                and not us_fills and not data.get("us_fill_seen")
                and not any(c.multiplier == 100 for c, _, _ in held.values())):
            for candidate in self.discover_us(now):
                c, q = candidate.contract, candidate.quote
                affordable = (size(c, q.ask, equity, premium_gross, fraction=0.05, cash=cash) >= 1
                              if q else anchor_fits(candidate.anchor, equity, premium_gross, cash))
                if affordable:
                    self.submit(c, "buy", 1, q, now, "us_grid", candidate.increment, candidate.anchor)
                    return
            event("us_grid_pending", reason="no_affordable_quote_or_anchor_contract")
        if now.timestamp() - number(data.get("universe_at")) >= 3600:
            data["universe"] = [c.symbol for c in self.market.universe(self.clock())]
            data["universe_at"] = now.timestamp()
        selected = [contract(s) for s in data.get("universe", [])]
        warm = now.timestamp() - self.config.start.timestamp() >= 900
        micro_due = (warm and window_fills < 12 and
                     now.timestamp() - number(data.get("last_micro")) >= 1800)
        choices = []
        for c in selected:
            try:
                q = self.market.ticker(c.symbol, self.clock())
            except TransportError:
                continue
            now = self.clock()
            if q.index <= 0 or q.iv <= 0:
                continue
            history = data["history"].setdefault(c.symbol, [])
            if history and now.timestamp() - history[-1][0] > 300:
                history.clear()
            if not history or now.timestamp() - history[-1][0] >= 45:
                history.append([now.timestamp(), q.mid, q.index, q.iv])
                history[:] = history[-64:]
            if (not q.usable(now, DERIBIT_ENTRY_MAX_SPREAD) or
                    not 0.25 <= abs(q.delta) <= 0.75):
                continue
            if (not deribit_slot_available(c, [pc for pc, _, _ in held.values()]) or
                    not self.deribit_cooldown_ready(c, now)):
                continue
            try:
                closes = self.market.candles(c.underlying, now)
            except TransportError:
                closes = None
            action = (breakout_signal(closes, q, c, now) if closes is not None and len(closes) >= 289
                      else signal(history, q, c, now))
            if action and not self.deribit_volatility_allowed(c, closes, now):
                action = 0  # Do not retry a different directional signal after a rejected gate.
            stable_iv = signal_ready(history, q, now)
            # Preserve five equity points for the mandatory one-contract US leg.
            reserved_gross = premium_gross + (equity * 0.05 if not us_fills else 0)
            budget_qty = deribit_size(c, q.ask, equity, reserved_gross, deribit_gross, cash,
                                      fraction=DERIBIT_ENTRY_FRACTION if action else 0.001)
            if action and budget_qty >= c.step:
                choices.append((0, q.spread, c, q, budget_qty, "momentum"))
            elif micro_due and stable_iv and budget_qty >= c.step:
                choices.append((1, q.spread, c, q, c.step, "micro"))
        self.state.save()
        if choices:
            _, _, c, q, qty, purpose = min(choices, key=lambda x: (x[0], x[1]))
            info = self.api("/v1/instruments/" + urlquote(c.symbol, safe=""))
            if (info.get("asset_class") == "option" and info.get("status") == "active"
                    and info.get("tradable") and not info.get("close_only")):
                self.submit(c, "buy", qty, q, now, purpose, info["price_increment"])


def public_check(config):
    """Read-only network probe with no predicted.gg access or credential loading."""
    market = Market(config)
    selected = market.universe(utcnow())
    result = []
    for c in selected:
        now = utcnow()
        q = market.ticker(c.symbol, now)
        result.append({"symbol": c.symbol, "expiry": c.expiry.isoformat(), "bid": q.bid, "ask": q.ask,
                       "spread_pct": round(q.spread * 100, 5) if math.isfinite(q.spread) else None,
                       "index": q.index, "delta": q.delta, "mark_iv": q.iv,
                       "usable": q.usable(now), "signal": signal([], q, c, now),
                       "signal_state": "warming_up_live_ticks"})
    print(json.dumps({"mode": "public_data_only_no_orders", "utc": utcnow().isoformat(),
                      "contracts": result}, indent=2, allow_nan=False))
    return 0 if all(any(r["symbol"].startswith(root + "_USDC-") and r["usable"]
                        and r["expiry"].startswith("2027-01") for r in result)
                    for root in ("BTC", "ETH")) else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--public-check", action="store_true")
    args = parser.parse_args()
    config = Config.env()
    if args.public_check:
        return public_check(config)
    revision = commit8(os.environ.get("RACE_COMMIT8"))
    key = os.environ.get("CT_API_KEY", "")
    if not key:
        raise ValueError("CT_API_KEY is required for live mode; use --public-check for read-only data")
    event("us_quote_source", source=config.us_source)
    poll = number(os.environ.get("POLL_INTERVAL_SEC", "60"))
    if poll < 10:
        raise ValueError("POLL_INTERVAL_SEC must be at least 10")
    state = State(os.environ.get("BOT_STATE_PATH", ".bot-state/theta-meridian.json"))
    bot = Bot(config, state, revision, key)
    try:
        while True:
            try:
                bot.cycle()
            except Exception as exc:
                # Exception messages may contain untrusted URLs or bodies; log only the type.
                event("cycle_error", error=type(exc).__name__)
                if os.environ.get("ONCE") == "1":
                    return 1
            if os.environ.get("ONCE") == "1":
                return 0
            time.sleep(poll)
    finally:
        state.close()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError, TransportError) as exc:
        event("startup_error", error=type(exc).__name__)
        raise SystemExit(1)
