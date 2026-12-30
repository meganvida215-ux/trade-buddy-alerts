import os
import json
import requests
import pandas as pd
import yfinance as yf
from datetime import datetime, timezone

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
STATE_FILE = "state.json"

# Multi-pair watchlist
# NOTE: Gold (GC=F) starts with shadow=True so it labels alerts [SHADOW] for testing.
PAIRS = [
    {"symbol": "BTC-USD",  "label": "BTCUSD",  "shadow": False, "min_sweep_pct": 0.0005, "buffer_pct": 0.0008, "decimals": 2},
    {"symbol": "GC=F",     "label": "XAUUSD",  "shadow": True,  "min_sweep_pct": 0.0003, "buffer_pct": 0.0006, "decimals": 2},
    {"symbol": "EURUSD=X", "label": "EURUSD",  "shadow": False, "min_sweep_pct": 0.0001, "buffer_pct": 0.0002, "decimals": 5},
    {"symbol": "GBPUSD=X", "label": "GBPUSD",  "shadow": False, "min_sweep_pct": 0.0001, "buffer_pct": 0.0002, "decimals": 5},
]


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r") as f:
            return json.load(f)
    return {"active_trades": {}, "alerted_ranges": {}}


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


def send_telegram(message: str):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("Missing Telegram credentials. Message would be:\n" + message)
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    resp = requests.post(url, json=payload, timeout=15)
    resp.raise_for_status()


def send_manual_heartbeat(results: list[str]):
    """Sends a one-time test ping ONLY when manually triggered via Run workflow."""
    if os.getenv("GITHUB_EVENT_NAME") != "workflow_dispatch":
        return

    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    summary = "\n".join(results) if results else "Scan completed"
    msg = (
        f"💓 <b>Trade Buddy Heartbeat</b>\n"
        f"Time: <code>{now_utc}</code>\n"
        f"{summary}"
    )
    send_telegram(msg)


def fetch_ohlc(symbol: str, interval: str, period: str) -> pd.DataFrame:
    df = yf.download(symbol, interval=interval, period=period, progress=False, auto_adjust=False)
    if df.empty:
        return df
    # Flatten MultiIndex columns if yfinance returns them
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    return df.dropna()


def build_4h_range(df_1h: pd.DataFrame):
    """Resamples 1h data into 4h candles and returns the previous COMPLETED 4h candle."""
    df_4h = df_1h.resample("4h").agg({
        "Open": "first",
        "High": "max",
        "Low": "min",
        "Close": "last",
    }).dropna()

    if len(df_4h) < 3:
        return None
    # Use -2 because -1 is the currently forming 4h candle
    prev = df_4h.iloc[-2]
    range_id = prev.name.isoformat()
    crt_high = float(prev["High"])
    crt_low = float(prev["Low"])
    mid_50 = (crt_high + crt_low) / 2.0
    return range_id, crt_high, crt_low, mid_50


def manage_active_trade(pair, df_15m, state):
    """Sends TRADE management alerts (TP1, TP2, SL) for an open setup."""
    label = pair["label"]
    dec = pair["decimals"]
    active = state["active_trades"].get(label)
    if not active:
        return

    latest = df_15m.iloc[-1]
    high = float(latest["High"])
    low = float(latest["Low"])
    side = active["side"]
    sl = active["sl"]
    tp1 = active["tp1"]
    tp2 = active["tp2"]
    tag = "[SHADOW] " if active.get("shadow") else ""

    if side == "BUY":
        if low <= sl:
            send_telegram(f"🛑 <b>{tag}TRADE CLOSED (SL)</b> | {label} BUY\nPrice hit SL: <code>{sl:.{dec}f}</code>")
            del state["active_trades"][label]
        elif high >= tp2:
            send_telegram(f"🎯 <b>{tag}TRADE CLOSED (TP2)</b> | {label} BUY\nFull CRT High target hit: <code>{tp2:.{dec}f}</code>")
            del state["active_trades"][label]
        elif not active.get("tp1_hit") and high >= tp1:
            active["tp1_hit"] = True
            active["sl"] = active["entry"]  # Trail SL to breakeven
            send_telegram(
                f"📌 <b>{tag}TRADE UPDATE (TP1)</b> | {label} BUY\n"
                f"50% midpoint hit: <code>{tp1:.{dec}f}</code>\n"
                f"Action: Take partial profit &amp; move SL to BE (<code>{active['entry']:.{dec}f}</code>)"
            )

    elif side == "SELL":
        if high >= sl:
            send_telegram(f"🛑 <b>{tag}TRADE CLOSED (SL)</b> | {label} SELL\nPrice hit SL: <code>{sl:.{dec}f}</code>")
            del state["active_trades"][label]
        elif low <= tp2:
            send_telegram(f"🎯 <b>{tag}TRADE CLOSED (TP2)</b> | {label} SELL\nFull CRT Low target hit: <code>{tp2:.{dec}f}</code>")
            del state["active_trades"][label]
        elif not active.get("tp1_hit") and low <= tp1:
            active["tp1_hit"] = True
            active["sl"] = active["entry"]  # Trail SL to breakeven
            send_telegram(
                f"📌 <b>{tag}TRADE UPDATE (TP1)</b> | {label} SELL\n"
                f"50% midpoint hit: <code>{tp1:.{dec}f}</code>\n"
                f"Action: Take partial profit &amp; move SL to BE (<code>{active['entry']:.{dec}f}</code>)"
            )


def check_crt_signal(pair, df_1h, df_15m, state):
    label = pair["label"]
    dec = pair["decimals"]
    if label in state["active_trades"]:
        return  # Already managing an active trade on this pair

    crt = build_4h_range(df_1h)
    if not crt:
        return

    range_id, crt_high, crt_low, mid_50 = crt
    alert_key = f"{label}:{range_id}"
    if state["alerted_ranges"].get(label) == alert_key:
        return  # Cooldown: already alerted this exact 4H range

    if len(df_15m) < 4:
        return

    # Use last completed 15m candle (-2) so we NEVER fire on a live wick
    c_prev = df_15m.iloc[-3]
    c_curr = df_15m.iloc[-2]
    c_high = float(c_curr["High"])
    c_low = float(c_curr["Low"])
    c_close = float(c_curr["Close"])
    p_high = float(c_prev["High"])
    p_low = float(c_prev["Low"])

    min_sweep = crt_high * pair["min_sweep_pct"]
    buf = crt_high * pair["buffer_pct"]
    tag = "[SHADOW] " if pair["shadow"] else ""

    # CRT BUY: Swept below CRT Low + CLOSED back inside + broke prior 15m high (mini MSS)
    swept_low = c_low < (crt_low - min_sweep)
    closed_inside_bull = c_close > crt_low and c_close < mid_50
    bull_shift = c_close > p_high

    if swept_low and closed_inside_bull and bull_shift:
        sl = c_low - buf
        entry = c_close
        msg = (
            f"🟢 <b>{tag}CRT BUY</b> | {label}\n"
            f"Entry: <code>{entry:.{dec}f}</code>\n"
            f"SL: <code>{sl:.{dec}f}</code>\n"
            f"TP1 (50%): <code>{mid_50:.{dec}f}</code>\n"
            f"TP2 (CRT High): <code>{crt_high:.{dec}f}</code>\n"
            f"Range Low swept: <code>{crt_low:.{dec}f}</code>"
        )
        send_telegram(msg)
        state["alerted_ranges"][label] = alert_key
        state["active_trades"][label] = {
            "side": "BUY",
            "entry": entry,
            "sl": sl,
            "tp1": mid_50,
            "tp2": crt_high,
            "tp1_hit": False,
            "shadow": pair["shadow"],
            "opened_at": datetime.now(timezone.utc).isoformat(),
        }
        return

    # CRT SELL: Swept above CRT High + CLOSED back inside + broke prior 15m low (mini MSS)
    swept_high = c_high > (crt_high + min_sweep)
    closed_inside_bear = c_close < crt_high and c_close > mid_50
    bear_shift = c_close < p_low

    if swept_high and closed_inside_bear and bear_shift:
        sl = c_high + buf
        entry = c_close
        msg = (
            f"🔴 <b>{tag}CRT SELL</b> | {label}\n"
            f"Entry: <code>{entry:.{dec}f}</code>\n"
            f"SL: <code>{sl:.{dec}f}</code>\n"
            f"TP1 (50%): <code>{mid_50:.{dec}f}</code>\n"
            f"TP2 (CRT Low): <code>{crt_low:.{dec}f}</code>\n"
            f"Range High swept: <code>{crt_high:.{dec}f}</code>"
        )
        send_telegram(msg)
        state["alerted_ranges"][label] = alert_key
        state["active_trades"][label] = {
            "side": "SELL",
            "entry": entry,
            "sl": sl,
            "tp1": mid_50,
            "tp2": crt_low,
            "tp1_hit": False,
            "shadow": pair["shadow"],
            "opened_at": datetime.now(timezone.utc).isoformat(),
        }


def main():
    state = load_state()
    scan_summary = []

    for pair in PAIRS:
        label = pair["label"]
        try:
            df_1h = fetch_ohlc(pair["symbol"], interval="1h", period="10d")
            df_15m = fetch_ohlc(pair["symbol"], interval="15m", period="5d")
            if df_1h.empty or df_15m.empty:
                line = f"{label}: NO DATA"
                print(line)
                scan_summary.append(line)
                continue

            manage_active_trade(pair, df_15m, state)
            check_crt_signal(pair, df_1h, df_15m, state)
            line = f"{label}: ok (15m={len(df_15m)})"
            print(line)
            scan_summary.append(line)
        except Exception as e:
            # Errors stay in GitHub Actions logs only — never spammed to your signal chat
            line = f"{label}: ERR ({e})"
            print(f"Error processing {label}: {e}")
            scan_summary.append(line)

    save_state(state)
    send_manual_heartbeat(scan_summary)


if __name__ == "__main__":
    main()
    a
