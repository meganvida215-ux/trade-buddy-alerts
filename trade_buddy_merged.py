import json, os, time
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

STATE = Path(os.getenv("TRADE_BUDDY_STATE_FILE", "state.json"))
API_KEY = (os.getenv("TWELVE_DATA_API_KEY") or os.getenv("TWELVEDATA_API_KEY") or "").strip()
TG_TOKEN = (os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN") or "").strip()
TG_CHAT = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
SYMS = [s.strip().upper() for s in (os.getenv("TRADE_SYMBOLS") or "BTC/USD,XAU/USD,EUR/USD,GBP/USD").split(",") if s.strip()]

H4_TF = os.getenv("CRT_H4_INTERVAL", "4h").strip()
M15_TF = os.getenv("CRT_M15_INTERVAL", "15min").strip()
SCAN_TF = os.getenv("SCAN_INTERVAL", "15min").strip()
EMA_N = int(os.getenv("CRT_EMA_PERIOD", "20"))
WICK_MIN = float(os.getenv("CRT_MIN_WICK_RATIO", "0.40"))
RR_MIN = float(os.getenv("CRT_MIN_RR_TP2", "1.5"))
DISP_MULT = float(os.getenv("CRT_DISPLACEMENT_MULT", "1.6"))
PIERCE_MAX = float(os.getenv("CRT_MAX_BODY_PIERCE_FRAC", "0.25"))
COOL_SEC = int(os.getenv("CRT_SL_COOLDOWN_SECONDS", str(4 * 3600)))
POC_CRYPTO = float(os.getenv("POC_PROXIMITY_PCT", "0.35"))
POC_FX = float(os.getenv("FX_POC_PROXIMITY_PCT", "0.15"))
ALIGN_H4 = os.getenv("REQUIRE_SECONDARY_TREND_ALIGN", "true").lower() in {"1", "true", "yes"}
HEARTBEAT = os.getenv("SEND_HEARTBEAT", "false").lower() in {"1", "true", "yes"}
MAX_SPREAD = {"BTC/USD": 120.0, "XAU/USD": 2.5, "EUR/USD": 0.0008, "GBP/USD": 0.0010}

def is_crypto(sym): return any(t in sym.upper() for t in ("BTC", "ETH", "SOL", "XRP", "BNB", "USDT", "USDC"))
def fmt_px(sym, px):
    u = sym.upper()
    d = 3 if "JPY" in u else (5 if not is_crypto(u) and "/" in u else (2 if px >= 100 else (4 if px >= 1 else 5)))
    return f"{px:.{d}f}"

def load_state():
    base = {"crt_trades": {}, "cooldown_until": {}, "last_crt_candle": {}, "poc": {}, "v3": {}}
    if not STATE.exists(): return base
    try:
        raw = json.loads(STATE.read_text(encoding="utf-8"))
        for k in base:
            if isinstance(raw.get(k), dict): base[k] = raw[k]
    except Exception: pass
    return base

def save_state(st):
    if STATE.parent and str(STATE.parent) not in {"", "."}: STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(st, indent=2, sort_keys=True) + "\n", encoding="utf-8")

def fetch(sym, tf, n=120):
    if not API_KEY: raise RuntimeError("Missing TWELVE_DATA_API_KEY")
    q = urlencode({"symbol": sym, "interval": tf, "outputsize": n, "apikey": API_KEY})
    req = Request(f"https://api.twelvedata.com/time_series?{q}", headers={"User-Agent": "TB/1.2"})
    try:
        with urlopen(req, timeout=25) as r: p = json.loads(r.read().decode("utf-8"))
    except HTTPError as e: raise RuntimeError(f"HTTP {e.code}") from e
    if p.get("status") == "error" or "values" not in p: raise RuntimeError(p.get("message", "API error"))
    return [{"datetime": x["datetime"], "open": float(x["open"]), "high": float(x["high"]), "low": float(x["low"]), "close": float(x["close"]), "volume": float(x.get("volume") or 0.0)} for x in reversed(p["values"])]

def ema_list(vals, n):
    out = [None] * len(vals)
    if len(vals) < n: return out
    k = 2.0 / (n + 1.0)
    cur = sum(vals[:n]) / n
    out[n - 1] = cur
    for i in range(n, len(vals)):
        cur = vals[i] * k + cur * (1.0 - k)
        out[i] = cur
    return out

def ema_val(vals, n):
    for v in reversed(ema_list(vals, n)):
        if v is not None: return v
    return vals[-1] if vals else 0.0

def rsi_val(vals, n=14):
    if len(vals) <= n: return None
    g = [max(vals[i] - vals[i - 1], 0.0) for i in range(1, len(vals))]
    l = [max(vals[i - 1] - vals[i], 0.0) for i in range(1, len(vals))]
    ag, al = sum(g[:n]) / n, sum(l[:n]) / n
    for i in range(n, len(g)):
        ag, al = (ag * (n - 1) + g[i]) / n, (al * (n - 1) + l[i]) / n
    return 100.0 if al == 0 else 100.0 - (100.0 / (1.0 + ag / al))

def atr_val(cs, n=14):
    if len(cs) <= n: return None
    trs = [max(cs[i]["high"] - cs[i]["low"], abs(cs[i]["high"] - cs[i - 1]["close"]), abs(cs[i]["low"] - cs[i - 1]["close"])) for i in range(1, len(cs))]
    return sum(trs[-n:]) / n

def poc_val(cs, bins=24):
    if not cs: return None
    lo, hi = min(c["low"] for c in cs), max(c["high"] for c in cs)
    if hi <= lo: return cs[-1]["close"]
    step, w = (hi - lo) / bins, [0.0] * bins
    for c in cs:
        idx = min(bins - 1, max(0, int(((c["high"] + c["low"]) / 2.0 - lo) / step)))
        w[idx] += c["volume"] if c["volume"] > 0 else 1.0
    bi = max(range(bins), key=lambda i: w[i])
    return lo + (bi + 0.5) * step

def wick_ok(side, c):
    tot = c["high"] - c["low"]
    if tot <= 0: return False
    wk = (min(c["open"], c["close"]) - c["low"]) if side == "BUY" else (c["high"] - max(c["open"], c["close"]))
    return (wk / tot) >= WICK_MIN

def crt_ok(side, h4, m15, lo, hi, sp, sym):
    rng = hi - lo
    if len(h4) < 22 or len(m15) < 6 or rng <= 0 or sp > MAX_SPREAD.get(sym, 1e9): return False
    if side == "BUY" and h4[-2]["close"] < ema_val([c["close"] for c in h4[-30:-1]], EMA_N): return False
    if side == "SELL" and h4[-2]["close"] > ema_val([c["close"] for c in h4[-30:-1]], EMA_N): return False
    med_h4 = median([abs(c["close"] - c["open"]) for c in h4[-21:-1]])
    if med_h4 > 0 and abs(h4[-2]["close"] - h4[-2]["open"]) > 2.2 * med_h4:
        if (side == "BUY" and h4[-2]["close"] < h4[-2]["open"]) or (side == "SELL" and h4[-2]["close"] > h4[-2]["open"]): return False
    sw, ls = m15[-2], m15[-1]
    med_15 = median([abs(c["close"] - c["open"]) for c in m15[-21:-1]])
    if not wick_ok(side, sw) or med_15 <= 0 or abs(ls["close"] - ls["open"]) < DISP_MULT * med_15: return False
    if side == "BUY":
        return sw["close"] >= lo - PIERCE_MAX * rng and sw["low"] < lo and ls["close"] > lo and ls["close"] > ls["open"] and ls["close"] > max(c["high"] for c in m15[-4:-1])
    return sw["close"] <= hi + PIERCE_MAX * rng and sw["high"] > hi and ls["close"] < hi and ls["close"] < ls["open"] and ls["close"] < min(c["low"] for c in m15[-4:-1])

def tg(msg):
    if not TG_TOKEN or not TG_CHAT: return
    data = urlencode({"chat_id": TG_CHAT, "text": msg}).encode("utf-8")
    req = Request(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage", data=data, headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urlopen(req, timeout=20) as r: r.read()
    except HTTPError as e: raise RuntimeError(f"TG {e.code}") from e

def run_crt(sym, st, h4, m15):
    now, tr, cd = time.time(), st["crt_trades"], st["cooldown_until"]
    act = tr.get(sym)
    if act:
        px, side, en, sl, tp1, tp2 = m15[-1]["close"], act["side"], act["entry"], act["sl"], act["tp1"], act["tp2"]
        if (px <= sl) if side == "BUY" else (px >= sl):
            tag = "BE" if act.get("tp1_hit") and abs(sl - en) < 1e-9 else "SL"
            tg(f"TRADE CLOSED ({tag}) | {sym} {side}\nPrice hit {tag}: {fmt_px(sym, px)}")
            del tr[sym]
            if tag == "SL": cd[sym] = now + COOL_SEC
            return f"{sym}: crt_{tag.lower()}"
        if (px >= tp2) if side == "BUY" else (px <= tp2):
            tg(f"TRADE CLOSED (TP2) | {sym} {side}\nTarget hit: {fmt_px(sym, px)}")
            del tr[sym]
            return f"{sym}: crt_tp2"
        if ((px >= tp1) if side == "BUY" else (px <= tp1)) and not act.get("tp1_hit"):
            act["tp1_hit"], act["sl"] = True, en
            tg(f"TRADE UPDATE (TP1) | {sym} {side}\nSL -> BE ({fmt_px(sym, en)})")
            return f"{sym}: crt_be"
        return f"{sym}: crt_open"
    if now < cd.get(sym, 0): return f"{sym}: crt_cd"
    box = h4[-2]
    if st["last_crt_candle"].get(sym) == box["datetime"]: return f"{sym}: crt_dup"
    sw, ls = m15[-2], m15[-1]
    sp = abs(ls["close"] - sw["close"]) * 0.1
    side = "BUY" if (sw["low"] < box["low"] and ls["close"] > box["low"]) else ("SELL" if (sw["high"] > box["high"] and ls["close"] < box["high"]) else None)
    if not side or not crt_ok(side, h4, m15, box["low"], box["high"], sp, sym): return f"{sym}: crt_none"
    en, sl, tp2 = ls["close"], (sw["low"] if side == "BUY" else sw["high"]), (box["high"] if side == "BUY" else box["low"])
    tp1 = (en + tp2) / 2.0
    if (side == "BUY" and tp1 <= en) or (side == "SELL" and tp1 >= en) or abs(en - sl) <= 0 or abs(tp2 - en) / abs(en - sl) < RR_MIN: return f"{sym}: crt_skip"
    tr[sym] = {"side": side, "entry": en, "sl": sl, "tp1": tp1, "tp2": tp2, "tp1_hit": False}
    st["last_crt_candle"][sym] = box["datetime"]
    tg(f"CRT {side} | {sym}\nEntry: {fmt_px(sym, en)}\nSL: {fmt_px(sym, sl)}\nTP1: {fmt_px(sym, tp1)}\nTP2: {fmt_px(sym, tp2)}")
    return f"{sym}: crt_{side.lower()}"

def run_poc(sym, cs, h4_bias, st):
    if len(cs) < 30: return f"{sym}: poc_na"
    cl = cs[:-1]
    closes = [c["close"] for c in cl]
    e9, e21, r, a = ema_list(closes, 9)[-1], ema_list(closes, 21)[-1], rsi_val(closes), atr_val(cl)
    if None in (e9, e21, r, a): return f"{sym}: poc_na"
    ls, pv = cl[-1], cl[-2]
    day_cs = [c for c in cl if c["datetime"].startswith(ls["datetime"][:10])] or cl[-48:]
    dpoc, p24 = poc_val(day_cs), poc_val(cl[-48:])
    if not dpoc or not p24: return f"{sym}: poc_na"
    prox = POC_CRYPTO if is_crypto(sym) else POC_FX
    if abs(ls["close"] - dpoc) / dpoc * 100.0 > prox: return f"{sym}: poc_far"
    bull = pv["close"] < pv["open"] and ls["close"] > ls["open"] and ls["close"] > pv["high"] and r <= 55
    bear = pv["close"] > pv["open"] and ls["close"] < ls["open"] and ls["close"] < pv["low"] and r >= 45
    if not bull and not bear: return f"{sym}: poc_none"
    bias, side = ("BULLISH", "LONG") if bull else ("BEARISH", "SHORT")
    if ALIGN_H4 and h4_bias and h4_bias != bias: return f"{sym}: poc_skip"
    if st["poc"].get(sym) == ls["datetime"]: return f"{sym}: poc_dup"
    en = ls["close"]
    sl, tp1, tp2 = (en - 1.5 * a, en + 1.5 * a, en + 3.0 * a) if bull else (en + 1.5 * a, en - 1.5 * a, en - 3.0 * a)
    tg(f"POC {side} | {sym} ({SCAN_TF})\nEntry: {fmt_px(sym, en)} | SL: {fmt_px(sym, sl)}\nTP1: {fmt_px(sym, tp1)} | TP2: {fmt_px(sym, tp2)}\nRSI: {r:.1f} | POC: {fmt_px(sym, dpoc)}")
    st["poc"][sym] = ls["datetime"]
    return f"{sym}: poc_{side.lower()}"

def run_v3(sym, cs, h4_bias, st):
    if len(cs) < 26: return f"{sym}: v3_na"
    cl = cs[:-1]
    closes = [c["close"] for c in cl]
    e9s, e21s = ema_list(closes, 9), ema_list(closes, 21)
    if None in (e9s[-1], e21s[-1], e9s[-2], e21s[-2]): return f"{sym}: v3_na"
    r = round(rsi_val(closes) or 50.0, 1)
    bias = "BULLISH" if e9s[-1] > e21s[-1] else "BEARISH"
    sig = None
    if e9s[-2] <= e21s[-2] and e9s[-1] > e21s[-1]: sig = ("CROSSOVER", "BUY")
    elif e9s[-2] >= e21s[-2] and e9s[-1] < e21s[-1]: sig = ("CROSSOVER", "SELL")
    elif bias == "BULLISH" and 40.0 <= r <= 50.0: sig = ("PULLBACK", "BUY")
    elif bias == "BEARISH" and 50.0 <= r <= 60.0: sig = ("PULLBACK", "SELL")
    if not sig: return f"{sym}: v3_none"
    kind, side = sig
    if ALIGN_H4 and h4_bias and h4_bias != ("BULLISH" if side == "BUY" else "BEARISH"): return f"{sym}: v3_skip"
    key = f"{cl[-1]['datetime']}:{kind}:{side}"
    if st["v3"].get(sym) == key: return f"{sym}: v3_dup"
    tg(f"{kind} {side} | {sym} ({SCAN_TF})\nPrice: {fmt_px(sym, closes[-1])} | RSI: {r}")
    st["v3"][sym] = key
    return f"{sym}: v3_{kind.lower()}_{side.lower()}"

def main():
    st, out = load_state(), []
    for sym in SYMS:
        try:
            h4 = fetch(sym, H4_TF, 60)
            m15 = fetch(sym, M15_TF, 120)
            sc = m15 if SCAN_TF == M15_TF else fetch(sym, SCAN_TF, 120)
            h4_bias = ("BULLISH" if h4[-2]["close"] >= ema_val([c["close"] for c in h4[:-1]], EMA_N) else "BEARISH") if len(h4) >= EMA_N + 2 else None
            out += [run_crt(sym, st, h4, m15), run_poc(sym, sc, h4_bias, st), run_v3(sym, sc, h4_bias, st)]
        except Exception as e:
            out.append(f"{sym}: err({e})")
    save_state(st)
    if HEARTBEAT: tg(f"Heartbeat ({datetime.now(timezone.utc).strftime('%H:%M UTC')})\n" + "\n".join(out))
    print("\n".join(out))

if __name__ == "__main__":
    main()
    
