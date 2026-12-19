"""Real-Time Market Feed & Simulator for Gold (XAU/USD).

Provides live ticks, Asian range metrics, DXY correlation, and 15m candle bars.
Designed with offline sandbox fallback and live network adaptors.
"""

import time
import math
import json
import random
import threading
import urllib.request
from typing import Dict, Any, Callable, Optional
from datetime import datetime, timezone, timedelta
from gold_engine.dxy_feed import DXYCorrelationFeed, DXYStatus
from backend.candle_aggregator import MultiTimeframeAggregator

IST = timezone(timedelta(hours=5, minutes=30))


class GoldMarketFeed:
    def __init__(
        self,
        symbol: str = "XAU/USD",
        base_price: float = 4068.89,
        poll_interval: float = 1.0,
        on_tick: Optional[Callable[[Dict[str, Any]], None]] = None
    ):
        self.symbol = symbol
        self.base_price = base_price
        self.current_price = base_price
        self.poll_interval = poll_interval
        self.on_tick = on_tick
        self.running = False
        self.is_live_network = False
        self.thread: Optional[threading.Thread] = None
        self._sim_phase = random.uniform(0.0, 6.28)
        self._last_net_fetch_ts = 0.0

        # DXY Feed
        self.dxy_feed = DXYCorrelationFeed(base_dxy=104.28)
        self.dxy_status: DXYStatus = self.dxy_feed.get_status()

        # Asian Range baseline
        self.asian_high = round(base_price + 6.50, 2)
        self.asian_low = round(base_price - 5.80, 2)

        # Shared multi-timeframe candle aggregator
        self.aggregator = MultiTimeframeAggregator(
            symbol=self.symbol,
            base_price=self.base_price,
            bar_volatility=0.00055,
            max_bars=120,
        )

    def start(self):
        if self.running:
            return
        self.running = True
        self._init_history()
        self.thread = threading.Thread(target=self._run_loop, daemon=True)
        self.thread.start()

    def _fetch_live_gold_spot(self) -> Optional[float]:
        for host in ("https://api.binance.com", "https://data-api.binance.vision"):
            try:
                req = urllib.request.Request(
                    f"{host}/api/v3/ticker/price?symbol=PAXGUSDT",
                    headers={'User-Agent': 'Mozilla/5.0 IntradayTrader/2.0'}
                )
                with urllib.request.urlopen(req, timeout=2.0) as resp:
                    data = json.loads(resp.read().decode('utf-8'))
                    gp = float(data.get('price', 0))
                    if gp > 1500:
                        return round(gp, 2)
            except Exception:
                pass
        return None

    def _init_history(self):
        # Attempt live PAXG/USDT spot anchor if network is open
        gp = self._fetch_live_gold_spot()
        if gp is not None:
            self.base_price = gp
            self.current_price = gp
            self.asian_high = round(self.base_price + 6.50, 2)
            self.asian_low = round(self.base_price - 5.80, 2)
            self.is_live_network = True
        self.current_price = self.aggregator.load_or_seed_history(self.current_price)

    def get_candles(self, timeframe: str = "15m"):
        return self.aggregator.get_candles(timeframe, include_forming=True)

    def stop(self):
        self.running = False
        if self.thread:
            self.thread.join(timeout=2.0)

    def _run_loop(self):
        while self.running:
            try:
                dt_ist = datetime.now(IST)
                now_sec = time.time()
                live_gp = None
                if (now_sec - self._last_net_fetch_ts) >= 2.0:
                    self._last_net_fetch_ts = now_sec
                    live_gp = self._fetch_live_gold_spot()

                if live_gp is not None:
                    self.current_price = live_gp
                    self.base_price = round((self.base_price * 0.995) + (live_gp * 0.005), 2)
                    self.is_live_network = True
                else:
                    self._sim_phase += 0.04
                    wave = math.sin(self._sim_phase) * 0.45 + math.sin(self._sim_phase * 0.27) * 0.25
                    noise = (self.base_price - self.current_price) * 0.005 + wave + (random.random() - 0.5) * 0.70
                    self.current_price = round(self.current_price + noise, 2)

                # Micro DXY inverse drift + fluctuation
                dxy_noise = (104.28 - self.dxy_feed.dxy_price) * 0.02 + (random.random() - 0.5) * 0.04
                self.dxy_status = self.dxy_feed.get_status(self.dxy_feed.dxy_price + dxy_noise)

                # Aggregate into 1m, 5m, 15m candles
                self.aggregator.on_tick(self.current_price, round(random.uniform(2.0, 12.0), 1), 0.0, dt_ist)

                tick = {
                    'symbol': self.symbol,
                    'price': self.current_price,
                    'timestamp': int(time.time() * 1000),
                    'dt_str': dt_ist.strftime('%Y-%m-%d %H:%M:%S IST'),
                    'dxy_price': self.dxy_status.dxy_price,
                    'dxy_trend': self.dxy_status.trend,
                    'dxy_tailwind': self.dxy_status.gold_tailwind,
                    'asian_high': self.asian_high,
                    'asian_low': self.asian_low,
                    'lot_size_rec': "Dynamic Lot Sizing (1 Lot = 100 oz)"
                }

                if self.on_tick:
                    self.on_tick(tick)

            except Exception:
                pass

            time.sleep(self.poll_interval)
