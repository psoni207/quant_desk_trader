"""Out-of-Sample Walk-Forward Simulator & Exit-Rule Evaluator for BTC/USD.

Strictly read-only research harness (does not modify database state or live
trading parameters). Evaluates alternative TP1 sizing, breakeven/trailing buffers,
stop floors, and TTL rules on:
  1) Chronologically split contiguous DB candle runs (BTCUSDT 1m & 5m)
  2) Multi-regime synthetic intraday sessions (Range, Trend, Volatile Sweep)

Conservative execution assumptions:
  - Signals are evaluated strictly on closed bar `i` (no future bar leakage).
  - Market/breakout signals fill at next-bar open + half-spread/slippage; FVG
    limit entries require a fill touch within 3 bars at the limit price.
  - Intra-bar tie-breaking checks Stop Loss before TP1 / TP2.
  - Fee & slippage regimes are applied explicitly after gross price returns.
"""

import math
import random
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from btc_engine.indicators import Candle
from btc_engine.setups.micro_scalper import MicroScalper1M
from btc_engine.setups.trend_expansion_5m import TrendExpansion5M


@dataclass(frozen=True)
class ExitPolicySpec:
    name: str
    tp1_frac: float
    tp1_r: float
    tp2_r: float
    pre_tp1_be_mult_r: Optional[float]   # None = disabled before TP1
    be_buffer_pct: float                # pct above/below entry for BE stop (e.g. 0.00025 = +0.025%)
    runner_trail_frac: float            # locks fraction of peak open gain post-TP1 (0 = none)
    min_sl_pct_1m: float                # override minimum stop floor (0 = strategy default)
    min_sl_pct_5m: float
    ttl_bars: int                       # max hold bars (e.g. 15 for 1m, 12 for 5m); high value = no short TTL


EXIT_POLICIES: List[ExitPolicySpec] = [
    ExitPolicySpec(
        name="P1_Baseline_Sim",
        tp1_frac=0.50, tp1_r=1.0, tp2_r=1.85,
        pre_tp1_be_mult_r=0.85, be_buffer_pct=0.00025, runner_trail_frac=0.45,
        min_sl_pct_1m=0.0, min_sl_pct_5m=0.0, ttl_bars=15,
    ),
    ExitPolicySpec(
        name="P2_Full100_NoTP1_185R",
        tp1_frac=0.0, tp1_r=1.0, tp2_r=1.85,
        pre_tp1_be_mult_r=None, be_buffer_pct=0.00025, runner_trail_frac=0.0,
        min_sl_pct_1m=0.0, min_sl_pct_5m=0.0, ttl_bars=15,
    ),
    ExitPolicySpec(
        name="P3_FeeCleared_BE_220R",
        tp1_frac=0.50, tp1_r=1.25, tp2_r=2.20,
        pre_tp1_be_mult_r=1.0, be_buffer_pct=0.0010, runner_trail_frac=0.45,
        min_sl_pct_1m=0.0, min_sl_pct_5m=0.0, ttl_bars=15,
    ),
    ExitPolicySpec(
        name="P4_Partial33_250R_Trail",
        tp1_frac=0.33, tp1_r=1.0, tp2_r=2.50,
        pre_tp1_be_mult_r=None, be_buffer_pct=0.0010, runner_trail_frac=0.50,
        min_sl_pct_1m=0.0, min_sl_pct_5m=0.0, ttl_bars=20,
    ),
    ExitPolicySpec(
        name="P5_Wider_SL_Floor",
        tp1_frac=0.50, tp1_r=1.0, tp2_r=1.85,
        pre_tp1_be_mult_r=0.95, be_buffer_pct=0.0010, runner_trail_frac=0.45,
        min_sl_pct_1m=0.0014, min_sl_pct_5m=0.0022, ttl_bars=20,
    ),
    ExitPolicySpec(
        name="P6_No_Short_TTL",
        tp1_frac=0.50, tp1_r=1.0, tp2_r=1.85,
        pre_tp1_be_mult_r=None, be_buffer_pct=0.0010, runner_trail_frac=0.45,
        min_sl_pct_1m=0.0, min_sl_pct_5m=0.0, ttl_bars=120,
    ),
]


def load_contiguous_btc_runs(db_path: str, timeframe: str, min_run_bars: int = 35) -> List[List[Candle]]:
    """Loads contiguous BTCUSDT candle segments from SQLite without bridging time gaps."""
    step_ms = 60_000 if timeframe == "1m" else 300_000
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT timestamp, open, high, low, close, volume FROM candles "
            "WHERE symbol='BTCUSDT' AND timeframe=? ORDER BY timestamp ASC",
            (timeframe,),
        ).fetchall()
    finally:
        conn.close()

    if not rows:
        return []

    runs: List[List[Candle]] = []
    cur: List[Candle] = [Candle(*rows[0])]
    for row in rows[1:]:
        c = Candle(*row)
        if c.timestamp - cur[-1].timestamp == step_ms:
            cur.append(c)
        else:
            if len(cur) >= min_run_bars:
                runs.append(cur)
            cur = [c]
    if len(cur) >= min_run_bars:
        runs.append(cur)
    return runs


def generate_synthetic_intraday_candles(
    timeframe: str,
    bars_count: int,
    regime: str,
    seed: int,
    start_price: float = 47250.0,
) -> List[Candle]:
    """Generates calibrated 1m or 5m BTC OHLCV candles for walk-forward regime testing."""
    rng = random.Random(seed)
    step_sec = 60 if timeframe == "1m" else 300
    scale = 1.0 if timeframe == "1m" else math.sqrt(5.0)

    # Empirical BTC 1m volatility ~0.04%-0.07% per bar depending on regime
    if regime == "QUIET_CHOP":
        vol = 0.00042 * scale
        mean_rev = -0.18
        drift_base = 0.0
    elif regime == "TREND_EXPANSION":
        vol = 0.00062 * scale
        mean_rev = 0.14  # gentle autocorrelation / momentum continuation
        drift_base = 0.00004 * scale * (1 if seed % 2 == 0 else -1)
    else:  # VOLATILE_SWEEP
        vol = 0.00088 * scale
        mean_rev = -0.25  # sharp stop-hunt reversals
        drift_base = 0.0

    ts_ms = int(datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    price = start_price
    prev_ret = 0.0
    candles: List[Candle] = []

    for i in range(bars_count):
        o = price
        shock = rng.gauss(0.0, vol)
        if regime == "VOLATILE_SWEEP" and i % 19 == 0:
            shock += rng.choice([-1.8 * vol, 1.8 * vol])
        ret = drift_base + mean_rev * prev_ret + shock
        c = max(1000.0, o * (1.0 + ret))
        wick_up = abs(rng.gauss(0.0, vol * 0.55))
        wick_dn = abs(rng.gauss(0.0, vol * 0.55))
        h = max(o, c) * (1.0 + wick_up)
        l = min(o, c) * (1.0 - wick_dn)
        volume = 80.0 * scale * (1.0 + abs(ret) * 400.0 + rng.uniform(0.0, 0.5))
        candles.append(Candle(ts_ms + i * step_sec * 1000, round(o, 2), round(h, 2), round(l, 2), round(c, 2), round(volume, 2)))
        price = c
        prev_ret = ret

    return candles


def _generate_closed_bar_signal(bars: List[Candle], timeframe: str, strat: Any) -> Optional[Any]:
    """Extracts signal matching strictly the closed anchor bar (bars[-2], excluding forming bar[-1])."""
    if len(bars) < 26:
        return None
    closed_view = bars[:-1]  # strictly visible history up to closed bar
    target_ts = closed_view[-1].timestamp
    if timeframe == "1m":
        sigs = strat.evaluate_1m(closed_view, cvd_delta=0.0, funding_rate=0.0001)
    else:
        sigs = strat.evaluate_5m(closed_view, cvd_delta=0.0, funding_rate=0.0001)
    matching = [s for s in sigs if s.timestamp == target_ts]
    return matching[-1] if matching else None


def simulate_policy_on_bars(
    bars: List[Candle],
    timeframe: str,
    policy: ExitPolicySpec,
    rt_fee_pct: float = 0.065,
    rt_slip_pct: float = 0.02,
    max_concurrent: int = 2,
) -> Dict[str, Any]:
    """Simulates closed-bar signal generation and forward bar execution on `bars`."""
    strat = MicroScalper1M(min_rr=1.85) if timeframe == "1m" else TrendExpansion5M(min_rr=1.85)
    min_floor = policy.min_sl_pct_1m if timeframe == "1m" else policy.min_sl_pct_5m
    total_cost_pct = rt_fee_pct + rt_slip_pct

    results: List[Dict[str, Any]] = []
    next_bar_idx = 26
    open_positions: List[Dict[str, Any]] = []

    def _close_remaining(pos: Dict[str, Any], exit_px: float, exit_reason: str):
        rem = pos["rem"]
        if rem <= 0:
            return
        is_buy = pos["dir"] == "BUY"
        entry = pos["entry"]
        g_pct = ((exit_px - entry) / entry * 100.0) if is_buy else ((entry - exit_px) / entry * 100.0)
        pos["gross_pct"] += rem * g_pct
        pos["rem"] = 0.0
        pos["final_reason"] = exit_reason
        net_pct = pos["gross_pct"] - total_cost_pct
        results.append({
            "gross_pct": pos["gross_pct"],
            "net_pct": net_pct,
            "reason": exit_reason,
            "tp1_hit": pos["tp1_hit"],
        })

    for i in range(next_bar_idx, len(bars) - 1):
        exec_bar = bars[i + 1]

        # 1. Manage open positions on exec_bar (conservative: check SL before targets)
        still_open: List[Dict[str, Any]] = []
        for pos in open_positions:
            pos["age"] += 1
            is_buy = pos["dir"] == "BUY"
            entry = pos["entry"]
            sl = pos["sl"]

            # TTL expiry check
            if pos["age"] > policy.ttl_bars:
                _close_remaining(pos, exec_bar.open, "TIME_STOP_TTL")
                continue

            # Stop Loss / Trailed Stop FIRST
            if (is_buy and exec_bar.low <= sl) or ((not is_buy) and exec_bar.high >= sl):
                reason = "RUNNER_TRAIL" if pos["tp1_hit"] else ("BE_EXIT" if pos["be_armed"] else "SL_HIT")
                _close_remaining(pos, sl, reason)
                continue

            # TP2 full/runner exit
            if (is_buy and exec_bar.high >= pos["tp2"]) or ((not is_buy) and exec_bar.low <= pos["tp2"]):
                _close_remaining(pos, pos["tp2"], "RUNNER_TP2" if pos["tp1_hit"] else "WIN_FULL")
                continue

            # TP1 partial exit + lock BE for subsequent bars
            if (not pos["tp1_hit"]) and policy.tp1_frac > 0.0:
                if (is_buy and exec_bar.high >= pos["tp1"]) or ((not is_buy) and exec_bar.low <= pos["tp1"]):
                    g1 = ((pos["tp1"] - entry) / entry * 100.0) if is_buy else ((entry - pos["tp1"]) / entry * 100.0)
                    pos["gross_pct"] += policy.tp1_frac * g1
                    pos["rem"] -= policy.tp1_frac
                    pos["tp1_hit"] = True
                    pos["be_armed"] = True
                    be_sl = entry * (1.0 + policy.be_buffer_pct) if is_buy else entry * (1.0 - policy.be_buffer_pct)
                    pos["sl"] = max(pos["sl"], be_sl) if is_buy else min(pos["sl"], be_sl)

            # Pre-TP1 breakeven arming
            if (not pos["be_armed"]) and (policy.pre_tp1_be_mult_r is not None):
                trig_pct = max(0.06, min(pos["init_risk_pct"] * policy.pre_tp1_be_mult_r, 0.22))
                fav_pct = ((exec_bar.high - entry) / entry * 100.0) if is_buy else ((entry - exec_bar.low) / entry * 100.0)
                if fav_pct >= trig_pct:
                    be_sl = entry * (1.0 + policy.be_buffer_pct) if is_buy else entry * (1.0 - policy.be_buffer_pct)
                    pos["sl"] = max(pos["sl"], be_sl) if is_buy else min(pos["sl"], be_sl)
                    pos["be_armed"] = True

            # Runner trail update for NEXT bar
            if pos["tp1_hit"] and policy.runner_trail_frac > 0.0:
                if is_buy and exec_bar.high > entry:
                    tr = entry + (exec_bar.high - entry) * policy.runner_trail_frac
                    pos["sl"] = max(pos["sl"], tr)
                elif (not is_buy) and exec_bar.low < entry:
                    tr = entry - (entry - exec_bar.low) * policy.runner_trail_frac
                    pos["sl"] = min(pos["sl"], tr)

            still_open.append(pos)
        open_positions = still_open

        # 2. Generate new signal on strictly closed bar `i` (no lookahead into `i+1`)
        if len(open_positions) >= max_concurrent:
            continue
        sig = _generate_closed_bar_signal(bars[: i + 2], timeframe, strat)
        if sig is None:
            continue

        # Realistic entry fill on exec_bar open (or limit fill inside bar if FVG)
        is_fvg = "FVG" in (sig.reason or "")
        fill_px = exec_bar.open
        if is_fvg:
            if not (exec_bar.low <= sig.entry_price <= exec_bar.high):
                continue
            fill_px = sig.entry_price

        raw_risk_dist = abs(sig.entry_price - sig.stop_loss)
        sl_dist = max(raw_risk_dist, fill_px * min_floor) if min_floor > 0 else raw_risk_dist
        if sl_dist <= 0:
            continue
        init_risk_pct = (sl_dist / fill_px) * 100.0
        if sig.direction == "BUY":
            sl_px = fill_px - sl_dist
            tp1_px = fill_px + sl_dist * policy.tp1_r
            tp2_px = fill_px + sl_dist * policy.tp2_r
        else:
            sl_px = fill_px + sl_dist
            tp1_px = fill_px - sl_dist * policy.tp1_r
            tp2_px = fill_px - sl_dist * policy.tp2_r

        open_positions.append({
            "dir": sig.direction,
            "entry": fill_px,
            "sl": sl_px,
            "tp1": tp1_px,
            "tp2": tp2_px,
            "init_risk_pct": init_risk_pct,
            "rem": 1.0,
            "gross_pct": 0.0,
            "tp1_hit": False,
            "be_armed": False,
            "age": 0,
        })

    # Do not count still-open tail at dataset boundary as realized trades
    return summarize_sim_trades(results, policy.name, timeframe, total_cost_pct)


def summarize_sim_trades(
    trades: List[Dict[str, Any]],
    policy_name: str,
    timeframe: str,
    cost_pct: float,
) -> Dict[str, Any]:
    n = len(trades)
    if n == 0:
        return {
            "policy": policy_name, "timeframe": timeframe, "cost_pct": cost_pct,
            "n": 0, "win_rate_pct": 0.0, "gross_pct": 0.0, "net_pct": 0.0,
            "avg_win_pct": 0.0, "avg_loss_pct": 0.0, "expectancy_pct": 0.0,
            "profit_factor": 0.0, "max_drawdown_pct": 0.0,
        }

    wins = [t for t in trades if t["net_pct"] > 0]
    losses = [t for t in trades if t["net_pct"] <= 0]
    gross = sum(t["gross_pct"] for t in trades)
    net = sum(t["net_pct"] for t in trades)
    gw = sum(t["net_pct"] for t in wins)
    gl = abs(sum(t["net_pct"] for t in losses))
    pf = round(gw / gl, 2) if gl > 0 else (99.9 if gw > 0 else 0.0)

    eq = 100.0
    peak = 100.0
    max_dd = 0.0
    for t in trades:
        eq *= (1.0 + t["net_pct"] / 100.0)
        peak = max(peak, eq)
        dd = (peak - eq) / peak * 100.0
        max_dd = max(max_dd, dd)

    return {
        "policy": policy_name,
        "timeframe": timeframe,
        "cost_pct": cost_pct,
        "n": n,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": round((len(wins) / n) * 100.0, 1),
        "gross_pct": round(gross, 3),
        "net_pct": round(net, 3),
        "avg_win_pct": round(gw / len(wins), 4) if wins else 0.0,
        "avg_loss_pct": round(sum(t["net_pct"] for t in losses) / len(losses), 4) if losses else 0.0,
        "expectancy_pct": round(net / n, 4),
        "profit_factor": pf,
        "max_drawdown_pct": round(max_dd, 3),
    }


def _aggregate_runs(
    run_batches: List[Tuple[str, List[Candle]]],
    timeframe: str,
    policy: ExitPolicySpec,
    rt_fee_pct: float,
    rt_slip_pct: float,
) -> Dict[str, Any]:
    """Runs simulation independently per contiguous segment and pools trade outcomes."""
    strat = MicroScalper1M(min_rr=1.85) if timeframe == "1m" else TrendExpansion5M(min_rr=1.85)
    min_floor = policy.min_sl_pct_1m if timeframe == "1m" else policy.min_sl_pct_5m
    total_cost = rt_fee_pct + rt_slip_pct
    pooled: List[Dict[str, Any]] = []

    for _, bars in run_batches:
        # Collect per-segment stats using the same engine without crossing gap boundaries
        sub_res = _simulate_raw_trades(bars, timeframe, strat, policy, min_floor, total_cost)
        pooled.extend(sub_res)

    return summarize_sim_trades(pooled, policy.name, timeframe, total_cost)


def _simulate_raw_trades(
    bars: List[Candle],
    timeframe: str,
    strat: Any,
    policy: ExitPolicySpec,
    min_floor: float,
    total_cost_pct: float,
    max_concurrent: int = 2,
) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    open_positions: List[Dict[str, Any]] = []

    def _close_remaining(pos: Dict[str, Any], exit_px: float, exit_reason: str):
        rem = pos["rem"]
        if rem <= 0:
            return
        is_buy = pos["dir"] == "BUY"
        entry = pos["entry"]
        g_pct = ((exit_px - entry) / entry * 100.0) if is_buy else ((entry - exit_px) / entry * 100.0)
        pos["gross_pct"] += rem * g_pct
        pos["rem"] = 0.0
        net_pct = pos["gross_pct"] - total_cost_pct
        results.append({"gross_pct": pos["gross_pct"], "net_pct": net_pct, "reason": exit_reason})

    for i in range(26, len(bars) - 1):
        exec_bar = bars[i + 1]
        still_open: List[Dict[str, Any]] = []
        for pos in open_positions:
            pos["age"] += 1
            is_buy = pos["dir"] == "BUY"
            entry = pos["entry"]
            sl = pos["sl"]

            if pos["age"] > policy.ttl_bars:
                _close_remaining(pos, exec_bar.open, "TIME_STOP_TTL")
                continue

            if (is_buy and exec_bar.low <= sl) or ((not is_buy) and exec_bar.high >= sl):
                reason = "RUNNER_TRAIL" if pos["tp1_hit"] else ("BE_EXIT" if pos["be_armed"] else "SL_HIT")
                _close_remaining(pos, sl, reason)
                continue

            if (is_buy and exec_bar.high >= pos["tp2"]) or ((not is_buy) and exec_bar.low <= pos["tp2"]):
                _close_remaining(pos, pos["tp2"], "RUNNER_TP2" if pos["tp1_hit"] else "WIN_FULL")
                continue

            if (not pos["tp1_hit"]) and policy.tp1_frac > 0.0:
                if (is_buy and exec_bar.high >= pos["tp1"]) or ((not is_buy) and exec_bar.low <= pos["tp1"]):
                    g1 = ((pos["tp1"] - entry) / entry * 100.0) if is_buy else ((entry - pos["tp1"]) / entry * 100.0)
                    pos["gross_pct"] += policy.tp1_frac * g1
                    pos["rem"] -= policy.tp1_frac
                    pos["tp1_hit"] = True
                    pos["be_armed"] = True
                    be_sl = entry * (1.0 + policy.be_buffer_pct) if is_buy else entry * (1.0 - policy.be_buffer_pct)
                    pos["sl"] = max(pos["sl"], be_sl) if is_buy else min(pos["sl"], be_sl)

            if (not pos["be_armed"]) and (policy.pre_tp1_be_mult_r is not None):
                trig_pct = max(0.06, min(pos["init_risk_pct"] * policy.pre_tp1_be_mult_r, 0.22))
                fav_pct = ((exec_bar.high - entry) / entry * 100.0) if is_buy else ((entry - exec_bar.low) / entry * 100.0)
                if fav_pct >= trig_pct:
                    be_sl = entry * (1.0 + policy.be_buffer_pct) if is_buy else entry * (1.0 - policy.be_buffer_pct)
                    pos["sl"] = max(pos["sl"], be_sl) if is_buy else min(pos["sl"], be_sl)
                    pos["be_armed"] = True

            if pos["tp1_hit"] and policy.runner_trail_frac > 0.0:
                if is_buy and exec_bar.high > entry:
                    tr = entry + (exec_bar.high - entry) * policy.runner_trail_frac
                    pos["sl"] = max(pos["sl"], tr)
                elif (not is_buy) and exec_bar.low < entry:
                    tr = entry - (entry - exec_bar.low) * policy.runner_trail_frac
                    pos["sl"] = min(pos["sl"], tr)

            still_open.append(pos)
        open_positions = still_open

        if len(open_positions) >= max_concurrent:
            continue
        sig = _generate_closed_bar_signal(bars[: i + 2], timeframe, strat)
        if sig is None:
            continue

        is_fvg = "FVG" in (sig.reason or "")
        fill_px = exec_bar.open
        if is_fvg:
            if not (exec_bar.low <= sig.entry_price <= exec_bar.high):
                continue
            fill_px = sig.entry_price

        raw_risk_dist = abs(sig.entry_price - sig.stop_loss)
        sl_dist = max(raw_risk_dist, fill_px * min_floor) if min_floor > 0 else raw_risk_dist
        if sl_dist <= 0:
            continue
        init_risk_pct = (sl_dist / fill_px) * 100.0
        if sig.direction == "BUY":
            sl_px, tp1_px, tp2_px = fill_px - sl_dist, fill_px + sl_dist * policy.tp1_r, fill_px + sl_dist * policy.tp2_r
        else:
            sl_px, tp1_px, tp2_px = fill_px + sl_dist, fill_px - sl_dist * policy.tp1_r, fill_px - sl_dist * policy.tp2_r

        open_positions.append({
            "dir": sig.direction, "entry": fill_px, "sl": sl_px, "tp1": tp1_px, "tp2": tp2_px,
            "init_risk_pct": init_risk_pct, "rem": 1.0, "gross_pct": 0.0,
            "tp1_hit": False, "be_armed": False, "age": 0,
        })

    return results


def run_out_of_sample_evaluation(
    db_path: str = "data/intraday.db",
    rt_fee_pct: float = 0.065,
    rt_slip_pct: float = 0.02,
) -> Dict[str, Any]:
    """Runs chronological out-of-sample DB validation and multi-regime walk-forward sweep."""
    runs_1m = load_contiguous_btc_runs(db_path, "1m", min_run_bars=35)
    runs_5m = load_contiguous_btc_runs(db_path, "5m", min_run_bars=35)

    split_1m = max(1, len(runs_1m) // 2)
    split_5m = max(1, len(runs_5m) // 2)
    oos_db_1m = [(f"1m_oos_{idx}", r) for idx, r in enumerate(runs_1m[split_1m:])]
    oos_db_5m = [(f"5m_oos_{idx}", r) for idx, r in enumerate(runs_5m[split_5m:])]

    # Multi-regime independent OOS synthetic stress benchmark
    regimes = ["QUIET_CHOP", "TREND_EXPANSION", "VOLATILE_SWEEP"]
    synth_1m: List[Tuple[str, List[Candle]]] = []
    synth_5m: List[Tuple[str, List[Candle]]] = []
    for idx in range(12):
        reg = regimes[idx % len(regimes)]
        synth_1m.append((f"synth_1m_{reg}_{idx}", generate_synthetic_intraday_candles("1m", 720, reg, seed=1000 + idx)))
        synth_5m.append((f"synth_5m_{reg}_{idx}", generate_synthetic_intraday_candles("5m", 360, reg, seed=2000 + idx)))

    db_oos_results: Dict[str, List[Dict[str, Any]]] = {"1m": [], "5m": []}
    synth_oos_results: Dict[str, List[Dict[str, Any]]] = {"1m": [], "5m": []}
    for pol in EXIT_POLICIES:
        db_oos_results["1m"].append(_aggregate_runs(oos_db_1m, "1m", pol, rt_fee_pct, rt_slip_pct))
        db_oos_results["5m"].append(_aggregate_runs(oos_db_5m, "5m", pol, rt_fee_pct, rt_slip_pct))
        synth_oos_results["1m"].append(_aggregate_runs(synth_1m, "1m", pol, rt_fee_pct, rt_slip_pct))
        synth_oos_results["5m"].append(_aggregate_runs(synth_5m, "5m", pol, rt_fee_pct, rt_slip_pct))

    return {
        "assumptions": {
            "rt_fee_pct": rt_fee_pct,
            "rt_slip_pct": rt_slip_pct,
            "total_cost_pct_per_position": round(rt_fee_pct + rt_slip_pct, 4),
            "fill_rule": "Closed bar i signal -> next bar i+1 open (or limit hit for FVG); SL checked before TP intra-bar.",
            "db_1m_oos_runs": len(oos_db_1m),
            "db_1m_oos_bars": sum(len(r[1]) for r in oos_db_1m),
            "db_5m_oos_runs": len(oos_db_5m),
            "db_5m_oos_bars": sum(len(r[1]) for r in oos_db_5m),
            "synth_1m_sessions": len(synth_1m),
            "synth_5m_sessions": len(synth_5m),
        },
        "db_oos": db_oos_results,
        "synthetic_regime_oos": synth_oos_results,
    }
