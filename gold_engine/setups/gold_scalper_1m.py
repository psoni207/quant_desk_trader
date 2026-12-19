"""1-Minute Pro High-Frequency Scalping Engine for Gold (XAU/USD).

24/5 Sweep -> Break -> Retest & Momentum Scalp Architecture:
- Edge A: 1M Fair Value Gap (FVG) Micro-Imbalance Fill
- Edge B: Supertrend(10, 2.2) + 9/21 EMA Value Reclaim
- Edge C: 6-Bar Micro Liquidity Sweep & RSI(7) Reversal Hook
Targets rapid 1.0R TP1 (50% partial + BE) and 1.85R TP2 runner with adaptive ATR stops.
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


class GoldScalper1M:
    """1-Minute Gold Scalp engine with ATR-adaptive risk sizing."""

    def __init__(self, min_rr: float = 1.85):
        self.min_rr = min_rr

    def evaluate_1m(
        self,
        candles_1m: List[Candle],
        dxy_status: Optional[DXYStatus] = None
    ) -> List[TradeSignal]:
        signals: List[TradeSignal] = []
        if len(candles_1m) < 22:
            return signals

        closes = [c.close for c in candles_1m]
        ema_9 = calculate_ema(closes, 9)
        ema_21 = calculate_ema(closes, 21)
        atr_1m = calculate_atr(candles_1m, period=14)
        rsi_7 = calculate_rsi(closes, period=7)
        st = calculate_supertrend(candles_1m, period=10, multiplier=2.2)
        dxy_tailwind = dxy_status.gold_tailwind if dxy_status else "BALANCED"

        # Scan both last closed bar (len-2) and current live forming bar (len-1)
        for i in (len(candles_1m) - 2, len(candles_1m) - 1):
            if i < 6:
                continue
            c_minus2, prev, latest = candles_1m[i - 2], candles_1m[i - 1], candles_1m[i]
            dt_ist = latest.dt.astimezone(IST)
            price = latest.close
            atr = max(atr_1m[i], price * 0.00022)
            sl_dist = round(min(max(1.25 * atr, 0.85), 2.80), 2)
            ema_pad = 0.35 * atr

            sweep = detect_liquidity_sweep(candles_1m[:i + 1], lookback=6)
            bull_fvg = latest.low > c_minus2.high and prev.close > prev.open and price > ema_9[i]
            bull_st = (
                (st[i]['direction'] == 1 or ema_9[i] >= ema_21[i] * 0.9997) and
                (latest.low <= ema_9[i] + ema_pad or prev.low <= ema_9[i - 1] + ema_pad) and
                latest.close > latest.open and
                latest.close >= ema_9[i] - (0.15 * atr)
            )
            bull_rsi = rsi_7[i - 1] <= 38.0 and rsi_7[i] > rsi_7[i - 1] + 1.5 and latest.close > latest.open

            if (bull_fvg or bull_st or sweep['bull_sweep'] or bull_rsi) and "SHORT_FAVORED" not in dxy_tailwind:
                entry = round((c_minus2.high + latest.low) / 2.0, 2) if bull_fvg else round(price, 2)
                sl = round(entry - sl_dist, 2)
                tp1 = round(entry + (1.0 * sl_dist), 2)
                tp2 = round(entry + (self.min_rr * sl_dist), 2)
                tag = "1M Micro FVG" if bull_fvg else ("1M Sweep Reclaim" if sweep['bull_sweep'] else ("1M RSI(7) Hook" if bull_rsi else "Supertrend + 9/21 EMA"))
                signals.append(TradeSignal(
                    timestamp=latest.timestamp,
                    dt_str=dt_ist.strftime('%Y-%m-%d %H:%M:%S IST'),
                    symbol="XAU/USD (Gold)",
                    direction="BUY",
                    entry_price=entry,
                    stop_loss=sl,
                    take_profit_1=tp1,
                    take_profit_2=tp2,
                    risk_reward=round((tp2 - entry) / sl_dist, 2),
                    reason=f"⚡ XAU/USD 1M PRO SCALP: {tag} | RSI(7) {rsi_7[i]:.1f} | ATR SL (-${sl_dist:.2f}) | DXY: {dxy_tailwind}",
                    timeframe="1M",
                ))

            bear_fvg = latest.high < c_minus2.low and prev.close < prev.open and price < ema_9[i]
            bear_st = (
                (st[i]['direction'] == -1 or ema_9[i] <= ema_21[i] * 1.0003) and
                (latest.high >= ema_9[i] - ema_pad or prev.high >= ema_9[i - 1] - ema_pad) and
                latest.close < latest.open and
                latest.close <= ema_9[i] + (0.15 * atr)
            )
            bear_rsi = rsi_7[i - 1] >= 62.0 and rsi_7[i] < rsi_7[i - 1] - 1.5 and latest.close < latest.open

            if (bear_fvg or bear_st or sweep['bear_sweep'] or bear_rsi) and "LONG_FAVORED" not in dxy_tailwind:
                entry = round((c_minus2.low + latest.high) / 2.0, 2) if bear_fvg else round(price, 2)
                sl = round(entry + sl_dist, 2)
                tp1 = round(entry - (1.0 * sl_dist), 2)
                tp2 = round(entry - (self.min_rr * sl_dist), 2)
                tag = "1M Micro FVG" if bear_fvg else ("1M Sweep Rejection" if sweep['bear_sweep'] else ("1M RSI(7) Roll-Over" if bear_rsi else "Supertrend + 9/21 EMA"))
                signals.append(TradeSignal(
                    timestamp=latest.timestamp,
                    dt_str=dt_ist.strftime('%Y-%m-%d %H:%M:%S IST'),
                    symbol="XAU/USD (Gold)",
                    direction="SELL",
                    entry_price=entry,
                    stop_loss=sl,
                    take_profit_1=tp1,
                    take_profit_2=tp2,
                    risk_reward=round((entry - tp2) / sl_dist, 2),
                    reason=f"⚡ XAU/USD 1M PRO SHORT: {tag} | RSI(7) {rsi_7[i]:.1f} | ATR SL (+${sl_dist:.2f}) | DXY: {dxy_tailwind}",
                    timeframe="1M",
                ))

        return signals
