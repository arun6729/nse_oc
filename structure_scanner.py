"""
F&O scanner for the swing-structure checklist: HH/HL/LH/LL, supply/demand zones, round numbers.
Signals use completed candles only. A swing counts only after PIVOT candles have closed beyond it.
Sell signals are the buy rules applied to the price series turned upside down.
"""
import csv
import io
import math
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time as dtime
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import streamlit as st

IST = ZoneInfo("Asia/Kolkata")

# Numbers the checklist does not specify. Change them here.
PIVOT = 3          # candles on each side that make a swing high / low
NEAR = 0.25        # "inside or near" = within this many ATR
MAX_STOP = 2.0     # skip if the stop is further than this many ATR
STRONG = 2.0       # a "strong" zone was followed by a move of at least this many ATR
BOS_AGE = 12       # a break of structure must be at most this many candles old
BUFFER = 0.1       # stop sits this many ATR beyond the zone / swing

TIMEFRAMES = {"15 Min": ("15m", "60d", 15), "1 Hour": ("60m", "6mo", 60), "Daily": ("1d", "2y", None)}


def round_step(price):
    price = abs(price)
    return 10 if price < 200 else 50 if price < 2000 else 100 if price < 5000 else 500


def next_round(price):
    """First round number above `price` (also correct for the mirrored, negative series)."""
    step = round_step(price)
    return (math.floor(price / step) + 1) * step


def atr(df, length=14):
    prev = df["close"].shift()
    tr = pd.concat([df["high"] - df["low"], (df["high"] - prev).abs(), (df["low"] - prev).abs()], axis=1).max(axis=1)
    return float(tr.ewm(alpha=1 / length, adjust=False).mean().iloc[-1])


def swings(df):
    """Positions of confirmed swing highs and swing lows."""
    high, low = df["high"].to_numpy(), df["low"].to_numpy()
    highs, lows = [], []
    for i in range(PIVOT, len(df) - PIVOT):
        if high[i] > high[i - PIVOT:i].max() and high[i] >= high[i + 1:i + PIVOT + 1].max():
            highs.append(i)
        if low[i] < low[i - PIVOT:i].min() and low[i] <= low[i + 1:i + PIVOT + 1].min():
            lows.append(i)
    return highs, lows


def structure(df, highs, lows):
    """(trend, broken). `broken` = a close has gone through the swing that protects the trend."""
    if len(highs) < 2 or len(lows) < 2:
        return "Range", False
    h1, h2 = df["high"].iloc[highs[-2]], df["high"].iloc[highs[-1]]
    l1, l2 = df["low"].iloc[lows[-2]], df["low"].iloc[lows[-1]]
    close = df["close"]
    if h2 > h1 and l2 > l1:
        return "Uptrend", bool((close.iloc[lows[-1] + 1:] < l2).any())
    if h2 < h1 and l2 < l1:
        return "Downtrend", bool((close.iloc[highs[-1] + 1:] > h2).any())
    return "Range", False


def demand_zones(df, lows, size):
    """Unbroken zones from swing low to the bottom of that candle's body, newest first."""
    zones = []
    for i in reversed(lows):
        bottom = float(df["low"].iloc[i])
        top = float(min(df["open"].iloc[i], df["close"].iloc[i]))
        if (df["close"].iloc[i + 1:] < bottom).any():
            continue  # invalidated by a close below it
        strong = float(df["high"].iloc[i:i + 11].max()) - bottom >= STRONG * size
        zones.append({"low": bottom, "high": max(top, bottom + 0.1 * size), "strong": strong, "at": i})
    return zones


def bullish_candle(df):
    """Name of the confirmation pattern on the last candle, or None."""
    o, h, l, c = (float(df[k].iloc[-1]) for k in ("open", "high", "low", "close"))
    po, pc = float(df["open"].iloc[-2]), float(df["close"].iloc[-2])
    span = h - l
    if span <= 0:
        return None
    if c > o and pc < po and c >= po and o <= pc:
        return "Engulfing"
    wick, body = min(o, c) - l, abs(c - o)
    if wick >= 0.5 * span and c >= h - span / 3:
        return "Pin bar" if wick >= 2 * body else "Rejection wick"
    return None


def buy_setup(df):
    """The buy side of the checklist on the last completed candle: (signal or None, reason)."""
    size = atr(df)
    highs, lows = swings(df)
    if size <= 0 or len(highs) < 2 or len(lows) < 2:
        return None, "Not enough swings"
    trend, broken = structure(df, highs, lows)
    pattern = bullish_candle(df)
    if not pattern:
        return None, "No confirmation candle"
    entry = float(df["close"].iloc[-1])
    touch = float(df["low"].iloc[-2:].min())  # the confirming candle or the one before it
    near = NEAR * size
    zones = demand_zones(df, lows, size)
    zone = next((z for z in zones if touch <= z["high"] + near and entry > z["low"]), None)

    kind, stop_base = None, None
    last_low = float(df["low"].iloc[lows[-1]])
    if trend == "Uptrend" and not broken and zone and touch >= last_low - near:
        kind, stop_base = "Trend pullback", zone["low"]
    elif trend == "Range" and zone and zone["strong"]:
        kind, stop_base = "Strong demand zone", zone["low"]

    if not kind and trend != "Downtrend":  # break of structure, then retest
        close = df["close"]
        for i in reversed(highs):
            level = float(df["high"].iloc[i])
            above = [j for j in range(i + 1, len(df)) if close.iloc[j] > level]
            if not above or len(df) - 1 - above[0] > BOS_AGE or above[0] >= len(df) - 1:
                continue  # never broken, too old, or no candle left for a retest
            held = (close.iloc[above[0]:] > level - near).all()
            retest = abs(touch - level) <= near and entry > level
            aligned = zone is not None or abs(next_round(level - near) - level) <= near
            if held and retest and aligned:
                kind, stop_base = "Break and retest", min(level, touch, zone["low"] if zone else touch)
                break
    if not kind:
        return None, "No setup at a zone or broken level"

    stop = min(stop_base, touch) - BUFFER * size
    risk = entry - stop
    if risk > MAX_STOP * size:
        return None, "Stop too far"
    # targets: swing highs (which also mark the supply zones; use the near edge) above the entry
    above = []
    for i in highs:
        edge = float(max(df["open"].iloc[i], df["close"].iloc[i]))
        if edge > entry and not (df["close"].iloc[i + 1:] > df["high"].iloc[i]).any():
            above.append(edge)
    above.sort()
    first = above[0] if above else entry + 2 * risk
    level = next_round(entry)
    if level < first:
        if level - entry < risk:
            return None, f"Round number {abs(level):g} blocks the trade"
        first, above = level, [first] + above[1:]
    else:
        above = above[1:]
    if first - entry < risk:
        return None, "First target is less than 1R away"
    second = next((t for t in sorted(above + [next_round(first)]) if t > first), None)
    return {"setup": kind, "candle": pattern, "entry": entry, "stop": stop, "t1": first, "t2": second,
            "rr": (first - entry) / risk}, "Signal"


def mirror(df):
    return pd.DataFrame({"open": -df["open"], "high": -df["low"], "low": -df["high"], "close": -df["close"]},
                        index=df.index)


def analyse(df):
    """{'trend': ..., 'signals': [...]} for one symbol's completed candles."""
    highs, lows = swings(df)
    trend, broken = structure(df, highs, lows)
    out = {"trend": trend + (" (broken)" if broken else ""), "price": float(df["close"].iloc[-1]), "signals": []}
    for side, frame, sign in (("BUY", df, 1), ("SELL", mirror(df), -1)):
        signal, _ = buy_setup(frame)
        if signal:
            for key in ("entry", "stop", "t1", "t2"):
                signal[key] = None if signal[key] is None else signal[key] * sign
            out["signals"].append({"side": side, **signal})
    return out


def completed(df, minutes, now):
    """Drop the candle that is still forming."""
    if df.empty:
        return df
    close_today = now.replace(hour=15, minute=30, second=0, microsecond=0)
    if minutes is None:
        return df if now >= close_today else df[df.index.date < now.date()]
    end = df.index + pd.Timedelta(minutes=minutes)
    session_end = df.index.normalize() + pd.Timedelta(hours=15, minutes=30)
    end = end.where(end <= session_end, session_end)
    df = df[(df.index.time >= dtime(9, 15)) & (df.index.time < dtime(15, 30)) & (end <= now)]
    return df


@st.cache_data(ttl=43200, show_spinner=False)
def lot_sizes():
    """Nearest-expiry stock futures lot sizes from Dhan's public scrip master."""
    try:
        res = requests.get("https://images.dhan.co/api-data/api-scrip-master.csv", timeout=30)
        res.raise_for_status()
        best, today = {}, f"{datetime.now(IST):%Y-%m-%d}"
        for row in csv.DictReader(io.StringIO(res.text)):
            if row.get("SEM_EXM_EXCH_ID") != "NSE" or row.get("SEM_INSTRUMENT_NAME") != "FUTSTK":
                continue
            symbol = row["SEM_TRADING_SYMBOL"].rsplit("-", 2)[0].upper()
            expiry = row.get("SEM_EXPIRY_DATE", "")[:10]
            if expiry >= today and (symbol not in best or expiry < best[symbol][0]):
                best[symbol] = (expiry, int(float(row["SEM_LOT_UNITS"])))
        return {s: lot for s, (_, lot) in best.items()}
    except Exception:
        return {}


@st.cache_data(ttl=300, show_spinner="Scanning F&O stocks...")
def scan(timeframe, symbols, _fetch, aliases):
    interval, period, minutes = TIMEFRAMES[timeframe]
    now = datetime.now(IST)

    def one(symbol):
        try:
            df = completed(_fetch(f"{aliases.get(symbol, symbol)}.NS", interval, period), minutes, now)
            if len(df) < 60:
                return symbol, None, None
            return symbol, analyse(df), df.index[-1]
        except Exception:
            return symbol, None, None

    with ThreadPoolExecutor(max_workers=8) as pool:
        return list(pool.map(one, symbols)), now


def render(fetch_symbols, fetch_candles, aliases):
    st.markdown("### 🧭 Market Structure Scanner: F&O Stocks")
    if not st.toggle("Run structure scan", key="structure_on"):
        return ""
    c1, c2, c3 = st.columns(3)
    timeframe = c1.selectbox("Timeframe", list(TIMEFRAMES), key="structure_tf")
    capital = c2.number_input("Account size (₹)", min_value=10000, value=500000, step=10000, key="structure_cap")
    risk_pct = c3.number_input("Risk per trade (%)", min_value=0.1, max_value=2.0, value=0.5, step=0.1,
                               key="structure_risk")
    symbols, live_list = fetch_symbols()
    results, at = scan(timeframe, tuple(symbols), fetch_candles, aliases)
    lots = lot_sizes()
    budget = capital * risk_pct / 100
    signals, trends = [], []
    for symbol, result, candle in results:
        if not result:
            continue
        trends.append({"Stock": symbol, "Structure": result["trend"], "Price": round(result["price"], 2)})
        for s in result["signals"]:
            lot = lots.get(symbol)
            lot_risk = None if not lot else abs(s["entry"] - s["stop"]) * lot
            signals.append({
                "Stock": symbol, "Signal": s["side"], "Setup": s["setup"], "Candle": s["candle"],
                "Structure": result["trend"], "Entry": round(s["entry"], 2), "Stop": round(s["stop"], 2),
                "Target 1": round(s["t1"], 2), "Target 2": None if s["t2"] is None else round(s["t2"], 2),
                "R:R": round(s["rr"], 2), "Lot": lot, "Risk per lot ₹": None if lot_risk is None else round(lot_risk),
                "Lots": None if lot_risk is None else int(budget // lot_risk),
                "Candle time": f"{candle:%d-%b}" if timeframe == "Daily" else f"{candle:%d-%b %H:%M}"})
    st.caption(f"Scanned {len(trends)}/{len(symbols)} stocks at {at:%H:%M} IST, {timeframe} completed candles."
               + ("" if live_list else " Live F&O list unavailable, so only a partial list was scanned."))
    if signals:
        table = pd.DataFrame(signals).sort_values(["Candle time", "R:R"], ascending=False)
        st.dataframe(table, hide_index=True, width="stretch")
        st.download_button("Download signals (CSV)", table.to_csv(index=False), "signals.csv", "text/csv")
    else:
        st.info("No stock meets every entry rule on its latest candle.")
    with st.expander("Structure of all scanned stocks"):
        st.dataframe(pd.DataFrame(trends), hide_index=True, width="stretch")
    st.caption(f"Lots = how many futures lots keep the loss at the stop within ₹{budget:,.0f}; 0 means one lot is too "
               "big for your risk limit. After Target 1: book part, move the stop to entry, then trail it behind "
               "each new higher low (buy) or lower high (sell). Rule-based screen on delayed Yahoo prices; "
               "not backtested and not investment advice.")
    lines = [f"MARKET STRUCTURE SIGNALS ({timeframe})"] + [
        f"- {r['Stock']} {r['Signal']} ({r['Setup']}): entry {r['Entry']}, stop {r['Stop']}, T1 {r['Target 1']}"
        for r in signals]
    return "\n".join(lines if signals else lines + ["- none"])
