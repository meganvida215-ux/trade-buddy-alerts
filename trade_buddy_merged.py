import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from typing import Any, Dict, List, Optional, Tuple
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

STATE_FILE = Path(os.getenv("TRADE_BUDDY_STATE_FILE", "trade_buddy_merged_state.json"))
TWELVE_DATA_API_KEY = (
    os.getenv("TWELVE_DATA_API_KEY") or os.getenv("TWELVEDATA_API_KEY") or ""
).strip()
TELEGRAM_BOT_TOKEN = (
    os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN") or ""
).strip()
TELEGRAM_CHAT_ID = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()

SYMBOLS = [
    s.strip().upper()
    for s in (os.getenv("TRADE_SYMBOLS") or "BTC/USD,XAU/USD,EUR/USD,GBP/USD").split(",")
    if s.strip()
]

# CRT settings
CRT_H4_INTERVAL = os.getenv("CRT_H4_INTERVAL", "4h").strip()
CRT_M15_INTERVAL = os.getenv("CRT_M15_INTERVAL", "15min").strip()
EMA_PERIOD = int(os.getenv("CRT_EMA_PERIOD", "20"))
MIN_WICK_RATIO = float(os.getenv("CRT_MIN_WICK_RATIO", "0.40"))
MIN_RR_TP2 = float(os.getenv("CRT_MIN_RR_TP2", "1.5"))
DISPLACEMENT_MULT = float(os.getenv("CRT_DISPLACEMENT_MULT", "1.6"))
MAX_BODY_PIERCE_FRAC = float(os.getenv("CRT_MAX_BODY_PIERCE_FRAC", "0.25"))
SL_COOLDOWN_SECONDS = int(os.getenv("CRT_SL_COOLDOWN_SECONDS", str(4 * 3600)))
SEND_HEARTBEAT = os.getenv("SEND_HEARTBEAT", "false").strip().lower() in {"1", "true", "yes"}

# POC reversal + Crossover / Pullback settings
SCAN_INTERVAL = os.getenv("SCAN_INTERVAL", "30min").strip()
POC_PROXIMITY_PCT = float(os.getenv("POC_PROXIMITY_PCT", "0.35"))
FX_POC_PROXIMITY_PCT = float(os.getenv("FX_POC_PROXIMITY_PCT", "0.15"))
PULLBACK_BUY_RSI_MIN = float(os.getenv("PULLBACK_BUY_RSI_MIN", "40.0"))
PULLBACK_BUY_RSI_MAX = float(os.getenv("PULLBACK_BUY_RSI_MAX", "50.0"))
PULLBACK_SELL_RSI_MIN = float(os.getenv("PULLBACK_SELL_RSI_MIN", "50.0"))
PULLBACK_SELL_RSI_MAX = float(os.getenv("PULLBACK_SELL_RSI_MAX", "60.0"))
REQUIRE_SECONDARY_TREND_ALIGN = os.getenv(
    "REQUIRE_SECONDARY_TREND_ALIGN", "true"
).strip().lower() in {"1", "true", "yes"}

MAX_SPREAD: Dict[str, float] = {
    "BTC/USD": 120.0,
    "XAU/USD": 2.5,
    "EUR/USD": 0.0008,
    "GBP/USD": 0.0010,
}


def is_crypto_symbol(symbol: str) -> bool:
    s = symbol.upper()
    return any(tok in s for tok in ("BTC", "ETH", "SOL", "XRP", "BNB", "USDT", "USDC"))


def price_decimals(symbol: str, price: float) -> int:
    s = symbol.upper()
    if "JPY" in s:
        return 3
    if not is_crypto_symbol(s) and "/" in s:
        return 5
    if price >= 100:
        return 2
    if price >= 1:
        return 4
    return 5


def fmt_px(symbol: str, value: float) -> str:
    return f"{value:.{price_decimals(symbol, value)}f}"


def default_state() -> Dict[str, Any]:
    return {
        "crt_trades": {},
        "cooldown_until": {},
        "last_crt_candle": {},
        "poc": {},
        "v3": {},
    }


def load_state(path: Path = STATE_FILE) -> Dict[str, Any]:
    base = default_state()
    if not path.exists():
        return base
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return base
        for key in base:
            if isinstance(raw.get(key), dict):
                base[key] = raw[key]
        return base
    except Exception:
        return base


def save_state(state: Dict[str, Any], path: Path = STATE_FILE) -> None:
    path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _http_get_json(url: str) -> Dict[str, Any]:
    req = Request(url, headers={"User-Agent": "TradeBuddyMerged/1.0"})
    try:
        with urlopen(req, timeout=25) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code}: {body[:300]}") from exc


def fetch_candles(symbol: str, interval: str, outputsize: int = 120) -> List[Dict[str, Any]]:
    if not TWELVE_DATA_API_KEY:
        raise RuntimeError("Missing TWELVE_DATA_API_KEY / TWELVEDATA_API_KEY")
    params = urlencode(
        {
            "symbol": symbol,
            "interval": interval,
            "outputsize": outputsize,
            "apikey": TWELVE_DATA_API_KEY,
        }
    )
    url = f"https://api.twelvedata.com/time_series?{params}"
    payload = _http_get_json(url)
    if payload.get("status") == "error" or "values" not in payload:
        raise RuntimeError(f"Twelve Data error for {symbol} ({interval}): {payload.get('message', payload)}")

    candles: List[Dict[str, Any]] = []
    for row in reversed(payload["values"]):
        candles.append(
            {
                "datetime": row["datetime"],
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "volume": float(row.get("volume") or 0.0),
            }
        )
    return candles


def ema_series(values: List[float], period: int) -> List[Optional[float]]:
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


def ema_scalar(values: List[float], period: int) -> float:
    series = ema_series(values, period)
    for v in reversed(series):
        if v is not None:
            return v
    return values[-1] if values else 0.0


def rsi(values: List[float], period: int = 14) -> Optional[float]:
    if len(values) <= period:
        return None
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


def atr(candles: List[Dict[str, Any]], period: int = 14) -> Optional[float]:
    if len(candles) <= period:
        return None
    trs = []
    for i in range(1, len(candles)):
        c = candles[i]
        prev_close = candles[i - 1]["close"]
        trs.append(max(c["high"] - c["low"], abs(c["high"] - prev_close), abs(c["low"] - prev_close)))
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


def has_rejection_wick(side: str, candle: Dict[str, float]) -> bool:
    total = candle["high"] - candle["low"]
    if total <= 0:
        return False
    if side == "BUY":
        wick = min(candle["open"], candle["close"]) - candle["low"]
    else:
        wick = candle["high"] - max(candle["open"], candle["close"])
    return (wick / total) >= MIN_WICK_RATIO


def passes_crt_filters(
    side: str,
    h4_candles: List[Dict[str, float]],
    m15_candles: List[Dict[str, float]],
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

    h4_closes = [c["close"] for c in h4_candles[-30:-1]]
    h4_ema = ema_scalar(h4_closes, EMA_PERIOD)
    last_h4_close = h4_candles[-2]["close"]
    if side == "BUY" and last_h4_close < h4_ema:
        return False
    if side == "SELL" and last_h4_close > h4_ema:
        return False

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

    if not has_rejection_wick(side, sweep_15):
        return False

    m15_bodies = [abs(c["close"] - c["open"]) for c in m15_candles[-21:-1]]
    med_15_body = median(m15_bodies)
    last_15_body = abs(last_15["close"] - last_15["open"])
    if med_15_body <= 0 or last_15_body < DISPLACEMENT_MULT * med_15_body:
        return False

    if side == "BUY":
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


def send_telegram(message: str) -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("Telegram env vars missing; skipping send.")
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = urlencode({"chat_id": TELEGRAM_CHAT_ID, "text": message}).encode("utf-8")
    req = Request(
        url,
        data=payload,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "TradeBuddyMerged/1.0",
        },
    )
    try:
        with urlopen(req, timeout=20) as resp:
            resp.read()
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Telegram HTTP {exc.code}: {body[:300]}") from exc


def evaluate_crt(
    symbol: str,
    state: Dict[str, Any],
    h4_candles: List[Dict[str, float]],
    m15_candles: List[Dict[str, float]],
) -> str:
    now_ts = time.time()
    trades = state["crt_trades"]
    cooldowns = state["cooldown_until"]

    # 1. Manage open CRT trade first
    active = trades.get(symbol)
    if active:
        last_close = m15_candles[-1]["close"]
        side = active["side"]
        entry = active["entry"]
        sl = active["sl"]
        tp1 = active["tp1"]
        tp2 = active["tp2"]

        hit_sl = (last_close <= sl) if side == "BUY" else (last_close >= sl)
        hit_tp2 = (last_close >= tp2) if side == "BUY" else (last_close <= tp2)
        hit_tp1 = (last_close >= tp1) if side == "BUY" else (last_close <= tp1)

        if hit_sl:
            tag = "BE" if active.get("tp1_hit") and abs(sl - entry) < 1e-9 else "SL"
            send_telegram(
                f"TRADE CLOSED ({tag}) | {symbol} {side}\n"
                f"Price hit {tag}: {fmt_px(symbol, last_close)}"
            )
            del trades[symbol]
            if tag == "SL":
                cooldowns[symbol] = now_ts + SL_COOLDOWN_SECONDS
            return f"{symbol}: crt_closed_{tag.lower()}"

        if hit_tp2:
            send_telegram(
                f"TRADE CLOSED (TP2) | {symbol} {side}\n"
                f"Target hit: {fmt_px(symbol, last_close)}"
            )
            del trades[symbol]
            return f"{symbol}: crt_closed_tp2"

        if hit_tp1 and not active.get("tp1_hit"):
            active["tp1_hit"] = True
            active["sl"] = entry
            send_telegram(
                f"TRADE UPDATE (TP1) | {symbol} {side}\n"
                f"50% midpoint hit: {fmt_px(symbol, last_close)}\n"
                f"Action: Edit SL to breakeven ({fmt_px(symbol, entry)})"
            )
            return f"{symbol}: crt_tp1_be"

        return f"{symbol}: crt_open"

    # 2. Cooldown check
    if now_ts < cooldowns.get(symbol, 0):
        return f"{symbol}: crt_cooldown"

    if len(h4_candles) < 22 or len(m15_candles) < 6:
        return f"{symbol}: crt_insufficient_data"

    box = h4_candles[-2]
    box_id = box["datetime"]
    if state["last_crt_candle"].get(symbol) == box_id:
        return f"{symbol}: crt_duplicate_box"

    range_low, range_high = box["low"], box["high"]
    sweep_15 = m15_candles[-2]
    last_15 = m15_candles[-1]
    spread = abs(m15_candles[-1]["close"] - m15_candles[-2]["close"]) * 0.1

    side: Optional[str] = None
    if sweep_15["low"] < range_low and last_15["close"] > range_low:
        side = "BUY"
    elif sweep_15["high"] > range_high and last_15["close"] < range_high:
        side = "SELL"

    if not side or not passes_crt_filters(side, h4_candles, m15_candles, range_low, range_high, spread, symbol):
        return f"{symbol}: crt_no_setup"

    entry = last_15["close"]
    sl = sweep_15["low"] if side == "BUY" else sweep_15["high"]
    tp2 = range_high if side == "BUY" else range_low
    tp1 = (entry + tp2) / 2.0

    # Guard against inverted/stale TP1
    if (side == "BUY" and tp1 <= entry) or (side == "SELL" and tp1 >= entry):
        return f"{symbol}: crt_skip_tp1"

    risk = abs(entry - sl)
    reward_tp2 = abs(tp2 - entry)
    if risk <= 0 or (reward_tp2 / risk) < MIN_RR_TP2:
        return f"{symbol}: crt_skip_low_rr"

    trades[symbol] = {
        "side": side,
        "entry": entry,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "tp1_hit": False,
        "box_id": box_id,
    }
    state["last_crt_candle"][symbol] = box_id

    send_telegram(
        f"CRT {side} | {symbol}\n"
        f"Entry: {fmt_px(symbol, entry)}\n"
        f"SL: {fmt_px(symbol, sl)}\n"
        f"TP1 (50%): {fmt_px(symbol, tp1)}\n"
        f"TP2 (CRT): {fmt_px(symbol, tp2)}\n"
        f"Range swept: {fmt_px(symbol, sweep_15['low'] if side == 'BUY' else sweep_15['high'])}"
    )
    return f"{symbol}: crt_{side.lower()}"


def evaluate_poc_reversal(
    symbol: str,
    candles: List[Dict[str, Any]],
    h4_trend: Optional[str],
    state: Dict[str, Any],
) -> str:
    if len(candles) < 30:
        return f"{symbol}: poc_insufficient_data"

    closed = candles[:-1]
    closes = [c["close"] for c in closed]
    ema9_list = ema_series(closes, 9)
    ema21_list = ema_series(closes, 21)
    ema9 = ema9_list[-1]
    ema21 = ema21_list[-1]
    rsi14 = rsi(closes, 14)
    atr14 = atr(closed, 14)
    if ema9 is None or ema21 is None or rsi14 is None or atr14 is None:
        return f"{symbol}: poc_no_indicators"

    last = closed[-1]
    prev = closed[-2]
    day_tag = last["datetime"][:10]
    daily_candles = [c for c in closed if c["datetime"].startswith(day_tag)] or closed[-48:]
    daily_poc = approx_poc(daily_candles)
    poc_24h = approx_poc(closed[-48:])
    if daily_poc is None or poc_24h is None or daily_poc <= 0:
        return f"{symbol}: poc_no_level"

    poc_prox = POC_PROXIMITY_PCT if is_crypto_symbol(symbol) else FX_POC_PROXIMITY_PCT
    near_poc = (abs(last["close"] - daily_poc) / daily_poc * 100.0) <= poc_prox

    bullish = (
        prev["close"] < prev["open"]
        and last["close"] > last["open"]
        and last["close"] > prev["high"]
        and near_poc
        and rsi14 <= 55
    )
    bearish = (
        prev["close"] > prev["open"]
        and last["close"] < last["open"]
        and last["close"] < prev["low"]
        and near_poc
        and rsi14 >= 45
    )
    if not bullish and not bearish:
        return f"{symbol}: poc_no_setup"

    side = "LONG" if bullish else "SHORT"
    bias = "BULLISH" if bullish else "BEARISH"
    if REQUIRE_SECONDARY_TREND_ALIGN and h4_trend and h4_trend != bias:
        return f"{symbol}: poc_counter_trend_skipped"

    if state["poc"].get(symbol) == last["datetime"]:
        return f"{symbol}: poc_duplicate"

    entry = last["close"]
    sl = entry - 1.5 * atr14 if bullish else entry + 1.5 * atr14
    tp1 = entry + 1.5 * atr14 if bullish else entry - 1.5 * atr14
    tp2 = entry + 3.0 * atr14 if bullish else entry - 3.0 * atr14

    send_telegram(
        f"REVERSAL + POC ({side}) | {symbol} ({SCAN_INTERVAL})\n"
        f"Candle: {last['datetime']} UTC | Bias: {bias}\n"
        f"Entry: {fmt_px(symbol, entry)}\n"
        f"SL: {fmt_px(symbol, sl)} | TP1: {fmt_px(symbol, tp1)} | TP2: {fmt_px(symbol, tp2)}\n"
        f"EMA9: {fmt_px(symbol, ema9)} | EMA21: {fmt_px(symbol, ema21)} | RSI14: {rsi14:.1f}\n"
        f"Daily POC: {fmt_px(symbol, daily_poc)} | 24h POC: {fmt_px(symbol, poc_24h)}"
    )
    state["poc"][symbol] = last["datetime"]
    return f"{symbol}: poc_{side.lower()}"


def evaluate_crossover_pullback(
    symbol: str,
    candles: List[Dict[str, Any]],
    h4_trend: Optional[str],
    state: Dict[str, Any],
) -> str:
    if len(candles) < 26:
        return f"{symbol}: v3_insufficient_data"

    closed = candles[:-1]
    closes = [c["close"] for c in closed]
    times = [c["datetime"] for c in closed]

    ema9_s = ema_series(closes, 9)
    ema21_s = ema_series(closes, 21)
    if ema9_s[-1] is None or ema21_s[-1] is None or ema9_s[-2] is None or ema21_s[-2] is None:
        return f"{symbol}: v3_no_ema"

    ema9_now, ema21_now = ema9_s[-1], ema21_s[-1]
    ema9_prev, ema21_prev = ema9_s[-2], ema21_s[-2]
    rsi14_raw = rsi(closes, 14)
    rsi14 = round(rsi14_raw if rsi14_raw is not None else 50.0, 1)
    candle_time = times[-1]
    close_now = closes[-1]
    bias = "BULLISH" if ema9_now > ema21_now else "BEARISH"

    signal: Optional[Tuple[str, str]] = None
    if ema9_prev <= ema21_prev and ema9_now > ema21_now:
        signal = ("CROSSOVER", "BUY")
    elif ema9_prev >= ema21_prev and ema9_now < ema21_now:
        signal = ("CROSSOVER", "SELL")
    elif bias == "BULLISH" and PULLBACK_BUY_RSI_MIN <= rsi14 <= PULLBACK_BUY_RSI_MAX:
        signal = ("PULLBACK", "BUY")
    elif bias == "BEARISH" and PULLBACK_SELL_RSI_MIN <= rsi14 <= PULLBACK_SELL_RSI_MAX:
        signal = ("PULLBACK", "SELL")

    if not signal:
        return f"{symbol}: v3_no_setup"

    sig_type, side = signal
    expected_trend = "BULLISH" if side == "BUY" else "BEARISH"
    if REQUIRE_SECONDARY_TREND_ALIGN and h4_trend and h4_trend != expected_trend:
        return f"{symbol}: v3_counter_trend_skipped"

    key = f"{candle_time}:{sig_type}:{side}"
    if state["v3"].get(symbol) == key:
        return f"{symbol}: v3_duplicate"

    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    send_telegram(
        f"{sig_type} — {side} | {symbol} ({SCAN_INTERVAL})\n"
        f"Price: {fmt_px(symbol, close_now)} | Bias: {bias}\n"
        f"EMA9: {fmt_px(symbol, ema9_now)} | EMA21: {fmt_px(symbol, ema21_now)} | RSI14: {rsi14}\n"
        f"Candle: {candle_time} ({now_utc})"
    )
    state["v3"][symbol] = key
    return f"{symbol}: v3_{sig_type.lower()}_{side.lower()}"


def main() -> None:
    state = load_state()
    summary: List[str] = []

    for symbol in SYMBOLS:
        try:
            h4 = fetch_candles(symbol, CRT_H4_INTERVAL, outputsize=60)
            m15 = fetch_candles(symbol, CRT_M15_INTERVAL, outputsize=120)
            scan = (
                m15
                if SCAN_INTERVAL == CRT_M
