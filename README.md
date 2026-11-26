# ChartLite

A self-hosted TradingView-style chart for personal tracking of US ETFs, indices, macro yields/FX, precious metals, and crypto:

`QQQ` · `QQQM` · `VOO` · `SGOV` · `^GSPC` · `^NDX` · `^IXIC` · `^DJI` · `^RUT` · `^VIX` · `^TNX` · `DX-Y.NYB` · `TLT` · `GC=F` · `SI=F` · `BTC-USD` · `ETH-USD` · `ETC-USD`

## Local Run

```bash
docker compose up -d --build
```

Open <http://localhost:8080>.

## Features

- Daily / weekly candles, `6M`–`20Y` presets (10Y+ auto-switches to weekly for smooth rendering), Log scale toggle, adjusted close toggle, light/dark themes
- **Indicators**: `MA`, `EMA`, `SuperTrend` (trend ribbon + `BUY`/`SELL` flip badges), `BOLL`, `VOL`, `MACD`, `RSI`, plus an online **参数** modal to customize periods
- **Live Range Stats**: Visible-window high/low with dates, return %, and max drawdown %
- **Drawings**: Trend line, horizontal line, Fibonacci, brush (saved per symbol / timeframe / adjusted mode in browser)
- **Conservative Scheduled Cache**: Stores history in `./data/chart.db` (SQLite WAL), performs incremental upserts twice daily at **HKT 06:00 & 18:00** (post-US close + Asia/EU session) with jittered delays, HTTP 429 circuit breaker, and manual refresh cooldown (`300s` per series)
- **Optional Static Password Auth**: Set `AUTH_PASSWORD` to enable a mobile-friendly login page with a **90-day** `HttpOnly` signed session cookie, login brute-force lockout, and Cloudflare IP rate limiting (`CF-Connecting-IP`)

## Remote Deployment with Cloudflare Tunnel

Use [docker-compose.cf-tunnel.yml.example](docker-compose.cf-tunnel.yml.example) to run `chart-lite` alongside `cloudflared` with **zero public ports exposed**:

1. In Cloudflare Zero Trust -> **Tunnels**, create a tunnel and point your Public Hostname (e.g. `chart.example.com`) to `http://chart-lite:8000`.
2. Put `AUTH_PASSWORD=...` and `CF_TUNNEL_TOKEN=...` into `.env`.
3. Copy `docker-compose.cf-tunnel.yml.example` to `docker-compose.yml` and run `docker compose up -d`.

## Notes

- Data comes from Yahoo Finance's unofficial chart endpoint. Personal research only; it can rate-limit or change without notice.
- Container stores its cache in `./data/chart.db`.
