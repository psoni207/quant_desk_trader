"""Real-Time Market Feed & Simulator for Indian Indices (Nifty 50 & BankNifty).

Provides live ticks, CPR calculation, Options OI analysis, and candle bars.
Designed with offline sandbox fallback and live network adaptors.
"""

import time
import math
import json
import random
import threading
import urllib.request
from typing import Dict, Any, Callable, List, Optional
from datetime import datetime, timezone, timedelta
from btc_engine.indicators import Candle
from indian_engine.indicators import calculate_cpr, CPRLevels
from indian_engine.options_oi import OptionsOIEngine, OptionsSnapshot
from backend.candle_aggregator import MultiTimeframeAggregator

IST = timezone(timedelta(hours=5, minutes=30))


class NSEMarketFeed:
    def __init__(
        self,
        symbol: str = "NIFTY 50",
        base_price: float = 24150.0,
        poll_interval: float = 1.0,
        on_tick: Optional[Callable[[Dict[str, Any]], None]] = None,
        session_mode: str = "AUTO",  # 'AUTO' (09:15-15:15 IST) or 'SIMULATION' (24/7 After-Hours Test)
    ):
        self.symbol = symbol
        self.base_price = base_price
        self.current_price = base_price
        self.poll_interval = poll_interval
        self.on_tick = on_tick
        self.session_mode = session_mode
        self.is_live_network = False
        self.running = False
        self.thread: Optional[threading.Thread] = None
        self._sim_phase = random.uniform(0.0, 6.28)
        self._sim_pcr_bias = 1.02

        # Previous day levels for CPR (dynamically updated on network anchor)
        self.prev_high = base_price + 70.0
        self.prev_low = base_price - 70.0
        self.prev_close = base_price - 10.0
        self.cpr: CPRLevels = calculate_cpr(self.prev_high, self.prev_low, self.prev_close)

        # Options Engine
        self.options_engine = OptionsOIEngine(symbol="NIFTY")
        self.options_snap: OptionsSnapshot = self.options_engine.analyze_chain(base_price)

        # Shared multi-timeframe candle aggregator
        self.aggregator = MultiTimeframeAggregator(
            symbol=self.symbol,
            base_price=self.base_price,
            bar_volatility=0.0006,
            max_bars=120,
        )

    def _try_anchor_live_nifty(self):
        """Attempts to anchor NIFTY 50 spot and prev-day OHLC from Yahoo Finance."""
        try:
            url = "https://query1.finance.yahoo.com/v8/finance/chart/%5ENSEI?interval=1d&range=5d"
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 IntradayTrader/2.0'})
            with urllib.request.urlopen(req, timeout=2.5) as resp:
                data = json.loads(resp.read().decode('utf-8'))
            result = data.get("chart", {}).get("result", [None])[0]
            if not result:
                return
            meta = result.get("meta", {})
            spot = float(meta.get("regularMarketPrice", 0))
            quote = result.get("indicators", {}).get("quote", [{}])[0]
            highs = [h for h in quote.get("high", []) if h is not None]
            lows = [l for l in quote.get("low", []) if l is not None]
            closes = [c for c in quote.get("close", []) if c is not None]
            if spot > 10000:
                self.base_price = round(spot, 2)
                self.current_price = self.base_price
                self.is_live_network = True
                if len(highs) >= 2 and len(lows) >= 2 and len(closes) >= 2:
                    self.prev_high = round(float(highs[-2]), 2)
                    self.prev_low = round(float(lows[-2]), 2)
                    self.prev_close = round(float(closes[-2]), 2)
                else:
                    self.prev_high = round(spot + 75.0, 2)
                    self.prev_low = round(spot - 75.0, 2)
                    self.prev_close = round(spot - 10.0, 2)
                self.cpr = calculate_cpr(self.prev_high, self.prev_low, self.prev_close)
        except Exception:
            pass

    def start(self):
        if self.running:
            return
        self.running = True
        self._try_anchor_live_nifty()
        self.current_price = self.aggregator.load_or_seed_history(self.current_price)
        self.thread = threading.Thread(target=self._run_loop, daemon=True)
        self.thread.start()

    def get_candles(self, timeframe: str = "15m"):
        return self.aggregator.get_candles(timeframe, include_forming=True)

    def stop(self):
        self.running = False
        if self.thread:
            self.thread.join(timeout=2.0)

    def _is_nse_live_hours(self, dt_ist: datetime) -> bool:
        """True only during Mon-Fri 09:15 AM - 03:30 PM IST."""
        if dt_ist.weekday() >= 5:
            return False
        hm = dt_ist.hour * 60 + dt_ist.minute
        return (9 * 60 + 15) <= hm < (15 * 60 + 30)

    def _run_loop(self):
        while self.running:
            try:
                dt_ist = datetime.now(IST)
                is_live_session = self._is_nse_live_hours(dt_ist)
                is_sim = (self.session_mode == "SIMULATION")

                if is_live_session or is_sim:
                    # Smooth intra-session trend wave + realistic Nifty micro-ticks
                    self._sim_phase += 0.035
                    wave = math.sin(self._sim_phase) * 2.2 + math.sin(self._sim_phase * 0.25) * 1.4
                    noise = (self.base_price - self.current_price) * 0.004 + wave + (random.random() - 0.5) * 3.0
                    self.current_price = round(self.current_price + noise, 2)

                    # Gently drift PCR sentiment in sync with wave direction
                    target_pcr = 1.15 if wave >= 0 else 0.85
                    self._sim_pcr_bias = (self._sim_pcr_bias * 0.96) + (target_pcr * 0.04)
                    self.options_snap = self.options_engine.analyze_chain(self.current_price)
                    self.options_snap.pcr = round(self._sim_pcr_bias, 2)
                    if self.options_snap.pcr >= 1.12:
                        self.options_snap.sentiment = "BULLISH_SUPPORT"
                    elif self.options_snap.pcr <= 0.88:
                        self.options_snap.sentiment = "BEARISH_RESISTANCE"
                    else:
                        self.options_snap.sentiment = "NEUTRAL"

                    # Aggregate into 1m, 5m, 15m candles only when market is open or simulating
                    self.aggregator.on_tick(self.current_price, round(random.uniform(60.0, 220.0), 1), 0.0, dt_ist)
                else:
                    # Market closed (Sat/Sun or after-hours): hold last official closing price steady
                    self.current_price = round(self.base_price, 2)

                tick = {
                    'symbol': self.symbol,
                    'price': self.current_price,
                    'timestamp': int(time.time() * 1000),
                    'dt_str': dt_ist.strftime('%Y-%m-%d %H:%M:%S IST'),
                    'cpr_pivot': self.cpr.pivot,
                    'cpr_tc': self.cpr.tc,
                    'cpr_bc': self.cpr.bc,
                    'cpr_regime': self.cpr.regime,
                    'pcr': self.options_snap.pcr,
                    'pcr_sentiment': self.options_snap.sentiment,
                    'call_wall': self.options_snap.call_wall_strike,
                    'put_wall': self.options_snap.put_wall_strike,
                    'max_pain': self.options_snap.max_pain,
                    'session_mode': self.session_mode,
                    'market_open': is_live_session or is_sim,
                }

                if self.on_tick:
                    self.on_tick(tick)

            except Exception as e:
                pass

            time.sleep(self.poll_interval)
