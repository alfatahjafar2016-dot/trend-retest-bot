"""Paper portfolio and admin Telegram dashboard for signal outcomes."""
import json
import csv
import io
import logging
import os
import sqlite3
import time
from datetime import datetime, timezone

import requests

log = logging.getLogger("trend-retest-admin")
ADMIN_TOKEN = os.getenv("ADMIN_BOT_TOKEN", "").strip()
ADMIN_USER_ID = os.getenv("ADMIN_USER_ID", "").strip()
DB_PATH = os.getenv("RESULTS_DB_PATH", os.path.join(os.path.dirname(__file__), "results.sqlite3"))
START_BALANCE = 200.0
MARGIN_PER_TRADE = 50.0
LEVERAGE = 10
NOTIONAL = MARGIN_PER_TRADE * LEVERAGE
MAX_OPEN = 10
ROUND_TRIP_COST_PCT = 0.14
MAX_AGE_SECONDS = 30 * 60
api = requests.Session()


class ClosingConnection(sqlite3.Connection):
    def __exit__(self, exc_type, exc, tb):
        try:
            return super().__exit__(exc_type, exc, tb)
        finally:
            self.close()


def connect():
    db = sqlite3.connect(DB_PATH, timeout=20, factory=ClosingConnection)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS trades (
        id INTEGER PRIMARY KEY AUTOINCREMENT, strategy TEXT NOT NULL,
        symbol TEXT NOT NULL, side TEXT NOT NULL, entry REAL NOT NULL,
        stop REAL NOT NULL, target REAL NOT NULL, opened_at REAL NOT NULL,
        closed_at REAL, exit_price REAL, pnl REAL, status TEXT NOT NULL,
        margin REAL NOT NULL, notional REAL NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY, value TEXT NOT NULL)""")
    db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('enabled','1')")
    db.commit()
    return db


def enabled():
    with connect() as db:
        row = db.execute("SELECT value FROM settings WHERE key='enabled'").fetchone()
        return bool(row and row["value"] == "1")


def set_enabled(value):
    with connect() as db:
        db.execute("UPDATE settings SET value=? WHERE key='enabled'", ("1" if value else "0",))
        db.commit()


def open_trade(strategy, signal):
    with connect() as db:
        count = db.execute("SELECT COUNT(*) n FROM trades WHERE status='OPEN'").fetchone()["n"]
        if count >= MAX_OPEN:
            return False, "بلغت المحفظة الحد الأقصى للصفقات المفتوحة."
        used = db.execute("SELECT COALESCE(SUM(margin),0) m FROM trades WHERE status='OPEN'").fetchone()["m"]
        realized = db.execute("SELECT COALESCE(SUM(pnl),0) p FROM trades WHERE status!='OPEN'").fetchone()["p"]
        if START_BALANCE + realized - used < MARGIN_PER_TRADE:
            return False, "الهامش المتاح لا يكفي."
        db.execute("""INSERT INTO trades(strategy,symbol,side,entry,stop,target,opened_at,status,margin,notional)
                      VALUES(?,?,?,?,?,?,?,?,?,?)""",
                   (strategy, signal["symbol"], signal["side"], float(signal["entry"]),
                    float(signal["stop"]), float((signal.get("targets") or [signal["entry"]])[0]),
                    time.time(), "OPEN", MARGIN_PER_TRADE, NOTIONAL))
        db.commit()
    return True, "opened"


def close_trade(db, trade, price, status):
    move = (price - trade["entry"]) / trade["entry"] if trade["side"] == "LONG" else (trade["entry"] - price) / trade["entry"]
    pnl = trade["notional"] * move - trade["notional"] * ROUND_TRIP_COST_PCT / 100.0
    db.execute("UPDATE trades SET status=?,closed_at=?,exit_price=?,pnl=? WHERE id=?",
               (status, time.time(), price, pnl, trade["id"]))


def monitor(get_price):
    with connect() as db:
        rows = db.execute("SELECT * FROM trades WHERE status='OPEN'").fetchall()
        for trade in rows:
            try:
                price = float(get_price(trade["symbol"]))
                age = time.time() - trade["opened_at"]
                if trade["side"] == "LONG":
                    hit_stop, hit_target = price <= trade["stop"], price >= trade["target"]
                else:
                    hit_stop, hit_target = price >= trade["stop"], price <= trade["target"]
                if hit_stop:
                    close_trade(db, trade, price, "LOSS")
                elif hit_target:
                    close_trade(db, trade, price, "WIN")
                elif age >= MAX_AGE_SECONDS:
                    move = (price - trade["entry"]) / trade["entry"] if trade["side"] == "LONG" else (trade["entry"] - price) / trade["entry"]
                    estimated_pnl = trade["notional"] * move - trade["notional"] * ROUND_TRIP_COST_PCT / 100.0
                    close_trade(db, trade, price, "TIME_WIN" if estimated_pnl >= 0 else "TIME_LOSS")
            except Exception:
                log.exception("Could not monitor %s", trade["symbol"])
        db.commit()


def stats():
    with connect() as db:
        rows = db.execute("SELECT status, COUNT(*) n, COALESCE(SUM(pnl),0) pnl FROM trades GROUP BY status").fetchall()
        by_strategy = db.execute("""SELECT strategy, COUNT(*) total,
            SUM(CASE WHEN status IN ('WIN','TIME_WIN') THEN 1 ELSE 0 END) wins,
            SUM(CASE WHEN status IN ('LOSS','TIME_LOSS') THEN 1 ELSE 0 END) losses,
            COALESCE(SUM(pnl),0) pnl FROM trades WHERE status!='OPEN' GROUP BY strategy""").fetchall()
        opened = db.execute("SELECT COUNT(*) n FROM trades WHERE status='OPEN'").fetchone()["n"]
        realized = db.execute("SELECT COALESCE(SUM(pnl),0) p FROM trades WHERE status!='OPEN'").fetchone()["p"]
        closed = db.execute("SELECT COUNT(*) n FROM trades WHERE status!='OPEN'").fetchone()["n"]
        wins = db.execute("SELECT COUNT(*) n FROM trades WHERE status IN ('WIN','TIME_WIN')").fetchone()["n"]
        return {"opened": opened, "realized": realized, "closed": closed, "wins": wins,
                "rows": rows, "by_strategy": by_strategy}


def wallet_text():
    s = stats()
    with connect() as db:
        used = db.execute("SELECT COALESCE(SUM(margin),0) m FROM trades WHERE status='OPEN'").fetchone()["m"]
    available = START_BALANCE + s["realized"] - used
    return ("💼 المحفظة الافتراضية\n"
            f"رأس المال الابتدائي: {START_BALANCE:.2f} USDT\n"
            f"الهامش المحجوز: {used:.2f} USDT\n"
            f"الرصيد المتاح: {available:.2f} USDT\n"
            f"الربح/الخسارة المحققة: {s['realized']:+.2f} USDT\n"
            f"الصفقات المفتوحة: {s['opened']}/{MAX_OPEN}\n"
            f"الهامش لكل صفقة: {MARGIN_PER_TRADE:.2f} USDT | الرافعة: {LEVERAGE}x\n"
            f"حجم الصفقة: {NOTIONAL:.2f} USDT")


def results_text():
    s = stats()
    lines = ["📊 نتائج الاستراتيجيات", f"الصفقات المكتملة: {s['closed']}",
             f"الرابحة: {s['wins']}", f"الخاسرة: {sum(r['n'] for r in s['rows'] if r['status'] in ('LOSS', 'TIME_LOSS'))}",
             f"الصافي المحقق: {s['realized']:+.2f} USDT", ""]
    for r in s["by_strategy"]:
        total = r["total"] or 0
        rate = (r["wins"] or 0) / total * 100 if total else 0
        lines.append(f"{r['strategy']}: {total} | ربح {r['wins'] or 0} | خسارة {r['losses'] or 0} | نجاح {rate:.1f}% | صافي {r['pnl']:+.2f}")
    return "\n".join(lines)


def admin_keyboard():
    return {"keyboard": [
        [{"text": "📊 الإحصائيات"}, {"text": "💰 المحفظة"}],
        [{"text": "🟢 الصفقات الرابحة"}, {"text": "🔴 الصفقات الخاسرة"}],
        [{"text": "▶️ تشغيل التوصيات"}, {"text": "⏸ إيقاف التوصيات"}],
        [{"text": "📥 تصدير تقرير الصفقات"}],
        [{"text": "🧹 تصفير بيانات البوت"}],
    ], "resize_keyboard": True, "is_persistent": True}


def send(chat_id, message):
    if not ADMIN_TOKEN:
        return
    r = api.post(f"https://api.telegram.org/bot{ADMIN_TOKEN}/sendMessage",
                 json={"chat_id": chat_id, "text": message,
                       "reply_markup": admin_keyboard()},
                 timeout=15)
    r.raise_for_status()


def send_trade_report(chat_id):
    if not ADMIN_TOKEN:
        return
    with connect() as db:
        rows = db.execute("""SELECT id,strategy,symbol,side,entry,stop,target,opened_at,
                             closed_at,exit_price,pnl,status,margin,notional
                             FROM trades ORDER BY opened_at""").fetchall()
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["id", "strategy", "symbol", "side", "entry", "stop", "target",
                     "opened_at_utc", "closed_at_utc", "exit_price", "net_pnl",
                     "status", "margin", "notional"])
    for row in rows:
        values = dict(row)
        for key in ("opened_at", "closed_at"):
            if values[key] is not None:
                values[key] = datetime.fromtimestamp(values[key], timezone.utc).isoformat()
        writer.writerow([values.get(k) for k in
                         ("id", "strategy", "symbol", "side", "entry", "stop", "target",
                          "opened_at", "closed_at", "exit_price", "pnl", "status",
                          "margin", "notional")])
    payload = output.getvalue().encode("utf-8-sig")
    response = api.post(
        f"https://api.telegram.org/bot{ADMIN_TOKEN}/sendDocument",
        data={"chat_id": chat_id, "caption": "تقرير صفقات بوت الارتداد"},
        files={"document": ("trend_retest_trades.csv", payload, "text/csv")},
        timeout=30,
    )
    response.raise_for_status()


def reset_trades():
    with connect() as db:
        db.execute("DELETE FROM trades")
        db.commit()


RESET_CONFIRMATIONS = set()


def handle_update(update):
    message = update.get("message") or {}
    chat = message.get("chat") or {}
    user = message.get("from") or {}
    chat_id = chat.get("id")
    if not chat_id or not ADMIN_USER_ID or str(user.get("id")) != ADMIN_USER_ID:
        return
    command = (message.get("text") or "").strip()

    if command in ("/start", "ابدأ"):
        send(chat_id, "لوحة إدارة بوت الارتداد جاهزة.")
    elif command in ("الإحصائيات", "📊 الإحصائيات", "/stats"):
        send(chat_id, results_text())
    elif command in ("المحفظة", "💰 المحفظة", "/wallet"):
        send(chat_id, wallet_text())
    elif command in ("الصفقات المفتوحة", "/open"):
        with connect() as db:
            rows = db.execute("SELECT strategy,symbol,side,entry FROM trades WHERE status='OPEN' ORDER BY opened_at").fetchall()
        send(chat_id, "الصفقات المفتوحة:\n" + ("\n".join(
            f"{r['strategy']} | {r['symbol']} {r['side']} | دخول {r['entry']:.8g}"
            for r in rows) if rows else "لا توجد صفقات مفتوحة."))
    elif command in ("الصفقات الرابحة", "🟢 الصفقات الرابحة", "/wins",
                     "الصفقات الخاسرة", "🔴 الصفقات الخاسرة", "/losses"):
        is_win = command in ("الصفقات الرابحة", "🟢 الصفقات الرابحة", "/wins")
        statuses = ("WIN", "TIME_WIN") if is_win else ("LOSS", "TIME_LOSS")
        with connect() as db:
            rows = db.execute("""SELECT strategy,symbol,side,pnl,status FROM trades
                                 WHERE status IN (?,?) ORDER BY closed_at DESC LIMIT 50""",
                              statuses).fetchall()
        title = "🟢 الصفقات الرابحة:" if is_win else "🔴 الصفقات الخاسرة:"
        send(chat_id, title + "\n" + ("\n".join(
            f"{r['symbol']} {r['side']} | {r['strategy']} | {r['pnl']:+.2f} USDT | {r['status']}"
            for r in rows) if rows else "لا توجد نتائج بعد."))
    elif command in ("إيقاف التوصيات", "⏸ إيقاف التوصيات", "/pause"):
        set_enabled(False)
        send(chat_id, "تم إيقاف تسجيل التوصيات في محفظة النتائج. يستمر فحص السوق وإرسال التنبيهات.")
    elif command in ("تشغيل التوصيات", "▶️ تشغيل التوصيات", "/resume"):
        set_enabled(True)
        send(chat_id, "تم تشغيل تسجيل التوصيات في محفظة النتائج.")
    elif command in ("تصدير تقرير الصفقات", "📥 تصدير تقرير الصفقات", "/export"):
        send_trade_report(chat_id)
    elif command in ("تصفير بيانات البوت", "🧹 تصفير بيانات البوت"):
        RESET_CONFIRMATIONS.add(str(chat_id))
        send(chat_id, "⚠️ سيؤدي التصفير إلى حذف جميع الصفقات المفتوحة والمغلقة من سجل بوت الإدارة وإعادة الإحصائيات إلى الصفر. إعدادات الاستراتيجية وتشغيل الفحص لن تتغير.\nإذا كنت متأكداً أرسل: تأكيد تصفير البيانات")
    elif command == "تأكيد تصفير البيانات":
        if str(chat_id) not in RESET_CONFIRMATIONS:
            send(chat_id, "لا يوجد طلب تصفير معلّق.")
            return
        RESET_CONFIRMATIONS.discard(str(chat_id))
        reset_trades()
        send(chat_id, "تم تصفير سجل نتائج بوت الارتداد. المحفظة تبدأ من 200 USDT والإحصائيات من الصفر. إعدادات الاستراتيجية لم تتغير.")
    elif command in ("إلغاء التصفير", "إلغاء"):
        RESET_CONFIRMATIONS.discard(str(chat_id))
        send(chat_id, "تم إلغاء التصفير.")

def poll_admin():
    if not ADMIN_TOKEN or not ADMIN_USER_ID:
        return
    try:
        with connect() as db:
            row = db.execute("SELECT value FROM settings WHERE key='offset'").fetchone()
            offset = int(row["value"]) if row else 0
        r = api.get(f"https://api.telegram.org/bot{ADMIN_TOKEN}/getUpdates",
                    params={"offset": offset, "timeout": 1}, timeout=4)
        r.raise_for_status()
        for update in r.json().get("result", []):
            handle_update(update)
            offset = max(offset, update["update_id"] + 1)
        with connect() as db:
            db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('offset',?)", (str(offset),))
            db.commit()
    except Exception:
        log.exception("Admin bot polling failed")
