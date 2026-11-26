**English** | [简体中文](README.zh-CN.md)

# ChartLite

A lightweight, self-hosted, zero-build **TradingView alternative** for personal and family market tracking. Built with **FastAPI**, **SQLite (WAL)**, and **KLineChart v10**, packaged as a single small Docker container with pre-compressed caching, twice-daily incremental updates, and optional Cloudflare Tunnel zero-port deployment.

---

## Highlights

- **Interactive Charting**
  - **Daily (`1d`) & Weekly (`1wk`)** candlesticks with `6M`–`20Y` range presets (`10Y+` automatically switches to weekly for smooth rendering, with manual override).
  - **Logarithmic / Linear** Y-axis toggle (`logarithm` vs `normal`) with persistent preference.
  - **Adjusted Close** toggle (split & dividend adjusted vs raw prices) computed instantaneously in browser memory.
  - **Light & Dark** themes + per-symbol dynamic decimal precision (`2` or `3` decimals).
- **Unlimited Stacked Indicators & Live Parameter Tuning**
  - Built-in **MA**, **EMA**, **BOLL**, **VOL**, **MACD**, **RSI**, plus a custom **SuperTrend** indicator (Wilder RMA ATR, translucent green/red trend ribbon, and zoom-adaptive `BUY` / `SELL` flip badges).
  - Online **参数 (Parameters)** modal to customize MA/EMA/SuperTrend/BOLL/RSI periods with instant chart re-calculation and `localStorage` persistence.
  - Full UI state persistence (`localStorage` + URL hash `#SYMBOL/INTERVAL/RANGE`).
- **Live Visible-Range Analytics & Drawings**
  - Real-time stats bar updates **High/Low (with dates)**, **Window Return %**, and **Max Drawdown %** as you pan or zoom.
  - Trend line, horizontal line, Fibonacci retracement, and brush tools saved per `symbol / interval / adjusted` view (`Esc` cancels active drafts; right-click deletes a single drawing).
- **Fast Caching & Conservative Data Pipeline**
  - In-memory pre-serialized & pre-compressed **GZip** payloads (~1 ms API response for ~6,300 bars).
  - **Twice-daily scheduled incremental refresh** (default `06:00` & `18:00` `Asia/Hong_Kong`) with `1.5–2.5s` jittered serial requests, SQLite `UPSERT`, automatic split/dividend recalibration, and anti-truncation guards.
  - **HTTP 429 circuit breaker** (`30 min` cooldown) and manual refresh rate limits (`300s` per-series cooldown + global budget).
  - **Tiny footprint**: ~11 MB SQLite DB for 25 years × 18 symbols (`~0.6 MB/year` growth), automatic `wal_checkpoint(TRUNCATE)`, `--no-access-log`, and Docker log rotation capped at `10 MB` per container.
- **Family-Ready Optional Authentication**
  - Zero-auth locally by default; set `AUTH_PASSWORD` to enable a mobile-friendly login page (`/login`) with a **90-day** `HttpOnly` HMAC-signed session cookie (survives container upgrades/restarts).
  - Built-in brute-force login lockout, `CF-Connecting-IP` sliding-window API rate limiting, security response headers, and hidden OpenAPI docs.

---

## Tracked Symbols

Configured in a single place (`SYMBOLS` in [`app.py`](app.py)) and exposed via `/api/symbols`:

| Group | Symbol | Label | Name | Precision |
| :--- | :--- | :--- | :--- | :---: |
| **ETF** | `QQQ` | QQQ | Invesco QQQ Trust | 2 |
| | `QQQM` | QQQM | Invesco Nasdaq 100 ETF | 2 |
| | `VOO` | VOO | Vanguard S&P 500 ETF | 2 |
| | `SGOV` | SGOV | iShares 0-3 Month Treasury Bond ETF | 2 |
| **US Indices** | `^GSPC` | S&P 500 | S&P 500 | 2 |
| | `^NDX` | NDX | Nasdaq-100 | 2 |
| | `^IXIC` | IXIC | Nasdaq Composite | 2 |
| | `^DJI` | DJI | Dow Jones Industrial Average | 2 |
| | `^RUT` | RUT | Russell 2000 | 2 |
| **Macro** | `^VIX` | VIX | CBOE Volatility Index | 2 |
| | `^TNX` | TNX | US 10-Year Treasury Yield | 3 |
| | `DX-Y.NYB` | DXY | US Dollar Index (ICE) | 3 |
| | `TLT` | TLT | iShares 20+ Year Treasury Bond ETF | 2 |
| **Precious Metals** | `GC=F` | GOLD | Gold Futures (COMEX) | 2 |
| | `SI=F` | SILVER | Silver Futures (COMEX) | 3 |
| **Crypto** | `BTC-USD` | BTC | Bitcoin | 2 |
| | `ETH-USD` | ETH | Ethereum | 2 |
| | `ETC-USD` | ETC | Ethereum Classic | 3 |

---

## Quick Start (Local)

```bash
docker compose up -d --build
```

Open <http://localhost:8080>.

On first startup without an existing `data/chart.db`, the backend slowly backfills up to 25 years of daily & weekly bars into `./data/chart.db`. Subsequent restarts load all series directly from SQLite into memory with **zero** upstream requests.

---

## Production Deployment with Cloudflare Tunnel (Zero Public Ports)

Use [`docker-compose.cf-tunnel.yml.example`](docker-compose.cf-tunnel.yml.example) to expose ChartLite securely over HTTPS with **no public ports open on your VPS**:

1. In **Cloudflare Zero Trust → Networks → Tunnels**, create a tunnel and copy its token.
2. Under **Public Hostname**, add a route pointing your domain (e.g. `chart.example.com`) to Service URL:
   ```text
   http://chart-lite:8000
   ```
3. On your VPS, create `.env` and copy [`docker-compose.cf-tunnel.yml.example`](docker-compose.cf-tunnel.yml.example) to `docker-compose.yml`:
   ```bash
   mkdir -p ~/chart-lite/data && cd ~/chart-lite
   cat > .env << 'EOF'
   AUTH_PASSWORD=your-strong-password
   CF_TUNNEL_TOKEN=eyJhIjoi...
   EOF
   chmod 600 .env
   docker compose pull && docker compose up -d
   ```
4. **Upgrading later** (preserves `./data/chart.db` and existing 90-day login cookies):
   ```bash
   docker compose pull chart-lite && docker compose up -d chart-lite && docker image prune -f
   ```

---

## Environment Variables

| Variable | Default | Description |
| :--- | :--- | :--- |
| `DATA_DIR` | `./data` (`/data` in Docker) | Directory storing `chart.db` |
| `AUTH_PASSWORD` | `""` (disabled) | Static access password; enables `/login` + 90-day cookie when set |
| `AUTH_SECRET` | `""` | Optional extra HMAC secret (defaults to deriving from `AUTH_PASSWORD`) |
| `AUTH_COOKIE_DAYS` | `90` | Persistent session cookie lifetime in days |
| `REFRESH_TZ` | `Asia/Hong_Kong` | IANA timezone for scheduled refreshes |
| `REFRESH_HOURS` | `6,18` | Comma-separated hours (`0–23`) to run incremental updates; empty disables |
| `FORCE_REFRESH_COOLDOWN` | `300` | Per-series manual refresh cooldown in seconds |
| `FORCE_REFRESH_WINDOW` | `600` | Sliding window (seconds) for global manual refresh budget |
| `FORCE_REFRESH_MAX_GLOBAL` | `10` | Max manual upstream fetches allowed globally per window |
| `YAHOO_MIN_DELAY` / `YAHOO_MAX_DELAY` | `1.5` / `2.5` | Jittered delay (seconds) between serial Yahoo requests |
| `YAHOO_429_COOLDOWN` | `1800` | Circuit breaker duration (seconds) after an HTTP 429 |
| `API_RATE_LIMIT_PER_MIN` | `120` | Per-IP `/api/*` rate limit per minute (reads `CF-Connecting-IP`) |
| `ENABLE_DOCS` | `false` | Set `1`/`true` to expose `/docs`, `/redoc`, and `/openapi.json` |

---

## Project Structure

```text
chart-lite/
├── app.py                              # FastAPI server, SQLite WAL cache, scheduler, auth & rate limits
├── static/
│   ├── index.html                      # Single-page layout & indicator param modal
│   ├── style.css                       # Light/dark CSS theme & responsive layout
│   ├── app.js                          # KLineChart v10 setup, SuperTrend, range stats & drawings
│   └── vendor/
│       ├── klinecharts.min.js          # KLineChart v10.1.1 (Apache-2.0)
│       └── KLINECHARTS-LICENSE
├── Dockerfile
├── requirements.txt
├── docker-compose.yml                  # Local development compose
└── docker-compose.cf-tunnel.yml.example# Production Cloudflare Tunnel compose template
```

---

## Notes & Licenses

- Market data is fetched from Yahoo Finance's unofficial chart endpoint for **personal research only** and does not constitute investment advice.
- Chart rendering is powered by [KLineChart](https://github.com/klinecharts/KLineChart) (Apache-2.0 License, see [`static/vendor/KLINECHARTS-LICENSE`](static/vendor/KLINECHARTS-LICENSE)).
