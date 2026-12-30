"""
Numeric row logger for the NIFTY dashboard. One row per completed 5-minute candle.

  Inside the app : ml_logger.start(api)        (already wired into app.py)
  Past prices    : python ml_logger.py backfill (about 60 days, price columns only)
  Export         : python ml_logger.py export   (writes ml_dataset.csv)
"""
import json
import os
import sqlite3
import sys
import threading
import time
from contextlib import closing
from datetime import datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests

IST = ZoneInfo("Asia/Kolkata")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_FILE = os.path.join(BASE_DIR, "ml_data.db")
BAR = pd.Timedelta(minutes=5)
SHEET_TAB = "ML Rows"
LABEL_TAB = "ML Labels"
LABEL_COLS = ["entry15", "ret15", "label15", "entry30", "ret30", "label30"]
LABEL_AT = dtime(15, 40)  # daily labelling time, IST
STATE = {"started": False, "last_row": None, "status": "Waiting for market hours",
         "labelled_for": None, "label_retry_at": 0.0, "label_status": "Not run yet",
         "restored": False, "sheet_status": "Not checked yet"}
_LOCK = threading.Lock()

# Fixed column order, so the CSV and the Google Sheet never shift
PRICE_COLS = ["minutes_from_open", "weekday", "spot", "ret_5m", "ret_15m", "ret_30m", "ret_60m",
              "ema9_gap", "ema21_gap", "rsi14", "from_day_open", "gap_open", "day_range_pos",
              "or30_pos", "range_6bar", "vwap_gap", "bank_ret_15m", "vix", "vix_ret_15m"]
LIVE_COLS = ["pcr", "pcr_change", "oi_age_min", "oi_chg_balance", "straddle_pct",
             "days_to_expiry", "adv_share"]
COLS = PRICE_COLS + LIVE_COLS


# --------------------------------------------------------------------------- data
def candles(ticker, period="5d"):
    """5-minute candles from Yahoo Finance, indexed by IST candle start time."""
    try:
        res = requests.get(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{requests.utils.quote(ticker)}",
            params={"interval": "5m", "range": period}, headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
        res.raise_for_status()
        result = res.json()["chart"]["result"][0]
        quote = result["indicators"]["quote"][0]
        df = pd.DataFrame({k: quote[k] for k in ("open", "high", "low", "close", "volume")},
                          index=pd.to_datetime(result["timestamp"], unit="s", utc=True).tz_convert(IST))
        df["volume"] = df["volume"].fillna(0)
        df = df.dropna()
        inside = (df.index.time >= dtime(9, 15)) & (df.index.time < dtime(15, 30))
        # drop off-grid live ticks: keep only true 5-minute candle starts
        return df[inside & (df.index.minute % 5 == 0) & (df.index.second == 0)]
    except Exception:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])


def _ret(series, bars):
    """% change over the last `bars` candles of the same session."""
    if len(series) <= bars or series.index[-1 - bars].date() != series.index[-1].date():
        return None
    return (series.iloc[-1] / series.iloc[-1 - bars] - 1) * 100


def price_features(nifty, bank, vix, bees, end):
    """Features using only candles that had closed by `end`. None if the latest one is missing."""
    cut = lambda df: df[df.index + BAR <= end] if len(df) else df
    nifty, bank, vix, bees = map(cut, (nifty, bank, vix, bees))
    if nifty.empty or nifty.index[-1] + BAR != end:
        return None
    close = nifty["close"]
    price = float(close.iloc[-1])
    day = nifty[nifty.index.date == end.date()]
    before = nifty[nifty.index.date < end.date()]
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean().iloc[-1]
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean().iloc[-1]
    high, low = day["high"].max(), day["low"].min()
    opening = day[day.index.time < dtime(9, 45)]
    or_high, or_low = opening["high"].max(), opening["low"].min()
    formed = end.time() >= dtime(9, 45) and or_high > or_low

    vwap = None
    if len(bees):
        volume = bees["volume"].reindex(day.index).fillna(0)
        if volume.sum() > 0:
            vwap = (((day["high"] + day["low"] + day["close"]) / 3) * volume).sum() / volume.sum()

    out = {
        "minutes_from_open": (end.hour * 60 + end.minute) - (9 * 60 + 15),
        "weekday": end.weekday(),
        "spot": price,
        "ret_5m": _ret(close, 1), "ret_15m": _ret(close, 3),
        "ret_30m": _ret(close, 6), "ret_60m": _ret(close, 12),
        "ema9_gap": (price / close.ewm(span=9, adjust=False).mean().iloc[-1] - 1) * 100,
        "ema21_gap": (price / close.ewm(span=21, adjust=False).mean().iloc[-1] - 1) * 100,
        "rsi14": 100.0 if loss == 0 else 100 - 100 / (1 + gain / loss),
        "from_day_open": (price / day["open"].iloc[0] - 1) * 100,
        "gap_open": (day["open"].iloc[0] / before["close"].iloc[-1] - 1) * 100 if len(before) else None,
        "day_range_pos": (price - low) / (high - low) if high > low else None,
        # below 0 = under the 30-min opening range, above 1 = over it
        "or30_pos": (price - or_low) / (or_high - or_low) if formed else None,
        "range_6bar": (day["high"].iloc[-6:].max() - day["low"].iloc[-6:].min()) / price * 100,
        "vwap_gap": None if vwap is None else (price / vwap - 1) * 100,
        "bank_ret_15m": _ret(bank["close"], 3) if len(bank) and bank.index[-1] == nifty.index[-1] else None,
        "vix": float(vix["close"].iloc[-1]) if len(vix) and vix.index[-1] == nifty.index[-1] else None,
        "vix_ret_15m": _ret(vix["close"], 3) if len(vix) and vix.index[-1] == nifty.index[-1] else None,
    }
    return {k: None if v is None or pd.isna(v) else round(float(v), 4) for k, v in out.items()}


def live_features(api, now, spot):
    """Option chain and breadth values. They exist only live and cannot be backfilled.
    Only ratios are stored: NSE, Dhan and Groww report OI in different units."""
    out = dict.fromkeys(LIVE_COLS)
    errors = []
    try:
        rows = api.fetch_from_sqlite_historical("NIFTY", f"{now:%Y-%m-%d}", expiry_type="current_week")
        rows = [r for r in rows if r["pcr"] > 0 and r["time"] <= f"{now:%H:%M:%S}"]
        if rows:
            hh, mm = map(int, rows[-1]["time"].split(":")[:2])
            out["pcr"] = rows[-1]["pcr"]
            out["oi_age_min"] = (now.hour * 60 + now.minute) - (hh * 60 + mm)
            if len(rows) > 1:
                out["pcr_change"] = round(rows[-1]["pcr"] - rows[-2]["pcr"], 4)
    except Exception as e:
        errors.append(f"PCR: {e}")
    try:
        chain, err = api.fetch_week_chain("NIFTY")
        if chain:
            ce, pe = sum(chain["ce"].values()), sum(chain["pe"].values())
            if abs(ce) + abs(pe):
                out["oi_chg_balance"] = round((pe - ce) / (abs(pe) + abs(ce)), 4)
            strikes = set(chain["ltp"]["CE"]) & set(chain["ltp"]["PE"])
            if strikes:
                atm = min(strikes, key=lambda k: abs(k - spot))
                call, put = chain["ltp"]["CE"][atm], chain["ltp"]["PE"][atm]
                if call > 0 and put > 0:
                    out["straddle_pct"] = round((call + put) / spot * 100, 4)
            try:
                expiry = datetime.strptime(chain["expiry"], "%Y-%m-%d").date()
                out["days_to_expiry"] = (expiry - now.date()).days
            except ValueError:
                pass
        else:
            errors.append(f"chain: {err}")
    except Exception as e:
        errors.append(f"chain: {e}")
    try:
        row = next(r for r in api.fetch_all_advance_declines() if r["index"] == "NIFTY 50")
        if row["advances"] + row["declines"]:
            out["adv_share"] = round(row["advances"] / (row["advances"] + row["declines"]), 4)
    except Exception as e:
        errors.append(f"A/D: {e}")
    return out, errors


# --------------------------------------------------------------------------- storage
def connect():
    conn = sqlite3.connect(DB_FILE, timeout=30)
    conn.execute("CREATE TABLE IF NOT EXISTS ml_rows (ts TEXT PRIMARY KEY, captured_at TEXT NOT NULL, "
                 "source TEXT NOT NULL, features TEXT NOT NULL)")
    return conn


def save_row(end, captured, source, features):
    """A live row replaces a backfilled one; a backfill never overwrites anything."""
    verb = "REPLACE" if source == "live" else "IGNORE"
    with closing(connect()) as conn, conn:
        return conn.execute(f"INSERT OR {verb} INTO ml_rows VALUES (?,?,?,?)",
                            (f"{end:%Y-%m-%d %H:%M}", f"{captured:%Y-%m-%d %H:%M:%S}", source,
                             json.dumps(features))).rowcount


def load_rows():
    with closing(connect()) as conn:
        rows = conn.execute("SELECT ts, captured_at, source, features FROM ml_rows ORDER BY ts").fetchall()
    return pd.DataFrame([{"ts": t, "captured_at": c, "source": s, **json.loads(f)} for t, c, s, f in rows],
                        columns=["ts", "captured_at", "source"] + COLS)


def dataset():
    """Rows joined with labels, if any have been made."""
    df = load_rows()
    with closing(connect()) as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='ml_labels'").fetchone():
            df = df.merge(pd.read_sql("SELECT * FROM ml_labels", conn), on="ts", how="left")
    return df


def export(path=os.path.join(BASE_DIR, "ml_dataset.csv")):
    df = dataset()
    df.to_csv(path, index=False)
    return path, len(df)


def open_book(api):
    """(spreadsheet, None), or (None, why not)."""
    cfg = api.get_google_sheets_secrets()
    if not cfg:
        return None, "no Google Sheet configured"
    client, err = api.get_gspread_client(cfg)
    if err:
        return None, f"sheet: {err}"
    return client.open_by_key(cfg["spreadsheet_id"]), None


def worksheet(book, title, header):
    try:
        return book.worksheet(title)
    except Exception as e:
        if type(e).__name__ != "WorksheetNotFound":
            raise
        ws = book.add_worksheet(title=title, rows=1000, cols=len(header))
        ws.append_row(header)
        return ws


def sheet_records(ws):
    values = ws.get_all_values(value_render_option="UNFORMATTED_VALUE")
    return [dict(zip(values[0], row)) for row in values[1:]] if values else []


def label_table(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS ml_labels (ts TEXT PRIMARY KEY, entry15 REAL, ret15 REAL, "
                 "label15 INTEGER, entry30 REAL, ret30 REAL, label30 INTEGER)")


def restore_from_sheet(api):
    """After a restart, bring back rows and labels. Local data is never overwritten."""
    book, why = open_book(api)
    if not book:
        return why
    number = lambda v: None if v in ("", None) else float(v)
    added = 0
    for rec in sheet_records(worksheet(book, SHEET_TAB, ["ts", "captured_at", "source"] + COLS)):
        features = {c: number(rec.get(c)) for c in COLS}
        with closing(connect()) as conn, conn:
            added += conn.execute("INSERT OR IGNORE INTO ml_rows VALUES (?,?,?,?)",
                                  (rec["ts"], rec["captured_at"], rec["source"], json.dumps(features))).rowcount
    labels = sheet_records(worksheet(book, LABEL_TAB, ["ts"] + LABEL_COLS))
    with closing(connect()) as conn, conn:
        label_table(conn)
        conn.executemany("INSERT OR IGNORE INTO ml_labels VALUES (?,?,?,?,?,?,?)",
                         [[r["ts"]] + [number(r.get(c)) for c in LABEL_COLS] for r in labels])
    return f"restored {added} rows from the sheet"


def push_to_sheet(api, now):
    """Append rows (including backfilled ones) and finished labels that the sheet does not have yet."""
    book, why = open_book(api)
    if not book:
        return why
    # today's labels are complete only after the close
    last_day = now.date() if now.time() >= LABEL_AT else now.date() - timedelta(days=1)
    with closing(connect()) as conn:
        rows = conn.execute("SELECT ts, captured_at, source, features FROM ml_rows ORDER BY ts").fetchall()
        label_table(conn)
        labels = conn.execute("SELECT * FROM ml_labels ORDER BY ts").fetchall()
    blank = lambda v: "" if v is None else v
    new_rows = [[t, c, s] + [blank(json.loads(f).get(k)) for k in COLS] for t, c, s, f in rows]
    new_labels = [[blank(v) for v in r] for r in labels if r[0][:10] <= f"{last_day}"]
    counts = []
    for title, header, data in ((SHEET_TAB, ["ts", "captured_at", "source"] + COLS, new_rows),
                                (LABEL_TAB, ["ts"] + LABEL_COLS, new_labels)):
        ws = worksheet(book, title, header)
        have = set(ws.col_values(1))
        missing = [r for r in data if r[0] not in have]
        if missing:
            ws.append_rows(missing, value_input_option="RAW")
        counts.append(len(missing))
    return f"added {counts[0]} rows and {counts[1]} labels to the sheet"


def mirror_to_sheet(api, end, captured, features):
    """Second copy in Google Sheets, because cloud hosts wipe local files on restart."""
    book, why = open_book(api)
    if not book:
        return why
    ws = worksheet(book, SHEET_TAB, ["ts", "captured_at", "source"] + COLS)
    ws.append_row([f"{end:%Y-%m-%d %H:%M}", f"{captured:%Y-%m-%d %H:%M:%S}", "live"]
                  + ["" if features.get(c) is None else features[c] for c in COLS], value_input_option="RAW")
    return "copied to sheet"


def import_csv(path):
    """Restore rows from a CSV download of the 'ML Rows' tab."""
    added = 0
    for rec in pd.read_csv(path).to_dict("records"):
        features = {c: None if pd.isna(rec.get(c)) else rec[c] for c in COLS}
        when = pd.Timestamp(rec["ts"]), pd.Timestamp(rec["captured_at"])
        added += save_row(*when, "live", features)
    return added


# --------------------------------------------------------------------------- live loop
def log_once(api, now=None):
    now = now or datetime.now(IST)
    end = pd.Timestamp(now).floor("5min")
    nifty = candles("^NSEI")
    features = price_features(nifty, candles("^NSEBANK"), candles("^INDIAVIX"), candles("NIFTYBEES.NS"), end)
    if features is None:
        return False, f"No candle ending {end:%H:%M} yet (feed delayed)"
    extra, errors = live_features(api, now, features["spot"])
    features.update(extra)
    captured = datetime.now(IST)  # stamped after all reads, so labels start later than every input
    save_row(end, captured, "live", features)
    try:
        note = mirror_to_sheet(api, end, captured, features)
    except Exception as e:
        note = f"sheet: {e}"
    return True, f"Saved {end:%d-%b %H:%M}, {note}" + (f"; missing {'; '.join(errors)}" if errors else "")


def label_if_due(api=None, now=None):
    """Label once a day after LABEL_AT. A missed day is caught up when the app next starts."""
    now = now or datetime.now(IST)
    due = now.date() if now.time() >= LABEL_AT else now.date() - timedelta(days=1)
    if STATE["labelled_for"] == due or time.time() < STATE["label_retry_at"] or load_rows().empty:
        return
    try:
        import ml_labeller  # imported here because ml_labeller imports this module
        count = ml_labeller.run()
        export()
        STATE["labelled_for"] = due
        STATE["label_status"] = f"{count} rows labelled at {now:%d-%b %H:%M}"
        if api:
            STATE["sheet_status"] = push_to_sheet(api, now)
    except Exception as e:
        STATE["label_retry_at"] = time.time() + 900
        STATE["label_status"] = f"Failed, retrying in 15 min: {e}"


def _loop(api):
    done = None
    while True:
        try:
            now = datetime.now(IST)
            if not STATE["restored"]:
                try:
                    STATE["sheet_status"] = restore_from_sheet(api)
                    STATE["restored"] = True
                except Exception as e:  # keep logging; try the restore again next pass
                    STATE["sheet_status"] = f"Restore failed: {e}"
            end = pd.Timestamp(now).floor("5min")
            in_session = api.is_market_open(now)[0] and dtime(9, 20) <= end.time() <= dtime(15, 30)
            # wait 20 s after the candle closes; keep retrying for 3 minutes if the feed is late
            if in_session and end != done and 20 <= (pd.Timestamp(now) - end).total_seconds() <= 200:
                ok, STATE["status"] = log_once(api, now)
                if ok:
                    done, STATE["last_row"] = end, f"{end:%d-%b %H:%M}"
            if STATE["restored"]:
                label_if_due(api, now)
        except Exception as e:
            STATE["status"] = f"Logger error: {e}"
        time.sleep(15)


def start(api):
    """Start one logger thread per server process."""
    with _LOCK:
        if not STATE["started"]:
            STATE["started"] = True
            threading.Thread(target=_loop, args=(api,), name="ML_Row_Logger", daemon=True).start()


# --------------------------------------------------------------------------- backfill
def backfill(data=None):
    nifty, bank, vix, bees = data or [candles(t, "60d") for t in
                                      ("^NSEI", "^NSEBANK", "^INDIAVIX", "NIFTYBEES.NS")]
    now = pd.Timestamp(datetime.now(IST))
    added = 0
    for start_ts in nifty.index:
        end = start_ts + BAR
        if end > now:
            continue
        # a 7-day window is plenty for the averages and keeps this fast
        window = [d[(d.index >= start_ts - timedelta(days=7)) & (d.index <= start_ts)] if len(d) else d
                  for d in (nifty, bank, vix, bees)]
        features = price_features(*window, end)
        if features:
            added += save_row(end, end, "backfill", {**dict.fromkeys(LIVE_COLS), **features})
    return added


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "backfill":
        print(f"Added {backfill()} rows (0 means Yahoo was unreachable or they already exist).")
    elif cmd == "export":
        print("Wrote {0} ({1} rows)".format(*export()))
    elif cmd == "import" and len(sys.argv) > 2:
        print(f"Restored {import_csv(sys.argv[2])} rows.")
    else:
        print(__doc__)
