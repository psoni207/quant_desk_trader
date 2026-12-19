"""1-Minute Pro High-Frequency Intraday Scalping Engine for Bitcoin (BTC/USD).

Combines four non-overlapping institutional 1M triggers:
- Edge A: 50% Fair Value Gap (FVG) Micro-Rebalance
- Edge B: Supertrend(10, 2.2) + 9/21 EMA Pullback & Intra-Bar CVD Cross
- Edge C: 1M RSI(7) Hook & Micro-Divergence Scalp
- Edge D: 6-Bar Micro Liquidity Sweep Reclaim
Targets rapid 1.0R TP1 (50% partial + BE lock) and 1.85R TP2 runner.
"""

from typing import List
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from btc_engine.indicators import (
    Candle, calculate_ema, calculate_atr, calculate_rsi,
    calculate_supertrend, detect_liquidity_sweep,
)
from btc_engine.setups.asian_sweep import TradeSignal

IST = timezone(timedelta(hours=5, minutes=30))


@dataclass
class ScalpOrderSpec:
    order_type: str = "LIMIT_MAKER"
    time_in_force: str = "GTX"
    limit_price: float = 0.0
    breakeven_trigger_pct: float = 0.0010
    breakeven_offset_usd: float = 15.0
    maker_fee_pct: float = 0.00015
    cvd_delta: float = 0.0
    funding_rate: float = 0.0001


class MicroScalper1M:
    def __init__(
        self,
        min_rr: float = 1.85,
        max_stop_pct: float = 0.0025,
        min_target_pct: float = 0.0015,
        breakeven_pct: float = 0.0010,
        max_bull_funding: float = 0.00045,
        min_bear_funding: float = -0.00025
    ):
        self.min_rr = min_rr
        self.max_stop_pct = max_stop_pct
        self.min_target_pct = min_target_pct
        self.breakeven_pct = breakeven_pct
        self.max_bull_funding = max_bull_funding
        self.min_bear_funding = min_bear_funding

    def evaluate_1m(
        self,
        candles_1m: List[Candle],
        cvd_delta: float = 0.0,
        funding_rate: float = 0.0001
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

        deltas: List[float] = []
        for c in candles_1m:
            bar_range = c.high - c.low
            if bar_range <= 0:
                deltas.append(0.0)
            else:
                deltas.append(c.volume * ((2.0 * c.close - c.high - c.low) / bar_range))

        # Evaluate last closed bar (len-2) and live forming bar (len-1)
        for i in (len(candles_1m) - 2, len(candles_1m) - 1):
            if i < 6:
                continue
            c1, c2, c3 = candles_1m[i - 2], candles_1m[i - 1], candles_1m[i]
            atr = max(atr_1m[i], c3.close * 0.0004)
            sl_dist = round(min(max(1.15 * atr, c3.close * 0.0007), c3.close * self.max_stop_pct), 2)

            min_fvg = max(2.5, 0.12 * atr)
            bull_fvg = c3.low > c1.high and (c3.low - c1.high) >= min_fvg and c2.close > c2.open
            bear_fvg = c3.high < c1.low and (c1.low - c3.high) >= min_fvg and c2.close < c2.open

            prev_wave = sum(deltas[i - 4:i])
            curr_wave = sum(deltas[i - 3:i + 1])
            ema_pad = 0.35 * atr

            sweep = detect_liquidity_sweep(candles_1m[:i + 1], lookback=6)
            bull_st_pullback = (
                (st[i]['direction'] == 1 or ema_9[i] >= ema_21[i] * 0.9997) and
                c3.close >= ema_9[i] - (0.15 * atr) and
                c3.close > c3.open and
                (c2.low <= ema_9[i - 1] + ema_pad or c3.low <= ema_9[i] + ema_pad or (curr_wave > 0 and prev_wave <= 0))
            )
            bull_rsi_hook = rsi_7[i - 1] <= 38.0 and rsi_7[i] > rsi_7[i - 1] + 1.5 and c3.close > c3.open

            bear_st_pullback = (
                (st[i]['direction'] == -1 or ema_9[i] <= ema_21[i] * 1.0003) and
                c3.close <= ema_9[i] + (0.15 * atr) and
                c3.close < c3.open and
                (c2.high >= ema_9[i - 1] - ema_pad or c3.high >= ema_9[i] - ema_pad or (curr_wave < 0 and prev_wave >= 0))
            )
            bear_rsi_hook = rsi_7[i - 1] >= 62.0 and rsi_7[i] < rsi_7[i - 1] - 1.5 and c3.close < c3.open

            dt_ist = c3.dt.astimezone(IST)

            if (bull_fvg or bull_st_pullback or sweep['bull_sweep'] or bull_rsi_hook) and cvd_delta >= -115.0 and funding_rate < self.max_bull_funding:
                if bull_fvg:
                    entry = round((c1.high + c3.low) / 2.0, 2)
                    tag = f"50% FVG (${entry:,.2f})"
                else:
                    entry = round(c3.close, 2)
                    tag = "1M Liquidity Sweep" if sweep['bull_sweep'] else ("1M RSI(7) Hook" if bull_rsi_hook else "Supertrend + 9/21 EMA Scalp")

                sl = round(entry - sl_dist, 2)
                tp1 = round(entry + (1.0 * sl_dist), 2)
                tp2 = round(entry + (self.min_rr * sl_dist), 2)
                sig = TradeSignal(
                    timestamp=c3.timestamp,
                    dt_str=dt_ist.strftime('%Y-%m-%d %H:%M:%S IST'),
                    symbol="BTC/USD (1M Scalp)",
                    direction="BUY",
                    entry_price=entry,
                    stop_loss=sl,
                    take_profit_1=tp1,
                    take_profit_2=tp2,
                    risk_reward=round((tp2 - entry) / sl_dist, 2),
                    reason=f"⚡ BTC 1M PRO SCALP: {tag} | ATR SL (${sl_dist:.1f}) | RSI(7) {rsi_7[i]:.1f} | CVD {cvd_delta:+.1f}",
                    timeframe="1M",
                )
                sig.order_spec = ScalpOrderSpec(limit_price=entry, cvd_delta=cvd_delta, funding_rate=funding_rate)
                signals.append(sig)

            elif (bear_fvg or bear_st_pullback or sweep['bear_sweep'] or bear_rsi_hook) and cvd_delta <= 115.0 and funding_rate > self.min_bear_funding:
                if bear_fvg:
                    entry = round((c1.low + c3.high) / 2.0, 2)
                    tag = f"50% FVG (${entry:,.2f})"
                else:
                    entry = round(c3.close, 2)
                    tag = "1M Liquidity Sweep" if sweep['bear_sweep'] else ("1M RSI(7) Roll-Over" if bear_rsi_hook else "Supertrend + 9/21 EMA Scalp")

                sl = round(entry + sl_dist, 2)
                tp1 = round(entry - (1.0 * sl_dist), 2)
                tp2 = round(entry - (self.min_rr * sl_dist), 2)
                sig = TradeSignal(
                    timestamp=c3.timestamp,
                    dt_str=dt_ist.strftime('%Y-%m-%d %H:%M:%S IST'),
                    symbol="BTC/USD (1M Scalp)",
                    direction="SELL",
                    entry_price=entry,
                    stop_loss=sl,
                    take_profit_1=tp1,
                    take_profit_2=tp2,
                    risk_reward=round((entry - tp2) / sl_dist, 2),
                    reason=f"⚡ BTC 1M PRO SHORT: {tag} | ATR SL (${sl_dist:.1f}) | RSI(7) {rsi_7[i]:.1f} | CVD {cvd_delta:+.1f}",
                    timeframe="1M",
                )
                sig.order_spec = ScalpOrderSpec(limit_price=entry, cvd_delta=cvd_delta, funding_rate=funding_rate)
                signals.append(sig)

        return signals
