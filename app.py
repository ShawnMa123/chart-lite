from __future__ import annotations

import asyncio
import gzip
import hashlib
import hmac
import json
import logging
import os
import random
import secrets
import sqlite3
import time
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("chart-lite")


def _parse_hours(raw: str) -> tuple[int, ...]:
    hours: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            h = int(part)
        except ValueError:
            continue
        if 0 <= h <= 23:
            hours.add(h)
    return tuple(sorted(hours))


BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = Path(os.environ.get("DATA_DIR", BASE_DIR / "data"))
DB_PATH = DATA_DIR / "chart.db"
CACHE_VERSION = 2  # bump when the fetched history window changes

REFRESH_TZ = os.environ.get("REFRESH_TZ", "Asia/Hong_Kong")
REFRESH_HOURS = _parse_hours(os.environ.get("REFRESH_HOURS", "6,18"))
FORCE_REFRESH_COOLDOWN = int(os.environ.get("FORCE_REFRESH_COOLDOWN", "300"))
FORCE_REFRESH_WINDOW = int(os.environ.get("FORCE_REFRESH_WINDOW", "600"))
FORCE_REFRESH_MAX_GLOBAL = int(os.environ.get("FORCE_REFRESH_MAX_GLOBAL", "10"))
YAHOO_MIN_DELAY = float(os.environ.get("YAHOO_MIN_DELAY", "1.5"))
YAHOO_MAX_DELAY = float(os.environ.get("YAHOO_MAX_DELAY", "2.5"))
YAHOO_429_COOLDOWN = int(os.environ.get("YAHOO_429_COOLDOWN", "1800"))
API_RATE_LIMIT_PER_MIN = int(os.environ.get("API_RATE_LIMIT_PER_MIN", "120"))

AUTH_PASSWORD = os.environ.get("AUTH_PASSWORD", "")
AUTH_SECRET = os.environ.get("AUTH_SECRET", "")
AUTH_COOKIE_DAYS = max(1, int(os.environ.get("AUTH_COOKIE_DAYS", "90")))
ENABLE_DOCS = os.environ.get("ENABLE_DOCS", "").lower() in ("1", "true", "yes")
AUTH_COOKIE_NAME = "chartlite_session"
LOGIN_MAX_FAILURES = 8
LOGIN_FAILURE_WINDOW = 300
LOGIN_LOCK_SECONDS = 900

SYMBOLS: dict[str, dict[str, Any]] = {
    "QQQ": {"name": "Invesco QQQ Trust", "kind": "ETF", "label": "QQQ", "group": "ETF", "precision": 2},
    "QQQM": {"name": "Invesco Nasdaq 100 ETF", "kind": "ETF", "label": "QQQM", "group": "ETF", "precision": 2},
    "VOO": {"name": "Vanguard S&P 500 ETF", "kind": "ETF", "label": "VOO", "group": "ETF", "precision": 2},
    "SGOV": {"name": "iShares 0-3 Month Treasury Bond ETF", "kind": "ETF", "label": "SGOV", "group": "ETF", "precision": 2},
    "^GSPC": {"name": "S&P 500", "kind": "Index", "label": "S&P 500", "group": "指数", "precision": 2},
    "^NDX": {"name": "Nasdaq-100", "kind": "Index", "label": "NDX", "group": "指数", "precision": 2},
    "^IXIC": {"name": "Nasdaq Composite", "kind": "Index", "label": "IXIC", "group": "指数", "precision": 2},
    "^DJI": {"name": "Dow Jones Industrial Average", "kind": "Index", "label": "DJI", "group": "指数", "precision": 2},
    "^RUT": {"name": "Russell 2000", "kind": "Index", "label": "RUT", "group": "指数", "precision": 2},
    "^VIX": {"name": "CBOE Volatility Index", "kind": "Index", "label": "VIX", "group": "宏观", "precision": 2},
    "^TNX": {"name": "US 10-Year Treasury Yield", "kind": "Index", "label": "TNX", "group": "宏观", "precision": 3},
    "DX-Y.NYB": {"name": "US Dollar Index (ICE)", "kind": "Index", "label": "DXY", "group": "宏观", "precision": 3},
    "TLT": {"name": "iShares 20+ Year Treasury Bond ETF", "kind": "ETF", "label": "TLT", "group": "宏观", "precision": 2},
    "GC=F": {"name": "Gold Futures (COMEX)", "kind": "Futures", "label": "GOLD", "group": "贵金属", "precision": 2},
    "SI=F": {"name": "Silver Futures (COMEX)", "kind": "Futures", "label": "SILVER", "group": "贵金属", "precision": 3},
    "BTC-USD": {"name": "Bitcoin", "kind": "Crypto", "label": "BTC", "group": "加密", "precision": 2},
    "ETH-USD": {"name": "Ethereum", "kind": "Crypto", "label": "ETH", "group": "加密", "precision": 2},
    "ETC-USD": {"name": "Ethereum Classic", "kind": "Crypto", "label": "ETC", "group": "加密", "precision": 3},
}
INTERVALS = ("1d", "1wk")
INTERVAL_SET = set(INTERVALS)
YAHOO_HOSTS = ("https://query1.finance.yahoo.com", "https://query2.finance.yahoo.com")


@dataclass
class CacheEntry:
    bars: list[dict[str, Any]]
    quote: dict[str, Any] | None
    fetched_at: int
    version: int = CACHE_VERSION
    json_bytes: bytes | None = None
    gzip_bytes: bytes | None = None


class YahooRateLimitError(RuntimeError):
    pass


_locks: dict[tuple[str, str], asyncio.Lock] = {}
_mem_cache: dict[tuple[str, str], CacheEntry] = {}
_last_force_at: dict[tuple[str, str], float] = {}
_global_force_hits: deque[float] = deque()
_api_ip_hits: dict[str, deque[float]] = {}
_login_failures: dict[str, deque[float]] = {}
_login_locked_until: dict[str, float] = {}
_yahoo_blocked_until: float = 0.0
_client: httpx.AsyncClient | None = None


def _signing_key() -> bytes:
    seed = f"chart-lite-session-v1:{AUTH_SECRET or AUTH_PASSWORD}"
    return hashlib.sha256(seed.encode("utf-8")).digest()


def _issue_session_token() -> str:
    exp = int(time.time()) + AUTH_COOKIE_DAYS * 86400
    nonce = secrets.token_hex(8)
    body = f"{exp}.{nonce}"
    sig = hmac.new(_signing_key(), body.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def _verify_session_token(token: str | None) -> bool:
    if not token or not AUTH_PASSWORD:
        return False
    parts = token.split(".")
    if len(parts) != 3:
        return False
    exp_str, nonce, sig = parts
    if not exp_str.isdigit() or not nonce:
        return False
    body = f"{exp_str}.{nonce}"
    expected_sig = hmac.new(_signing_key(), body.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_sig, sig):
        return False
    return int(exp_str) > int(time.time())


def _client_ip(request: Request) -> str:
    cf_ip = request.headers.get("cf-connecting-ip", "").strip()
    if cf_ip:
        return cf_ip
    xff = request.headers.get("x-forwarded-for", "").strip()
    if xff:
        return xff.split(",")[0].strip()
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def _is_https(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    if request.headers.get("x-forwarded-proto", "").lower() == "https":
        return True
    cf_visitor = request.headers.get("cf-visitor", "").lower()
    return '"https"' in cf_visitor


def _with_security_headers(resp: Response) -> Response:
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    return resp


def _allow_api_request(ip: str) -> bool:
    if API_RATE_LIMIT_PER_MIN <= 0:
        return True
    now = time.time()
    if len(_api_ip_hits) > 1000:
        stale_ips = [k for k, q in _api_ip_hits.items() if not q or now - q[-1] > 60]
        for k in stale_ips:
            _api_ip_hits.pop(k, None)
    q = _api_ip_hits.setdefault(ip, deque())
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= API_RATE_LIMIT_PER_MIN:
        return False
    q.append(now)
    return True


def _get_tz() -> timezone | ZoneInfo:
    try:
        return ZoneInfo(REFRESH_TZ)
    except ZoneInfoNotFoundError:
        log.warning("Timezone %s not found, falling back to UTC+8", REFRESH_TZ)
        return timezone(timedelta(hours=8))


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with db() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA journal_size_limit=4194304")  # 4 MB WAL cap
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bars (
                symbol TEXT NOT NULL,
                interval TEXT NOT NULL,
                ts INTEGER NOT NULL,
                open REAL, high REAL, low REAL, close REAL,
                volume REAL, adjclose REAL,
                PRIMARY KEY (symbol, interval, ts)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS meta (
                symbol TEXT NOT NULL,
                interval TEXT NOT NULL,
                fetched_at INTEGER NOT NULL,
                version INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (symbol, interval)
            )
            """
        )
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(meta)")}
        if "version" not in columns:
            conn.execute("ALTER TABLE meta ADD COLUMN version INTEGER NOT NULL DEFAULT 0")


def _checkpoint_db_sync() -> None:
    with db() as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def lock_for(symbol: str, interval: str) -> asyncio.Lock:
    key = (symbol, interval)
    if key not in _locks:
        _locks[key] = asyncio.Lock()
    return _locks[key]


def quote_from_rows(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    if len(rows) < 2:
        return None
    last, prev = rows[-1], rows[-2]
    change = last["close"] - prev["close"]
    return {
        "last": last["close"],
        "prevClose": prev["close"],
        "change": change,
        "changePct": (change / prev["close"] * 100) if prev["close"] else 0.0,
        "timestamp": last["timestamp"],
    }


def _load_db_entry(symbol: str, interval: str) -> CacheEntry | None:
    with db() as conn:
        rows = conn.execute(
            "SELECT ts, open, high, low, close, volume, adjclose "
            "FROM bars WHERE symbol=? AND interval=? ORDER BY ts",
            (symbol, interval),
        ).fetchall()
        if not rows:
            return None
        meta_row = conn.execute(
            "SELECT fetched_at, version FROM meta WHERE symbol=? AND interval=?",
            (symbol, interval),
        ).fetchone()

    bars = [
        {
            "timestamp": r["ts"],
            "open": r["open"],
            "high": r["high"],
            "low": r["low"],
            "close": r["close"],
            "volume": r["volume"] or 0,
            "adjclose": r["adjclose"] if r["adjclose"] is not None else r["close"],
        }
        for r in rows
    ]
    version = int(meta_row["version"]) if meta_row else 0
    ts = int(meta_row["fetched_at"]) if (meta_row and version == CACHE_VERSION) else 0
    return CacheEntry(bars=bars, quote=quote_from_rows(bars), fetched_at=ts, version=version)


def _warm_memory_cache_sync() -> int:
    loaded = 0
    with db() as conn:
        keys = conn.execute(
            "SELECT DISTINCT symbol, interval FROM bars"
        ).fetchall()
    for row in keys:
        sym, iv = row["symbol"], row["interval"]
        if sym not in SYMBOLS or iv not in INTERVAL_SET:
            continue
        entry = _load_db_entry(sym, iv)
        if entry:
            _mem_cache[(sym, iv)] = entry
            loaded += 1
    return loaded


def _store_bars_sync(symbol: str, interval: str, bars: list[dict[str, Any]], now: int) -> None:
    with db() as conn:
        conn.execute("DELETE FROM bars WHERE symbol=? AND interval=?", (symbol, interval))
        conn.executemany(
            "INSERT INTO bars (symbol, interval, ts, open, high, low, close, volume, adjclose) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    symbol,
                    interval,
                    b["timestamp"],
                    b["open"],
                    b["high"],
                    b["low"],
                    b["close"],
                    b["volume"],
                    b["adjclose"],
                )
                for b in bars
            ],
        )
        conn.execute(
            "INSERT INTO meta (symbol, interval, fetched_at, version) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(symbol, interval) DO UPDATE SET "
            "fetched_at=excluded.fetched_at, version=excluded.version",
            (symbol, interval, now, CACHE_VERSION),
        )


def _upsert_bars_sync(symbol: str, interval: str, bars: list[dict[str, Any]], now: int) -> None:
    with db() as conn:
        conn.executemany(
            "INSERT INTO bars (symbol, interval, ts, open, high, low, close, volume, adjclose) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(symbol, interval, ts) DO UPDATE SET "
            "open=excluded.open, high=excluded.high, low=excluded.low, "
            "close=excluded.close, volume=excluded.volume, adjclose=excluded.adjclose",
            [
                (
                    symbol,
                    interval,
                    b["timestamp"],
                    b["open"],
                    b["high"],
                    b["low"],
                    b["close"],
                    b["volume"],
                    b["adjclose"],
                )
                for b in bars
            ],
        )
        conn.execute(
            "INSERT INTO meta (symbol, interval, fetched_at, version) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(symbol, interval) DO UPDATE SET "
            "fetched_at=excluded.fetched_at, version=excluded.version",
            (symbol, interval, now, CACHE_VERSION),
        )


def _set_mem_entry(symbol: str, interval: str, bars: list[dict[str, Any]], fetched_ts: int) -> CacheEntry:
    entry = CacheEntry(
        bars=bars,
        quote=quote_from_rows(bars),
        fetched_at=fetched_ts,
        version=CACHE_VERSION,
        json_bytes=None,
    )
    _mem_cache[(symbol, interval)] = entry
    # Daily quote is embedded into weekly responses; invalidate weekly serialized bytes when daily updates.
    if interval == "1d":
        wk = _mem_cache.get((symbol, "1wk"))
        if wk is not None:
            wk.json_bytes = None
            wk.gzip_bytes = None
    return entry


async def get_cached_entry(symbol: str, interval: str) -> CacheEntry | None:
    entry = _mem_cache.get((symbol, interval))
    if entry is not None:
        return entry
    entry = await asyncio.to_thread(_load_db_entry, symbol, interval)
    if entry is not None:
        _mem_cache[(symbol, interval)] = entry
    return entry


def _build_payload_bytes(
    symbol: str,
    interval: str,
    entry: CacheEntry,
    daily_entry: CacheEntry | None,
    stale: bool,
    warning: str | None,
    notice: str | None,
    accept_gzip: bool,
) -> tuple[bytes, bool]:
    cacheable = not stale and warning is None and notice is None
    if cacheable:
        if accept_gzip and entry.gzip_bytes is not None:
            return entry.gzip_bytes, True
        if not accept_gzip and entry.json_bytes is not None:
            return entry.json_bytes, False

    raw = entry.json_bytes if (cacheable and entry.json_bytes is not None) else None
    if raw is None:
        quote = (daily_entry.quote if daily_entry else None) or entry.quote
        payload = {
            "symbol": symbol,
            "name": SYMBOLS[symbol]["name"],
            "kind": SYMBOLS[symbol]["kind"],
            "label": SYMBOLS[symbol]["label"],
            "precision": SYMBOLS[symbol]["precision"],
            "interval": interval,
            "bars": entry.bars,
            "quote": quote,
            "fetchedAt": entry.fetched_at,
            "stale": stale,
            "warning": warning,
            "notice": notice,
        }
        raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        if cacheable:
            entry.json_bytes = raw

    if accept_gzip:
        gz = gzip.compress(raw, compresslevel=6)
        if cacheable:
            entry.gzip_bytes = gz
        return gz, True
    return raw, False


async def fetch_yahoo(
    symbol: str, interval: str, *, period1: int | None = None
) -> tuple[list[dict[str, Any]], bool]:
    global _yahoo_blocked_until
    assert _client is not None
    now = int(time.time())
    if now < _yahoo_blocked_until:
        rem_min = max(1, int((_yahoo_blocked_until - now + 59) // 60))
        raise YahooRateLimitError(f"上游限流冷却中，约 {rem_min} 分钟后恢复")

    # 25 years leaves a buffer before the 20Y view so MA200 has warm-up bars,
    # including on the weekly timeframe.
    start_ts = period1 if period1 is not None else (now - int(25 * 365.25 * 86400))
    params = {
        "period1": start_ts,
        "period2": now,
        "interval": interval,
        "includeAdjustedClose": "true",
        "events": "div,splits",
    }
    last_error: Exception | None = None
    for host in YAHOO_HOSTS:
        try:
            resp = await _client.get(
                f"{host}/v8/finance/chart/{symbol}", params=params, timeout=25
            )
            if resp.status_code == 429:
                _yahoo_blocked_until = time.time() + YAHOO_429_COOLDOWN
                log.warning(
                    "Yahoo returned 429 for %s via %s; entering %ds cooldown",
                    symbol,
                    host,
                    YAHOO_429_COOLDOWN,
                )
                raise YahooRateLimitError("上游触发限流 (429)，已自动进入 30 分钟保护冷却")
            resp.raise_for_status()
            payload = resp.json()
            result = payload.get("chart", {}).get("result")
            if not result:
                raise ValueError(f"Yahoo returned no result for {symbol}")
            node = result[0]
            events = node.get("events") or {}
            has_corp_events = bool(events.get("splits") or events.get("dividends"))
            timestamps = node.get("timestamp") or []
            quote = (node.get("indicators", {}).get("quote") or [{}])[0]
            adjclose = ((node.get("indicators", {}).get("adjclose") or [{}])[0]).get(
                "adjclose"
            ) or []
            bars: list[dict[str, Any]] = []
            for i, ts in enumerate(timestamps):
                o = _at(quote.get("open"), i)
                h = _at(quote.get("high"), i)
                low = _at(quote.get("low"), i)
                c = _at(quote.get("close"), i)
                if None in (o, h, low, c):
                    continue
                bars.append(
                    {
                        "timestamp": int(ts) * 1000,
                        "open": float(o),
                        "high": float(h),
                        "low": float(low),
                        "close": float(c),
                        "volume": float(_at(quote.get("volume"), i) or 0),
                        "adjclose": float(_at(adjclose, i) or c),
                    }
                )
            if not bars:
                raise ValueError(f"Yahoo returned no bars for {symbol}")
            return bars, has_corp_events
        except YahooRateLimitError:
            raise
        except Exception as exc:  # noqa: BLE001 - fall through to next host
            last_error = exc
            log.warning("Yahoo fetch failed for %s via %s: %s", symbol, host, exc)
    raise RuntimeError(f"Yahoo fetch failed for {symbol}: {last_error}")


def _at(values: list[Any] | None, index: int) -> Any:
    if not values or index >= len(values):
        return None
    return values[index]


def _has_adj_shift(existing_bars: list[dict[str, Any]], new_bars: list[dict[str, Any]]) -> bool:
    existing_map = {b["timestamp"]: b for b in existing_bars}
    for nb in new_bars:
        old = existing_map.get(nb["timestamp"])
        if not old or not old.get("close") or not nb.get("close"):
            continue
        old_ratio = (old.get("adjclose") or old["close"]) / old["close"]
        new_ratio = (nb.get("adjclose") or nb["close"]) / nb["close"]
        if abs(old_ratio - new_ratio) > 1e-4:
            return True
    return False


async def refresh(symbol: str, interval: str, *, force: bool = False) -> bool:
    """Refresh data from Yahoo using incremental upsert when safe. Returns True if fetched."""
    async with lock_for(symbol, interval):
        entry = await get_cached_entry(symbol, interval)
        if not force and entry is not None and entry.version == CACHE_VERSION and entry.bars:
            return False

        can_incremental = (
            entry is not None
            and len(entry.bars) >= 30
            and entry.version == CACHE_VERSION
        )
        if can_incremental and entry is not None:
            lookback = 14 * 86400 if interval == "1d" else 35 * 86400
            period1 = max(0, int(entry.bars[-1]["timestamp"] // 1000) - lookback)
            new_bars, has_events = await fetch_yahoo(symbol, interval, period1=period1)
            if not has_events and not _has_adj_shift(entry.bars, new_bars):
                by_ts = {b["timestamp"]: b for b in entry.bars}
                for nb in new_bars:
                    by_ts[nb["timestamp"]] = nb
                merged = [by_ts[ts] for ts in sorted(by_ts)]
                now = int(time.time())
                await asyncio.to_thread(_upsert_bars_sync, symbol, interval, new_bars, now)
                _set_mem_entry(symbol, interval, merged, now)
                log.info(
                    "updated %s %s incrementally: %d recent bars merged (total %d)",
                    symbol,
                    interval,
                    len(new_bars),
                    len(merged),
                )
                return True
            log.info("split/dividend shift detected for %s %s; running full recalibration", symbol, interval)
            await asyncio.sleep(random.uniform(YAHOO_MIN_DELAY, YAHOO_MAX_DELAY))

        full_bars, _ = await fetch_yahoo(symbol, interval)
        if entry is not None and len(entry.bars) >= 100 and len(full_bars) < len(entry.bars) * 0.5:
            raise RuntimeError(
                f"Yahoo returned truncated history ({len(full_bars)} < {len(entry.bars)}); keeping local DB"
            )
        now = int(time.time())
        await asyncio.to_thread(_store_bars_sync, symbol, interval, full_bars, now)
        _set_mem_entry(symbol, interval, full_bars, now)
        log.info("cached %s %s (full): %d bars", symbol, interval, len(full_bars))
        return True


def _next_refresh_dt(now_dt: datetime) -> datetime:
    candidates: list[datetime] = []
    for day_offset in (0, 1):
        day = now_dt + timedelta(days=day_offset)
        for hour in REFRESH_HOURS:
            dt = day.replace(hour=hour, minute=0, second=0, microsecond=0)
            if dt > now_dt:
                candidates.append(dt)
    return min(candidates)


async def startup_fill_missing() -> None:
    """Only fetch series that are absent or outdated in SQLite; 0 requests when warm."""
    any_fetched = False
    for interval in INTERVALS:
        for symbol in SYMBOLS:
            try:
                fetched = await refresh(symbol, interval)
                if fetched:
                    any_fetched = True
                    await asyncio.sleep(random.uniform(YAHOO_MIN_DELAY, YAHOO_MAX_DELAY))
            except asyncio.CancelledError:
                raise
            except YahooRateLimitError as exc:
                log.warning("startup fill aborted due to Yahoo rate limit: %s", exc)
                break
            except Exception as exc:  # noqa: BLE001
                log.warning("startup fill %s %s failed: %s", symbol, interval, exc)
                await asyncio.sleep(random.uniform(YAHOO_MIN_DELAY, YAHOO_MAX_DELAY))
        if time.time() < _yahoo_blocked_until:
            break
    if any_fetched:
        await asyncio.to_thread(_checkpoint_db_sync)


async def scheduled_refresh_loop() -> None:
    if not REFRESH_HOURS:
        log.info("scheduled refresh disabled (REFRESH_HOURS empty)")
        return
    tz = _get_tz()
    while True:
        try:
            now_dt = datetime.now(tz)
            target_dt = _next_refresh_dt(now_dt)
            wait_sec = max(1.0, (target_dt - now_dt).total_seconds())
            log.info("next scheduled refresh at %s", target_dt.isoformat())
            await asyncio.sleep(wait_sec)

            log.info("starting scheduled refresh round (%d symbols)", len(SYMBOLS))
            for interval in INTERVALS:
                for symbol in SYMBOLS:
                    try:
                        await refresh(symbol, interval, force=True)
                        await asyncio.sleep(random.uniform(YAHOO_MIN_DELAY, YAHOO_MAX_DELAY))
                    except asyncio.CancelledError:
                        raise
                    except YahooRateLimitError as exc:
                        log.warning("scheduled refresh paused due to Yahoo 429: %s", exc)
                        break
                    except Exception as exc:  # noqa: BLE001
                        log.warning("scheduled refresh %s %s failed: %s", symbol, interval, exc)
                        await asyncio.sleep(random.uniform(YAHOO_MIN_DELAY, YAHOO_MAX_DELAY))
                if time.time() < _yahoo_blocked_until:
                    break
            await asyncio.to_thread(_checkpoint_db_sync)
            log.info("scheduled refresh round finished")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.exception("scheduled refresh loop error: %s", exc)
            await asyncio.sleep(60)


@asynccontextmanager
async def lifespan(_: FastAPI):
    global _client
    init_db()
    loaded = await asyncio.to_thread(_warm_memory_cache_sync)
    log.info("warmed memory cache with %d series from SQLite", loaded)
    _client = httpx.AsyncClient(
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
            ),
            "Accept": "application/json,text/plain,*/*",
        },
        follow_redirects=True,
    )
    fill_task = asyncio.create_task(startup_fill_missing())
    sched_task = asyncio.create_task(scheduled_refresh_loop())
    try:
        yield
    finally:
        fill_task.cancel()
        sched_task.cancel()
        await _client.aclose()


app = FastAPI(
    title="ChartLite",
    lifespan=lifespan,
    docs_url="/docs" if ENABLE_DOCS else None,
    redoc_url="/redoc" if ENABLE_DOCS else None,
    openapi_url="/openapi.json" if ENABLE_DOCS else None,
)
app.add_middleware(GZipMiddleware, minimum_size=1000)


@app.middleware("http")
async def security_and_auth_middleware(request: Request, call_next):
    path = request.url.path
    if path == "/api/health":
        return _with_security_headers(await call_next(request))

    if path.startswith("/api/"):
        ip = _client_ip(request)
        if not _allow_api_request(ip):
            return _with_security_headers(
                JSONResponse({"detail": "请求过于频繁，请稍后再试"}, status_code=429)
            )

    if AUTH_PASSWORD:
        public_paths = {"/login", "/api/login", "/api/logout", "/api/auth/status"}
        if path not in public_paths:
            token = request.cookies.get(AUTH_COOKIE_NAME)
            if not _verify_session_token(token):
                if path.startswith("/api/"):
                    return _with_security_headers(
                        JSONResponse({"detail": "未登录或会话已过期"}, status_code=401)
                    )
                return _with_security_headers(RedirectResponse("/login", status_code=302))

    response = await call_next(request)
    return _with_security_headers(response)


class LoginPayload(BaseModel):
    password: str = ""


def _render_login_html() -> str:
    return f"""<!doctype html>
<html lang="zh-CN">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <script>
      try {{
        if (localStorage.getItem("chartlite:theme") === "dark") {{
          document.documentElement.classList.add("theme-dark");
        }}
      }} catch (e) {{}}
    </script>
    <title>登录 · ChartLite</title>
    <style>
      :root {{
        --bg: #f5f7fb; --panel: #ffffff; --border: #dde5f0; --text: #1f2937;
        --muted: #64748b; --accent: #2962ff; --input-bg: #f8fafc; --err: #c0393f; --err-bg: #fdeeee;
      }}
      html.theme-dark {{
        --bg: #0b0e14; --panel: #111722; --border: #1e293b; --text: #d7e0ef;
        --muted: #7d8ca3; --accent: #2962ff; --input-bg: #162033; --err: #ffb4b4; --err-bg: #2a171a;
      }}
      * {{ box-sizing: border-box; }}
      body {{
        margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
        background: var(--bg); color: var(--text); padding: 16px;
        font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Noto Sans SC", "Microsoft YaHei", sans-serif;
      }}
      .card {{
        width: min(360px, 100%); background: var(--panel); border: 1px solid var(--border);
        border-radius: 12px; padding: 24px 22px; box-shadow: 0 18px 42px rgba(0, 0, 0, 0.14);
      }}
      .brand {{ display: flex; align-items: center; gap: 10px; font-size: 18px; font-weight: 700; margin-bottom: 6px; }}
      .mark {{
        width: 10px; height: 22px; border-radius: 2px;
        background: linear-gradient(180deg, #4f8cff, #1e40af);
      }}
      .sub {{ color: var(--muted); font-size: 13px; margin: 0 0 18px; }}
      label {{ display: block; font-size: 12px; color: var(--muted); margin-bottom: 6px; }}
      input {{
        width: 100%; font-size: 16px; padding: 11px 12px; border-radius: 8px;
        border: 1px solid var(--border); background: var(--input-bg); color: var(--text); outline: none;
      }}
      input:focus {{ border-color: var(--accent); }}
      button {{
        width: 100%; margin-top: 14px; padding: 11px; border: 0; border-radius: 8px;
        background: var(--accent); color: #fff; font-size: 15px; font-weight: 600; cursor: pointer;
      }}
      button:disabled {{ opacity: 0.65; cursor: wait; }}
      .err {{
        margin-top: 12px; padding: 8px 10px; border-radius: 6px; font-size: 13px;
        color: var(--err); background: var(--err-bg); display: none;
      }}
      .err.show {{ display: block; }}
      .hint {{ margin-top: 14px; font-size: 11.5px; color: var(--muted); text-align: center; }}
    </style>
  </head>
  <body>
    <form class="card" id="loginForm">
      <div class="brand"><span class="mark"></span><span>ChartLite 家庭看盘</span></div>
      <p class="sub">请输入访问密码以查看实时行情与自选图表</p>
      <label for="pwd">访问密码</label>
      <input id="pwd" type="password" autocomplete="current-password" placeholder="请输入密码" autofocus required />
      <button id="submitBtn" type="submit">登录（本设备记住 {AUTH_COOKIE_DAYS} 天）</button>
      <div id="errBox" class="err"></div>
      <div class="hint">到期后重新输入同一个密码即可继续使用</div>
    </form>
    <script>
      const form = document.getElementById("loginForm");
      const pwdEl = document.getElementById("pwd");
      const errEl = document.getElementById("errBox");
      const btn = document.getElementById("submitBtn");
      form.addEventListener("submit", async (e) => {{
        e.preventDefault();
        errEl.classList.remove("show");
        btn.disabled = true;
        try {{
          const res = await fetch("/api/login", {{
            method: "POST",
            headers: {{ "Content-Type": "application/json" }},
            body: JSON.stringify({{ password: pwdEl.value }}),
          }});
          const data = await res.json().catch(() => ({{}}));
          if (!res.ok) {{
            errEl.textContent = data.detail || "登录失败";
            errEl.classList.add("show");
            pwdEl.focus();
            pwdEl.select();
            return;
          }}
          window.location.replace("/");
        }} catch (_) {{
          errEl.textContent = "网络异常，请稍后再试";
          errEl.classList.add("show");
        }} finally {{
          btn.disabled = false;
        }}
      }});
    </script>
  </body>
</html>"""


@app.get("/api/auth/status")
async def auth_status(request: Request) -> dict[str, Any]:
    enabled = bool(AUTH_PASSWORD)
    authenticated = (not enabled) or _verify_session_token(request.cookies.get(AUTH_COOKIE_NAME))
    return {"enabled": enabled, "authenticated": authenticated, "cookieDays": AUTH_COOKIE_DAYS}


@app.get("/login")
async def login_page(request: Request) -> Response:
    if not AUTH_PASSWORD or _verify_session_token(request.cookies.get(AUTH_COOKIE_NAME)):
        return RedirectResponse("/", status_code=302)
    return HTMLResponse(_render_login_html(), headers={"Cache-Control": "no-store"})


@app.post("/api/login")
async def login(request: Request, body: LoginPayload) -> JSONResponse:
    if not AUTH_PASSWORD:
        return JSONResponse({"ok": True})
    ip = _client_ip(request)
    now = time.time()
    locked_until = _login_locked_until.get(ip, 0.0)
    if now < locked_until:
        mins = max(1, int((locked_until - now + 59) // 60))
        return JSONResponse({"detail": f"密码错误次数过多，请 {mins} 分钟后再试"}, status_code=429)

    if not hmac.compare_digest(body.password.encode("utf-8"), AUTH_PASSWORD.encode("utf-8")):
        q = _login_failures.setdefault(ip, deque())
        while q and now - q[0] > LOGIN_FAILURE_WINDOW:
            q.popleft()
        q.append(now)
        if len(q) >= LOGIN_MAX_FAILURES:
            _login_locked_until[ip] = now + LOGIN_LOCK_SECONDS
            q.clear()
            log.warning("login locked for IP %s after repeated failures", ip)
            return JSONResponse({"detail": "密码错误次数过多，请 15 分钟后再试"}, status_code=429)
        return JSONResponse({"detail": "密码错误"}, status_code=401)

    _login_failures.pop(ip, None)
    _login_locked_until.pop(ip, None)
    resp = JSONResponse({"ok": True})
    resp.set_cookie(
        key=AUTH_COOKIE_NAME,
        value=_issue_session_token(),
        max_age=AUTH_COOKIE_DAYS * 86400,
        httponly=True,
        samesite="lax",
        secure=_is_https(request),
        path="/",
    )
    return resp


@app.post("/api/logout")
async def logout() -> JSONResponse:
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(key=AUTH_COOKIE_NAME, path="/")
    return resp


@app.get("/api/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/symbols")
async def symbols() -> list[dict[str, Any]]:
    return [{"symbol": k, **v} for k, v in SYMBOLS.items()]


@app.get("/api/bars")
async def bars(
    request: Request,
    symbol: str = Query(default="QQQ"),
    interval: str = Query(default="1d"),
    force: bool = Query(default=False),
) -> Response:
    if symbol not in SYMBOLS:
        raise HTTPException(status_code=404, detail=f"Unknown symbol: {symbol}")
    if interval not in INTERVAL_SET:
        raise HTTPException(status_code=400, detail=f"Unsupported interval: {interval}")

    stale = False
    warning: str | None = None
    notice: str | None = None
    entry = await get_cached_entry(symbol, interval)

    if force:
        now_f = time.time()
        key = (symbol, interval)
        while _global_force_hits and now_f - _global_force_hits[0] > FORCE_REFRESH_WINDOW:
            _global_force_hits.popleft()

        last_touch = max(_last_force_at.get(key, 0.0), float(entry.fetched_at if entry else 0))
        if now_f < _yahoo_blocked_until and entry is not None:
            rem_min = max(1, int((_yahoo_blocked_until - now_f + 59) // 60))
            notice = f"上游限流冷却中（约 {rem_min} 分钟后恢复），当前展示本地缓存"
        elif entry is not None and FORCE_REFRESH_COOLDOWN > 0 and (now_f - last_touch) < FORCE_REFRESH_COOLDOWN:
            wait_sec = max(1, int(FORCE_REFRESH_COOLDOWN - (now_f - last_touch)))
            notice = f"数据刚刚已更新，请 {wait_sec} 秒后再试（当前为本地缓存）"
        elif entry is not None and len(_global_force_hits) >= FORCE_REFRESH_MAX_GLOBAL:
            wait_sec = max(1, int(FORCE_REFRESH_WINDOW - (now_f - _global_force_hits[0])))
            notice = f"手动刷新较频繁，请 {wait_sec} 秒后再试（已启用上游保护）"
        else:
            _last_force_at[key] = now_f
            _global_force_hits.append(now_f)
            try:
                await refresh(symbol, interval, force=True)
                entry = await get_cached_entry(symbol, interval)
            except Exception as exc:  # noqa: BLE001
                stale = True
                warning = f"数据刷新失败，使用本地缓存：{exc}"
    elif entry is None:
        # Cold cache miss: must fetch synchronously once.
        try:
            await refresh(symbol, interval)
            entry = await get_cached_entry(symbol, interval)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=f"数据获取失败：{exc}") from exc

    if entry is None or not entry.bars:
        raise HTTPException(status_code=502, detail=warning or "No data available")

    # The quote header always reflects the latest daily move, even on a weekly chart.
    daily_entry = entry if interval == "1d" else await get_cached_entry(symbol, "1d")
    accept_gzip = "gzip" in request.headers.get("accept-encoding", "").lower()
    body, is_gzip = _build_payload_bytes(
        symbol, interval, entry, daily_entry, stale, warning, notice, accept_gzip
    )
    headers = {"Vary": "Accept-Encoding"}
    if is_gzip:
        headers["Content-Encoding"] = "gzip"
    return Response(content=body, media_type="application/json", headers=headers)


_index_html_cache: tuple[tuple[int, int, int], str] | None = None


def _file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:8]


def _get_index_html() -> str:
    global _index_html_cache
    index_path = STATIC_DIR / "index.html"
    css_path = STATIC_DIR / "style.css"
    js_path = STATIC_DIR / "app.js"
    mtimes = (
        index_path.stat().st_mtime_ns,
        css_path.stat().st_mtime_ns,
        js_path.stat().st_mtime_ns,
    )
    if _index_html_cache is not None and _index_html_cache[0] == mtimes:
        return _index_html_cache[1]

    html = index_path.read_text(encoding="utf-8")
    css_ver = _file_hash(css_path)
    js_ver = _file_hash(js_path)
    html = html.replace('href="/static/style.css"', f'href="/static/style.css?v={css_ver}"')
    html = html.replace('src="/static/app.js"', f'src="/static/app.js?v={js_ver}"')
    _index_html_cache = (mtimes, html)
    return html


@app.get("/")
async def index() -> HTMLResponse:
    return HTMLResponse(_get_index_html(), headers={"Cache-Control": "no-store"})


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
