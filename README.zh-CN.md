[English](README.md) | **简体中文**

# ChartLite

一个轻量、自托管、零前端构建的**个人/家庭 TradingView 替代看盘工具**。基于 **FastAPI + SQLite (WAL) + KLineChart v10**，单容器即可运行，内置预压缩缓存、每日定时增量同步、保守限流保护，以及适配 Cloudflare Tunnel 零端口暴露的 90 天免登鉴权。

---

## 核心特性

- **流畅看盘体验**
  - 支持**日线 (`1d`) / 周线 (`1wk`)** 与 `6M`–`20Y` 区间快切（`10Y+` 自动切周线保证丝滑，可手动切回日线）。
  - 支持**对数坐标（Log）**切换与持久化，适合看 QQQ / BTC / 标普 500 长周期。
  - 支持**复权 / 不复权**毫秒级切换、**浅色 / 深色**主题，以及按标的自动适配 `2` 或 `3` 位小数精度。
- **无限叠加指标与在线参数调节**
  - 主/副图内置 **MA**、**EMA**、**BOLL**、**VOL**、**MACD**、**RSI**，并自定义实现了 **SuperTrend（超级趋势）**（Wilder RMA ATR、半透明红绿趋势带、随缩放密度自适应隐藏文字的 `BUY` / `SELL` 翻转标记）。
  - 工具栏支持点击 **「参数」** 在线修改 MA / EMA / SuperTrend / BOLL / RSI 周期，即时重绘并持久化。
  - 标的、周期、区间、复权、指标开关与参数均自动保存至浏览器 `localStorage` 与 URL Hash（如 `#QQQ/1d/1y`）。
- **可视区间实时统计与本地画线**
  - 缩放或左右拖动图表时，顶部统计栏实时计算当前可见区间的**最高价/最低价（含日期）**、**区间涨跌幅 (%)** 与**最大回撤 (%)**。
  - 支持趋势线、水平线、斐波那契回撤、画笔（按 `标的 / 周期 / 复权模式` 分别保存；按 `Esc` 取消未完成草稿，右键删除单条画线）。
- **高性能缓存与保守防限流数据管线**
  - 内存缓存预序列化 + 预压缩 **GZip** 字节流，命中缓存接口耗时约 **~1 ms**。
  - **每日两次定时增量更新**（默认 **HKT `06:00` & `18:00`**，即美股收盘后与亚欧盘时段）：串行请求带 `1.5–2.5s` 随机抖动，日常仅拉最近 14 天做 SQLite `UPSERT`，检测到分红/拆股自动校准单只全量，带防截断保护。
  - 遇上游 `HTTP 429` 自动触发 **30 分钟熔断冷却**；手动点击「刷新」带 **300 秒单标的冷却** + 全局预算限制，日常看盘 0 次上游请求。
  - **极低磁盘占用**：存满 18 个标的 × 25 年日周线仅 **~11 MB**（年增长约 `0.6 MB`）；每次刷新自动 `wal_checkpoint(TRUNCATE)`，配合 `--no-access-log` 与 `5m × 2` 日志轮转，单容器日志硬上限 **10 MB**。
- **面向家庭的轻量安全加固**
  - 本地运行默认免登录；配置 `AUTH_PASSWORD` 环境变量即可启用自适应深浅色的手机友好登录页（`/login`），签发 **90 天** `HttpOnly` HMAC 签名 Cookie（更新/重启容器不掉线）。
  - 内置登录连续输错 8 次锁定 IP（15 分钟）、识别 `CF-Connecting-IP` 的 `/api/*` 速率限制、安全响应头，默认关闭 `/docs` 与 `/openapi.json`。

---

## 追踪标的列表

统一维护在 [`app.py`](app.py) 的 `SYMBOLS` 字典中，前端启动自动从 `/api/symbols` 拉取：

| 分组 | 代码 | 显示简称 | 名称 | 小数精度 |
| :--- | :--- | :--- | :--- | :---: |
| **ETF** | `QQQ` | QQQ | Invesco QQQ Trust | 2 |
| | `QQQM` | QQQM | Invesco Nasdaq 100 ETF | 2 |
| | `VOO` | VOO | Vanguard S&P 500 ETF | 2 |
| | `SGOV` | SGOV | iShares 0-3 Month Treasury Bond ETF | 2 |
| **美股指数** | `^GSPC` | S&P 500 | S&P 500 | 2 |
| | `^NDX` | NDX | Nasdaq-100 | 2 |
| | `^IXIC` | IXIC | Nasdaq Composite | 2 |
| | `^DJI` | DJI | Dow Jones Industrial Average | 2 |
| | `^RUT` | RUT | Russell 2000 | 2 |
| **宏观** | `^VIX` | VIX | CBOE Volatility Index | 2 |
| | `^TNX` | TNX | US 10-Year Treasury Yield | 3 |
| | `DX-Y.NYB` | DXY | US Dollar Index (ICE) | 3 |
| | `TLT` | TLT | iShares 20+ Year Treasury Bond ETF | 2 |
| **贵金属** | `GC=F` | GOLD | Gold Futures (COMEX) | 2 |
| | `SI=F` | SILVER | Silver Futures (COMEX) | 3 |
| **加密** | `BTC-USD` | BTC | Bitcoin | 2 |
| | `ETH-USD` | ETH | Ethereum | 2 |
| | `ETC-USD` | ETC | Ethereum Classic | 3 |

---

## 本地快速启动

```bash
docker compose up -d --build
```

浏览器打开 <http://localhost:8080>。

若 `./data/chart.db` 尚无数据，首次启动会在后台以保守间隔拉取最多 25 年的日线和周线入库；后续重启直接从 SQLite 预热到内存，**0 次上游请求**。

---

## 远程 VPS 部署（Cloudflare Tunnel 零端口暴露）

使用仓库内的 [`docker-compose.cf-tunnel.yml.example`](docker-compose.cf-tunnel.yml.example) 可将 `chart-lite` 与 `cloudflared` 一起编排，**VPS 防火墙无需开放任何业务端口**：

1. 在 **Cloudflare Zero Trust → Networks → Tunnels** 创建一条隧道并复制 Token。
2. 在隧道的 **Public Hostname（公共主机名）** 中添加路由（如 `chart.example.com`），Service URL 填写：
   ```text
   http://chart-lite:8000
   ```
3. 在 VPS 上准备 `.env` 并复制 [`docker-compose.cf-tunnel.yml.example`](docker-compose.cf-tunnel.yml.example) 为 `docker-compose.yml`：
   ```bash
   mkdir -p ~/chart-lite/data && cd ~/chart-lite
   cat > .env << 'EOF'
   AUTH_PASSWORD=你的强密码
   CF_TUNNEL_TOKEN=eyJhIjoi...
   EOF
   chmod 600 .env
   docker compose pull && docker compose up -d
   ```
4. **后续升级镜像**（保留 `./data/chart.db` 与手机端 90 天登录态）：
   ```bash
   docker compose pull chart-lite && docker compose up -d chart-lite && docker image prune -f
   ```

---

## 环境变量说明

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `DATA_DIR` | `./data`（容器内 `/data`） | SQLite 数据库目录 |
| `AUTH_PASSWORD` | `""`（不启用） | 静态访问密码；设置后自动开启 `/login` 与 90 天登录态 |
| `AUTH_SECRET` | `""` | 可选额外 HMAC 密钥（默认由 `AUTH_PASSWORD` 确定性派生） |
| `AUTH_COOKIE_DAYS` | `90` | 登录 Cookie 有效天数 |
| `REFRESH_TZ` | `Asia/Hong_Kong` | 定时刷新时区 |
| `REFRESH_HOURS` | `6,18` | 每日定时增量刷新的小时列表（`0–23` 逗号分隔；留空关闭定时） |
| `FORCE_REFRESH_COOLDOWN` | `300` | 单标的手动刷新冷却秒数 |
| `FORCE_REFRESH_WINDOW` | `600` | 手动刷新全局限流滑动窗口（秒） |
| `FORCE_REFRESH_MAX_GLOBAL` | `10` | 窗口内允许手动触发上游抓取的最大次数 |
| `YAHOO_MIN_DELAY` / `YAHOO_MAX_DELAY` | `1.5` / `2.5` | 串行请求 Yahoo 之间的随机间隔（秒） |
| `YAHOO_429_COOLDOWN` | `1800` | 触发 Yahoo HTTP 429 后的熔断冷却时间（秒） |
| `API_RATE_LIMIT_PER_MIN` | `120` | 单 IP 每分钟 `/api/*` 请求上限（自动读取 `CF-Connecting-IP`） |
| `ENABLE_DOCS` | `false` | 设为 `1`/`true` 可开启 `/docs`、`/redoc` 与 `/openapi.json` |

---

## 目录结构

```text
chart-lite/
├── app.py                              # FastAPI 后端、SQLite WAL 缓存、定时任务、鉴权与限流
├── static/
│   ├── index.html                      # 单页结构与指标参数设置弹窗
│   ├── style.css                       # 浅/深色主题与移动端响应式样式
│   ├── app.js                          # KLineChart v10 初始化、SuperTrend、区间统计与画线
│   └── vendor/
│       ├── klinecharts.min.js          # KLineChart v10.1.1 (Apache-2.0)
│       └── KLINECHARTS-LICENSE
├── Dockerfile
├── requirements.txt
├── docker-compose.yml                  # 本地开发编排
└── docker-compose.cf-tunnel.yml.example# 远程 Cloudflare Tunnel 部署模板
```

---

## 免责声明与开源许可

- 行情数据来自 Yahoo Finance 非官方图表接口，**仅供个人研究与看盘学习，不构成任何投资建议**。
- 图表引擎基于 [KLineChart](https://github.com/klinecharts/KLineChart)（Apache-2.0 协议，见 [`static/vendor/KLINECHARTS-LICENSE`](static/vendor/KLINECHARTS-LICENSE)）。
