"""Position-Grouped Trade Outcome & Cost Attribution Analytics (Read-Only).

Reconciles raw leg-level execution rows in SQLite (`trades` + `signals`) into
true position-level metrics by grouping partial scale-outs and runners by
`signal_id`, separating realized closed positions from partial-open and open
exposure, and computing explicit gross vs. fee/spread/slippage scenarios.
"""

import re
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

from backend.database.db import _build_symbol_filter, _lock, get_connection

_PARTIAL_WEIGHT_LEGS = {"TP1_PARTIAL_50%", "RUNNER_TP2", "RUNNER_TRAIL"}
_TTL_MIN_RE = re.compile(r"\((\d+)m")
_LOTS_RE = re.compile(r"([\d.]+)")


COST_MODELS: Dict[str, Dict[str, Any]] = {
    "gross": {
        "label": "Gross (Mid-to-Mid, 0% Cost)",
        "btc_rt_pct": 0.0,
        "other_rt_pct": 0.0,
        "description": "Raw entry-to-exit price move; excludes fees, spread, and slippage.",
    },
    "bot_sim": {
        "label": "Paper Sim (Exit Fee Only)",
        "btc_rt_pct": 0.03,
        "other_rt_pct": 0.02,
        "description": "Current backend simulator basis: 0.03% BTC (0.02% Gold/NIFTY) deducted on exit, 0% slippage.",
    },
    "maker_taker_realistic": {
        "label": "Maker Entry + Taker Exit + 0.02% Slip",
        "btc_rt_pct": 0.085,
        "other_rt_pct": 0.06,
        "description": "0.015% GTX maker entry + 0.05% taker exit + 0.02% spread/slippage (BTC 0.085% RT).",
    },
    "taker_stress": {
        "label": "Taker Both Sides + 0.04% Slip",
        "btc_rt_pct": 0.14,
        "other_rt_pct": 0.08,
        "description": "Stress case: 0.05% taker x2 + 0.04% market-order spread & slippage (BTC 0.14% RT).",
    },
}


def _infer_asset_key(symbol: str, requested_asset: Optional[str]) -> str:
    s = (symbol or requested_asset or "BTC").upper()
    if "NIFTY" in s:
        return "NIFTY"
    if "XAU" in s or "GOLD" in s:
        return "GOLD"
    return "BTC"


def _parse_qty_units(qty_traded: str, asset_key: str) -> float:
    default_lots = 0.05 if asset_key == "BTC" else (0.02 if asset_key == "GOLD" else 1.0)
    m = _LOTS_RE.search(str(qty_traded or ""))
    lots = float(m.group(1)) if m else default_lots
    mult = 100.0 if asset_key == "GOLD" else (25.0 if asset_key == "NIFTY" else 1.0)
    return lots * mult


def _leg_weight(exit_leg: str, has_tp1_partial: bool) -> float:
    leg_upper = (exit_leg or "FULL").upper()
    if leg_upper in _PARTIAL_WEIGHT_LEGS:
        return 0.5
    if leg_upper == "TIME_STOP_TTL" and has_tp1_partial:
        return 0.5
    return 1.0


def _classify_setup_tag(reason: str, timeframe: str) -> str:
    r = reason or ""
    if "Liquidity Sweep" in r:
        return f"{timeframe} Liquidity Sweep"
    if "50% FVG" in r:
        return f"{timeframe} 50% FVG"
    if "RSI" in r:
        return f"{timeframe} RSI Hook/Div"
    if "Supertrend" in r:
        return f"{timeframe} Supertrend+EMA/VWAP"
    if "Breakout" in r or "Breakdown" in r:
        return f"{timeframe} 8-Bar Structure"
    if "Band Fade" in r or "VWAP" in r:
        return f"{timeframe} VWAP Fade"
    if "Keltner" in r or "Squeeze" in r:
        return f"{timeframe} Squeeze"
    if "MANUAL" in r.upper():
        return f"{timeframe} Manual"
    return f"{timeframe} Other"


def _calc_metrics_for_cost(
    positions: List[Dict[str, Any]],
    cost_key: str,
) -> Dict[str, Any]:
    if not positions:
        return {
            "count": 0, "wins": 0, "losses": 0, "win_rate_pct": 0.0,
            "net_pnl_pct": 0.0, "net_pnl_money": 0.0,
            "avg_win_pct": 0.0, "avg_win_money": 0.0,
            "avg_loss_pct": 0.0, "avg_loss_money": 0.0,
            "expectancy_pct": 0.0, "expectancy_money": 0.0,
            "profit_factor": 0.0,
        }

    net_pcts = [p["costs"][cost_key]["net_pct"] for p in positions]
    net_moneys = [p["costs"][cost_key]["net_money"] for p in positions]
    wins = [(pct, mon) for pct, mon in zip(net_pcts, net_moneys) if pct > 0]
    losses = [(pct, mon) for pct, mon in zip(net_pcts, net_moneys) if pct <= 0]

    total_pct = sum(net_pcts)
    total_mon = sum(net_moneys)
    n = len(positions)
    gross_win_pct = sum(x[0] for x in wins)
    gross_loss_pct = abs(sum(x[0] for x in losses))
    pf = round(gross_win_pct / gross_loss_pct, 2) if gross_loss_pct > 0 else (99.9 if gross_win_pct > 0 else 0.0)

    return {
        "count": n,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": round((len(wins) / n) * 100.0, 1),
        "net_pnl_pct": round(total_pct, 3),
        "net_pnl_money": round(total_mon, 2),
        "avg_win_pct": round(sum(x[0] for x in wins) / len(wins), 4) if wins else 0.0,
        "avg_win_money": round(sum(x[1] for x in wins) / len(wins), 2) if wins else 0.0,
        "avg_loss_pct": round(sum(x[0] for x in losses) / len(losses), 4) if losses else 0.0,
        "avg_loss_money": round(sum(x[1] for x in losses) / len(losses), 2) if losses else 0.0,
        "expectancy_pct": round(total_pct / n, 4),
        "expectancy_money": round(total_mon / n, 2),
        "profit_factor": pf,
    }


def _summarize_group(positions: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {
        cost_key: _calc_metrics_for_cost(positions, cost_key)
        for cost_key in COST_MODELS
    }


def _build_archetype_distribution(positions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for p in positions:
        buckets[p["archetype"]].append(p)

    n_total = len(positions)
    rows: List[Dict[str, Any]] = []
    for arch, items in sorted(buckets.items(), key=lambda kv: -len(kv[1])):
        cnt = len(items)
        bot_net_pct = sum(x["costs"]["bot_sim"]["net_pct"] for x in items)
        bot_net_mon = sum(x["costs"]["bot_sim"]["net_money"] for x in items)
        real_net_pct = sum(x["costs"]["maker_taker_realistic"]["net_pct"] for x in items)
        real_net_mon = sum(x["costs"]["maker_taker_realistic"]["net_money"] for x in items)
        gross_pct = sum(x["costs"]["gross"]["net_pct"] for x in items)
        rows.append({
            "archetype": arch,
            "count": cnt,
            "share_pct": round((cnt / n_total) * 100.0, 1) if n_total else 0.0,
            "gross_pct": round(gross_pct, 3),
            "bot_sim_net_pct": round(bot_net_pct, 3),
            "bot_sim_net_money": round(bot_net_mon, 2),
            "bot_sim_avg_pct": round(bot_net_pct / cnt, 4),
            "realistic_net_pct": round(real_net_pct, 3),
            "realistic_net_money": round(real_net_mon, 2),
            "realistic_avg_pct": round(real_net_pct / cnt, 4),
        })
    return rows


def _compute_naive_leg_summary(all_trades_desc: List[Dict[str, Any]], ui_limit: int = 100) -> Dict[str, Any]:
    sliced = all_trades_desc[:ui_limit]
    total_legs = len(all_trades_desc)
    sliced_len = len(sliced)
    wins = sum(1 for t in sliced if float(t.get("pnl_pct") or 0) > 0 or "WIN" in str(t.get("outcome") or ""))
    net_pct = sum(float(t.get("pnl_pct") or 0) for t in sliced)

    all_counts: Dict[int, int] = defaultdict(int)
    for t in all_trades_desc:
        if t.get("signal_id") is not None:
            all_counts[int(t["signal_id"])] += 1

    slice_counts: Dict[int, int] = defaultdict(int)
    for t in sliced:
        if t.get("signal_id") is not None:
            slice_counts[int(t["signal_id"])] += 1

    truncated_groups = [
        {"signal_id": sid, "legs_in_slice": cnt, "legs_in_db": all_counts[sid]}
        for sid, cnt in slice_counts.items()
        if cnt < all_counts[sid]
    ]

    return {
        "total_leg_rows_db": total_legs,
        "ui_limit": ui_limit,
        "ui_sliced_legs": sliced_len,
        "ui_sliced_unique_signals": len(slice_counts),
        "ui_sliced_wins": wins,
        "ui_sliced_win_rate_pct": round((wins / sliced_len) * 100.0) if sliced_len else 0.0,
        "ui_sliced_naive_net_pct": round(net_pct, 2),
        "truncated_boundary_groups": truncated_groups,
    }


def _reconstruct_closed_positions(
    grouped_legs: Dict[Optional[int], List[Dict[str, Any]]],
    signals_by_id: Dict[int, Dict[str, Any]],
    asset_key: str,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    closed_positions: List[Dict[str, Any]] = []
    partial_open_legs: List[Dict[str, Any]] = []

    for key, legs in sorted(grouped_legs.items(), key=lambda kv: kv[1][0]["id"]):
        sig = signals_by_id.get(key) if key is not None else None
        sig_status = str((sig or {}).get("status") or "CLOSED").upper()
        first = legs[0]
        tf = str(first.get("timeframe") or (sig or {}).get("timeframe") or "1M").upper()
        if tf == "15M":
            continue
        direction = str(first.get("direction") or (sig or {}).get("direction") or "BUY").upper()
        is_buy = "BUY" in direction
        entry = float(first.get("entry_price") or (sig or {}).get("entry_price") or 0.0)
        if entry <= 0:
            continue

        qty_str = str(first.get("qty_traded") or (sig or {}).get("qty_traded") or "")
        qty_units = _parse_qty_units(qty_str, asset_key)
        notional_full = entry * qty_units
        has_tp1 = any(str(lg.get("exit_leg") or "").upper() == "TP1_PARTIAL_50%" for lg in legs)

        weighted_gross_pct = 0.0
        weighted_fee_units = 0.0
        leg_names: List[str] = []
        max_ttl_mins = 0
        for lg in legs:
            el = str(lg.get("exit_leg") or "FULL").upper()
            leg_names.append(el)
            w = _leg_weight(el, has_tp1)
            exit_px = float(lg.get("exit_price") or entry)
            gross_pct = ((exit_px - entry) / entry * 100.0) if is_buy else ((entry - exit_px) / entry * 100.0)
            weighted_gross_pct += w * gross_pct
            weighted_fee_units += w
            m_ttl = _TTL_MIN_RE.search(str(lg.get("reason") or ""))
            if m_ttl:
                max_ttl_mins = max(max_ttl_mins, int(m_ttl.group(1)))

        cost_breakdown: Dict[str, Dict[str, float]] = {}
        for ckey, cspec in COST_MODELS.items():
            rt_pct = cspec["btc_rt_pct"] if asset_key == "BTC" else cspec["other_rt_pct"]
            total_cost_pct = rt_pct * weighted_fee_units
            net_pct = weighted_gross_pct - total_cost_pct
            cost_breakdown[ckey] = {
                "net_pct": net_pct,
                "cost_pct": total_cost_pct,
                "net_money": (net_pct / 100.0) * notional_full,
                "cost_money": (total_cost_pct / 100.0) * notional_full,
            }

        tp1_px = float((sig or {}).get("take_profit_1") or 0.0)
        init_risk_pct = (abs(tp1_px - entry) / entry * 100.0) if tp1_px > 0 else 0.0
        is_stale_ttl = ("TIME_STOP_TTL" in leg_names) and (max_ttl_mins > 120)
        archetype = " + ".join(leg_names)

        rec = {
            "signal_id": key,
            "timeframe": tf,
            "direction": direction,
            "entry_price": round(entry, 2),
            "notional_full": round(notional_full, 2),
            "qty_units": qty_units,
            "init_risk_pct": round(init_risk_pct, 4),
            "weighted_exposure": round(weighted_fee_units, 2),
            "legs_count": len(legs),
            "leg_names": leg_names,
            "archetype": archetype,
            "setup_tag": _classify_setup_tag(str((sig or {}).get("reason") or first.get("reason") or ""), tf),
            "source": str(first.get("source") or (sig or {}).get("source") or "BOT_AUTO").upper(),
            "is_stale_ttl": is_stale_ttl,
            "max_ttl_mins": max_ttl_mins,
            "costs": cost_breakdown,
        }
        if sig is not None and sig_status == "ACTIVE":
            partial_open_legs.append(rec)
        else:
            closed_positions.append(rec)

    return closed_positions, partial_open_legs


def _build_open_exposure(
    active_signals: List[Dict[str, Any]],
    partial_open_recs: List[Dict[str, Any]],
    live_price: Optional[float],
    asset_key: str,
) -> Dict[str, Any]:
    partial_by_sig = {p["signal_id"]: p for p in partial_open_recs}
    open_items: List[Dict[str, Any]] = []
    tot_realized_partial_money = 0.0
    tot_unrealized_money = 0.0
    tot_open_notional = 0.0

    for s in active_signals:
        tf = str(s.get("timeframe") or "1M").upper()
        if tf == "15M":
            continue
        entry = float(s.get("entry_price") or 0.0)
        if entry <= 0:
            continue
        rem_pct = float(s.get("remaining_pct") or 100.0)
        rem_frac = max(0.0, min(1.0, rem_pct / 100.0))
        qty_units = _parse_qty_units(str(s.get("qty_traded") or ""), asset_key)
        open_notional = entry * qty_units * rem_frac
        is_buy = "BUY" in str(s.get("direction") or "").upper()
        mark = float(live_price) if (live_price and live_price > 0) else entry
        unr_pct = ((mark - entry) / entry * 100.0) if is_buy else ((entry - mark) / entry * 100.0)
        unr_money = (unr_pct / 100.0) * open_notional

        prec = partial_by_sig.get(s["id"])
        realized_partial_mon = prec["costs"]["bot_sim"]["net_money"] if prec else 0.0
        realized_partial_pct = prec["costs"]["bot_sim"]["net_pct"] if prec else 0.0
        tot_realized_partial_money += realized_partial_mon
        tot_unrealized_money += unr_money
        tot_open_notional += open_notional

        open_items.append({
            "signal_id": s["id"],
            "timeframe": tf,
            "direction": s["direction"],
            "entry_price": round(entry, 2),
            "remaining_pct": rem_pct,
            "open_notional": round(open_notional, 2),
            "realized_partial_pct": round(realized_partial_pct, 3),
            "realized_partial_money": round(realized_partial_mon, 2),
            "unrealized_runner_pct": round(unr_pct, 3),
            "unrealized_runner_money": round(unr_money, 2),
        })

    return {
        "active_positions_count": len(open_items),
        "partial_open_count": sum(1 for x in open_items if x["remaining_pct"] < 100.0),
        "pure_open_count": sum(1 for x in open_items if x["remaining_pct"] >= 100.0),
        "open_notional_money": round(tot_open_notional, 2),
        "partial_realized_money": round(tot_realized_partial_money, 2),
        "unrealized_open_money": round(tot_unrealized_money, 2),
        "mark_price_used": round(float(live_price), 2) if (live_price and live_price > 0) else None,
        "positions": open_items,
    }


def compute_grouped_trade_analytics(
    symbol: str = "BTC",
    source: Optional[str] = None,
    live_price: Optional[float] = None,
) -> Dict[str, Any]:
    """Computes read-only grouped-position ledger analytics and cost sensitivity."""
    asset_key = _infer_asset_key(symbol, symbol)
    with _lock:
        conn = get_connection()
        try:
            cur = conn.cursor()
            t_conds: List[str] = []
            t_params: List[Any] = []
            sym_cond, sym_params = _build_symbol_filter(symbol, col="t.symbol")
            if sym_cond:
                t_conds.append(sym_cond)
                t_params.extend(sym_params)
            if source:
                t_conds.append("coalesce(t.source, s.source, 'BOT_AUTO') = ?")
                t_params.append(source.upper())
            t_where = f"WHERE {' AND '.join(t_conds)}" if t_conds else ""

            trades_desc = [
                dict(r)
                for r in cur.execute(
                    f"""
                    SELECT t.*, coalesce(t.timeframe, s.timeframe, '1M') AS timeframe,
                           coalesce(t.exit_leg, 'FULL') AS exit_leg,
                           coalesce(t.source, s.source, 'BOT_AUTO') AS source,
                           coalesce(nullif(t.qty_traded, ''), nullif(s.qty_traded, ''), '') AS qty_traded
                    FROM trades t
                    LEFT JOIN signals s ON t.signal_id = s.id
                    {t_where}
                    ORDER BY t.id DESC;
                    """,
                    tuple(t_params),
                ).fetchall()
            ]

            s_conds: List[str] = []
            s_params: List[Any] = []
            ss_cond, ss_params = _build_symbol_filter(symbol, col="symbol")
            if ss_cond:
                s_conds.append(ss_cond)
                s_params.extend(ss_params)
            if source:
                s_conds.append("coalesce(source, 'BOT_AUTO') = ?")
                s_params.append(source.upper())
            s_where = f"WHERE {' AND '.join(s_conds)}" if s_conds else ""
            all_signals = [
                dict(r)
                for r in cur.execute(f"SELECT * FROM signals {s_where} ORDER BY id DESC;", tuple(s_params)).fetchall()
            ]
        finally:
            conn.close()

    signals_by_id = {int(s["id"]): s for s in all_signals}
    active_signals = [s for s in all_signals if str(s.get("status") or "").upper() == "ACTIVE"]

    grouped_legs: Dict[Optional[int], List[Dict[str, Any]]] = defaultdict(list)
    unlinked_idx = -1
    for t in trades_desc:
        sid = t.get("signal_id")
        if sid is None:
            grouped_legs[unlinked_idx].append(t)
            unlinked_idx -= 1
        else:
            grouped_legs[int(sid)].append(t)

    closed_positions, partial_open_recs = _reconstruct_closed_positions(grouped_legs, signals_by_id, asset_key)
    stale_outliers = [p for p in closed_positions if p["is_stale_ttl"]]
    clean_closed = [p for p in closed_positions if not p["is_stale_ttl"]]

    tf_1m = [p for p in closed_positions if p["timeframe"] == "1M"]
    tf_5m = [p for p in closed_positions if p["timeframe"] == "5M"]

    setup_buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for p in closed_positions:
        setup_buckets[p["setup_tag"]].append(p)
    setup_rows = []
    for tag, items in sorted(setup_buckets.items(), key=lambda kv: -len(kv[1])):
        bot_s = _calc_metrics_for_cost(items, "bot_sim")
        real_s = _calc_metrics_for_cost(items, "maker_taker_realistic")
        gross_s = _calc_metrics_for_cost(items, "gross")
        setup_rows.append({
            "setup_tag": tag,
            "count": len(items),
            "win_rate_bot_sim_pct": bot_s["win_rate_pct"],
            "gross_pct": gross_s["net_pnl_pct"],
            "bot_sim_net_pct": bot_s["net_pnl_pct"],
            "bot_sim_net_money": bot_s["net_pnl_money"],
            "realistic_net_pct": real_s["net_pnl_pct"],
            "realistic_net_money": real_s["net_pnl_money"],
        })

    return {
        "asset": asset_key,
        "currency": "INR" if asset_key == "NIFTY" else "USD",
        "cost_models": COST_MODELS,
        "naive_leg_audit": _compute_naive_leg_summary(trades_desc, ui_limit=100),
        "closed_positions_count": len(closed_positions),
        "closed_positions_summary": _summarize_group(closed_positions),
        "outlier_audit": {
            "stale_ttl_count": len(stale_outliers),
            "stale_ttl_threshold_mins": 120,
            "stale_ttl_net_bot_sim_pct": round(sum(p["costs"]["bot_sim"]["net_pct"] for p in stale_outliers), 3),
            "stale_ttl_net_bot_sim_money": round(sum(p["costs"]["bot_sim"]["net_money"] for p in stale_outliers), 2),
            "stale_ttl_ids": [p["signal_id"] for p in stale_outliers],
            "closed_excl_stale_ttl_count": len(clean_closed),
            "closed_excl_stale_ttl": _summarize_group(clean_closed),
        },
        "by_timeframe": {
            "1M": _summarize_group(tf_1m),
            "5M": _summarize_group(tf_5m),
        },
        "outcome_distribution": {
            "ALL": _build_archetype_distribution(closed_positions),
            "1M": _build_archetype_distribution(tf_1m),
            "5M": _build_archetype_distribution(tf_5m),
        },
        "setup_breakdown": setup_rows,
        "open_exposure": _build_open_exposure(active_signals, partial_open_recs, live_price, asset_key),
    }
