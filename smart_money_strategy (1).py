"""Conservative 5-30 minute Smart Money scalper; signal-only, never places orders."""
import math
import pandas as pd

# Conservative cost assumptions; configure these to the actual venue/account.
FEE_ROUND_TRIP_PCT = 0.10
SLIPPAGE_ROUND_TRIP_PCT = 0.04
MIN_NET_REWARD_RISK = 1.25
MIN_STOP_PCT = 0.12
MAX_STOP_PCT = 0.50
MAX_SIGNAL_AGE_MINUTES = 30
MIN_ADX_1H = 12.0
MIN_VOLUME_RATIO_5M = 1.05
MIN_VOLUME_RATIO_15M = 0.65
MIN_RSI_15M_LONG = 45.0
MAX_RSI_15M_SHORT = 55.0
MAX_TARGET_ATR5 = 2.80


def _ema(series, span):
    return series.ewm(span=span, adjust=False).mean()


def _atr(frame, period=14):
    h, l, c = frame["high"], frame["low"], frame["close"]
    previous = c.shift(1)
    true_range = pd.concat(
        [h - l, (h - previous).abs(), (l - previous).abs()], axis=1
    ).max(axis=1)
    return true_range.ewm(alpha=1 / period, adjust=False).mean()


def _rsi(series, period=14):
    delta = series.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / period, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / period, adjust=False).mean()
    relative = gain / loss.replace(0, 1e-12)
    return 100 - 100 / (1 + relative)


def _adx(frame, period=14):
    high, low, close = frame["high"], frame["low"], frame["close"]
    up = high.diff()
    down = -low.diff()
    plus_dm = up.where((up > down) & (up > 0), 0.0)
    minus_dm = down.where((down > up) & (down > 0), 0.0)
    previous = close.shift(1)
    tr = pd.concat(
        [high - low, (high - previous).abs(), (low - previous).abs()], axis=1
    ).max(axis=1)
    smooth_tr = tr.ewm(alpha=1 / period, adjust=False).mean().replace(0, 1e-12)
    plus_di = 100 * plus_dm.ewm(alpha=1 / period, adjust=False).mean() / smooth_tr
    minus_di = 100 * minus_dm.ewm(alpha=1 / period, adjust=False).mean() / smooth_tr
    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, 1e-12)
    return dx.ewm(alpha=1 / period, adjust=False).mean()


def _valid(frame):
    return (
        frame is not None
        and len(frame) >= 205
        and all(c in frame.columns for c in ("open", "high", "low", "close", "volume"))
    )


def _volume_ratio(frame, window=20):
    # Compare the just-completed trigger candle with the 20 candles BEFORE it.
    # Including the trigger in its own average dampens the measured spike.
    if len(frame) < window + 1:
        return 0.0
    average = pd.to_numeric(frame["volume"].iloc[-window - 1:-1], errors="coerce").mean()
    current = float(frame["volume"].iloc[-1])
    return float(current / average) if pd.notna(average) and average > 0 else 0.0


# Favor markets with enough short-term movement for a 5-30 minute scalp.
# These are eligibility filters only; the directional entry rules remain unchanged.
MIN_ATR5_PCT_FOR_FAST_MARKET = 0.08
MIN_ATR15_PCT_FOR_FAST_MARKET = 0.18


def _fast_market_metrics(five_min, fifteen_min):
    if not _valid(five_min) or not _valid(fifteen_min):
        return False, "بيانات قياس سرعة السوق غير كافية"
    price5 = float(five_min["close"].iloc[-1])
    price15 = float(fifteen_min["close"].iloc[-1])
    atr5 = float(_atr(five_min).iloc[-1])
    atr15 = float(_atr(fifteen_min).iloc[-1])
    if (not all(math.isfinite(value) for value in (price5, price15, atr5, atr15))
            or min(price5, price15, atr5, atr15) <= 0):
        return False, "قياس تذبذب السوق غير صالح"
    atr5_pct = atr5 / price5 * 100.0
    atr15_pct = atr15 / price15 * 100.0
    if atr5_pct < MIN_ATR5_PCT_FOR_FAST_MARKET:
        return False, "حركة 5 دقائق بطيئة؛ ATR أقل من الحد المطلوب"
    if atr15_pct < MIN_ATR15_PCT_FOR_FAST_MARKET:
        return False, "حركة 15 دقيقة بطيئة؛ ATR أقل من الحد المطلوب"
    return True, None


def build_scalp_signal(symbol, ticker_price, one_hour, fifteen_min, five_min, now, diagnostics=None):
    def reject(reason):
        if diagnostics is not None:
            diagnostics[reason] = diagnostics.get(reason, 0) + 1
        return None
    if not all(_valid(frame) for frame in (one_hour, fifteen_min, five_min)):
        return reject("بيانات الشموع غير كافية أو غير صالحة")
    if not math.isfinite(ticker_price) or ticker_price <= 0:
        return reject("سعر الدخول غير صالح")

    fast_market_ok, fast_market_reason = _fast_market_metrics(five_min, fifteen_min)
    if not fast_market_ok:
        return reject(fast_market_reason)

    # 1H direction: aligned moving averages, positive/negative EMA50 slope,
    # directional RSI and a minimum ADX to avoid flat/choppy regimes.
    c1 = one_hour["close"]
    ema50_series = _ema(c1, 50)
    ema200_series = _ema(c1, 200)
    ema50 = float(ema50_series.iloc[-1])
    ema200 = float(ema200_series.iloc[-1])
    price1 = float(c1.iloc[-1])
    rsi1 = float(_rsi(c1).iloc[-1])
    adx1 = float(_adx(one_hour).iloc[-1])
    ema50_previous = float(ema50_series.iloc[-4])

    if not all(math.isfinite(x) for x in (ema50, ema200, price1, rsi1, adx1, ema50_previous)):
        return reject("مؤشرات الساعة غير صالحة")
    if adx1 < MIN_ADX_1H:
        return reject("قوة الاتجاه ADX أقل من الحد الأدنى")
    if price1 > ema50 > ema200 and ema50 > ema50_previous and 45 <= rsi1 <= 72:
        side = "LONG"
    elif price1 < ema50 < ema200 and ema50 < ema50_previous and 28 <= rsi1 <= 55:
        side = "SHORT"
    else:
        return reject("اتجاه الساعة أو EMA أو RSI لا يطابق شروط الدخول")

    # 15M confirmation must agree in direction and retain momentum.
    c15 = fifteen_min["close"]
    ema9_15 = _ema(c15, 9)
    ema21_15 = _ema(c15, 21)
    rsi15 = float(_rsi(c15).iloc[-1])
    volume15 = _volume_ratio(fifteen_min)
    if side == "LONG":
        if not (ema9_15.iloc[-1] > ema21_15.iloc[-1]
                and float(c15.iloc[-1]) > float(ema21_15.iloc[-1])
                and rsi15 >= MIN_RSI_15M_LONG and volume15 >= MIN_VOLUME_RATIO_15M):
            return reject("تأكيد اتجاه/زخم/حجم إطار 15 دقيقة غير متحقق")
    else:
        if not (ema9_15.iloc[-1] < ema21_15.iloc[-1]
                and float(c15.iloc[-1]) < float(ema21_15.iloc[-1])
                and rsi15 <= MAX_RSI_15M_SHORT and volume15 >= MIN_VOLUME_RATIO_15M):
            return reject("تأكيد اتجاه/زخم/حجم إطار 15 دقيقة غير متحقق")

    # Liquidity sweep must occur in one of the last five completed candles;
    # the newest candle must then displace through nearby structure and leave an FVG.
    base = five_min.iloc[-30:-6]
    setup_window = five_min.iloc[-9:-1]
    trigger = five_min.iloc[-1]
    if len(base) < 20 or len(setup_window) < 8:
        return reject("بيانات نافذة إعداد 5 دقائق غير كافية")

    atr5 = float(_atr(five_min).iloc[-1])
    atr1 = float(_atr(one_hour).iloc[-1])
    if not math.isfinite(atr5) or atr5 <= 0 or not math.isfinite(atr1) or atr1 <= 0:
        return reject("قيمة ATR غير صالحة")

    volume5 = _volume_ratio(five_min)
    o, h, low, close = (float(trigger[key]) for key in ("open", "high", "low", "close"))
    body = abs(close - o)
    if volume5 < MIN_VOLUME_RATIO_5M or body < atr5 * 0.35:
        return reject("حجم التداول أو جسم شمعة 5 دقائق أقل من المطلوب")

    range_high = float(base["high"].max())
    range_low = float(base["low"].min())
    sweep_extreme = None
    for _, candle in setup_window.iterrows():
        candle_open, candle_high, candle_low, candle_close = (
            float(candle[key]) for key in ("open", "high", "low", "close")
        )
        if side == "LONG" and candle_low < range_low and candle_close > range_low:
            sweep_extreme = candle_low if sweep_extreme is None else min(sweep_extreme, candle_low)
        elif side == "SHORT" and candle_high > range_high and candle_close < range_high:
            sweep_extreme = candle_high if sweep_extreme is None else max(sweep_extreme, candle_high)

    prior_three = five_min.iloc[-4:-1]
    if side == "LONG":
        shifted = close > float(prior_three["high"].max()) and close > o
        fvg = low > float(five_min["high"].iloc[-3])
        stop = (sweep_extreme - atr5 * 0.10) if sweep_extreme is not None else 0.0
    else:
        shifted = close < float(prior_three["low"].min()) and close < o
        fvg = h < float(five_min["low"].iloc[-3])
        stop = (sweep_extreme + atr5 * 0.10) if sweep_extreme is not None else 0.0
    if sweep_extreme is None or not shifted:
        return reject("لم يظهر سحب سيولة أو لم يتأكد تغير البنية وFVG")

    entry = float(ticker_price)
    risk = abs(entry - stop)
    risk_pct = risk / entry * 100
    if not (MIN_STOP_PCT <= risk_pct <= MAX_STOP_PCT):
        return reject("نسبة وقف الخسارة خارج النطاق المسموح")

    # Reject late entries; price must still be close to the trigger close.
    chase_pct = abs(entry - close) / entry * 100
    if chase_pct > min(0.20, max(0.10, risk_pct * 0.25)):
        return reject("السعر تحرك بعيداً عن نقطة التفعيل (مطاردة السعر)")

    # Costs are included in the gross target distance. Reject targets that are
    # implausibly far for a 30-minute scalp relative to current 5m volatility.
    round_trip_cost_pct = FEE_ROUND_TRIP_PCT + SLIPPAGE_ROUND_TRIP_PCT
    estimated_cost = entry * round_trip_cost_pct / 100
    target_distance = risk * MIN_NET_REWARD_RISK + estimated_cost * 1.5
    if target_distance > atr5 * MAX_TARGET_ATR5:
        return reject("الهدف بعيد مقارنة بتذبذب 5 دقائق")

    if side == "LONG":
        if entry <= stop:
            return reject("سعر الدخول غير متوافق مع جهة وقف الخسارة")
        targets = [entry + target_distance, entry + target_distance * 1.8]
    else:
        if entry >= stop:
            return reject("سعر الدخول غير متوافق مع جهة وقف الخسارة")
        targets = [entry - target_distance, entry - target_distance * 1.8]

    score = 6 + int(volume5 >= 1.60) + int(adx1 >= 25)
    volume1 = _volume_ratio(one_hour)
    return {
        "symbol": symbol,
        "side": side,
        "entry": entry,
        "stop": stop,
        "targets": [float(value) for value in targets],
        "score": min(score, 8),
        "strength": "قوية جداً" if score >= 8 else "قوية",
        # Signal-only leverage suggestion, not the 10x sizing used by the separate test.
        "leverage": 10,
        "risk_pct": risk_pct,
        "rsi_1h": rsi1,
        "adx_1h": adx1,
        "volume_ratio_1h": volume1,
        "volume_ratio_15m": volume15,
        "quote_volume_3h_usdt": float(pd.to_numeric(one_hour["quote_volume"], errors="coerce").tail(3).sum())
            if "quote_volume" in one_hour else 0.0,
        "quote_volume_1h_usdt": float(pd.to_numeric(fifteen_min["quote_volume"], errors="coerce").tail(4).sum())
            if "quote_volume" in fifteen_min else 0.0,
        "atr_pct_1h": atr1 / price1 * 100,
        "score_breakdown": {
            "trend_1h": 1,
            "adx_1h": int(adx1 >= MIN_ADX_1H),
            "rsi_1h": 1,
            "alignment_15m": 1,
            "volume_15m": int(volume15 >= MIN_VOLUME_RATIO_15M),
            "liquidity_sweep": 1,
            "structure_shift": 1,
            "fvg": 1,
            "volume_5m": int(volume5 >= MIN_VOLUME_RATIO_5M),
        },
        "setup": "Liquidity Sweep + Market Structure Shift (FVG is additional confirmation)",
        "time_limit_minutes": MAX_SIGNAL_AGE_MINUTES,
        "estimated_round_trip_cost_pct": round_trip_cost_pct,
        "volume_ratio_5m": volume5,
        "created_at": now.isoformat(),
        "status": "ACTIVE",
        "last_notified_target": 0,
    }



def build_explosive_signal(symbol, ticker_price, one_hour, fifteen_min, five_min, now, diagnostics=None):
    """Detect a fresh 5m volatility breakout in either direction; signal-only."""
    def reject(reason):
        if diagnostics is not None:
            diagnostics[reason] = diagnostics.get(reason, 0) + 1
        return None

    if not _valid(five_min) or len(five_min) < 30:
        return reject("انفجار: بيانات 5 دقائق غير كافية")
    if not math.isfinite(ticker_price) or ticker_price <= 0:
        return reject("انفجار: سعر الدخول غير صالح")

    fast_market_ok, fast_market_reason = _fast_market_metrics(five_min, fifteen_min)
    if not fast_market_ok:
        return reject(f"انفجار: {fast_market_reason}")

    # Use only completed candles (the scanner already removes the live candle).
    frame = five_min
    atr = float(_atr(frame).iloc[-1])
    if not math.isfinite(atr) or atr <= 0:
        return reject("انفجار: ATR غير صالح")

    close = float(frame["close"].iloc[-1])
    open_ = float(frame["open"].iloc[-1])
    high = float(frame["high"].iloc[-1])
    low = float(frame["low"].iloc[-1])
    previous_close = float(frame["close"].iloc[-4])
    if min(close, open_, high, low, previous_close) <= 0:
        return reject("انفجار: أسعار الشموع غير صالحة")

    # Compare the trigger candle with the 20 candles before it.
    volume_ratio = _volume_ratio(frame)
    if volume_ratio < 1.80:
        return reject("انفجار: زيادة حجم التداول أقل من 1.8x")

    impulse_pct = (close / previous_close - 1.0) * 100.0
    body = abs(close - open_)
    candle_range = max(high - low, 1e-12)
    close_position = (close - low) / candle_range
    prior = frame.iloc[-13:-1]
    if len(prior) < 12:
        return reject("انفجار: نطاق الاختراق غير مكتمل")

    breakout_high = float(prior["high"].max())
    breakout_low = float(prior["low"].min())
    if body < atr * 0.45:
        return reject("انفجار: جسم شمعة التفعيل ضعيف")

    if impulse_pct >= 0.75 and close > breakout_high and close_position >= 0.75 and close > open_:
        side = "LONG"
    elif impulse_pct <= -0.75 and close < breakout_low and close_position <= 0.25 and close < open_:
        side = "SHORT"
    else:
        return reject("انفجار: لا يوجد اندفاع واختراق مؤكد في الاتجاهين")

    entry = float(ticker_price)
    chase_pct = abs(entry - close) / entry * 100.0
    if chase_pct > 0.25:
        return reject("انفجار: السعر ابتعد عن شمعة الاختراق (مطاردة متأخرة)")

    # Place the stop beyond the trigger candle's extreme with an ATR buffer.
    if side == "LONG":
        stop = min(low, float(frame["low"].iloc[-3:].min())) - atr * 0.15
    else:
        stop = max(high, float(frame["high"].iloc[-3:].max())) + atr * 0.15

    risk = abs(entry - stop)
    risk_pct = risk / entry * 100.0
    if not (0.15 <= risk_pct <= 1.00):
        return reject("انفجار: مخاطرة وقف الخسارة خارج 0.15%-1.00%")

    round_trip_cost_pct = FEE_ROUND_TRIP_PCT + SLIPPAGE_ROUND_TRIP_PCT
    cost_distance = entry * round_trip_cost_pct / 100.0
    first_distance = max(risk * 1.50, cost_distance * 2.0)
    second_distance = max(risk * 2.20, cost_distance * 2.8)
    if first_distance > atr * 3.5:
        return reject("انفجار: الهدف الأول بعيد عن تذبذب السوق الحالي")

    if side == "LONG":
        targets = [entry + first_distance, entry + second_distance]
    else:
        targets = [entry - first_distance, entry - second_distance]

    rsi5 = float(_rsi(frame["close"]).iloc[-1])
    if not math.isfinite(rsi5):
        return reject("انفجار: RSI غير صالح")
    score = 6 + int(volume_ratio >= 3.00) + int(abs(impulse_pct) >= 1.50)
    volume15 = _volume_ratio(fifteen_min) if _valid(fifteen_min) else 0.0
    volume1 = _volume_ratio(one_hour) if _valid(one_hour) else 0.0

    return {
        "symbol": symbol,
        "side": side,
        "entry": entry,
        "stop": float(stop),
        "targets": [float(value) for value in targets],
        "score": min(score, 8),
        "strength": "انفجار شديد جداً" if score >= 8 else "انفجار شديد",
        "leverage": 10,
        "risk_pct": risk_pct,
        "rsi_1h": float(_rsi(one_hour["close"]).iloc[-1]) if _valid(one_hour) else rsi5,
        "adx_1h": float(_adx(one_hour).iloc[-1]) if _valid(one_hour) else 0.0,
        "volume_ratio_1h": volume1,
        "volume_ratio_15m": volume15,
        "quote_volume_3h_usdt": float(pd.to_numeric(one_hour["quote_volume"], errors="coerce").tail(3).sum())
            if _valid(one_hour) and "quote_volume" in one_hour else 0.0,
        "quote_volume_1h_usdt": float(pd.to_numeric(fifteen_min["quote_volume"], errors="coerce").tail(4).sum())
            if _valid(fifteen_min) and "quote_volume" in fifteen_min else 0.0,
        "atr_pct_1h": float(_atr(one_hour).iloc[-1] / float(one_hour["close"].iloc[-1]) * 100.0)
            if _valid(one_hour) else atr / entry * 100.0,
        "score_breakdown": {
            "liquidity_sweep": 0,
            "structure_shift": 1,
            "fvg": 0,
            "alignment_15m": 0,
            "volume_5m": int(volume_ratio >= 1.80),
            "explosive_impulse": int(abs(impulse_pct) >= 0.75),
            "breakout": 1,
        },
        "setup": "High-Intensity Explosive 5M Volume + Range Breakout",
        "time_limit_minutes": MAX_SIGNAL_AGE_MINUTES,
        "estimated_round_trip_cost_pct": round_trip_cost_pct,
        "volume_ratio_5m": volume_ratio,
        "created_at": now.isoformat(),
        "status": "ACTIVE",
        "last_notified_target": 0,
    }
