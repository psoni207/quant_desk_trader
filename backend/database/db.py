"""SQLite Database Management for Intraday Trading System.

Maintains historical candles, real-time generated signals, active/closed trades,
and Agentic Market Regime logs.
"""

import sqlite3
import os
import threading
from typing import List, Dict, Any, Optional

DB_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "data", "intraday.db")
_lock = threading.RLock()


def get_connection() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=15.0)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with _lock:
        conn = get_connection()
        cursor = conn.cursor()

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS candles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            timeframe TEXT NOT NULL,
            timestamp INTEGER NOT NULL,
            dt_str TEXT NOT NULL,
            open REAL NOT NULL,
            high REAL NOT NULL,
            low REAL NOT NULL,
            close REAL NOT NULL,
            volume REAL NOT NULL,
            cvd REAL DEFAULT 0.0,
            UNIQUE(symbol, timeframe, timestamp)
        );
        """)

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS signals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            timestamp INTEGER NOT NULL,
            dt_str TEXT NOT NULL,
            direction TEXT NOT NULL,
            entry_price REAL NOT NULL,
            stop_loss REAL NOT NULL,
            take_profit_1 REAL NOT NULL,
            take_profit_2 REAL NOT NULL,
            risk_reward REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'ACTIVE',
            reason TEXT NOT NULL,
            timeframe TEXT DEFAULT '1M',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """)

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            signal_id INTEGER,
            symbol TEXT NOT NULL,
            direction TEXT NOT NULL,
            entry_time TEXT NOT NULL,
            entry_price REAL NOT NULL,
            exit_time TEXT NOT NULL,
            exit_price REAL NOT NULL,
            pnl_pct REAL NOT NULL,
            outcome TEXT NOT NULL,
            reason TEXT NOT NULL,
            timeframe TEXT DEFAULT '1M',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """)

        for alter_sql in [
            "ALTER TABLE signals ADD COLUMN timeframe TEXT DEFAULT '1M';",
            "ALTER TABLE signals ADD COLUMN confidence REAL DEFAULT 75.0;",
            "ALTER TABLE signals ADD COLUMN tier TEXT DEFAULT 'BUY';",
            "ALTER TABLE signals ADD COLUMN remaining_pct REAL DEFAULT 100.0;",
            "ALTER TABLE signals ADD COLUMN tp1_hit INTEGER DEFAULT 0;",
            "ALTER TABLE signals ADD COLUMN trail_sl REAL;",
            "ALTER TABLE signals ADD COLUMN factor_breakdown TEXT DEFAULT '';",
            "ALTER TABLE signals ADD COLUMN source TEXT DEFAULT 'BOT_AUTO';",
            "ALTER TABLE signals ADD COLUMN qty_traded TEXT DEFAULT '';",
            "ALTER TABLE trades ADD COLUMN timeframe TEXT DEFAULT '1M';",
            "ALTER TABLE trades ADD COLUMN exit_leg TEXT DEFAULT 'FULL';",
            "ALTER TABLE trades ADD COLUMN confidence REAL DEFAULT 75.0;",
            "ALTER TABLE trades ADD COLUMN source TEXT DEFAULT 'BOT_AUTO';",
            "ALTER TABLE trades ADD COLUMN qty_traded TEXT DEFAULT '';",
        ]:
            try:
                cursor.execute(alter_sql)
            except Exception:
                pass

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS agent_regime_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp INTEGER NOT NULL,
            dt_str TEXT NOT NULL,
            regime TEXT NOT NULL,
            risk_multiplier REAL NOT NULL,
            bull_case TEXT NOT NULL,
            bear_case TEXT NOT NULL,
            synthesis TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """)

        conn.commit()
        conn.close()

    seed_initial_trades_if_empty()


def seed_initial_trades_if_empty():
    """Disabled: historical demo trades prior to 17 Dec are no longer auto-seeded."""
    return None


def save_candles_batch(candles: List[Dict[str, Any]]):
    if not candles:
        return
    with _lock:
        conn = get_connection()
        try:
            conn.executemany("""
            INSERT INTO candles (symbol, timeframe, timestamp, dt_str, open, high, low, close, volume, cvd)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol, timeframe, timestamp) DO UPDATE SET
                high = max(candles.high, excluded.high),
                low = min(candles.low, excluded.low),
                close = excluded.close,
                volume = excluded.volume,
                cvd = excluded.cvd;
            """, [
                (
                    c['symbol'], c['timeframe'], c['timestamp'], c['dt_str'],
                    c['open'], c['high'], c['low'], c['close'], c['volume'], c.get('cvd', 0.0)
                )
                for c in candles
            ])
            conn.commit()
        finally:
            conn.close()


def signal_exists_for_bar(symbol: str, timeframe: str, timestamp: int) -> bool:
    """Checks if a signal was already saved for this asset, timeframe, and candle timestamp."""
    with _lock:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            sym_clean = symbol.upper()
            if 'BTC' in sym_clean:
                sym_cond = "symbol LIKE '%BTC%'"
            elif 'NIFTY' in sym_clean:
                sym_cond = "symbol LIKE '%NIFTY%'"
            elif 'GOLD' in sym_clean or 'XAU' in sym_clean:
                sym_cond = "(symbol LIKE '%XAU%' OR symbol LIKE '%GOLD%')"
            else:
                sym_cond = "symbol = ?"
                cursor.execute(
                    f"SELECT 1 FROM signals WHERE {sym_cond} AND coalesce(timeframe, '1M') = ? AND timestamp = ? LIMIT 1;",
                    (symbol, timeframe.upper(), timestamp)
                )
                return cursor.fetchone() is not None

            cursor.execute(
                f"SELECT 1 FROM signals WHERE {sym_cond} AND coalesce(timeframe, '1M') = ? AND timestamp = ? LIMIT 1;",
                (timeframe.upper(), timestamp)
            )
            return cursor.fetchone() is not None
        finally:
            conn.close()


def save_candle(c: Dict[str, Any]):
    with _lock:
        conn = get_connection()
        try:
            conn.execute("""
            INSERT INTO candles (symbol, timeframe, timestamp, dt_str, open, high, low, close, volume, cvd)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol, timeframe, timestamp) DO UPDATE SET
                high = max(candles.high, excluded.high),
                low = min(candles.low, excluded.low),
                close = excluded.close,
                volume = excluded.volume,
                cvd = excluded.cvd;
            """, (
                c['symbol'], c['timeframe'], c['timestamp'], c['dt_str'],
                c['open'], c['high'], c['low'], c['close'], c['volume'], c.get('cvd', 0.0)
            ))
            conn.commit()
        finally:
            conn.close()


def get_recent_candles(symbol: str = "BTCUSDT", timeframe: str = "15m", limit: int = 100) -> List[Dict[str, Any]]:
    with _lock:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("""
            SELECT symbol, timeframe, timestamp, dt_str, open, high, low, close, volume, cvd
            FROM candles
            WHERE symbol = ? AND timeframe = ?
            ORDER BY timestamp DESC
            LIMIT ?;
            """, (symbol, timeframe, limit))
            rows = cursor.fetchall()
            results = [dict(r) for r in reversed(rows)]
            return results
        finally:
            conn.close()


def _build_symbol_filter(symbol: Optional[str], col: str = "symbol") -> tuple:
    """Returns (sql_condition, params_list) for uniform BTC/NIFTY/GOLD symbol filtering."""
    if not symbol:
        return None, []
    sym_clean = symbol.upper()
    if 'BTC' in sym_clean:
        return f"{col} LIKE '%BTC%'", []
    if 'NIFTY' in sym_clean:
        return f"{col} LIKE '%NIFTY%'", []
    if 'GOLD' in sym_clean or 'XAU' in sym_clean:
        return f"({col} LIKE '%XAU%' OR {col} LIKE '%GOLD%')", []
    return f"{col} LIKE ?", [f"%{symbol}%"]


def save_signal(sig: Dict[str, Any]) -> int:
    timeframe = sig.get('timeframe')
    if not timeframe:
        reason_upper = (sig.get('reason') or '').upper()
        if '5M' in reason_upper or 'TREND EXPANSION' in reason_upper:
            timeframe = '5M'
        elif 'ASIAN' in reason_upper or 'SWEEP' in reason_upper or 'ALPHA' in reason_upper or '15M' in reason_upper or 'SWING' in reason_upper:
            timeframe = '15M'
        else:
            timeframe = '1M'

    direction = sig['direction']
    default_tier = sig.get('tier') or ('BUY' if direction == 'BUY' else 'SELL')
    source = (sig.get('source') or 'BOT_AUTO').upper()
    qty_traded = sig.get('qty_traded') or ''

    with _lock:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("""
            INSERT INTO signals (
                symbol, timestamp, dt_str, direction, entry_price, stop_loss,
                take_profit_1, take_profit_2, risk_reward, status, reason, timeframe,
                confidence, tier, remaining_pct, tp1_hit, trail_sl, factor_breakdown,
                source, qty_traded
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """, (
                sig['symbol'], sig['timestamp'], sig['dt_str'], direction,
                sig['entry_price'], sig['stop_loss'], sig['take_profit_1'], sig['take_profit_2'],
                sig['risk_reward'], sig.get('status', 'ACTIVE'), sig['reason'], timeframe,
                sig.get('confidence', 75.0), default_tier, sig.get('remaining_pct', 100.0),
                sig.get('tp1_hit', 0), sig.get('trail_sl', sig['stop_loss']),
                sig.get('factor_breakdown', ''), source, qty_traded
            ))
            conn.commit()
            return cursor.lastrowid
        finally:
            conn.close()


def update_signal_status(signal_id: int, status: str):
    with _lock:
        conn = get_connection()
        try:
            conn.execute("UPDATE signals SET status = ? WHERE id = ?;", (status, signal_id))
            conn.commit()
        finally:
            conn.close()


def update_signal_breakeven(signal_id: int, new_sl: float, note: str = ""):
    """Updates the Stop Loss to Breakeven (1R Rule) in SQLite."""
    with _lock:
        conn = get_connection()
        try:
            if note:
                conn.execute(
                    "UPDATE signals SET stop_loss = ?, trail_sl = ?, reason = reason || ' | ' || ? WHERE id = ?;",
                    (new_sl, new_sl, note, signal_id)
                )
            else:
                conn.execute("UPDATE signals SET stop_loss = ?, trail_sl = ? WHERE id = ?;", (new_sl, new_sl, signal_id))
            conn.commit()
        finally:
            conn.close()


def update_signal_tp1_partial(signal_id: int, new_sl: float, note: str = ""):
    """Marks TP1 as scaled out (50% booked) and locks remaining 50% runner stop loss at breakeven."""
    with _lock:
        conn = get_connection()
        try:
            if note:
                conn.execute(
                    "UPDATE signals SET tp1_hit = 1, remaining_pct = 50.0, stop_loss = ?, trail_sl = ?, reason = reason || ' | ' || ? WHERE id = ?;",
                    (new_sl, new_sl, note, signal_id)
                )
            else:
                conn.execute(
                    "UPDATE signals SET tp1_hit = 1, remaining_pct = 50.0, stop_loss = ?, trail_sl = ? WHERE id = ?;",
                    (new_sl, new_sl, signal_id)
                )
            conn.commit()
        finally:
            conn.close()


def update_signal_trail_sl(signal_id: int, new_sl: float):
    """Ratchets runner trailing stop loss forward in SQLite."""
    with _lock:
        conn = get_connection()
        try:
            conn.execute("UPDATE signals SET stop_loss = ?, trail_sl = ? WHERE id = ?;", (new_sl, new_sl, signal_id))
            conn.commit()
        finally:
            conn.close()


def get_active_signals(
    symbol: Optional[str] = None,
    timeframe: Optional[str] = None,
    source: Optional[str] = None,
) -> List[Dict[str, Any]]:
    with _lock:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            conditions = ["status = 'ACTIVE'"]
            params = []
            sym_cond, sym_params = _build_symbol_filter(symbol)
            if sym_cond:
                conditions.append(sym_cond)
                params.extend(sym_params)
            if timeframe:
                conditions.append("coalesce(timeframe, '1M') = ?")
                params.append(timeframe.upper())
            if source:
                conditions.append("coalesce(source, 'BOT_AUTO') = ?")
                params.append(source.upper())

            where_clause = f"WHERE {' AND '.join(conditions)}"
            query = f"""
            SELECT *, coalesce(timeframe, '1M') as timeframe,
                   coalesce(confidence, 75.0) as confidence,
                   coalesce(remaining_pct, 100.0) as remaining_pct,
                   coalesce(tp1_hit, 0) as tp1_hit,
                   coalesce(source, 'BOT_AUTO') as source,
                   coalesce(qty_traded, '') as qty_traded
            FROM signals {where_clause} ORDER BY timestamp DESC;
            """
            cursor.execute(query, tuple(params))
            return [dict(r) for r in cursor.fetchall()]
        finally:
            conn.close()


def get_signal_by_id(signal_id: int) -> Optional[Dict[str, Any]]:
    with _lock:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                """SELECT *, coalesce(timeframe, '1M') as timeframe,
                          coalesce(confidence, 75.0) as confidence,
                          coalesce(remaining_pct, 100.0) as remaining_pct,
                          coalesce(tp1_hit, 0) as tp1_hit,
                          coalesce(source, 'BOT_AUTO') as source,
                          coalesce(qty_traded, '') as qty_traded
                   FROM signals WHERE id = ? LIMIT 1;""",
                (signal_id,)
            )
            row = cursor.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()


def get_recent_signals(
    symbol: Optional[str] = None,
    timeframe: Optional[str] = None,
    limit: int = 50
) -> List[Dict[str, Any]]:
    with _lock:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            conditions = []
            params = []
            sym_cond, sym_params = _build_symbol_filter(symbol)
            if sym_cond:
                conditions.append(sym_cond)
                params.extend(sym_params)
            if timeframe:
                conditions.append("coalesce(timeframe, '1M') = ?")
                params.append(timeframe.upper())

            where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
            query = f"""
            SELECT *, coalesce(timeframe, '1M') as timeframe,
                   coalesce(confidence, 75.0) as confidence,
                   coalesce(remaining_pct, 100.0) as remaining_pct,
                   coalesce(tp1_hit, 0) as tp1_hit,
                   coalesce(source, 'BOT_AUTO') as source,
                   coalesce(qty_traded, '') as qty_traded
            FROM signals {where_clause} ORDER BY id DESC LIMIT ?;
            """
            params.append(limit)
            cursor.execute(query, tuple(params))
            return [dict(r) for r in cursor.fetchall()]
        finally:
            conn.close()


def save_trade(t: Dict[str, Any]):
    timeframe = t.get('timeframe')
    if not timeframe:
        reason_upper = (t.get('reason') or '').upper()
        if '5M' in reason_upper or 'TREND EXPANSION' in reason_upper:
            timeframe = '5M'
        elif 'ASIAN' in reason_upper or 'SWEEP' in reason_upper or 'ALPHA' in reason_upper or '15M' in reason_upper or 'SWING' in reason_upper:
            timeframe = '15M'
        else:
            timeframe = '1M'

    source = (t.get('source') or 'BOT_AUTO').upper()
    qty_traded = t.get('qty_traded') or ''

    with _lock:
        conn = get_connection()
        try:
            conn.execute("""
            INSERT INTO trades (signal_id, symbol, direction, entry_time, entry_price, exit_time, exit_price, pnl_pct, outcome, reason, timeframe, exit_leg, confidence, source, qty_traded)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """, (
                t.get('signal_id'), t['symbol'], t['direction'], t['entry_time'],
                t['entry_price'], t['exit_time'], t['exit_price'], t['pnl_pct'],
                t['outcome'], t['reason'], timeframe, t.get('exit_leg', 'FULL'),
                t.get('confidence', 75.0), source, qty_traded
            ))
            conn.commit()
        finally:
            conn.close()


def get_recent_trades(
    symbol: Optional[str] = None,
    timeframe: Optional[str] = None,
    limit: int = 100,
    source: Optional[str] = None,
) -> List[Dict[str, Any]]:
    with _lock:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            conditions = []
            params = []
            sym_cond, sym_params = _build_symbol_filter(symbol, col="t.symbol")
            if sym_cond:
                conditions.append(sym_cond)
                params.extend(sym_params)
            if timeframe:
                conditions.append("coalesce(t.timeframe, s.timeframe, '1M') = ?")
                params.append(timeframe.upper())
            if source:
                conditions.append("coalesce(t.source, s.source, 'BOT_AUTO') = ?")
                params.append(source.upper())

            where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
            query = f"""
            SELECT t.*, coalesce(t.timeframe, s.timeframe, '1M') as timeframe,
                   coalesce(s.reason, t.reason) as signal_reason,
                   coalesce(t.exit_leg, 'FULL') as exit_leg,
                   coalesce(t.confidence, s.confidence, 75.0) as confidence,
                   coalesce(t.source, s.source, 'BOT_AUTO') as source,
                   coalesce(nullif(t.qty_traded, ''), nullif(s.qty_traded, ''), '') as qty_traded
            FROM trades t 
            LEFT JOIN signals s ON t.signal_id = s.id 
            {where_clause}
            ORDER BY t.id DESC LIMIT ?;
            """
            params.append(limit)
            cursor.execute(query, tuple(params))
            return [dict(r) for r in cursor.fetchall()]
        finally:
            conn.close()


def save_regime_log(r: Dict[str, Any]):
    with _lock:
        conn = get_connection()
        try:
            conn.execute("""
            INSERT INTO agent_regime_logs (timestamp, dt_str, regime, risk_multiplier, bull_case, bear_case, synthesis)
            VALUES (?, ?, ?, ?, ?, ?, ?);
            """, (
                r['timestamp'], r['dt_str'], r['regime'], r['risk_multiplier'],
                r['bull_case'], r['bear_case'], r['synthesis']
            ))
            conn.commit()
        finally:
            conn.close()


def get_latest_regime() -> Optional[Dict[str, Any]]:
    with _lock:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM agent_regime_logs ORDER BY id DESC LIMIT 1;")
            row = cursor.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()


def get_performance_summary() -> Dict[str, Any]:
    with _lock:
        conn = get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT pnl_pct, outcome FROM trades;")
            trades = cursor.fetchall()
            cursor.execute("SELECT count(*) FROM signals WHERE status = 'ACTIVE';")
            active_cnt = int(cursor.fetchone()[0])

            if not trades:
                return {
                    "total_trades": 0, "win_rate": 0.0, "net_pnl_pct": 0.0,
                    "profit_factor": 0.0, "active_positions": active_cnt
                }

            winning = [t['pnl_pct'] for t in trades if t['pnl_pct'] > 0]
            losing = [abs(t['pnl_pct']) for t in trades if t['pnl_pct'] <= 0]

            win_rate = (len(winning) / len(trades)) * 100.0
            net_pnl = sum(t['pnl_pct'] for t in trades)
            gross_win = sum(winning)
            gross_loss = sum(losing)
            pf = round(gross_win / gross_loss, 2) if gross_loss > 0 else (9.99 if gross_win > 0 else 0.0)

            return {
                "total_trades": len(trades),
                "win_rate": round(win_rate, 1),
                "net_pnl_pct": round(net_pnl, 2),
                "profit_factor": pf,
                "active_positions": active_cnt
            }
        finally:
            conn.close()


def clear_ledger_logs_by_date_range(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    symbol: Optional[str] = None,
    source: Optional[str] = None,
) -> Dict[str, int]:
    """Deletes closed trade ledger entries (and matching closed signals) within [start_date, end_date]."""
    import re
    date_re = re.compile(r"^\d{4}-\d{2}-\d{2}$")
    s_dt = start_date.strip() if start_date else None
    e_dt = end_date.strip() if end_date else None
    if s_dt and not date_re.match(s_dt):
        raise ValueError("Invalid start_date format (expected YYYY-MM-DD)")
    if e_dt and not date_re.match(e_dt):
        raise ValueError("Invalid end_date format (expected YYYY-MM-DD)")
    if not s_dt and not e_dt:
        raise ValueError("Provide at least start_date or end_date")
    if s_dt and e_dt and s_dt > e_dt:
        s_dt, e_dt = e_dt, s_dt

    with _lock:
        conn = get_connection()
        try:
            cur = conn.cursor()
            trade_date_expr = "substr(coalesce(nullif(exit_time, ''), nullif(entry_time, ''), created_at), 1, 10)"
            t_conds: List[str] = []
            t_params: List[Any] = []
            if s_dt:
                t_conds.append(f"{trade_date_expr} >= ?")
                t_params.append(s_dt)
            if e_dt:
                t_conds.append(f"{trade_date_expr} <= ?")
                t_params.append(e_dt)

            sym_val = None if (not symbol or symbol.upper() == "ALL") else symbol
            sym_cond, sym_params = _build_symbol_filter(sym_val)
            if sym_cond:
                t_conds.append(sym_cond)
                t_params.extend(sym_params)

            src_u = source.upper() if source else "ALL"
            if src_u in ("BOT_AUTO", "USER_MANUAL"):
                t_conds.append("coalesce(upper(source), 'BOT_AUTO') = ?")
                t_params.append(src_u)

            cur.execute(f"DELETE FROM trades WHERE {' AND '.join(t_conds)};", tuple(t_params))
            deleted_trades = cur.rowcount

            sig_date_expr = "substr(coalesce(nullif(dt_str, ''), created_at), 1, 10)"
            s_conds: List[str] = [
                "status != 'ACTIVE'",
                "id NOT IN (SELECT DISTINCT signal_id FROM trades WHERE signal_id IS NOT NULL)",
            ]
            s_params: List[Any] = []
            if s_dt:
                s_conds.append(f"{sig_date_expr} >= ?")
                s_params.append(s_dt)
            if e_dt:
                s_conds.append(f"{sig_date_expr} <= ?")
                s_params.append(e_dt)
            if sym_cond:
                s_conds.append(sym_cond)
                s_params.extend(sym_params)
            if src_u in ("BOT_AUTO", "USER_MANUAL"):
                s_conds.append("coalesce(upper(source), 'BOT_AUTO') = ?")
                s_params.append(src_u)

            cur.execute(f"DELETE FROM signals WHERE {' AND '.join(s_conds)};", tuple(s_params))
            deleted_signals = cur.rowcount

            conn.commit()
            return {"deleted_trades": deleted_trades, "deleted_signals": deleted_signals}
        finally:
            conn.close()
