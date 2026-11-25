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

  const state = {
    theme: savedTheme === "dark" ? "dark" : "light",
    symbol: "QQQ",
    interval: "1d",
    adjusted: true,
    range: "1y",
    indicators: { ma: true, boll: false, vol: true, macd: false, rsi: false },
  };

  let chart = null;
  let loadSeq = 0;
  let loadingCount = 0;
  let restoring = false;
  let saveTimer = null;
  let toastTimer = null;
  let suspendSave = false;
  const activeIndicatorIds = new Map();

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

  async function fetchBars(symbol, interval) {
    const url = `/api/bars?symbol=${encodeURIComponent(symbol)}&interval=${encodeURIComponent(interval)}`;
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
    return payload;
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

  function updateRangeStats(label, bars) {
    if (!bars || !bars.length) {
      resetRangeStats();
      return;
    }
    let high = -Infinity;
    let low = Infinity;
    let highBar = null;
    let lowBar = null;
    for (const bar of bars) {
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
    chart.setBarSpace(barSpace);
    chart.scrollToRealTime(0);

    let label = RANGE_LABELS[state.range] || "";
    if (requested > n && n > 1) {
      const years = ((data[n - 1].timestamp - data[0].timestamp) / (365.25 * 86400 * 1000)).toFixed(1);
      label = `全部历史（约 ${years} 年）`;
    }
    updateRangeStats(label, data.slice(-count));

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
      hideToast();
      resetRangeStats();
      setLoading(true);
      try {
        const payload = await fetchBars(state.symbol, state.interval);
        if (seq !== loadSeq) {
          callback([], false);
          return;
        }
        callback(toKLine(payload.bars, state.adjusted), false);
        updateQuote(payload);
        setTimeout(() => {
          if (seq === loadSeq) {
            restoreOverlays();
            applyRange();
          }
        }, 80);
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

  function selectPeriod(interval) {
    if (interval === state.interval) return;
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

  function initChart() {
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

    chart.setSymbol({ ticker: state.symbol, pricePrecision: 2, volumePrecision: 0 });
    chart.setPeriod({ span: 1, type: "day" });
    chart.setDataLoader(dataLoader);
    applyIndicators();

    new ResizeObserver(() => {
      chart.resize();
      applyRange();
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