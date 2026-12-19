# Quant Desk Trader

Multi-asset intraday research, paper-execution, and analytics terminal covering **BTC/USD (Perpetual)**, **XAU/USD (Spot Gold)**, and **NIFTY 50 (NSE Options & Index)** on a single Python + SQLite + HTML5 stack with real-time Server-Sent Events (SSE).

> **Execution Notice:** By default, Quant Desk Trader runs in **Paper / Simulated Execution** mode (`PAPER_SIMULATED`), recording signals and simulated fills in `data/intraday.db` rather than routing live brokerage orders.

---

## Core Capabilities

### 1. Multi-Asset Strategy & Market Structure
* **Execution Timeframes (`5M` & `1M`) + `15M` HTF Context**:
  * **15M Higher-Timeframe Bias (`15M & Guards`)**: Feeds trend regime context (`MarketRegimeAgent`) and multi-factor confidence scoring without executing 15M positions directly.
  * **5M Trend Expansion & 1M Fast Scalp**: Evaluates both timeframes independently across Supertrend, 9/20/50 EMA pullbacks, VWAP fades, 50% FVG equilibrium zones, RSI hooks/divergences, and liquidity sweeps via [`btc_engine/confidence_scorer.py`](btc_engine/confidence_scorer.py) (`>= 60%` confidence gate).
* **Market Session & Weekend Sentinels**:
  * **BTC/USD**: 24/7 scanning with `MacroNewsSentinel` (±15m macro news blackout) and funding/CVD flow filters.
  * **XAU/USD (Gold)**: Enforces 24/5 market hours via [`is_gold_market_open`](backend/multi_asset_manager.py); closed weekends (Saturday `03:30 IST` through Monday `03:30 IST`) freeze new bot signals.
  * **NIFTY 50 (NSE)**: Live NSE cash window (`09:15 – 15:15 IST`), auto-square-off sentinel (`indian_engine/auto_exit_sentinel.py`), options ITM/ATM/OTM strike selector & Open Interest ladder (`indian_engine/options_oi.py`), and an optional after-hours simulation toggle (`NIFTY After-Hours Sim`).

### 2. Position Lifecycle, Scaling & Risk Controls (`backend/signal_executor.py`)
* **Two-Stage Profit Scaling**: Takes 50% partial profit at `TP1 (1.0R)` and leaves a 50% runner targeting `TP2` (`1.85R` baseline) with dynamic runner trailing (`45%` of favorable excursion above entry).
* **Dynamic 1R Breakeven (BE) Trail**: Arms automatically at `max(0.06%, min(initial_risk_pct * 0.85, 0.22%))` favorable move, dragging stop loss to `Entry ± 0.025%` (`$` assets) or `± 0.020%` (`₹` NIFTY). Note that exit fees (`0.03%` BTC, `0.02%` Gold & NIFTY) still apply on BE exits.
* **Intraday Time-Stop (TTL)**: Automatically expires stale `BOT_AUTO` positions (`15m` pre-TP1 / `60m` runner on `1M`; `60m` / `180m` on `5M`).
* **Dynamic Playbook & Guardrails**: The right-hand **Playbook** panel anchors BE trigger math to the active position's entry/stop (or live spot when idle) and covers bi-directional **LONG & SHORT** trigger conditions.

### 3. Dual Ledger, Grouped Position Audit & Manual Desk
* **Section 1 — Bot Auto-Executed Trades Ledger**:
  * Displays active and closed `BOT_AUTO` positions (`ALL`, `5M`, or `1M` filter), one-click manual `EXIT` on open trades, an `Auto Bot: ON / PAUSED` toggle, and IST date-range cleanup (`Clear Logs`).
  * Aggregates header metrics (`Closed Pos`, `Win Rate`, `Net PnL`) by **grouped position ID** (`signal_id`) with `50%` leg weighting for partial + runner splits instead of double-counting raw leg rows.
  * **Position-Grouped Outcome & Cost Audit (`📊 Outcome & Cost Audit`)**: Powered by [`backend/trade_analytics.py`](backend/trade_analytics.py) and `GET /api/trade_analytics`, contrasting naive leg-row totals against grouped closed positions, separating realized vs. open/partial-open exposure, comparing `1M` vs `5M`, isolating stale `>120m` TTL outliers, and stress-testing **4 cost regimes** (`Gross 0%`, `Bot Sim 0.03%/0.02%`, `Maker+Taker+Slip 0.085%`, `Taker Stress 0.14%`).
* **Section 2 — User Manual Desk**:
  * Quick manual `BUY` / `SELL` ticket with live **Notional, Margin @ Leverage, `1R` Risk, Est. Fee (`0.03%` / `0.02%`), and Auto Level Preview** (`0.20%` BTC / `0.12%` Gold / `0.10%` NIFTY fixed-percentage default SL with `1.0R` TP1 / `1.85R` TP2 when blank).
  * Client-side SL/TP side validation and confirmation prompts before submitting manual orders, exiting open trades, or deleting ledger logs.

---

## Repository Structure

```text
IntradayTrade/
├── run.py                         # Primary launcher (DB + MultiAssetManager + HTTP/SSE Server)
├── main.py                        # Alternate BTC-only runner
├── Dockerfile                     # Python 3.11-slim container definition (PORT=8080, TZ=Asia/Kolkata)
├── docker-compose.yml             # Service definition (`quant-desk-trader`) with ./data:/app/data volume
├── deploy.sh                      # Remote rsync/tar + Docker Compose build & deploy script
├── requirements.txt               # Zero external dependencies required (Python 3.8+ stdlib)
├── backend/
│   ├── server.py                  # Multi-threaded HTTP & SSE server + REST endpoints
│   ├── multi_asset_manager.py     # Coordinates BTC, NIFTY, GOLD engines + weekend/status telemetry
│   ├── live_engine.py             # Continuous BTC 1M/5M scan & tick lifecycle
│   ├── live_feed.py               # Live exchange WebSocket/REST + fallback simulation feed
│   ├── candle_aggregator.py       # Tick-to-OHLCV bar builder (1m, 5m, 15m)
│   ├── signal_executor.py         # Shared TP1 partial, BE trail, SL, TP2, TTL & manual execution
│   ├── trade_analytics.py         # Read-only grouped-position & cost-sensitivity audit engine
│   ├── news_calendar.py           # Macro news blackout sentinel
│   └── database/
│       └── db.py                  # Thread-safe SQLite schema (`candles`, `signals`, `trades`, `agent_regime_logs`)
├── btc_engine/
│   ├── indicators.py              # EMA, ATR, RSI, Supertrend, FVG, Liquidity Sweeps
│   ├── orderflow.py               # CVD & perpetual funding filters
│   ├── confidence_scorer.py       # Multi-factor signal scoring & HTF alignment
│   ├── backtester.py              # Event-driven intraday backtester
│   ├── analytics_backtest.py      # Out-of-sample walk-forward & exit-policy simulator (6 rules)
│   ├── synthetic_data.py          # Calibrated synthetic intraday candle generator
│   ├── agent/
│   │   └── market_regime_agent.py # 15M HTF trend/chop regime classification
│   └── setups/
│       ├── alpha_precision_strategy.py
│       ├── asian_sweep.py
│       ├── htf_trend_sweep.py
│       ├── micro_scalper.py
│       ├── trend_expansion_5m.py
│       ├── volatility_squeeze.py
│       └── vwap_bands.py
├── gold_engine/
│   ├── gold_feed.py               # XAU/USD price & OHLCV feed
│   ├── dxy_feed.py                # US Dollar Index (DXY) correlation feed
│   └── setups/
│       ├── gold_momentum.py
│       ├── gold_scalper_1m.py
│       └── gold_trend_expansion_5m.py
├── indian_engine/
│   ├── indicators.py              # CPR & NSE intraday indicators
│   ├── nse_feed.py                # NIFTY 50 price feed
│   ├── options_oi.py              # Options PCR, strike walls & chain analytics
│   ├── auto_exit_sentinel.py      # 03:15 PM IST forced square-off sentinel
│   └── setups/
│       ├── nifty_scalper_1m.py
│       ├── nifty_trend_expansion_5m.py
│       └── orb_strategy.py
├── frontend/
│   └── index.html                 # Quant Desk Trader Bento dashboard UI
├── ui/
│   └── dashboard.html             # Synchronized UI copy verified identical to frontend/index.html
└── data/
    └── intraday.db                # Persistent SQLite database (auto-created on startup)
```

---

## Prerequisites

### For Local Execution
* **Python 3.8+** (`python:3.11-slim` used in the container; built strictly on Python's standard library—no `pip install` packages required). Verify with `python3 --version`.
* **Git** (optional, for cloning the repository).
* **Open local port `8080`** (or set a custom port via `PORT=8090`).
* **Outbound HTTPS / WebSocket access (optional)**: Enables live Binance/market feeds; when offline or blocked, engines cleanly fall back to simulated/proxy telemetry with clear dashboard status badges.

### For Docker / Cloud Deployment
* **Docker Engine** & **Docker Compose v2** (`docker compose version`).
* **SSH key + inbound TCP rule on port `8080`** if deploying to a remote VM via [`deploy.sh`](deploy.sh).

---

## How to Run the App

### Option 1: Run Locally with Python (Recommended for Development)
1. **Clone the repository and enter the directory:**
   ```bash
   git clone https://github.com/psoni207/quant_desk_trader.git
   cd quant_desk_trader
   ```
2. *(Optional)* Create and activate a virtual environment:
   ```bash
   python3 -m venv venv
   source venv/bin/activate
   ```
3. **Start the multi-asset terminal (`BTC` + `NIFTY` + `XAU/USD`):**
   ```bash
   python3 run.py
   ```
   To run on a different port (for example `8090` if `8080` is busy):
   ```bash
   PORT=8090 python3 run.py
   ```
   *(If you only want the standalone BTC engine without Gold/NIFTY, run `python3 main.py`.)*
4. **Open the Dashboard:**
   Visit **[http://localhost:8080](http://localhost:8080)** in your browser.
5. **Stop the App:**
   Press `Ctrl+C` in the terminal to cleanly shut down the engines, HTTP/SSE server, and SQLite connections.

---

## Docker & Cloud Deployment

### Option 2: Run with Docker Compose (Local Container)
```bash
docker compose up -d --build
docker compose ps
docker compose logs -f
```
The container exposes port `8080`, mounts `./data:/app/data` for persistent SQLite storage, runs under `TZ=Asia/Kolkata`, and defines a container health check against `GET /api/status`. Stop it with `docker compose down`.

### Option 3: Remote Server Deploy (`deploy.sh`)
`deploy.sh` packages workspace source files (excluding `venv`, caches, and local `*.db*`), preserves an existing remote `data/intraday.db` (seeding only if missing), and runs `docker compose up -d --build` over SSH:

```bash
SSH_KEY=/path/to/your-key.key REMOTE_HOST=ubuntu@<server-ip> ./deploy.sh
```
Open `http://<server-ip>:8080` in your browser (ensure your cloud firewall/ingress allows inbound TCP on port `8080`).

---

## REST & SSE API Endpoints (`backend/server.py`)

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/api/status` | Core BTC engine state, active signals, performance summary & macro sentinel |
| `GET` | `/api/multi_status` | Unified `BTC` / `NIFTY` / `GOLD` prices, execution mode, quote sources, diagnostics & bot state |
| `GET` | `/api/candles?symbol=...&timeframe=1m\|5m\|15m&limit=120` | OHLCV bars from active memory buffer or SQLite |
| `GET` | `/api/signals?symbol=...&status=ACTIVE&timeframe=...` | Active or recent signals (`BOT_AUTO` & `USER_MANUAL`) |
| `GET` | `/api/trades?symbol=...&limit=100` | Recent closed execution legs split into `bot_trades` and `manual_trades` |
| `GET` | `/api/trade_analytics?symbol=BTC&source=BOT_AUTO` | Read-only grouped-position reconciliation, cost sensitivity (`Gross` / `0.03%` / `0.085%` / `0.14%`), `1M` vs `5M`, and open exposure split |
| `POST`/`GET` | `/api/manual_trade` | Open a manual simulated position (`action=open`) or manually close any open position (`action=close&signal_id=...`) |
| `POST`/`GET` | `/api/trades/clear` | Delete SQLite trade/closed-signal logs within an IST date range (`start_date`, `end_date`, `symbol`, `source`) |
| `GET` | `/api/regime` | Latest 15M `MarketRegimeAgent` classification |
| `GET` | `/api/engine_control?action=...` | Toggle Auto-Bot (`toggle_auto_bot`), toggle NIFTY after-hours sim (`toggle_nifty_sim`), or trigger manual scan (`force_scan`) |
| `GET` | `/api/stream` | Real-time Server-Sent Events (SSE) push stream |

---

## Research & Out-of-Sample Walk-Forward Evaluation

[`btc_engine/analytics_backtest.py`](btc_engine/analytics_backtest.py) provides a read-only walk-forward research harness for testing alternative TP1 scaling, breakeven buffers, minimum SL floors, and TTL rules across contiguous DB segments and multi-regime synthetic sessions under explicit round-trip fees and slippage:

```python
from backend.trade_analytics import compute_grouped_trade_analytics
from btc_engine.analytics_backtest import run_out_of_sample_evaluation

audit = compute_grouped_trade_analytics("BTC", source="BOT_AUTO")
oos = run_out_of_sample_evaluation("data/intraday.db", rt_fee_pct=0.065, rt_slip_pct=0.02)
```

Note that `frontend/index.html` and `ui/dashboard.html` are maintained identically; keep them synced (`cp frontend/index.html ui/dashboard.html`) after UI edits.

---

## Disclaimer

*This software is built for quantitative strategy research, out-of-sample simulation, and paper-execution telemetry. Intraday trading in cryptocurrencies, equity index options, and commodities carries substantial risk of capital loss. Validate assumptions thoroughly under realistic transaction costs before connecting live capital.*
