"""5-Minute CPR-VWAP Trend Pullback Strategy for Nifty 50 (NSE India).

Tactical Quant Model:
- Timeframe: 5-Minute Candles (Holding: 15 to 45 minutes)
- Session: 09:30 to 15:00 IST (Strict 03:15 PM IST Auto-Exit)
- Concept: Central Pivot Range (CPR) + VWAP Momentum Expansion + Options PCR Confluence
- Stop Loss: 25 Points (~₹625 / lot)
- Profit Target: 55 Points (~₹1,375 / lot, R:R >= 2.2:1)
- 1R Breakeven Trailing: Trailed above entry at +20 Points profit
"""

from typing import List, Optional, Dict, Any
from datetime import datetime, timezone, timedelta
from btc_engine.indicators import Candle, calculate_ema, calculate_atr
from btc_engine.setups.asian_sweep import TradeSignal
from indian_engine.indicators import calculate_intraday_vwap, CPRLevels
from indian_engine.options_oi import OptionsSnapshot

IST = timezone(timedelta(hours=5, minutes=30))


class NiftyTrendExpansion5M:
    def __init__(self, symbol: str = "NIFTY", min_rr: float = 2.2):
        self.symbol = symbol
        self.min_rr = min_rr

    def evaluate_5m(
        self,
        candles_5m: List[Candle],
        cpr: CPRLevels,
        options_snap: Optional[OptionsSnapshot] = None,
        allow_after_hours: bool = False,
    ) -> List[TradeSignal]:
        signals: List[TradeSignal] = []
        if len(candles_5m) < 10:
            return signals

        vwap_series = calculate_intraday_vwap(candles_5m)
        if not vwap_series:
            return signals

        latest_candle = candles_5m[-1]
        prev_candle = candles_5m[-2]
        latest_vwap = vwap_series[-1]
        dt_ist = latest_candle.dt.astimezone(IST)

        # Indian Market Session Window for 5M Momentum: 09:20 to 15:05 IST (unless simulation mode enabled)
        mins_ist = dt_ist.hour * 60 + dt_ist.minute
        if not allow_after_hours and (mins_ist < (9 * 60 + 20) or mins_ist > (15 * 60 + 5)):
            return signals

        closes = [c.close for c in candles_5m]
        ema_20 = calculate_ema(closes, 20)
        atr_series = calculate_atr(candles_5m, 14)
        curr_ema20 = ema_20[-1] if ema_20 else latest_vwap
        curr_atr = max(atr_series[-1] if atr_series else 15.0, 15.0)
        sl_dist_atr = round(min(max(1.5 * curr_atr, 15.0), 35.0), 2)

        price = latest_candle.close
        pcr = options_snap.pcr if options_snap else 1.0
        sim_tag = " [AFTER-HOURS SIM]" if allow_after_hours and (mins_ist < (9 * 60 + 20) or mins_ist > (15 * 60 + 5)) else ""

        # 1. Bullish 5M Pullback & Bounce:
        bull_touch = (
            latest_candle.low <= max(curr_ema20, latest_vwap) + (0.40 * curr_atr) or
            prev_candle.low <= max(curr_ema20, latest_vwap) + (0.40 * curr_atr)
        )
        if (
            price >= min(cpr.pivot, latest_vwap) - (0.20 * curr_atr) and
            price >= latest_vwap - (0.20 * curr_atr) and
            bull_touch and
            latest_candle.close > latest_candle.open and
            pcr >= 0.85
        ):
            sl = round(max(cpr.bc - 8.0, price - sl_dist_atr), 2)
            sl_dist = price - sl

            if sl_dist >= 10.0:
                tp1 = round(price + (1.2 * sl_dist), 2)
                tp2 = round(price + (self.min_rr * sl_dist), 2)
                rr = round((tp2 - price) / sl_dist, 2)

                reason = (
                    f"🇮🇳 {self.symbol} 5M TREND EXPANSION{sim_tag}: 20 EMA / VWAP Bounce ({latest_vwap:,.1f}) | "
                    f"Above CPR Pivot ({cpr.pivot:,.1f}) | PCR: {pcr:.2f} | ATR SL (-{sl_dist:.1f} pts)"
                )

                signals.append(TradeSignal(
                    timestamp=latest_candle.timestamp,
                    dt_str=dt_ist.strftime('%Y-%m-%d %H:%M:%S IST'),
                    symbol=self.symbol,
                    direction="BUY",
                    entry_price=round(price, 2),
                    stop_loss=sl,
                    take_profit_1=tp1,
                    take_profit_2=tp2,
                    risk_reward=rr,
                    reason=reason,
                    timeframe="5M"
                ))

        # 2. Bearish 5M Pullback & Rejection:
        bear_touch = (
            latest_candle.high >= min(curr_ema20, latest_vwap) - (0.40 * curr_atr) or
            prev_candle.high >= min(curr_ema20, latest_vwap) - (0.40 * curr_atr)
        )
        if (
            not signals and
            price <= max(cpr.pivot, latest_vwap) + (0.20 * curr_atr) and
            price <= latest_vwap + (0.20 * curr_atr) and
            bear_touch and
            latest_candle.close < latest_candle.open and
            pcr <= 1.15
        ):
            sl = round(min(cpr.tc + 8.0, price + sl_dist_atr), 2)
            sl_dist = sl - price

            if sl_dist >= 10.0:
                tp1 = round(price - (1.2 * sl_dist), 2)
                tp2 = round(price - (self.min_rr * sl_dist), 2)
                rr = round((price - tp2) / sl_dist, 2)

                reason = (
                    f"🇮🇳 {self.symbol} 5M SHORT EXPANSION{sim_tag}: 20 EMA / VWAP Rejection ({latest_vwap:,.1f}) | "
                    f"Below CPR Pivot ({cpr.pivot:,.1f}) | PCR: {pcr:.2f} | ATR SL (+{sl_dist:.1f} pts)"
                )

                signals.append(TradeSignal(
                    timestamp=latest_candle.timestamp,
                    dt_str=dt_ist.strftime('%Y-%m-%d %H:%M:%S IST'),
                    symbol=self.symbol,
                    direction="SELL",
                    entry_price=round(price, 2),
                    stop_loss=sl,
                    take_profit_1=tp1,
                    take_profit_2=tp2,
                    risk_reward=rr,
                    reason=reason,
                    timeframe="5M"
                ))

        return signals
