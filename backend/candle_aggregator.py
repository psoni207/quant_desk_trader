"""Shared Multi-Timeframe Candle Aggregator (1m, 5m, 15m).

Eliminates duplicated candle-building logic across BTC, Gold, and NIFTY feeds.
Maintains independent in-memory 1m, 5m, and 15m Candle buffers and persists closed
candles cleanly to SQLite.
"""

import time
import random
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Any, Optional

from btc_engine.indicators import Candle
from backend.database.db import save_candle, save_candles_batch, get_recent_candles

IST = timezone(timedelta(hours=5, minutes=30))

TIMEFRAME_SECONDS: Dict[str, int] = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
}


class MultiTimeframeAggregator:
    """Aggregates live ticks into independent 1m, 5m, and 15m candle series."""

    def __init__(
        self,
        symbol: str,
        base_price: float,
        bar_volatility: float = 0.001,
        max_bars: int = 120,
    ):
        self.symbol = symbol
        self.base_price = base_price
        self.bar_volatility = bar_volatility  # Fractional per-1m bar move
        self.max_bars = max_bars

        self.forming: Dict[str, Optional[Dict[str, Any]]] = {
            "1m": None,
            "5m": None,
            "15m": None,
        }
        self.buffers: Dict[str, List[Candle]] = {
            "1m": [],
            "5m": [],
            "15m": [],
        }

    def load_or_seed_history(self, anchor_price: float) -> float:
        """Loads fresh candles from SQLite or seeds realistic 1m/5m/15m bars anchored at anchor_price."""
        now_sec = int(time.time())
        latest_price = anchor_price

        for tf, period_sec in TIMEFRAME_SECONDS.items():
            db_rows = get_recent_candles(self.symbol, tf, limit=self.max_bars)
            max_age = 1800 if tf in ("1m", "5m") else 7200
            if db_rows and len(db_rows) >= 40:
                last_ts_sec = db_rows[-1]["timestamp"] // 1000
                last_close = float(db_rows[-1]["close"])
                price_diff_pct = abs(last_close - anchor_price) / max(anchor_price, 1.0)
                if (now_sec - last_ts_sec) <= max_age and price_diff_pct <= 0.005:
                    self.buffers[tf] = [
                        Candle(r["timestamp"], r["open"], r["high"], r["low"], r["close"], r["volume"])
                        for r in db_rows
                    ]
                    if tf == "1m":
                        latest_price = last_close
                    continue

            # Seed synthetic random-walk history ending at anchor_price
            bars_count = 120 if tf == "1m" else (100 if tf == "5m" else 96)
            aligned_sec = now_sec - (now_sec % period_sec)
            scale = (period_sec / 60.0) ** 0.5
            step_std = anchor_price * self.bar_volatility * scale

            # Build backward from anchor_price so latest candle connects seamlessly to live price
            prices = [anchor_price]
            for _ in range(bars_count):
                prev_p = prices[-1] + random.gauss(0, step_std)
                prices.append(max(prev_p, anchor_price * 0.90))
            prices.reverse()

            batch: List[Dict[str, Any]] = []
            candle_objs: List[Candle] = []
            for idx in range(bars_count):
                bar_sec = aligned_sec - ((bars_count - idx) * period_sec)
                bar_ms = bar_sec * 1000
                dt_ist = datetime.fromtimestamp(bar_sec, tz=IST)

                open_p = round(prices[idx], 2)
                close_p = round(prices[idx + 1], 2)
                wick_up = abs(random.gauss(0, step_std * 0.6))
                wick_dn = abs(random.gauss(0, step_std * 0.6))
                high_p = round(max(open_p, close_p) + wick_up, 2)
                low_p = round(min(open_p, close_p) - wick_dn, 2)
                vol = round(random.uniform(60.0, 280.0) * scale, 1)

                row = {
                    "symbol": self.symbol,
                    "timeframe": tf,
                    "timestamp": bar_ms,
                    "dt_str": dt_ist.strftime("%Y-%m-%d %H:%M IST"),
                    "open": open_p,
                    "high": high_p,
                    "low": low_p,
                    "close": close_p,
                    "volume": vol,
                    "cvd": 0.0,
                }
                batch.append(row)
                candle_objs.append(Candle(bar_ms, open_p, high_p, low_p, close_p, vol))

            save_candles_batch(batch)
            self.buffers[tf] = candle_objs[-self.max_bars:]
            latest_price = anchor_price

        return latest_price

    def ingest_kline_rows(self, tf: str, rows: List[Dict[str, Any]]):
        """Ingests external kline dictionaries (e.g. Binance REST) into DB and memory buffer."""
        if not rows:
            return
        save_candles_batch(rows)
        self.buffers[tf] = [
            Candle(r["timestamp"], r["open"], r["high"], r["low"], r["close"], r["volume"])
            for r in rows[-self.max_bars:]
        ]

    def on_tick(self, price: float, volume: float, cvd: float, dt_ist: datetime) -> List[Dict[str, Any]]:
        """Updates forming 1m, 5m, and 15m candles and returns any newly closed candles."""
        now_sec = int(dt_ist.timestamp())
        closed_bars: List[Dict[str, Any]] = []

        for tf, period_sec in TIMEFRAME_SECONDS.items():
            period_ms = (now_sec // period_sec) * period_sec * 1000
            curr = self.forming[tf]

            if curr is None or curr["timestamp"] != period_ms:
                if curr is not None:
                    save_candle(curr)
                    self.buffers[tf].append(
                        Candle(curr["timestamp"], curr["open"], curr["high"], curr["low"], curr["close"], curr["volume"])
                    )
                    if len(self.buffers[tf]) > self.max_bars:
                        self.buffers[tf] = self.buffers[tf][-self.max_bars:]
                    closed_bars.append(dict(curr))

                self.forming[tf] = {
                    "symbol": self.symbol,
                    "timeframe": tf,
                    "timestamp": period_ms,
                    "dt_str": dt_ist.strftime("%Y-%m-%d %H:%M IST"),
                    "open": price,
                    "high": price,
                    "low": price,
                    "close": price,
                    "volume": volume,
                    "cvd": cvd,
                }
            else:
                curr["high"] = max(curr["high"], price)
                curr["low"] = min(curr["low"], price)
                curr["close"] = price
                curr["volume"] += volume
                curr["cvd"] = cvd

        return closed_bars

    def get_candles(self, tf: str, include_forming: bool = True) -> List[Candle]:
        """Returns chronological Candle list for the requested timeframe."""
        bars = list(self.buffers.get(tf, []))
        forming = self.forming.get(tf)
        if include_forming and forming is not None:
            if not bars or bars[-1].timestamp != forming["timestamp"]:
                bars.append(
                    Candle(
                        forming["timestamp"],
                        forming["open"],
                        forming["high"],
                        forming["low"],
                        forming["close"],
                        forming["volume"],
                    )
                )
            else:
                bars[-1] = Candle(
                    forming["timestamp"],
                    forming["open"],
                    forming["high"],
                    forming["low"],
                    forming["close"],
                    forming["volume"],
                )
        return bars[-self.max_bars:]
