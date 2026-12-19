"""High-Performance Multi-Threaded HTTP & SSE Live Stream Server.

Zero external dependencies (uses standard library http.server + socketserver).
Provides:
- REST API for database queries (candles, signals, trades, metrics)
- Server-Sent Events (SSE) live push stream for real-time browser synchronization
- Static file serving for the frontend
"""

import http.server
import socketserver
import json
import os
import time
import queue
from typing import Dict, Any, Optional
from urllib.parse import urlparse, parse_qs

from backend.database.db import (
    get_recent_candles, get_recent_signals, get_active_signals,
    get_recent_trades, get_performance_summary, get_latest_regime,
    clear_ledger_logs_by_date_range,
)
from backend.trade_analytics import compute_grouped_trade_analytics

FRONTEND_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "frontend")


class ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        # Suppress harmless browser disconnects / ConnectionResetError on refresh/close
        pass


class AppRequestHandler(http.server.SimpleHTTPRequestHandler):
    trading_engine = None  # Injected on server startup

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=FRONTEND_DIR, **kwargs)

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (ConnectionResetError, BrokenPipeError):
            pass

    def log_message(self, format, *args):
        # Keep server console clean (only log errors, not every static asset tick)
        pass

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path.startswith("/api/"):
            self._handle_api(path, query)
        else:
            # Default root to index.html
            if path == "/" or path == "":
                self.path = "/index.html"
            super().do_GET()

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        content_len = int(self.headers.get('Content-Length', 0) or 0)
        if content_len > 0:
            try:
                raw_body = self.rfile.read(content_len).decode('utf-8')
                body = json.loads(raw_body)
                if isinstance(body, dict):
                    for k, v in body.items():
                        if v is not None:
                            query[k] = [str(v)]
            except Exception:
                pass
        if path.startswith("/api/"):
            self._handle_api(path, query)
        else:
            self.send_error(404, "Endpoint not found")

    def _handle_api(self, path: str, query: Dict[str, Any]):
        if path == "/api/status":
            engine = AppRequestHandler.trading_engine
            current_price = engine.feed.current_price if (engine and hasattr(engine, 'feed') and engine.feed) else 0.0
            sentinel_status = engine.news_sentinel.get_sentinel_status() if (engine and hasattr(engine, 'news_sentinel')) else {}
            data = {
                'status': 'RUNNING' if (engine and getattr(engine, 'running', False)) else 'STOPPED',
                'symbol': getattr(engine, 'symbol', 'BTCUSDT'),
                'current_price': current_price,
                'active_signals': get_active_signals(),
                'performance': get_performance_summary(),
                'regime': get_latest_regime(),
                'macro_sentinel': sentinel_status
            }
            self._send_json(data)

        elif path == "/api/multi_status":
            engine = AppRequestHandler.trading_engine
            if engine and hasattr(engine, 'get_multi_status'):
                self._send_json(engine.get_multi_status())
            else:
                from backend.multi_asset_manager import MultiAssetManager
                # Return standard schema fallback
                mgr = MultiAssetManager()
                self._send_json(mgr.get_multi_status())

        elif path == "/api/candles":
            limit = int(query.get('limit', [120])[0])
            timeframe = query.get('timeframe', ['5m'])[0]
            symbol = query.get('symbol', ['BTCUSDT'])[0]
            engine = AppRequestHandler.trading_engine
            candles = []
            if engine and hasattr(engine, 'btc_engine'):
                sym_u = symbol.upper()
                tf_norm = timeframe.lower()
                if tf_norm not in ('1m', '5m', '15m'):
                    tf_norm = '15m'
                bars = []
                if 'BTC' in sym_u:
                    bars = engine.btc_engine._get_tf_candles(tf_norm, limit=limit)
                elif 'XAU' in sym_u or 'GOLD' in sym_u:
                    bars = engine.gold_feed.get_candles(tf_norm)[-limit:]
                elif 'NIFTY' in sym_u:
                    bars = engine.nse_feed.get_candles(tf_norm)[-limit:]
                if bars:
                    candles = [
                        {
                            'symbol': symbol,
                            'timeframe': tf_norm,
                            'timestamp': c.timestamp,
                            'dt_str': c.dt.strftime('%Y-%m-%d %H:%M IST'),
                            'open': c.open,
                            'high': c.high,
                            'low': c.low,
                            'close': c.close,
                            'volume': c.volume,
                        }
                        for c in bars
                    ]
            if not candles:
                candles = get_recent_candles(symbol, timeframe, limit)
            self._send_json(candles)

        elif path == "/api/signals":
            symbol = query.get('symbol', [None])[0]
            status = query.get('status', [None])[0]
            timeframe = query.get('timeframe', [None])[0]
            limit = int(query.get('limit', [50])[0])
            if status and status.upper() == 'ACTIVE':
                signals = get_active_signals(symbol=symbol, timeframe=timeframe)
            else:
                signals = get_recent_signals(symbol=symbol, timeframe=timeframe, limit=limit)
            self._send_json(signals)

        elif path == "/api/trades":
            symbol = query.get('symbol', [None])[0]
            timeframe = query.get('timeframe', [None])[0]
            source = query.get('source', [None])[0]
            limit = int(query.get('limit', [100])[0])
            trades = get_recent_trades(symbol=symbol, timeframe=timeframe, limit=limit, source=source)
            bot_trades = get_recent_trades(symbol=symbol, timeframe=timeframe, limit=limit, source='BOT_AUTO')
            manual_trades = get_recent_trades(symbol=symbol, timeframe=timeframe, limit=limit, source='USER_MANUAL')
            summary = get_performance_summary()
            self._send_json({
                'trades': trades,
                'bot_trades': bot_trades,
                'manual_trades': manual_trades,
                'summary': summary,
            })

        elif path == "/api/trade_analytics":
            symbol = query.get('symbol', ['BTC'])[0]
            source = query.get('source', [None])[0]
            raw_lp = query.get('live_price', [None])[0]
            live_px = float(raw_lp) if raw_lp else None
            if live_px is None and AppRequestHandler.trading_engine and hasattr(AppRequestHandler.trading_engine, 'get_multi_status'):
                try:
                    ms = AppRequestHandler.trading_engine.get_multi_status()
                    ak = 'btc' if 'BTC' in symbol.upper() else ('nifty' if 'NIFTY' in symbol.upper() else 'gold')
                    live_px = float((ms.get(ak) or {}).get('price') or 0) or None
                except Exception:
                    live_px = None
            report = compute_grouped_trade_analytics(symbol=symbol, source=source, live_price=live_px)
            self._send_json(report)

        elif path == "/api/trades/clear":
            start_date = query.get('start_date', [None])[0]
            end_date = query.get('end_date', [None])[0]
            symbol = query.get('symbol', ['ALL'])[0]
            source = query.get('source', ['ALL'])[0]
            try:
                counts = clear_ledger_logs_by_date_range(
                    start_date=start_date,
                    end_date=end_date,
                    symbol=symbol,
                    source=source,
                )
                engine = AppRequestHandler.trading_engine
                if engine and hasattr(engine, '_broadcast'):
                    engine._broadcast('trade_closed', {'cleared': True, 'symbol': symbol, **counts})
                self._send_json({'ok': True, **counts})
            except ValueError as ve:
                self._send_json({'ok': False, 'error': str(ve)})

        elif path == "/api/manual_trade":
            engine = AppRequestHandler.trading_engine
            action = (query.get('action', ['open'])[0]).lower()
            res: Dict[str, Any] = {'ok': False}
            if engine:
                if action == 'close':
                    sig_id = int(query.get('signal_id', [0])[0])
                    asset = query.get('asset', ['BTC'])[0]
                    closed = engine.close_active_order(sig_id, asset=asset) if hasattr(engine, 'close_active_order') else None
                    res = closed or {'ok': False, 'error': 'Signal not active or not found'}
                else:
                    asset = query.get('asset', ['BTC'])[0]
                    direction = query.get('direction', ['BUY'])[0]
                    timeframe = query.get('timeframe', ['5M'])[0]
                    lots = float(query.get('lots', [0])[0]) or None
                    sl = float(query.get('sl', [0])[0]) or None
                    tp = float(query.get('tp', [0])[0]) or None
                    note = query.get('note', [''])[0]
                    opened = engine.execute_manual_order(
                        asset=asset, direction=direction, timeframe=timeframe,
                        lot_size=lots, stop_loss=sl, take_profit_2=tp, note=note
                    ) if hasattr(engine, 'execute_manual_order') else None
                    res = {'ok': True, 'trade': opened} if opened else {'ok': False}
            self._send_json(res)

        elif path == "/api/regime":
            regime = get_latest_regime()
            self._send_json(regime or {})

        elif path == "/api/engine_control":
            action = query.get('action', [''])[0]
            engine = AppRequestHandler.trading_engine
            res = {'ok': False}
            if engine and action == 'toggle_nifty_sim' and hasattr(engine, 'toggle_nifty_after_hours'):
                enabled = engine.toggle_nifty_after_hours()
                res = {'ok': True, 'nifty_allow_after_hours': enabled}
            elif engine and action == 'force_scan' and hasattr(engine, 'force_scan_all'):
                engine.force_scan_all()
                res = {'ok': True, 'scanned': True}
            elif engine and action == 'toggle_auto_bot':
                raw_en = query.get('enabled', [None])[0]
                target_en = None if raw_en is None else (raw_en.lower() in ('1', 'true', 'yes', 'on'))
                if hasattr(engine, 'set_auto_bot_enabled'):
                    enabled = engine.set_auto_bot_enabled(target_en)
                    res = {'ok': True, 'auto_bot_enabled': enabled}
                elif hasattr(engine, 'auto_bot_enabled'):
                    engine.auto_bot_enabled = (not engine.auto_bot_enabled) if target_en is None else target_en
                    res = {'ok': True, 'auto_bot_enabled': engine.auto_bot_enabled}
            self._send_json(res)

        elif path == "/api/stream":
            self._handle_sse_stream()

        else:
            self.send_error(404, "Endpoint not found")

    def _send_json(self, data: Any):
        body = json.dumps(data).encode('utf-8')
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle_sse_stream(self):
        """Server-Sent Events (SSE) streaming endpoint."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.flush()

        event_queue = queue.Queue(maxsize=100)

        def on_event(payload):
            try:
                event_queue.put_nowait(payload)
            except queue.Full:
                pass

        engine = AppRequestHandler.trading_engine
        if engine:
            engine.subscribe(on_event)

        try:
            # Send immediate connection handshake and retry directive
            handshake = b"retry: 1000\n" + f"data: {json.dumps({'type': 'connected', 'timestamp': int(time.time()*1000)})}\n\n".encode('utf-8')
            self.wfile.write(handshake)
            self.wfile.flush()

            while True:
                try:
                    payload = event_queue.get(timeout=1.0)
                    msg = f"data: {json.dumps(payload)}\n\n".encode('utf-8')
                    self.wfile.write(msg)
                    self.wfile.flush()
                except queue.Empty:
                    # Keep-alive heartbeat comment every second
                    self.wfile.write(b": heartbeat\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            if engine:
                engine.unsubscribe(on_event)


def run_server(host: str = "0.0.0.0", port: int = 8080, engine=None) -> ThreadedHTTPServer:
    AppRequestHandler.trading_engine = engine
    server = ThreadedHTTPServer((host, port), AppRequestHandler)
    print(f" 🌐 WEB SERVER LISTENING ON: http://localhost:{port}")
    return server
