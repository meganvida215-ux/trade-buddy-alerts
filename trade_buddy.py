import os
import requests
from datetime import datetime, timezone

BINANCE_KLINES_URL = "https://api.binance.com/api/v3/klines"
TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

SYMBOL = os.getenv("SYMBOL", "BTCUSDT")
DISPLAY_PAIR = os.getenv("DISPLAY_PAIR", "BTC/USD")
INTERVAL = "30m"
REQUIRE_POC_GATE = os.getenv("REQUIRE_POC_GATE", "true").lower() == "true"


def fetch_klines(symbol: str = SYMBOL, interval: str = INTERVAL, limit: int = 120):
    resp = requests.get(
        BINANCE_KLINES_URL,
        params={"symbol": symbol, "interval": interval, "limit": limit},
        timeout=15,
    )
    resp.raise_for_status()
    raw = resp.json()
    candles = []
    for k in raw:
        candles.append({
            "open_time": int(k[0]),
            "open": float(k[1]),
            "high": float(k[2]),
            "low": float(k[3]),
            "close": float(k[4]),
            "volume": float(k[5]),
            "close_time": int(k[6]),
        })
    return candles


def ema(values, period: int):
    k = 2 / (period + 1)
    result = [values[0]]
    for v in values[1:]:
        result.append(v * k + result[-1] * (1 - k))
    return result


def rsi(closes, period: int = 14):
    gains, losses = [], []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def atr(candles, period: int = 14):
    trs = []
    for i in range(1, len(candles)):
        h, l, prev_c = candles[i]["high"], candles[i]["low"], candles[i - 1]["close"]
        trs.append(max(h - l, abs(h - prev_c), abs(l - prev_c)))
    return sum(trs[-period:]) / period


def compute_poc(candles, bins: int = 40):
    """Dynamic volume-profile POC (highest-volume price bin over the given candles)."""
    low_min = min(c["low"] for c in candles)
    high_max = max(c["high"] for c in candles)
    if high_max <= low_min:
        return candles[-1]["close"]

    step = (high_max - low_min) / bins
    bucket_vol = [0.0] * bins

    for c in candles:
        c_low, c_high, vol = c["low"], c["high"], c["volume"]
        start_idx = max(0, min(bins - 1, int((c_low - low_min) / step)))
        end_idx = max(0, min(bins - 1, int((c_high - low_min) / step)))
        span = max(1, end_idx - start_idx + 1)
        share = vol / span
        for idx in range(start_idx, end_idx + 1):
            bucket_vol[idx] += share

    poc_idx = max(range(bins), key=lambda i: bucket_vol[i])
    return low_min + (poc_idx + 0.5) * step


def detect_reversal_signal(closed_candles):
    closes = [c["close"] for c in closed_candles]
    ema9 = ema(closes, 9)
    ema21 = ema(closes, 21)
    rsi14 = rsi(closes, 14)
    atr14 = atr(closed_candles, 14)

    curr = closed_candles[-1]
    prev = closed_candles[-2]
    price = curr["close"]

    # Rolling 24h (48 x 30m) + Daily UTC session POC (both move dynamically)
    rolling_poc = compute_poc(closed_candles[-48:], bins=40)
    today_start_ms = int(
        datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000
    )
    today_candles = [c for c in closed_candles if c["open_time"] >= today_start_ms] or closed_candles[-16:]
    daily_poc = compute_poc(today_candles, bins=32)

    # Prior trend leg strength over last 6 closed 30m bars
    move_6 = closes[-1] - closes[-7]
    strong_uptrend_leg = move_6 > atr14 * 1.8 and ema9[-2] > ema21[-2]
    strong_downtrend_leg = move_6 < -atr14 * 1.8 and ema9[-2] < ema21[-2]

    # Closed reversal candles
    bearish_reversal = (
        strong_uptrend_leg
        and curr["close"] < curr["open"]
        and curr["close"] < prev["low"]
        and rsi14 >= 55
    )
    bullish_reversal = (
        strong_downtrend_leg
        and curr["close"] > curr["open"]
        and curr["close"] > prev["high"]
        and rsi14 <= 45
    )

    # POC touch/rejection tolerance (within 0.65 * ATR14 of either rolling or daily POC)
    poc_tol = atr14 * 0.65
    dist_rolling = price - rolling_poc
    dist_daily = price - daily_poc
    near_poc = (abs(dist_rolling) <= poc_tol) or (abs(dist_daily) <= poc_tol)

    if bearish_reversal and (near_poc or not REQUIRE_POC_GATE):
        setup = "REVERSAL + POC" if near_poc else "REVERSAL (OFF-POC)"
        sl = max(curr["high"], prev["high"]) + atr14 * 0.5
        risk = max(sl - price, atr14 * 0.5)
        return {
            "side": "SELL",
            "setup": setup,
            "bias": "BEARISH",
            "price": price,
            "ema9": ema9[-1],
            "ema21": ema21[-1],
            "rsi14": rsi14,
            "sl": sl,
            "tp1": price - risk * 1.5,
            "tp2": price - risk * 2.5,
            "daily_poc": daily_poc,
            "rolling_poc": rolling_poc,
            "dist_daily": dist_daily,
            "near_poc": near_poc,
            "candle_utc": datetime.fromtimestamp(curr["open_time"] / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        }

    if bullish_reversal and (near_poc or not REQUIRE_POC_GATE):
        setup = "REVERSAL + POC" if near_poc else "REVERSAL (OFF-POC)"
        sl = min(curr["low"], prev["low"]) - atr14 * 0.5
        risk = max(price - sl, atr14 * 0.5)
        return {
            "side": "BUY",
            "setup": setup,
            "bias": "BULLISH",
            "price": price,
            "ema9": ema9[-1],
            "ema21": ema21[-1],
            "rsi14": rsi14,
            "sl": sl,
            "tp1": price + risk * 1.5,
            "tp2": price + risk * 2.5,
            "daily_poc": daily_poc,
            "rolling_poc": rolling_poc,
            "dist_daily": dist_daily,
            "near_poc": near_poc,
            "candle_utc": datetime.fromtimestamp(curr["open_time"] / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        }

    return None


def send_telegram(text: str):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    resp = requests.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": text}, timeout=15)
    resp.raise_for_status()


def main():
    candles = fetch_klines()
    # Drop the still-forming last candle so signals only fire on closed 30m bars
    closed_candles = candles[:-1]
    sig = detect_reversal_signal(closed_candles)
    if not sig:
        print("No qualifying 30m reversal + POC setup.")
        return

    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    poc_tag = "NEAR POC ✅" if sig["near_poc"] else "WATCH ⚠️"
    msg = (
        f"Trade Buddy {sig['setup']} — {sig['side']} {DISPLAY_PAIR} (30m)\n"
        f"Price: {sig['price']:.2f} | Bias: {sig['bias']}\n"
        f"EMA9: {sig['ema9']:.2f} | EMA21: {sig['ema21']:.2f} | RSI14: {sig['rsi14']:.1f}\n"
        f"Daily POC: {sig['daily_poc']:.2f} ({sig['dist_daily']:+.2f}) | 24h POC: {sig['rolling_poc']:.2f} | {poc_tag}\n"
        f"Est. SL: {sig['sl']:.2f} | TP1 (1.5R): {sig['tp1']:.2f} | TP2 (2.5R): {sig['tp2']:.2f}\n"
        f"Candle: {sig['candle_utc']} ({now_utc})\n"
        f"Verify Exness spread, structure & risk before entry."
    )
    send_telegram(msg)
    print("Sent alert:", sig["setup"], sig["side"])


if __name__ == "__main__":
    main()
    
