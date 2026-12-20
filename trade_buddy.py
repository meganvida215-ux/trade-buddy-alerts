import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

STATE_FILE = Path(os.getenv("SIGNAL_STATE_FILE", "signal_state.json"))
TWELVE_DATA_API_KEY = os.getenv("TWELVE_DATA_API_KEY", "").strip()
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

SYMBOL = os.getenv("TRADE_SYMBOL", "BTC/USD").strip()
INTERVAL = os.getenv("TRADE_INTERVAL", "30min").strip()
SEND_TEST_PING = os.getenv("SEND_TEST_PING", "false").strip().lower() in {"1", "true", "yes"}

STRONG_MOVE_PCT = float(os.getenv("STRONG_MOVE_PCT", "1.8"))
STRONG_MOVE_COOLDOWN_MIN = int(os.getenv("STRONG_MOVE_COOLDOWN_MIN", "180"))
POC_PROXIMITY_PCT = float(os.getenv("POC_PROXIMITY_PCT", "0.35"))


def load_state(path: Path = STATE_FILE) -> Dict[str, Any]:
    if not path.exists():
        return {
            "last_signal_candle": None,
            "last_move_candle": None,
            "last_move_sent_at": None,
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Invalid state format")
        data.setdefault("last_signal_candle", None)
        data.setdefault("last_move_candle", None)
        data.setdefault("last_move_sent_at", None)
        return data
    except Exception:
        return {
            "last_signal_candle": None,
            "last_move_candle": None,
            "last_move_sent_at": None,
        }


def save_state(state: Dict[str, Any], path: Path = STATE_FILE) -> None:
    path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _http_get_json(url: str) -> dict[str, Any]:
    req = Request(url, headers={"User-Agent": "TradeBuddy/1.0"})
    try:
        with urlopen(req, timeout=25) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} from {url}: {body}") from exc


def fetch_candles(symbol: str, interval: str, outputsize: int = 120) -> List[Dict[str, Any]]:
    if not TWELVE_DATA_API_KEY:
        raise RuntimeError("Missing TWELVE_DATA_API_KEY")

    params = urlencode({
        "symbol": symbol,
        "interval": interval,
        "outputsize": outputsize,
        "apikey": TWELVE_DATA_API_KEY,
    })
    url = f"https://api.twelvedata.com/time_series?{params}"
    payload = _http_get_json(url)

    if payload.get("status") == "error" or "values" not in payload:
        raise RuntimeError(f"Twelve Data error: {payload.get('message', payload)}")

    candles: List[Dict[str, Any]] = []
    for row in reversed(payload["values"]):
        candles.append({
            "datetime": row["datetime"],
            "open": float(row["open"]),
            "high": float(row["high"]),
            "low": float(row["low"]),
            "close": float(row["close"]),
            "volume": float(row.get("volume") or 0.0),
        })
    return candles


def ema(values: List[float], period: int) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(values)
    if len(values) < period:
        return out
    k = 2.0 / (period + 1.0)
    curr = sum(values[:period]) / period
    out[period - 1] = curr
    for i in range(period, len(values)):
        curr = values[i] * k + curr * (1.0 - k)
        out[i] = curr
    return out


def rsi(values: List[float], period: int = 14) -> Optional[float]:
    if len(values) <= period:
        return None
    gains = []
    losses = []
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


def atr(candles: List[Dict[str, Any]], period: int = 14) -> Optional[float]:
    if len(candles) <= period:
        return None
    trs = []
    for i in range(1, len(candles)):
        c = candles[i]
        prev_close = candles[i - 1]["close"]
        tr = max(c["high"] - c["low"], abs(c["high"] - prev_close), abs(c["low"] - prev_close))
        trs.append(tr)
    return sum(trs[-period:]) / period


def approx_poc(candles: List[Dict[str, Any]], bins: int = 24) -> Optional[float]:
    if not candles:
        return None
    low = min(c["low"] for c in candles)
    high = max(c["high"] for c in candles)
    if high <= low:
        return candles[-1]["close"]
    step = (high - low) / bins
    weights = [0.0] * bins
    for c in candles:
        mid = (c["high"] + c["low"]) / 2.0
        idx = min(bins - 1, max(0, int((mid - low) / step)))
        weights[idx] += c["volume"] if c["volume"] > 0 else 1.0
    best_idx = max(range(bins), key=lambda i: weights[i])
    return low + (best_idx + 0.5) * step


def check_strong_move(
    candle: Dict[str, Any],
    threshold_pct: float = STRONG_MOVE_PCT,
) -> Tuple[Optional[str], float]:
    open_px = candle["open"]
    if open_px <= 0:
        return None, 0.0
    move_pct = ((candle["close"] - open_px) / open_px) * 100.0
    if abs(move_pct) >= threshold_pct:
        direction = "BULLISH" if move_pct > 0 else "BEARISH"
        return direction, round(move_pct, 2)
    return None, round(move_pct, 2)


def evaluate_reversal_poc(candles: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if len(candles) < 30:
        return None
    closes = [c["close"] for c in candles]
    ema9_list = ema(closes, 9)
    ema21_list = ema(closes, 21)
    ema9 = ema9_list[-1]
    ema21 = ema21_list[-1]
    rsi14 = rsi(closes, 14)
    atr14 = atr(candles, 14)
    if ema9 is None or ema21 is None or rsi14 is None or atr14 is None:
        return None

    last = candles[-1]
    prev = candles[-2]
    day_tag = last["datetime"][:10]
    daily_candles = [c for c in candles if c["datetime"].startswith(day_tag)] or candles[-48:]
    daily_poc = approx_poc(daily_candles)
    poc_24h = approx_poc(candles[-48:])
    if daily_poc is None or poc_24h is None:
        return None

    dist_daily_pct = abs(last["close"] - daily_poc) / daily_poc * 100.0
    near_poc = dist_daily_pct <= POC_PROXIMITY_PCT

    bullish_reversal = (
        prev["close"] < prev["open"]
        and last["close"] > last["open"]
        and last["close"] > prev["high"]
        and near_poc
        and rsi14 <= 55
    )
    bearish_reversal = (
        prev["close"] > prev["open"]
        and last["close"] < last["open"]
        and last["close"] < prev["low"]
        and near_poc
        and rsi14 >= 45
    )

    if not bullish_reversal and not bearish_reversal:
        return None

    side = "LONG" if bullish_reversal else "SHORT"
    bias = "BULLISH" if bullish_reversal else "BEARISH"
    entry = last["close"]
    sl = entry - 1.5 * atr14 if bullish_reversal else entry + 1.5 * atr14
    tp1 = entry + 1.5 * atr14 if bullish_reversal else entry - 1.5 * atr14
    tp2 = entry + 3.0 * atr14 if bullish_reversal else entry - 3.0 * atr14

    return {
        "candle": last["datetime"],
        "side": side,
        "bias": bias,
        "entry": entry,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "ema9": ema9,
        "ema21": ema21,
        "rsi14": rsi14,
        "daily_poc": daily_poc,
        "poc_24h": poc_24h,
    }


def send_telegram(text: str) -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("Telegram env vars not set; skipping send.")
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    data = urlencode({"chat_id": TELEGRAM_CHAT_ID, "text": text}).encode("utf-8")
    req = Request(
        url,
        data=data,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "TradeBuddy/1.0",
        },
    )
    try:
        with urlopen(req, timeout=20) as resp:
            resp.read()
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Telegram HTTP {exc.code}: {body}") from exc


def parse_iso_utc(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc)
    except Exception:
        return None


def main() -> None:
    now_utc = datetime.now(timezone.utc)
    state = load_state()

    if SEND_TEST_PING:
        send_telegram(
            f"TRADE BUDDY TEST PING\nSymbol: {SYMBOL} ({INTERVAL})\nUTC: {now_utc.strftime('%Y-%m-%d %H:%M')}"
        )
        print("Sent test ping.")
        return

    candles = fetch_candles(SYMBOL, INTERVAL, outputsize=120)
    if len(candles) < 2:
        print("Not enough candle data.")
        return

    # Use last completed candle if the latest is still forming; adjust if your feed only returns closed bars.
    closed_candle = candles[-2]
    candle_id = closed_candle["datetime"]

    # 1. Main REVERSAL + POC signal (deduped by last_signal_candle)
    signal = evaluate_reversal_poc(candles[:-1])
    if signal and state.get("last_signal_candle") != signal["candle"]:
        msg = (
            f"TRADE BUDDY — REVERSAL + POC ({signal['side']})\n"
            f"Pair: {SYMBOL} | TF: {INTERVAL}\n"
            f"Candle: {signal['candle']} UTC\n"
            f"Bias: {signal['bias']} | Entry: {signal['entry']:.2f}\n"
            f"SL: {signal['sl']:.2f} | TP1: {signal['tp1']:.2f} | TP2: {signal['tp2']:.2f}\n"
            f"EMA9: {signal['ema9']:.2f} | EMA21: {signal['ema21']:.2f} | RSI14: {signal['rsi14']:.1f}\n"
            f"Daily POC: {signal['daily_poc']:.2f} | 24h POC: {signal['poc_24h']:.2f}"
        )
        send_telegram(msg)
        state["last_signal_candle"] = signal["candle"]
        print(f"Sent signal for {signal['candle']}")
    else:
        print("No new REVERSAL + POC signal.")

    # 2. Secondary STRONG MOVE watch alert (separate dedup key + cooldown)
    move_dir, move_pct = check_strong_move(closed_candle, STRONG_MOVE_PCT)
    last_move_dt = parse_iso_utc(state.get("last_move_sent_at"))
    cooldown_ok = (
        last_move_dt is None
        or (now_utc - last_move_dt).total_seconds() >= STRONG_MOVE_COOLDOWN_MIN * 60
    )

    if move_dir and state.get("last_move_candle") != candle_id and cooldown_ok:
        msg = (
            f"TRADE BUDDY WATCH — STRONG {move_dir} MOVE (NOT AN ENTRY)\n"
            f"Pair: {SYMBOL} | TF: {INTERVAL}\n"
            f"Candle: {candle_id} UTC\n"
            f"Move: {move_pct:+.2f}% (Open {closed_candle['open']:.2f} -> Close {closed_candle['close']:.2f})\n"
            f"Check chart context before acting."
        )
        send_telegram(msg)
        state["last_move_candle"] = candle_id
        state["last_move_sent_at"] = now_utc.isoformat()
        print(f"Sent strong move watch for {candle_id} ({move_pct:+.2f}%).")
    else:
        print(f"No strong move watch sent (move={move_pct:+.2f}%, cooldown_ok={cooldown_ok}).")

    save_state(state)


if __name__ == "__main__":
    main()
    
