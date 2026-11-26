from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import logging
import os
import sqlite3
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("chart-lite")

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = Path(os.environ.get("DATA_DIR", BASE_DIR / "data"))
DB_PATH = DATA_DIR / "chart.db"
CACHE_TTL = int(os.environ.get("CACHE_TTL", "21600"))  # 6 hours
CACHE_VERSION = 2  # bump when the fetched history window changes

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
    json_bytes: bytes | None = None
    gzip_bytes: bytes | None = None


_locks: dict[tuple[str, str], asyncio.Lock] = {}
_mem_cache: dict[tuple[str, str], CacheEntry] = {}
_bg_refreshing: set[tuple[str, str]] = set()
_bg_tasks: set[asyncio.Task[Any]] = set()
_client: httpx.AsyncClient | None = None


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with db() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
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
    ts = int(meta_row["fetched_at"]) if (meta_row and int(meta_row["version"]) == CACHE_VERSION) else 0
    return CacheEntry(bars=bars, quote=quote_from_rows(bars), fetched_at=ts)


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


def _set_mem_entry(symbol: str, interval: str, bars: list[dict[str, Any]], fetched_ts: int) -> CacheEntry:
    entry = CacheEntry(
        bars=bars,
        quote=quote_from_rows(bars),
        fetched_at=fetched_ts,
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


def _is_fresh(entry: CacheEntry | None) -> bool:
    return entry is not None and entry.fetched_at > 0 and (time.time() - entry.fetched_at < CACHE_TTL)


def _build_payload_bytes(
    symbol: str,
    interval: str,
    entry: CacheEntry,
    daily_entry: CacheEntry | None,
    stale: bool,
    warning: str | None,
    accept_gzip: bool,
) -> tuple[bytes, bool]:
    cacheable = not stale and warning is None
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


async def fetch_yahoo(symbol: str, interval: str) -> list[dict[str, Any]]:
    assert _client is not None
    now = int(time.time())
    # 25 years leaves a buffer before the 20Y view so MA200 has warm-up bars,
    # including on the weekly timeframe.
    params = {
        "period1": now - int(25 * 365.25 * 86400),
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
            resp.raise_for_status()
            payload = resp.json()
            result = payload.get("chart", {}).get("result")
            if not result:
                raise ValueError(f"Yahoo returned no result for {symbol}")
            node = result[0]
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
            return bars
        except Exception as exc:  # noqa: BLE001 - fall through to next host
            last_error = exc
            log.warning("Yahoo fetch failed for %s via %s: %s", symbol, host, exc)
    raise RuntimeError(f"Yahoo fetch failed for {symbol}: {last_error}")


def _at(values: list[Any] | None, index: int) -> Any:
    if not values or index >= len(values):
        return None
    return values[index]


async def refresh(symbol: str, interval: str, *, force: bool = False) -> bool:
    """Refresh data from Yahoo. Returns True if a network fetch was performed."""
    async with lock_for(symbol, interval):
        entry = await get_cached_entry(symbol, interval)
        if not force and _is_fresh(entry):
            return False
        bars = await fetch_yahoo(symbol, interval)
        now = int(time.time())
        await asyncio.to_thread(_store_bars_sync, symbol, interval, bars, now)
        _set_mem_entry(symbol, interval, bars, now)
        log.info("cached %s %s: %d bars", symbol, interval, len(bars))
        return True


def schedule_background_refresh(symbol: str, interval: str) -> None:
    key = (symbol, interval)
    if key in _bg_refreshing:
        return
    _bg_refreshing.add(key)

    async def _runner() -> None:
        try:
            await refresh(symbol, interval)
        except Exception as exc:  # noqa: BLE001
            log.warning("background refresh %s %s failed: %s", symbol, interval, exc)
        finally:
            _bg_refreshing.discard(key)

    task = asyncio.create_task(_runner())
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)


async def prefetch_all() -> None:
    for interval in INTERVALS:
        for symbol in SYMBOLS:
            try:
                fetched = await refresh(symbol, interval)
                if fetched:
                    await asyncio.sleep(0.35)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("prefetch %s %s failed: %s", symbol, interval, exc)
                await asyncio.sleep(0.35)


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
    task = asyncio.create_task(prefetch_all())
    try:
        yield
    finally:
        task.cancel()
        for bg in list(_bg_tasks):
            bg.cancel()
        await _client.aclose()


app = FastAPI(title="ChartLite", lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=1000)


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
    entry = await get_cached_entry(symbol, interval)

    if force:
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
    elif not _is_fresh(entry):
        # Stale-While-Revalidate: return cached bars immediately and refresh in the background.
        stale = True
        schedule_background_refresh(symbol, interval)

    if entry is None or not entry.bars:
        raise HTTPException(status_code=502, detail=warning or "No data available")

    # The quote header always reflects the latest daily move, even on a weekly chart.
    daily_entry = entry if interval == "1d" else await get_cached_entry(symbol, "1d")
    accept_gzip = "gzip" in request.headers.get("accept-encoding", "").lower()
    body, is_gzip = _build_payload_bytes(
        symbol, interval, entry, daily_entry, stale, warning, accept_gzip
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
