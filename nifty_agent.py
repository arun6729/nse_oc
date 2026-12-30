"""NIFTY 50 learning agent that reads the Google Sheet your dashboard fills.

    python nifty_agent.py validate   check what is in the sheet
    python nifty_agent.py train      step 1: learn patterns, tested only on later days
    python nifty_agent.py report     step 2: local AI note on the latest day (needs Ollama)
    python nifty_agent.py weekly     save prices, then validate, train and report into agent_log.txt
    python nifty_agent.py live       bias score, day range and trade idea right now
    python nifty_agent.py schedule   automate "live" (every 15 min, Mon-Fri) and "weekly" (Windows, once)

Run it in the app folder: it uses .streamlit/secrets.toml, section [google_sheets].
Needs: pip install gspread google-auth pandas numpy scikit-learn requests
"""
import json
import os
import subprocess
import sys
import traceback
import tomllib
from contextlib import redirect_stdout
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import requests

TABS = ("Current Week OI", "Next Week OI", "Current Month OI")
HORIZON = 60          # minutes ahead the model tries to call
MIN_DAYS = 20         # no verdict before this many trading days
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "llama3.2:3b")
CACHE = "agent_prices.csv"
FEATURES = ["minute", "pcr", "diff_ratio", "ce_step", "pe_step", "day_change", "from_open", "ema_gap", "vix_change"]


def open_sheet():
    import gspread
    from google.oauth2.service_account import Credentials
    with open(os.path.join(".streamlit", "secrets.toml"), "rb") as f:
        cfg = tomllib.load(f)["google_sheets"]
    scopes = ["https://www.googleapis.com/auth/spreadsheets.readonly"]
    if cfg.get("credentials_json"):
        raw = cfg["credentials_json"]
        info = json.loads(raw) if isinstance(raw, str) else dict(raw)
        creds = Credentials.from_service_account_info(info, scopes=scopes)
    else:
        creds = Credentials.from_service_account_file(cfg["credentials_file"], scopes=scopes)
    return gspread.authorize(creds).open_by_key(cfg["spreadsheet_id"])


def serial_or_text(value, unit_day):
    if isinstance(value, (int, float)):
        return datetime(1899, 12, 30) + timedelta(days=value if unit_day else value % 1)
    return pd.to_datetime(str(value), errors="coerce")


def read_tab(book, name):
    values = book.worksheet(name).get(value_render_option="UNFORMATTED_VALUE")
    rows = []
    for r in values[1:]:
        if len(r) < 4 or r[0] == "":
            continue
        day, clock = serial_or_text(r[0], True), serial_or_text(r[1], False)
        ce, pe = (pd.to_numeric(str(v).replace(",", ""), errors="coerce") for v in r[2:4])
        if pd.isna(day) or pd.isna(clock):
            stamp = pd.NaT
        else:
            stamp = pd.Timestamp.combine(day.date(), clock.time())
        rows.append((stamp, ce, pe))
    return pd.DataFrame(rows, columns=["time", "ce", "pe"])


def validate(book):
    import gspread
    ok = True
    for name in TABS:
        try:
            df = read_tab(book, name)
        except gspread.WorksheetNotFound:
            print(f"{name}: TAB MISSING")
            ok = False
            continue
        bad = int(df.isna().any(axis=1).sum() + ((df.ce <= 0) | (df.pe <= 0)).sum())
        good = df.dropna()
        if good.empty:
            print(f"{name}: no usable rows")
            ok = False
            continue
        per_day = good.groupby(good.time.dt.date).size()
        same = int((good[["ce", "pe"]].diff().abs().sum(axis=1) == 0).sum())
        print(f"{name}: {len(good)} rows, {len(per_day)} days, {good.time.min():%d-%b-%Y} to {good.time.max():%d-%b-%Y}")
        print(f"   bad or zero rows {bad} | duplicate times {int(good.time.duplicated().sum())} | "
              f"unchanged from previous {same} | days with under 18 readings {int((per_day < 18).sum())}")
    return ok


def candles(ticker):
    """Yahoo gives about 60 days of 15-min candles, so keep every download in a local file."""
    res = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}",
                       params={"interval": "15m", "range": "60d"}, headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
    res.raise_for_status()
    result = res.json()["chart"]["result"][0]
    quote = result["indicators"]["quote"][0]
    times = pd.to_datetime(result["timestamp"], unit="s", utc=True).tz_convert("Asia/Kolkata").tz_localize(None)
    new = pd.DataFrame({"ticker": ticker, "time": times,
                        **{k: quote[k] for k in ("open", "high", "low", "close")}}).dropna()
    old = pd.read_csv(CACHE, parse_dates=["time"]) if os.path.exists(CACHE) else new.iloc[0:0]
    both = pd.concat([d for d in (old, new) if not d.empty]).drop_duplicates(["ticker", "time"], keep="last")
    both.sort_values(["ticker", "time"]).to_csv(CACHE, index=False)
    return both[both.ticker == ticker].set_index("time").sort_index()


def dataset(book):
    """One row per sheet reading; features use only candles already finished at that time."""
    oi = read_tab(book, TABS[0]).dropna().drop_duplicates("time").sort_values("time")
    oi = oi[(oi.ce > 0) & (oi.pe > 0)]
    nifty, vix = candles("%5ENSEI"), candles("%5EINDIAVIX")
    ema = nifty.close.ewm(span=30, adjust=False).mean()
    step = pd.Timedelta(minutes=15)
    rows, previous = [], None
    for r in oi.itertuples():
        day = r.time.normalize()
        done = nifty[(nifty.index >= day) & (nifty.index <= r.time - step)]
        before = nifty[nifty.index < day]
        v_now, v_before = vix[(vix.index >= day) & (vix.index <= r.time - step)], vix[vix.index < day]
        if done.empty or before.empty or v_now.empty or v_before.empty:
            continue
        spot = done.close.iloc[-1]
        same_day = previous is not None and previous.time.normalize() == day
        later = nifty[(nifty.index >= day) & (nifty.index == done.index[-1] + pd.Timedelta(minutes=HORIZON))]
        rows.append({
            "time": r.time, "day": day, "spot": spot,
            "minute": r.time.hour * 60 + r.time.minute - 555,
            "pcr": r.pe / r.ce, "diff_ratio": (r.pe - r.ce) / (r.pe + r.ce),
            "ce_step": r.ce / previous.ce - 1 if same_day else 0.0,
            "pe_step": r.pe / previous.pe - 1 if same_day else 0.0,
            "day_change": (spot / before.close.iloc[-1] - 1) * 100,
            "from_open": (spot / done.open.iloc[0] - 1) * 100,
            "ema_gap": (spot / ema.loc[done.index[-1]] - 1) * 100,
            "vix_change": (v_now.close.iloc[-1] / v_before.close.iloc[-1] - 1) * 100,
            "up": np.nan if later.empty else float(later.close.iloc[0] > spot),
        })
        previous = r
    return pd.DataFrame(rows)


def models():
    from sklearn.ensemble import RandomForestClassifier
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler
    return {"logistic": make_pipeline(StandardScaler(), LogisticRegression(C=0.3, max_iter=1000)),
            "forest": RandomForestClassifier(n_estimators=300, min_samples_leaf=15, random_state=1)}


def train(data):
    known = data.dropna(subset=["up"])
    days = sorted(known.day.unique())
    if len(days) < MIN_DAYS:
        print(f"{len(days)} usable days so far. Need at least {MIN_DAYS}; several months is better.")
        return
    hits = {name: [] for name in (*models(), "always the common side")}
    for day in days[len(days) * 2 // 3:]:          # test the last third, one day at a time
        past, today = known[known.day < day], known[known.day == day]
        if past.up.nunique() < 2:
            continue
        hits["always the common side"] += list(today.up == round(past.up.mean()))
        for name, model in models().items():
            hits[name] += list(model.fit(past[FEATURES], past.up).predict(today[FEATURES]) == today.up)
    print(f"Calling NIFTY's direction {HORIZON} minutes ahead, on days the model had not seen:")
    for name, h in hits.items():
        print(f"  {name:24s}{100 * np.mean(h):5.1f}%  ({len(h)} calls)")
    print("Trust a model only if it beats the last line clearly, month after month. "
          "Calls from the same day overlap, so the real sample is smaller than it looks.")


def report(data):
    days = sorted(data.day.unique())
    if not days:
        print("No rows with both sheet and price data yet.")
        return
    summary = data.groupby("day")[["pcr", "diff_ratio", "day_change", "from_open", "ema_gap", "vix_change"]].last()
    today = days[-1]
    facts = {"date": f"{pd.Timestamp(today):%Y-%m-%d}", "last_reading": summary.loc[today].round(3).to_dict()}
    earlier = summary.loc[summary.index < today]
    if len(earlier) >= 5:
        scaled = (earlier - earlier.mean()) / earlier.std().replace(0, 1)
        now = (summary.loc[today] - earlier.mean()) / earlier.std().replace(0, 1)
        similar = ((scaled - now) ** 2).sum(axis=1).nsmallest(3).index
        facts["similar_days_and_next_day_change_pct"] = {
            f"{pd.Timestamp(d):%d-%b}": round(float(summary.day_change.iloc[summary.index.get_loc(d) + 1]), 2)
            for d in similar}
    os.makedirs("journal", exist_ok=True)
    older = sorted(f for f in os.listdir("journal") if f < f"{facts['date']}.md")
    if older:
        with open(os.path.join("journal", older[-1]), encoding="utf-8") as f:
            facts["your_previous_note"] = f.read()[:2500]
    prompt = ("You are reviewing NIFTY 50 option open interest and price data. Use only these numbers. "
              "Write: what happened, which signals agreed or disagreed, whether your previous note held up, "
              "and what to watch next session. Say when the data is too thin. Give no buy or sell advice.\n"
              + json.dumps(facts, indent=1))
    res = requests.post("http://localhost:11434/api/generate",
                        json={"model": OLLAMA_MODEL, "prompt": prompt, "stream": False}, timeout=900)
    res.raise_for_status()
    note = res.json()["response"]
    with open(os.path.join("journal", f"{facts['date']}.md"), "w", encoding="utf-8") as f:
        f.write(note)
    print(note)


# ---------------------------------------------------------------------------
# Live view: bias, day range and trade ideas learned from past candles
# ---------------------------------------------------------------------------
REWARD = 3.0                 # target = 3 x stop distance
MIN_RISK, MAX_RISK = 10, 40  # only small stops, in NIFTY points
COST = 6.0                   # assumed round-trip cost in points
MIN_TRADES, MIN_EDGE = 30, 0.10   # history needed, and average result in R after cost


def prepare(c):
    c = c.dropna(subset=["high", "low"]).copy()
    c["ema7"] = c.close.ewm(span=7, adjust=False).mean()
    c["ema30"] = c.close.ewm(span=30, adjust=False).mean()
    c["high4"], c["low4"] = c.high.shift().rolling(4).max(), c.low.shift().rolling(4).min()
    return c


def setups(c, i):
    """Setups completed by candle i: (name, side, entry, stop, with_trend)."""
    r, p = c.iloc[i], c.iloc[i - 1]
    found = []
    for side in (1, -1):
        edge = r.high4 if side == 1 else r.low4
        breakout = (r.close - edge) * side > 0 and (p.close - edge) * side <= 0
        near = r.low if side == 1 else r.high
        pullback = (near - r.ema30) * side <= 0 and (r.close - r.ema30) * side > 0 and (r.close - r.open) * side > 0
        for name, hit in (("breakout", breakout), ("EMA30 pullback", pullback)):
            stop = r.low if side == 1 else r.high
            if hit and MIN_RISK <= (r.close - stop) * side <= MAX_RISK:
                found.append((name, side, float(r.close), float(stop), bool((r.ema7 - r.ema30) * side > 0)))
    return found


def outcome(c, i, side, entry, stop):
    """Result in R after cost. If one candle touches both levels, the stop counts."""
    risk = (entry - stop) * side
    target = entry + side * REWARD * risk
    later = c.iloc[i + 1:]
    later = later[(later.index.normalize() == c.index[i].normalize())
                  & (later.index.hour * 60 + later.index.minute <= 900)]  # out by 15:15
    exit_price = entry if later.empty else later.close.iloc[-1]
    for bar in later.itertuples():
        worst, best = (bar.low, bar.high) if side == 1 else (bar.high, bar.low)
        if (worst - stop) * side <= 0:
            exit_price = stop if (bar.open - stop) * side > 0 else bar.open  # gaps fill worse
            break
        if (best - target) * side >= 0:
            exit_price = target
            break
    return ((exit_price - entry) * side - COST) / risk


def tradable(t):
    return t.hour * 60 + t.minute <= 855  # no new entry from a candle starting after 14:15


def learn(c, before):
    """Score every past setup on days before `before`. Rebuilt each run, so it grows with the data."""
    results = {}
    for i in range(35, len(c)):
        if c.index[i] < before and tradable(c.index[i]):
            for name, side, entry, stop, trend in setups(c, i):
                results.setdefault((name, side, trend), []).append(outcome(c, i, side, entry, stop))
    return results


def proven(history):
    """Enough trades, and profitable on average in both the older and the newer half."""
    if len(history) < MIN_TRADES or np.mean(history) < MIN_EDGE:
        return False
    half = len(history) // 2
    return np.mean(history[:half]) > 0 and np.mean(history[half:]) > 0


def bias_score(c, oi):
    """Share of signals that are bullish, bearish or neutral: (bull, bear, sideways) adding to 100."""
    last = c.iloc[-1]
    day = c[c.index.normalize() == c.index[-1].normalize()]
    before = c[c.index < day.index[0]]
    vote = lambda value, flat: 0 if abs(value) <= flat else int(np.sign(value))
    votes = [vote(last.close - last.ema7, last.close * 0.0005), vote(last.close - last.ema30, last.close * 0.001),
             vote(last.ema7 - last.ema30, last.close * 0.0005),
             vote(last.close - before.close.iloc[-1], last.close * 0.002),
             vote(last.close - day.open.iloc[0], last.close * 0.0015)]
    if oi is not None:
        votes += [vote(oi.pe.iloc[-1] / oi.ce.iloc[-1] - 1, 0.10),
                  vote((oi.pe.iloc[-1] - oi.ce.iloc[-1]) - (oi.pe.iloc[0] - oi.ce.iloc[0]), oi.ce.iloc[-1] * 0.03)]
    bull, bear = (round(100 * votes.count(v) / len(votes)) for v in (1, -1))
    return bull, bear, 100 - bull - bear


def finished_candles(now):
    c = candles("%5ENSEI")
    c = prepare(c[c.index <= now - pd.Timedelta(minutes=15)])
    return c[c.index.hour * 60 + c.index.minute < 930]


def analyse(c, sheet, now):
    """Bias, range and ideas from finished candles and today's OI rows (time, ce, pe)."""
    stamp, day = c.index[-1], c.index[-1].normalize()
    fresh = now - stamp <= pd.Timedelta(minutes=45)
    oi = None
    if sheet is not None:
        sheet = sheet[(sheet.time.dt.normalize() == day) & (sheet.ce > 0) & (sheet.pe > 0)].sort_values("time")
        if not sheet.empty and stamp - sheet.time.iloc[-1] <= pd.Timedelta(minutes=30):
            oi = sheet

    bull, bear, side_ways = bias_score(c, oi)
    ranges = c.groupby(c.index.normalize()).agg(high=("high", "max"), low=("low", "min"))
    past = (ranges.high - ranges.low)[ranges.index < day].tail(60)
    today = ranges.high.loc[day] - ranges.low.loc[day]
    lines = [f"NIFTY {c.close.iloc[-1]:,.2f} (candle {stamp:%d-%b %H:%M})" + ("" if fresh else "  [market closed or data delayed]"),
             f"BIAS out of 100: Bull {bull} | Bear {bear} | Sideways {side_ways}"
             + ("" if oi is not None else "  (price only, no fresh OI)"),
             f"Day range so far {today:,.0f} pts | typical {past.median():,.0f} | 8 in 10 days under {past.quantile(0.8):,.0f}"]

    history = learn(c, day)
    ideas, rejected = [], 0
    for name, side, entry, stop, trend in (setups(c, len(c) - 1) if fresh and tradable(stamp) else []):
        record = history.get((name, side, trend), [])
        if not proven(record):
            rejected += 1
            continue
        risk = (entry - stop) * side
        ideas.append({"time": stamp, "setup": name, "side": "BUY" if side == 1 else "SELL",
                      "entry": round(entry, 2), "sl": round(stop, 2), "target": round(entry + side * REWARD * risk, 2),
                      "past_trades": len(record), "win_pct": round(100 * np.mean([r > 0 for r in record])),
                      "avg_R": round(float(np.mean(record)), 2)})
    for t in ideas:
        lines.append(f"IDEA {t['side']} ({t['setup']}): entry {t['entry']}, SL {t['sl']}, target {t['target']} | "
                     f"past {t['past_trades']} trades, {t['win_pct']}% profitable, average {t['avg_R']}R")
    if not ideas:
        lines.append("NO TRADE" + (": a setup formed but its history is not good enough." if rejected else ": no setup now."))
    return {"text": "\n".join(lines), "ideas": ideas, "time": stamp, "fresh": fresh,
            "bull": bull, "bear": bear, "sideways": side_ways}


def live():
    now = pd.Timestamp.now(tz="Asia/Kolkata").tz_localize(None)
    sheet = None
    try:
        sheet = read_tab(open_sheet(), TABS[0]).dropna()
    except Exception as e:
        print(f"Sheet not read: {e}")
    result = analyse(finished_candles(now), sheet, now)
    ideas, text = result["ideas"], result["text"]
    if ideas:
        old = pd.read_csv("signals.csv") if os.path.exists("signals.csv") else pd.DataFrame()
        log = pd.concat([old, pd.DataFrame(ideas).astype({"time": str})])
        log.drop_duplicates(["time", "setup", "side"]).to_csv("signals.csv", index=False)
    with open("live_status.txt", "w", encoding="utf-8") as f:
        f.write(text + "\n")
    print(text)


def live_logged():
    """For Task Scheduler, which has no window to print to."""
    with open("agent_log.txt", "a", encoding="utf-8") as log, redirect_stdout(log):
        try:
            live()
        except Exception:
            print(traceback.format_exc(limit=3))


def weekly():
    """Each step runs on its own, so one failure does not stop the others."""
    def prices():
        for ticker in ("%5ENSEI", "%5EINDIAVIX"):
            print(f"{ticker}: {len(candles(ticker))} candles kept")

    steps = (("save prices", prices),
             ("validate", lambda: validate(open_sheet())),
             ("train", lambda: train(dataset(open_sheet()))),
             ("report", lambda: report(dataset(open_sheet()))))
    with open("agent_log.txt", "a", encoding="utf-8") as log, redirect_stdout(log):
        print(f"\n===== {datetime.now():%d-%b-%Y %H:%M} =====")
        for name, step in steps:
            print(f"--- {name}")
            try:
                step()
            except Exception:
                print(traceback.format_exc(limit=2))


def schedule():
    """Register a weekly Windows task; a run missed while the PC was off happens at the next chance."""
    if sys.platform != "win32":
        sys.exit("schedule works on Windows only.")
    quote = lambda text: "'" + text.replace("'", "''") + "'"
    script = os.path.abspath(__file__)
    hidden = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")  # no window pops up
    exe = hidden if os.path.exists(hidden) else sys.executable
    action = lambda job: (f"(New-ScheduledTaskAction -Execute {quote(exe)} -Argument "
                          f"{quote(chr(34) + script + chr(34) + ' ' + job)} -WorkingDirectory {quote(os.path.dirname(script))})")
    command = (
        "$ErrorActionPreference = 'Stop'; "
        "$s = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries; "
        "$w = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Saturday -At 10:00; "
        f"Register-ScheduledTask -TaskName 'NiftyAgentWeekly' -Action {action('weekly')} -Trigger $w -Settings $s -Force | Out-Null; "
        "$d = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At 09:31; "
        "$d.Repetition = (New-ScheduledTaskTrigger -Once -At 09:31 -RepetitionInterval (New-TimeSpan -Minutes 15) "
        "-RepetitionDuration (New-TimeSpan -Hours 6)).Repetition; "
        f"Register-ScheduledTask -TaskName 'NiftyAgentLive' -Action {action('live-log')} -Trigger $d -Settings $s -Force | Out-Null")
    subprocess.run(["powershell", "-NoProfile", "-Command", command], check=True)
    print("Scheduled: NiftyAgentLive every 15 min (Mon-Fri 09:31-15:31) and NiftyAgentWeekly (Saturday 10:00).")


if __name__ == "__main__":
    os.chdir(os.path.dirname(os.path.abspath(__file__)))  # Task Scheduler may start elsewhere
    command = sys.argv[1] if len(sys.argv) > 1 else "validate"
    if command == "weekly":
        weekly()
        sys.exit()
    if command in ("live", "live-log"):
        live() if command == "live" else live_logged()
        sys.exit()
    if command == "schedule":
        schedule()
        sys.exit()
    book = open_sheet()
    if command == "validate":
        validate(book)
    elif command == "train":
        train(dataset(book))
    elif command == "report":
        report(dataset(book))
    else:
        sys.exit(__doc__)
