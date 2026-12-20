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

STRONG_MOVE_PCT = float(os.getenv("STRONG_MOVE_PCT", "1.2"))
STRONG_LEG_PCT = float(os.getenv("STRONG_LEG_PCT", "1.8"))
STRONG_LEG_BARS = int(os.getenv("STRONG_LEG_BARS", "3"))
STRONG_MOVE_COOLDOWN_MIN = int(os.getenv("STRONG_MOVE_COOLDOWN_MIN", "180"))
STRONG_LEG_COOLDOWN_MIN = int(os.getenv("STRONG_LEG_COOLDOWN_MIN", "180"))
POC_PROXIMITY_PCT = float(os.getenv("POC_PROXIMITY_PCT", "0.35"))

WATCH_SL_ATR_MOVE = float(os.getenv("WATCH_SL_ATR_MOVE", "1.5"))
WATCH_SL_ATR_LEG = float(os.getenv("WATCH_SL_ATR_LEG", "1.75"))
WATCH_TP1_ATR = float(os.getenv("WATCH_TP1_ATR", "1.5"))
WATCH_TP2_ATR = float(os.getenv("WATCH_TP2_ATR", "3.0"))


def default_state() -> Dict[str, Any]:
    return {
        "last_signal_candle": None,
        "last_move_candle": None,
        "last_move_sent_at": None,
        "last_leg_candle": None,
        "last_leg_sent_at": None,
    }


def load_state(path: Path = STATE_FILE) -> Dict[str, Any]:
    state = default_state()
    if not path.exists():
        return state
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return state
        for key in state:
            if key in data:
                state[key] = data[key]
        return state
    except Exception:
        return state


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


def check_strong_leg(
    closed_candles: List[Dict[str, Any]],
    bars: int = STRONG_LEG_BARS,
    threshold_pct: float = STRONG_LEG_PCT,
) -> Tuple[Optional[str], float, Optional[float], Optional[float], int]:
    bars = max(2, bars)
    if len(closed_candles) < bars:
        return None, 0.0, None, None, 0

    window = closed_candles[-bars:]
    start_open = window[0]["open"]
    end_close = window[-1]["close"]
    if start_open <= 0:
        return None, 0.0, start_open, end_close, 0

    leg_pct = ((end_close - start_open) / start_open) * 100.0
    aligned_bars = sum(
        1
        for c in window
        if (leg_pct > 0 and c["close"] > c["open"]) or (leg_pct < 0 and c["close"] < c["open"])
    )
    min_aligned = max(2, (bars + 1) // 2)

    if abs(leg_pct) >= threshold_pct and aligned_bars >= min_aligned:
        direction = "BULLISH" if leg_pct > 0 else "BEARISH"
        return direction, round(leg_pct, 2), start_open, end_close, aligned_bars

    return None, round(leg_pct, 2), start_open, end_close, aligned_bars


def build_watch_levels(
    direction: str,
    entry: float,
    atr_val: Optional[float],
    sl_mult: float,
) -> Optional[Dict[str, float]]:
    if atr_val is None or atr_val <= 0:
        return None
    if direction == "BEARISH":
        return {
            "sl": entry + sl_mult * atr_val,
            "tp1": entry - WATCH_TP1_ATR * atr_val,
            "tp2": entry - WATCH_TP2_ATR * atr_val,
        }
    return {
        "sl": entry - sl_mult * atr_val,
        "tp1": entry + WATCH_TP1_ATR * atr_val,
        "tp2": entry + WATCH_TP2_ATR * atr_val,
    }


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


def cooldown_ready(last_sent_at: Optional[str], cooldown_min: int, now_utc: datetime) -> bool:
    last_dt = parse_iso_utc(last_sent_at)
    if last_dt is None:
        return True
    return (now_utc - last_dt).total_seconds() >= cooldown_min * 60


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
    if len(candles) < 3:
        print("Not enough candle data.")
        return

    closed_candles = candles[:-1]
    closed_candle = closed_candles[-1]
    candle_id = closed_candle["datetime"]
    atr14 = atr(closed_candles, 14)

    # 1. Main REVERSAL + POC signal (deduped by last_signal_candle)
    signal = evaluate_reversal_poc(closed_candles)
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

    # 2. Secondary single-candle STRONG MOVE watch alert
    move_dir, move_pct = check_strong_move(closed_candle, STRONG_MOVE_PCT)
    move_cooldown_ok = cooldown_ready(state.get("last_move_sent_at"), STRONG_MOVE_COOLDOWN_MIN, now_utc)

    if move_dir and state.get("last_move_candle") != candle_id and move_cooldown_ok:
        side_hint = "SHORT" if move_dir == "BEARISH" else "LONG"
        levels = build_watch_levels(move_dir, closed_candle["close"], atr14, WATCH_SL_ATR_MOVE)
        level_line = (
            f"Ref ({side_hint}): SL {levels['sl']:.2f} | TP1 {levels['tp1']:.2f} | TP2 {levels['tp2']:.2f}\n"
            if levels
            else ""
        )
        action_hint = (
            "Wait for pullback/retest rejection below structure."
            if move_dir == "BEARISH"
            else "Wait for pullback/retest hold above structure."
        )
        msg = (
            f"TRADE BUDDY WATCH — STRONG {move_dir} CANDLE (NOT AN ENTRY)\n"
            f"Pair: {SYMBOL} | TF: {INTERVAL}\n"
            f"Candle: {candle_id} UTC\n"
            f"Move: {move_pct:+.2f}% (Open {closed_candle['open']:.2f} -> Close {closed_candle['close']:.2f})\n"
            f"{level_line}"
            f"{action_hint}"
        )
        send_telegram(msg)
        state["last_move_candle"] = candle_id
        state["last_move_sent_at"] = now_utc.isoformat()
        print(f"Sent strong candle watch for {candle_id} ({move_pct:+.2f}%).")
    else:
        print(f"No strong candle watch sent (move={move_pct:+.2f}%, cooldown_ok={move_cooldown_ok}).")

    # 3. Tertiary multi-candle STRONG LEG watch alert (wider SL buffer for safer trend holds)
    leg_dir, leg_pct, leg_open, leg_close, aligned_bars = check_strong_leg(
        closed_candles,
        bars=STRONG_LEG_BARS,
        threshold_pct=STRONG_LEG_PCT,
    )
    leg_cooldown_ok = cooldown_ready(state.get("last_leg_sent_at"), STRONG_LEG_COOLDOWN_MIN, now_utc)

    if leg_dir and state.get("last_leg_candle") != candle_id and leg_cooldown_ok:
        side_hint = "SHORT" if leg_dir == "BEARISH" else "LONG"
        levels = build_watch_levels(leg_dir, closed_candle["close"], atr14, WATCH_SL_ATR_LEG)
        level_line = (
            f"Ref ({side_hint}): SL {levels['sl']:.2f} | TP1 {levels['tp1']:.2f} | TP2 {levels['tp2']:.2f}\n"
            if levels
            else ""
        )
        action_hint = (
            "Trend leg down — verify lower-TF LH/rejection & spread before shorting."
            if leg_dir == "BEARISH"
            else "Trend leg up — verify pullback/HL & spread before longing."
        )
        msg = (
            f"TRADE BUDDY WATCH — {STRONG_LEG_BARS}-BAR {leg_dir} LEG (NOT AN ENTRY)\n"
            f"Pair: {SYMBOL} | TF: {INTERVAL}\n"
            f"End Candle: {candle_id} UTC | Aligned: {aligned_bars}/{STRONG_LEG_BARS}\n"
            f"Leg Move: {leg_pct:+.2f}% ({leg_open:.2f} -> {leg_close:.2f})\n"
            f"{level_line}"
            f"{action_hint}"
        )
        send_telegram(msg)
        state["last_leg_candle"] = candle_id
        state["last_leg_sent_at"] = now_utc.isoformat()
        print(f"Sent strong leg watch for {candle_id} ({leg_pct:+.2f}%).")
    else:
        print(f"No strong leg watch sent (leg={leg_pct:+.2f}%, cooldown_ok={leg_cooldown_ok}).")

    save_state(state)


if __name__ == "__main__":
    main()
    
