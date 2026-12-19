"""1-Minute VWAP + 9/21 EMA Momentum Scalp Strategy for Nifty 50 (NSE India).

Tactical Options Scalping Model:
- Timeframe: 1-Minute Candles (Holding: 2 to 12 minutes)
- Session: 09:15 to 15:05 IST (Mandatory Auto-Exit at 03:15 PM IST)
- Concept: Intraday VWAP Reclaim + 9/21 EMA Ribbon Pullback + Options PCR Alignment
- Stop Loss: Dynamic 1.2x ATR clamped to [10 pts, 25 pts]
- Target (TP): >= 2.2x risk (22 to 55 Index Points)
"""

from typing import List, Optional
from datetime import datetime, timezone, timedelta
from btc_engine.indicators import Candle, calculate_ema, calculate_atr
from btc_engine.setups.asian_sweep import TradeSignal
from indian_engine.indicators import calculate_intraday_vwap, CPRLevels
from indian_engine.options_oi import OptionsSnapshot

IST = timezone(timedelta(hours=5, minutes=30))


class NiftyScalper1M:
    """1-Minute Nifty 50 Scalp setup for rapid CE/PE options trades."""

    def __init__(self, symbol: str = "NIFTY 50", min_rr: float = 2.2):
        self.symbol = symbol
        self.min_rr = min_rr

    def evaluate_1m(
        self,
        candles_1m: List[Candle],
        cpr: CPRLevels,
        options_snap: Optional[OptionsSnapshot] = None,
        allow_after_hours: bool = False,
    ) -> List[TradeSignal]:
        signals: List[TradeSignal] = []
        if len(candles_1m) < 22:
            return signals

        latest = candles_1m[-1]
        prev = candles_1m[-2]
        dt_ist = latest.dt.astimezone(IST)

        # NSE Intraday Session: 09:15 to 15:05 IST (unless simulation mode enabled)
        mins_ist = dt_ist.hour * 60 + dt_ist.minute
        if not allow_after_hours and (mins_ist < (9 * 60 + 15) or mins_ist > (15 * 60 + 5)):
            return signals

        vwap_series = calculate_intraday_vwap(candles_1m)
        closes = [c.close for c in candles_1m]
        ema_9 = calculate_ema(closes, 9)
        ema_21 = calculate_ema(closes, 21)
        atr_1m = calculate_atr(candles_1m, period=14)

        latest_vwap = vwap_series[-1]
        atr = max(atr_1m[-1], 10.0)
        sl_dist = round(min(max(1.2 * atr, 10.0), 25.0), 2)
        price = latest.close
        pcr = options_snap.pcr if options_snap else 1.0
        sim_tag = " [AFTER-HOURS SIM]" if allow_after_hours and (mins_ist < (9 * 60 + 15) or mins_ist > (15 * 60 + 5)) else ""

        # Bullish 1M VWAP / EMA9 Pullback Scalp (Call Buying Bias)
        if (
            price >= latest_vwap - (0.25 * atr) and
            ema_9[-1] >= ema_21[-1] * 0.9998 and
            (latest.low <= max(ema_9[-1], latest_vwap) + (0.35 * atr) or prev.low <= max(ema_9[-2], latest_vwap) + (0.35 * atr)) and
            latest.close > latest.open and
            pcr >= 0.85
        ):
            sl = round(price - sl_dist, 2)
            tp1 = round(price + (1.2 * sl_dist), 2)
            tp2 = round(price + (self.min_rr * sl_dist), 2)
            signals.append(TradeSignal(
                timestamp=latest.timestamp,
                dt_str=dt_ist.strftime('%Y-%m-%d %H:%M:%S IST'),
                symbol=self.symbol,
                direction="BUY",
                entry_price=round(price, 2),
                stop_loss=sl,
                take_profit_1=tp1,
                take_profit_2=tp2,
                risk_reward=round((tp2 - price) / sl_dist, 2),
                reason=f"🇮🇳 {self.symbol} 1M SCALP{sim_tag}: VWAP ({latest_vwap:,.1f}) & 9/21 EMA Reclaim | PCR: {pcr:.2f} | ATR SL (-{sl_dist:.1f} pts)",
                timeframe="1M"
            ))

        # Bearish 1M VWAP / EMA9 Rejection Scalp (Put Buying Bias)
        elif (
            price <= latest_vwap + (0.25 * atr) and
            ema_9[-1] <= ema_21[-1] * 1.0002 and
            (latest.high >= min(ema_9[-1], latest_vwap) - (0.35 * atr) or prev.high >= min(ema_9[-2], latest_vwap) - (0.35 * atr)) and
            latest.close < latest.open and
            pcr <= 1.15
        ):
            sl = round(price + sl_dist, 2)
            tp1 = round(price - (1.2 * sl_dist), 2)
            tp2 = round(price - (self.min_rr * sl_dist), 2)
            signals.append(TradeSignal(
                timestamp=latest.timestamp,
                dt_str=dt_ist.strftime('%Y-%m-%d %H:%M:%S IST'),
                symbol=self.symbol,
                direction="SELL",
                entry_price=round(price, 2),
                stop_loss=sl,
                take_profit_1=tp1,
                take_profit_2=tp2,
                risk_reward=round((price - tp2) / sl_dist, 2),
                reason=f"🇮🇳 {self.symbol} 1M SHORT SCALP{sim_tag}: VWAP ({latest_vwap:,.1f}) & 9/21 EMA Rejection | PCR: {pcr:.2f} | ATR SL (+{sl_dist:.1f} pts)",
                timeframe="1M"
            ))

        return signals
