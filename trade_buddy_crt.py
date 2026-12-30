import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode
from urllib.request import urlopen

STATE_PATH = Path("state.json")
SYMBOLS = ["BTCUSD", "XAUUSD", "EURUSD", "GBPUSD"]
TWELVEDATA_SYMBOLS = {
    "BTCUSD": "BTC/USD",
    "XAUUSD": "XAU/USD",
    "EURUSD": "EUR/USD",
    "GBPUSD": "GBP/USD",
}
INTERVAL_MAP = {
    "1h": "1h",
    "15m": "15min",
}
SHADOW_SYMBOLS = {"XAUUSD"}
MAX_SPREAD = {
    "BTCUSD": 35.0,
    "XAUUSD": 1.2,
    "EURUSD": 0.0005,
    "GBPUSD": 0.0006,
}
SL_BUFFER_MULT = 0.05
DISPLACEMENT_MULT = 1.6
MAX_BODY_PIERCE_FRAC = 0.25


def get_twelvedata_key() -> str:
    for name in ("TWELVEDATA_API_KEY", "TWELVEDATA_APIKEY", "TD_API_KEY"):
        val = os.getenv(name, "").strip()
        if val:
            return val
    return ""


def load_state() -> dict[str, Any]:
    if not STATE_PATH.exists():
        return {"trades": {}, "last_alert_candle": {}}
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        data.setdefault("trades", {})
        data.setdefault("last_alert_candle", {})
        return data
    except Exception:
        return {"trades": {}, "last_alert_candle": {}}


def save_state(state: dict[str, Any]) -> None:
    STATE_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")


def send_telegram(message: str) -> None:
    token = (os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN") or "").strip()
    chat_id = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
    if not token or not chat_id:
        print("Telegram credentials missing; skipping send.")
        return
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = urlencode({"chat_id": chat_id, "text": message, "parse_mode": "Markdown"}).encode("utf-8")
    with urlopen(url, data=payload, timeout=20) as resp:
        resp.read()


def parse_ts_utc(dt_str: str) -> float:
    dt_str = dt_str.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(dt_str, fmt).replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            continue
    return datetime.fromisoformat(dt_str.replace("Z", "+00:00")).timestamp()


def fetch_candles(symbol: str, interval: str, limit: int = 240) -> list[dict[str, float]]:
    api_key = get_twelvedata_key()
    if not api_key:
        raise RuntimeError("missing_TWELVEDATA_API_KEY")

    td_symbol = TWELVEDATA_SYMBOLS.get(symbol, symbol)
    td_interval = INTERVAL_MAP.get(interval, interval)
    params = urlencode({
        "symbol": td_symbol,
        "interval": td_interval,
        "outputsize": min(limit, 5000),
        "timezone": "UTC",
        "apikey": api_key,
    })
    url = f"https://api.twelvedata.com/time_series?{params}"
    with urlopen(url, timeout=25) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    if payload.get("status") == "error":
        raise RuntimeError(f"twelvedata:{payload.get('code', '')}:{payload.get('message', 'error')}")

    values = payload.get("values") or []
    if not isinstance(values, list) or not values:
        raise RuntimeError("empty_twelvedata_values")

    candles: list[dict[str, float]] = []
    for row in reversed(values):
        candles.append({
            "ts": parse_ts_utc(str(row["datetime"])),
            "open": float(row["open"]),
            "high": float(row["high"]),
            "low": float(row["low"]),
            "close": float(row["close"]),
        })
    candles.sort(key=lambda x: x["ts"])
    time.sleep(1.2)
    return candles


def build_h4_from_1h(candles_1h: list[dict[str, float]]) -> list[dict[str, float]]:
    buckets: dict[int, list[dict[str, float]]] = {}
    for c in candles_1h:
        ts = int(c["ts"])
        bucket_ts = ts - (ts % (4 * 3600))
        buckets.setdefault(bucket_ts, []).append(c)
    out: list[dict[str, float]] = []
    for bucket_ts in sorted(buckets.keys()):
        rows = sorted(buckets[bucket_ts], key=lambda x: x["ts"])
        if len(rows) < 4:
            continue
        out.append({
            "ts": bucket_ts,
            "open": rows[0]["open"],
            "high": max(r["high"] for r in rows),
            "low": min(r["low"] for r in rows),
            "close": rows[-1]["close"],
        })
    return out


def median(values: list[float]) -> float:
    s = sorted(values)
    n = len(s)
    if n == 0:
        return 0.0
    mid = n // 2
    return s[mid] if n % 2 == 1 else (s[mid - 1] + s[mid]) / 2.0


def passes_crt_filters(
    side: str,
    h4_candles: list[dict[str, float]],
    m15_candles: list[dict[str, float]],
    range_low: float,
    range_high: float,
    spread: float,
    symbol: str,
) -> bool:
    if len(h4_candles) < 22 or len(m15_candles) < 6:
        return False
    if spread > MAX_SPREAD.get(symbol, float("inf")):
        return False

    rng = range_high - range_low
    if rng <= 0:
        return False

    # Existing H4 impulse guard against oversized opposite candles
    prev_h4 = h4_candles[-2]
    h4_body = abs(prev_h4["close"] - prev_h4["open"])
    bodies = [abs(c["close"] - c["open"]) for c in h4_candles[-21:-1]]
    med_body = median(bodies)
    if med_body > 0 and h4_body > 2.2 * med_body:
        if side == "BUY" and prev_h4["close"] < prev_h4["open"]:
            return False
        if side == "SELL" and prev_h4["close"] > prev_h4["open"]:
            return False

    sweep_15 = m15_candles[-2]
    last_15 = m15_candles[-1]
    prev_highs = max(c["high"] for c in m15_candles[-4:-1])
    prev_lows = min(c["low"] for c in m15_candles[-4:-1])

    # Displacement check on the confirming M15 candle (filters "no follow-through" sweeps)
    m15_bodies = [abs(c["close"] - c["open"]) for c in m15_candles[-21:-1]]
    med_15_body = median(m15_bodies)
    last_15_body = abs(last_15["close"] - last_15["open"])
    has_displacement = med_15_body > 0 and last_15_body >= DISPLACEMENT_MULT * med_15_body
    if not has_displacement:
        return False

    if side == "BUY":
        # Reject deep body-close breakdowns (IFVG-style invalidation)
        if sweep_15["close"] < range_low - (MAX_BODY_PIERCE_FRAC * rng):
            return False
        swept_and_returned = sweep_15["low"] < range_low and last_15["close"] > range_low
        shifted = last_15["close"] > last_15["open"] and last_15["close"] > prev_highs
        return swept_and_returned and shifted

    if sweep_15["close"] > range_high + (MAX_BODY_PIERCE_FRAC * rng):
        return False
    swept_and_returned = sweep_15["high"] > range_high and last_15["close"] < range_high
    shifted = last_15["close"] < last_15["open"] and last_15["close"] < prev_lows
    return swept_and_returned and shifted


def evaluate_symbol(symbol: str, state: dict[str, Any]) -> str:
    candles_1h = fetch_candles(symbol, "1h", limit=260)
    candles_15m = fetch_candles(symbol, "15m", limit=450)
    h4_candles = build_h4_from_1h(candles_1h)
    if len(h4_candles) < 3 or len(candles_15m) < 6:
        return f"{symbol}: short_data"

    active = state["trades"].get(symbol)
    price = candles_15m[-1]["close"]
    if active:
        side = active["side"]
        tp1 = active["tp1"]
        tp2 = active["tp2"]
        prefix = "[SHADOW] " if symbol in SHADOW_SYMBOLS else ""

        if not active.get("tp1_hit"):
            hit_tp1 = (side == "BUY" and price >= tp1) or (side == "SELL" and price <= tp1)
            if hit_tp1:
                active["tp1_hit"] = True
                active["sl"] = active["entry"]
                send_telegram(
                    f"📌 *TRADE UPDATE (TP1)* | {prefix}{symbol} {side}\n"
                    f"50% midpoint hit: `{tp1}`\n"
                    f"Action: Edit SL to breakeven (`{active['entry']}`)"
                )

        hit_tp2 = (side == "BUY" and price >= tp2) or (side == "SELL" and price <= tp2)
        hit_sl = (side == "BUY" and price <= active["sl"]) or (side == "SELL" and price >= active["sl"])
        if hit_tp2:
            send_telegram(f"🎯 *TRADE CLOSED (TP2)* | {prefix}{symbol} {side}\nTarget hit: `{tp2}`")
            del state["trades"][symbol]
        elif hit_sl:
            tag = "BE" if active.get("tp1_hit") else "SL"
            send_telegram(f"🛑 *TRADE CLOSED ({tag})* | {prefix}{symbol} {side}\nPrice hit: `{active['sl']}`")
            del state["trades"][symbol]

        return f"{symbol}: ok (15m={len(candles_15m)})"

    box = h4_candles[-2]
    box_id = int(box["ts"])
    if state["last_alert_candle"].get(symbol) == box_id:
        return f"{symbol}: ok (15m={len(candles_15m)})"

    range_low = box["low"]
    range_high = box["high"]
    tp1 = (range_high + range_low) / 2.0
    buffer_amt = (range_high - range_low) * SL_BUFFER_MULT
    spread = abs(candles_15m[-1]["high"] - candles_15m[-1]["low"]) * 0.05

    side: str | None = None
    if candles_15m[-2]["low"] < range_low and candles_15m[-1]["close"] > range_low:
        side = "BUY"
    elif candles_15m[-2]["high"] > range_high and candles_15m[-1]["close"] < range_high:
        side = "SELL"

    if side and passes_crt_filters(side, h4_candles, candles_15m, range_low, range_high, spread, symbol):
        entry = candles_15m[-1]["close"]

        # Guard: skip signals where confirming close is already past TP1 (50% midpoint)
        if side == "SELL" and tp1 >= entry:
            return f"{symbol}: ok (15m={len(candles_15m)})"
        if side == "BUY" and tp1 <= entry:
            return f"{symbol}: ok (15m={len(candles_15m)})"

        if side == "BUY":
            sl = min(range_low, candles_15m[-2]["low"]) - buffer_amt
            tp2 = range_high
            swept = candles_15m[-2]["low"]
            emoji = "🟢"
        else:
            sl = max(range_high, candles_15m[-2]["high"]) + buffer_amt
            tp2 = range_low
            swept = candles_15m[-2]["high"]
            emoji = "🔴"

        prefix = "[SHADOW] " if symbol in SHADOW_SYMBOLS else ""
        state["last_alert_candle"][symbol] = box_id
        state["trades"][symbol] = {
            "side": side,
            "entry": entry,
            "sl": sl,
            "tp1": tp1,
            "tp2": tp2,
            "tp1_hit": False,
        }
        send_telegram(
            f"{emoji} *{prefix}CRT {side}* | {symbol}\n"
            f"Entry: `{entry}`\n"
            f"SL: `{sl:.5f}`\n"
            f"TP1 (50%): `{tp1:.5f}`\n"
            f"TP2 (CRT): `{tp2:.5f}`\n"
            f"Range swept: `{swept:.5f}`"
        )

    return f"{symbol}: ok (15m={len(candles_15m)})"


def send_manual_heartbeat(lines: list[str]) -> None:
    if os.getenv("GITHUB_EVENT_NAME") != "workflow_dispatch":
        return
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    send_telegram("💘 *Trade Buddy Heartbeat*\n" + f"Time: `{now_utc}`\n" + "\n".join(lines))


def main() -> None:
    state = load_state()
    summary: list[str] = []
    for sym in SYMBOLS:
        try:
            summary.append(evaluate_symbol(sym, state))
        except Exception as exc:
            summary.append(f"{sym}: err({exc})")
    save_state(state)
    send_manual_heartbeat(summary)


if __name__ == "__main__":
    main()
    
