"""Hybrid ICT + 7-Indicator Quantitative Confidence Scoring Engine.

Synthesizes weighted multi-indicator scoring (RSI, MACD, Bollinger/Keltner, EMA 20/50,
Stochastic, ADX, Volume) with ICT Smart Money structure (FVG, Liquidity Sweeps, VWAP,
Intra-bar CVD Wave) to score every candidate signal on a normalized 0-100% scale.
"""

from dataclasses import dataclass
from typing import Dict, Any, List, Optional
from btc_engine.indicators import (
    Candle,
    calculate_ema,
    calculate_rsi,
    calculate_anchored_vwap,
    calculate_bollinger_and_keltner_squeeze,
    calculate_macd,
    calculate_adx,
    calculate_stochastic,
    calculate_cvd_wave,
    find_fair_value_gaps,
)

DEFAULT_WEIGHTS: Dict[str, float] = {
    "trend": 1.0,       # EMA Ribbon + ADX (max 25 pts)
    "structure": 1.0,   # ICT FVG / Sweep / VWAP zone (max 25 pts)
    "flow": 1.0,        # CVD Wave + Volume confirmation (max 20 pts)
    "momentum": 1.0,    # RSI + MACD + Stochastic (max 20 pts)
    "volatility": 1.0,  # BB/KC regime + Funding guard (max 10 pts)
}


@dataclass
class ConfidenceResult:
    score: float
    tier: str                 # 'STRONG_BUY', 'BUY', 'NEUTRAL', 'SELL', 'STRONG_SELL'
    size_multiplier: float    # 1.0 (Tier 1), 0.6 (Tier 2), 0.0 (Neutral/Skip)
    breakdown: Dict[str, float]
    summary: str


def score_signal_candidate(
    candles: List[Candle],
    direction: str,
    setup_hint: str = "",
    cvd_delta: float = 0.0,
    funding_rate: float = 0.0001,
    weights: Optional[Dict[str, float]] = None,
    htf_candles_15m: Optional[List[Candle]] = None,
) -> ConfidenceResult:
    """Computes a normalized 0-100% confidence score and tier for a candidate signal."""
    w = weights or DEFAULT_WEIGHTS
    is_buy = direction.upper() == "BUY"

    if not candles or len(candles) < 15:
        base_score = 70.0
        tier = "BUY" if is_buy else "SELL"
        return ConfidenceResult(
            score=base_score,
            tier=tier,
            size_multiplier=0.6,
            breakdown={"trend": 18.0, "structure": 18.0, "flow": 14.0, "momentum": 13.0, "volatility": 7.0},
            summary="15M Bias: NEUTRAL | Trend: 18/25 | ICT/VWAP: 18/25 | Flow: 14/20 | Mom: 13/20 | Vol: 7/10",
        )

    closes = [c.close for c in candles]
    ema_20 = calculate_ema(closes, 20)
    ema_50 = calculate_ema(closes, 50)
    rsi_vals = calculate_rsi(closes, 14)
    macd_vals = calculate_macd(closes)
    adx_vals = calculate_adx(candles, 14)
    stoch_vals = calculate_stochastic(candles, 14, 3)
    cvd_wave = calculate_cvd_wave(candles, 8)
    vwap_bands = calculate_anchored_vwap(candles)
    squeeze_vals = calculate_bollinger_and_keltner_squeeze(candles)
    fvgs = find_fair_value_gaps(candles[-12:], min_gap_percent=0.0002)

    curr = candles[-1]
    prev = candles[-2]
    price = curr.close

    # Optional 15M Higher-Timeframe Background Context
    htf_bias_label = "NEUTRAL"
    htf_adj = 0.0
    if htf_candles_15m and len(htf_candles_15m) >= 20:
        htf_closes = [c.close for c in htf_candles_15m]
        htf_e20 = calculate_ema(htf_closes, 20)[-1]
        htf_e50 = calculate_ema(htf_closes, 50)[-1]
        if htf_closes[-1] > htf_e20 and htf_e20 >= htf_e50:
            htf_bias_label = "BULL"
            htf_adj = 4.0 if is_buy else -3.0
        elif htf_closes[-1] < htf_e20 and htf_e20 <= htf_e50:
            htf_bias_label = "BEAR"
            htf_adj = 4.0 if (not is_buy) else -3.0

    # 1. Market Structure & Trend (max 25 pts)
    trend_pts = 0.0
    if is_buy:
        if ema_20[-1] >= ema_50[-1]:
            trend_pts += 10.0
        elif ema_20[-1] > ema_20[-2]:
            trend_pts += 6.0
        if price >= ema_20[-1]:
            trend_pts += 5.0
        if adx_vals[-1]["plus_di"] >= adx_vals[-1]["minus_di"]:
            trend_pts += 6.0 if adx_vals[-1]["adx"] >= 18 else 4.0
        if adx_vals[-1]["adx"] >= 20:
            trend_pts += 4.0
    else:
        if ema_20[-1] <= ema_50[-1]:
            trend_pts += 10.0
        elif ema_20[-1] < ema_20[-2]:
            trend_pts += 6.0
        if price <= ema_20[-1]:
            trend_pts += 5.0
        if adx_vals[-1]["minus_di"] >= adx_vals[-1]["plus_di"]:
            trend_pts += 6.0 if adx_vals[-1]["adx"] >= 18 else 4.0
        if adx_vals[-1]["adx"] >= 20:
            trend_pts += 4.0
    trend_pts = max(0.0, min(25.0, (trend_pts + htf_adj) * w.get("trend", 1.0)))

    # 2. Institutional ICT Structure / Location (max 25 pts)
    struct_pts = 10.0  # Strategy trigger baseline
    hint_up = setup_hint.upper()
    if any(k in hint_up for k in ("FVG", "SWEEP", "JUDAS", "ORB", "VWAP", "CPR", "ASIAN")):
        struct_pts += 5.0

    # FVG presence aligned with direction
    matching_fvg = any(
        (is_buy and g["type"] == "BULLISH") or (not is_buy and g["type"] == "BEARISH")
        for g in fvgs
    )
    if matching_fvg:
        struct_pts += 5.0

    # VWAP Discount/Premium alignment
    curr_vwap = vwap_bands[-1]["vwap"]
    if is_buy and (price >= curr_vwap * 0.997 or curr.low <= vwap_bands[-1]["lower_1"]):
        struct_pts += 5.0
    elif not is_buy and (price <= curr_vwap * 1.003 or curr.high >= vwap_bands[-1]["upper_1"]):
        struct_pts += 5.0
    struct_pts = min(25.0, struct_pts * w.get("structure", 1.0))

    # 3. Order Flow & Volume Confirmation (max 20 pts)
    flow_pts = 0.0
    wave_now = cvd_wave[-1]
    wave_prev = cvd_wave[-2] if len(cvd_wave) >= 2 else wave_now
    if is_buy:
        if wave_now > 0 or wave_now > wave_prev:
            flow_pts += 8.0
        if cvd_delta >= -15.0:
            flow_pts += 6.0
    else:
        if wave_now < 0 or wave_now < wave_prev:
            flow_pts += 8.0
        if cvd_delta <= 15.0:
            flow_pts += 6.0

    vol_window = [c.volume for c in candles[-20:-1]] or [curr.volume]
    avg_vol = max(sum(vol_window) / len(vol_window), 1e-6)
    vol_ratio = curr.volume / avg_vol
    if vol_ratio >= 1.10:
        flow_pts += 6.0
    elif vol_ratio >= 0.75:
        flow_pts += 4.0
    else:
        flow_pts += 2.0
    flow_pts = min(20.0, flow_pts * w.get("flow", 1.0))

    # 4. Momentum Confluence: RSI + MACD + Stochastic (max 20 pts)
    mom_pts = 0.0
    rsi_now = rsi_vals[-1]
    macd_now = macd_vals[-1]
    macd_prev = macd_vals[-2] if len(macd_vals) >= 2 else macd_now
    stoch_now = stoch_vals[-1]

    if is_buy:
        if 25.0 <= rsi_now <= 68.0 or (rsi_now < 35.0 and curr.close > curr.open):
            mom_pts += 7.0
        else:
            mom_pts += 3.0
        if macd_now["histogram"] >= 0 or macd_now["histogram"] > macd_prev["histogram"]:
            mom_pts += 7.0
        else:
            mom_pts += 2.0
        if stoch_now["k"] >= stoch_now["d"] or stoch_now["k"] < 30.0:
            mom_pts += 6.0
    else:
        if 32.0 <= rsi_now <= 75.0 or (rsi_now > 65.0 and curr.close < curr.open):
            mom_pts += 7.0
        else:
            mom_pts += 3.0
        if macd_now["histogram"] <= 0 or macd_now["histogram"] < macd_prev["histogram"]:
            mom_pts += 7.0
        else:
            mom_pts += 2.0
        if stoch_now["k"] <= stoch_now["d"] or stoch_now["k"] > 70.0:
            mom_pts += 6.0
    mom_pts = min(20.0, mom_pts * w.get("momentum", 1.0))

    # 5. Volatility & Perpetual Funding Regime (max 10 pts)
    vol_pts = 0.0
    funding_ok = (funding_rate < 0.00035) if is_buy else (funding_rate > -0.00015)
    if funding_ok:
        vol_pts += 5.0
    sq = squeeze_vals[-1]
    if sq["squeeze_fired"] or (curr.high - curr.low) > 0:
        vol_pts += 5.0
    vol_pts = min(10.0, vol_pts * w.get("volatility", 1.0))

    total = round(min(100.0, max(0.0, trend_pts + struct_pts + flow_pts + mom_pts + vol_pts)), 1)

    if total >= 80.0:
        tier = "STRONG_BUY" if is_buy else "STRONG_SELL"
        mult = 1.0
    elif total >= 65.0:
        tier = "BUY" if is_buy else "SELL"
        mult = 0.6
    else:
        tier = "NEUTRAL"
        mult = 0.0

    summary = (
        f"15M Bias: {htf_bias_label} | Trend: {int(round(trend_pts))}/25 | ICT/VWAP: {int(round(struct_pts))}/25 | "
        f"Flow: {int(round(flow_pts))}/20 | Mom: {int(round(mom_pts))}/20 | Vol: {int(round(vol_pts))}/10"
    )

    return ConfidenceResult(
        score=total,
        tier=tier,
        size_multiplier=mult,
        breakdown={
            "trend": round(trend_pts, 1),
            "structure": round(struct_pts, 1),
            "flow": round(flow_pts, 1),
            "momentum": round(mom_pts, 1),
            "volatility": round(vol_pts, 1),
        },
        summary=summary,
    )


def score_and_filter_signals(
    candles: List[Candle],
    signals: List[Any],
    cvd_delta: float = 0.0,
    funding_rate: float = 0.0001,
    min_confidence: float = 65.0,
    htf_candles_15m: Optional[List[Candle]] = None,
) -> List[Any]:
    """Attaches hybrid confidence scores to candidate signals and filters out low-conviction noise."""
    accepted: List[Any] = []
    for sig in signals:
        res = score_signal_candidate(
            candles=candles,
            direction=sig.direction,
            setup_hint=sig.reason or "",
            cvd_delta=cvd_delta,
            funding_rate=funding_rate,
            htf_candles_15m=htf_candles_15m,
        )
        sig.confidence_score = res.score
        sig.tier = res.tier
        sig.size_multiplier = res.size_multiplier
        sig.factor_breakdown = res.summary
        if res.score >= min_confidence:
            accepted.append(sig)
    return accepted
