"""
Label logged rows with what NIFTY did next. The app runs this daily at 15:40 IST;
to run it by hand:  python ml_labeller.py

Entry = open of the first 5-min candle that STARTS at or after the row was captured.
Exit  = close 15 or 30 minutes after that entry, same day only.
Label = 1 up, -1 down, 0 flat (move within the threshold, too small to cover costs).
Yahoo keeps about 60 days of 5-min candles, so rows must be labelled within that time.
"""
import argparse
from contextlib import closing
from datetime import datetime

import pandas as pd

import ml_logger as ml

HORIZONS = (15, 30)


def label_row(candles, captured, minutes, flat_pct):
    """(entry, return %, label) or None if the future candles are not all there."""
    start = captured.ceil("5min")
    bars = minutes // 5
    path = candles[(candles.index >= start) & (candles.index < start + pd.Timedelta(minutes=minutes))]
    if len(path) != bars or path.index[0] != start or start.date() != captured.date():
        return None
    if start + pd.Timedelta(minutes=minutes) > pd.Timestamp(datetime.now(ml.IST)):
        return None
    entry = float(path["open"].iloc[0])
    ret = (float(path["close"].iloc[-1]) / entry - 1) * 100
    label = 1 if ret > flat_pct else (-1 if ret < -flat_pct else 0)
    return entry, round(ret, 4), label


def run(flat_pct=0.05, candles=None):
    candles = ml.candles("^NSEI", "60d") if candles is None else candles
    if candles.empty:
        raise RuntimeError("Could not download candles from Yahoo. Nothing was changed.")
    with closing(ml.connect()) as conn, conn:
        conn.execute("CREATE TABLE IF NOT EXISTS ml_labels (ts TEXT PRIMARY KEY, "
                     + ", ".join(f"entry{h} REAL, ret{h} REAL, label{h} INTEGER" for h in HORIZONS) + ")")
        count = 0
        for ts, captured in conn.execute("SELECT ts, captured_at FROM ml_rows").fetchall():
            when = pd.Timestamp(captured).tz_localize(ml.IST)
            results = [label_row(candles, when, h, flat_pct) for h in HORIZONS]
            if any(results):
                values = [v for r in results for v in (r or (None, None, None))]
                conn.execute(f"INSERT OR REPLACE INTO ml_labels VALUES ({','.join('?' * 7)})", [ts, *values])
                count += 1
    return count


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--flat", type=float, default=0.05, help="moves within this %% count as flat")
    args = parser.parse_args()
    print(f"Labelled {run(args.flat)} rows.")
    path, total = ml.export()
    df = pd.read_csv(path)
    print(f"Wrote {path}: {total} rows over {df['ts'].str[:10].nunique()} sessions.")
    for h in HORIZONS:
        if f"label{h}" in df:
            share = df[f"label{h}"].value_counts(normalize=True)
            print(f"  {h} min: up {share.get(1, 0):.0%}, down {share.get(-1, 0):.0%}, flat {share.get(0, 0):.0%}")
