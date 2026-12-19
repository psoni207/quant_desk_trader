"""London/New York Overlap Gold (XAU/USD) Momentum Strategy.

Trading Parameters:
- Target Session: 01:30 PM to 09:30 PM IST (London 08:00 UTC to NY 16:00 UTC)
- Invalidation Stop: $2.00 to $2.50 per ounce ($20 to $25 points on Gold)
- Profit Target: $5.00 to $8.00 per ounce (R:R >= 2.5:1)
- 1R Breakeven Trigger: At +$2.50 gain, drag Stop Loss to Breakeven
- DXY Filter: Blocks longs if DXY is breaking out; blocks shorts if DXY is plunging
- Institutional Sizing: Dynamic Lots (1 Lot = 100 oz)
"""

from typing import List, Optional, Dict, Any
from datetime import datetime, timezone, timedelta
from btc_engine.indicators import Candle, calculate_ema, calculate_atr
from btc_engine.setups.asian_sweep import TradeSignal
from gold_engine.dxy_feed import DXYStatus

IST = timezone(timedelta(hours=5, minutes=30))


class GoldMomentumStrategy:
    def __init__(self, min_rr: float = 2.5):
        self.min_rr = min_rr

    def evaluate(
        self,
        candles_15m: List[Candle],
        dxy_status: Optional[DXYStatus] = None
    ) -> List[TradeSignal]:
        signals: List[TradeSignal] = []
        if len(candles_15m) < 20:
            return signals

        latest = candles_15m[-1]
        prev = candles_15m[-2]
        dt_ist = latest.dt.astimezone(IST)

        hour = dt_ist.hour
        minute = dt_ist.minute
        is_peak_session = (hour > 13 or (hour == 13 and minute >= 30)) and hour < 22

        closes = [c.close for c in candles_15m]
        ema_20 = calculate_ema(closes, 20)
        atr_series = calculate_atr(candles_15m, 14)
        atr = max(atr_series[-1], 1.50)

        # Calculate Asian/Rolling Session Range
        asian_candles = []
        for c in candles_15m:
            c_ist = c.dt.astimezone(IST)
            if 5 <= c_ist.hour < 13 or (c_ist.hour == 13 and c_ist.minute < 30):
                asian_candles.append(c)

        if len(asian_candles) < 4:
            asian_candles = candles_15m[-12:-1]

        asian_high = max(c.high for c in asian_candles)
        asian_low = min(c.low for c in asian_candles)
        asian_mid = round((asian_high + asian_low) / 2.0, 2)

        price = latest.close
        dxy_tailwind = dxy_status.gold_tailwind if dxy_status else "BALANCED"
        sl_dist_atr = round(min(max(1.5 * atr, 1.80), 3.80), 2)

        if is_peak_session:
            # Regime A (London/NY Peak): Asian Range Momentum Breakout/Breakdown
            if price > asian_high and price > ema_20[-1] and "SHORT_FAVORED" not in dxy_tailwind:
                sl = round(max(asian_high - sl_dist_atr, price - sl_dist_atr), 2)
                sl_dist = price - sl
                if 1.50 <= sl_dist <= 4.50:
                    tp1 = round(price + (1.5 * sl_dist), 2)
                    tp2 = round(price + (self.min_rr * sl_dist), 2)
                    signals.append(TradeSignal(
                        timestamp=latest.timestamp,
                        dt_str=dt_ist.strftime('%Y-%m-%d %H:%M:%S IST'),
                        symbol="XAU/USD (Gold)",
                        direction="BUY",
                        entry_price=round(price, 2),
                        stop_loss=sl,
                        take_profit_1=tp1,
                        take_profit_2=tp2,
                        risk_reward=round((tp2 - price) / sl_dist, 2),
                        reason=f"🥇 XAU/USD 15M LONDON/NY BREAKOUT: Cleared ASH (${asian_high:,.2f}) | EMA20 (${ema_20[-1]:.2f}) | DXY: {dxy_tailwind}",
                        timeframe="15M"
                    ))
            elif price < asian_low and price < ema_20[-1] and "LONG_FAVORED" not in dxy_tailwind:
                sl = round(min(asian_low + sl_dist_atr, price + sl_dist_atr), 2)
                sl_dist = sl - price
                if 1.50 <= sl_dist <= 4.50:
                    tp1 = round(price - (1.5 * sl_dist), 2)
                    tp2 = round(price - (self.min_rr * sl_dist), 2)
                    signals.append(TradeSignal(
                        timestamp=latest.timestamp,
                        dt_str=dt_ist.strftime('%Y-%m-%d %H:%M:%S IST'),
                        symbol="XAU/USD (Gold)",
                        direction="SELL",
                        entry_price=round(price, 2),
                        stop_loss=sl,
                        take_profit_1=tp1,
                        take_profit_2=tp2,
                        risk_reward=round((price - tp2) / sl_dist, 2),
                        reason=f"🥇 XAU/USD 15M LONDON/NY BREAKDOWN: Lost ASL (${asian_low:,.2f}) | EMA20 (${ema_20[-1]:.2f}) | DXY: {dxy_tailwind}",
                        timeframe="15M"
                    ))
        else:
            # Regime B (Asian & Off-Peak 22:00 - 13:30 IST): Mean Reversion Fade off Range Boundaries
            if (latest.low <= asian_low or prev.low <= asian_low) and latest.close > asian_low and latest.close > latest.open and "SHORT_FAVORED" not in dxy_tailwind:
                sl = round(min(latest.low, prev.low) - 0.50, 2)
                sl = max(sl, round(price - sl_dist_atr, 2))
                sl_dist = price - sl
                if sl_dist >= 1.50:
                    tp1 = round(min(max(asian_mid, price + (1.2 * sl_dist)), price + (2.0 * sl_dist)), 2)
                    tp2 = round(min(max(asian_high - 0.50, price + (2.2 * sl_dist)), price + (3.2 * sl_dist)), 2)
                    rr = round((tp2 - price) / sl_dist, 2)
                    if rr >= 2.0:
                        signals.append(TradeSignal(
                            timestamp=latest.timestamp,
                            dt_str=dt_ist.strftime('%Y-%m-%d %H:%M:%S IST'),
                            symbol="XAU/USD (Gold)",
                            direction="BUY",
                            entry_price=round(price, 2),
                            stop_loss=sl,
                            take_profit_1=tp1,
                            take_profit_2=tp2,
                            risk_reward=rr,
                            reason=f"🥇 XAU/USD 15M ASIAN MEAN REVERSION: Swept ASL (${asian_low:,.2f}) & Reclaimed | Target Midpoint/ASH",
                            timeframe="15M"
                        ))
            elif (latest.high >= asian_high or prev.high >= asian_high) and latest.close < asian_high and latest.close < latest.open and "LONG_FAVORED" not in dxy_tailwind:
                sl = round(max(latest.high, prev.high) + 0.50, 2)
                sl = min(sl, round(price + sl_dist_atr, 2))
                sl_dist = sl - price
                if sl_dist >= 1.50:
                    tp1 = round(max(min(asian_mid, price - (1.2 * sl_dist)), price - (2.0 * sl_dist)), 2)
                    tp2 = round(max(min(asian_low + 0.50, price - (2.2 * sl_dist)), price - (3.2 * sl_dist)), 2)
                    rr = round((price - tp2) / sl_dist, 2)
                    if rr >= 2.0:
                        signals.append(TradeSignal(
                            timestamp=latest.timestamp,
                            dt_str=dt_ist.strftime('%Y-%m-%d %H:%M:%S IST'),
                            symbol="XAU/USD (Gold)",
                            direction="SELL",
                            entry_price=round(price, 2),
                            stop_loss=sl,
                            take_profit_1=tp1,
                            take_profit_2=tp2,
                            risk_reward=rr,
                            reason=f"🥇 XAU/USD 15M ASIAN MEAN REVERSION: Rejected ASH (${asian_high:,.2f}) | Target Midpoint/ASL",
                            timeframe="15M"
                        ))

        return signals
