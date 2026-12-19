import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone


def _http_get_json(url: str, params: dict[str, object]) -> dict:
    query = urllib.parse.urlencode(params)
    full_url = f"{url}?{query}" if query else url
    req = urllib.request.Request(full_url, headers={"User-Agent": "TradeBuddy/3.0"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {e.code}: {body}") from e


def fetch_twelvedata_btc_30m(outputsize: int = 80) -> list[dict]:
    api_key = os.getenv("TWELVEDATA_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("Missing TWELVEDATA_API_KEY")

    data = _http_get_json(
        "https://api.twelvedata.com/time_series",
        params={
            "symbol": "BTC/USD",
            "interval": "30min",
            "outputsize": outputsize,
            "timezone": "UTC",
            "apikey": api_key,
        },
    )
    if not isinstance(data, dict) or data.get("status") == "error":
        raise RuntimeError(f"Twelve Data error: {data}")

    rows = data.get("values") or []
    return [
        {
            "time": str(row["datetime"]),
            "close": float(row["close"]),
        }
        for row in reversed(rows)
    ]


def send_telegram_message(text: str) -> bool:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("[telegram] skipped: missing token or chat_id", flush=True)
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode("utf-8")
    req = urllib.request.Request(url, data=payload, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            print(f"[telegram] HTTP {resp.status} -> {body[:160]}", flush=True)
            return resp.status == 200
    except Exception as e:
        print(f"[telegram] error: {e}", flush=True)
        return False


def compute_ema(values: list[float], period: int) -> list[float]:
    k = 2 / (period + 1)
    ema = [values[0]]
    for v in values[1:]:
        ema.append(v * k + ema[-1] * (1 - k))
    return ema


def compute_rsi(values: list[float], period: int = 14) -> float:
    if len(values) <= period:
        return 50.0
    gains, losses = [], []
    for i in range(1, len(values)):
        diff = values[i] - values[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_gain = sum(gains[-period:]) / period
    avg_loss = sum(losses[-period:]) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def run_signal_scan() -> None:
    print("[start] Trade Buddy v3 scan", flush=True)
    candles = fetch_twelvedata_btc_30m(outputsize=80)
    closes = [c["close"] for c in candles]
    if len(closes) < 30:
        print(f"[scan] not enough candles ({len(closes)})", flush=True)
        return

    ema9 = compute_ema(closes, 9)
    ema21 = compute_ema(closes, 21)
    rsi14 = compute_rsi(closes, 14)

    prev_diff = ema9[-2] - ema21[-2]
    curr_diff = ema9[-1] - ema21[-1]
    bias = "BULLISH" if curr_diff > 0 else "BEARISH"
    latest_time = candles[-1]["time"]
    latest_close = closes[-1]

    print(
        f"[scan] close={latest_close} ema9={ema9[-1]:.2f} ema21={ema21[-1]:.2f} "
        f"spread={curr_diff:.2f} rsi14={rsi14:.1f} bias={bias} time={latest_time}",
        flush=True,
    )

    if os.getenv("SEND_TEST_PING", "").strip().lower() == "true":
        send_telegram_message(
            f"Trade Buddy Test Ping — BTC/USD (30m)\n"
            f"Price: {latest_close} | Bias: {bias}\n"
            f"EMA9: {ema9[-1]:.2f} | EMA21: {ema21[-1]:.2f} | RSI14: {rsi14:.1f}"
        )

    alert_type = None
    direction = None

    # 1) Fresh EMA9/EMA21 crossover
    if prev_diff <= 0 and curr_diff > 0:
        alert_type, direction = "CROSSOVER", "BUY"
    elif prev_diff >= 0 and curr_diff < 0:
        alert_type, direction = "CROSSOVER", "SELL"
    # 2) Trend pullback setup (catches setups between crossovers)
    elif bias == "BULLISH" and 40.0 <= rsi14 <= 55.0 and latest_close >= ema21[-1]:
        alert_type, direction = "PULLBACK", "BUY"
    elif bias == "BEARISH" and 45.0 <= rsi14 <= 60.0 and latest_close <= ema21[-1]:
        alert_type, direction = "PULLBACK", "SELL"

    state_file = ".last_signal.json"
    last_state = {}
    if os.path.exists(state_file):
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                last_state = json.load(f)
        except Exception:
            last_state = {}

    last_key = last_state.get("key", "")
    last_bias = last_state.get("bias", "")

    # 3) Regime flip alert when bias changes without a fresh close key match
    if not alert_type and last_bias and last_bias != bias:
        alert_type, direction = "REGIME_FLIP", ("BUY" if bias == "BULLISH" else "SELL")

    if alert_type:
        key = f"{latest_time}:{alert_type}:{direction}"
        if key == last_key:
            print(f"[signal] duplicate skipped for {key}", flush=True)
            return

        now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        msg = (
            f"Trade Buddy {alert_type} — {direction} BTC/USD (30m)\n"
            f"Price: {latest_close} | Bias: {bias}\n"
            f"EMA9: {ema9[-1]:.2f} | EMA21: {ema21[-1]:.2f} | RSI14: {rsi14:.1f}\n"
            f"Candle: {latest_time} ({now_utc})\n"
            f"Verify Exness spread, structure & risk before entry."
        )
        if send_telegram_message(msg):
            with open(state_file, "w", encoding="utf-8") as f:
                json.dump({"key": key, "bias": bias}, f)
    else:
        with open(state_file, "w", encoding="utf-8") as f:
            json.dump({"key": last_key, "bias": bias}, f)
        print(f"[signal] watching ({bias}, rsi14={rsi14:.1f}, spread={curr_diff:.2f})", flush=True)


if __name__ == "__main__":
    run_signal_scan()
    
