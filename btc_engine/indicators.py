"""Technical Indicators and Microstructure Calculators for Bitcoin Intraday.

Pure Python implementation designed for high speed, zero external C-dependencies,
and deterministic execution.
"""

from typing import List, Dict, Optional, Tuple, Any
import math
from datetime import datetime, timezone


class Candle:
    __slots__ = ('timestamp', 'open', 'high', 'low', 'close', 'volume', 'dt')

    def __init__(self, timestamp: int, open_: float, high: float, low: float, close: float, volume: float):
        self.timestamp = timestamp  # unix ms or seconds
        self.open = float(open_)
        self.high = float(high)
        self.low = float(low)
        self.close = float(close)
        self.volume = float(volume)
        # normalize to UTC datetime
        ts_sec = timestamp / 1000.0 if timestamp > 10_000_000_000 else float(timestamp)
        self.dt = datetime.fromtimestamp(ts_sec, tz=timezone.utc)

    def __repr__(self):
        return f"<Candle {self.dt.strftime('%Y-%m-%d %H:%M')} O:{self.open:.1f} H:{self.high:.1f} L:{self.low:.1f} C:{self.close:.1f} V:{self.volume:.1f}>"


def calculate_ema(closes: List[float], length: int) -> List[float]:
    """Calculate Exponential Moving Average."""
    if not closes:
        return []
    ema = [closes[0]]
    multiplier = 2.0 / (length + 1)
    for price in closes[1:]:
        new_val = (price - ema[-1]) * multiplier + ema[-1]
        ema.append(new_val)
    return ema


def calculate_atr(candles: List[Candle], period: int = 14) -> List[float]:
    """Calculate Average True Range."""
    if len(candles) < 2:
        return [0.0] * len(candles)

    tr_list = [candles[0].high - candles[0].low]
    for i in range(1, len(candles)):
        h = candles[i].high
        l = candles[i].low
        prev_c = candles[i - 1].close
        tr = max(h - l, abs(h - prev_c), abs(l - prev_c))
        tr_list.append(tr)

    atr_list = []
    # Simple rolling / Wilder's smoothed ATR
    rolling_sum = sum(tr_list[:period])
    for i in range(len(tr_list)):
        if i < period - 1:
            atr_list.append(rolling_sum / period)
        elif i == period - 1:
            atr_list.append(rolling_sum / period)
        else:
            prev_atr = atr_list[-1]
            curr_atr = (prev_atr * (period - 1) + tr_list[i]) / period
            atr_list.append(curr_atr)
    return atr_list


def calculate_rsi(closes: List[float], period: int = 14) -> List[float]:
    """Calculate Relative Strength Index."""
    if len(closes) <= period:
        return [50.0] * len(closes)

    deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    gains = [max(d, 0.0) for d in deltas]
    losses = [max(-d, 0.0) for d in deltas]

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    rsi = [50.0] * period
    if avg_loss == 0:
        rsi.append(100.0)
    else:
        rs = avg_gain / avg_loss
        rsi.append(100.0 - (100.0 / (1.0 + rs)))

    for i in range(period, len(deltas)):
        gain = gains[i]
        loss = losses[i]
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period

        if avg_loss == 0:
            rsi.append(100.0)
        else:
            rs = avg_gain / avg_loss
            rsi.append(100.0 - (100.0 / (1.0 + rs)))

    return rsi


def calculate_anchored_vwap(candles: List[Candle]) -> List[Dict[str, float]]:
    """
    Calculate Daily Anchored VWAP (resets daily at 00:00 UTC) with standard deviation bands (+-1.0, +-2.0, +-2.5).
    """
    results = []
    current_day = None
    cum_vol = 0.0
    cum_tp_vol = 0.0
    typical_prices: List[Tuple[float, float]] = []  # (typical_price, volume)

    for c in candles:
        candle_day = c.dt.date()
        tp = (c.high + c.low + c.close) / 3.0

        if current_day != candle_day:
            # Reset on new UTC day
            current_day = candle_day
            cum_vol = 0.0
            cum_tp_vol = 0.0
            typical_prices = []

        vol = c.volume if c.volume > 0 else 1.0
        cum_vol += vol
        cum_tp_vol += tp * vol
        typical_prices.append((tp, vol))

        vwap = cum_tp_vol / cum_vol

        # Calculate volume-weighted variance
        variance_sum = sum(v * ((p - vwap) ** 2) for p, v in typical_prices)
        stdev = math.sqrt(variance_sum / cum_vol) if cum_vol > 0 else 0.0

        results.append({
            'vwap': vwap,
            'upper_1': vwap + (1.0 * stdev),
            'lower_1': vwap - (1.0 * stdev),
            'upper_2': vwap + (2.0 * stdev),
            'lower_2': vwap - (2.0 * stdev),
            'upper_2_5': vwap + (2.5 * stdev),
            'lower_2_5': vwap - (2.5 * stdev),
            'stdev': stdev
        })

    return results


def calculate_bollinger_and_keltner_squeeze(
    candles: List[Candle],
    bb_length: int = 20,
    bb_mult: float = 2.0,
    kc_mult: float = 1.5,
    atr_period: int = 20
) -> List[Dict[str, float]]:
    """
    Computes Bollinger Bands and Keltner Channels to identify TTM Volatility Squeeze.
    When BB is inside KC, squeeze is ON (compression).
    When BB expands outside KC, squeeze FIRES (explosive expansion).
    """
    closes = [c.close for c in candles]
    atr_list = calculate_atr(candles, period=atr_period)
    results = []

    for i in range(len(candles)):
        if i < bb_length - 1:
            results.append({
                'bb_upper': closes[i], 'bb_lower': closes[i], 'bb_mid': closes[i],
                'kc_upper': closes[i], 'kc_lower': closes[i],
                'squeeze_on': False, 'squeeze_fired': False
            })
            continue

        window = closes[i - bb_length + 1 : i + 1]
        mean = sum(window) / bb_length
        variance = sum((x - mean) ** 2 for x in window) / bb_length
        std = math.sqrt(variance)

        bb_upper = mean + (bb_mult * std)
        bb_lower = mean - (bb_mult * std)

        atr = atr_list[i]
        kc_upper = mean + (kc_mult * atr)
        kc_lower = mean - (kc_mult * atr)

        # Squeeze is active when Bollinger Bands are completely inside Keltner Channel
        squeeze_on = (bb_upper < kc_upper) and (bb_lower > kc_lower)
        squeeze_fired = (bb_upper >= kc_upper) or (bb_lower <= kc_lower)

        results.append({
            'bb_upper': bb_upper,
            'bb_lower': bb_lower,
            'bb_mid': mean,
            'kc_upper': kc_upper,
            'kc_lower': kc_lower,
            'squeeze_on': squeeze_on,
            'squeeze_fired': squeeze_fired
        })

    return results


def find_fair_value_gaps(candles: List[Candle], min_gap_percent: float = 0.001) -> List[Dict]:
    """
    Identify 3-candle Fair Value Gaps (FVG) / Imbalances.
    Bullish FVG: Candle 1 High < Candle 3 Low (gap left uncovered by Candle 2).
    Bearish FVG: Candle 1 Low > Candle 3 High.
    """
    fvgs = []
    for i in range(2, len(candles)):
        c1 = candles[i - 2]
        c2 = candles[i - 1]
        c3 = candles[i]

        # Bullish FVG
        if c3.low > c1.high:
            gap_size = c3.low - c1.high
            if (gap_size / c2.close) >= min_gap_percent:
                fvgs.append({
                    'index': i - 1,
                    'type': 'BULLISH',
                    'top': c3.low,
                    'bottom': c1.high,
                    'midpoint': (c3.low + c1.high) / 2.0,
                    'created_at': c2.dt
                })

        # Bearish FVG
        elif c3.high < c1.low:
            gap_size = c1.low - c3.high
            if (gap_size / c2.close) >= min_gap_percent:
                fvgs.append({
                    'index': i - 1,
                    'type': 'BEARISH',
                    'top': c1.low,
                    'bottom': c3.high,
                    'midpoint': (c1.low + c3.high) / 2.0,
                    'created_at': c2.dt
                })

    return fvgs


def calculate_macd(
    closes: List[float],
    fast: int = 12,
    slow: int = 26,
    signal: int = 9
) -> List[Dict[str, float]]:
    """Calculate Moving Average Convergence Divergence (MACD, Signal, Histogram)."""
    if not closes:
        return []
    ema_fast = calculate_ema(closes, fast)
    ema_slow = calculate_ema(closes, slow)
    macd_line = [ema_fast[i] - ema_slow[i] for i in range(len(closes))]
    signal_line = calculate_ema(macd_line, signal)
    return [
        {
            'macd': macd_line[i],
            'signal': signal_line[i],
            'histogram': macd_line[i] - signal_line[i]
        }
        for i in range(len(closes))
    ]


def calculate_adx(candles: List[Candle], period: int = 14) -> List[Dict[str, float]]:
    """Calculate Average Directional Index (ADX), +DI, and -DI."""
    n = len(candles)
    if n < 2:
        return [{'adx': 20.0, 'plus_di': 20.0, 'minus_di': 20.0} for _ in range(n)]

    plus_dm = [0.0]
    minus_dm = [0.0]
    tr_list = [candles[0].high - candles[0].low]

    for i in range(1, n):
        up_move = candles[i].high - candles[i - 1].high
        dn_move = candles[i - 1].low - candles[i].low
        plus_dm.append(up_move if (up_move > dn_move and up_move > 0) else 0.0)
        minus_dm.append(dn_move if (dn_move > up_move and dn_move > 0) else 0.0)
        tr = max(
            candles[i].high - candles[i].low,
            abs(candles[i].high - candles[i - 1].close),
            abs(candles[i].low - candles[i - 1].close),
        )
        tr_list.append(tr)

    results: List[Dict[str, float]] = []
    sm_tr = tr_list[0]
    sm_plus = plus_dm[0]
    sm_minus = minus_dm[0]
    dx_hist: List[float] = []
    adx_val = 20.0

    for i in range(n):
        if i == 0:
            results.append({'adx': 20.0, 'plus_di': 20.0, 'minus_di': 20.0})
            continue
        sm_tr = (sm_tr * (period - 1) + tr_list[i]) / period
        sm_plus = (sm_plus * (period - 1) + plus_dm[i]) / period
        sm_minus = (sm_minus * (period - 1) + minus_dm[i]) / period

        plus_di = (100.0 * sm_plus / sm_tr) if sm_tr > 0 else 0.0
        minus_di = (100.0 * sm_minus / sm_tr) if sm_tr > 0 else 0.0
        di_sum = plus_di + minus_di
        dx = (100.0 * abs(plus_di - minus_di) / di_sum) if di_sum > 0 else 0.0
        dx_hist.append(dx)
        if len(dx_hist) < period:
            adx_val = sum(dx_hist) / len(dx_hist)
        else:
            adx_val = (adx_val * (period - 1) + dx) / period

        results.append({
            'adx': round(adx_val, 2),
            'plus_di': round(plus_di, 2),
            'minus_di': round(minus_di, 2),
        })

    return results


def calculate_stochastic(
    candles: List[Candle],
    k_period: int = 14,
    d_period: int = 3
) -> List[Dict[str, float]]:
    """Calculate Stochastic Oscillator (%K and %D)."""
    n = len(candles)
    k_vals: List[float] = []
    for i in range(n):
        start = max(0, i - k_period + 1)
        window = candles[start:i + 1]
        highest = max(c.high for c in window)
        lowest = min(c.low for c in window)
        denom = highest - lowest
        k = ((candles[i].close - lowest) / denom * 100.0) if denom > 0 else 50.0
        k_vals.append(k)

    results: List[Dict[str, float]] = []
    for i in range(n):
        d_start = max(0, i - d_period + 1)
        d_val = sum(k_vals[d_start:i + 1]) / (i - d_start + 1)
        results.append({'k': round(k_vals[i], 2), 'd': round(d_val, 2)})
    return results


def calculate_cvd_wave(candles: List[Candle], length: int = 10) -> List[float]:
    """Calculate intra-bar volume delta proxy wave across candles."""
    deltas: List[float] = []
    for c in candles:
        bar_range = c.high - c.low
        if bar_range <= 0:
            deltas.append(0.0)
        else:
            buy_p = c.volume * (c.close - c.low) / bar_range
            sell_p = c.volume * (c.high - c.close) / bar_range
            deltas.append(buy_p - sell_p)

    wave: List[float] = []
    for i in range(len(deltas)):
        start = max(0, i - length + 1)
        wave.append(round(sum(deltas[start:i + 1]), 2))
    return wave


def calculate_supertrend(
    candles: List[Candle],
    period: int = 10,
    multiplier: float = 2.5
) -> List[Dict[str, Any]]:
    """Computes ATR-anchored Supertrend band, trend direction (+1 bull / -1 bear), and flips."""
    n = len(candles)
    if n == 0:
        return []
    atr_list = calculate_atr(candles, period=period)
    results: List[Dict[str, Any]] = []

    upper_band = 0.0
    lower_band = 0.0
    direction = 1

    for i in range(n):
        c = candles[i]
        hl2 = (c.high + c.low) / 2.0
        atr = max(atr_list[i], c.close * 0.0003)
        basic_upper = hl2 + (multiplier * atr)
        basic_lower = hl2 - (multiplier * atr)

        if i == 0:
            upper_band = basic_upper
            lower_band = basic_lower
            direction = 1 if c.close >= hl2 else -1
            results.append({'supertrend': lower_band if direction == 1 else upper_band, 'direction': direction, 'flipped': False})
            continue

        prev_close = candles[i - 1].close
        upper_band = basic_upper if (basic_upper < upper_band or prev_close > upper_band) else upper_band
        lower_band = basic_lower if (basic_lower > lower_band or prev_close < lower_band) else lower_band

        prev_dir = direction
        if direction == 1 and c.close < lower_band:
            direction = -1
        elif direction == -1 and c.close > upper_band:
            direction = 1

        results.append({
            'supertrend': round(lower_band if direction == 1 else upper_band, 4),
            'direction': direction,
            'flipped': direction != prev_dir,
        })
    return results


def detect_liquidity_sweep(candles: List[Candle], lookback: int = 12) -> Dict[str, Any]:
    """Detects Smart Money stop hunts (wick pierces N-bar swing high/low then closes back inside)."""
    if len(candles) < lookback + 2:
        return {'bull_sweep': False, 'bear_sweep': False, 'level': 0.0}

    window = candles[-(lookback + 2):-2]
    swing_high = max(c.high for c in window)
    swing_low = min(c.low for c in window)
    prev = candles[-2]
    curr = candles[-1]

    # Bull sweep: prev or curr wicked below swing_low, curr closed back above swing_low
    bull_sweep = (min(prev.low, curr.low) < swing_low) and (curr.close > swing_low) and (curr.close >= curr.open or curr.close > prev.close)
    # Bear sweep: prev or curr wicked above swing_high, curr closed back below swing_high
    bear_sweep = (max(prev.high, curr.high) > swing_high) and (curr.close < swing_high) and (curr.close <= curr.open or curr.close < prev.close)

    return {
        'bull_sweep': bull_sweep,
        'bear_sweep': bear_sweep,
        'swing_low': swing_low,
        'swing_high': swing_high,
    }


def detect_rsi_divergence(candles: List[Candle], rsi_series: List[float], lookback: int = 10) -> Dict[str, bool]:
    """Detects classic intraday Bullish/Bearish RSI divergence over the last N bars."""
    if len(candles) < lookback + 2 or len(rsi_series) != len(candles):
        return {'bull_div': False, 'bear_div': False}

    recent_c = candles[-lookback:-1]
    recent_r = rsi_series[-lookback:-1]
    curr_c = candles[-1]
    curr_r = rsi_series[-1]

    min_c_idx = min(range(len(recent_c)), key=lambda i: recent_c[i].low)
    max_c_idx = max(range(len(recent_c)), key=lambda i: recent_c[i].high)

    bull_div = (
        curr_c.low <= recent_c[min_c_idx].low * 1.0005 and
        curr_r > recent_r[min_c_idx] + 2.0 and
        curr_r < 48.0 and
        curr_c.close > curr_c.open
    )
    bear_div = (
        curr_c.high >= recent_c[max_c_idx].high * 0.9995 and
        curr_r < recent_r[max_c_idx] - 2.0 and
        curr_r > 52.0 and
        curr_c.close < curr_c.open
    )
    return {'bull_div': bull_div, 'bear_div': bear_div}
