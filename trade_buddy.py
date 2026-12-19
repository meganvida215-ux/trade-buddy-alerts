import os
import requests
from datetime import datetime, timezone

TWELVE_DATA_URL = "https://api.twelvedata.com/time_series"
TWELVE_DATA_API_KEY = os.environ["TWELVE_DATA_API_KEY"]
TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

SYMBOL = os.getenv("SYMBOL", "BTC/USD")
DISPLAY_PAIR = os.getenv("DISPLAY_PAIR", "BTC/USD")
INTERVAL = "30min"
REQUIRE_POC_GATE = os.getenv("REQUIRE_POC_GATE", "true").lower() == "true"


def fetch_klines(symbol: str = SYMBOL, interval: str = INTERVAL, limit: int = 120):
    td_symbol = symbol if "/" in symbol else f"{symbol[:3]}/{symbol[3:]}"
    resp = requests.get(
        TWELVE_DATA_URL,
        params={
            "symbol": td_symbol,
            "interval": interval,
            "outputsize": limit,
            "timezone": "UTC",
            "apikey": TWELVE_DATA_API_KEY,
        },
        timeout=15,
    )
    resp.raise_for_status()
    payload = resp.json()
    if payload.get("status") == "error":
        raise RuntimeError(f"Twelve Data error: {payload.get('message')}")

    values = list(reversed(payload.get("values", [])))
    candles = []
    for row in values:
        dt = datetime.strptime(row["datetime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        open_ms = int(dt.timestamp() * 1000)
        candles.append({
            "open_time": open_ms,
            "open": float(row["open"]),
            "high": float(row["high"]),
            "low": float(row["low"]),
            "close": float(row["close"]),
            "volume": float(row.get("volume") or 0.0),
            "close_time": open_ms + 30 * 60 * 1000 - 1,
        })
    return candles
