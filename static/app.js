(() => {
  "use strict";

  const SYMBOLS = [
    { symbol: "QQQ", label: "QQQ" },
    { symbol: "QQQM", label: "QQQM" },
    { symbol: "VOO", label: "VOO" },
    { symbol: "SGOV", label: "SGOV" },
    { symbol: "^GSPC", label: "S&P 500" },
    { symbol: "^NDX", label: "NDX" },
    { symbol: "^IXIC", label: "IXIC" },
    { symbol: "^DJI", label: "DJI" },
    { symbol: "^RUT", label: "RUT" },
    { symbol: "^VIX", label: "VIX" },
    { symbol: "^TNX", label: "TNX" },
    { symbol: "DX-Y.NYB", label: "DXY" },
    { symbol: "TLT", label: "TLT" },
    { symbol: "GC=F", label: "GOLD" },
    { symbol: "SI=F", label: "SILVER" },
    { symbol: "BTC-USD", label: "BTC" },
    { symbol: "ETH-USD", label: "ETH" },
    { symbol: "ETC-USD", label: "ETC" },
  ];

  const INDICATORS = {
    ma: { name: "MA", calcParams: [50, 100, 150, 200], paneId: "candle_pane" },
    supertrend: { name: "SUPERTREND", calcParams: [10, 3], paneId: "candle_pane" },
    boll: { name: "BOLL", paneId: "candle_pane" },
    vol: { name: "VOL" },
    macd: { name: "MACD" },
    rsi: { name: "RSI", calcParams: [14] },
  };

  const QUOTE_LABELS = {
    "^VIX": "VIX",
    "^TNX": "TNX",
    "DX-Y.NYB": "DXY",
    "GC=F": "GOLD",
    "SI=F": "SILVER",
    "BTC-USD": "BTC",
    "ETH-USD": "ETH",
    "ETC-USD": "ETC",
  };

  const savedTheme = (() => {
    try {
      return localStorage.getItem("chartlite:theme");
    } catch (_) {
      return null;
    }
  })();

  const savedLogScale = (() => {
    try {
      return localStorage.getItem("chartlite:logScale") === "1";
    } catch (_) {
      return false;
    }
  })();

  const state = {
    theme: savedTheme === "dark" ? "dark" : "light",
    symbol: "QQQ",
    interval: "1d",
    adjusted: true,
    logScale: savedLogScale,
    range: "1y",
    indicators: { ma: true, supertrend: true, boll: false, vol: true, macd: false, rsi: false },
  };

  let chart = null;
  let loadSeq = 0;
  let loadingCount = 0;
  let restoring = false;
  let saveTimer = null;
  let toastTimer = null;
  let suspendSave = false;
  let forceNextFetch = false;
  let autoWeekly = false;
  const activeIndicatorIds = new Map();
  const barsCache = new Map(); // `${symbol}:${interval}` -> { payload, adjBars, rawBars, cachedAt }
  const CLIENT_CACHE_TTL_MS = 5 * 60 * 1000;
  const STALE_CLIENT_CACHE_TTL_MS = 15 * 1000;
  const LONG_RANGES = new Set(["10y", "15y", "20y"]);

  const $ = (id) => document.getElementById(id);
  const chartEl = $("chart");
  const loadingEl = $("loading");
  const toastEl = $("toast");

  const overlayKey = () =>
    `chartlite:overlays:v2:${state.symbol}:${state.interval}:${state.adjusted ? "adj" : "raw"}`;

  function setLoading(on) {
    loadingCount = Math.max(0, loadingCount + (on ? 1 : -1));
    loadingEl.classList.toggle("hidden", loadingCount === 0);
  }

  function showToast(message, isError = false, ms = 3800) {
    toastEl.textContent = message;
    toastEl.classList.toggle("error", isError);
    toastEl.classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toastEl.classList.add("hidden"), ms);
  }

  function hideToast() {
    clearTimeout(toastTimer);
    toastEl.classList.add("hidden");
  }

  function fmtPrice(value) {
    return Number(value).toLocaleString("en-US", {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    });
  }

  function fmtDate(ts) {
    return new Date(ts).toLocaleDateString("zh-CN", {
      timeZone: "UTC",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
    });
  }

  function getCachedEntry(symbol, interval) {
    const key = `${symbol}:${interval}`;
    const entry = barsCache.get(key);
    if (!entry) return null;
    const ttl = entry.payload.stale ? STALE_CLIENT_CACHE_TTL_MS : CLIENT_CACHE_TTL_MS;
    if (Date.now() - entry.cachedAt > ttl) {
      barsCache.delete(key);
      return null;
    }
    return entry;
  }

  function getCachedKLine(entry, adjusted) {
    if (adjusted) {
      if (!entry.adjBars) entry.adjBars = toKLine(entry.payload.bars, true);
      return entry.adjBars;
    }
    if (!entry.rawBars) entry.rawBars = toKLine(entry.payload.bars, false);
    return entry.rawBars;
  }

  async function fetchBars(symbol, interval, force = false) {
    const url = `/api/bars?symbol=${encodeURIComponent(symbol)}&interval=${encodeURIComponent(interval)}${force ? "&force=1" : ""}`;
    const res = await fetch(url, { cache: "no-store" });
    let payload = null;
    try {
      payload = await res.json();
    } catch (_) {
      /* ignore */
    }
    if (!res.ok) {
      throw new Error((payload && payload.detail) || `请求失败 (${res.status})`);
    }
    const entry = { payload, adjBars: null, rawBars: null, cachedAt: Date.now() };
    barsCache.set(`${symbol}:${interval}`, entry);
    return entry;
  }

  function toKLine(bars, adjusted) {
    return bars.map((b) => {
      let factor = 1;
      if (adjusted && b.adjclose && b.close) factor = b.adjclose / b.close;
      return {
        timestamp: b.timestamp,
        open: b.open * factor,
        high: b.high * factor,
        low: b.low * factor,
        close: b.close * factor,
        volume: b.volume || 0,
      };
    });
  }

  function updateQuote(payload) {
    const bars = payload.bars;
    if (!bars || bars.length < 2) return;
    const q = payload.quote;
    const last = q ? { close: q.last, timestamp: q.timestamp } : bars[bars.length - 1];
    const change = q ? q.change : last.close - bars[bars.length - 2].close;
    const pct = q ? q.changePct : (bars[bars.length - 2].close ? (change / bars[bars.length - 2].close) * 100 : 0);

    $("quoteSymbol").textContent = QUOTE_LABELS[payload.symbol] || payload.symbol;
    $("quoteName").textContent = payload.name;
    $("quoteKind").textContent = payload.kind;
    $("quotePrice").textContent = fmtPrice(last.close);

    const changeEl = $("quoteChange");
    changeEl.textContent = `${change >= 0 ? "+" : ""}${fmtPrice(change)} (${change >= 0 ? "+" : ""}${pct.toFixed(2)}%)`;
    changeEl.classList.toggle("up", change >= 0);
    changeEl.classList.toggle("down", change < 0);

    $("quoteDate").textContent = `${fmtDate(last.timestamp)} 收盘`;
    $("staleNote").textContent = payload.stale ? "缓存数据" : "";

    if (payload.warning) showToast(payload.warning, true, 6000);
  }

  function serializableOverlays() {
    if (!chart) return [];
    return chart
      .getOverlays()
      .filter((o) => o.points && o.points.length > 0 && o.currentStep < 0)
      .map((o) => ({
        name: o.name,
        points: o.points.map((p) => ({ timestamp: p.timestamp, value: p.value })),
        lock: !!o.lock,
        visible: o.visible !== false,
      }));
  }

  function saveOverlaysNow() {
    if (!chart || restoring || suspendSave) return;
    try {
      const data = serializableOverlays();
      if (data.length) localStorage.setItem(overlayKey(), JSON.stringify(data));
      else localStorage.removeItem(overlayKey());
    } catch (err) {
      console.warn("save overlays failed", err);
    }
  }

  function scheduleSave() {
    if (restoring || suspendSave) return;
    clearTimeout(saveTimer);
    saveTimer = setTimeout(saveOverlaysNow, 60);
  }

  function overlayCallbacks() {
    return { onDrawEnd: scheduleSave, onRemoved: scheduleSave };
  }

  function clearToolUI() {
    document.querySelectorAll("[data-draw]").forEach((b) => b.classList.remove("active"));
  }

  function restoreOverlays() {
    if (!chart) return;
    clearTimeout(saveTimer);
    restoring = true;
    try {
      chart.removeOverlay();
      const raw = localStorage.getItem(overlayKey());
      if (!raw) return;
      const items = JSON.parse(raw);
      if (!Array.isArray(items)) return;
      for (const item of items) {
        if (!item || !item.name || !Array.isArray(item.points) || !item.points.length) continue;
        try {
          chart.createOverlay({
            name: item.name,
            points: item.points,
            lock: !!item.lock,
            visible: item.visible !== false,
            ...overlayCallbacks(),
          });
        } catch (err) {
          console.warn("restore overlay failed", item, err);
        }
      }
    } catch (err) {
      console.warn("restore overlays failed", err);
    } finally {
      restoring = false;
    }
  }

  function clearAllOverlays() {
    if (!chart) return;
    clearTimeout(saveTimer);
    suspendSave = true;
    try {
      chart.removeOverlay();
    } finally {
      suspendSave = false;
    }
  }

  const RANGE_BARS = {
    "6m": 126,
    "1y": 252,
    "3y": 756,
    "5y": 1260,
    "10y": 2520,
    "15y": 3780,
    "20y": 5040,
  };

  const RANGE_LABELS = {
    "6m": "近 6 个月",
    "1y": "近 1 年",
    "3y": "近 3 年",
    "5y": "近 5 年",
    "10y": "近 10 年",
    "15y": "近 15 年",
    "20y": "近 20 年",
  };

  function resetRangeStats() {
    $("rangeStatsLabel").textContent = "区间统计";
    $("rangeHigh").textContent = "—";
    $("rangeLow").textContent = "—";
    $("rangeHighDate").textContent = "";
    $("rangeLowDate").textContent = "";
  }

  function updateRangeStats(label, bars, startIdx = 0, endIdx = bars ? bars.length : 0) {
    if (!bars || startIdx >= endIdx) {
      resetRangeStats();
      return;
    }
    let high = -Infinity;
    let low = Infinity;
    let highBar = null;
    let lowBar = null;
    for (let i = startIdx; i < endIdx; i++) {
      const bar = bars[i];
      if (bar.high > high) {
        high = bar.high;
        highBar = bar;
      }
      if (bar.low < low) {
        low = bar.low;
        lowBar = bar;
      }
    }
    if (!Number.isFinite(high) || !Number.isFinite(low)) {
      resetRangeStats();
      return;
    }
    $("rangeStatsLabel").textContent = `区间统计 · ${label}`;
    $("rangeHigh").textContent = fmtPrice(high);
    $("rangeHighDate").textContent = highBar ? fmtDate(highBar.timestamp) : "";
    $("rangeLow").textContent = fmtPrice(low);
    $("rangeLowDate").textContent = lowBar ? fmtDate(lowBar.timestamp) : "";
  }

  function applyRange(notify = false) {
    if (!chart) return;
    const data = chart.getDataList();
    const n = data.length;
    if (!n) return;
    let requested = RANGE_BARS[state.range] || 252;
    if (state.interval === "1wk") requested = Math.round(requested / 5);
    const count = Math.min(requested, n);
    const width = (chart.getSize() || {}).width || chartEl.clientWidth || 1000;
    const barSpace = Math.max(0.2, Math.min(50, (width - 70) / Math.max(count, 1)));

    const vr = chart.getVisibleRange();
    const atRightEdge = vr && vr.to >= n;
    chart.setBarSpace(barSpace);
    if (!atRightEdge) {
      chart.scrollToRealTime(0);
    }

    let label = RANGE_LABELS[state.range] || "";
    if (requested > n && n > 1) {
      const years = ((data[n - 1].timestamp - data[0].timestamp) / (365.25 * 86400 * 1000)).toFixed(1);
      label = `全部历史（约 ${years} 年）`;
    }
    updateRangeStats(label, data, n - count, n);

    if (notify && requested > n) {
      const first = data[0]?.timestamp;
      if (first) {
        const years = ((Date.now() - first) / (365.25 * 86400 * 1000)).toFixed(1);
        showToast(`该标的仅有约 ${years} 年数据，已显示全部`, false, 4500);
      }
    }
  }

  function setIndicatorEnabled(key, enabled) {
    if (!chart) return;
    const config = INDICATORS[key];
    if (!config) return;
    const existingId = activeIndicatorIds.get(key);
    if (enabled) {
      if (existingId) return;
      // Pass isStack = true so main-pane indicators (e.g. MA + BOLL) stack instead of overwriting each other.
      const id = chart.createIndicator({ ...config }, true);
      if (id) activeIndicatorIds.set(key, id);
    } else {
      if (!existingId) return;
      chart.removeIndicator({ id: existingId });
      activeIndicatorIds.delete(key);
    }
  }

  function applyIndicators() {
    if (!chart) return;
    for (const key of Object.keys(INDICATORS)) {
      setIndicatorEnabled(key, !!state.indicators[key]);
    }
  }

  const dataLoader = {
    getBars: async ({ type, callback }) => {
      if (type !== "init") {
        callback([], false);
        return;
      }
      const seq = ++loadSeq;
      const force = forceNextFetch;
      forceNextFetch = false;

      const applyEntry = (entry) => {
        const kline = getCachedKLine(entry, state.adjusted);
        callback(kline, false);
        updateQuote(entry.payload);
        applyRange();
        restoreOverlays();
        if (force && !entry.payload.warning) {
          showToast("已刷新最新数据", false, 2200);
        }
      };

      if (!force) {
        const cached = getCachedEntry(state.symbol, state.interval);
        if (cached) {
          applyEntry(cached);
          return;
        }
      }

      hideToast();
      resetRangeStats();
      setLoading(true);
      try {
        const entry = await fetchBars(state.symbol, state.interval, force);
        if (seq !== loadSeq) {
          callback([], false);
          return;
        }
        applyEntry(entry);
      } catch (err) {
        console.error(err);
        showToast(`加载失败：${err.message}`, true, 7000);
        callback([], false);
      } finally {
        setLoading(false);
      }
    },
  };

  function buildSymbolTabs() {
    const nav = $("symbolTabs");
    for (const item of SYMBOLS) {
      const btn = document.createElement("button");
      btn.textContent = item.label;
      btn.dataset.symbol = item.symbol;
      btn.title = item.symbol;
      btn.addEventListener("click", () => selectSymbol(item.symbol));
      nav.appendChild(btn);
    }
  }

  function updateSymbolTabs() {
    document.querySelectorAll("#symbolTabs button").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.symbol === state.symbol);
    });
  }

  function selectSymbol(symbol) {
    if (symbol === state.symbol) return;
    hideToast();
    saveOverlaysNow();
    clearToolUI();
    clearAllOverlays();
    state.symbol = symbol;
    updateSymbolTabs();
    chart.setSymbol({ ticker: symbol, pricePrecision: 2, volumePrecision: 0 });
  }

  function selectPeriod(interval, { isAuto = false } = {}) {
    if (interval === state.interval) return;
    if (!isAuto) autoWeekly = false;
    hideToast();
    saveOverlaysNow();
    clearToolUI();
    clearAllOverlays();
    state.interval = interval;
    document.querySelectorAll("#periodGroup .seg").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.period === interval);
    });
    chart.setPeriod({ span: 1, type: interval === "1wk" ? "week" : "day" });
  }

  function refreshData() {
    saveOverlaysNow();
    clearAllOverlays();
    barsCache.delete(`${state.symbol}:${state.interval}`);
    forceNextFetch = true;
    chart.resetData();
  }

  const CHART_THEMES = {
    light: {
      grid: {
        horizontal: { color: "#eef2f7" },
        vertical: { color: "#eef2f7" },
      },
      candle: {
        bar: {
          upColor: "#0f9d76",
          downColor: "#e5484d",
          noChangeColor: "#94a3b8",
          upBorderColor: "#0f9d76",
          downBorderColor: "#e5484d",
          noChangeBorderColor: "#94a3b8",
          upWickColor: "#0f9d76",
          downWickColor: "#e5484d",
          noChangeWickColor: "#94a3b8",
        },
        priceMark: {
          high: { show: false },
          low: { show: false },
          last: { text: { color: "#ffffff", backgroundColor: "#2962ff" } },
        },
        tooltip: {
          text: { color: "#334155" },
          rect: { color: "#ffffff", borderColor: "#dde5f0" },
        },
      },
      xAxis: {
        axisLine: { color: "#dde5f0" },
        tickLine: { color: "#dde5f0" },
        tickText: { color: "#64748b" },
      },
      yAxis: {
        axisLine: { color: "#dde5f0" },
        tickLine: { color: "#dde5f0" },
        tickText: { color: "#64748b" },
      },
      crosshair: {
        horizontal: {
          line: { color: "#94a3b8" },
          text: { color: "#1f2937", backgroundColor: "#e2e8f0" },
        },
        vertical: {
          line: { color: "#94a3b8" },
          text: { color: "#1f2937", backgroundColor: "#e2e8f0" },
        },
      },
      separator: { color: "#e8edf5" },
      indicator: {
        tooltip: { text: { color: "#334155" } },
      },
    },
    dark: {
      grid: {
        horizontal: { color: "#182131" },
        vertical: { color: "#182131" },
      },
      candle: {
        bar: {
          upColor: "#26a69a",
          downColor: "#ef5350",
          noChangeColor: "#8a94a6",
          upBorderColor: "#26a69a",
          downBorderColor: "#ef5350",
          noChangeBorderColor: "#8a94a6",
          upWickColor: "#26a69a",
          downWickColor: "#ef5350",
          noChangeWickColor: "#8a94a6",
        },
        priceMark: {
          high: { show: false },
          low: { show: false },
          last: { text: { color: "#ffffff", backgroundColor: "#2962ff" } },
        },
        tooltip: {
          text: { color: "#c3ccdb" },
          rect: { color: "#0e1420", borderColor: "#26344a" },
        },
      },
      xAxis: {
        axisLine: { color: "#26344a" },
        tickLine: { color: "#26344a" },
        tickText: { color: "#7d8ca3" },
      },
      yAxis: {
        axisLine: { color: "#26344a" },
        tickLine: { color: "#26344a" },
        tickText: { color: "#7d8ca3" },
      },
      crosshair: {
        horizontal: {
          line: { color: "#4b5b73" },
          text: { color: "#e2e8f0", backgroundColor: "#26344a" },
        },
        vertical: {
          line: { color: "#4b5b73" },
          text: { color: "#e2e8f0", backgroundColor: "#26344a" },
        },
      },
      separator: { color: "#182131" },
      indicator: {
        tooltip: { text: { color: "#c3ccdb" } },
      },
    },
  };

  function applyTheme(theme, persist = true) {
    state.theme = theme;
    document.documentElement.classList.toggle("theme-dark", theme === "dark");
    const btn = $("themeBtn");
    if (btn) {
      btn.textContent = theme === "dark" ? "浅色" : "深色";
      btn.title = theme === "dark" ? "切换到浅色配色" : "切换到深色配色";
    }
    if (chart) chart.setStyles(CHART_THEMES[theme]);
    if (persist) {
      try {
        localStorage.setItem("chartlite:theme", theme);
      } catch (_) {
        /* ignore */
      }
    }
  }

  function applyLogScale(enabled, persist = true) {
    state.logScale = !!enabled;
    const btn = $("logScaleBtn");
    if (btn) {
      btn.classList.toggle("active", state.logScale);
      btn.setAttribute("aria-pressed", state.logScale ? "true" : "false");
      btn.title = state.logScale
        ? "当前：对数坐标（点击切回线性坐标）"
        : "当前：线性坐标（点击切换对数坐标，适合长周期）";
    }
    if (chart) {
      chart.overrideYAxis({
        paneId: "candle_pane",
        name: state.logScale ? "logarithm" : "normal",
      });
    }
    if (persist) {
      try {
        localStorage.setItem("chartlite:logScale", state.logScale ? "1" : "0");
      } catch (_) {
        /* ignore */
      }
    }
  }

  let supertrendRegistered = false;

  function registerSuperTrend() {
    if (supertrendRegistered || !window.klinecharts || !klinecharts.registerIndicator) return;
    supertrendRegistered = true;

    const getPalette = () =>
      state.theme === "dark"
        ? {
            up: "#26a69a",
            down: "#ef5350",
            upFill: "rgba(38, 166, 154, 0.10)",
            downFill: "rgba(239, 83, 80, 0.10)",
            text: "#ffffff",
          }
        : {
            up: "#0f9d76",
            down: "#e5484d",
            upFill: "rgba(15, 157, 118, 0.09)",
            downFill: "rgba(229, 72, 77, 0.09)",
            text: "#ffffff",
          };

    const drawRoundedRect = (ctx, x, y, w, h, r) => {
      ctx.beginPath();
      ctx.moveTo(x + r, y);
      ctx.lineTo(x + w - r, y);
      ctx.quadraticCurveTo(x + w, y, x + w, y + r);
      ctx.lineTo(x + w, y + h - r);
      ctx.quadraticCurveTo(x + w, y + h, x + w - r, y + h);
      ctx.lineTo(x + r, y + h);
      ctx.quadraticCurveTo(x, y + h, x, y + h - r);
      ctx.lineTo(x, y + r);
      ctx.quadraticCurveTo(x, y, x + r, y);
      ctx.closePath();
    };

    klinecharts.registerIndicator({
      name: "SUPERTREND",
      shortName: "ST",
      series: "price",
      calcParams: [10, 3],
      precision: 2,
      shouldOhlc: true,
      figures: [
        { key: "up", title: "UP: ", type: "line" },
        { key: "dn", title: "DN: ", type: "line" },
      ],
      calc: (dataList, indicator) => {
        const period = Math.max(1, Math.round(Number(indicator.calcParams[0]) || 10));
        const factor = Number(indicator.calcParams[1]) || 3;
        const n = dataList.length;
        const result = new Array(n);

        let sumTr = 0;
        let atr = 0;
        let prevFinalUpper = 0;
        let prevFinalLower = 0;
        let prevDir = 0;

        for (let i = 0; i < n; i++) {
          const bar = dataList[i];
          const prevClose = i > 0 ? dataList[i - 1].close : bar.close;
          const tr =
            i === 0
              ? bar.high - bar.low
              : Math.max(
                  bar.high - bar.low,
                  Math.abs(bar.high - prevClose),
                  Math.abs(bar.low - prevClose)
                );

          if (i < period - 1) {
            sumTr += tr;
            result[i] = {};
            continue;
          }

          if (i === period - 1) {
            sumTr += tr;
            atr = sumTr / period;
          } else {
            atr = (atr * (period - 1) + tr) / period;
          }

          const hl2 = (bar.high + bar.low) / 2;
          const basicUpper = hl2 + factor * atr;
          const basicLower = hl2 - factor * atr;

          let finalUpper = basicUpper;
          let finalLower = basicLower;
          if (prevDir !== 0) {
            finalUpper =
              basicUpper < prevFinalUpper || prevClose > prevFinalUpper
                ? basicUpper
                : prevFinalUpper;
            finalLower =
              basicLower > prevFinalLower || prevClose < prevFinalLower
                ? basicLower
                : prevFinalLower;
          }

          let dir;
          if (prevDir === 0) {
            dir = bar.close >= hl2 ? 1 : -1;
          } else if (prevDir === 1) {
            dir = bar.close < finalLower ? -1 : 1;
          } else {
            dir = bar.close > finalUpper ? 1 : -1;
          }

          const st = dir === 1 ? finalLower : finalUpper;
          const signal = prevDir !== 0 && dir !== prevDir ? (dir === 1 ? "BUY" : "SELL") : null;

          result[i] = {
            up: dir === 1 ? st : undefined,
            dn: dir === -1 ? st : undefined,
            st,
            hl2,
            dir,
            signal,
          };

          prevFinalUpper = finalUpper;
          prevFinalLower = finalLower;
          prevDir = dir;
        }
        return result;
      },
      createTooltipDataSource: ({ crosshair, indicator }) => {
        const result = indicator.result || [];
        let idx = crosshair && typeof crosshair.dataIndex === "number" ? crosshair.dataIndex : -1;
        if (idx < 0 || idx >= result.length) idx = result.length - 1;
        const item = result[idx];
        const paramsText = `(${indicator.calcParams.join(", ")})`;
        if (!item || typeof item.st !== "number") {
          return { name: "ST", calcParamsText: paramsText, legends: [] };
        }
        const pal = getPalette();
        const color = item.dir === 1 ? pal.up : pal.down;
        const dirText = item.dir === 1 ? "多头" : "空头";
        const legends = [
          {
            title: { text: `${dirText} `, color },
            value: { text: fmtPrice(item.st), color },
          },
        ];
        if (item.signal) {
          legends.push({
            title: { text: "信号 ", color },
            value: { text: item.signal, color },
          });
        }
        return { name: "ST", calcParamsText: paramsText, legends };
      },
      draw: ({ ctx, chart: c, indicator, bounding, xAxis, yAxis }) => {
        const result = indicator.result;
        if (!result || !result.length) return true;
        const vr = c.getVisibleRange();
        if (!vr) return true;

        const from = Math.max(0, vr.from - 1);
        const to = Math.min(result.length - 1, vr.to + 1);
        if (from > to) return true;

        const pal = getPalette();
        const barSpace = (c.getBarSpace() || {}).bar || 6;

        // 1. Collect contiguous same-direction segments in the visible window.
        const segments = [];
        let seg = null;
        for (let i = from; i <= to; i++) {
          const item = result[i];
          if (!item || typeof item.st !== "number") {
            seg = null;
            continue;
          }
          const x = xAxis.convertToPixel(i);
          const ySt = yAxis.convertToPixel(item.st);
          const yMid = yAxis.convertToPixel(item.hl2);
          if (!seg || seg.dir !== item.dir) {
            seg = { dir: item.dir, pts: [] };
            segments.push(seg);
          }
          seg.pts.push({ x, ySt, yMid, signal: item.signal });
        }

        // 2. Subtle translucent ribbon fill between hl2 and SuperTrend line.
        for (const s of segments) {
          if (s.pts.length < 2) continue;
          ctx.beginPath();
          ctx.moveTo(s.pts[0].x, s.pts[0].ySt);
          for (let i = 1; i < s.pts.length; i++) {
            ctx.lineTo(s.pts[i].x, s.pts[i].ySt);
          }
          for (let i = s.pts.length - 1; i >= 0; i--) {
            ctx.lineTo(s.pts[i].x, s.pts[i].yMid);
          }
          ctx.closePath();
          ctx.fillStyle = s.dir === 1 ? pal.upFill : pal.downFill;
          ctx.fill();
        }

        // 3. Crisp segmented trend line (green up / red down).
        ctx.lineWidth = barSpace < 2 ? 1.5 : 2;
        ctx.lineJoin = "round";
        ctx.lineCap = "round";
        for (const s of segments) {
          if (!s.pts.length) continue;
          const color = s.dir === 1 ? pal.up : pal.down;
          ctx.strokeStyle = color;
          if (s.pts.length === 1) {
            ctx.beginPath();
            ctx.arc(s.pts[0].x, s.pts[0].ySt, 2, 0, Math.PI * 2);
            ctx.fillStyle = color;
            ctx.fill();
            continue;
          }
          ctx.beginPath();
          ctx.moveTo(s.pts[0].x, s.pts[0].ySt);
          for (let i = 1; i < s.pts.length; i++) {
            ctx.lineTo(s.pts[i].x, s.pts[i].ySt);
          }
          ctx.stroke();
        }

        // 4. BUY / SELL flip signals (adaptive density so zoomed-out charts stay clean).
        const showBadge = barSpace >= 4;
        const showMarker = barSpace >= 1.4;
        if (showMarker) {
          ctx.font = "600 10px -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif";
          ctx.textAlign = "center";
          ctx.textBaseline = "middle";

          let lastLabelX = -Infinity;
          for (const s of segments) {
            for (const p of s.pts) {
              if (!p.signal) continue;
              const isBuy = p.signal === "BUY";
              const color = isBuy ? pal.up : pal.down;

              // Anchor dot on the SuperTrend flip point.
              ctx.beginPath();
              ctx.arc(p.x, p.ySt, showBadge ? 3.2 : 2.4, 0, Math.PI * 2);
              ctx.fillStyle = color;
              ctx.fill();

              if (!showBadge || Math.abs(p.x - lastLabelX) < 38) continue;
              lastLabelX = p.x;

              const label = isBuy ? "BUY" : "SELL";
              const padX = 5;
              const pillH = 16;
              const textW = ctx.measureText(label).width;
              const pillW = Math.ceil(textW + padX * 2);
              const arrowSize = 4;
              const gap = 5;

              let pillY = isBuy
                ? p.ySt + gap + arrowSize
                : p.ySt - gap - arrowSize - pillH;
              pillY = Math.max(4, Math.min(bounding.height - pillH - 4, pillY));
              const pillX = Math.max(
                2,
                Math.min(bounding.width - pillW - 2, Math.round(p.x - pillW / 2))
              );

              // Small directional triangle pointing toward the flip candle.
              ctx.beginPath();
              if (isBuy) {
                ctx.moveTo(p.x, pillY - arrowSize);
                ctx.lineTo(p.x - arrowSize, pillY + 0.5);
                ctx.lineTo(p.x + arrowSize, pillY + 0.5);
              } else {
                const bottomY = pillY + pillH;
                ctx.moveTo(p.x, bottomY + arrowSize);
                ctx.lineTo(p.x - arrowSize, bottomY - 0.5);
                ctx.lineTo(p.x + arrowSize, bottomY - 0.5);
              }
              ctx.closePath();
              ctx.fillStyle = color;
              ctx.fill();

              // Rounded BUY / SELL pill.
              drawRoundedRect(ctx, pillX, pillY, pillW, pillH, 4);
              ctx.fillStyle = color;
              ctx.fill();

              ctx.fillStyle = pal.text;
              ctx.fillText(label, pillX + pillW / 2, pillY + pillH / 2 + 0.5);
            }
          }
        }

        return true;
      },
    });
  }

  function initChart() {
    registerSuperTrend();
    chart = klinecharts.init("chart", {
      timezone: "UTC",
      styles: CHART_THEMES[state.theme],
      layout: {
        barSpaceLimit: { min: 0.2, max: 50 },
      },
    });

    if (!chart) {
      showToast("图表初始化失败", true, 10000);
      return;
    }

    // Exposed for debugging in the browser console; harmless in production.
    window.__chart = chart;
    window.__state = state;

    applyTheme(state.theme, false);
    applyLogScale(state.logScale, false);

    chart.setSymbol({ ticker: state.symbol, pricePrecision: 2, volumePrecision: 0 });
    chart.setPeriod({ span: 1, type: "day" });
    chart.setDataLoader(dataLoader);
    applyIndicators();

    let lastWidth = chartEl.clientWidth;
    let lastHeight = chartEl.clientHeight;
    let resizeRaf = 0;
    let rangeResizeTimer = null;
    new ResizeObserver(() => {
      const w = chartEl.clientWidth;
      const h = chartEl.clientHeight;
      if (w === lastWidth && h === lastHeight) return;
      const widthChanged = w !== lastWidth;
      lastWidth = w;
      lastHeight = h;
      if (!resizeRaf) {
        resizeRaf = requestAnimationFrame(() => {
          resizeRaf = 0;
          chart.resize();
        });
      }
      if (widthChanged) {
        clearTimeout(rangeResizeTimer);
        rangeResizeTimer = setTimeout(() => applyRange(), 100);
      }
    }).observe(chartEl);
  }

  function bindUI() {
    $("adjustedToggle").addEventListener("change", (e) => {
      hideToast();
      saveOverlaysNow();
      clearToolUI();
      clearAllOverlays();
      state.adjusted = e.target.checked;
      chart.resetData();
    });

    $("refreshBtn").addEventListener("click", refreshData);
    $("themeBtn").addEventListener("click", () => {
      applyTheme(state.theme === "dark" ? "light" : "dark");
    });
    const logScaleBtn = $("logScaleBtn");
    if (logScaleBtn) {
      logScaleBtn.addEventListener("click", () => {
        applyLogScale(!state.logScale);
      });
    }
    $("clearDraw").addEventListener("click", () => {
      clearAllOverlays();
      localStorage.removeItem(overlayKey());
      clearToolUI();
      showToast("已清除本图划线");
    });

    document.querySelectorAll("#periodGroup .seg").forEach((btn) => {
      btn.addEventListener("click", () => selectPeriod(btn.dataset.period));
    });

    document.querySelectorAll("#rangeGroup .seg").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.range = btn.dataset.range;
        hideToast();
        document.querySelectorAll("#rangeGroup .seg").forEach((b) => {
          b.classList.toggle("active", b.dataset.range === state.range);
        });
        if (LONG_RANGES.has(state.range) && state.interval === "1d") {
          autoWeekly = true;
          selectPeriod("1wk", { isAuto: true });
          showToast("长区间（10Y+）已自动切至周线以保证流畅，可手动切回日线", false, 3200);
          return;
        }
        if (!LONG_RANGES.has(state.range) && state.interval === "1wk" && autoWeekly) {
          autoWeekly = false;
          selectPeriod("1d", { isAuto: true });
          return;
        }
        applyRange(true);
      });
    });

    document.querySelectorAll("[data-indicator]").forEach((input) => {
      input.addEventListener("change", () => {
        const key = input.dataset.indicator;
        state.indicators[key] = input.checked;
        setIndicatorEnabled(key, input.checked);
      });
    });

    document.querySelectorAll("[data-draw]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const name = btn.dataset.draw;
        document.querySelectorAll("[data-draw]").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        chart.createOverlay({
          name,
          onDrawEnd: () => {
            scheduleSave();
            clearToolUI();
          },
          onRemoved: scheduleSave,
        });
      });
    });

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") clearToolUI();
    });

    window.addEventListener("beforeunload", saveOverlaysNow);
  }

  buildSymbolTabs();
  updateSymbolTabs();
  initChart();
  bindUI();
})();