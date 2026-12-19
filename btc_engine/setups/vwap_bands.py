"""Daily Anchored VWAP Standard Deviation Bands Mean Reversion Strategy.

Anchored to 00:00 UTC daily open.
Triggers counter-trend mean reversion trades when price stretches to +-2.0 to 2.5 sigma
with RSI divergence/exhaustion, targeting the central VWAP.
"""

from typing import List
from btc_engine.indicators import Candle, calculate_anchored_vwap, calculate_rsi, calculate_atr, calculate_cvd_wave
from btc_engine.setups.asian_sweep import TradeSignal


class VWAPMeanReversionStrategy:
    def __init__(self, rsi_period: int = 7, min_rr: float = 1.8):
        self.rsi_period = rsi_period
        self.min_rr = min_rr

    def evaluate(self, candles: List[Candle], timeframe: str = "5M") -> List[TradeSignal]:
        signals: List[TradeSignal] = []
        if len(candles) < 30:
            return signals

        closes = [c.close for c in candles]
        vwap_bands = calculate_anchored_vwap(candles)
        rsi_series = calculate_rsi(closes, period=self.rsi_period)
        atr_series = calculate_atr(candles, period=14)
        cvd_wave = calculate_cvd_wave(candles, length=6)

        start_idx = max(2, len(candles) - 2)
        for i in range(start_idx, len(candles)):
            curr = candles[i]
            prev = candles[i - 1]
            bands = vwap_bands[i]
            rsi = rsi_series[i]
            atr = max(atr_series[i], curr.close * 0.0008)

            # Minimum standard deviation requirement (avoid flat zero-volatility lines; adaptive for Gold & BTC)
            if bands['vwap'] <= 0 or (bands['stdev'] / bands['vwap']) < 0.00045:
                continue

            upper_stretch = bands['vwap'] + 1.65 * bands['stdev']
            lower_stretch = bands['vwap'] - 1.65 * bands['stdev']

            # --- Bearish Mean Reversion (Overextended to >=1.65 Sigma + CVD Turn) ---
            cvd_bear_turn = cvd_wave[i] < cvd_wave[i - 1] or cvd_wave[i] < 0
            if (prev.high >= upper_stretch or curr.high >= upper_stretch) and rsi > 62 and cvd_bear_turn:
                if curr.close < curr.open and curr.close < bands['upper_2']:
                    entry = curr.close
                    sl = round(min(max(prev.high, curr.high) + 0.25 * atr, entry + 1.5 * atr), 2)
                    risk = sl - entry
                    tp1 = round(max(bands['upper_1'], entry - 1.2 * risk), 2)
                    tp2 = round(min(bands['vwap'], entry - self.min_rr * risk), 2)

                    reward = entry - tp2
                    if risk > 0 and reward / risk >= self.min_rr:
                        signals.append(TradeSignal(
                            timestamp=curr.timestamp,
                            dt_str=curr.dt.strftime('%Y-%m-%d %H:%M UTC'),
                            symbol="BTC/USD",
                            direction="SELL",
                            entry_price=round(entry, 2),
                            stop_loss=sl,
                            take_profit_1=tp1,
                            take_profit_2=tp2,
                            risk_reward=round(reward / risk, 2),
                            reason=f"⚡ {timeframe} VWAP +1.65σ & CVD Absorption Fade ({prev.high:.1f}) | RSI({self.rsi_period}): {rsi:.1f} -> VWAP {bands['vwap']:.1f}",
                            timeframe=timeframe
                        ))

            # --- Bullish Mean Reversion (Overextended to <= -1.65 Sigma + CVD Turn) ---
            cvd_bull_turn = cvd_wave[i] > cvd_wave[i - 1] or cvd_wave[i] > 0
            if (prev.low <= lower_stretch or curr.low <= lower_stretch) and rsi < 38 and cvd_bull_turn:
                if curr.close > curr.open and curr.close > bands['lower_2']:
                    entry = curr.close
                    sl = round(max(min(prev.low, curr.low) - 0.25 * atr, entry - 1.5 * atr), 2)
                    risk = entry - sl
                    tp1 = round(min(bands['lower_1'], entry + 1.2 * risk), 2)
                    tp2 = round(max(bands['vwap'], entry + self.min_rr * risk), 2)

                    reward = tp2 - entry
                    if risk > 0 and reward / risk >= self.min_rr:
                        signals.append(TradeSignal(
                            timestamp=curr.timestamp,
                            dt_str=curr.dt.strftime('%Y-%m-%d %H:%M UTC'),
                            symbol="BTC/USD",
                            direction="BUY",
                            entry_price=round(entry, 2),
                            stop_loss=sl,
                            take_profit_1=tp1,
                            take_profit_2=tp2,
                            risk_reward=round(reward / risk, 2),
                            reason=f"⚡ {timeframe} VWAP -1.65σ & CVD Absorption Bounce ({prev.low:.1f}) | RSI({self.rsi_period}): {rsi:.1f} -> VWAP {bands['vwap']:.1f}",
                            timeframe=timeframe
                        ))

        return signals
