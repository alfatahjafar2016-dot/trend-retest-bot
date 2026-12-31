"""Signal scanner and simulated portfolio tracker for two Binance Futures strategies."""
import importlib.util
import logging
import os
import time
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

import pandas as pd
import requests

import admin_results as admin

ROOT = os.path.dirname(os.path.abspath(__file__))
STRATEGY_PATH = os.path.join(ROOT, "smart_money_strategy (1).py")
spec = importlib.util.spec_from_file_location("smart_money_strategy", STRATEGY_PATH)
strategy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(strategy)

BASE = "https://fapi.binance.com"
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("CHAT_ID", "").strip()
SCAN_INTERVAL = max(30, int(os.getenv("SCAN_INTERVAL_SECONDS", "60")))
MAX_SYMBOLS = max(1, min(100, int(os.getenv("MAX_SYMBOLS", "30"))))
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
logging.basicConfig(level=getattr(logging, LOG_LEVEL, logging.INFO),
                    format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("trend-retest-bot")
session = requests.Session()
session.headers.update({"User-Agent": "trend-retest-bot/1.0"})
last_sent = {}
TIMEFRAMES = ("1h", "15m", "5m")


def get_json(path, params=None):
    response = session.get(BASE + path, params=params, timeout=15)
    response.raise_for_status()
    return response.json()


def send_telegram(text):
    if not BOT_TOKEN or not CHAT_ID:
        log.error("BOT_TOKEN or CHAT_ID is missing; message not sent.")
        return False
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    response = requests.post(url, json={"chat_id": CHAT_ID, "text": text}, timeout=15)
    response.raise_for_status()
    data = response.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram API rejected message: {data}")
    return True


def universe():
    info = get_json("/fapi/v1/exchangeInfo")
    tickers = get_json("/fapi/v1/ticker/24hr")
    volumes = {t["symbol"]: float(t.get("quoteVolume", 0)) for t in tickers}
    symbols = [s["symbol"] for s in info["symbols"]
               if s.get("status") == "TRADING"
               and s.get("contractType") == "PERPETUAL"
               and s.get("quoteAsset") == "USDT"]
    symbols.sort(key=lambda sym: volumes.get(sym, 0), reverse=True)
    return symbols[:MAX_SYMBOLS]


def candles(symbol, interval):
    raw = get_json("/fapi/v1/klines", {"symbol": symbol, "interval": interval, "limit": 220})
    columns = ["open_time", "open", "high", "low", "close", "volume", "close_time",
               "quote_volume", "trades", "taker_buy_base", "taker_buy_quote", "ignore"]
    frame = pd.DataFrame(raw, columns=columns).iloc[:-1].copy()
    for col in ("open", "high", "low", "close", "volume", "quote_volume"):
        frame[col] = pd.to_numeric(frame[col], errors="coerce")
    return frame.reset_index(drop=True)


def format_signal(name, signal):
    side = "شراء (LONG)" if signal["side"] == "LONG" else "بيع (SHORT)"
    targets = signal.get("targets") or []
    target_text = "\n".join(f"الهدف {i}: {value:.10g}" for i, value in enumerate(targets, 1))
    return ("📊 توصية تداول جديدة\n"
            f"الاستراتيجية: {name}\n"
            f"العملة: {signal['symbol']}\n"
            f"الاتجاه: {side}\n"
            f"قوة الإشارة: {signal.get('strength', 'غير محددة')} ({signal.get('score', '?')}/8)\n"
            f"سعر الدخول: {signal['entry']:.10g}\n"
            f"وقف الخسارة: {signal['stop']:.10g}\n{target_text}\n"
            "المنصة: Binance Futures\n"
            "مدة صلاحية الإشارة: 30 دقيقة\n"
            "تنبيه: توصية فقط؛ لا يتم إرسال أوامر إلى Binance.")


def scan_symbol(symbol):
    try:
        frames = {tf: candles(symbol, tf) for tf in TIMEFRAMES}
        price = float(get_json("/fapi/v1/ticker/price", {"symbol": symbol})["price"])
        now = datetime.now(timezone.utc)
        builders = (("Smart Money", strategy.build_scalp_signal),
                    ("Explosive 5M", strategy.build_explosive_signal))
        signals = []
        for name, builder in builders:
            signal = builder(symbol, price, frames["1h"], frames["15m"], frames["5m"],
                             now, diagnostics={})
            if signal:
                signals.append((name, signal))
        return signals
    except Exception:
        log.exception("Scan failed for %s", symbol)
        return []


def current_price(symbol):
    return float(get_json("/fapi/v1/ticker/price", {"symbol": symbol})["price"])


def admin_poll_loop():
    """Handle admin Telegram updates independently from the market scan."""
    log.info("Admin command listener started")
    while True:
        try:
            admin.poll_admin()
        except Exception:
            log.exception("Admin command listener failed")
            time.sleep(2)


def main():
    if os.getenv("ADMIN_BOT_TOKEN") and os.getenv("ADMIN_USER_ID"):
        threading.Thread(target=admin_poll_loop, name="admin-poll", daemon=True).start()
    if not BOT_TOKEN or not CHAT_ID:
        log.warning("Set BOT_TOKEN and CHAT_ID in hosting environment variables.")
    if not os.getenv("ADMIN_BOT_TOKEN") or not os.getenv("ADMIN_USER_ID"):
        log.warning("Admin dashboard disabled: set ADMIN_BOT_TOKEN and ADMIN_USER_ID.")
    log.info("Starting dual-strategy scanner; max symbols=%s", MAX_SYMBOLS)
    while True:
        started = time.time()
        try:
            try:
                admin.monitor(current_price)
            except Exception:
                log.exception("Admin results subsystem failed; continuing market scan")
            symbols = universe()
            log.info("Scanning %d active USDT perpetual symbols", len(symbols))
            found = []
            with ThreadPoolExecutor(max_workers=8) as pool:
                futures = [pool.submit(scan_symbol, sym) for sym in symbols]
                for future in as_completed(futures):
                    found.extend(future.result())
            now_ts = time.time()
            for name, signal in found:
                key = (name, signal["symbol"], signal["side"])
                if now_ts - last_sent.get(key, 0) < 30 * 60:
                    continue
                try:
                    if send_telegram(format_signal(name, signal)):
                        last_sent[key] = now_ts
                        if admin.enabled():
                            opened, reason = admin.open_trade(name, signal)
                            if not opened:
                                log.info("No simulated position for %s: %s", signal["symbol"], reason)
                        log.info("Sent %s %s %s", name, signal["symbol"], signal["side"])
                except Exception:
                    log.exception("Signal handling failed for %s", signal["symbol"])
        except Exception:
            log.exception("Scan cycle failed")
        time.sleep(max(1, SCAN_INTERVAL - (time.time() - started)))


if __name__ == "__main__":
    main()
