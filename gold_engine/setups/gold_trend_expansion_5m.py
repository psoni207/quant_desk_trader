"""5-Minute Pro Gold (XAU/USD) Sweep -> Break -> Retest & Momentum Engine.

Institutional XAU/USD Intraday Playbook:
- Edge 1: London/NY Session Judas Sweep & 10-Bar Liquidity Sweep Reclaim
- Edge 2: Supertrend(10, 2.4) + 20/50 EMA Value Pullback & Breakout
- Edge 3: RSI(14) Exhaustion Hook & Asian Session Range Mean-Reversion
Evaluates both latest completed 5M bar and forming bar with ATR-adaptive stops.
"""

from typing import List, Optional
from datetime import datetime, timezone, timedelta
from btc_engine.indicators import (
    Candle, calculate_ema, calculate_atr, calculate_rsi,
    calculate_supertrend, detect_liquidity_sweep,
)
from btc_engine.setups.asian_sweep import TradeSignal
from gold_engine.dxy_feed import DXYStatus

IST = timezone(timedelta(hours=5, minutes=30))


class GoldTrendExpansion5M:
    def __init__(self, min_rr: float = 1.85, default_sl_usd: float = 4.0):
        self.min_rr = min_rr
        self.default_sl_usd = default_sl_usd

    def evaluate_5m(
        self,
        candles_5m: List[Candle],
        dxy_status: Optional[DXYStatus] = None
    ) -> List[TradeSignal]:
        signals: List[TradeSignal] = []
        if len(candles_5m) < 25:
            return signals

        for slice_end in (len(candles_5m) - 1, len(candles_5m)):
            bars = candles_5m[:slice_end]
            if len(bars) < 25:
                continue
            sig = self._eval_window(bars, dxy_status)
            if sig is not None:
                signals.append(sig)
        return signals

    def _eval_window(self, bars: List[Candle], dxy_status: Optional[DXYStatus]):
        latest = bars[-1]
        prev = bars[-2]
        prev2 = bars[-3]
        dt_ist = latest.dt.astimezone(IST)
        is_peak_session = (dt_ist.hour > 13 or (dt_ist.hour == 13 and dt_ist.minute >= 30)) and dt_ist.hour < 22

        closes = [c.close for c in bars]
        ema_9 = calculate_ema(closes, 9)
        ema_20 = calculate_ema(closes, 20)
        ema_50 = calculate_ema(closes, 50)
        atr_series = calculate_atr(bars, 14)
        rsi_series = calculate_rsi(closes, 14)
        st_series = calculate_supertrend(bars, period=10, multiplier=2.4)

        price = latest.close
        curr_atr = max(atr_series[-1], price * 0.00035)
        sl_dist = round(min(max(1.4 * curr_atr, 1.10), 6.00), 2)
        dxy_tailwind = dxy_status.gold_tailwind if dxy_status else "BALANCED"

        sweep = detect_liquidity_sweep(bars, lookback=10)
        st_now = st_series[-1]
        rsi_now, rsi_prev = rsi_series[-1], rsi_series[-2]

        recent_high_8 = max(c.high for c in bars[-9:-1])
        recent_low_8 = min(c.low for c in bars[-9:-1])
        zone_pad = 0.40 * curr_atr

        bull_pullback = (
            (st_now['direction'] == 1 or ema_9[-1] >= ema_20[-1]) and
            any(b.low <= max(ema_9[idx], ema_20[idx]) + zone_pad for idx, b in ((-1, latest), (-2, prev), (-3, prev2))) and
            (latest.close > latest.open or latest.close > prev.close) and
            latest.close >= ema_20[-1] - (0.30 * curr_atr)
        )
        bull_breakout = price > recent_high_8 and latest.close > latest.open and (st_now['direction'] == 1 or ema_20[-1] >= ema_50[-1] * 0.999)
        bull_rsi_hook = rsi_prev <= 42.0 and rsi_now > rsi_prev + 1.2 and latest.close > latest.open

        bull_tag = None
        if sweep['bull_sweep']:
            bull_tag = "Judas / Swing Sweep Reclaim" if is_peak_session else "Asian Liquidity Sweep Reclaim"
        elif bull_rsi_hook:
            bull_tag = "RSI Oversold Hook Reversal"
        elif bull_breakout:
            bull_tag = "5M Structure Breakout"
        elif bull_pullback:
            bull_tag = "Supertrend + EMA Value Pullback"

        if bull_tag and "SHORT_FAVORED" not in dxy_tailwind:
            sl = round(price - sl_dist, 2)
            tp1 = round(price + (1.0 * sl_dist), 2)
            tp2 = round(price + (self.min_rr * sl_dist), 2)
            return TradeSignal(
                timestamp=latest.timestamp,
                dt_str=dt_ist.strftime('%Y-%m-%d %H:%M:%S IST'),
                symbol="XAU/USD (Gold)",
                direction="BUY",
                entry_price=round(price, 2),
                stop_loss=sl,
                take_profit_1=tp1,
                take_profit_2=tp2,
                risk_reward=round((tp2 - price) / sl_dist, 2),
                reason=f"🥇 XAU/USD 5M PRO LONG: {bull_tag} | EMA20 ${ema_20[-1]:.2f} | RSI {rsi_now:.1f} | ATR SL (-${sl_dist:.2f}) | DXY: {dxy_tailwind}",
                timeframe="5M",
            )

        bear_pullback = (
            (st_now['direction'] == -1 or ema_9[-1] <= ema_20[-1]) and
            any(b.high >= min(ema_9[idx], ema_20[idx]) - zone_pad for idx, b in ((-1, latest), (-2, prev), (-3, prev2))) and
            (latest.close < latest.open or latest.close < prev.close) and
            latest.close <= ema_20[-1] + (0.30 * curr_atr)
        )
        bear_breakout = price < recent_low_8 and latest.close < latest.open and (st_now['direction'] == -1 or ema_20[-1] <= ema_50[-1] * 1.001)
        bear_rsi_hook = rsi_prev >= 58.0 and rsi_now < rsi_prev - 1.2 and latest.close < latest.open

        bear_tag = None
        if sweep['bear_sweep']:
            bear_tag = "Judas / Swing High Sweep" if is_peak_session else "Asian Liquidity Sweep Rejection"
        elif bear_rsi_hook:
            bear_tag = "RSI Overbought Roll-Over"
        elif bear_breakout:
            bear_tag = "5M Structure Breakdown"
        elif bear_pullback:
            bear_tag = "Supertrend + EMA Value Rejection"

        if bear_tag and "LONG_FAVORED" not in dxy_tailwind:
            sl = round(price + sl_dist, 2)
            tp1 = round(price - (1.0 * sl_dist), 2)
            tp2 = round(price - (self.min_rr * sl_dist), 2)
            return TradeSignal(
                timestamp=latest.timestamp,
                dt_str=dt_ist.strftime('%Y-%m-%d %H:%M:%S IST'),
                symbol="XAU/USD (Gold)",
                direction="SELL",
                entry_price=round(price, 2),
                stop_loss=sl,
                take_profit_1=tp1,
                take_profit_2=tp2,
                risk_reward=round((price - tp2) / sl_dist, 2),
                reason=f"🥇 XAU/USD 5M PRO SHORT: {bear_tag} | EMA20 ${ema_20[-1]:.2f} | RSI {rsi_now:.1f} | ATR SL (+${sl_dist:.2f}) | DXY: {dxy_tailwind}",
                timeframe="5M",
            )

        return None
