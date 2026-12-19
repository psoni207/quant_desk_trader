"""Shared Signal Activation, Manual Execution & Position Scaling Lifecycle Monitor.

Used uniformly across BTC/USD, Gold (XAU/USD), and NIFTY 50:
- Tracks BOT_AUTO vs USER_MANUAL trades cleanly in SQLite (signals + trades ledger)
- Allows up to max_concurrent_per_tf (default 2) concurrent BOT_AUTO slots per (asset, timeframe)
- Prevents duplicate entries on the same candle timestamp & filters off-market ticks
- Executes Multi-Tranche Position Scaling:
  1. Tranche 1: Scales out 50% at TP1, booking partial profit & locking Breakeven
  2. Tranche 2: Trails remaining 50% runner dynamically toward TP2
- Enforces Intraday Time-Stop (TTL) so stalled positions never choke the engine
"""

import time
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, List, Callable, Optional
from backend.database.db import (
    get_active_signals,
    get_signal_by_id,
    save_signal,
    update_signal_status,
    update_signal_breakeven,
    update_signal_tp1_partial,
    update_signal_trail_sl,
    save_trade,
    signal_exists_for_bar,
)

IST = timezone(timedelta(hours=5, minutes=30))


def format_qty_traded(asset_key: str, lot_size: Optional[float] = None) -> str:
    ak = asset_key.upper()
    if "BTC" in ak:
        lots = lot_size if (lot_size and lot_size > 0) else 0.05
        return f"{lots:g} BTC"
    if "GOLD" in ak or "XAU" in ak:
        lots = lot_size if (lot_size and lot_size > 0) else 0.02
        return f"{lots:g} Lots"
    lots = lot_size if (lot_size and lot_size > 0) else 1
    qty = int(round(lots * 25))
    return f"{lots:g} Lot ({qty} Qty)"


def _record_trade_exit(
    sig: Dict[str, Any],
    exit_price: float,
    dt_str: str,
    pnl_pct: float,
    outcome: str,
    exit_leg: str,
    reason: str,
):
    save_trade({
        'signal_id': sig['id'],
        'symbol': sig['symbol'],
        'direction': sig['direction'],
        'entry_time': sig['dt_str'],
        'entry_price': float(sig['entry_price']),
        'exit_time': dt_str,
        'exit_price': round(float(exit_price), 2),
        'pnl_pct': round(float(pnl_pct), 2),
        'outcome': outcome,
        'exit_leg': exit_leg,
        'confidence': float(sig.get('confidence') or 75.0),
        'reason': reason,
        'timeframe': (sig.get('timeframe') or '1M').upper(),
        'source': (sig.get('source') or 'BOT_AUTO').upper(),
        'qty_traded': sig.get('qty_traded') or format_qty_traded(sig['symbol']),
    })


def monitor_active_positions(
    asset_key: str,
    price: float,
    dt_str: str,
    curr_sym: str = "$",
    fee_pct: float = 0.03,
    broadcast_fn: Optional[Callable[[str, Dict[str, Any]], None]] = None,
) -> int:
    """Monitors active BOT_AUTO & USER_MANUAL signals for TP1 scale-out, 1R BE, SL, TP2, and TTL."""
    active_signals = get_active_signals(symbol=asset_key)
    for sig in active_signals:
        direction = sig['direction']
        entry = float(sig['entry_price'])
        sl = float(sig['stop_loss'])
        tp1 = float(sig['take_profit_1'])
        tp2 = float(sig['take_profit_2'])
        reason_text = sig.get('reason') or ''
        tf = (sig.get('timeframe') or '1M').upper()
        tp1_hit = int(sig.get('tp1_hit') or 0)
        sig_source = (sig.get('source') or 'BOT_AUTO').upper()

        if entry <= 0:
            continue

        is_buy = direction == "BUY"
        unrealized_pnl = ((price - entry) / entry * 100.0) if is_buy else ((entry - price) / entry * 100.0)
        initial_risk_pct = abs(entry - sl) / entry * 100.0
        be_trigger_pct = max(0.06, min(initial_risk_pct * 0.85, 0.22))
        already_be = (tp1_hit == 1) or ("Breakeven" in reason_text) or ("BE Locked" in reason_text)

        buffer_frac = 0.00025 if curr_sym == "$" else 0.00020
        be_sl = round(entry * (1.0 + buffer_frac), 2) if is_buy else round(entry * (1.0 - buffer_frac), 2)

        # 0. Intraday Time-Stop TTL (only auto-expires stale BOT_AUTO trades or restart >3.5% spot gap)
        now_sec = int(time.time())
        sig_ts = int(sig.get('timestamp') or 0)
        sig_ts_sec = sig_ts // 1000 if sig_ts > 10_000_000_000 else sig_ts
        age_sec = (now_sec - sig_ts_sec) if sig_ts_sec > 0 else 0
        ttl_sec = (3600 if tp1_hit == 1 else 900) if tf == "1M" else (10800 if tp1_hit == 1 else 3600)
        spot_gap_pct = abs(price - entry) / entry
        if (sig_source == 'BOT_AUTO' and sig_ts_sec > 0 and age_sec > ttl_sec) or spot_gap_pct > 0.035:
            realized_pnl = round(unrealized_pnl - fee_pct, 2) if spot_gap_pct <= 0.035 else 0.0
            outcome_label = "WIN_FULL" if realized_pnl > 0.06 else ("BREAKEVEN_EXIT" if realized_pnl >= -0.02 else "EXPIRED")
            status_str = "CLOSED_EXPIRED" if outcome_label == "EXPIRED" else f"CLOSED_{outcome_label}"
            update_signal_status(sig['id'], status_str)
            _record_trade_exit(
                sig, price, dt_str, realized_pnl, outcome_label, 'TIME_STOP_TTL',
                f"⏱️ Time-Stop / Stale Slot Expiry ({age_sec // 60}m) at {curr_sym}{price:,.2f}"
            )
            if broadcast_fn:
                broadcast_fn('trade_closed', {'id': sig['id'], 'symbol': sig['symbol'], 'timeframe': tf, 'outcome': outcome_label, 'pnl': realized_pnl, 'source': sig_source})
            continue

        # 1. Check Stop Loss / Trailed Stop Exit FIRST
        hit_sl = (price <= sl) if is_buy else (price >= sl)
        if hit_sl:
            realized_pnl = round(unrealized_pnl - fee_pct, 2)
            if tp1_hit == 1:
                outcome_label = "WIN_FULL" if realized_pnl > 0.06 else "BREAKEVEN_EXIT"
                status_str = "CLOSED_WIN_TRAIL" if outcome_label == "WIN_FULL" else "CLOSED_BREAKEVEN_EXIT"
                update_signal_status(sig['id'], status_str)
                _record_trade_exit(
                    sig, price, dt_str, realized_pnl, outcome_label, 'RUNNER_TRAIL',
                    f"🛡️ Runner Trailed Exit (Remaining 50%) at {curr_sym}{sl:,.2f}"
                )
            else:
                outcome_label = "BREAKEVEN_EXIT" if already_be else "SL_HIT"
                update_signal_status(sig['id'], f"CLOSED_{outcome_label}")
                _record_trade_exit(
                    sig, price, dt_str, realized_pnl, outcome_label,
                    'BE_EXIT' if outcome_label == 'BREAKEVEN_EXIT' else 'SL_HIT',
                    f"{'🛡️ Breakeven Stop' if outcome_label == 'BREAKEVEN_EXIT' else '❌ Stop Loss'} triggered at {curr_sym}{sl:,.2f}"
                )
            if broadcast_fn:
                broadcast_fn('trade_closed', {'id': sig['id'], 'symbol': sig['symbol'], 'timeframe': tf, 'outcome': outcome_label, 'pnl': realized_pnl, 'source': sig_source})
            continue

        # 2. Check Full TP2 Hit
        hit_tp2 = (price >= tp2) if is_buy else (price <= tp2)
        if hit_tp2:
            realized_pnl = round(unrealized_pnl - fee_pct, 2)
            leg = 'RUNNER_TP2' if tp1_hit == 1 else 'FULL'
            leg_note = " (Remaining 50% Runner)" if tp1_hit == 1 else ""
            update_signal_status(sig['id'], "CLOSED_WIN_FULL")
            _record_trade_exit(
                sig, price, dt_str, realized_pnl, 'WIN_FULL', leg,
                f"🎯 Take Profit TP2{leg_note} triggered at {curr_sym}{tp2:,.2f}"
            )
            if broadcast_fn:
                broadcast_fn('trade_closed', {'id': sig['id'], 'symbol': sig['symbol'], 'timeframe': tf, 'outcome': 'WIN_FULL', 'pnl': realized_pnl, 'source': sig_source})
            continue

        # 3. Check TP1 Scale-Out (50% Partial Profit + Automatic Breakeven Lock)
        hit_tp1 = (tp1_hit == 0) and (
            (is_buy and tp1 > entry and price >= tp1) or
            ((not is_buy) and tp1 < entry and price <= tp1)
        )
        if hit_tp1:
            partial_pnl = round(unrealized_pnl - fee_pct, 2)
            new_sl = max(sl, be_sl) if is_buy else min(sl, be_sl)
            note = f"💰 TP1 Scaled Out 50% (+{partial_pnl:.2f}%) | 🛡️ 1R BE Locked"
            update_signal_tp1_partial(sig['id'], new_sl, note)
            _record_trade_exit(
                sig, price, dt_str, partial_pnl, 'TP1_PARTIAL', 'TP1_PARTIAL_50%',
                f"💰 TP1 Scaled Out 50% at {curr_sym}{tp1:,.2f} • Remaining 50% Runner Locked at BE"
            )
            if broadcast_fn:
                broadcast_fn('tp1_partial_closed', {
                    'id': sig['id'], 'symbol': sig['symbol'], 'timeframe': tf,
                    'new_sl': new_sl, 'pnl': partial_pnl, 'dt_str': dt_str, 'source': sig_source
                })
            continue

        # 4. Pre-TP1 1R Breakeven Trailing Stop
        if not already_be and unrealized_pnl >= be_trigger_pct:
            if (is_buy and be_sl > sl) or ((not is_buy) and be_sl < sl):
                note = f"🛡️ 1R Breakeven Dragged (+{unrealized_pnl:.2f}%)"
                update_signal_breakeven(sig['id'], be_sl, note)
                if broadcast_fn:
                    broadcast_fn('breakeven_triggered', {
                        'id': sig['id'], 'symbol': sig['symbol'], 'timeframe': tf,
                        'new_sl': be_sl, 'entry': entry, 'pnl': unrealized_pnl, 'dt_str': dt_str, 'source': sig_source
                    })

        # 5. Post-TP1 Runner Dynamic Trail (locks 45% of peak open gain above entry)
        elif tp1_hit == 1:
            if is_buy and price > entry:
                trailed = round(entry + (price - entry) * 0.45, 2)
                if trailed > sl:
                    update_signal_trail_sl(sig['id'], trailed)
            elif (not is_buy) and price < entry:
                trailed = round(entry - (entry - price) * 0.45, 2)
                if trailed < sl:
                    update_signal_trail_sl(sig['id'], trailed)

    return len(active_signals)


def activate_best_signal_for_timeframe(
    asset_key: str,
    symbol_label: str,
    timeframe: str,
    candidates: List[Any],
    current_price: float,
    dt_str: str,
    curr_sym: str = "$",
    broadcast_fn: Optional[Callable[[str, Dict[str, Any]], None]] = None,
    diag_out: Optional[Dict[str, Any]] = None,
    max_concurrent_per_tf: int = 2,
) -> Optional[int]:
    """Activates the highest-confidence fresh BOT_AUTO signal when slot capacity allows."""
    tf_upper = timeframe.upper()
    active_bot_for_tf = get_active_signals(symbol=asset_key, timeframe=tf_upper, source='BOT_AUTO')
    if len(active_bot_for_tf) >= max_concurrent_per_tf:
        if diag_out is not None:
            diag_out.update({
                'status': 'SLOT_OCCUPIED',
                'detail': f"{len(active_bot_for_tf)}/{max_concurrent_per_tf} Active (#{active_bot_for_tf[0]['id']} {active_bot_for_tf[0]['direction']})",
                'scored_candidates': len(candidates or []),
            })
        return None

    if not candidates:
        if diag_out is not None:
            diag_out.update({
                'status': 'SCANNING',
                'detail': diag_out.get('detail') or f"Awaiting {tf_upper} setup confluence",
                'scored_candidates': 0,
            })
        return None

    candidates_sorted = sorted(
        candidates,
        key=lambda s: (float(getattr(s, 'confidence_score', 75.0)), s.timestamp),
        reverse=True,
    )
    now_sec = int(time.time())
    max_age_sec = 420 if tf_upper == "1M" else (1200 if tf_upper == "5M" else 2700)
    last_skip_reason = "No eligible setup"

    for cand in candidates_sorted:
        cand_ts_sec = cand.timestamp // 1000 if cand.timestamp > 10_000_000_000 else int(cand.timestamp)
        if (now_sec - cand_ts_sec) > max_age_sec:
            last_skip_reason = f"Stale bar ({(now_sec - cand_ts_sec)}s > {max_age_sec}s)"
            continue

        if signal_exists_for_bar(asset_key, tf_upper, cand.timestamp):
            last_skip_reason = "Duplicate bar already signaled"
            continue

        entry_price = cand.entry_price if cand.entry_price > 0 else current_price
        sl = cand.stop_loss
        tp1 = cand.take_profit_1
        tp2 = cand.take_profit_2

        if current_price > 0 and (abs(entry_price - current_price) / current_price) > 0.015:
            last_skip_reason = f"Entry {curr_sym}{entry_price:,.2f} > 1.5% from spot"
            continue

        # Bracket safety: if FVG limit sits slightly behind spot, use live spot if still cleanly ahead of SL
        if cand.direction == "BUY":
            if current_price <= sl or current_price >= tp2:
                last_skip_reason = f"Spot outside BUY bracket ({sl:.2f}..{tp2:.2f})"
                continue
        else:
            if current_price >= sl or current_price <= tp2:
                last_skip_reason = f"Spot outside SELL bracket ({tp2:.2f}..{sl:.2f})"
                continue

        conf_score = float(getattr(cand, 'confidence_score', 75.0))
        tier = getattr(cand, 'tier', '') or ('STRONG_BUY' if conf_score >= 80 and cand.direction == 'BUY' else ('STRONG_SELL' if conf_score >= 80 else cand.direction))
        breakdown = getattr(cand, 'factor_breakdown', '')
        qty_str = format_qty_traded(asset_key)

        sig_id = save_signal({
            'symbol': symbol_label,
            'timestamp': cand.timestamp,
            'dt_str': dt_str,
            'direction': cand.direction,
            'entry_price': entry_price,
            'stop_loss': sl,
            'take_profit_1': tp1,
            'take_profit_2': tp2,
            'risk_reward': cand.risk_reward,
            'status': 'ACTIVE',
            'reason': cand.reason,
            'timeframe': tf_upper,
            'confidence': conf_score,
            'tier': tier,
            'remaining_pct': 100.0,
            'tp1_hit': 0,
            'trail_sl': sl,
            'factor_breakdown': breakdown,
            'source': 'BOT_AUTO',
            'qty_traded': qty_str,
        })

        if diag_out is not None:
            diag_out.update({
                'status': 'SIGNAL_ARMED',
                'detail': f"Auto-Executed #{sig_id} {cand.direction} ({conf_score:.0f}%)",
                'scored_candidates': len(candidates_sorted),
                'top_score': conf_score,
            })

        dir_icon = "🟢" if cand.direction == "BUY" else "🔴"
        print(f"\n {dir_icon} BOT AUTO-TRADE #{sig_id} {asset_key} ({tf_upper}) [{tier} {conf_score:.0f}%] | {qty_str} @ {curr_sym}{entry_price:,.2f} (SL {curr_sym}{sl:,.2f} / TP2 {curr_sym}{tp2:,.2f})")

        if broadcast_fn:
            broadcast_fn('signal_generated', {
                'id': sig_id,
                'symbol': symbol_label,
                'timeframe': tf_upper,
                'direction': cand.direction,
                'entry_price': entry_price,
                'stop_loss': sl,
                'take_profit_1': tp1,
                'take_profit_2': tp2,
                'risk_reward': cand.risk_reward,
                'confidence': conf_score,
                'tier': tier,
                'factor_breakdown': breakdown,
                'reason': cand.reason,
                'source': 'BOT_AUTO',
                'qty_traded': qty_str,
            })
        return sig_id

    if diag_out is not None:
        diag_out.update({
            'status': 'FILTERED',
            'detail': last_skip_reason,
            'scored_candidates': len(candidates_sorted),
            'top_score': float(getattr(candidates_sorted[0], 'confidence_score', 0.0)),
        })
    return None


def open_manual_trade(
    asset_key: str,
    symbol_label: str,
    direction: str,
    entry_price: float,
    timeframe: str = "5M",
    lot_size: Optional[float] = None,
    stop_loss: Optional[float] = None,
    take_profit_2: Optional[float] = None,
    note: str = "",
    broadcast_fn: Optional[Callable[[str, Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """Opens a live USER_MANUAL trade tracked alongside bot positions."""
    now_ist = datetime.now(IST)
    dt_str = now_ist.strftime('%Y-%m-%d %H:%M:%S IST')
    ts_ms = int(now_ist.timestamp() * 1000)
    dir_up = direction.upper()
    if dir_up not in ("BUY", "SELL"):
        dir_up = "BUY"
    tf_up = timeframe.upper()

    ak = asset_key.upper()
    default_sl_frac = 0.0020 if "BTC" in ak else (0.0012 if ("GOLD" in ak or "XAU" in ak) else 0.0010)
    sl_dist = max(entry_price * default_sl_frac, 0.50 if "GOLD" in ak else 5.0)

    if stop_loss and stop_loss > 0:
        sl = round(float(stop_loss), 2)
    else:
        sl = round(entry_price - sl_dist if dir_up == "BUY" else entry_price + sl_dist, 2)

    risk = max(abs(entry_price - sl), 1e-4)
    if take_profit_2 and take_profit_2 > 0:
        tp2 = round(float(take_profit_2), 2)
    else:
        tp2 = round(entry_price + 1.85 * risk if dir_up == "BUY" else entry_price - 1.85 * risk, 2)

    tp1 = round(entry_price + 1.0 * risk if dir_up == "BUY" else entry_price - 1.0 * risk, 2)
    rr = round(abs(tp2 - entry_price) / risk, 2)
    qty_str = format_qty_traded(ak, lot_size)
    setup_reason = note.strip() or f"👤 Manual User Execution ({tf_up} Discretionary)"

    sig_id = save_signal({
        'symbol': symbol_label,
        'timestamp': ts_ms,
        'dt_str': dt_str,
        'direction': dir_up,
        'entry_price': round(float(entry_price), 2),
        'stop_loss': sl,
        'take_profit_1': tp1,
        'take_profit_2': tp2,
        'risk_reward': rr,
        'status': 'ACTIVE',
        'reason': setup_reason,
        'timeframe': tf_up,
        'confidence': 100.0,
        'tier': f"MANUAL_{dir_up}",
        'remaining_pct': 100.0,
        'tp1_hit': 0,
        'trail_sl': sl,
        'factor_breakdown': 'Manual User Execution',
        'source': 'USER_MANUAL',
        'qty_traded': qty_str,
    })

    payload = {
        'id': sig_id,
        'symbol': symbol_label,
        'timeframe': tf_up,
        'direction': dir_up,
        'entry_price': round(float(entry_price), 2),
        'stop_loss': sl,
        'take_profit_1': tp1,
        'take_profit_2': tp2,
        'risk_reward': rr,
        'confidence': 100.0,
        'tier': f"MANUAL_{dir_up}",
        'reason': setup_reason,
        'source': 'USER_MANUAL',
        'qty_traded': qty_str,
        'dt_str': dt_str,
    }
    if broadcast_fn:
        broadcast_fn('signal_generated', payload)
    return payload


def close_trade_manually(
    signal_id: int,
    exit_price: float,
    fee_pct: float = 0.03,
    broadcast_fn: Optional[Callable[[str, Dict[str, Any]], None]] = None,
) -> Optional[Dict[str, Any]]:
    """Closes an ACTIVE signal (manual or bot) at current live price and logs to trades ledger."""
    sig = get_signal_by_id(signal_id)
    if not sig or sig.get('status') != 'ACTIVE':
        return None

    now_ist = datetime.now(IST)
    dt_str = now_ist.strftime('%Y-%m-%d %H:%M:%S IST')
    entry = float(sig['entry_price'])
    is_buy = sig['direction'] == 'BUY'
    raw_pnl = ((exit_price - entry) / entry * 100.0) if is_buy else ((entry - exit_price) / entry * 100.0)
    realized_pnl = round(raw_pnl - fee_pct, 2)
    outcome = 'MANUAL_WIN' if realized_pnl > 0.02 else ('BREAKEVEN_EXIT' if realized_pnl >= -0.02 else 'MANUAL_LOSS')
    update_signal_status(signal_id, f"CLOSED_{outcome}")
    _record_trade_exit(
        sig, exit_price, dt_str, realized_pnl, outcome, 'MANUAL_CLOSE',
        f"👤 Manual Close @ {exit_price:,.2f} | {sig.get('reason', '')}"
    )
    if broadcast_fn:
        broadcast_fn('trade_closed', {
            'id': signal_id, 'symbol': sig['symbol'], 'timeframe': sig.get('timeframe', '5M'),
            'outcome': outcome, 'pnl': realized_pnl, 'source': sig.get('source', 'USER_MANUAL')
        })
    return {'ok': True, 'signal_id': signal_id, 'pnl_pct': realized_pnl, 'outcome': outcome}
