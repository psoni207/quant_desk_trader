"""Unified Multi-Asset Intraday Trading Manager.

Orchestrates:
1. Bitcoin Engine (BTC/USD 1M Scalper & 15M Asian Range Sweeps)
2. Indian Equities Engine (NSE Nifty 50 ORB, CPR, Options PCR, 03:15 PM Auto-Exit)
3. Gold Engine (XAU/USD London/NY Momentum, DXY Inverse Correlation, Dynamic Lot Sizing)
"""

import time
import threading
from typing import Dict, Any, List, Optional, Callable, Tuple
from datetime import datetime, timezone, timedelta

from backend.database.db import (
    get_active_signals, update_signal_status, save_trade
)
from backend.live_engine import LiveTradingEngine
from backend.signal_executor import (
    monitor_active_positions,
    activate_best_signal_for_timeframe,
    open_manual_trade,
    close_trade_manually,
    _record_trade_exit,
)
from btc_engine.confidence_scorer import score_and_filter_signals
from indian_engine.nse_feed import NSEMarketFeed
from indian_engine.setups.nifty_scalper_1m import NiftyScalper1M
from indian_engine.setups.orb_strategy import NiftyORBStrategy
from indian_engine.setups.nifty_trend_expansion_5m import NiftyTrendExpansion5M
from indian_engine.auto_exit_sentinel import IndianAutoExitSentinel
from gold_engine.gold_feed import GoldMarketFeed
from gold_engine.setups.gold_scalper_1m import GoldScalper1M
from gold_engine.setups.gold_momentum import GoldMomentumStrategy
from gold_engine.setups.gold_trend_expansion_5m import GoldTrendExpansion5M

IST = timezone(timedelta(hours=5, minutes=30))


def is_gold_market_open(dt_ist: datetime) -> Tuple[bool, str]:
    """Spot Gold (XAU/USD) trades 24/5: closed Sat ~03:30 AM IST through Mon ~03:30 AM IST."""
    wd = dt_ist.weekday()  # Mon=0 .. Fri=4, Sat=5, Sun=6
    hm = dt_ist.hour * 60 + dt_ist.minute
    if (wd == 5 and hm >= 210) or wd == 6 or (wd == 0 and hm < 210):
        return False, "XAU/USD Spot Closed (Sat/Sun) — Reopens Mon 03:30 AM IST"
    return True, "24/5 Market Open"


class MultiAssetManager:
    def __init__(self):
        # 1. Bitcoin Engine
        self.btc_engine = LiveTradingEngine(symbol="BTCUSDT")

        # 2. Indian Equities Engine
        self.nse_feed = NSEMarketFeed(symbol="NIFTY 50", base_price=24150.0, poll_interval=1.0)
        self.nifty_scalp_1m = NiftyScalper1M(symbol="NIFTY 50", min_rr=1.85)
        self.nifty_orb = NiftyORBStrategy(symbol="NIFTY 50", min_rr=1.85)
        self.nifty_expansion_5m = NiftyTrendExpansion5M(symbol="NIFTY 50", min_rr=1.85)
        self.nse_auto_exit = IndianAutoExitSentinel(auto_exit_hour=15, auto_exit_minute=15)

        # 3. Gold Engine
        self.gold_feed = GoldMarketFeed(symbol="XAU/USD", base_price=4068.89, poll_interval=1.0)
        self.gold_scalp_1m = GoldScalper1M(min_rr=1.85)
        self.gold_momentum = GoldMomentumStrategy(min_rr=1.85)
        self.gold_expansion_5m = GoldTrendExpansion5M(min_rr=1.85, default_sl_usd=4.0)

        self.last_nse_scan_ts = 0
        self.last_gold_scan_ts = 0
        self.running = False
        self.auto_bot_enabled = True
        self.subscribers: List[Callable[[Dict[str, Any]], None]] = []
        self._lock = threading.Lock()
        self.nifty_allow_after_hours = False
        self.gold_allow_weekend_sim = False
        self.scan_diagnostics: Dict[str, Dict[str, Any]] = {
            'NIFTY': {
                '5M': {'status': 'INIT', 'detail': 'Awaiting NSE tick', 'raw_candidates': 0, 'scored_candidates': 0, 'top_score': 0.0, 'last_scan_ist': ''},
                '1M': {'status': 'INIT', 'detail': 'Awaiting NSE tick', 'raw_candidates': 0, 'scored_candidates': 0, 'top_score': 0.0, 'last_scan_ist': ''},
                'htf_bias': 'NEUTRAL',
            },
            'GOLD': {
                '5M': {'status': 'INIT', 'detail': 'Awaiting Gold tick', 'raw_candidates': 0, 'scored_candidates': 0, 'top_score': 0.0, 'last_scan_ist': ''},
                '1M': {'status': 'INIT', 'detail': 'Awaiting Gold tick', 'raw_candidates': 0, 'scored_candidates': 0, 'top_score': 0.0, 'last_scan_ist': ''},
                'htf_bias': 'NEUTRAL',
            },
        }

    def start(self):
        if self.running:
            return
        self.running = True

        print("=" * 80)
        print(" 🌐 BOOTING MULTI-ASSET INTRADAY TRADING PLATFORM")
        print("    1. Bitcoin Engine (BTC/USD Perpetual) -> Active")
        print("    2. Indian Equities Engine (NSE Nifty/BankNifty) -> Active (03:15 PM Auto-Exit)")
        print("    3. Gold Engine (XAU/USD & DXY Correlation) -> Active (Dynamic Lot Sizing)")
        print("=" * 80)

        # Start Bitcoin Engine
        self.btc_engine.start()

        # Start Indian NSE Feed & Callbacks
        self.nse_feed.on_tick = self._on_nse_tick
        self.nse_feed.start()

        # Start Gold Feed & Callbacks
        self.gold_feed.on_tick = self._on_gold_tick
        self.gold_feed.start()

    def stop(self):
        self.running = False
        self.btc_engine.stop()
        self.nse_feed.stop()
        self.gold_feed.stop()
        print("\n🛑 ALL MULTI-ASSET ENGINES STOPPED.")

    def subscribe(self, callback: Callable[[Dict[str, Any]], None]):
        with self._lock:
            self.subscribers.append(callback)
            self.btc_engine.subscribe(callback)

    def unsubscribe(self, callback: Callable[[Dict[str, Any]], None]):
        with self._lock:
            if callback in self.subscribers:
                self.subscribers.remove(callback)
            self.btc_engine.unsubscribe(callback)

    def _broadcast(self, event_type: str, data: Dict[str, Any]):
        payload = {'type': event_type, 'data': data, 'timestamp': int(time.time() * 1000)}
        with self._lock:
            for cb in self.subscribers:
                try:
                    cb(payload)
                except Exception:
                    pass

    def _on_nse_tick(self, tick: Dict[str, Any]):
        dt_ist = datetime.now(IST)
        now_ts = int(time.time())
        is_exit, exit_desc = self.nse_auto_exit.is_auto_exit_time(dt_ist)
        price = tick['price']
        dt_str = tick.get('dt_str') or dt_ist.strftime('%Y-%m-%d %H:%M:%S IST')

        # Enforce mandatory 03:15 PM IST auto-square-off on any open NIFTY trades (unless Simulation Mode is enabled)
        if is_exit and not self.nifty_allow_after_hours:
            for sig in get_active_signals(symbol="NIFTY"):
                entry = float(sig['entry_price'])
                pnl_pct = ((price - entry) / entry * 100.0) if sig['direction'] == "BUY" else ((entry - price) / entry * 100.0)
                outcome = 'WIN_FULL' if pnl_pct > 0 else 'SL_HIT'
                update_signal_status(sig['id'], f"CLOSED_{outcome}")
                save_trade({
                    'signal_id': sig['id'],
                    'symbol': sig['symbol'],
                    'direction': sig['direction'],
                    'entry_time': sig['dt_str'],
                    'entry_price': entry,
                    'exit_time': dt_str,
                    'exit_price': price,
                    'pnl_pct': round(pnl_pct, 2),
                    'outcome': outcome,
                    'reason': '03:15 PM IST Mandatory Intraday Auto-Square-Off',
                    'timeframe': sig.get('timeframe', '1M'),
                })
        else:
            monitor_active_positions(
                asset_key="NIFTY",
                price=price,
                dt_str=dt_str,
                curr_sym="₹",
                fee_pct=0.02,
                broadcast_fn=self._broadcast,
            )

        # Autonomous NIFTY signal scanning every 5 seconds across 5M (Primary) + 1M (Scalp)
        # 15M candles provide silent HTF Trend Bias context
        if (now_ts - self.last_nse_scan_ts >= 5):
            self.last_nse_scan_ts = now_ts
            if not self.auto_bot_enabled:
                for tf_k in ("5M", "1M"):
                    self.scan_diagnostics['NIFTY'][tf_k] = {
                        'status': 'PAUSED',
                        'detail': 'Auto-Bot disabled by user',
                        'raw_candidates': 0, 'scored_candidates': 0, 'top_score': 0.0, 'last_scan_ist': dt_str,
                    }
            elif is_exit and not self.nifty_allow_after_hours:
                for tf_k in ("5M", "1M"):
                    self.scan_diagnostics['NIFTY'][tf_k] = {
                        'status': 'NSE_CLOSED',
                        'detail': 'Outside 09:15–15:15 IST (Toggle After-Hours Sim to test)',
                        'raw_candidates': 0, 'scored_candidates': 0, 'top_score': 0.0, 'last_scan_ist': dt_str,
                    }
            else:
                htf_15m = self.nse_feed.get_candles("15m")
                if len(htf_15m) >= 20:
                    from btc_engine.indicators import calculate_ema
                    c15 = [c.close for c in htf_15m]
                    e20, e50 = calculate_ema(c15, 20)[-1], calculate_ema(c15, 50)[-1]
                    self.scan_diagnostics['NIFTY']['htf_bias'] = 'BULL' if (c15[-1] > e20 and e20 >= e50) else ('BEAR' if (c15[-1] < e20 and e20 <= e50) else 'NEUTRAL')

                bars_5m = self.nse_feed.get_candles("5m")
                raw_5m = self.nifty_expansion_5m.evaluate_5m(
                    bars_5m, self.nse_feed.cpr, self.nse_feed.options_snap, allow_after_hours=self.nifty_allow_after_hours
                )
                raw_5m.extend(self.nifty_orb.evaluate(
                    bars_5m, self.nse_feed.cpr, self.nse_feed.options_snap, timeframe="5M", allow_after_hours=self.nifty_allow_after_hours
                ))
                cands_5m = score_and_filter_signals(bars_5m, raw_5m, min_confidence=60.0, htf_candles_15m=htf_15m)
                diag_n5 = {
                    'raw_candidates': len(raw_5m), 'scored_candidates': len(cands_5m),
                    'top_score': max((float(getattr(s, 'confidence_score', 0.0)) for s in raw_5m), default=0.0),
                    'last_scan_ist': dt_str,
                    'detail': 'Confidence < 60%' if (raw_5m and not cands_5m) else 'Awaiting 5M CPR/VWAP setup',
                }
                activate_best_signal_for_timeframe(
                    "NIFTY", "NIFTY 50", "5M", cands_5m, price, dt_str, curr_sym="₹",
                    broadcast_fn=self._broadcast, diag_out=diag_n5
                )
                self.scan_diagnostics['NIFTY']['5M'] = diag_n5

                bars_1m = self.nse_feed.get_candles("1m")
                raw_1m = self.nifty_scalp_1m.evaluate_1m(
                    bars_1m, self.nse_feed.cpr, self.nse_feed.options_snap, allow_after_hours=self.nifty_allow_after_hours
                )
                cands_1m = score_and_filter_signals(bars_1m, raw_1m, min_confidence=60.0, htf_candles_15m=htf_15m)
                diag_n1 = {
                    'raw_candidates': len(raw_1m), 'scored_candidates': len(cands_1m),
                    'top_score': max((float(getattr(s, 'confidence_score', 0.0)) for s in raw_1m), default=0.0),
                    'last_scan_ist': dt_str,
                    'detail': 'Confidence < 60%' if (raw_1m and not cands_1m) else 'Awaiting 1M VWAP scalp',
                }
                activate_best_signal_for_timeframe(
                    "NIFTY", "NIFTY 50", "1M", cands_1m, price, dt_str, curr_sym="₹",
                    broadcast_fn=self._broadcast, diag_out=diag_n1
                )
                self.scan_diagnostics['NIFTY']['1M'] = diag_n1

        tick['auto_exit_status'] = exit_desc
        tick['is_auto_exit'] = is_exit
        self._broadcast('nse_tick', tick)

    def _on_gold_tick(self, tick: Dict[str, Any]):
        dt_ist = datetime.now(IST)
        now_ts = int(time.time())
        price = tick['price']
        dt_str = tick.get('dt_str') or dt_ist.strftime('%Y-%m-%d %H:%M:%S IST')
        gold_open, gold_market_msg = is_gold_market_open(dt_ist)

        # 0. Weekend Gate (24/5): Spot Gold XAU/USD is closed Sat/Sun
        if not gold_open and not self.gold_allow_weekend_sim:
            for sig in get_active_signals(symbol="GOLD", source="BOT_AUTO"):
                entry = float(sig['entry_price'])
                if entry > 0:
                    raw_pnl = ((price - entry) / entry * 100.0) if sig['direction'] == "BUY" else ((entry - price) / entry * 100.0)
                    pnl_pct = round(raw_pnl - 0.02, 2)
                else:
                    pnl_pct = 0.0
                outcome = 'WIN_FULL' if pnl_pct > 0.02 else ('BREAKEVEN_EXIT' if pnl_pct >= -0.02 else 'SL_HIT')
                update_signal_status(sig['id'], f"CLOSED_{outcome}")
                _record_trade_exit(
                    sig, price, dt_str, pnl_pct, outcome, 'WEEKEND_CLOSE',
                    '🕒 Weekend Market Close (Sat/Sun): XAU/USD Closed — Auto-Squared Off'
                )
                self._broadcast('trade_closed', {
                    'id': sig['id'], 'symbol': sig['symbol'], 'timeframe': sig.get('timeframe', '5M'),
                    'outcome': outcome, 'pnl': pnl_pct, 'source': 'BOT_AUTO'
                })

            monitor_active_positions(
                asset_key="GOLD",
                price=price,
                dt_str=dt_str,
                curr_sym="$",
                fee_pct=0.02,
                broadcast_fn=self._broadcast,
            )

            if now_ts - self.last_gold_scan_ts >= 5:
                self.last_gold_scan_ts = now_ts
                for tf_k in ("5M", "1M"):
                    self.scan_diagnostics['GOLD'][tf_k] = {
                        'status': 'WEEKEND_CLOSED',
                        'detail': gold_market_msg,
                        'raw_candidates': 0, 'scored_candidates': 0, 'top_score': 0.0, 'last_scan_ist': dt_str,
                    }

            tick['market_open'] = False
            tick['market_status'] = gold_market_msg
            self._broadcast('gold_tick', tick)
            return

        # 1. Monitor active Gold positions (TP1 50% scale-out, 1R BE, SL, TP2)
        monitor_active_positions(
            asset_key="GOLD",
            price=price,
            dt_str=dt_str,
            curr_sym="$",
            fee_pct=0.02,
            broadcast_fn=self._broadcast,
        )

        # 2. Autonomous Dual-Regime Gold scanning every 5 seconds across 5M (Primary) + 1M (Scalp)
        # 15M candles provide silent HTF Trend Bias context
        is_blackout, _ = self.btc_engine.news_sentinel.is_news_blackout(dt_ist)
        if not self.auto_bot_enabled and (now_ts - self.last_gold_scan_ts >= 5):
            self.last_gold_scan_ts = now_ts
            for tf_k in ("5M", "1M"):
                self.scan_diagnostics['GOLD'][tf_k] = {
                    'status': 'PAUSED',
                    'detail': 'Auto-Bot disabled by user',
                    'raw_candidates': 0, 'scored_candidates': 0, 'top_score': 0.0, 'last_scan_ist': dt_str,
                }
        elif self.auto_bot_enabled and not is_blackout and (now_ts - self.last_gold_scan_ts >= 5):
            self.last_gold_scan_ts = now_ts
            dxy = self.gold_feed.dxy_status
            htf_15m = self.gold_feed.get_candles("15m")
            if len(htf_15m) >= 20:
                from btc_engine.indicators import calculate_ema
                c15 = [c.close for c in htf_15m]
                e20, e50 = calculate_ema(c15, 20)[-1], calculate_ema(c15, 50)[-1]
                self.scan_diagnostics['GOLD']['htf_bias'] = 'BULL' if (c15[-1] > e20 and e20 >= e50) else ('BEAR' if (c15[-1] < e20 and e20 <= e50) else 'NEUTRAL')

            for tf_upper, tf_lower, eval_fn in [
                ("5M", "5m", self.gold_expansion_5m.evaluate_5m),
                ("1M", "1m", self.gold_scalp_1m.evaluate_1m),
            ]:
                bars = self.gold_feed.get_candles(tf_lower)
                raw = eval_fn(bars, dxy_status=dxy)
                cands = score_and_filter_signals(
                    bars, raw, min_confidence=60.0, htf_candles_15m=htf_15m
                )
                diag_g = {
                    'raw_candidates': len(raw), 'scored_candidates': len(cands),
                    'top_score': max((float(getattr(s, 'confidence_score', 0.0)) for s in raw), default=0.0),
                    'last_scan_ist': dt_str,
                    'detail': 'Confidence < 60%' if (raw and not cands) else f'Awaiting {tf_upper} Gold setup',
                }
                activate_best_signal_for_timeframe(
                    "GOLD", "XAU/USD (Gold)", tf_upper, cands, price, dt_str, curr_sym="$",
                    broadcast_fn=self._broadcast, diag_out=diag_g
                )
                self.scan_diagnostics['GOLD'][tf_upper] = diag_g

        tick['market_open'] = gold_open or self.gold_allow_weekend_sim
        tick['market_status'] = gold_market_msg
        self._broadcast('gold_tick', tick)

    def toggle_nifty_after_hours(self) -> bool:
        self.nifty_allow_after_hours = not self.nifty_allow_after_hours
        self.nse_feed.session_mode = "SIMULATION" if self.nifty_allow_after_hours else "AUTO"
        self.last_nse_scan_ts = 0
        return self.nifty_allow_after_hours

    def set_auto_bot_enabled(self, enabled: Optional[bool] = None) -> bool:
        new_state = (not self.auto_bot_enabled) if enabled is None else bool(enabled)
        self.auto_bot_enabled = new_state
        self.btc_engine.auto_bot_enabled = new_state
        dt_str = datetime.now(IST).strftime('%Y-%m-%d %H:%M:%S IST')
        if new_state:
            self.btc_engine.last_candle_eval_ts = 0
            self.last_nse_scan_ts = 0
            self.last_gold_scan_ts = 0
        else:
            for tf_k in ("5M", "1M"):
                self.btc_engine.scan_diagnostics[tf_k] = {
                    'status': 'PAUSED', 'detail': 'Auto-Bot disabled by user',
                    'raw_candidates': 0, 'scored_candidates': 0, 'top_score': 0.0, 'last_scan_ist': dt_str,
                }
                self.scan_diagnostics['NIFTY'][tf_k] = dict(self.btc_engine.scan_diagnostics[tf_k])
                self.scan_diagnostics['GOLD'][tf_k] = dict(self.btc_engine.scan_diagnostics[tf_k])
        self._broadcast('auto_bot_status', {'enabled': new_state, 'dt_str': dt_str})
        return new_state

    def get_live_price_for_asset(self, asset: str) -> float:
        ak = (asset or "BTC").upper()
        if "GOLD" in ak or "XAU" in ak:
            return float(self.gold_feed.current_price)
        if "NIFTY" in ak:
            return float(self.nse_feed.current_price)
        return float(self.btc_engine.feed.current_price) if self.btc_engine.feed else 48500.0

    def execute_manual_order(
        self,
        asset: str,
        direction: str,
        timeframe: str = "5M",
        lot_size: Optional[float] = None,
        stop_loss: Optional[float] = None,
        take_profit_2: Optional[float] = None,
        note: str = "",
        entry_price: Optional[float] = None,
    ) -> Dict[str, Any]:
        ak = (asset or "BTC").upper()
        if "GOLD" in ak or "XAU" in ak:
            asset_key, sym_label = "GOLD", "XAU/USD (Gold)"
        elif "NIFTY" in ak:
            asset_key, sym_label = "NIFTY", "NIFTY 50"
        else:
            asset_key, sym_label = "BTC", "BTCUSDT"
        px = float(entry_price) if (entry_price and float(entry_price) > 0) else self.get_live_price_for_asset(asset_key)
        return open_manual_trade(
            asset_key=asset_key,
            symbol_label=sym_label,
            direction=direction,
            entry_price=px,
            timeframe=timeframe,
            lot_size=lot_size,
            stop_loss=stop_loss,
            take_profit_2=take_profit_2,
            note=note,
            broadcast_fn=self._broadcast,
        )

    def close_active_order(self, signal_id: int, asset: str = "BTC") -> Optional[Dict[str, Any]]:
        from backend.database.db import get_signal_by_id
        sig = get_signal_by_id(signal_id)
        if not sig:
            return None
        px = self.get_live_price_for_asset(sig.get('symbol') or asset)
        fee = 0.02 if ("XAU" in sig['symbol'] or "GOLD" in sig['symbol'] or "NIFTY" in sig['symbol']) else 0.03
        return close_trade_manually(signal_id, px, fee_pct=fee, broadcast_fn=self._broadcast)

    def force_scan_all(self):
        self.btc_engine.last_candle_eval_ts = 0
        self.last_nse_scan_ts = 0
        self.last_gold_scan_ts = 0
        dt_str = datetime.now(IST).strftime('%Y-%m-%d %H:%M:%S IST')
        if self.btc_engine.feed:
            self.btc_engine._scan_for_signals(self.btc_engine.feed.current_price, dt_str)
        self._on_nse_tick({'price': self.nse_feed.current_price, 'dt_str': dt_str})
        self._on_gold_tick({'price': self.gold_feed.current_price, 'dt_str': dt_str})

    def get_multi_status(self) -> Dict[str, Any]:
        dt_ist = datetime.now(IST)
        is_exit, exit_desc = self.nse_auto_exit.is_auto_exit_time(dt_ist)
        gold_open, gold_market_msg = is_gold_market_open(dt_ist)

        btc_live = bool(getattr(self.btc_engine.feed, 'is_live_network', False)) if self.btc_engine.feed else False
        nse_live = bool(getattr(self.nse_feed, 'is_live_network', False))
        gold_live = bool(getattr(self.gold_feed, 'is_live_network', False))
        nse_sess_mode = getattr(self.nse_feed, 'session_mode', 'AUTO')
        gold_is_open = gold_open or self.gold_allow_weekend_sim

        return {
            'timestamp': int(time.time() * 1000),
            'dt_str': dt_ist.strftime('%Y-%m-%d %H:%M:%S IST'),
            'execution_mode': 'PAPER_SIMULATED',
            'auto_bot_enabled': self.auto_bot_enabled,
            'btc': {
                'price': self.btc_engine.feed.current_price if self.btc_engine.feed else 0.0,
                'cvd': getattr(self.btc_engine.feed, 'cvd', getattr(self.btc_engine.feed, 'cum_cvd', 0.0)) if self.btc_engine.feed else 0.0,
                'funding': getattr(self.btc_engine.feed, 'funding_rate', getattr(self.btc_engine.feed, 'current_funding_rate', 0.0001)) if self.btc_engine.feed else 0.0001,
                'status': 'RUNNING',
                'is_live_network': btc_live,
                'quote_source': 'Binance / Multi-Exchange Spot' if btc_live else 'Local Sandbox Sim',
                'fee_pct': 0.03,
                'active_signals': get_active_signals(symbol="BTC"),
                'diagnostics': self.btc_engine.scan_diagnostics,
            },
            'nifty': {
                'price': self.nse_feed.current_price,
                'cpr_pivot': self.nse_feed.cpr.pivot,
                'cpr_tc': self.nse_feed.cpr.tc,
                'cpr_bc': self.nse_feed.cpr.bc,
                'cpr_regime': self.nse_feed.cpr.regime,
                'pcr': self.nse_feed.options_snap.pcr,
                'pcr_sentiment': self.nse_feed.options_snap.sentiment,
                'call_wall': self.nse_feed.options_snap.call_wall_strike,
                'put_wall': self.nse_feed.options_snap.put_wall_strike,
                'auto_exit_desc': exit_desc,
                'is_auto_exit': is_exit,
                'allow_after_hours': self.nifty_allow_after_hours,
                'session_mode': nse_sess_mode,
                'is_live_network': nse_live,
                'quote_source': (
                    'Yahoo ^NSEI + After-Hours Sim' if self.nifty_allow_after_hours
                    else ('Yahoo ^NSEI (Market Closed — Frozen)' if is_exit else 'Yahoo ^NSEI + Sim Ticks')
                ),
                'fee_pct': 0.02,
                'session_hours': "09:15 AM - 03:15 PM IST",
                'active_signals': get_active_signals(symbol="NIFTY"),
                'diagnostics': self.scan_diagnostics['NIFTY'],
            },
            'gold': {
                'price': self.gold_feed.current_price,
                'dxy_price': self.gold_feed.dxy_status.dxy_price,
                'dxy_trend': self.gold_feed.dxy_status.trend,
                'dxy_tailwind': self.gold_feed.dxy_status.gold_tailwind,
                'asian_high': self.gold_feed.asian_high,
                'asian_low': self.gold_feed.asian_low,
                'lot_sizing': "0.01 Lots ($1.00 PnL per $1.00 move)",
                'session_hours': "24/5 Dual-Regime (Peak: 01:30 - 10:00 PM IST)",
                'is_market_open': gold_is_open,
                'market_status': gold_market_msg,
                'allow_weekend_sim': self.gold_allow_weekend_sim,
                'is_live_network': gold_live,
                'quote_source': (
                    'Binance PAXG/USDT Proxy (XAU/USD Spot Closed)' if (not gold_is_open and gold_live)
                    else ('Binance PAXG/USDT Proxy' if gold_live else 'Local Sandbox Sim')
                ),
                'fee_pct': 0.02,
                'active_signals': get_active_signals(symbol="GOLD"),
                'diagnostics': self.scan_diagnostics['GOLD'],
            }
        }
