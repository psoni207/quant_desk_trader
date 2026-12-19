"""5-Minute Pro Intraday Playbook for Bitcoin (BTC/USD).

Multi-Edge Day Trader Architecture (10+ Years Intraday Playbook):
- Edge 1: Supertrend(10, 2.5) + 9/21/50 EMA Pullback Reclaim to VWAP Value Zone
- Edge 2: Smart Money Liquidity Sweep (Stop Hunt Reclaim of 12-Bar Swing High/Low)
- Edge 3: RSI(14) Divergence & Momentum Hook Reversal
- Edge 4: 8-Bar Structure Breakout / Momentum Continuation
Evaluates both the most recent completed bar and forming bar for high responsiveness.
Risk: Asymmetric 1.8R - 2.0R targets with TP1 50% scale-out at 1.0R + BE trailing stop.
"""

from typing import List
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from btc_engine.indicators import (
    Candle, calculate_ema, calculate_atr, calculate_rsi,
    calculate_supertrend, detect_liquidity_sweep, detect_rsi_divergence,
)
from btc_engine.setups.asian_sweep import TradeSignal

IST = timezone(timedelta(hours=5, minutes=30))


@dataclass
class TrendExpansionOrderSpec:
    """Execution parameters tailored for 5M Intraday Trend Expansion."""
    order_type: str = "LIMIT_MAKER"
    time_in_force: str = "GTX"
    limit_price: float = 0.0
    breakeven_trigger_pct: float = 0.0020
    breakeven_offset_usd: float = 20.0
    maker_fee_pct: float = 0.00015
    cvd_delta: float = 0.0
    funding_rate: float = 0.0001


class TrendExpansion5M:
    def __init__(
        self,
        min_rr: float = 1.85,
        max_stop_pct: float = 0.0045,
        min_target_pct: float = 0.0045,
        breakeven_pct: float = 0.0020,
        max_bull_funding: float = 0.00045,
        min_bear_funding: float = -0.00025
    ):
        self.min_rr = min_rr
        self.max_stop_pct = max_stop_pct
        self.min_target_pct = min_target_pct
        self.breakeven_pct = breakeven_pct
        self.max_bull_funding = max_bull_funding
        self.min_bear_funding = min_bear_funding

    def evaluate_5m(
        self,
        candles_5m: List[Candle],
        cvd_delta: float = 0.0,
        funding_rate: float = 0.0001
    ) -> List[TradeSignal]:
        signals: List[TradeSignal] = []
        if len(candles_5m) < 25:
            return signals

        # Evaluate last closed bar first, then live forming bar
        for slice_end in (len(candles_5m) - 1, len(candles_5m)):
            bars = candles_5m[:slice_end]
            if len(bars) < 25:
                continue
            sig = self._eval_window(bars, cvd_delta, funding_rate)
            if sig is not None:
                signals.append(sig)
        return signals

    def _eval_window(self, bars: List[Candle], cvd_delta: float, funding_rate: float):
        closes = [c.close for c in bars]
        ema_9 = calculate_ema(closes, 9)
        ema_20 = calculate_ema(closes, 20)
        ema_50 = calculate_ema(closes, 50)
        atr_series = calculate_atr(bars, 14)
        rsi_series = calculate_rsi(closes, 14)
        st_series = calculate_supertrend(bars, period=10, multiplier=2.4)

        latest = bars[-1]
        prev = bars[-2]
        prev2 = bars[-3]
        dt_ist = latest.dt.astimezone(IST)
        price = latest.close
        atr = max(atr_series[-1], price * 0.0008)
        sl_dist = round(min(max(1.35 * atr, price * 0.0014), price * self.max_stop_pct), 2)

        # Rolling Intraday Session VWAP (current UTC date or last 36 bars)
        latest_day = latest.dt.date()
        session_bars = [c for c in bars[-48:] if c.dt.date() == latest_day]
        vwap_bars = session_bars if len(session_bars) >= 6 else bars[-36:]
        tot_v = sum(c.volume for c in vwap_bars)
        vwap = (sum(((c.high + c.low + c.close) / 3.0) * c.volume for c in vwap_bars) / tot_v) if tot_v > 0 else ema_20[-1]

        st_now = st_series[-1]
        rsi_now, rsi_prev = rsi_series[-1], rsi_series[-2]
        sweep = detect_liquidity_sweep(bars, lookback=12)
        div = detect_rsi_divergence(bars, rsi_series, lookback=10)

        zone_pad = 0.45 * atr
        bull_touch = any(b.low <= max(ema_9[idx], ema_20[idx], vwap) + zone_pad for idx, b in ((-1, latest), (-2, prev), (-3, prev2)))
        bear_touch = any(b.high >= min(ema_9[idx], ema_20[idx], vwap) - zone_pad for idx, b in ((-1, latest), (-2, prev), (-3, prev2)))

        recent_high_8 = max(c.high for c in bars[-9:-1])
        recent_low_8 = min(c.low for c in bars[-9:-1])
        body = abs(latest.close - latest.open)

        # --- LONG EDGES ---
        e_bull_st = (st_now['direction'] == 1 or ema_9[-1] >= ema_20[-1]) and bull_touch and (latest.close > latest.open or latest.close > prev.close) and price >= min(ema_20[-1], vwap) - (0.35 * atr)
        e_bull_sweep = sweep['bull_sweep']
        e_bull_rsi = (div['bull_div'] or (rsi_prev <= 42.0 and rsi_now > rsi_prev + 1.2 and latest.close > latest.open))
        e_bull_brk = price > recent_high_8 and body >= 0.25 * atr and (st_now['direction'] == 1 or ema_9[-1] > ema_20[-1])

        bull_tag = None
        if e_bull_sweep:
            bull_tag = "Smart Money Liquidity Sweep Reclaim"
        elif e_bull_rsi:
            bull_tag = "RSI Divergence / Momentum Hook"
        elif e_bull_brk:
            bull_tag = "8-Bar Structure Momentum Breakout"
        elif e_bull_st:
            bull_tag = "Supertrend + EMA/VWAP Pullback"

        if bull_tag and funding_rate <= self.max_bull_funding and cvd_delta > -115.0:
            sl = round(price - sl_dist, 2)
            tp1 = round(price + (1.0 * sl_dist), 2)
            tp2 = round(price + (self.min_rr * sl_dist), 2)
            return TradeSignal(
                timestamp=latest.timestamp,
                dt_str=dt_ist.strftime('%Y-%m-%d %H:%M:%S IST'),
                symbol="BTC/USD (Perpetual)",
                direction="BUY",
                entry_price=round(price, 2),
                stop_loss=sl,
                take_profit_1=tp1,
                take_profit_2=tp2,
                risk_reward=round((tp2 - price) / sl_dist, 2),
                reason=f"🎯 BTC 5M PRO LONG: {bull_tag} | EMA20 ${ema_20[-1]:,.1f} | VWAP ${vwap:,.1f} | RSI {rsi_now:.1f} | ATR SL (${sl_dist:.1f})",
                timeframe="5M",
            )

        # --- SHORT EDGES ---
        e_bear_st = (st_now['direction'] == -1 or ema_9[-1] <= ema_20[-1]) and bear_touch and (latest.close < latest.open or latest.close < prev.close) and price <= max(ema_20[-1], vwap) + (0.35 * atr)
        e_bear_sweep = sweep['bear_sweep']
        e_bear_rsi = (div['bear_div'] or (rsi_prev >= 58.0 and rsi_now < rsi_prev - 1.2 and latest.close < latest.open))
        e_bear_brk = price < recent_low_8 and body >= 0.25 * atr and (st_now['direction'] == -1 or ema_9[-1] < ema_20[-1])

        bear_tag = None
        if e_bear_sweep:
            bear_tag = "Smart Money Liquidity Sweep Rejection"
        elif e_bear_rsi:
            bear_tag = "RSI Divergence / Exhaustion Roll-Over"
        elif e_bear_brk:
            bear_tag = "8-Bar Structure Momentum Breakdown"
        elif e_bear_st:
            bear_tag = "Supertrend + EMA/VWAP Rejection"

        if bear_tag and funding_rate >= self.min_bear_funding and cvd_delta < 115.0:
            sl = round(price + sl_dist, 2)
            tp1 = round(price - (1.0 * sl_dist), 2)
            tp2 = round(price - (self.min_rr * sl_dist), 2)
            return TradeSignal(
                timestamp=latest.timestamp,
                dt_str=dt_ist.strftime('%Y-%m-%d %H:%M:%S IST'),
                symbol="BTC/USD (Perpetual)",
                direction="SELL",
                entry_price=round(price, 2),
                stop_loss=sl,
                take_profit_1=tp1,
                take_profit_2=tp2,
                risk_reward=round((price - tp2) / sl_dist, 2),
                reason=f"🎯 BTC 5M PRO SHORT: {bear_tag} | EMA20 ${ema_20[-1]:,.1f} | VWAP ${vwap:,.1f} | RSI {rsi_now:.1f} | ATR SL (${sl_dist:.1f})",
                timeframe="5M",
            )

        return None
