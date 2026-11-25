# ChartLite (MVP)

A small self-hosted TradingView-style daily chart for:

`QQQ` · `QQQM` · `VOO` · `SGOV` · `^GSPC` · `^NDX` · `^IXIC` · `^DJI` · `^RUT` · `^VIX` · `^TNX` · `DX-Y.NYB` · `TLT` · `GC=F` · `SI=F` · `BTC-USD` · `ETH-USD` · `ETC-USD`

## Run

```bash
docker compose up -d --build
```

Open <http://localhost:8080>.

## Features

- Daily / weekly candles, 6M / 1Y / 3Y / 5Y / 10Y / 15Y / 20Y range, adjusted close toggle, light/dark theme toggle
- MA(50/100/150/200), BOLL, VOL, MACD, RSI
- Range high/low stats with dates for the selected 6M–20Y window
- Trend line, horizontal line, Fibonacci, brush
- Drawings saved per symbol / timeframe / adjusted mode in the browser
- Server-side SQLite cache; refreshes Yahoo data every 6 hours

## Notes

- Data comes from Yahoo Finance's unofficial chart endpoint. Personal research only; it can rate-limit or change without notice.
- No authentication. Bind to localhost / trusted network only.
- Container stores its cache in `./data/chart.db`.