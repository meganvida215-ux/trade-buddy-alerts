import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

STATE_FILE = ".last_signal.json"

PULLBACK_BUY_RSI_MIN = 40.0
PULLBACK_BUY_RSI_MAX = 50.0
PULLBACK_SELL_RSI_MIN = 50.0
PULLBACK_SELL_RSI_MAX = 60.0


def _http_get_json(url: str, params: dict) -> dict:
    query = urllib.parse.urlencode(params)
    full_url = f"{url}?{query}" if query else url
    req = urllib.request.Request(full_url, headers={"User-Agent": "TradeBuddy/3.0"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {e.code}: {body[:300]}") from e


def _http_post_json(url: str, payload: dict) -> tuple[int, str]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "User-Agent": "TradeBuddy/3.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", errors="replace")


def ema(values: list[float], period: int) -> list[float]:
    k = 2.0 / (period + 1.0)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1.0 - k))
    return out


def rsi(values: list[float], period: int = 14) -> float:
    if len(values) <= period:
        return 50.0
    gains, losses = [], []
    for i in range(1, len(values)):
        diff = values[i] - values[i - 1]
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


def load_state() -> dict:
    if not os.path.exists(STATE_FILE):
        return {}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state: dict) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def send_telegram(token: str, chat_id: str, text: str) -> None:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    status, body = _http_post_json(url, {"chat_id": chat_id, "text": text})
    print(f"[telegram] HTTP {status} -> {body}")
    if status != 200:
        raise RuntimeError(f"Telegram send failed: HTTP {status}")


def is_valid_pullback(side: str, bias: str, rsi14: float) -> bool:
    side = side.upper()
    bias = bias.upper()
    if side == "BUY":
        return bias == "BULLISH" and PULLBACK_BUY_RSI_MIN <= rsi14 <= PULLBACK_BUY_RSI_MAX
    if side == "SELL":
        return bias == "BEARISH" and PULLBACK_SELL_RSI_MIN <= rsi14 <= PULLBACK_SELL_RSI_MAX
    return False


def suggest_sl_tp(side: str, close_price: float, ema21_price: float) -> tuple[float, float, float]:
    side = side.upper()
    fallback_risk = close_price * 0.015

    if side == "BUY":
        ema_dist = close_price - ema21_price
        risk = ema_dist * 1.15 if ema_dist > close_price * 0.004 else fallback_risk
        sl = close_price - risk
        tp1 = close_price + risk * 1.5
        tp2 = close_price + risk * 2.5
        return round(sl, 2), round(tp1, 2), round(tp2, 2)

    ema_dist = ema21_price - close_price
    risk = ema_dist * 1.15 if ema_dist > close_price * 0.004 else fallback_risk
    sl = close_price + risk
    tp1 = close_price - risk * 1.5
    tp2 = close_price - risk * 2.5
    return round(sl, 2), round(tp1, 2), round(tp2, 2)


def main() -> None:
    print("[start] Trade Buddy v3 scan")
    api_key = os.environ["TWELVEDATA_API_KEY"].strip()
    tg_token = os.environ["TELEGRAM_BOT_TOKEN"].strip()
    tg_chat = os.environ["TELEGRAM_CHAT_ID"].strip()
    send_test_ping = os.environ.get("SEND_TEST_PING", "false").strip().lower() == "true"

    data = _http_get_json(
        "https://api.twelvedata.com/time_series",
        {"symbol": "BTC/USD", "interval": "30min", "outputsize": "80", "apikey": api_key},
    )
    values = data.get("values")
    if not values or len(values) < 25:
        raise RuntimeError(f"Unexpected Twelve Data response: {str(data)[:300]}")

    candles = list(reversed(values))
    closes = [float(c["close"]) for c in candles]
    times = [c["datetime"] for c in candles]

    ema9_series = ema(closes, 9)
    ema21_series = ema(closes, 21)
    close_now = closes[-1]
    ema9_now, ema21_now = ema9_series[-1], ema21_series[-1]
    ema9_prev, ema21_prev = ema9_series[-2], ema21_series[-2]
    rsi14 = round(rsi(closes, 14), 1)
    spread = round(abs(ema9_now - ema21_now), 2)
    candle_time = times[-1]

    bias = "BULLISH" if ema9_now > ema21_now else "BEARISH"
    prev_bias = "BULLISH" if ema9_prev > ema21_prev else "BEARISH"

    print(
        f"[scan] close={close_now:.2f} ema9={ema9_now:.2f} ema21={ema21_now:.2f} "
        f"spread={spread:.2f} rsi14={rsi14} bias={bias} time={candle_time}"
    )

    if send_test_ping:
        ping_msg = (
            f"Trade Buddy Test Ping — BTC/USD (30m)\n"
            f"Price: {close_now:.2f} | Bias: {bias}\n"
            f"EMA9: {ema9_now:.2f} | EMA21: {ema21_now:.2f} | RSI14: {rsi14}"
        )
        send_telegram(tg_token, tg_chat, ping_msg)

    signal = None
    if ema9_prev <= ema21_prev and ema9_now > ema21_now:
        signal = ("CROSSOVER", "BUY")
    elif ema9_prev >= ema21_prev and ema9_now < ema21_now:
        signal = ("CROSSOVER", "SELL")
    elif bias != prev_bias:
        side = "BUY" if bias == "BULLISH" else "SELL"
        signal = ("REGIME_FLIP", side)
    elif is_valid_pullback("BUY", bias, rsi14):
        signal = ("PULLBACK", "BUY")
    elif is_valid_pullback("SELL", bias, rsi14):
        signal = ("PULLBACK", "SELL")

    if not signal:
        print("[signal] no setup")
        return

    sig_type, side = signal
    key = f"{candle_time}:{sig_type}:{side}"
    state = load_state()
    if state.get("key") == key:
        print(f"[signal] duplicate skipped for {key}")
        return

    sl, tp1, tp2 = suggest_sl_tp(side, close_now, ema21_now)
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    alert_msg = (
        f"Trade Buddy {sig_type} — {side} BTC/USD (30m)\n"
        f"Price: {close_now:.2f} | Bias: {bias}\n"
        f"EMA9: {ema9_now:.2f} | EMA21: {ema21_now:.2f} | RSI14: {rsi14}\n"
        f"Est. SL: {sl:.2f} | TP1 (1.5R): {tp1:.2f} | TP2 (2.5R): {tp2:.2f}\n"
        f"Candle: {candle_time} ({now_utc})\n"
        f"Verify Exness spread, structure & risk before entry."
    )
    send_telegram(tg_token, tg_chat, alert_msg)
    save_state({"key": key, "bias": bias, "updated_utc": now_utc})


if __name__ == "__main__":
    main()
    
