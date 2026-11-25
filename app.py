from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("chart-lite")

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = Path(os.environ.get("DATA_DIR", BASE_DIR / "data"))
DB_PATH = DATA_DIR / "chart.db"
CACHE_TTL = int(os.environ.get("CACHE_TTL", "21600"))  # 6 hours
CACHE_VERSION = 2  # bump when the fetched history window changes

SYMBOLS: dict[str, dict[str, str]] = {
    "QQQ": {"name": "Invesco QQQ Trust", "kind": "ETF"},
    "QQQM": {"name": "Invesco Nasdaq 100 ETF", "kind": "ETF"},
    "VOO": {"name": "Vanguard S&P 500 ETF", "kind": "ETF"},
    "SGOV": {"name": "iShares 0-3 Month Treasury Bond ETF", "kind": "ETF"},
    "^GSPC": {"name": "S&P 500", "kind": "Index"},
    "^NDX": {"name": "Nasdaq-100", "kind": "Index"},
    "^IXIC": {"name": "Nasdaq Composite", "kind": "Index"},
    "^DJI": {"name": "Dow Jones Industrial Average", "kind": "Index"},
    "^RUT": {"name": "Russell 2000", "kind": "Index"},
    "^VIX": {"name": "CBOE Volatility Index", "kind": "Index"},
    "^TNX": {"name": "US 10-Year Treasury Yield", "kind": "Index"},
    "DX-Y.NYB": {"name": "US Dollar Index (ICE)", "kind": "Index"},
    "TLT": {"name": "iShares 20+ Year Treasury Bond ETF", "kind": "ETF"},
    "GC=F": {"name": "Gold Futures (COMEX)", "kind": "Futures"},
    "SI=F": {"name": "Silver Futures (COMEX)", "kind": "Futures"},
    "BTC-USD": {"name": "Bitcoin", "kind": "Crypto"},
    "ETH-USD": {"name": "Ethereum", "kind": "Crypto"},
    "ETC-USD": {"name": "Ethereum Classic", "kind": "Crypto"},
}
INTERVALS = {"1d", "1wk"}
YAHOO_HOSTS = ("https://query1.finance.yahoo.com", "https://query2.finance.yahoo.com")
_locks: dict[tuple[str, str], asyncio.Lock] = {}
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


def cached_bars(symbol: str, interval: str) -> list[dict[str, Any]]:
    with db() as conn:
        rows = conn.execute(
            "SELECT ts, open, high, low, close, volume, adjclose "
            "FROM bars WHERE symbol=? AND interval=? ORDER BY ts",
            (symbol, interval),
        ).fetchall()
    return [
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


def fetched_at(symbol: str, interval: str) -> int:
    with db() as conn:
        row = conn.execute(
            "SELECT fetched_at, version FROM meta WHERE symbol=? AND interval=?",
            (symbol, interval),
        ).fetchone()
    if not row or int(row["version"]) != CACHE_VERSION:
        return 0
    return int(row["fetched_at"])


def store_bars(symbol: str, interval: str, bars: list[dict[str, Any]]) -> None:
    now = int(time.time())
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


async def refresh(symbol: str, interval: str) -> None:
    async with lock_for(symbol, interval):
        if time.time() - fetched_at(symbol, interval) < CACHE_TTL:
            return
        bars = await fetch_yahoo(symbol, interval)
        store_bars(symbol, interval, bars)
        log.info("cached %s %s: %d bars", symbol, interval, len(bars))


async def prefetch_all() -> None:
    for symbol in SYMBOLS:
        try:
            await refresh(symbol, "1d")
        except Exception as exc:  # noqa: BLE001
            log.warning("prefetch %s failed: %s", symbol, exc)
        await asyncio.sleep(0.35)


@asynccontextmanager
async def lifespan(_: FastAPI):
    global _client
    init_db()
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
        await _client.aclose()


app = FastAPI(title="ChartLite", lifespan=lifespan)


@app.get("/api/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/symbols")
async def symbols() -> list[dict[str, str]]:
    return [{"symbol": k, **v} for k, v in SYMBOLS.items()]


@app.get("/api/bars")
async def bars(
    symbol: str = Query(default="QQQ"),
    interval: str = Query(default="1d"),
) -> dict[str, Any]:
    if symbol not in SYMBOLS:
        raise HTTPException(status_code=404, detail=f"Unknown symbol: {symbol}")
    if interval not in INTERVALS:
        raise HTTPException(status_code=400, detail=f"Unsupported interval: {interval}")

    stale = False
    warning: str | None = None
    try:
        await refresh(symbol, interval)
    except Exception as exc:  # noqa: BLE001
        stale = True
        warning = f"数据刷新失败，使用本地缓存：{exc}"

    rows = cached_bars(symbol, interval)
    if not rows:
        raise HTTPException(status_code=502, detail=warning or "No data available")

    # The quote header always reflects the latest daily move, even on a weekly chart.
    daily_rows = rows if interval == "1d" else cached_bars(symbol, "1d")
    quote = quote_from_rows(daily_rows) or quote_from_rows(rows)

    return {
        "symbol": symbol,
        "name": SYMBOLS[symbol]["name"],
        "kind": SYMBOLS[symbol]["kind"],
        "interval": interval,
        "bars": rows,
        "quote": quote,
        "fetchedAt": fetched_at(symbol, interval),
        "stale": stale,
        "warning": warning,
    }


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-store"})


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")