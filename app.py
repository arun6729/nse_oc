import asyncio
import csv
import base64
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from datetime import date, datetime, time as dtime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests
import streamlit as st

import ml_logger
import structure_scanner

try:
    import yfinance as yf
except ImportError:
    yf = None

try:
    import gspread
    from google.oauth2.service_account import Credentials as GoogleCredentials
except ImportError:
    gspread = None
    GoogleCredentials = None


IST = ZoneInfo("Asia/Kolkata")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_FILE = os.path.join(BASE_DIR, "nse_data.db")
SECRETS_PATH = os.path.join(BASE_DIR, ".streamlit", "secrets.toml")

DB_LOCK = threading.Lock()
NSE_SESSION_LOCK = threading.Lock()
_NSE_SESSION = None
_NSE_SESSION_TS = 0.0

NSE_HOLIDAYS_2026 = {
    "2026-01-26", "2026-03-03", "2026-03-26", "2026-03-31",
    "2026-04-03", "2026-04-14", "2026-05-01", "2026-05-28",
    "2026-06-26", "2026-09-14", "2026-10-02", "2026-10-20",
    "2026-11-10", "2026-11-24", "2026-12-25",
}

# PROVISIONAL: NSE had not published its 2027 circular when this was added.
# Verify every date against the official NSE holiday list and correct as needed.
NSE_HOLIDAYS_2027 = {
    "2027-01-26", "2027-03-10", "2027-03-22", "2027-03-26", "2027-04-14",
    "2027-04-15", "2027-04-19", "2027-05-17", "2027-06-16", "2027-10-29",
}

NSE_HOLIDAYS = NSE_HOLIDAYS_2026 | NSE_HOLIDAYS_2027

TRACKED_INDICES = ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY"]

EXPIRY_TYPES = [
    ("current_week", "Current Week OI", "📊 Trending OI Table — Current Week Expiry"),
    ("next_week", "Next Week OI", "📅 Trending OI Table — Next Week Expiry"),
    ("current_month", "Current Month OI", "🗓️ Trending OI Table — Current Month Expiry"),
]

GROWW_SYMBOL_MAP = {
    "NIFTY": "nifty",
    "BANKNIFTY": "nifty-bank",
    "FINNIFTY": "nifty-financial-services",
    "MIDCPNIFTY": "nifty-midcap-select",
}

GROWW_CASH_MAP = {
    "NIFTY": "NIFTY50",
    "NIFTY 50": "NIFTY50",
    "BANKNIFTY": "NIFTYBANK",
    "FINNIFTY": "FINNIFTY",
    "MIDCPNIFTY": "MIDCPNIFTY",
}

# Fallback weights (%) from the NSE Indices NIFTY 50 factsheet, used if the live NSE call fails
NIFTY_WEIGHTS_AS_OF = "30-Nov-2026"
NIFTY_FALLBACK_WEIGHTS = {
    "HDFCBANK": 11.09, "ICICIBANK": 9.99, "RELIANCE": 7.65, "BHARTIARTL": 5.40,
    "LT": 4.07, "SBIN": 3.98, "INFY": 3.46, "AXISBANK": 3.31,
}
STOCK_DISPLAY_NAMES = {
    "HDFCBANK": "HDFC Bank", "ICICIBANK": "ICICI Bank", "RELIANCE": "Reliance",
    "BHARTIARTL": "Bharti Airtel", "LT": "L&T", "SBIN": "SBI", "INFY": "Infosys",
    "AXISBANK": "Axis Bank", "KOTAKBANK": "Kotak Bank",
    "BAJFINANCE": "Bajaj Finance", "BAJAJFINSV": "Bajaj Finserv", "INDUSINDBK": "IndusInd Bank",
    "BANKBARODA": "Bank of Baroda", "CANBK": "Canara Bank", "PNB": "PNB", "SBILIFE": "SBI Life",
    "HDFCLIFE": "HDFC Life", "SHRIRAMFIN": "Shriram Finance", "MAXHEALTH": "Max Healthcare",
    "INDHOTEL": "Indian Hotels", "PERSISTENT": "Persistent", "FEDERALBNK": "Federal Bank",
    "DIXON": "Dixon Tech", "CUMMINSIND": "Cummins India", "HDFCAMC": "HDFC AMC",
    "GODREJPROP": "Godrej Properties", "IDFCFIRSTB": "IDFC First Bank", "AUBANK": "AU Small Finance",
    "COFORGE": "Coforge", "LUPIN": "Lupin", "POLYCAB": "Polycab", "TCS": "TCS", "ITC": "ITC",
    "CHOLAFIN": "Cholamandalam", "PFC": "PFC", "RECLTD": "REC", "MUTHOOTFIN": "Muthoot Finance",
}

INDEX_TOP_7_MAP = {
    "NIFTY": [(STOCK_DISPLAY_NAMES[c], c) for c in NIFTY_FALLBACK_WEIGHTS],
    "BANKNIFTY": [
        ("HDFC Bank", "HDFCBANK"),
        ("ICICI Bank", "ICICIBANK"),
        ("SBI", "SBIN"),
        ("Kotak Bank", "KOTAKBANK"),
        ("Axis Bank", "AXISBANK"),
        ("IndusInd Bank", "INDUSINDBK"),
        ("Bank of Baroda", "BANKBARODA"),
        ("Canara Bank", "CANBK"),
    ],
    "FINNIFTY": [
        ("HDFC Bank", "HDFCBANK"),
        ("ICICI Bank", "ICICIBANK"),
        ("Bajaj Finance", "BAJFINANCE"),
        ("Kotak Bank", "KOTAKBANK"),
        ("SBI", "SBIN"),
        ("Axis Bank", "AXISBANK"),
        ("Bajaj Finserv", "BAJAJFINSV"),
        ("SBI Life", "SBILIFE"),
    ],
    "MIDCPNIFTY": [
        ("Max Healthcare", "MAXHEALTH"),
        ("Indian Hotels", "INDHOTEL"),
        ("Persistent", "PERSISTENT"),
        ("Federal Bank", "FEDERALBNK"),
        ("Dixon Tech", "DIXON"),
        ("Cummins India", "CUMMINSIND"),
        ("HDFC AMC", "HDFCAMC"),
        ("Godrej Properties", "GODREJPROP"),
    ],
}

SECTOR_SPECS = [
    {
        "label": "Nifty Bank",
        "nse_names": ["NIFTY BANK"],
        "groww_codes": ["NIFTYBANK"],
        "yf_tickers": ["^NSEBANK"],
    },
    {
        "label": "FinNifty",
        "nse_names": ["NIFTY FINANCIAL SERVICES", "NIFTY FIN SERVICE"],
        "groww_codes": ["FINNIFTY"],
        "yf_tickers": ["NIFTY_FIN_SERVICE.NS"],
    },
    {
        "label": "Nifty IT",
        "nse_names": ["NIFTY IT"],
        "groww_codes": ["CNXIT", "NIFTYIT"],
        "yf_tickers": ["^CNXIT"],
    },
    {
        "label": "Nifty Consumer Durables",
        "nse_names": ["NIFTY CONSUMER DURABLES"],
        "groww_codes": ["NIFTYCONSDUR", "CNXCONSDUR"],
        "yf_tickers": ["NIFTY_CONSR_DURBL.NS", "^CNXCONSUM"],
    },
    {
        "label": "Nifty Energy",
        "nse_names": ["NIFTY ENERGY"],
        "groww_codes": ["CNXENERGY", "NIFTYENERGY"],
        "yf_tickers": ["^CNXENERGY"],
    },
    {
        "label": "Nifty Oil & Gas",
        "nse_names": ["NIFTY OIL & GAS", "NIFTY OIL AND GAS"],
        "groww_codes": ["NIFTYOILGAS"],
        "yf_tickers": ["NIFTY_OIL_AND_GAS.NS"],
    },
    {
        "label": "Nifty Auto",
        "nse_names": ["NIFTY AUTO"],
        "groww_codes": ["CNXAUTO", "NIFTYAUTO"],
        "yf_tickers": ["^CNXAUTO"],
    },
]

ADV_DEC_INDEX_MAP = {
    "NIFTY 50": {
        "nse_names": ["NIFTY 50"],
        "constituents": [
            "HDFCBANK", "RELIANCE", "ICICIBANK", "BHARTIARTL", "INFY", "LT", "TCS",
            "SBIN", "AXISBANK", "ITC", "KOTAKBANK", "BAJFINANCE", "HINDUNILVR",
            "MARUTI", "M&M", "SUNPHARMA", "NTPC", "TITAN", "ULTRACEMCO", "HCLTECH",
            "TATAMOTORS", "POWERGRID", "ONGC", "COALINDIA", "ASIANPAINT", "ADANIPORTS",
            "ADANIENT", "BAJAJFINSV", "BEL", "TRENT", "JSWSTEEL", "TATASTEEL", "WIPRO",
            "NESTLEIND", "GRASIM", "TECHM", "HINDALCO", "CIPLA", "DRREDDY", "SBILIFE",
            "HDFCLIFE", "INDUSINDBK", "EICHERMOT", "BAJAJ-AUTO", "HEROMOTOCO",
            "APOLLOHOSP", "BPCL", "BRITANNIA", "DIVISLAB", "SHRIRAMFIN",
        ],
    },
    "BANKNIFTY": {
        "nse_names": ["NIFTY BANK"],
        "constituents": [
            "HDFCBANK", "ICICIBANK", "SBIN", "KOTAKBANK", "AXISBANK", "INDUSINDBK",
            "BANKBARODA", "PNB", "CANBK", "AUBANK", "FEDERALBNK", "IDFCFIRSTB",
        ],
    },
    "MIDCPNIFTY": {
        "nse_names": ["NIFTY MIDCAP SELECT"],
        "constituents": [
            "MAXHEALTH", "INDHOTEL", "PERSISTENT", "FEDERALBNK", "DIXON", "CUMMINSIND",
            "HDFCAMC", "GODREJPROP", "IDFCFIRSTB", "COFORGE", "AUROPHARMA", "LUPIN",
            "POLYCAB", "MPHASIS", "PIIND", "ASHOKLEY", "BHARATFORG", "CONCOR",
            "VOLTAS", "ASTRAL", "MRF", "PAGEIND", "UPL", "YESBANK", "IDEA",
        ],
    },
    "FINNIFTY": {
        "nse_names": ["NIFTY FINANCIAL SERVICES"],
        "constituents": [
            "HDFCBANK", "ICICIBANK", "BAJFINANCE", "KOTAKBANK", "SBIN", "AXISBANK",
            "BAJAJFINSV", "SBILIFE", "HDFCLIFE", "SHRIRAMFIN", "CHOLAFIN", "PFC",
            "RECLTD", "ICICIPRULI", "ICICIGI", "SBICARD", "MUTHOOTFIN", "HDFCAMC",
            "LICHSGFIN", "MCX",
        ],
    },
}

MCX_COMMODITIES = [
    {"symbol": "GOLD", "label": "Gold", "yf_ticker": "GC=F"},
    {"symbol": "GOLDM", "label": "Gold Mini", "yf_ticker": "GC=F"},
    {"symbol": "SILVER", "label": "Silver", "yf_ticker": "SI=F"},
    {"symbol": "SILVERM", "label": "Silver Mini", "yf_ticker": "SI=F"},
    {"symbol": "CRUDEOIL", "label": "Crude Oil", "yf_ticker": "CL=F"},
    {"symbol": "CRUDEOILM", "label": "Crude Oil Mini", "yf_ticker": "CL=F"},
    {"symbol": "NATURALGAS", "label": "Natural Gas", "yf_ticker": "NG=F"},
    {"symbol": "NATGASMINI", "label": "Natural Gas Mini", "yf_ticker": "NG=F"},
]
MCX_SYMBOL_LABELS = {c["symbol"]: f"{c['symbol']} ({c['label']})" for c in MCX_COMMODITIES}
MCX_CONTRACT_CACHE = {"ts": 0.0, "data": {}}
MCX_CACHE_LOCK = threading.Lock()

# Shared background worker state (survives browser reloads / closed tabs)
COLLECTOR_STATE = {
    "started": False,
    "last_fetch_at": None,
    "last_fetch_status": "Initializing...",
    "last_mcx_fetch_at": None,
    "last_mcx_status": "Pending hourly MCX cycle",
    "last_mcx_hour": None,
    "last_gsheet_sync_at": None,
    "last_gsheet_status": "Not synced yet",
    "fetch_interval_sec": 900,
    "force_market_hours": False,
    "force_gsheet_sync": False,
    "gsheet_symbol": "NIFTY",
    "gsheet_timeframe": "15 min",
    "cycles": 0,
}
COLLECTOR_STATE_LOCK = threading.Lock()
RUNTIME_SECRETS = {}
RUNTIME_SECRETS_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# Secrets & Configuration Helpers
# ---------------------------------------------------------------------------
def _format_toml_value(val):
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    escaped = (
        str(val)
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", "\\r")
        .replace("\n", "\\n")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def _load_toml_secrets():
    """Load secrets.toml (or secret.toml fallback) as a dict."""
    alt_path = os.path.join(BASE_DIR, ".streamlit", "secret.toml")
    path_to_read = SECRETS_PATH if os.path.exists(SECRETS_PATH) else (alt_path if os.path.exists(alt_path) else None)
    if not path_to_read:
        return {}
    try:
        import tomllib
        with open(path_to_read, "rb") as f:
            return tomllib.load(f)
    except Exception:
        pass
    try:
        import toml
        with open(path_to_read, "r", encoding="utf-8") as f:
            return toml.load(f)
    except Exception:
        pass
    try:
        with open(path_to_read, "r", encoding="utf-8") as f:
            lines = f.readlines()
        result = {}
        section = None
        for line in lines:
            line_str = line.strip()
            if line_str.startswith("[") and line_str.endswith("]"):
                section = line_str[1:-1].strip()
                result.setdefault(section, {})
            elif section and "=" in line_str and not line_str.startswith("#"):
                k, v = line_str.split("=", 1)
                result[section][k.strip()] = v.strip().strip('"').strip("'")
        return result
    except Exception:
        return {}


def _save_setting_sqlite(section_name, kv_dict):
    """Persist configuration key/values in local SQLite as a fallback when secrets.toml is read-only."""
    try:
        with DB_LOCK:
            conn = sqlite3.connect(DB_FILE, timeout=15)
            cursor = conn.cursor()
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS app_settings (
                    section TEXT NOT NULL,
                    key TEXT NOT NULL,
                    value TEXT NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (section, key)
                );
                """
            )
            for k, v in kv_dict.items():
                cursor.execute(
                    """
                    INSERT INTO app_settings (section, key, value, updated_at)
                    VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(section, key) DO UPDATE SET
                        value = excluded.value,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (str(section_name), str(k), str(v)),
                )
            conn.commit()
            conn.close()
        return True
    except Exception:
        return False


def _load_setting_sqlite(section_name):
    """Load configuration key/values for a section from SQLite app_settings."""
    if not os.path.exists(DB_FILE):
        return {}
    try:
        with DB_LOCK:
            conn = sqlite3.connect(DB_FILE, timeout=15)
            cursor = conn.cursor()
            cursor.execute(
                "SELECT key, value FROM app_settings WHERE section = ?",
                (str(section_name),),
            )
            rows = cursor.fetchall()
            conn.close()
        return {str(k): str(v) for k, v in rows}
    except Exception:
        return {}


def _delete_setting_sqlite(section_name):
    """Remove SQLite override for a section after secrets.toml has been written."""
    if not os.path.exists(DB_FILE):
        return
    try:
        with DB_LOCK:
            conn = sqlite3.connect(DB_FILE, timeout=15)
            cursor = conn.cursor()
            cursor.execute("DELETE FROM app_settings WHERE section = ?", (str(section_name),))
            conn.commit()
            conn.close()
    except Exception:
        pass


def _save_config_section(section_name, kv_dict):
    """
    Save config section to runtime memory/session, .streamlit/secrets.toml (when writable),
    or SQLite fallback (when deployed on a read-only web host such as Streamlit Cloud).
    Returns (ok: bool, target: str, message: str).
    """
    clean_kv = {str(k): str(v) for k, v in kv_dict.items()}
    with RUNTIME_SECRETS_LOCK:
        RUNTIME_SECRETS.setdefault(section_name, {}).update(clean_kv)
    try:
        ss_rt = st.session_state.setdefault("_runtime_secrets", {})
        ss_rt.setdefault(section_name, {}).update(clean_kv)
    except Exception:
        pass

    toml_err = None
    try:
        existing = _load_toml_secrets()
        existing.setdefault(section_name, {})
        if not isinstance(existing[section_name], dict):
            existing[section_name] = {}
        existing[section_name].update(clean_kv)
        lines_out = []
        for sec, vals in existing.items():
            if not isinstance(vals, dict):
                continue
            lines_out.append(f"[{sec}]\n")
            for k, v in vals.items():
                lines_out.append(f"{k} = {_format_toml_value(v)}\n")
            lines_out.append("\n")
        os.makedirs(os.path.dirname(SECRETS_PATH), exist_ok=True)
        with open(SECRETS_PATH, "w", encoding="utf-8") as f:
            f.writelines(lines_out)
        try:
            if hasattr(st, "secrets") and hasattr(st.secrets, "_reset"):
                st.secrets._reset()
        except Exception:
            pass
        _delete_setting_sqlite(section_name)
        return True, "secrets.toml", "Saved to `.streamlit/secrets.toml`!"
    except Exception as exc:
        toml_err = exc

    if _save_setting_sqlite(section_name, clean_kv):
        return (
            True,
            "sqlite",
            f"Saved for this live deployment (`.streamlit/secrets.toml` is read-only here: {type(toml_err).__name__}). "
            f"To persist across cloud restarts, also add `[{section_name}]` in App Settings → Secrets.",
        )

    return (
        True,
        "memory",
        f"Activated in live server memory (disk storage is read-only: {type(toml_err).__name__}). "
        f"Add `[{section_name}]` in App Settings → Secrets to persist across restarts.",
    )


def _save_toml_section(section_name, kv_dict):
    """Write or update a [section] block inside .streamlit/secrets.toml with runtime/DB fallback."""
    ok, _, _ = _save_config_section(section_name, kv_dict)
    return ok


def _read_secret_section(section_name):
    """Read a config section safely from st.secrets, secrets.toml, SQLite fallback, and runtime state."""
    merged = {}
    try:
        if hasattr(st, "secrets") and section_name in st.secrets:
            merged.update(dict(st.secrets[section_name]))
    except Exception:
        pass
    file_sec = _load_toml_secrets().get(section_name, {})
    if isinstance(file_sec, dict):
        merged.update(file_sec)
    db_sec = _load_setting_sqlite(section_name)
    if db_sec:
        merged.update(db_sec)
    with RUNTIME_SECRETS_LOCK:
        rt_sec = dict(RUNTIME_SECRETS.get(section_name, {}))
    if rt_sec:
        merged.update(rt_sec)
    try:
        ss_sec = st.session_state.get("_runtime_secrets", {}).get(section_name, {})
        if isinstance(ss_sec, dict):
            merged.update(ss_sec)
    except Exception:
        pass
    return merged


def get_supabase_secrets():
    sb = _read_secret_section("supabase")
    url = str(sb.get("url", "")).strip()
    key = str(sb.get("key", "")).strip()
    if url and key and url != "YOUR_SUPABASE_URL" and key != "YOUR_SUPABASE_ANON_KEY":
        return {"url": url, "key": key}
    return None


def get_google_sheets_secrets():
    gs = _read_secret_section("google_sheets")
    spreadsheet_id = str(gs.get("spreadsheet_id", "")).strip()
    credentials_file = str(gs.get("credentials_file", "")).strip()
    credentials_json = gs.get("credentials_json", "")
    sync_symbol = str(gs.get("sync_symbol", "NIFTY")).strip().upper() or "NIFTY"
    sync_timeframe = str(gs.get("sync_timeframe", "15 min")).strip() or "15 min"
    if not spreadsheet_id or spreadsheet_id == "YOUR_GOOGLE_SHEET_ID":
        return None
    return {
        "spreadsheet_id": spreadsheet_id,
        "credentials_file": credentials_file,
        "credentials_json": credentials_json,
        "sync_symbol": sync_symbol,
        "sync_timeframe": sync_timeframe,
    }


def _token_expiry(token):
    """Expiry time inside a Dhan (JWT) access token, or 0 if it cannot be read."""
    try:
        body = token.split(".")[1]
        return float(json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))["exp"])
    except Exception:
        return 0.0


def dhan_token_status():
    cfg = get_dhan_secrets()
    if not cfg:
        return "Dhan: no credentials found (secrets need a [dhan] section with client_id and access_token)."
    exp = _token_expiry(cfg["access_token"])
    if not exp:
        return "Dhan: token found, but it does not look like a valid access token. Copy the whole token again."
    when = datetime.fromtimestamp(exp, tz=IST).strftime("%d-%b %H:%M IST")
    return f"Dhan token {'EXPIRED on' if exp < time.time() else 'valid until'} {when}."


def get_dhan_secrets():
    """Read optional DhanHQ v2 API credentials for live MCX option chains."""
    dh = _read_secret_section("dhan")
    try:  # a token in app secrets beats an older one saved earlier from the sidebar
        fresh = dict(st.secrets["dhan"])
        if _token_expiry(str(fresh.get("access_token", "")).strip()) > _token_expiry(
                str(dh.get("access_token", "")).strip()):
            dh = {**dh, **fresh}
    except Exception:
        pass
    client_id = str(dh.get("client_id", "")).strip()
    access_token = str(dh.get("access_token", "")).strip()
    if (
        client_id
        and access_token
        and client_id != "YOUR_DHAN_CLIENT_ID"
        and access_token != "YOUR_DHAN_ACCESS_TOKEN"
    ):
        return {"client_id": client_id, "access_token": access_token}
    return None


# ---------------------------------------------------------------------------
# Market Schedule Helpers
# ---------------------------------------------------------------------------
def is_market_open(now_ist=None):
    now = now_ist or datetime.now(IST)
    if now.weekday() >= 5:
        return False, "Market is closed on weekends (Mon-Fri active)."
    if now.strftime("%Y-%m-%d") in NSE_HOLIDAYS:
        return False, "Market is closed today (NSE Holiday)."
    current_time = now.time()
    if not (dtime(9, 0) <= current_time <= dtime(15, 30)):
        return False, f"Paused outside trading hours (09:00 - 15:30 IST). Current: {current_time.strftime('%H:%M:%S')} IST"
    return True, "Market is open."


def is_mcx_market_open(now_ist=None):
    """MCX Commodity market hours: Mon-Fri, 09:00 AM - 11:55 PM IST (excluding holidays)."""
    now = now_ist or datetime.now(IST)
    if now.weekday() >= 5:
        return False, "MCX is closed on weekends (Mon-Fri active)."
    if now.strftime("%Y-%m-%d") in NSE_HOLIDAYS:
        return False, "MCX is closed today (Exchange Holiday)."
    current_time = now.time()
    if not (dtime(9, 0) <= current_time <= dtime(23, 55)):
        return False, f"Paused outside MCX hours (09:00 - 23:55 IST). Current: {current_time.strftime('%H:%M:%S')} IST"
    return True, "MCX market is open."


def is_gsheet_sync_window(now_ist=None):
    """Google Sheet auto-sync window: Mon-Fri, 09:30 AM - 03:00 PM IST (excluding holidays)."""
    now = now_ist or datetime.now(IST)
    if now.weekday() >= 5:
        return False, "Weekend (Mon-Fri 09:30 - 15:00 IST)"
    if now.strftime("%Y-%m-%d") in NSE_HOLIDAYS:
        return False, "NSE Holiday"
    current_time = now.time()
    if not (dtime(9, 30) <= current_time <= dtime(15, 0)):
        return False, f"Outside 09:30 - 15:00 IST (Now: {current_time.strftime('%H:%M')} IST)"
    return True, "Active sync window (09:30 - 15:00 IST)"


# ---------------------------------------------------------------------------
# SQLite & Supabase Persistence
# ---------------------------------------------------------------------------
def init_sqlite_db():
    with DB_LOCK:
        conn = sqlite3.connect(DB_FILE, timeout=15)
        cursor = conn.cursor()
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS nse_options_data (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL,
                time TEXT NOT NULL,
                symbol TEXT NOT NULL,
                expiry_type TEXT DEFAULT 'current_week',
                expiry_date TEXT DEFAULT '',
                spot_price REAL,
                total_ce_oi INTEGER,
                ce_change_pct REAL,
                total_pe_oi INTEGER,
                pe_change_pct REAL,
                pcr REAL,
                diff_ce_pe INTEGER,
                max_pain REAL,
                otm_metrics TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        # Safe schema migration for pre-existing nse_data.db
        cursor.execute("PRAGMA table_info(nse_options_data);")
        existing_cols = {row[1] for row in cursor.fetchall()}
        if "expiry_type" not in existing_cols:
            cursor.execute("ALTER TABLE nse_options_data ADD COLUMN expiry_type TEXT DEFAULT 'current_week';")
        if "expiry_date" not in existing_cols:
            cursor.execute("ALTER TABLE nse_options_data ADD COLUMN expiry_date TEXT DEFAULT '';")

        cursor.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_nse_options_lookup
            ON nse_options_data (symbol, date, expiry_type, time);
            """
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS nifty_opening_range (
                date TEXT PRIMARY KEY,
                range_high REAL NOT NULL,
                range_low REAL NOT NULL,
                computed_at TEXT NOT NULL
            );
            """
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS mcx_options_data (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL,
                time TEXT NOT NULL,
                commodity TEXT NOT NULL,
                expiry_date TEXT DEFAULT '',
                fut_symbol TEXT DEFAULT '',
                spot_price REAL DEFAULT 0.0,
                total_ce_oi INTEGER DEFAULT 0,
                total_pe_oi INTEGER DEFAULT 0,
                pcr REAL DEFAULT 0.0,
                diff_ce_pe INTEGER DEFAULT 0,
                source TEXT DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        cursor.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_mcx_options_lookup
            ON mcx_options_data (commodity, date, time);
            """
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS app_settings (
                section TEXT NOT NULL,
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (section, key)
            );
            """
        )
        conn.commit()
        conn.close()


init_sqlite_db()


def insert_to_sqlite(symbol, record):
    """Upsert a snapshot row for (date, time, symbol, expiry_type) into SQLite."""
    date_str = record.get("date") or datetime.now(IST).strftime("%Y-%m-%d")
    time_str = record.get("time", record.get("Time", ""))
    expiry_type = record.get("expiry_type", "current_week")
    expiry_date = record.get("expiry_date", "")
    ce_oi = int(record.get("total_ce_oi", record.get("Total CE OI", 0)) or 0)
    pe_oi = int(record.get("total_pe_oi", record.get("Total PE OI", 0)) or 0)
    diff_oi = pe_oi - ce_oi
    pcr = float(record.get("pcr", record.get("PCR", 0.0)) or 0.0)
    spot_price = float(record.get("spot_price", 0.0) or 0.0)
    sym_up = symbol.upper()

    try:
        with DB_LOCK:
            conn = sqlite3.connect(DB_FILE, timeout=15)
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT id FROM nse_options_data
                WHERE date = ? AND time = ? AND symbol = ? AND COALESCE(expiry_type, 'current_week') = ?
                LIMIT 1
                """,
                (date_str, time_str, sym_up, expiry_type),
            )
            existing = cursor.fetchone()
            if existing:
                cursor.execute(
                    """
                    UPDATE nse_options_data
                    SET expiry_date = ?, spot_price = ?, total_ce_oi = ?, total_pe_oi = ?,
                        pcr = ?, diff_ce_pe = ?
                    WHERE id = ?
                    """,
                    (expiry_date, spot_price, ce_oi, pe_oi, pcr, diff_oi, existing[0]),
                )
            else:
                cursor.execute(
                    """
                    INSERT INTO nse_options_data (
                        date, time, symbol, expiry_type, expiry_date, spot_price,
                        total_ce_oi, ce_change_pct, total_pe_oi, pe_change_pct,
                        pcr, diff_ce_pe, max_pain, otm_metrics
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        date_str, time_str, sym_up, expiry_type, expiry_date, spot_price,
                        ce_oi, 0.0, pe_oi, 0.0, pcr, diff_oi, 0.0, "{}",
                    ),
                )
            conn.commit()
            conn.close()
        return True, "Success"
    except Exception as e:
        return False, str(e)


def fetch_from_sqlite_historical(symbol, date_str, expiry_type=None):
    if not os.path.exists(DB_FILE):
        return []
    try:
        with DB_LOCK:
            conn = sqlite3.connect(DB_FILE, timeout=15)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            if expiry_type:
                cursor.execute(
                    """
                    SELECT date, time, symbol, COALESCE(expiry_type, 'current_week') AS expiry_type,
                           COALESCE(expiry_date, '') AS expiry_date, spot_price,
                           total_ce_oi, total_pe_oi, pcr, diff_ce_pe
                    FROM nse_options_data
                    WHERE symbol = ? AND date = ? AND COALESCE(expiry_type, 'current_week') = ?
                    ORDER BY time ASC
                    """,
                    (symbol.upper(), date_str, expiry_type),
                )
            else:
                cursor.execute(
                    """
                    SELECT date, time, symbol, COALESCE(expiry_type, 'current_week') AS expiry_type,
                           COALESCE(expiry_date, '') AS expiry_date, spot_price,
                           total_ce_oi, total_pe_oi, pcr, diff_ce_pe
                    FROM nse_options_data
                    WHERE symbol = ? AND date = ?
                    ORDER BY time ASC
                    """,
                    (symbol.upper(), date_str),
                )
            rows = cursor.fetchall()
            conn.close()
        return [
            {
                "date": r["date"],
                "time": r["time"],
                "symbol": r["symbol"],
                "expiry_type": r["expiry_type"],
                "expiry_date": r["expiry_date"],
                "spot_price": r["spot_price"] or 0.0,
                "total_ce_oi": r["total_ce_oi"] or 0,
                "total_pe_oi": r["total_pe_oi"] or 0,
                "pcr": r["pcr"] or 0.0,
                "diff_ce_pe": (r["total_pe_oi"] or 0) - (r["total_ce_oi"] or 0),
            }
            for r in rows
        ]
    except Exception:
        return []


def insert_to_supabase(symbol, record):
    sb = get_supabase_secrets()
    if not sb:
        return False, "Not Configured"
    try:
        date_str = record.get("date") or datetime.now(IST).strftime("%Y-%m-%d")
        ce_oi = int(record.get("total_ce_oi", record.get("Total CE OI", 0)) or 0)
        pe_oi = int(record.get("total_pe_oi", record.get("Total PE OI", 0)) or 0)
        payload = {
            "date": date_str,
            "time": record.get("time", record.get("Time", "")),
            "symbol": symbol.upper(),
            "spot_price": record.get("spot_price", 0.0),
            "total_ce_oi": ce_oi,
            "ce_change_pct": 0,
            "total_pe_oi": pe_oi,
            "pe_change_pct": 0,
            "pcr": record.get("pcr", record.get("PCR", 0)),
            "diff_ce_pe": pe_oi - ce_oi,
            "otm_metrics": json.dumps(
                {
                    "expiry_type": record.get("expiry_type", "current_week"),
                    "expiry_date": record.get("expiry_date", ""),
                }
            ),
        }
        headers = {
            "apikey": sb["key"],
            "Authorization": f"Bearer {sb['key']}",
            "Content-Type": "application/json",
            "Prefer": "return=minimal",
        }
        res = requests.post(f"{sb['url']}/rest/v1/nse_options_data", headers=headers, json=payload, timeout=5)
        if res.status_code in (200, 201, 204):
            return True, "Success"
        return False, f"HTTP {res.status_code}"
    except Exception as e:
        return False, str(e)


def fetch_from_supabase_historical(symbol, date_str, expiry_type=None):
    sb = get_supabase_secrets()
    if not sb:
        return None
    try:
        headers = {
            "apikey": sb["key"],
            "Authorization": f"Bearer {sb['key']}",
            "Content-Type": "application/json",
        }
        endpoint = f"{sb['url']}/rest/v1/nse_options_data?symbol=eq.{symbol.upper()}&date=eq.{date_str}&select=*&order=time.asc"
        res = requests.get(endpoint, headers=headers, timeout=10)
        if res.status_code != 200:
            return None
        rows = res.json()
        parsed = []
        for r in rows:
            meta = {}
            raw_meta = r.get("otm_metrics")
            if isinstance(raw_meta, str) and raw_meta:
                try:
                    meta = json.loads(raw_meta)
                except Exception:
                    meta = {}
            elif isinstance(raw_meta, dict):
                meta = raw_meta
            r_exp_type = r.get("expiry_type") or meta.get("expiry_type") or "current_week"
            r_exp_date = r.get("expiry_date") or meta.get("expiry_date") or ""
            if expiry_type and r_exp_type != expiry_type:
                continue
            ce_oi = r.get("total_ce_oi", 0) or 0
            pe_oi = r.get("total_pe_oi", 0) or 0
            parsed.append(
                {
                    "date": r.get("date", date_str),
                    "time": r.get("time", ""),
                    "symbol": r.get("symbol", symbol.upper()),
                    "expiry_type": r_exp_type,
                    "expiry_date": r_exp_date,
                    "spot_price": r.get("spot_price", 0.0) or 0.0,
                    "total_ce_oi": ce_oi,
                    "total_pe_oi": pe_oi,
                    "pcr": r.get("pcr", 0.0) or 0.0,
                    "diff_ce_pe": pe_oi - ce_oi,
                }
            )
        return parsed
    except Exception:
        return None


def fetch_historical_data(symbol, date_str, expiry_type=None, db_source="Auto (Supabase -> SQLite)"):
    data = None
    if db_source in ["Auto (Supabase -> SQLite)", "Supabase Cloud Only"]:
        data = fetch_from_supabase_historical(symbol, date_str, expiry_type=expiry_type)
    if db_source == "Local SQLite Only" or (db_source == "Auto (Supabase -> SQLite)" and not data):
        data = fetch_from_sqlite_historical(symbol, date_str, expiry_type=expiry_type)
    return data or []


# ---------------------------------------------------------------------------
# NSE / Groww / Yahoo Finance Data Fetchers
# ---------------------------------------------------------------------------
def _get_nse_session(force_refresh=False):
    """Return a cookie-primed requests.Session for NSE India JSON endpoints."""
    global _NSE_SESSION, _NSE_SESSION_TS
    with NSE_SESSION_LOCK:
        now_ts = time.time()
        if _NSE_SESSION is None or force_refresh or (now_ts - _NSE_SESSION_TS > 240):
            sess = requests.Session()
            sess.headers.update(
                {
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/124.0.0.0 Safari/537.36"
                    ),
                    "Accept": "application/json, text/plain, */*",
                    "Accept-Language": "en-US,en;q=0.9",
                    "Referer": "https://www.nseindia.com/option-chain",
                }
            )
            try:
                sess.get("https://www.nseindia.com/option-chain", timeout=8)
            except Exception:
                pass
            _NSE_SESSION = sess
            _NSE_SESSION_TS = now_ts
        return _NSE_SESSION


def _parse_date_flexible(val):
    if not val:
        return None
    if isinstance(val, (int, float)):
        try:
            ts = val / 1000.0 if val > 10_000_000_000 else float(val)
            return datetime.fromtimestamp(ts, tz=IST).date()
        except Exception:
            return None
    s = str(val).strip()
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _select_three_expiries(expiry_dates):
    """
    Given a list of date objects, return:
    {
      'current_week': date | None,
      'next_week': date | None,
      'current_month': date | None,
    }
    """
    today_ist = datetime.now(IST).date()
    valid = sorted({d for d in expiry_dates if d is not None and d >= today_ist})
    if not valid:
        return {"current_week": None, "next_week": None, "current_month": None}

    current_week = valid[0]
    next_week = valid[1] if (len(valid) > 1 and (valid[1] - current_week).days <= 10) else None

    same_month = [d for d in valid if d.year == current_week.year and d.month == current_week.month]
    current_month = max(same_month) if same_month else valid[-1]
    return {
        "current_week": current_week,
        "next_week": next_week,
        "current_month": current_month,
    }


def _extract_groww_expiry_dates(oc_json):
    """Extract all expiry dates from a Groww option chain JSON payload."""
    candidates = []
    oc = oc_json.get("optionChain", {}) if isinstance(oc_json, dict) else {}
    containers = (
        oc_json,
        oc_json.get("expiryDetailsDto", {}) if isinstance(oc_json, dict) else {},
        oc_json.get("expiryDetails", {}) if isinstance(oc_json, dict) else {},
        oc,
        oc.get("expiryDetailsDto", {}) if isinstance(oc, dict) else {},
        oc.get("expiryDetails", {}) if isinstance(oc, dict) else {},
    )
    for container in containers:
        if not isinstance(container, dict):
            continue
        for key in ("expiryDates", "expiries", "allExpiries", "expiryList"):
            raw_list = container.get(key)
            if isinstance(raw_list, list):
                for item in raw_list:
                    d = _parse_date_flexible(item)
                    if d:
                        candidates.append(d)
        for key in ("currentExpiry", "expiryDate"):
            d = _parse_date_flexible(container.get(key))
            if d:
                candidates.append(d)
    return sorted(set(candidates))


ATM_STRIKES_EACH_SIDE = 10  # NIFTY current week: strikes counted on each side of spot


def _near_spot_oi(rows, spot):
    """
    (CE OI, PE OI) summed over the 10 strikes above spot and the 10 at or below it.
    rows: (strike, ce_oi, pe_oi). Returns (0, 0) when spot is unknown, so that a
    full-chain total is never saved by mistake.
    """
    spot = float(spot or 0) or float(get_live_stock_quote("NIFTY").get("ltp", 0) or 0)
    if spot <= 0:
        return 0, 0
    rows = sorted(rows)
    below = [r for r in rows if r[0] <= spot][-ATM_STRIKES_EACH_SIDE:]
    above = [r for r in rows if r[0] > spot][:ATM_STRIKES_EACH_SIDE]
    return sum(r[1] for r in below + above), sum(r[2] for r in below + above)


def _groww_near_spot_oi(oc_json):
    rows = []
    for row in oc_json.get("optionChain", {}).get("optionChains", []):
        strike = float(row.get("strikePrice") or 0)
        strike = strike / 100 if strike > 500000 else strike  # Groww may send paise
        ce, pe = (int((row.get(k) or {}).get("openInterest", 0) or 0) for k in ("callOption", "putOption"))
        rows.append((strike, ce, pe))
    return _near_spot_oi(rows, 0)


def _sum_groww_oi(oc_json):
    chains = oc_json.get("optionChain", {}).get("optionChains", []) if isinstance(oc_json, dict) else []
    total_ce = 0
    total_pe = 0
    for row in chains:
        total_ce += int((row.get("callOption") or {}).get("openInterest", 0) or 0)
        total_pe += int((row.get("putOption") or {}).get("openInterest", 0) or 0)
    return total_ce, total_pe


def _fetch_groww_oc_with_err(symbol, expiry_iso=None):
    groww_sym = GROWW_SYMBOL_MAP.get(symbol.upper(), symbol.lower())
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://groww.in/",
    }
    if expiry_iso and expiry_iso != "latest":
        urls = [
            f"https://groww.in/v1/api/option_chain_service/v1/option_chain/derivatives/{groww_sym}?expiry={expiry_iso}",
            f"https://groww.in/v1/api/option_chain_service/v1/option_chain/{groww_sym}?expiry={expiry_iso}",
        ]
    else:
        urls = [
            f"https://groww.in/v1/api/option_chain_service/v1/option_chain/{groww_sym}?expiry=latest",
        ]

    last_err = None
    for url in urls:
        try:
            res = requests.get(url, headers=headers, timeout=10)
            if res.status_code == 200:
                data = res.json()
                chains = data.get("optionChain", {}).get("optionChains", [])
                if chains:
                    return data, None
                last_err = "Empty optionChains"
            else:
                last_err = f"HTTP {res.status_code}"
        except Exception as e:
            last_err = str(e)
    return None, last_err


def _fetch_groww_oc(symbol, expiry_iso=None):
    data, _ = _fetch_groww_oc_with_err(symbol, expiry_iso=expiry_iso)
    return data


def _fetch_nse_all_expiries_oi(symbol):
    """Query NSE v3 option-chain endpoints for current_week, next_week, and current_month."""
    try:
        sess = _get_nse_session()
        info_url = f"https://www.nseindia.com/api/option-chain-contract-info?symbol={symbol.upper()}"
        res = sess.get(info_url, timeout=10)
        if res.status_code in (401, 403):
            sess = _get_nse_session(force_refresh=True)
            res = sess.get(info_url, timeout=10)
        if res.status_code != 200:
            return {}

        raw_expiries = (res.json() or {}).get("expiryDates", [])
        date_to_raw = {}
        for raw_exp in raw_expiries:
            d = _parse_date_flexible(raw_exp)
            if d:
                date_to_raw[d] = raw_exp

        selected = _select_three_expiries(list(date_to_raw.keys()))
        needed_raws = {
            date_to_raw[d]
            for d in selected.values()
            if d is not None and d in date_to_raw
        }

        totals_by_raw = {}
        near_raw = date_to_raw.get(selected["current_week"])
        near_totals = (0, 0)
        for raw_exp in sorted(needed_raws):
            v3_url = (
                f"https://www.nseindia.com/api/option-chain-v3"
                f"?type=Indices&symbol={symbol.upper()}&expiry={raw_exp}"
            )
            r_v3 = sess.get(v3_url, timeout=10)
            if r_v3.status_code != 200 or not r_v3.text:
                continue
            payload = r_v3.json() or {}
            records = payload.get("records", {})
            if symbol.upper() == "NIFTY" and raw_exp == near_raw:
                near_totals = _near_spot_oi(
                    [(float(i["strikePrice"]),
                      int((i.get("CE") or {}).get("openInterest", 0) or 0),
                      int((i.get("PE") or {}).get("openInterest", 0) or 0))
                     for i in records.get("data", [])],
                    records.get("underlyingValue"))
            ce_oi = 0
            pe_oi = 0
            for item in records.get("data", []):
                ce_oi += int((item.get("CE") or {}).get("openInterest", 0) or 0)
                pe_oi += int((item.get("PE") or {}).get("openInterest", 0) or 0)
            if ce_oi == 0 and pe_oi == 0:
                filtered = payload.get("filtered", {})
                ce_oi = int(round(float((filtered.get("CE") or {}).get("totOI", 0) or 0)))
                pe_oi = int(round(float((filtered.get("PE") or {}).get("totOI", 0) or 0)))
            if ce_oi > 0 or pe_oi > 0:
                totals_by_raw[raw_exp] = (ce_oi, pe_oi)

        out = {}
        for exp_type, exp_date in selected.items():
            if not exp_date:
                continue
            raw_exp = date_to_raw.get(exp_date)
            if raw_exp not in totals_by_raw:
                continue
            ce_oi, pe_oi = totals_by_raw[raw_exp]
            if symbol.upper() == "NIFTY" and exp_type == "current_week":
                ce_oi, pe_oi = near_totals
                if not (ce_oi or pe_oi):
                    continue
            pcr = round(pe_oi / ce_oi, 4) if ce_oi > 0 else 0.0
            out[exp_type] = {
                "expiry_date": exp_date.strftime("%Y-%m-%d"),
                "total_ce_oi": ce_oi,
                "total_pe_oi": pe_oi,
                "diff_oi": pe_oi - ce_oi,
                "pcr": pcr,
            }
        return out
    except Exception:
        return {}


def _extract_groww_active_expiry(oc_json):
    """Return the active expiry date represented by a Groww option chain response."""
    oc = oc_json.get("optionChain", {}) if isinstance(oc_json, dict) else {}
    containers = (
        oc_json.get("expiryDetailsDto", {}) if isinstance(oc_json, dict) else {},
        oc_json.get("expiryDetails", {}) if isinstance(oc_json, dict) else {},
        oc.get("expiryDetailsDto", {}) if isinstance(oc, dict) else {},
        oc.get("expiryDetails", {}) if isinstance(oc, dict) else {},
        oc,
        oc_json,
    )
    for container in containers:
        if not isinstance(container, dict):
            continue
        for key in ("currentExpiry", "expiryDate"):
            d = _parse_date_flexible(container.get(key))
            if d:
                return d
    return None


def _fetch_multi_expiry_public(symbol):
    """
    Fetch Total CE OI and Total PE OI for:
      - current_week
      - next_week
      - current_month
    Prefers NSE v3 option-chain endpoints, and falls back to Groww derivatives
    per-expiry queries when NSE is unavailable (e.g. on cloud IPs).
    """
    nse_data = _fetch_nse_all_expiries_oi(symbol)
    if nse_data and any((v.get("total_ce_oi", 0) > 0 or v.get("total_pe_oi", 0) > 0) for v in nse_data.values()):
        return nse_data

    latest_json, latest_err = _fetch_groww_oc_with_err(symbol)
    if not latest_json:
        with COLLECTOR_STATE_LOCK:
            COLLECTOR_STATE["last_fetch_status"] = f"Groww latest failed ({symbol}): {latest_err}"
        return {}

    exp_dates = _extract_groww_expiry_dates(latest_json)
    selected = _select_three_expiries(exp_dates)
    if not selected["current_week"]:
        near = symbol.upper() == "NIFTY"
        ce_oi, pe_oi = (_groww_near_spot_oi if near else _sum_groww_oi)(latest_json)
        return {
            "current_week": {
                "expiry_date": "Latest",
                "total_ce_oi": ce_oi,
                "total_pe_oi": pe_oi,
                "diff_oi": pe_oi - ce_oi,
                "pcr": round(pe_oi / ce_oi, 4) if ce_oi > 0 else 0.0,
            }
        }

    cache_by_iso = {}
    first_iso = selected["current_week"].strftime("%Y-%m-%d")
    ce0, pe0 = _sum_groww_oi(latest_json)
    cache_by_iso[first_iso] = (ce0, pe0)

    needed_isos = sorted(
        {
            d.strftime("%Y-%m-%d")
            for d in selected.values()
            if d is not None and d.strftime("%Y-%m-%d") not in cache_by_iso
        }
    )

    near_totals = _groww_near_spot_oi(latest_json) if symbol.upper() == "NIFTY" else None

    debug_notes = []
    for iso in needed_isos:
        time.sleep(0.2)
        res_json, err = _fetch_groww_oc_with_err(symbol, iso)
        if not res_json:
            debug_notes.append(f"{iso}: {err}")
            continue
        active_exp = _extract_groww_active_expiry(res_json)
        if active_exp is None or active_exp.strftime("%Y-%m-%d") == iso:
            cache_by_iso[iso] = _sum_groww_oi(res_json)
        else:
            debug_notes.append(f"{iso}: got {active_exp.strftime('%Y-%m-%d')}")

    if debug_notes:
        with COLLECTOR_STATE_LOCK:
            COLLECTOR_STATE["last_fetch_status"] = f"{symbol} Groww partial: " + "; ".join(debug_notes)

    result = {}
    for exp_type, exp_date in selected.items():
        if exp_date is None:
            continue
        iso = exp_date.strftime("%Y-%m-%d")
        if iso not in cache_by_iso:
            continue
        ce_oi, pe_oi = cache_by_iso[iso]
        if near_totals and exp_type == "current_week":
            ce_oi, pe_oi = near_totals
            if not (ce_oi or pe_oi):
                continue
        result[exp_type] = {
            "expiry_date": iso,
            "total_ce_oi": ce_oi,
            "total_pe_oi": pe_oi,
            "diff_oi": pe_oi - ce_oi,
            "pcr": round(pe_oi / ce_oi, 4) if ce_oi > 0 else 0.0,
        }
    return result


def get_live_stock_quote(symbol_code):
    groww_code = GROWW_CASH_MAP.get(symbol_code.upper(), symbol_code.upper())
    url = f"https://groww.in/v1/api/stocks_data/v1/tr_live_prices/exchange/NSE/segment/CASH/{groww_code}/latest"
    headers = {"User-Agent": "Mozilla/5.0"}
    try:
        res = requests.get(url, headers=headers, timeout=5)
        if res.status_code == 200:
            d = res.json()
            ltp = float(d.get("ltp") or 0.0)
            chg = float(d.get("dayChange") or 0.0)
            chg_pct = float(d.get("dayChangePerc") or 0.0)
            if ltp > 0:
                return {"ltp": ltp, "chg": chg, "chg_pct": chg_pct}
    except Exception:
        pass

    # Fallback to Yahoo Finance chart endpoint
    yf_sym = "^NSEI" if symbol_code.upper() in ("NIFTY", "NIFTY 50") else (
        "^NSEBANK" if symbol_code.upper() == "BANKNIFTY" else f"{symbol_code.upper()}.NS"
    )
    try:
        y_url = f"https://query1.finance.yahoo.com/v8/finance/chart/{yf_sym}?interval=1m&range=1d"
        res = requests.get(y_url, headers=headers, timeout=5)
        if res.status_code == 200:
            meta = res.json().get("chart", {}).get("result", [{}])[0].get("meta", {})
            ltp = float(meta.get("regularMarketPrice") or 0.0)
            prev = float(meta.get("chartPreviousClose") or meta.get("previousClose") or 0.0)
            if ltp > 0 and prev > 0:
                chg = ltp - prev
                chg_pct = (chg / prev) * 100.0
                return {"ltp": ltp, "chg": chg, "chg_pct": chg_pct}
    except Exception:
        pass
    return {"ltp": 0.0, "chg": 0.0, "chg_pct": 0.0}


@st.cache_data(ttl=900, show_spinner=False)
def fetch_nifty_top7_weights():
    """Top 8 NIFTY 50 stocks by free-float market cap from NSE India, else factsheet values."""
    url = "https://www.nseindia.com/api/equity-stockIndices?index=NIFTY%2050"
    for attempt in range(2):
        try:
            res = _get_nse_session(force_refresh=attempt > 0).get(url, timeout=8)
            res.raise_for_status()
            caps = {
                row["symbol"]: float(row.get("ffmc") or 0)
                for row in res.json().get("data", [])
                if row.get("symbol") and row.get("symbol") != "NIFTY 50"
            }
            total = sum(caps.values())
            if total > 0 and sum(1 for v in caps.values() if v > 0) >= 49:
                top = sorted(caps.items(), key=lambda kv: kv[1], reverse=True)[:8]
                return [(c, v / total * 100) for c, v in top], "live from NSE India (free-float market cap)"
        except Exception:
            pass
    return list(NIFTY_FALLBACK_WEIGHTS.items()), f"NSE factsheet of {NIFTY_WEIGHTS_AS_OF} (live NSE call unavailable)"


@st.cache_data(ttl=60, show_spinner=False)
def fetch_ema9_vwap(symbol_code):
    """9 EMA and session VWAP from Yahoo Finance 5-minute candles."""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{requests.utils.quote(symbol_code)}.NS"
    try:
        res = requests.get(url, params={"interval": "5m", "range": "5d"},
                           headers={"User-Agent": "Mozilla/5.0"}, timeout=6)
        res.raise_for_status()
        result = res.json()["chart"]["result"][0]
        quote = result["indicators"]["quote"][0]
        df = pd.DataFrame(
            {k: quote[k] for k in ("high", "low", "close", "volume")},
            index=pd.to_datetime(result["timestamp"], unit="s", utc=True).tz_convert(IST),
        ).dropna()
        ema9 = float(df["close"].ewm(span=9, adjust=False).mean().iloc[-1])
        day = df[df.index.date == df.index[-1].date()]
        volume = day["volume"].sum()
        typical = (day["high"] + day["low"] + day["close"]) / 3
        vwap = float((typical * day["volume"]).sum() / volume) if volume > 0 else None
        return {"ema9": ema9, "vwap": vwap}
    except Exception:
        return {"ema9": None, "vwap": None}


def indicator_dots_html(ltp, levels):
    dots = []
    for key, label in (("ema9", "9 EMA"), ("vwap", "VWAP")):
        level = levels.get(key)
        if level is None or ltp <= 0:
            color, tip = "#9CA3AF", f"{label}: not available"
        else:
            above = ltp >= level
            color = "#16A34A" if above else "#DC2626"
            tip = f"Price {'above' if above else 'below'} {label} (₹{level:,.2f})"
        dots.append(
            f'<span title="{tip}" style="display:inline-flex;align-items:center;gap:5px;font-size:12px;">'
            f'<span style="width:16px;height:16px;border-radius:50%;background:{color};'
            f'box-shadow:0 0 6px {color}80;display:inline-block;"></span>{label}</span>'
        )
    return f'<div style="display:flex;gap:12px;flex-wrap:wrap;margin:2px 0 10px;">{"".join(dots)}</div>'


NSE_INDEX_API_NAMES = {
    "BANKNIFTY": "NIFTY BANK", "FINNIFTY": "NIFTY FINANCIAL SERVICES", "MIDCPNIFTY": "NIFTY MIDCAP SELECT",
}


@st.cache_data(ttl=900, show_spinner=False)
def fetch_index_top_weights(symbol):
    """Top 8 stocks of BANKNIFTY / FINNIFTY / MIDCPNIFTY by free-float market cap share (approximate)."""
    index_name = NSE_INDEX_API_NAMES[symbol]
    url = f"https://www.nseindia.com/api/equity-stockIndices?index={requests.utils.quote(index_name)}"
    for attempt in range(2):
        try:
            res = _get_nse_session(force_refresh=attempt > 0).get(url, timeout=8)
            res.raise_for_status()
            caps = {
                str(row["symbol"]): float(row.get("ffmc") or 0)
                for row in res.json().get("data", [])
                if row.get("symbol") and not str(row["symbol"]).upper().startswith("NIFTY")
            }
            total = sum(caps.values())
            if total > 0 and sum(1 for v in caps.values() if v > 0) >= 8:
                top = sorted(caps.items(), key=lambda kv: kv[1], reverse=True)[:8]
                return [(c, v / total * 100) for c, v in top], "live from NSE India (free-float market cap share, approximate)"
        except Exception:
            pass
    return [(code, None) for _, code in INDEX_TOP_7_MAP.get(symbol, [])], "unavailable (live NSE call failed)"


def fetch_top7_heavyweights(symbol):
    """Top 8 heavyweight stocks (with index weight) for any tracked index."""
    symbol = symbol.upper()
    if symbol == "NIFTY":
        ranked, note = fetch_nifty_top7_weights()
    elif symbol in NSE_INDEX_API_NAMES:
        ranked, note = fetch_index_top_weights(symbol)
    else:
        ranked, note = [(code, None) for _, code in INDEX_TOP_7_MAP.get(symbol, [])], ""
    weights = dict(ranked)
    fallback_names = {code: name for name, code in INDEX_TOP_7_MAP.get(symbol, [])}
    stocks = [(STOCK_DISPLAY_NAMES.get(c, fallback_names.get(c, c)), c) for c, _ in ranked]

    def _load(stock):
        name, code = stock
        return {
            "name": name, "code": code, "weight": weights.get(code), "weight_note": note,
            "levels": fetch_ema9_vwap(code), **get_live_stock_quote(code),
        }

    with ThreadPoolExecutor(max_workers=8) as pool:
        return list(pool.map(_load, stocks))


DHAN_INDEX_IDS = {"NIFTY": 13, "BANKNIFTY": 25, "FINNIFTY": 27, "MIDCPNIFTY": 442}
DHAN_OI_LOCK = threading.Lock()
DHAN_OI_CACHE = {}  # symbol -> (timestamp, data)
OI_ERRORS = {}  # symbol -> why the last fetch returned nothing


def _dhan_post(path, payload, cfg):
    res = requests.post(
        f"https://api.dhan.co/v2/{path}", json=payload, timeout=12,
        headers={"client-id": cfg["client_id"], "access-token": cfg["access_token"]})
    if res.status_code != 200:
        raise RuntimeError(f"Dhan HTTP {res.status_code}: {res.text[:150]}")
    return res.json().get("data")


def _fetch_dhan_index_oi(symbol):
    """(expiry-wise OI totals, error) from DhanHQ, which also works from cloud servers."""
    cfg, scrip = get_dhan_secrets(), DHAN_INDEX_IDS.get(symbol.upper())
    if not cfg or not scrip:
        return {}, "Dhan client_id / access_token not set in secrets"
    with DHAN_OI_LOCK:
        hit = DHAN_OI_CACHE.get(symbol)
        if hit and time.time() - hit[0] < 120:
            return hit[1], None
        try:
            base = {"UnderlyingScrip": scrip, "UnderlyingSeg": "IDX_I"}
            dates = [_parse_date_flexible(d) for d in _dhan_post("optionchain/expirylist", base, cfg)]
            selected = _select_three_expiries([d for d in dates if d])
            totals, out = {}, {}
            near_totals = (0, 0)
            for exp in sorted({d for d in selected.values() if d}):
                time.sleep(3.1)  # Dhan allows one option-chain request every 3 seconds
                data = _dhan_post("optionchain", {**base, "Expiry": exp.isoformat()}, cfg)
                chain = data["oc"].values()
                if symbol.upper() == "NIFTY" and exp == selected["current_week"]:
                    near_totals = _near_spot_oi(
                        [(float(k), *(int((n.get(t) or {}).get("oi") or 0) for t in ("ce", "pe")))
                         for k, n in data["oc"].items()],
                        data.get("last_price"))
                totals[exp] = tuple(sum(int((n.get(k) or {}).get("oi") or 0) for n in chain) for k in ("ce", "pe"))
            for exp_type, exp in selected.items():
                ce, pe = totals.get(exp, (0, 0))
                if symbol.upper() == "NIFTY" and exp_type == "current_week":
                    ce, pe = near_totals
                if ce or pe:
                    out[exp_type] = {"expiry_date": exp.isoformat(), "total_ce_oi": ce, "total_pe_oi": pe,
                                     "diff_oi": pe - ce, "pcr": round(pe / ce, 4) if ce else 0.0}
            if not out:
                return {}, "Dhan returned an empty option chain"
            DHAN_OI_CACHE[symbol] = (time.time(), out)
            return out, None
        except Exception as e:
            return {}, str(e)


def _has_oi(data):
    return any(v.get("total_ce_oi", 0) > 0 or v.get("total_pe_oi", 0) > 0 for v in (data or {}).values())


def fetch_multi_expiry_oi(symbol):
    """NSE, then Groww, then DhanHQ. Rows with zero OI are never returned or saved."""
    try:
        data = _fetch_multi_expiry_public(symbol)
    except Exception:
        data = {}
    if _has_oi(data):
        OI_ERRORS.pop(symbol, None)
        return data
    data, err = _fetch_dhan_index_oi(symbol)
    if err:
        OI_ERRORS[symbol] = f"NSE and Groww gave no OI. {err}"
    else:
        OI_ERRORS.pop(symbol, None)
    return data


def test_oi_sources(symbol):
    """One line per data source, saying whether it works right now."""
    lines = []
    try:
        res = _get_nse_session(force_refresh=True).get(
            f"https://www.nseindia.com/api/option-chain-contract-info?symbol={symbol}", timeout=10)
        ok = res.status_code == 200 and _has_oi(_fetch_nse_all_expiries_oi(symbol))
        lines.append(f"NSE: {'OK' if ok else f'no OI (HTTP {res.status_code})'}")
    except Exception as e:
        lines.append(f"NSE: failed ({e})")
    data, err = _fetch_groww_oc_with_err(symbol)
    lines.append(f"Groww: {'reachable' if data else f'failed ({err})'}")
    DHAN_OI_CACHE.pop(symbol, None)
    _, err = _fetch_dhan_index_oi(symbol)
    lines.append(f"DhanHQ: {'OK' if not err else err}")
    contract = fetch_mcx_contract_metadata().get("CRUDEOIL") or {}
    expiry = contract.get("option_expiry", "")
    res, err = _fetch_mcxindia_option_chain("CRUDEOIL", expiry)
    lines.append(f"MCX website (CRUDEOIL {expiry}): {'OK' if res else err}")
    with COLLECTOR_STATE_LOCK:
        lines.append(f"Last collector run: {COLLECTOR_STATE.get('last_fetch_status')}")
        lines.append(f"MCX: {COLLECTOR_STATE.get('last_mcx_status')}")
    return lines


def _fetch_nse_all_indices():
    """Fetch NSE allIndices dictionary keyed by uppercase index name."""
    try:
        sess = _get_nse_session()
        url = "https://www.nseindia.com/api/allIndices"
        res = sess.get(url, timeout=8)
        if res.status_code in (401, 403):
            sess = _get_nse_session(force_refresh=True)
            res = sess.get(url, timeout=8)
        if res.status_code == 200:
            items = res.json().get("data", [])
            return {str(it.get("index", "")).upper(): it for it in items if it.get("index")}
    except Exception:
        pass
    return {}


def _fetch_yf_quote(ticker):
    headers = {"User-Agent": "Mozilla/5.0"}
    try:
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval=5m&range=1d"
        res = requests.get(url, headers=headers, timeout=5)
        if res.status_code == 200:
            meta = res.json().get("chart", {}).get("result", [{}])[0].get("meta", {})
            ltp = float(meta.get("regularMarketPrice") or 0.0)
            prev = float(meta.get("chartPreviousClose") or meta.get("previousClose") or 0.0)
            if ltp > 0 and prev > 0:
                chg = ltp - prev
                return {"ltp": ltp, "chg": chg, "chg_pct": (chg / prev) * 100.0}
    except Exception:
        pass
    return {"ltp": 0.0, "chg": 0.0, "chg_pct": 0.0}


def fetch_sectoral_positions():
    """
    Return current % position for:
    Nifty Bank, FinNifty, Nifty IT, Nifty Consumer Durables, Nifty Energy, Nifty Oil & Gas, Nifty Auto.
    """
    nse_map = _fetch_nse_all_indices()
    rows = []

    def _resolve_sector(spec):
        for nse_name in spec["nse_names"]:
            hit = nse_map.get(nse_name.upper())
            if hit:
                ltp = float(hit.get("last") or 0.0)
                chg = float(hit.get("variation") or 0.0)
                pct = float(hit.get("percentChange") or 0.0)
                return {"Sector": spec["label"], "Last Price": ltp, "Change": chg, "Change (%)": pct}

        for gc in spec["groww_codes"]:
            q = get_live_stock_quote(gc)
            if q["ltp"] > 0:
                return {"Sector": spec["label"], "Last Price": q["ltp"], "Change": q["chg"], "Change (%)": q["chg_pct"]}

        for yt in spec["yf_tickers"]:
            q = _fetch_yf_quote(yt)
            if q["ltp"] > 0:
                return {"Sector": spec["label"], "Last Price": q["ltp"], "Change": q["chg"], "Change (%)": q["chg_pct"]}

        return {"Sector": spec["label"], "Last Price": 0.0, "Change": 0.0, "Change (%)": 0.0}

    with ThreadPoolExecutor(max_workers=len(SECTOR_SPECS)) as pool:
        ordered_futs = [pool.submit(_resolve_sector, spec) for spec in SECTOR_SPECS]
        for fut in ordered_futs:
            rows.append(fut.result())
    return pd.DataFrame(rows)


def fetch_advance_decline(index_label, nse_map=None, quote_cache=None):
    """
    Fetch Advances, Declines, Unchanged and A/D Ratio for:
    NIFTY 50, BANKNIFTY, MIDCPNIFTY, FINNIFTY.
    """
    spec = ADV_DEC_INDEX_MAP.get(index_label, ADV_DEC_INDEX_MAP["NIFTY 50"])
    if nse_map is None:
        nse_map = _fetch_nse_all_indices()
    for nse_name in spec["nse_names"]:
        hit = nse_map.get(nse_name.upper())
        if hit and ("advances" in hit or "declines" in hit):
            adv = int(float(hit.get("advances") or 0))
            dec = int(float(hit.get("declines") or 0))
            unch = int(float(hit.get("unchanged") or 0))
            if adv + dec + unch > 0:
                ratio = round(adv / dec, 2) if dec > 0 else float(adv)
                return {"index": index_label, "advances": adv, "declines": dec, "unchanged": unch, "ratio": ratio, "source": "NSE"}

    constituents = spec["constituents"]
    adv = dec = unch = 0
    if quote_cache is not None:
        quotes = [quote_cache.get(code, {"ltp": 0.0, "chg": 0.0}) for code in constituents]
    else:
        quotes = []
        with ThreadPoolExecutor(max_workers=12) as pool:
            futs = [pool.submit(get_live_stock_quote, code) for code in constituents]
            for fut in as_completed(futs):
                quotes.append(fut.result())

    for q in quotes:
        if q["ltp"] <= 0:
            continue
        if q["chg"] > 0:
            adv += 1
        elif q["chg"] < 0:
            dec += 1
        else:
            unch += 1
    ratio = round(adv / dec, 2) if dec > 0 else float(adv)
    return {"index": index_label, "advances": adv, "declines": dec, "unchanged": unch, "ratio": ratio, "source": "Constituents"}


@st.cache_data(ttl=30, show_spinner=False)
def fetch_all_advance_declines():
    """Fetch one-line Advance/Decline metrics for all 4 indices concurrently."""
    order = ["NIFTY 50", "BANKNIFTY", "MIDCPNIFTY", "FINNIFTY"]
    nse_map = _fetch_nse_all_indices()

    missing_codes = set()
    for idx_label in order:
        spec = ADV_DEC_INDEX_MAP[idx_label]
        found_nse = False
        for nse_name in spec["nse_names"]:
            hit = nse_map.get(nse_name.upper())
            if hit and ("advances" in hit or "declines" in hit):
                adv = int(float(hit.get("advances") or 0))
                dec = int(float(hit.get("declines") or 0))
                unch = int(float(hit.get("unchanged") or 0))
                if adv + dec + unch > 0:
                    found_nse = True
                    break
        if not found_nse:
            missing_codes.update(spec["constituents"])

    quote_cache = {}
    if missing_codes:
        with ThreadPoolExecutor(max_workers=16) as pool:
            futs = {pool.submit(get_live_stock_quote, code): code for code in sorted(missing_codes)}
            for fut in as_completed(futs):
                code = futs[fut]
                quote_cache[code] = fut.result()

    return [fetch_advance_decline(idx_label, nse_map=nse_map, quote_cache=quote_cache) for idx_label in order]


# ---------------------------------------------------------------------------
# MCX Commodities Persistence & Option Chain Fetchers
# ---------------------------------------------------------------------------
def insert_mcx_to_sqlite(commodity, record):
    """Upsert an hourly MCX commodity option chain snapshot into SQLite."""
    date_str = record.get("date") or datetime.now(IST).strftime("%Y-%m-%d")
    time_str = record.get("time", "")
    comm_up = commodity.upper()
    expiry_date = record.get("expiry_date", "")
    fut_symbol = record.get("fut_symbol", "")
    spot_price = float(record.get("spot_price", 0.0) or 0.0)
    ce_oi = int(record.get("total_ce_oi", 0) or 0)
    pe_oi = int(record.get("total_pe_oi", 0) or 0)
    diff_oi = pe_oi - ce_oi
    pcr = float(record.get("pcr", 0.0) or 0.0)
    source = str(record.get("source", ""))

    try:
        with DB_LOCK:
            conn = sqlite3.connect(DB_FILE, timeout=15)
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT id FROM mcx_options_data
                WHERE date = ? AND time = ? AND commodity = ?
                LIMIT 1
                """,
                (date_str, time_str, comm_up),
            )
            existing = cursor.fetchone()
            if existing:
                cursor.execute(
                    """
                    UPDATE mcx_options_data
                    SET expiry_date = ?, fut_symbol = ?, spot_price = ?,
                        total_ce_oi = ?, total_pe_oi = ?, pcr = ?, diff_ce_pe = ?, source = ?
                    WHERE id = ?
                    """,
                    (expiry_date, fut_symbol, spot_price, ce_oi, pe_oi, pcr, diff_oi, source, existing[0]),
                )
            else:
                cursor.execute(
                    """
                    INSERT INTO mcx_options_data (
                        date, time, commodity, expiry_date, fut_symbol, spot_price,
                        total_ce_oi, total_pe_oi, pcr, diff_ce_pe, source
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        date_str, time_str, comm_up, expiry_date, fut_symbol, spot_price,
                        ce_oi, pe_oi, pcr, diff_oi, source,
                    ),
                )
            conn.commit()
            conn.close()
        return True, "Success"
    except Exception as e:
        return False, str(e)


def fetch_mcx_from_sqlite(date_str, commodity=None):
    if not os.path.exists(DB_FILE):
        return []
    try:
        with DB_LOCK:
            conn = sqlite3.connect(DB_FILE, timeout=15)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            if commodity and commodity != "ALL":
                cursor.execute(
                    """
                    SELECT date, time, commodity, expiry_date, fut_symbol, spot_price,
                           total_ce_oi, total_pe_oi, pcr, diff_ce_pe, source
                    FROM mcx_options_data
                    WHERE date = ? AND commodity = ?
                    ORDER BY time ASC
                    """,
                    (date_str, commodity.upper()),
                )
            else:
                cursor.execute(
                    """
                    SELECT date, time, commodity, expiry_date, fut_symbol, spot_price,
                           total_ce_oi, total_pe_oi, pcr, diff_ce_pe, source
                    FROM mcx_options_data
                    WHERE date = ?
                    ORDER BY commodity ASC, time ASC
                    """,
                    (date_str,),
                )
            rows = cursor.fetchall()
            conn.close()
        return [dict(r) for r in rows]
    except Exception:
        return []


def fetch_mcx_contract_metadata(force_refresh=False):
    """
    Download and parse Dhan's public scrip master CSV (no credentials needed)
    to resolve active MCX option expiry dates and underlying futures security IDs
    for GOLD, GOLDM, SILVER, SILVERM, CRUDEOIL, CRUDEOILM, NATURALGAS, NATGASMINI.
    Cached for 6 hours in memory.
    """
    now_ts = time.time()
    with MCX_CACHE_LOCK:
        if not force_refresh and MCX_CONTRACT_CACHE["data"] and (now_ts - MCX_CONTRACT_CACHE["ts"] < 21600):
            return dict(MCX_CONTRACT_CACHE["data"])

    targets = {c["symbol"] for c in MCX_COMMODITIES}
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    futs_by_sym = {t: [] for t in targets}
    opt_exps_by_sym = {t: set() for t in targets}

    try:
        res = requests.get("https://images.dhan.co/api-data/api-scrip-master.csv", timeout=20)
        if res.status_code == 200 and res.text:
            reader = csv.DictReader(io.StringIO(res.text))
            for row in reader:
                if row.get("SEM_EXM_EXCH_ID") != "MCX":
                    continue
                tsym = str(row.get("SEM_TRADING_SYMBOL", ""))
                prefix = tsym.split("-")[0].upper() if "-" in tsym else ""
                if prefix not in targets:
                    continue
                exp_raw = str(row.get("SEM_EXPIRY_DATE", "")).strip()
                exp_iso = exp_raw[:10] if len(exp_raw) >= 10 else ""
                if not exp_iso or exp_iso < today_str:
                    continue
                inst = str(row.get("SEM_INSTRUMENT_NAME", "")).strip().upper()
                if inst == "FUTCOM":
                    futs_by_sym[prefix].append((exp_iso, str(row.get("SEM_SMST_SECURITY_ID", "")).strip(), tsym))
                elif inst == "OPTFUT":
                    opt_exps_by_sym[prefix].add(exp_iso)
    except Exception:
        with MCX_CACHE_LOCK:
            if MCX_CONTRACT_CACHE["data"]:
                return dict(MCX_CONTRACT_CACHE["data"])
        return {}

    meta = {}
    for c in MCX_COMMODITIES:
        sym = c["symbol"]
        futs = sorted(futs_by_sym[sym], key=lambda x: x[0])
        opt_exps = sorted(opt_exps_by_sym[sym])
        nearest_fut = futs[0] if futs else (None, None, "")
        if opt_exps:
            nearest_fut = next((f for f in futs if f[0] >= opt_exps[0]), nearest_fut)
        meta[sym] = {
            "symbol": sym,
            "label": c["label"],
            "yf_ticker": c["yf_ticker"],
            "option_expiry": opt_exps[0] if opt_exps else (nearest_fut[0] or ""),
            "option_expiries": opt_exps,
            "fut_expiry": nearest_fut[0] or "",
            "fut_security_id": nearest_fut[1] or "",
            "fut_symbol": nearest_fut[2] or "",
        }

    with MCX_CACHE_LOCK:
        MCX_CONTRACT_CACHE["ts"] = now_ts
        MCX_CONTRACT_CACHE["data"] = dict(meta)
    return meta


def _fetch_dhan_mcx_option_chain(fut_sec_id, expiry_iso, dhan_cfg):
    """Query DhanHQ v2 Option Chain API for an MCX commodity futures underlying."""
    if not dhan_cfg or not fut_sec_id or not expiry_iso:
        return None, "Dhan credentials or contract ID missing"
    url = "https://api.dhan.co/v2/optionchain"
    headers = {
        "Content-Type": "application/json",
        "client-id": dhan_cfg["client_id"],
        "access-token": dhan_cfg["access_token"],
    }
    payload = {
        "UnderlyingScrip": int(fut_sec_id),
        "UnderlyingSeg": "MCX_COMM",
        "Expiry": expiry_iso,
    }
    try:
        res = requests.post(url, headers=headers, json=payload, timeout=12)
        if res.status_code != 200:
            err_detail = ""
            try:
                err_json = res.json() or {}
                err_detail = err_json.get("errorMessage") or err_json.get("message") or ""
            except Exception:
                err_detail = (res.text or "").strip()[:120]
            suffix = f": {err_detail}" if err_detail else ""
            return None, f"Dhan HTTP {res.status_code}{suffix}"
        body = res.json() or {}
        data = body.get("data") or body
        oc_map = data.get("oc") or {}
        if not isinstance(oc_map, dict) or not oc_map:
            return None, "Empty Dhan option chain"
        total_ce = 0
        total_pe = 0
        for strike_node in oc_map.values():
            if not isinstance(strike_node, dict):
                continue
            ce = strike_node.get("ce") or {}
            pe = strike_node.get("pe") or {}
            total_ce += int(ce.get("oi") or ce.get("open_interest") or 0)
            total_pe += int(pe.get("oi") or pe.get("open_interest") or 0)
        spot_price = float(data.get("last_price") or 0.0)
        pcr = round(total_pe / total_ce, 4) if total_ce > 0 else 0.0
        return {
            "spot_price": spot_price,
            "total_ce_oi": total_ce,
            "total_pe_oi": total_pe,
            "diff_ce_pe": total_pe - total_ce,
            "pcr": pcr,
            "source": "DhanHQ",
        }, None
    except Exception as e:
        return None, str(e)


MCX_SNAPSHOT_DIR = "mcx_snapshots"


@st.cache_resource
def _start_virtual_display():
    """Linux servers have no screen: start a virtual one so Chromium can run as a normal window."""
    if sys.platform.startswith("linux") and not os.environ.get("DISPLAY") and shutil.which("Xvfb"):
        subprocess.Popen(["Xvfb", ":99"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        os.environ["DISPLAY"] = ":99"
        time.sleep(1)
    return True


def _download_mcxindia_chains(expiries):
    """
    Fetch the full option chain for each {symbol: expiry_iso} through one real browser window,
    because mcxindia.com rejects plain HTTP clients. Returns ({symbol: rows}, {symbol: error}).
    """
    chains, errors = {}, {}
    try:
        from playwright.sync_api import sync_playwright
        if sys.platform == "win32" and hasattr(asyncio, "WindowsProactorEventLoopPolicy"):
            # Playwright starts a subprocess, which needs the Proactor loop on Windows
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        with sync_playwright() as p:
            # Visible browser moved off-screen: headless ones may be blocked
            _start_virtual_display()
            options = {"headless": False, "args": ["--window-position=-32000,-32000"]}
            if sys.platform.startswith("linux"):
                if shutil.which("chromium"):  # installed through packages.txt
                    options["executable_path"] = shutil.which("chromium")
                options["headless"] = not os.environ.get("DISPLAY")
            browser = p.chromium.launch(**options)
            try:
                page = browser.new_page()
                page.goto("https://www.mcxindia.com/market-data/option-chain",
                          wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(5000)  # let the site's cookies get set
                for symbol, expiry_iso in expiries.items():
                    try:
                        expiry = datetime.strptime(expiry_iso, "%Y-%m-%d").strftime("%d%b%Y").lower()
                        res = page.evaluate(
                            """async ([symbol, expiry]) => {
                                const q = new URLSearchParams({
                                    InstrumentType: "optfut", Symbol: symbol, Expiry: expiry});
                                const r = await fetch("/GetOptionChain?" + q, {
                                    headers: {"X-Requested-With": "XMLHttpRequest"},
                                    signal: AbortSignal.timeout(20000)});
                                return {status: r.status, text: await r.text()};
                            }""",
                            [symbol, expiry],
                        )
                        if res["status"] != 200:
                            errors[symbol] = f"MCX website HTTP {res['status']}"
                        else:
                            chains[symbol] = json.loads(res["text"]).get("Data") or []
                    except Exception as e:
                        errors[symbol] = f"MCX website: {e}"
                    page.wait_for_timeout(1500)  # gentle gap between requests
            finally:
                browser.close()
    except Exception as e:
        for symbol in expiries:
            if symbol not in chains:
                errors.setdefault(symbol, f"MCX browser: {e}")
    return chains, errors


def _save_mcx_chain_csv(symbol, expiry_iso, rows):
    """Keep every strike of this hour's chain (the database stores only the totals)."""
    try:
        os.makedirs(MCX_SNAPSHOT_DIR, exist_ok=True)
        stamp = datetime.now(IST).strftime("%Y%m%d_%H00")
        path = os.path.join(MCX_SNAPSHOT_DIR, f"{symbol}_{expiry_iso}_{stamp}.csv")
        pd.DataFrame(rows).to_csv(path, index=False)
    except OSError:
        pass  # a locked or full disk must not stop the database snapshot


def _summarise_mcxindia_chain(rows):
    if not rows:
        return None, "MCX website returned no rows"
    total_ce = int(sum(float(r.get("CE_OpenInterest") or 0) for r in rows))
    total_pe = int(sum(float(r.get("PE_OpenInterest") or 0) for r in rows))
    if not (total_ce or total_pe):
        return None, "MCX website returned no OI"
    return {
        "spot_price": float(rows[0].get("UnderlyingValue") or 0),
        "total_ce_oi": total_ce,
        "total_pe_oi": total_pe,
        "diff_ce_pe": total_pe - total_ce,
        "pcr": round(total_pe / total_ce, 4) if total_ce else 0.0,
        "source": "MCX India",
    }, None


def _fetch_mcxindia_option_chain(symbol, expiry_iso):
    """Single-commodity fetch (used by the source test)."""
    if not expiry_iso:
        return None, "Missing expiry"
    chains, errors = _download_mcxindia_chains({symbol: expiry_iso})
    if symbol not in chains:
        return None, errors.get(symbol, "MCX website: no response")
    return _summarise_mcxindia_chain(chains[symbol])


def _fetch_mcxlib_option_chain(symbol, expiry_iso):
    """Best-effort optional fallback using mcxlib if installed and MCX allows the request."""
    try:
        import mcxlib  # type: ignore
    except ImportError:
        return None, "mcxlib not installed"
    if not expiry_iso:
        return None, "Missing expiry"
    try:
        exp_dt = datetime.strptime(expiry_iso, "%Y-%m-%d")
        exp_mcx = exp_dt.strftime("%d%b%Y").upper()
        df_oc = mcxlib.get_option_chain(commodity=symbol, expiry=exp_mcx)
        if df_oc is None or df_oc.empty:
            return None, "Empty mcxlib response"
        ce_col = "CE_OpenInterest" if "CE_OpenInterest" in df_oc.columns else None
        pe_col = "PE_OpenInterest" if "PE_OpenInterest" in df_oc.columns else None
        if not ce_col or not pe_col:
            return None, "Unexpected mcxlib columns"
        total_ce = int(pd.to_numeric(df_oc[ce_col], errors="coerce").fillna(0).sum())
        total_pe = int(pd.to_numeric(df_oc[pe_col], errors="coerce").fillna(0).sum())
        spot_price = 0.0
        if "UnderlyingValue" in df_oc.columns:
            vals = pd.to_numeric(df_oc["UnderlyingValue"], errors="coerce").dropna()
            if not vals.empty:
                spot_price = float(vals.iloc[0])
        pcr = round(total_pe / total_ce, 4) if total_ce > 0 else 0.0
        return {
            "spot_price": spot_price,
            "total_ce_oi": total_ce,
            "total_pe_oi": total_pe,
            "diff_ce_pe": total_pe - total_ce,
            "pcr": pcr,
            "source": "mcxlib",
        }, None
    except Exception as e:
        return None, str(e)


def collect_mcx_commodities_once(target_symbols=None):
    """
    Fetch hourly Option Chain OI for the 8 MCX commodities and save to SQLite.
    Returns (saved_count, status_summary).
    """
    now_ist = datetime.now(IST)
    date_str = now_ist.strftime("%Y-%m-%d")
    hour_str = now_ist.strftime("%H:00:00")
    meta_map = fetch_mcx_contract_metadata()
    dhan_cfg = get_dhan_secrets()

    specs = [c for c in MCX_COMMODITIES if (not target_symbols or c["symbol"] in target_symbols)]
    saved = 0
    errors = []

    expiries = {c["symbol"]: meta_map.get(c["symbol"], {}).get("option_expiry", "") for c in specs}
    chains, web_errors = _download_mcxindia_chains({k: v for k, v in expiries.items() if v})

    for idx, spec in enumerate(specs):
        sym = spec["symbol"]
        meta = meta_map.get(sym, {})
        expiry_iso = meta.get("option_expiry", "")
        fut_sec_id = meta.get("fut_security_id", "")
        fut_symbol = meta.get("fut_symbol", "")

        oc_res = None
        err = None
        if sym in chains:
            _save_mcx_chain_csv(sym, expiry_iso, chains[sym])
            oc_res, err = _summarise_mcxindia_chain(chains[sym])
        else:
            err = web_errors.get(sym, "Missing expiry")
        if not oc_res and dhan_cfg:
            time.sleep(3.1)  # Dhan optionchain rate limit: max 1 req / 3s
            oc_res, dhan_err = _fetch_dhan_mcx_option_chain(fut_sec_id, expiry_iso, dhan_cfg)
            err = None if oc_res else f"{err}; {dhan_err}"
        elif not oc_res:
            oc_res, lib_err = _fetch_mcxlib_option_chain(sym, expiry_iso)
            err = None if oc_res else f"{err}; {lib_err}"

        if oc_res:
            spot_val = oc_res["spot_price"]
            if spot_val <= 0:
                spot_val = _fetch_yf_quote(spec["yf_ticker"]).get("ltp", 0.0)
            rec = {
                "date": date_str,
                "time": hour_str,
                "commodity": sym,
                "expiry_date": expiry_iso,
                "fut_symbol": fut_symbol,
                "spot_price": spot_val,
                "total_ce_oi": oc_res["total_ce_oi"],
                "total_pe_oi": oc_res["total_pe_oi"],
                "pcr": oc_res["pcr"],
                "source": oc_res["source"],
            }
            ok, _ = insert_mcx_to_sqlite(sym, rec)
            if ok:
                saved += 1
        elif err:
            errors.append(f"{sym}: {err}")

    if saved > 0:
        msg = f"Saved {saved}/8 MCX hourly snapshots ({hour_str} IST)"
    elif not dhan_cfg:
        msg = f"No MCX OI ({'; '.join(errors[:1])}). Add Dhan credentials as a backup."
    else:
        msg = f"MCX fetch returned 0 snapshots ({'; '.join(errors[:2]) or 'no contract details downloaded from Dhan'}). {dhan_token_status()}"
    return saved, msg


def _save_opening_range_sqlite(date_str, range_high, range_low):
    with DB_LOCK:
        conn = sqlite3.connect(DB_FILE, timeout=15)
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO nifty_opening_range (date, range_high, range_low, computed_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(date) DO UPDATE SET
                range_high = excluded.range_high,
                range_low = excluded.range_low,
                computed_at = excluded.computed_at
            """,
            (date_str, float(range_high), float(range_low), datetime.now(IST).strftime("%H:%M:%S")),
        )
        conn.commit()
        conn.close()


def _load_opening_range_sqlite(date_str):
    with DB_LOCK:
        conn = sqlite3.connect(DB_FILE, timeout=15)
        cursor = conn.cursor()
        cursor.execute("SELECT range_high, range_low FROM nifty_opening_range WHERE date = ?", (date_str,))
        row = cursor.fetchone()
        conn.close()
    if row:
        return float(row[0]), float(row[1])
    return None, None


def _fetch_nifty_915_945_candles():
    """Fetch today's 9:15 AM - 9:45 AM IST High/Low for Nifty 50 using Yahoo Finance or Groww intraday."""
    today_ist = datetime.now(IST).date()
    headers = {"User-Agent": "Mozilla/5.0"}

    # Source 1: Yahoo Finance 5m/1m intraday for ^NSEI
    for interval in ("1m", "5m"):
        try:
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/%5ENSEI?interval={interval}&range=1d"
            res = requests.get(url, headers=headers, timeout=6)
            if res.status_code == 200:
                result = res.json().get("chart", {}).get("result", [])
                if result:
                    timestamps = result[0].get("timestamp", [])
                    quote = result[0].get("indicators", {}).get("quote", [{}])[0]
                    highs = quote.get("high", [])
                    lows = quote.get("low", [])
                    w_highs, w_lows = [], []
                    for ts, h, l in zip(timestamps, highs, lows):
                        if h is None or l is None:
                            continue
                        dt = datetime.fromtimestamp(ts, tz=IST)
                        if dt.date() == today_ist and dtime(9, 15) <= dt.time() < dtime(9, 45):
                            w_highs.append(float(h))
                            w_lows.append(float(l))
                    if w_highs and w_lows:
                        return max(w_highs), min(w_lows)
        except Exception:
            pass

    # Source 2: Groww daily intraday chart for NIFTY
    try:
        g_url = "https://groww.in/v1/api/charting_service/v2/chart/exchange/NSE/segment/CASH/NIFTY/daily?intervalInMinutes=5"
        res = requests.get(g_url, headers=headers, timeout=6)
        if res.status_code == 200:
            candles = res.json().get("candles", [])
            w_highs, w_lows = [], []
            for c in candles:
                if len(c) < 4:
                    continue
                ts = c[0] / 1000.0 if c[0] > 10_000_000_000 else float(c[0])
                dt = datetime.fromtimestamp(ts, tz=IST)
                if dt.date() == today_ist and dtime(9, 15) <= dt.time() < dtime(9, 45):
                    w_highs.append(float(c[2]))
                    w_lows.append(float(c[3]))
            if w_highs and w_lows:
                return max(w_highs), min(w_lows)
    except Exception:
        pass
    return None, None


def get_nifty_915_945_range_status(current_spot=None):
    """
    Determine whether Nifty 50 spot is ABOVE, BELOW, or IN-BETWEEN
    today's 9:15 AM - 9:45 AM IST spot price range.
    """
    now_ist = datetime.now(IST)
    today_str = now_ist.strftime("%Y-%m-%d")
    if not current_spot or current_spot <= 0:
        current_spot = get_live_stock_quote("NIFTY").get("ltp", 0.0)

    r_high, r_low = _load_opening_range_sqlite(today_str)
    if (r_high is None or r_low is None) or now_ist.time() < dtime(9, 46):
        fetched_high, fetched_low = _fetch_nifty_915_945_candles()
        if fetched_high is not None and fetched_low is not None:
            r_high, r_low = fetched_high, fetched_low
            if now_ist.time() >= dtime(9, 45):
                _save_opening_range_sqlite(today_str, r_high, r_low)

    if r_high is None or r_low is None or current_spot <= 0:
        return {
            "status": "UNAVAILABLE",
            "spot": current_spot or 0.0,
            "range_high": r_high,
            "range_low": r_low,
            "detail": "9:15 AM - 9:45 AM Nifty 50 intraday range not available yet.",
        }

    if now_ist.time() < dtime(9, 45) and now_ist.weekday() < 5 and today_str not in NSE_HOLIDAYS:
        status = "FORMING"
    elif current_spot > r_high:
        status = "ABOVE"
    elif current_spot < r_low:
        status = "BELOW"
    else:
        status = "IN-BETWEEN"

    return {
        "status": status,
        "spot": float(current_spot),
        "range_high": float(r_high),
        "range_low": float(r_low),
        "detail": "",
    }


# ---------------------------------------------------------------------------
# Data Processing & Formatting for Trending OI Tables
# ---------------------------------------------------------------------------
def resample_by_interval(df, timeframe_str):
    if df is None or df.empty or not timeframe_str or timeframe_str == "Manual":
        return df if df is not None else pd.DataFrame()

    tf_map = {
        "3 min": 3, "5 min": 5, "10 min": 10,
        "15 min": 15, "30 min": 30, "60 min": 60,
    }
    minutes = tf_map.get(timeframe_str)
    if not minutes:
        return df

    df_work = df.copy()
    time_col = "Time" if "Time" in df_work.columns else ("time" if "time" in df_work.columns else None)
    if not time_col:
        return df_work

    date_col = "Date" if "Date" in df_work.columns else ("date" if "date" in df_work.columns else None)
    if date_col:
        combined = df_work[date_col].astype(str).str.strip() + " " + df_work[time_col].astype(str).str.strip()
        dt_series = pd.to_datetime(combined, format="%Y-%m-%d %H:%M:%S", errors="coerce")
        if dt_series.isna().all():
            dt_series = pd.to_datetime(combined, errors="coerce")
    else:
        dt_series = pd.to_datetime(df_work[time_col], format="%H:%M:%S", errors="coerce")
        if dt_series.isna().all():
            dt_series = pd.to_datetime(df_work[time_col], errors="coerce")

    if dt_series.isna().all():
        return df_work

    df_work["_interval_bin"] = dt_series.dt.floor(f"{minutes}min")
    resampled = df_work.groupby("_interval_bin", as_index=False).last()
    return resampled.drop(columns=["_interval_bin"], errors="ignore")


def format_diff_symbol(diff_val):
    diff_int = int(diff_val)
    if diff_int > 0:
        return f"▲ +{diff_int:,}"
    if diff_int < 0:
        return f"▼ {diff_int:,}"
    return "● 0"


def _combine_date_time_series(df_in):
    """Combine date + time columns into 'YYYY-MM-DD HH:MM:SS' strings."""
    time_raw = (
        df_in["Time"].astype(str)
        if "Time" in df_in.columns
        else df_in.get("time", pd.Series([""] * len(df_in))).astype(str)
    )
    if "Date" in df_in.columns or "date" in df_in.columns:
        date_raw = (df_in["Date"] if "Date" in df_in.columns else df_in["date"]).astype(str).str.strip()
        combined = []
        for d_val, t_val in zip(date_raw, time_raw):
            t_clean = t_val.strip()
            if d_val and d_val not in ("None", "nan") and not t_clean.startswith(d_val):
                combined.append(f"{d_val} {t_clean}".strip())
            else:
                combined.append(t_clean)
        return pd.Series(combined, index=df_in.index)
    return time_raw


def build_trending_oi_df(records, timeframe_str):
    """
    Build clean dataframe with exact columns:
    Time (with Date), Total CE OI, Total PE OI, Diff in OI, Expiry Date
    """
    cols = ["Time", "Total CE OI", "Total PE OI", "Diff in OI", "Expiry Date"]
    if not records:
        return pd.DataFrame(columns=cols)

    df_raw = pd.DataFrame(records)
    df_res = resample_by_interval(df_raw, timeframe_str)
    if df_res.empty:
        return pd.DataFrame(columns=cols)

    time_series = _combine_date_time_series(df_res)
    ce_series = pd.to_numeric(
        df_res["Total CE OI"] if "Total CE OI" in df_res.columns else df_res.get("total_ce_oi", 0),
        errors="coerce",
    ).fillna(0).astype(int)
    pe_series = pd.to_numeric(
        df_res["Total PE OI"] if "Total PE OI" in df_res.columns else df_res.get("total_pe_oi", 0),
        errors="coerce",
    ).fillna(0).astype(int)
    exp_series = df_res["Expiry Date"] if "Expiry Date" in df_res.columns else df_res.get("expiry_date", "")

    diff_numeric = pe_series - ce_series
    out = pd.DataFrame(
        {
            "Time": time_series,
            "Total CE OI": ce_series,
            "Total PE OI": pe_series,
            "Diff in OI": [format_diff_symbol(v) for v in diff_numeric],
            "Expiry Date": exp_series,
        }
    )
    # Latest entry on top
    return out.sort_values("Time", ascending=False, kind="stable").reset_index(drop=True)


NIFTY_LOT_SIZE = 65
STRENGTH_DOT_LEVELS = (20, 60)  # under 20% one dot, 20% to under 60% two, 60% and above three


def oi_strength(ce, pe):
    """Diff in OI (PE - CE) as a % of the larger side: positive bullish, negative bearish."""
    larger = max(ce, pe)
    return (pe - ce) / larger * 100 if larger else 0.0


def strength_html(ce, pe):
    value = oi_strength(ce, pe)
    colour = "#16A34A" if value > 0 else ("#DC2626" if value < 0 else "#6B7280")
    dots = 1 + sum(abs(value) >= level for level in STRENGTH_DOT_LEVELS) if value else 0
    return (f'<span style="display:inline-flex;align-items:center;border:1px solid {colour};border-radius:20px;'
            f'overflow:hidden;min-width:112px;"><span style="background:{colour};color:#FFFFFF;padding:3px 10px;'
            f'min-width:44px;">{value:+.0f}%</span><span style="color:{colour};background:#FFFFFF;padding:0 8px;'
            f'letter-spacing:2px;">{"●" * dots}</span></span>')


def range_breaks(times, candles):
    """
    For each reading time, the breaks in the 5-min candles since the reading before it:
    ORB1 (09:15-09:45) and ORB2 (09:15-10:15) on their first break, day high / low on every new one.
    """
    events = []  # (candle close time, label, price)
    if candles is not None and not candles.empty:
        clock = candles.index.time
        for name, end in (("ORB1", dtime(9, 45)), ("ORB2", dtime(10, 15))):
            opening, later = candles[clock < end], candles[clock >= end]
            if opening.empty:
                continue
            for side, column, hits in (("high", "high", later["high"] > opening["high"].max()),
                                       ("low", "low", later["low"] < opening["low"].min())):
                if hits.any():
                    first = later[hits].iloc[0]
                    events.append((first.name + timedelta(minutes=5), f"{name} {side}", float(first[column])))
        high, low = candles["high"].cummax().shift(), candles["low"].cummin().shift()
        for start, row, top, bottom in zip(candles.index, candles.itertuples(), high, low):
            if start.time() < dtime(9, 30):
                continue
            if row.high > top:
                events.append((start + timedelta(minutes=5), "D.H.B.", float(row.high)))
            if row.low < bottom:
                events.append((start + timedelta(minutes=5), "D.L.B.", float(row.low)))

    out = [[] for _ in times]
    previous = None
    for i in sorted(range(len(times)), key=lambda i: times[i]):
        found = {}
        for at, label, price in sorted(events, key=lambda e: e[0]):
            at = at.replace(tzinfo=None)
            if at <= times[i] and (previous is None or at > previous):
                best = max if label in ("D.H.B.", "ORB1 high", "ORB2 high") else min
                found[label] = best(price, found.get(label, price))
        out[i] = list(found.items())
        previous = times[i]
    return out


def breaks_html(found):
    if not found:
        return "-"
    return "".join(
        f'<span style="display:inline-block;margin:1px 3px;padding:3px 8px;border-radius:6px;color:#FFFFFF;'
        f'background:{"#16A34A" if label in ("D.H.B.", "ORB1 high", "ORB2 high") else "#DC2626"};">'
        f'{label} ({price:,.1f})</span>' for label, price in found)


def nifty_breaks_for(df_oi, date_str):
    candles = fetch_candles("^NSEI", "5m", "60d")
    if not candles.empty:
        candles = candles[candles.index.strftime("%Y-%m-%d") == date_str]
        candles = candles[(candles.index.time >= dtime(9, 15)) & (candles.index.time < dtime(15, 30))]
        candles = candles[candles.index + timedelta(minutes=5) <= datetime.now(IST)]  # finished only
    times = pd.to_datetime(df_oi["Time"], errors="coerce")
    return range_breaks([t.to_pydatetime() if pd.notna(t) else datetime.min for t in times], candles)


def trending_oi_html(df_oi, breaks=None):
    """Latest first. Colour = sign of Diff in OI; arrow = stronger or weaker than the reading before."""
    diff = (df_oi["Total PE OI"] - df_oi["Total CE OI"]).tolist()
    cell = "padding:7px 10px;border-bottom:1px solid #E5E7EB;text-align:center;white-space:nowrap;"
    body = ""
    for i, row in enumerate(df_oi.itertuples(index=False)):
        time_text, ce, pe = row[:3]
        value, older = diff[i], diff[i + 1] if i + 1 < len(diff) else None
        # colour follows the sign of the number
        colour, bg = (("#15803D", "#DCFCE7") if value > 0 else
                      ("#B91C1C", "#FEE2E2") if value < 0 else ("#374151", "#F3F4F6"))
        style, arrow = f"color:{colour};background:{bg};", ""
        if older is not None and value != older and value != 0:
            # arrow follows strength: up when the current sign has grown (or has just taken over)
            stronger = value * older <= 0 or abs(value) > abs(older)
            arrow = (' <span style="font-size:26px;line-height:1;vertical-align:-3px;">'
                     f'{"⬆" if stronger else "⬇"}</span>')
        body += (f'<tr><td style="{cell}">{time_text}</td><td style="{cell}color:#991B1B;">{int(ce):,}</td>'
                 f'<td style="{cell}color:#1E3A8A;">{int(pe):,}</td>'
                 f'<td style="{cell}{style}font-size:17px;font-weight:900;">{diff[i]:+,}{arrow}</td>'
                 f'<td style="{cell}">{strength_html(ce, pe)}</td>'
                 + ("" if breaks is None else f'<td style="{cell}">{breaks_html(breaks[i])}</td>') + '</tr>')
    head = "".join(f'<th style="{cell}position:sticky;top:0;background:#1E4E8C;color:#FFFFFF;">{h}</th>'
                   for h in ("Time (Date & IST)", "Total CE OI", "Total PE OI", "Diff in OI (PE − CE)", "Strength")
                   + (() if breaks is None else ("ORB / Day break",)))
    return ('<div style="max-height:430px;overflow:auto;border:1px solid #D6E2F1;border-radius:10px;margin-bottom:12px;">'
            '<table style="width:100%;border-collapse:collapse;background:#FFFFFF;color:#111827;font-weight:700;">'
            f"<tr>{head}</tr>{body}</table></div>")


def _apply_styler_map(styler, func, subset):
    if hasattr(styler, "map"):
        return styler.map(func, subset=subset)
    return styler.applymap(func, subset=subset)


def get_trending_oi_column_config():
    return {
        "Time": st.column_config.TextColumn("Time (Date & IST)", alignment="left", width="medium"),
        "Total CE OI": st.column_config.NumberColumn("Total CE OI", format="%,d", alignment="right", width="medium"),
        "Total PE OI": st.column_config.NumberColumn("Total PE OI", format="%,d", alignment="right", width="medium"),
        "Diff in OI": st.column_config.TextColumn("Diff in OI (PE − CE)", alignment="right", width="medium"),
        "Expiry Date": st.column_config.TextColumn("Expiry Date", alignment="center", width="small"),
    }


def style_trending_oi_table(df_in):
    if df_in.empty:
        return df_in

    def _color_diff(val):
        s = str(val)
        if s.startswith("▲"):
            return "color: #15803D; background-color: #DCFCE7; font-weight: 800;"
        if s.startswith("▼"):
            return "color: #B91C1C; background-color: #FEE2E2; font-weight: 800;"
        return "color: #374151; background-color: #F3F4F6; font-weight: 700;"

    try:
        styler = df_in.style
        styler = _apply_styler_map(
            styler, lambda _: "font-weight: 700; color: #111827; background-color: #F9FAFB;", subset=["Time"]
        )
        styler = _apply_styler_map(
            styler, lambda _: "font-weight: 700; color: #991B1B; background-color: #FFF5F5;", subset=["Total CE OI"]
        )
        styler = _apply_styler_map(
            styler, lambda _: "font-weight: 700; color: #1E3A8A; background-color: #EFF6FF;", subset=["Total PE OI"]
        )
        styler = _apply_styler_map(styler, _color_diff, subset=["Diff in OI"])
        return styler
    except Exception:
        return df_in


def get_sector_column_config():
    return {
        "Sector": st.column_config.TextColumn("Sector", alignment="left", width="medium"),
        "First 15 Min": st.column_config.TextColumn("First 15 Min (%)", alignment="right"),
        "First 30 Min": st.column_config.TextColumn("First 30 Min (%)", alignment="right"),
        "First 1 Hour": st.column_config.TextColumn("First 1 Hour (%)", alignment="right"),
        "Last 15 Min": st.column_config.TextColumn("Last 15 Min (%)", alignment="right"),
        "Last 30 Min": st.column_config.TextColumn("Last 30 Min (%)", alignment="right"),
        "Last 60 Min": st.column_config.TextColumn("Last 60 Min (%)", alignment="right"),
        "Change (%)": st.column_config.NumberColumn("Day Change (%)", format="%+.2f%%", alignment="right"),
        "Status": st.column_config.TextColumn("Status", alignment="center"),
    }


def style_sector_table(df_in):
    if df_in.empty:
        return df_in

    df_disp = df_in.copy()
    df_disp["Status"] = df_disp["Change (%)"].apply(
        lambda v: "▲ Bullish" if v > 0 else ("▼ Bearish" if v < 0 else "● Flat")
    )

    def _color_pct(val):
        if isinstance(val, str):
            if val.startswith("▲"):
                return "color: #15803D; background-color: #DCFCE7; font-weight: 800;"
            if val.startswith("▼"):
                return "color: #B91C1C; background-color: #FEE2E2; font-weight: 800;"
            return "color: #4B5563; font-weight: 700;"
        try:
            num = float(val)
            if num > 0:
                return "color: #15803D; font-weight: 700;"
            if num < 0:
                return "color: #B91C1C; font-weight: 700;"
        except Exception:
            pass
        return "color: #4B5563; font-weight: 700;"

    try:
        styler = df_disp.style
        styler = _apply_styler_map(
            styler, lambda _: "font-weight: 700; color: #111827;", subset=["Sector"]
        )
        return _apply_styler_map(styler, _color_pct, subset=["First 15 Min", "First 30 Min", "First 1 Hour", "Last 15 Min", "Last 30 Min", "Last 60 Min", "Change (%)", "Status"])
    except Exception:
        return df_disp


def build_mcx_summary_df(meta_map, records, yf_quotes=None):
    """Build all-8 MCX commodities latest hourly snapshot table with Expiry Dates."""
    latest_by_comm = {}
    for r in records:
        c = str(r.get("commodity", "")).upper()
        if c:
            latest_by_comm[c] = r  # sorted ascending by time, so last wins

    rows = []
    for spec in MCX_COMMODITIES:
        sym = spec["symbol"]
        meta = meta_map.get(sym, {})
        rec = latest_by_comm.get(sym, {})
        ce_oi = int(rec.get("total_ce_oi", 0) or 0)
        pe_oi = int(rec.get("total_pe_oi", 0) or 0)
        diff_oi = pe_oi - ce_oi
        pcr = float(rec.get("pcr", 0.0) or 0.0)
        exp_date = rec.get("expiry_date") or meta.get("option_expiry") or "--"
        dt_str = f"{rec['date']} {rec['time']}" if rec.get("date") and rec.get("time") else "--"
        spot_val = float(rec.get("spot_price", 0.0) or 0.0)
        if spot_val <= 0 and yf_quotes:
            spot_val = float(yf_quotes.get(spec["yf_ticker"], 0.0) or 0.0)

        rows.append(
            {
                "Commodity": MCX_SYMBOL_LABELS[sym],
                "Expiry Date": exp_date,
                "Time": dt_str,
                "Ref / Fut Price": spot_val,
                "Total CE OI": ce_oi,
                "Total PE OI": pe_oi,
                "Diff in OI": format_diff_symbol(diff_oi) if (ce_oi > 0 or pe_oi > 0) else "--",
                "PCR": pcr,
            }
        )
    return pd.DataFrame(rows)


def build_mcx_hourly_df(records):
    """Build hourly MCX option chain OI history dataframe with Date + Hour and Expiry Date."""
    cols = ["Time", "Commodity", "Expiry Date", "Ref / Fut Price", "Total CE OI", "Total PE OI", "Diff in OI", "PCR"]
    if not records:
        return pd.DataFrame(columns=cols)

    rows = []
    for r in records:
        sym = str(r.get("commodity", "")).upper()
        ce_oi = int(r.get("total_ce_oi", 0) or 0)
        pe_oi = int(r.get("total_pe_oi", 0) or 0)
        diff_oi = pe_oi - ce_oi
        rows.append(
            {
                "Time": f"{r.get('date', '')} {r.get('time', '')}".strip(),
                "Commodity": MCX_SYMBOL_LABELS.get(sym, sym),
                "Expiry Date": r.get("expiry_date", "") or "--",
                "Ref / Fut Price": float(r.get("spot_price", 0.0) or 0.0),
                "Total CE OI": ce_oi,
                "Total PE OI": pe_oi,
                "Diff in OI": format_diff_symbol(diff_oi),
                "PCR": float(r.get("pcr", 0.0) or 0.0),
            }
        )
    return pd.DataFrame(rows)


def get_mcx_column_config():
    return {
        "Commodity": st.column_config.TextColumn("Commodity", alignment="left", width="medium"),
        "Expiry Date": st.column_config.TextColumn("Expiry Date", alignment="center", width="small"),
        "Time": st.column_config.TextColumn("Time (Date & Hourly IST)", alignment="left", width="medium"),
        "Ref / Fut Price": st.column_config.NumberColumn("Ref / Fut Price", format="%,.2f", alignment="right"),
        "Total CE OI": st.column_config.NumberColumn("Total CE OI", format="%,d", alignment="right"),
        "Total PE OI": st.column_config.NumberColumn("Total PE OI", format="%,d", alignment="right"),
        "Diff in OI": st.column_config.TextColumn("Diff in OI (PE − CE)", alignment="right"),
        "PCR": st.column_config.NumberColumn("PCR", format="%.2f", alignment="right"),
    }


def style_mcx_table(df_in):
    if df_in.empty:
        return df_in

    def _color_diff(val):
        s = str(val)
        if s.startswith("▲"):
            return "color: #15803D; background-color: #DCFCE7; font-weight: 800;"
        if s.startswith("▼"):
            return "color: #B91C1C; background-color: #FEE2E2; font-weight: 800;"
        return "color: #4B5563; background-color: #F3F4F6; font-weight: 700;"

    try:
        styler = df_in.style
        styler = _apply_styler_map(
            styler, lambda _: "font-weight: 700; color: #111827;", subset=["Commodity", "Time", "Ref / Fut Price", "PCR"]
        )
        styler = _apply_styler_map(
            styler, lambda _: "font-weight: 700; color: #7F1D1D; background-color: #FEF2F2;", subset=["Expiry Date"]
        )
        styler = _apply_styler_map(
            styler, lambda _: "font-weight: 700; color: #991B1B; background-color: #FFF5F5;", subset=["Total CE OI"]
        )
        styler = _apply_styler_map(
            styler, lambda _: "font-weight: 700; color: #1E3A8A; background-color: #EFF6FF;", subset=["Total PE OI"]
        )
        styler = _apply_styler_map(styler, _color_diff, subset=["Diff in OI"])
        return styler
    except Exception:
        return df_in


# ---------------------------------------------------------------------------
# Google Sheets Auto-Sync (Mon-Fri 9:30 AM - 3:00 PM IST)
# ---------------------------------------------------------------------------
def _get_gspread_client(gs_cfg):
    if gspread is None or GoogleCredentials is None:
        return None, "Install gspread and google-auth to enable Google Sheets sync."
    scopes = ["https://www.googleapis.com/auth/spreadsheets"]
    creds_json = gs_cfg.get("credentials_json")
    creds_file = gs_cfg.get("credentials_file")

    try:
        if creds_json:
            info = json.loads(creds_json) if isinstance(creds_json, str) else dict(creds_json)
            creds = GoogleCredentials.from_service_account_info(info, scopes=scopes)
        elif creds_file:
            candidate_paths = []
            primary_path = creds_file if os.path.isabs(creds_file) else os.path.join(BASE_DIR, creds_file)
            candidate_paths.append(primary_path)
            local_fallback = os.path.join(BASE_DIR, os.path.basename(creds_file))
            if local_fallback not in candidate_paths:
                candidate_paths.append(local_fallback)

            creds = None
            last_err = None
            for p in candidate_paths:
                if os.path.exists(p):
                    try:
                        creds = GoogleCredentials.from_service_account_file(p, scopes=scopes)
                        break
                    except Exception as ex:
                        last_err = ex
            if creds is None:
                return None, f"Service account file unreadable/not found: {last_err or primary_path}"
        else:
            return None, "No Google Service Account credentials configured."
        return gspread.authorize(creds), None
    except Exception as e:
        return None, str(e)


def _sheet_row(row):
    """Sheets returns typed dates and times as serial numbers: turn them back into text."""
    row = list(row[:6])
    if isinstance(row[0], (int, float)):
        row[0] = (datetime(1899, 12, 30) + timedelta(days=row[0])).strftime("%Y-%m-%d")
    if isinstance(row[1], (int, float)):
        secs = round((row[1] % 1) * 86400)
        row[1] = f"{secs // 3600:02d}:{secs % 3600 // 60:02d}:{secs % 60:02d}"
    if isinstance(row[5], (int, float)):
        row[5] = (datetime(1899, 12, 30) + timedelta(days=row[5])).strftime("%Y-%m-%d")
    return [str(row[0]), str(row[1]), *row[2:]]


def sync_tables_to_gsheets(symbol=None, date_str=None, timeframe=None):
    """
    Sync the 3 Trending OI tables (Current Week, Next Week, Current Month)
    to dedicated tabs in the configured Google Sheet.
    """
    gs_cfg = get_google_sheets_secrets()
    if not gs_cfg:
        return False, "Google Sheets not configured in .streamlit/secrets.toml"

    client, err = _get_gspread_client(gs_cfg)
    if err:
        return False, err

    target_symbol = (symbol or gs_cfg["sync_symbol"]).upper()
    target_date = date_str or datetime.now(IST).strftime("%Y-%m-%d")
    target_tf = timeframe or gs_cfg["sync_timeframe"]

    try:
        spreadsheet = client.open_by_key(gs_cfg["spreadsheet_id"])
    except Exception as e:
        return False, f"Cannot open spreadsheet: {e}"

    synced_tabs = []
    for exp_type, tab_name, _ in EXPIRY_TYPES:
        records = fetch_from_sqlite_historical(target_symbol, target_date, expiry_type=exp_type)
        df_table = build_trending_oi_df(records, target_tf)

        try:
            ws = spreadsheet.worksheet(tab_name)
        except gspread.WorksheetNotFound:
            ws = spreadsheet.add_worksheet(title=tab_name, rows=300, cols=10)

        headers = ["Date", "Time", "Total CE OI", "Total PE OI", "Diff in OI", "Expiry Date"]
        try:  # never overwrite the tab if what is already there cannot be read
            saved = ws.get(value_render_option="UNFORMATTED_VALUE")
        except Exception as e:
            return False, f"Could not read {tab_name}, so nothing was written: {e}"
        existing_rows = []
        if saved and str(saved[0][0]).strip().lower() == "date":
            existing_rows = [_sheet_row(r) for r in saved[1:] if len(r) >= 6]

        today_rows = []
        for _, r in df_table.iterrows():
            raw_time = str(r["Time"]).strip()
            gs_time = raw_time.split()[-1] if " " in raw_time else raw_time
            today_rows.append(
                [
                    target_date,
                    gs_time,
                    int(r["Total CE OI"]),
                    int(r["Total PE OI"]),
                    str(r["Diff in OI"]),
                    str(r["Expiry Date"]),
                ]
            )

        # merge by date and time: after a restart, readings saved earlier today are kept
        merged = {(row[0], row[1]): row for row in existing_rows + today_rows}
        rows_values = [headers] + [merged[key] for key in sorted(merged)]
        blanks = [[""] * 6] * max(0, len(saved) - len(rows_values))

        if ws.row_count < len(rows_values) + len(blanks):
            ws.resize(rows=len(rows_values) + 200)
        ws.update(range_name="A1", values=rows_values + blanks, value_input_option="USER_ENTERED")

        # Format header & color-code Diff in OI cells (Column E)
        format_requests = [
            {
                "range": "A1:F1",
                "format": {
                    "backgroundColor": {"red": 0.99, "green": 0.93, "blue": 0.93},
                    "textFormat": {"bold": True, "foregroundColor": {"red": 0.5, "green": 0.11, "blue": 0.11}},
                },
            }
        ]
        for row_idx, row_vals in enumerate(rows_values[1:], start=2):
            diff_str = str(row_vals[4])
            if diff_str.startswith("▲"):
                fmt = {
                    "backgroundColor": {"red": 0.86, "green": 0.99, "blue": 0.91},
                    "textFormat": {"bold": True, "foregroundColor": {"red": 0.08, "green": 0.5, "blue": 0.24}},
                }
            elif diff_str.startswith("▼"):
                fmt = {
                    "backgroundColor": {"red": 1.0, "green": 0.89, "blue": 0.89},
                    "textFormat": {"bold": True, "foregroundColor": {"red": 0.73, "green": 0.11, "blue": 0.11}},
                }
            else:
                fmt = {"textFormat": {"bold": True}}
            format_requests.append({"range": f"E{row_idx}", "format": fmt})

        try:
            ws.batch_format(format_requests)
        except Exception:
            pass
        synced_tabs.append(f"{tab_name} ({len(rows_values) - 1} rows)")

    return True, f"Synced {target_symbol} [{target_date}]: " + ", ".join(synced_tabs)


# ---------------------------------------------------------------------------
# Continuous Background Collector (Runs Automatically Once App Is Started)
# ---------------------------------------------------------------------------
def collect_all_indices_once():
    """Fetch multi-expiry OI for all tracked indices and store to SQLite + Supabase."""
    now_ist = datetime.now(IST)
    date_str = now_ist.strftime("%Y-%m-%d")
    time_str = now_ist.strftime("%H:%M:00")

    saved_count = 0
    for sym in TRACKED_INDICES:
        spot_price = get_live_stock_quote(sym).get("ltp", 0.0)
        expiries_data = fetch_multi_expiry_oi(sym)
        for exp_type, metrics in expiries_data.items():
            rec = {
                "date": date_str,
                "time": time_str,
                "symbol": sym,
                "expiry_type": exp_type,
                "expiry_date": metrics["expiry_date"],
                "spot_price": spot_price,
                "total_ce_oi": metrics["total_ce_oi"],
                "total_pe_oi": metrics["total_pe_oi"],
                "pcr": metrics["pcr"],
            }
            ok, _ = insert_to_sqlite(sym, rec)
            if ok:
                saved_count += 1
            insert_to_supabase(sym, rec)

    # Also refresh Nifty 9:15-9:45 AM range once we are past 09:45
    if now_ist.time() >= dtime(9, 45):
        get_nifty_915_945_range_status()
    return saved_count


# ---------------------------------------------------------------------------
# Top 3 change in OI (CE / PE) - previous vs current status
# ---------------------------------------------------------------------------
TOP3_SLOT_MINUTES = 5  # one saved reading per 5-min slot
TOP3_TOLERANCE_MINUTES = 10  # how far a saved reading may be from "30 / 60 min ago"


def _top3(changes):
    """Three biggest OI additions from {strike: change} as [[strike, change], ...]."""
    ranked = sorted((kv for kv in changes.items() if kv[1] > 0), key=lambda kv: kv[1], reverse=True)
    return [[k, v] for k, v in ranked[:3]]


def _strike_changes_nse(symbol):
    sess = _get_nse_session()
    info_url = f"https://www.nseindia.com/api/option-chain-contract-info?symbol={symbol}"
    res = sess.get(info_url, timeout=10)
    if res.status_code in (401, 403):
        sess = _get_nse_session(force_refresh=True)
        res = sess.get(info_url, timeout=10)
    raw = {_parse_date_flexible(r): r for r in res.json().get("expiryDates", [])}
    expiry = _select_three_expiries([d for d in raw if d])["current_week"]
    url = f"https://www.nseindia.com/api/option-chain-v3?type=Indices&symbol={symbol}&expiry={raw[expiry]}"
    ce, pe, ltp = {}, {}, {"CE": {}, "PE": {}}
    for item in sess.get(url, timeout=10).json()["records"]["data"]:
        for key, out in (("CE", ce), ("PE", pe)):
            leg = item.get(key) or {}
            if leg:
                ltp[key][float(item["strikePrice"])] = float(leg.get("lastPrice") or 0)
            if "changeinOpenInterest" in leg:
                out[float(item["strikePrice"])] = int(leg["changeinOpenInterest"] or 0)
    return expiry, ce, pe, ltp


def _strike_changes_dhan(symbol):
    cfg, scrip = get_dhan_secrets(), DHAN_INDEX_IDS.get(symbol)
    if not cfg or not scrip:
        raise RuntimeError("Dhan credentials not set")
    with DHAN_OI_LOCK:
        base = {"UnderlyingScrip": scrip, "UnderlyingSeg": "IDX_I"}
        dates = [_parse_date_flexible(d) for d in _dhan_post("optionchain/expirylist", base, cfg)]
        expiry = _select_three_expiries([d for d in dates if d])["current_week"]
        time.sleep(3.1)
        chain = _dhan_post("optionchain", {**base, "Expiry": expiry.isoformat()}, cfg)["oc"]
    ce, pe, ltp = {}, {}, {"CE": {}, "PE": {}}
    for strike, node in chain.items():
        for key, out in (("ce", ce), ("pe", pe)):
            leg = node.get(key) or {}
            if leg:
                ltp[key.upper()][float(strike)] = float(leg.get("last_price") or 0)
            if "previous_oi" in leg:
                out[float(strike)] = int(leg.get("oi") or 0) - int(leg.get("previous_oi") or 0)
    return expiry, ce, pe, ltp


def _strike_changes_groww(symbol):
    data, err = _fetch_groww_oc_with_err(symbol)
    if not data:
        raise RuntimeError(err)
    ce, pe, ltp = {}, {}, {"CE": {}, "PE": {}}
    for row in data["optionChain"]["optionChains"]:
        strike = float(row.get("strikePrice") or 0)
        strike = strike / 100 if strike > 500000 else strike  # Groww may send paise
        for key, out in (("callOption", ce), ("putOption", pe)):
            leg = row.get(key) or {}
            if leg:
                ltp["CE" if key == "callOption" else "PE"][strike] = float(leg.get("ltp") or 0)
            if "openInterest" in leg and "prevOpenInterest" in leg:
                out[strike] = int(leg["openInterest"] or 0) - int(leg["prevOpenInterest"] or 0)
    return _extract_groww_active_expiry(data), ce, pe, ltp


@st.cache_data(ttl=60, show_spinner=False)
def fetch_week_chain(symbol):
    """Current-week change in OI and option prices from NSE, then Dhan, then Groww: (chain, error)."""
    errors = []
    for name, fetch in (("NSE", _strike_changes_nse), ("Dhan", _strike_changes_dhan), ("Groww", _strike_changes_groww)):
        try:
            expiry, ce, pe, ltp = fetch(symbol)
            if not (_top3(ce) or _top3(pe)):
                errors.append(f"{name}: no change in OI")
                continue
            return {"expiry": str(expiry), "ce": ce, "pe": pe, "ltp": ltp, "source": name}, None
        except Exception as e:
            errors.append(f"{name}: {e}")
    return None, "; ".join(errors)


def capture_top3_oi(symbol):
    """Current top 3 as (reading, error). It is saved only in market hours."""
    chain, error = fetch_week_chain(symbol)
    if not chain:
        return None, error
    now = datetime.now(IST)
    snap = {"ce": _top3(chain["ce"]), "pe": _top3(chain["pe"]), "time": now.strftime("%H:%M"),
            "expiry": chain["expiry"], "source": chain["source"]}
    if is_market_open(now)[0]:
        slot = (now.hour * 60 + now.minute) // TOP3_SLOT_MINUTES
        try:
            with closing(sqlite3.connect(DB_FILE, timeout=15)) as conn, conn:
                conn.execute("CREATE TABLE IF NOT EXISTS top3_oi (date TEXT, symbol TEXT, slot INTEGER, "
                             "payload TEXT, PRIMARY KEY (date, symbol, slot))")
                conn.execute("INSERT OR REPLACE INTO top3_oi VALUES (?,?,?,?)",
                             (now.strftime("%Y-%m-%d"), symbol, slot, json.dumps(snap)))
        except sqlite3.Error as e:
            return snap, f"Could not save the reading: {e}"
    return snap, None


def load_top3_oi(symbol, date_str):
    """(90, 60, 30 min ago, current) readings for the day; any of them can be None."""
    try:
        with closing(sqlite3.connect(DB_FILE, timeout=15)) as conn:
            rows = conn.execute("SELECT payload FROM top3_oi WHERE date=? AND symbol=?",
                                (date_str, symbol)).fetchall()
    except sqlite3.Error:
        rows = []
    mins = lambda snap: int(snap["time"][:2]) * 60 + int(snap["time"][3:])
    snaps = sorted((json.loads(r[0]) for r in rows), key=mins)
    if not snaps:
        return None, None, None, None
    current = snaps[-1]

    def _ago(minutes):
        target = mins(current) - minutes
        best = min(snaps, key=lambda s: abs(mins(s) - target))
        return best if abs(mins(best) - target) <= TOP3_TOLERANCE_MINUTES else None

    return _ago(90), _ago(60), _ago(30), current


def changed_strikes(previous, current):
    """New entrants; if nobody is new, the strikes that swapped places."""
    before = [k for k, _ in previous]
    now = [k for k, _ in current]
    if not before:
        return set()
    new = set(now) - set(before)
    return new or {k for i, k in enumerate(now) if before.index(k) != i}


def _indian_number(value):
    text = str(abs(int(value)))
    head, tail = text[:-3], text[-3:]
    while head:
        head, tail = head[:-2], head[-2:] + "," + tail
    return ("-" if value < 0 else "") + tail


def top3_oi_html(ago90, ago60, ago30, current):
    cell = "border:1px solid #CBD5E1;padding:8px 6px;text-align:center;white-space:nowrap;"
    heads = (("CE OI Change", "#FEE2E2", "#991B1B"), ("Strike", "#FEE2E2", "#991B1B"),
             ("Position", "#E2E8F0", "#0F172A"), ("Strike", "#DCFCE7", "#166534"),
             ("PE OI Change", "#DCFCE7", "#166534"))

    def _table(title, snap, marks):
        head = "".join(f'<th style="{cell}background:{bg};color:{fg};font-weight:900;">{h}</th>'
                       for h, bg, fg in heads)
        body = ""
        for i in range(3):
            tds = f'<td style="{cell}background:#F1F5F9;font-weight:900;">{i + 1}</td>'
            for side in ("ce", "pe"):
                rows = snap[side] if snap else []
                strike, value = rows[i] if i < len(rows) else (None, None)
                mark = "background:#FDE047;" if strike in marks.get(side, ()) else "background:#FFFFFF;"
                a = f'<td style="{cell}{mark}font-weight:900;">{"--" if strike is None else f"{strike:g}"}</td>'
                b = f'<td style="{cell}{mark}font-weight:600;">{"--" if value is None else _indian_number(value)}</td>'
                tds = b + a + tds if side == "ce" else tds + a + b
            body += f"<tr>{tds}</tr>"
        stamp = f" · {snap['time']}" if snap else ""
        return ('<table style="flex:1;min-width:380px;border-collapse:collapse;font-size:15px;color:#111827;">'
                f'<tr><th colspan="5" style="{cell}background:#1E4E8C;color:#FFFFFF;font-size:17px;">{title}{stamp}</th></tr>'
                f"<tr>{head}</tr>{body}</table>")

    def _marks(before, after):
        if not (before and after):
            return {}
        return {side: changed_strikes(before[side], after[side]) for side in ("ce", "pe")}

    return ('<div style="display:flex;gap:18px;flex-wrap:wrap;overflow-x:auto;">'
            + _table("Last 90 min", ago90, {}) + _table("Last 60 min", ago60, _marks(ago90, ago60)) + _table("Last 30 min", ago30, _marks(ago60, ago30))
            + _table("Current Status", current, _marks(ago30, current)) + "</div>")


def render_top3_oi_table(symbol, date_str, live):
    title = "### 🎯 Top 3 Change in OI: Current Week Expiry"
    daily = fetch_candles("^NSEI", "1d", "5d")
    if len(daily) >= 2:
        spot, prev = float(daily["close"].iloc[-1]), float(daily["close"].iloc[-2])
        change = spot - prev
        title += (f" · NIFTY {spot:,.2f} (:{'green' if change >= 0 else 'red'}[{'▲' if change >= 0 else '▼'} "
                  f"{change:+,.2f}, {change / prev * 100:+.2f}%])")
    st.markdown(title)
    fetched, error = capture_top3_oi(symbol) if live else (None, None)
    ago90, ago60, ago30, current = load_top3_oi(symbol, date_str)
    current = current or fetched  # outside market hours: show the chain as it stands now
    if not current:
        st.info(f"Could not read the option chain. {error}" if error
                else "No saved reading for this date. Choose Live Data to fetch the current chain.")
        return
    st.markdown(top3_oi_html(ago90, ago60, ago30, current), unsafe_allow_html=True)
    if error:
        st.warning(f"Showing the last saved reading. {error}")
    st.caption(f"{symbol}, current week expiry {current['expiry']}, change in OI for the day, source {current['source']}. "
               "Yellow = new in the top 3 (or changed place) against the table on its left. "
               "-- = no reading was saved at that time.")


# ---------------------------------------------------------------------------
# NIFTY agent (nifty_agent.py) running inside the app
# ---------------------------------------------------------------------------
AGENT_TAB = "Agent Log"


def _save_agent_row(result):
    """One row per candle in the Google Sheet, which survives app restarts."""
    cfg = get_google_sheets_secrets()
    if not cfg:
        return "Not saved: Google Sheets is not configured."
    client, err = _get_gspread_client(cfg)
    if err:
        return f"Not saved: {err}"
    try:
        book = client.open_by_key(cfg["spreadsheet_id"])
        try:
            ws = book.worksheet(AGENT_TAB)
        except gspread.WorksheetNotFound:
            ws = book.add_worksheet(title=AGENT_TAB, rows=1000, cols=6)
            ws.append_row(["Candle", "Bull", "Bear", "Sideways", "Ideas", "Details"])
        stamp = f"{result['time']:%Y-%m-%d %H:%M}"
        if stamp not in ws.col_values(1)[-5:]:
            ideas = "; ".join(f"{t['side']} {t['entry']} SL {t['sl']} T {t['target']}" for t in result["ideas"])
            ws.append_row([stamp, result["bull"], result["bear"], result["sideways"],
                           ideas or "NO TRADE", result["text"]], value_input_option="RAW")
        return f"Saved to the '{AGENT_TAB}' tab."
    except Exception as e:
        return f"Not saved: {e}"


@st.cache_data(ttl=240, show_spinner=False)
def run_nifty_agent():
    try:
        import nifty_agent

        nifty_agent.CACHE = os.path.join(BASE_DIR, "agent_prices.csv")
        now = datetime.now(IST).replace(tzinfo=None)
        today = f"{now:%Y-%m-%d}"
        records = fetch_from_sqlite_historical("NIFTY", today, expiry_type="current_week")
        df = build_trending_oi_df(records, "15 min")
        oi = None
        if not df.empty:
            clock = df["Time"].astype(str).str.split().str[-1]
            oi = pd.DataFrame({"time": pd.to_datetime(today + " " + clock), "ce": df["Total CE OI"],
                               "pe": df["Total PE OI"]})
        result = nifty_agent.analyse(nifty_agent.finished_candles(pd.Timestamp(now)), oi, pd.Timestamp(now))
        result["saved"] = (_save_agent_row(result) if result["fresh"] and is_market_open()[0]
                           else "Market closed or prices delayed: nothing saved.")
        return result
    except Exception as e:
        return {"error": str(e)}


def render_nifty_agent():
    st.markdown("#### 🤖 NIFTY Agent: Bias, Range and Trade Idea")
    result = run_nifty_agent()
    if "error" in result:
        st.info(f"Agent unavailable: {result['error']}")
        return
    cols = st.columns(3)
    for col, label, key in zip(cols, ("🟢 Bull", "🔴 Bear", "🟡 Sideways"), ("bull", "bear", "sideways")):
        col.metric(label, f"{result[key]} / 100")
    st.code(result["text"], language=None)
    st.caption(f"{result['saved']} Bias is the share of signals pointing each way, not a probability. "
               "Ideas are for paper trading; no order is placed.")


def _background_collector_loop():
    while True:
        with COLLECTOR_STATE_LOCK:
            interval_sec = int(COLLECTOR_STATE.get("fetch_interval_sec", 900))
            force_market = bool(COLLECTOR_STATE.get("force_market_hours", False))
            force_gsheet = bool(COLLECTOR_STATE.get("force_gsheet_sync", False))
            gs_sym = COLLECTOR_STATE.get("gsheet_symbol", "NIFTY")
            gs_tf = COLLECTOR_STATE.get("gsheet_timeframe", "15 min")
            last_mcx_hour = COLLECTOR_STATE.get("last_mcx_hour")

        now_ist = datetime.now(IST)
        market_open, market_msg = is_market_open(now_ist)

        if market_open or force_market:
            try:
                saved = collect_all_indices_once()
                status_msg = f"Saved {saved} multi-expiry snapshots at {now_ist.strftime('%H:%M:%S')} IST"
            except Exception as e:
                status_msg = f"Fetch error: {e}"
            capture_top3_oi("NIFTY")
            run_nifty_agent()
            try:
                trend = get_nifty_trend()[0]
                if trend:
                    update_trend_trade(trend)  # records the entry even with no screen open
            except Exception:
                pass  # the trade line must never stop the collector

            with COLLECTOR_STATE_LOCK:
                COLLECTOR_STATE["last_fetch_at"] = now_ist.strftime("%Y-%m-%d %H:%M:%S IST")
                COLLECTOR_STATE["last_fetch_status"] = status_msg
                COLLECTOR_STATE["cycles"] += 1
        else:
            with COLLECTOR_STATE_LOCK:
                COLLECTOR_STATE["last_fetch_status"] = f"Standby ({market_msg})"

        # Hourly MCX Commodities Option Chain capture
        current_hour_key = now_ist.strftime("%Y-%m-%d %H")
        mcx_open, mcx_msg = is_mcx_market_open(now_ist)
        if (mcx_open or force_market) and last_mcx_hour != current_hour_key:
            try:
                mcx_saved, mcx_status = collect_mcx_commodities_once()
            except Exception as e:
                mcx_saved = 0
                mcx_status = f"MCX fetch error: {e}"
            with COLLECTOR_STATE_LOCK:
                if mcx_saved:  # a failed hour is retried on the next cycle
                    COLLECTOR_STATE["last_mcx_hour"] = current_hour_key
                COLLECTOR_STATE["last_mcx_fetch_at"] = now_ist.strftime("%Y-%m-%d %H:%M:%S IST")
                COLLECTOR_STATE["last_mcx_status"] = mcx_status
        elif not (mcx_open or force_market):
            with COLLECTOR_STATE_LOCK:
                COLLECTOR_STATE["last_mcx_status"] = f"Standby ({mcx_msg})"

        in_gs_window, gs_msg = is_gsheet_sync_window(now_ist)
        if in_gs_window or force_gsheet:
            ok, res_msg = sync_tables_to_gsheets(
                symbol=gs_sym,
                date_str=now_ist.strftime("%Y-%m-%d"),
                timeframe=gs_tf,
            )
            with COLLECTOR_STATE_LOCK:
                COLLECTOR_STATE["last_gsheet_sync_at"] = now_ist.strftime("%Y-%m-%d %H:%M:%S IST")
                COLLECTOR_STATE["last_gsheet_status"] = res_msg if ok else f"Skipped/Error: {res_msg}"
        else:
            with COLLECTOR_STATE_LOCK:
                COLLECTOR_STATE["last_gsheet_status"] = f"Scheduled Mon-Fri 09:30-15:00 IST ({gs_msg})"

        time.sleep(max(30, interval_sec))


@st.cache_resource
def start_background_collector():
    """Start a single process-wide daemon thread that keeps running even if browser tabs close."""
    with COLLECTOR_STATE_LOCK:
        if not COLLECTOR_STATE["started"]:
            COLLECTOR_STATE["started"] = True
            t = threading.Thread(target=_background_collector_loop, name="NSE_OI_Background_Collector", daemon=True)
            t.start()
    return True


# ---------------------------------------------------------------------------
# Sector weights, intraday candles, NIFTY heatmap, India VIX and RSI divergence
# ---------------------------------------------------------------------------
# NIFTY 50 sector weights (%) from the NSE Indices factsheet of 30-Nov-2026.
# Update monthly. Nifty Bank = the 5 NIFTY 50 banks; Energy = Oil & Gas + Power.
SECTOR_WEIGHTS = {
    "Nifty Bank": 31.49, "FinNifty": 39.18, "Nifty IT": 7.91,
    "Nifty Consumer Durables": 2.56, "Nifty Energy": 11.52,
    "Nifty Oil & Gas": 9.15, "Nifty Auto": 6.41,
}
# MIDCPNIFTY is deliberately absent: it has no NIFTY 50 sector equivalent.
INDEX_WEIGHTS = {
    "NIFTY 50": 100.0,
    "BANKNIFTY": SECTOR_WEIGHTS["Nifty Bank"],
    "FINNIFTY": SECTOR_WEIGHTS["FinNifty"],
}


def sector_sort_key(name):
    """Nifty Bank first, FinNifty second, then the rest by NIFTY 50 weight (largest first)."""
    pinned = {"Nifty Bank": 0, "FinNifty": 1}
    if name in pinned:
        return (pinned[name], 0.0)
    return (2, -SECTOR_WEIGHTS.get(name, 0.0))


def with_weight(name, weights):
    weight = weights.get(name)
    return f"{name} ({weight:.2f}%)" if weight is not None else f"{name} (N/A)"


@st.cache_data(ttl=30, show_spinner=False)
def fetch_candles(ticker, interval, period):
    """OHLCV candles from Yahoo Finance, indexed by IST candle start time."""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{requests.utils.quote(ticker)}"
    try:
        res = requests.get(url, params={"interval": interval, "range": period},
                           headers={"User-Agent": "Mozilla/5.0"}, timeout=8)
        res.raise_for_status()
        result = res.json()["chart"]["result"][0]
        quote = result["indicators"]["quote"][0]
        df = pd.DataFrame(
            {k: quote[k] for k in ("open", "high", "low", "close", "volume")},
            index=pd.to_datetime(result["timestamp"], unit="s", utc=True).tz_convert(IST),
        )
        df["volume"] = df["volume"].fillna(0)
        return df.dropna()
    except Exception:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])


def _to_15m(df):
    """Fold any live tick row into its 15-minute candle."""
    if df.empty:
        return df
    return df.resample("15min").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    ).dropna()


def heavyweight_metrics(df, now_ist):
    """Opening 30-min candles, last completed 30-min / 60-min windows, 9 EMA and VWAP."""
    out = {"first15": None, "first30": None, "first60": None, "first90": None, "last15": None, "last15_at": "", "last30": None, "last30_at": "",
           "last60": None, "last60_at": "",
           "ema9": None, "vwap": None, "close": None, "forming": set()}
    df = _to_15m(df)
    if df.empty:
        return out
    session = df.index[-1].date()
    day = df[df.index.date == session]

    for key, start, end in (("first15", dtime(9, 15), dtime(9, 30)), ("first30", dtime(9, 15), dtime(9, 45)),
                            ("first60", dtime(9, 15), dtime(10, 15)),
                            ("first90", dtime(9, 15), dtime(10, 45))):
        part = day[(day.index.time >= start) & (day.index.time < end)]
        if not part.empty:
            out[key] = (part["close"].iloc[-1] / part["open"].iloc[0] - 1) * 100
            if session == now_ist.date() and now_ist.time() < end:
                out["forming"].add(key)

    out["last15"], out["last15_at"] = last_window_change(day, now_ist, 1)
    out["last30"], out["last30_at"] = last_window_change(day, now_ist, 2)
    out["last60"], out["last60_at"] = last_window_change(day, now_ist, 4)

    out["close"] = float(df["close"].iloc[-1])
    out["ema9"] = float(df["close"].ewm(span=9, adjust=False).mean().iloc[-1])
    volume = day["volume"].sum()
    if volume > 0:
        typical = (day["high"] + day["low"] + day["close"]) / 3
        out["vwap"] = float((typical * day["volume"]).sum() / volume)
    return out


def last_window_change(day, now_ist, n_bars):
    """% change (open of first to close of last) over the last `n_bars` completed 15-min candles of the
    session in `day`. Returns (pct, window_end 'HH:MM') or (None, '') until that many candles are complete."""
    if day is None or day.empty:
        return None, ""
    done = day[day.index + pd.Timedelta(minutes=15) <= now_ist]
    if len(done) < n_bars:
        return None, ""
    win = done.iloc[-n_bars:]
    open_px = float(win["open"].iloc[0])
    if not open_px:
        return None, ""
    end = (win.index[-1] + pd.Timedelta(minutes=15)).strftime("%H:%M")
    return (float(win["close"].iloc[-1]) / open_px - 1) * 100, end


def _arrow_pct(value, forming=False):
    if value is None:
        return "--"
    arrow = "▲" if value > 0 else ("▼" if value < 0 else "●")
    return f"{arrow} {value:+.2f}%" + ("*" if forming else "")


def _arrow_level(price, level):
    if level is None or not price:
        return "--"
    return f"{'▲' if price >= level else '▼'} {level:,.2f}"


SECTOR_WINDOWS = (("First 15m", "first15"), ("First 30m", "first30"), ("First 60m", "first60"),
                  ("First 90m", "first90"), ("Last 60m", "last60"), ("Last 30m", "last30"), ("Last 15m", "last15"))


def fetch_sector_metrics():
    """Intraday window changes for every sector index, in SECTOR_SPECS order."""
    now_ist = datetime.now(IST)

    def _one(spec):
        df = pd.DataFrame()
        for ticker in spec["yf_tickers"]:
            df = fetch_candles(ticker, "15m", "5d")
            if not df.empty:
                break
        return heavyweight_metrics(df, now_ist)

    with ThreadPoolExecutor(max_workers=len(SECTOR_SPECS)) as pool:
        return list(pool.map(_one, SECTOR_SPECS))


def _signed(value):
    if value is None:
        return "--"
    value = round(value, 2)
    return "0.00" if value == 0 else f"{value:+.2f}".replace("-", "\u2212")


def heatmap_html(items, now_ist):
    """Heavyweight stock cards."""
    rows = (("First 15m", "first15"), ("First 30m", "first30"), ("First 1h", "first60"),
            ("Last 60m", "last60"), ("Last 30m", "last30"))
    cards = []
    for item in items:
        m = heavyweight_metrics(
            fetch_candles(f"{YF_ALIAS.get(item['code'], item['code'])}.NS", "15m", "5d"), now_ist)
        weight = "" if item["weight"] is None else f'{item["weight"]:.2f}%'
        cards.append((item["name"], weight, item["chg_pct"], m))
    return sideways_cards_html(cards, rows)


def sideways_cards_html(cards_in, rows, fixed_four=False):
    """Cards of (name, weight text, day change, metrics): right of the line is a gain, left is a fall."""
    # one scale for every card, so bar lengths can be compared
    scale = max([abs(c[3][k]) for c in cards_in for _, k in rows if c[3][k] is not None] + [0.5])

    def _colour(v):
        return "#4B5563" if v is None or round(v, 2) == 0 else ("#15803D" if v > 0 else "#B91C1C")

    cards = []
    for name, weight_text, chg, m in cards_in:
        body = ""
        for label, key in rows:
            v = m[key]
            bar = ""
            if v is not None:
                side = "left:50%;" if v >= 0 else "right:50%;"
                bar = (f'<span style="position:absolute;top:0;bottom:0;{side}width:{abs(v) / scale * 50:.1f}%;'
                       f'min-width:1px;background:{_colour(v)};"></span>')
            mark = "*" if key in m["forming"] else ""
            body += (
                '<div style="display:grid;grid-template-columns:72px 1fr 56px;align-items:center;gap:8px;'
                f'font-size:13px;line-height:24px;"><span style="color:#4B5563;">{label}</span>'
                f'<span style="position:relative;height:13px;">{bar}</span>'
                f'<span style="text-align:right;font-weight:600;color:{_colour(v)};">{_signed(v)}{mark}</span></div>'
            )
        weight = "" if not weight_text else (
            f' <span style="font-size:12px;font-weight:600;color:#6B7280;">({weight_text})</span>')
        cards.append(
            '<div style="background:#FFFFFF;border:1px solid #D1D5DB;border-top:4px solid #D1D5DB;'
            'border-radius:10px;padding:14px;color:#111827;">'
            f'<div style="font-size:15px;font-weight:800;">{name}{weight}</div>'
            f'<div style="font-size:28px;font-weight:900;margin:6px 0 10px;color:{_colour(chg)};">'
            f'{_signed(chg)}%</div>{body}</div>'
        )
    columns = ("repeat(4,minmax(0,1fr))" if fixed_four
               else "repeat(auto-fill,minmax(max(230px,calc(25% - 12px)),1fr))")
    min_width = "900px" if fixed_four else "0"
    return ('<div style="color:#6B7280;font-size:13px;margin-bottom:10px;">Right of the line is a gain, '
            'left is a fall. All values in %. * = window still forming.</div>'
            f'<div style="overflow-x:auto;"><div style="display:grid;grid-template-columns:{columns};min-width:{min_width};'
            f'gap:12px;margin-bottom:6px;">{"".join(cards)}</div></div>')


# India VIX monitor
VIX_THRESHOLD_PCT = 1.5
VIX_STATE = {"ltp": None, "live_pct": None, "alerts": [], "checked_at": None}
VIX_LOCK = threading.Lock()


def evaluate_vix(df, now_ist):
    """
    Change between consecutive 15-min closes. Returns the latest value, the running
    candle's move, and every move above the threshold in the latest session.
    """
    df = _to_15m(df)
    if len(df) < 2:
        return None
    pct = df["close"].pct_change() * 100
    session = df.index[-1].date()
    alerts = [
        (ts.strftime("%H:%M"), float(p), float(df["close"][ts]),
         ts + pd.Timedelta(minutes=15) > now_ist)
        for ts, p in pct.items()
        if ts.date() == session and abs(p) > VIX_THRESHOLD_PCT
    ]
    return {"ltp": float(df["close"].iloc[-1]), "live_pct": float(pct.iloc[-1]), "alerts": alerts}


def _vix_monitor_loop():
    while True:
        try:
            now_ist = datetime.now(IST)
            result = evaluate_vix(fetch_candles.__wrapped__("^INDIAVIX", "15m", "5d"), now_ist)
            if result:
                with VIX_LOCK:
                    VIX_STATE.update(result, checked_at=now_ist.strftime("%H:%M:%S"))
        except Exception:
            pass
        time.sleep(60)


@st.cache_resource
def start_vix_monitor():
    threading.Thread(target=_vix_monitor_loop, name="India_VIX_Monitor", daemon=True).start()
    return True


def render_vix_line():
    with VIX_LOCK:
        state = dict(VIX_STATE)
    if state["ltp"] is None:
        return
    alerts = state["alerts"]
    if alerts:
        at, pct, level, running = alerts[-1]
        colour, back = ("#B91C1C", "#FEE2E2") if pct > 0 else ("#15803D", "#DCFCE7")
        text = (f"⚠️ INDIA VIX {'▲' if pct > 0 else '▼'} {pct:+.2f}% in the {at} 15-min candle"
                f"{' (still forming)' if running else ''} at {level:,.2f} | "
                f"Latest {state['ltp']:,.2f} | {len(alerts)} alert(s) this session")
    else:
        colour, back = "#374151", "#F3F4F6"
        text = (f"India VIX {state['ltp']:,.2f} | current 15-min change {state['live_pct']:+.2f}% "
                f"| no move above {VIX_THRESHOLD_PCT}% this session")
    st.markdown(
        f'<div style="background:{back};border-left:5px solid {colour};color:{colour};border-radius:6px;'
        f'padding:8px 14px;margin-bottom:8px;font-weight:800;">{text} '
        f'<span style="font-weight:500;">(checked {state["checked_at"]})</span></div>',
        unsafe_allow_html=True,
    )


# Classic (regular) RSI divergence on 4-hour candles
DIV_COMMODITIES = [  # (name, Yahoo proxy: international futures in USD)
    ("GOLDM", "GC=F"), ("SILVERM", "SI=F"), ("CRUDE OIL", "CL=F"), ("NATURAL GAS", "NG=F"),
]
# Used only if the live F&O list cannot be downloaded (partial list).
FNO_FALLBACK = sorted(set(ADV_DEC_INDEX_MAP["NIFTY 50"]["constituents"]) - {"TATAMOTORS"})


@st.cache_data(ttl=21600, show_spinner=False)
def fetch_fno_symbols():
    """NSE stock futures underlyings from Dhan's public scrip master."""
    try:
        res = requests.get("https://images.dhan.co/api-data/api-scrip-master.csv", timeout=30)
        res.raise_for_status()
        symbols = {
            str(row.get("SEM_TRADING_SYMBOL", "")).rsplit("-", 2)[0].upper()
            for row in csv.DictReader(io.StringIO(res.text))
            if row.get("SEM_EXM_EXCH_ID") == "NSE" and row.get("SEM_INSTRUMENT_NAME") == "FUTSTK"
        }
        symbols = sorted(s for s in symbols if s and "NSETEST" not in s)
        if symbols:
            return symbols, True
    except Exception:
        pass
    return FNO_FALLBACK, False


def to_htf(df, open_time, close_time, now_ist, hours=4):
    """Completed N-hour candles anchored at the session open (NSE: 09:15 and 13:15)."""
    if df.empty:
        return df
    df = df[(df.index.time >= open_time) & (df.index.time < close_time)]
    if df.empty:
        return df
    opens = df.index.normalize() + pd.Timedelta(hours=open_time.hour, minutes=open_time.minute)
    starts = opens + ((df.index - opens) // pd.Timedelta(hours=hours)) * pd.Timedelta(hours=hours)
    bars = df.groupby(starts).agg({"high": "max", "low": "min", "close": "last"})
    closes = bars.index.normalize() + pd.Timedelta(hours=close_time.hour, minutes=close_time.minute)
    ends = np.minimum(bars.index + pd.Timedelta(hours=hours), closes)
    return bars[ends <= now_ist]


def wilder_rsi(close, length=14):
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / length, adjust=False, min_periods=length).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / length, adjust=False, min_periods=length).mean()
    return 100 - 100 / (1 + gain / loss)


def detect_rsi_divergence(bars, pivot=2, recent=8, min_gap=2, max_gap=10):
    """
    Classic divergence between two swing points at most `max_gap` candles apart and not on
    adjacent candles (gap >= `min_gap`).
    Bearish: price makes a higher high while RSI makes a lower high.
    Bullish: price makes a lower low while RSI makes a higher low.
    The newer swing must be one of the last `recent` candles.
    """
    if len(bars) < 30:
        return None
    rsi = wilder_rsi(bars["close"]).to_numpy()
    found = []
    for label, column, sign in (("Bullish Div", "low", -1), ("Bearish Div", "high", 1)):
        price = bars[column].to_numpy() * sign  # both cases become "find peaks"
        peaks = [
            i for i in range(pivot, len(price) - pivot)
            if price[i] > price[i - pivot:i].max() and price[i] >= price[i + 1:i + pivot + 1].max()
        ]
        hit = None
        for b in reversed(peaks):
            if len(price) - 1 - b > recent:
                break
            for a in reversed([x for x in peaks if x < b]):
                gap = b - a
                if gap > max_gap:
                    break
                if gap >= min_gap and price[b] > price[a] and rsi[b] * sign < rsi[a] * sign:
                    hit = b
                    break
            if hit is not None:
                break
        if hit is not None:
            found.append((hit, label))
    if not found:
        return None
    b, label = max(found)
    return label, bars.index[b]


@st.cache_data(ttl=300, show_spinner="Scanning F&O stocks and commodities for RSI divergence...")
def scan_rsi_divergence(tf_hours=4):
    now_ist = datetime.now(IST)
    symbols, live_list = fetch_fno_symbols()
    jobs = [(name, ticker, dtime(9, 0), dtime(23, 30)) for name, ticker in DIV_COMMODITIES]
    jobs += [(s, f"{s}.NS", dtime(9, 15), dtime(15, 30)) for s in symbols]

    def _scan(job):
        name, ticker, open_time, close_time = job
        try:
            df = fetch_candles.__wrapped__(ticker, "60m", "6mo")
            if df.empty:
                return name, False, None
            return name, True, detect_rsi_divergence(to_htf(df, open_time, close_time, now_ist, tf_hours))
        except Exception:
            return name, False, None

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_scan, jobs))
    hits = sorted((r for r in results if r[2]), key=lambda r: r[2][1], reverse=True)
    rows = [
        {"Stock": name, "Divergence": div[0], "Date & Time (IST)": div[1].strftime("%d-%b-%Y %H:%M")}
        for name, _, div in hits
    ]
    return {
        "rows": rows, "scanned": sum(ok for _, ok, _ in results), "total": len(jobs),
        "live_list": live_list, "at": now_ist.strftime("%H:%M"),
    }


def render_divergence_table():
    st.markdown("### 🔀 Classic RSI Divergence — F&O Stocks & Commodities")
    tf_label = st.selectbox("Divergence timeframe", ["4 Hour", "1 Hour"], index=0, key="div_timeframe")
    tf_hours = 4 if tf_label == "4 Hour" else 1
    scan = scan_rsi_divergence(tf_hours)
    if scan["rows"]:
        df_div = pd.DataFrame(scan["rows"])
        styler = _apply_styler_map(
            df_div.style,
            lambda v: "color:#15803D;background-color:#DCFCE7;font-weight:800;" if str(v).startswith("Bull")
            else "color:#B91C1C;background-color:#FEE2E2;font-weight:800;",
            subset=["Divergence"],
        )
        st.dataframe(styler, width="stretch", hide_index=True)
    elif scan["scanned"]:
        st.info(f"No regular RSI divergence on completed {tf_label.lower()} candles right now.")
    else:
        st.warning("Could not fetch candle data for the divergence scan.")
    note = "" if scan["live_list"] else " Live F&O list unavailable, so only NIFTY 50 stocks were scanned."
    st.caption(
        f"Scanned {scan['scanned']}/{scan['total']} symbols at {scan['at']} IST. "
        f"Swing points are at most 10 candles apart and never adjacent. Date & Time is the start of the {tf_label.lower()} candle that made the latest swing high/low. "
        "Commodities use COMEX/NYMEX futures as a proxy for MCX." + note
    )


# F&O top gainers / losers scorecard
SCORE_CRITERIA = ["Price", "Vol", "VWAP", "9-EMA", "PDH/L"]
SCORE_COLOURS = {  # strong, faded, header, opposite
    "gain": ("#16A34A", "#BBF7D0", "#15803D", "#DC2626"),
    "lose": ("#DC2626", "#FECACA", "#B91C1C", "#16A34A"),
}


@st.cache_data(ttl=30, show_spinner=False)
def fetch_fno_movers():
    """(symbol, % change vs previous close, ltp) for every F&O stock. NSE first, Yahoo as fallback."""
    rows = []
    try:
        sess = _get_nse_session()
        url = "https://www.nseindia.com/api/equity-stockIndices?index=SECURITIES%20IN%20F%26O"
        res = sess.get(url, timeout=8)
        if res.status_code in (401, 403):
            sess = _get_nse_session(force_refresh=True)
            res = sess.get(url, timeout=8)
        if res.status_code == 200:
            for it in res.json().get("data", []):
                sym = str(it.get("symbol", "")).upper()
                ltp = float(it.get("lastPrice") or 0)
                if sym and " " not in sym and not sym.startswith("NIFTY") and ltp > 0:
                    rows.append((sym, float(it.get("pChange") or 0), ltp))
    except Exception:
        rows = []
    if len(rows) >= 20:
        return rows, "NSE"

    def _yahoo(sym):
        df = _to_15m(fetch_candles(f"{sym}.NS", "15m", "5d"))
        if df.empty:
            return None
        session = df.index[-1].date()
        prev = df[df.index.date < session]
        if prev.empty:
            return None
        ltp = float(df["close"].iloc[-1])
        prev_close = float(prev["close"].iloc[-1])
        return sym, (ltp / prev_close - 1) * 100, ltp

    with ThreadPoolExecutor(max_workers=8) as pool:
        rows = [r for r in pool.map(_yahoo, fetch_fno_symbols()[0]) if r]
    return rows, "Yahoo Finance"


def evaluate_scorecard(df, side, now_ist):
    """
    Score one stock on Price / Vol / VWAP / 9-EMA / PDH-L for a gainer ('gain') or loser ('lose').
    Each criterion is pass, fail or pending (waiting for a candle). Price also returns three
    sub-dots: 1st candle, 2nd candle, 2nd close vs 1st close ('ok' / 'bad' / 'na').
    """
    gain = side == "gain"
    res = {name: {"state": "pending", "why": ""} for name in SCORE_CRITERIA}
    sub = ["na", "na", "na"]
    df = _to_15m(df)
    if df.empty:
        return {"res": res, "sub": sub, "ltp": None}
    session = df.index[-1].date()
    day = df[df.index.date == session]
    live = session == now_ist.date()
    ltp = float(df["close"].iloc[-1])
    colour = "green" if gain else "red"
    direction = "above" if gain else "below"

    def candle(hour, minute):
        row = day[day.index.time == dtime(hour, minute)]
        if row.empty:
            return None
        if live and row.index[0] + pd.Timedelta(minutes=15) > now_ist:
            return None  # still forming
        return row.iloc[0]

    c1, c2 = candle(9, 15), candle(9, 30)

    # 1. Price
    why = []
    if c1 is not None:
        good = c1["close"] > c1["open"] if gain else c1["close"] < c1["open"]
        sub[0] = "ok" if good else "bad"
        if not good:
            why.append(f"1st 15m candle not {colour}")
    if c2 is not None:
        good = c2["close"] > c2["open"] if gain else c2["close"] < c2["open"]
        sub[1] = "ok" if good else "bad"
        if not good:
            why.append(f"2nd 15m candle not {colour}")
    if c1 is not None and c2 is not None:
        good = c2["close"] > c1["close"] if gain else c2["close"] < c1["close"]
        sub[2] = "ok" if good else "bad"
        if not good:
            why.append(f"2nd close not {direction} 1st close")
    if "bad" in sub:
        res["Price"] = {"state": "fail", "why": "Price: " + "; ".join(why)}
    elif "na" not in sub:
        res["Price"]["state"] = "pass"
    else:
        res["Price"]["why"] = "Price: waiting for 2nd 15m candle"

    # 2. Volume
    if c1 is None or c2 is None:
        res["Vol"]["why"] = "Vol: waiting for 2nd 15m candle"
    elif c2["volume"] > c1["volume"]:
        res["Vol"]["state"] = "pass"
    else:
        res["Vol"] = {"state": "fail", "why": (
            f"Vol: 2nd 15m volume {c2['volume'] / 1e5:.2f}L not higher than 1st {c1['volume'] / 1e5:.2f}L")}

    # 3. VWAP (session, 15m)
    volume = day["volume"].sum()
    if volume > 0:
        vwap = float((((day["high"] + day["low"] + day["close"]) / 3) * day["volume"]).sum() / volume)
        if (ltp > vwap) if gain else (ltp < vwap):
            res["VWAP"]["state"] = "pass"
        else:
            res["VWAP"] = {"state": "fail", "why": f"VWAP: price {ltp:,.2f} not {direction} VWAP {vwap:,.2f}"}
    else:
        res["VWAP"] = {"state": "fail", "why": "VWAP: volume data unavailable"}

    # 4. 9-EMA (15m closes)
    ema = float(df["close"].ewm(span=9, adjust=False).mean().iloc[-1])
    if (ltp > ema) if gain else (ltp < ema):
        res["9-EMA"]["state"] = "pass"
    else:
        res["9-EMA"] = {"state": "fail", "why": f"9-EMA: price {ltp:,.2f} not {direction} 9-EMA {ema:,.2f}"}

    # 5. Previous day high / low
    prev = df[df.index.date < session]
    if prev.empty:
        res["PDH/L"] = {"state": "fail", "why": "PDH/L: previous day data unavailable"}
    else:
        level = float(prev["high"].max() if gain else prev["low"].min())
        name = "PDH" if gain else "PDL"
        if (ltp > level) if gain else (ltp < level):
            res["PDH/L"]["state"] = "pass"
        else:
            res["PDH/L"] = {"state": "fail", "why": f"{name}: price {ltp:,.2f} not {direction} {name} {level:,.2f}"}
    return {"res": res, "sub": sub, "ltp": ltp}


def scorecard_card_html(sym, pct, ltp, card, side):
    from html import escape
    strong, faded, header, opposite = SCORE_COLOURS[side]
    res, sub = card["res"], card["sub"]
    score = sum(r["state"] == "pass" for r in res.values())

    def mini(state):
        colour = {"ok": strong, "bad": opposite}.get(state, "#D1D5DB")
        return f'<span style="display:inline-block;width:9px;height:9px;border-radius:50%;background:{colour};margin:0 1px;"></span>'

    cols = []
    for name in SCORE_CRITERIA:
        r = res[name]
        if r["state"] == "pass":
            dot = (f"background:{strong};border:2px solid {header};box-shadow:0 0 7px {strong};")
        elif r["state"] == "fail":
            dot = f"background:{faded};border:2px solid {faded};opacity:0.6;"
        else:
            dot = "background:#E5E7EB;border:2px dashed #9CA3AF;"
        top = "".join(mini(x) for x in sub) if name == "Price" else "&nbsp;"
        cols.append(
            f'<div style="display:inline-block;width:19%;text-align:center;vertical-align:top;" title="{escape(r["why"])}">'
            f'<div style="height:11px;line-height:11px;">{top}</div>'
            f'<span style="display:inline-block;width:20px;height:20px;border-radius:50%;{dot}"></span>'
            f'<div style="font-size:9px;font-weight:700;color:#374151;">{name}</div></div>'
        )

    notes = []
    for name in SCORE_CRITERIA:
        r = res[name]
        if r["state"] == "fail":
            notes.append(f'<div style="color:#991B1B;">✗ {escape(r["why"])}</div>')
        elif r["state"] == "pending":
            notes.append(f'<div style="color:#92400E;">⏳ {escape(r["why"])}</div>')
    if not notes:
        notes = ['<div style="color:#166534;font-weight:700;">✓ All 5 criteria met</div>']

    price = f"₹{ltp:,.2f}" if ltp else "--"
    return (
        '<div style="background:#FFFFFF;color:#111827;border:1px solid #D1D5DB;border-radius:8px;overflow:hidden;">'
        f'<div style="background:{header};color:#FFFFFF;padding:6px 8px;font-weight:900;font-size:15px;">'
        f'{escape(sym)} <span style="font-size:12px;font-weight:700;">{pct:+.2f}% · {price}</span></div>'
        f'<div style="padding:6px 4px 2px;white-space:nowrap;">{"".join(cols)}</div>'
        f'<div style="text-align:center;font-size:11px;font-weight:800;color:{header};">{score}/5</div>'
        f'<div style="padding:4px 8px 8px;font-size:11px;line-height:1.35;">{"".join(notes)}</div></div>'
    )


# Relative strength (sector vs Nifty 50) and stock screen
def _rs_s(label, ticker, stocks, nse=None):
    return label, (ticker, nse or label.upper(), stocks.split())


RS_SECTORS = dict([
    _rs_s("Nifty Bank", "^NSEBANK", "HDFCBANK ICICIBANK SBIN KOTAKBANK AXISBANK INDUSINDBK BANKBARODA PNB CANBK AUBANK FEDERALBNK IDFCFIRSTB"),
    _rs_s("FinNifty", "NIFTY_FIN_SERVICE.NS", "HDFCBANK ICICIBANK BAJFINANCE KOTAKBANK SBIN AXISBANK BAJAJFINSV SBILIFE HDFCLIFE SHRIRAMFIN CHOLAFIN PFC RECLTD MUTHOOTFIN", "NIFTY FINANCIAL SERVICES"),
    _rs_s("Nifty IT", "^CNXIT", "TCS INFY HCLTECH WIPRO TECHM PERSISTENT COFORGE MPHASIS OFSS"),
    _rs_s("Nifty Auto", "^CNXAUTO", "MARUTI M&M TATAMOTORS BAJAJ-AUTO EICHERMOT HEROMOTOCO TVSMOTOR ASHOKLEY BHARATFORG BOSCHLTD MOTHERSON"),
    _rs_s("Nifty FMCG", "^CNXFMCG", "HINDUNILVR ITC NESTLEIND BRITANNIA TATACONSUM DABUR GODREJCP MARICO COLPAL VBL"),
    _rs_s("Nifty Pharma", "^CNXPHARMA", "SUNPHARMA CIPLA DRREDDY DIVISLAB LUPIN AUROPHARMA TORNTPHARM ZYDUSLIFE ALKEM BIOCON"),
    _rs_s("Nifty Metal", "^CNXMETAL", "TATASTEEL JSWSTEEL HINDALCO VEDL JINDALSTEL NMDC SAIL NATIONALUM HINDZINC APLAPOLLO"),
    _rs_s("Nifty Realty", "^CNXREALTY", "DLF GODREJPROP OBEROIRLTY PRESTIGE PHOENIXLTD LODHA BRIGADE SOBHA"),
    _rs_s("Nifty Media", "^CNXMEDIA", "ZEEL SUNTV PVRINOX NETWORK18 SAREGAMA NAZARA"),
    _rs_s("Nifty PSU Bank", "^CNXPSUBANK", "SBIN BANKBARODA PNB CANBK UNIONBANK INDIANB BANKINDIA MAHABANK"),
    _rs_s("Nifty Private Bank", "NIFTY_PVT_BANK.NS", "HDFCBANK ICICIBANK KOTAKBANK AXISBANK INDUSINDBK FEDERALBNK IDFCFIRSTB YESBANK RBLBANK BANDHANBNK"),
    _rs_s("Nifty Energy", "^CNXENERGY", "RELIANCE NTPC POWERGRID ONGC COALINDIA BPCL IOC GAIL TATAPOWER ADANIGREEN"),
    _rs_s("Nifty Oil & Gas", "NIFTY_OIL_AND_GAS.NS", "RELIANCE ONGC IOC BPCL GAIL HINDPETRO OIL PETRONET IGL MGL"),
    _rs_s("Nifty Healthcare", "NIFTY_HEALTHCARE.NS", "SUNPHARMA DIVISLAB CIPLA DRREDDY APOLLOHOSP MAXHEALTH LUPIN FORTIS TORNTPHARM", "NIFTY HEALTHCARE INDEX"),
    _rs_s("Nifty Consumer Durables", "NIFTY_CONSR_DURBL.NS", "TITAN DIXON HAVELLS VOLTAS BLUESTARCO CROMPTON KALYANKJIL AMBER"),
])
RS_TFS = ["15 Min", "30 Min", "60 Min", "Daily", "Weekly"]


@st.cache_data(ttl=600, show_spinner=False)
def _rs_long_candles(ticker, interval, period):
    return fetch_candles(ticker, interval, period)


def _rs_done_15m(ticker):
    df = _to_15m(fetch_candles(ticker, "15m", "1mo"))
    return df if df.empty else df[df.index + pd.Timedelta(minutes=15) <= datetime.now(IST)]


def _rs_returns(ticker):
    m15 = _rs_done_15m(ticker)
    day = _rs_long_candles(ticker, "1d", "1y")
    if len(m15) < 5 or len(day) < 10:
        return None
    last = float(m15["close"].iloc[-1])
    out = {tf: last / float(m15["close"].iloc[-1 - n]) - 1 for tf, n in zip(RS_TFS, (1, 2, 4))}
    today = m15.index[-1].date()
    before = day[day.index.date < today]
    week = before[before.index.date < today - timedelta(days=today.weekday())]
    if before.empty or week.empty:
        return None
    out["Daily"] = last / float(before["close"].iloc[-1]) - 1
    out["Weekly"] = last / float(week["close"].iloc[-1]) - 1
    return out


@st.cache_data(ttl=180, show_spinner=False)
def fetch_rs_table():
    """Ratio (1 + sector return) / (1 + Nifty return), ranked strongest first."""
    nifty = _rs_returns("^NSEI")
    if not nifty:
        return pd.DataFrame()
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda s: _rs_returns(s[0]), RS_SECTORS.values()))
    rows = []
    for name, ret in zip(RS_SECTORS, results):
        if ret:
            ratios = {tf: (1 + ret[tf]) / (1 + nifty[tf]) for tf in RS_TFS}
            rows.append({"Sector": name, **ratios,
                         "Beats Nifty": sum(v > 1 for v in ratios.values()),
                         "Average": sum(ratios.values()) / len(ratios)})
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame(rows).sort_values(["Beats Nifty", "Average"], ascending=False).reset_index(drop=True)


def _rs_constituents(name):
    _, nse_name, fallback = RS_SECTORS[name]
    try:
        res = _get_nse_session().get(
            f"https://www.nseindia.com/api/equity-stockIndices?index={requests.utils.quote(nse_name)}", timeout=8)
        res.raise_for_status()
        codes = [r["symbol"] for r in res.json()["data"] if not r["symbol"].upper().startswith("NIFTY")]
        if codes:
            return codes
    except Exception:
        pass
    return fallback


def evaluate_rs_stock(code, bullish):
    ticker = f"{YF_ALIAS.get(code, code)}.NS"
    m15 = _rs_done_15m(ticker)
    daily = _rs_long_candles(ticker, "1d", "1y")
    weekly = _rs_long_candles(ticker, "1wk", "5y")
    if len(m15) < 50 or len(daily) < 50 or len(weekly) < 50:
        return None
    side = 1 if bullish else -1
    ltp = float(m15["close"].iloc[-1])
    frames = [m15["close"]]
    frames += [m15["close"].resample(rule, offset="15min").last().dropna() for rule in ("30min", "60min")]
    frames += [daily["close"], weekly["close"]]
    ema_ok = sum(
        all(side * (ltp - float(c.ewm(span=n, adjust=False).mean().iloc[-1])) > 0 for n in (20, 50))
        for c in frames)
    today = m15.index[-1].date()
    session = m15[m15.index.date == today]
    prev = daily[daily.index.date < today].iloc[-1]
    pd_break = ltp > prev["high"] if bullish else ltp < prev["low"]
    # consolidation: the 12 candles before the latest one stayed within 1.5%
    box = m15.iloc[-13:-1]
    high, low = box["high"].max(), box["low"].min()
    range_break = (high - low) / low <= 0.015 and (ltp > high if bullish else ltp < low)
    volume = session["volume"].sum()
    vwap = ((session[["high", "low", "close"]].mean(axis=1) * session["volume"]).sum() / volume) if volume else None
    vwap_ok = vwap is not None and side * (ltp - vwap) > 0
    breakout = bool(pd_break or range_break)
    met = (ema_ok == 5) + breakout + vwap_ok
    word = "BULLISH" if bullish else "BEARISH"
    signal = f"{'🟢' if bullish else '🔴'} {word}" if met == 3 else ("🟡 Watch" if met == 2 else "-")
    broke = " + ".join(t for t, ok in (("PDH" if bullish else "PDL", pd_break), ("Range", range_break)) if ok)
    return {"Stock": code, "LTP": round(ltp, 2), "EMA 20/50 (of 5 TF)": f"{ema_ok}/5",
            "Breakout": broke or "No", "15m VWAP": "✅" if vwap_ok else "❌", "Signal": signal,
            "_rank": met * 10 + ema_ok}


@st.cache_data(ttl=180, show_spinner=False)
def fetch_rs_stocks(name, bullish):
    with ThreadPoolExecutor(max_workers=8) as pool:
        rows = [r for r in pool.map(lambda c: evaluate_rs_stock(c, bullish), _rs_constituents(name)) if r]
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame(rows).sort_values("_rank", ascending=False).drop(columns="_rank")


def _rs_style(df):
    return (df.style.format({tf: "{:.4f}" for tf in RS_TFS + ["Average"]})
            .map(lambda v: "background-color:#DCFCE7;color:#15803D;font-weight:800" if v > 1
                 else "background-color:#FEE2E2;color:#B91C1C;font-weight:800", subset=RS_TFS + ["Average"]))


def render_rs_section():
    """Draw the RS tables and return them as text for the copy snapshot."""
    st.markdown("### 💪 RS (Relative Strength) — Sector vs Nifty 50")
    table = fetch_rs_table()
    if table.empty:
        st.warning("Could not fetch sector data right now.")
        return "RS: unavailable"
    n = min(3, len(table) // 2)
    top, bottom = table.head(n), table.tail(n).iloc[::-1]
    text = []
    for title, part in (("🟢 Strongest 3 sectors", top), ("🔴 Weakest 3 sectors", bottom)):
        st.markdown(f"**{title}**")
        st.dataframe(_rs_style(part), hide_index=True, width="stretch")
        text.append(f"RS {title}\n{part.round(4).to_string(index=False)}")
    with st.expander("Show all sectors"):
        st.dataframe(_rs_style(table), hide_index=True, width="stretch")
    st.caption("Ratio = (1 + sector % change) / (1 + Nifty % change). Above 1 beats Nifty. 15/30/60 Min use completed "
               "candles; Daily is vs previous close; Weekly is vs last week's close. Ranked by timeframes beating "
               "Nifty, then average ratio.")

    for bullish, part in ((True, top.head(2)), (False, bottom.head(2))):
        st.markdown(f"#### {'🟢 Bullish' if bullish else '🔴 Bearish'} stock screen")
        for _, row in part.iterrows():
            name, beats = row["Sector"], int(row["Beats Nifty"])
            aligned = beats if bullish else len(RS_TFS) - beats
            st.markdown(f"**{name}** — {'beats' if bullish else 'lags'} Nifty on {aligned}/5 timeframes")
            stocks = fetch_rs_stocks(name, bullish)
            if stocks.empty:
                st.info("Stock data not available.")
                continue
            st.dataframe(stocks, hide_index=True, width="stretch")
            picks = stocks[stocks["Signal"].str.contains("ISH")]["Stock"].tolist()
            text.append(f"{name} {'bullish' if bullish else 'bearish'} picks: {', '.join(picks) or 'none'}")
    st.caption("BULLISH / BEARISH needs all three: price above / below 20 and 50 EMA on all 5 timeframes; a previous "
               "day high / low break or a break of a 3-hour range (1.5% wide or less); and price above / below "
               "15m VWAP. Watch = two of three. This is a rule-based screen, not investment advice.")
    return "\n\n".join(text)


def render_fno_scorecards():
    st.markdown("### 🎯 F&O Top 5 Gainers & Losers — Scorecard")
    movers, source = fetch_fno_movers()
    gainers = sorted((m for m in movers if m[1] > 0), key=lambda m: m[1], reverse=True)[:5]
    losers = sorted((m for m in movers if m[1] < 0), key=lambda m: m[1])[:5]
    if not gainers and not losers:
        st.warning("Could not fetch F&O gainers/losers right now.")
        return
    now_ist = datetime.now(IST)
    picks = [(m, "gain") for m in gainers] + [(m, "lose") for m in losers]

    def _score(pick):
        (sym, pct, ltp), side = pick
        return evaluate_scorecard(fetch_candles(f"{sym}.NS", "15m", "5d"), side, now_ist)

    with ThreadPoolExecutor(max_workers=8) as pool:
        cards = list(pool.map(_score, picks))
    html_cards = {
        (side, sym): scorecard_card_html(sym, pct, card["ltp"] or ltp, card, side)
        for ((sym, pct, ltp), side), card in zip(picks, cards)
    }

    def cell(lst, side, idx):
        if idx >= len(lst):
            return '<td></td>'
        return f'<td style="vertical-align:top;">{html_cards[(side, lst[idx][0])]}</td>'

    head = lambda text, colour: (
        f'<th colspan="3" style="background:{colour};color:#FFFFFF;padding:8px;font-size:16px;'
        f'font-weight:900;border-radius:6px;">{text}</th>')
    body = "".join(
        "<tr>" + "".join(cell(gainers, "gain", r * 3 + c) for c in range(3))
        + "".join(cell(losers, "lose", r * 3 + c) for c in range(3)) + "</tr>"
        for r in range(2)
    )
    st.markdown(
        '<table style="width:100%;table-layout:fixed;border-collapse:separate;border-spacing:8px;border:none;">'
        f'<tr>{head("🟢 TOP 5 GAINERS", "#15803D")}{head("🔴 TOP 5 LOSERS", "#B91C1C")}</tr>{body}</table>',
        unsafe_allow_html=True,
    )
    st.caption(
        f"Ranked by % change vs previous close ({source}), all on 15-minute candles. Dots in order: Price, Vol, "
        "VWAP, 9-EMA, PDH/L. Bright = criterion met, faded = failed, grey = waiting for candle. The 3 small dots over "
        "Price are: 1st candle, 2nd candle, 2nd close vs 1st close (side colour = ok, opposite colour = not ok); "
        "all 3 must be ok. Hover a dot for details."
    )


# Index A/D history and 30-minute opening range table
YF_ALIAS = {"TATAMOTORS": "TMPV"}  # Tata Motors demerger: passenger-vehicle entity
AD_WINDOWS = (("First 15 Min", dtime(9, 30)), ("First 30 Min", dtime(9, 45)),
              ("First 60 Min", dtime(10, 15)), ("First 90 Min", dtime(10, 45)))
# rolling windows: the most recent N completed 15-min candles
AD_LAST_WINDOWS = (("Last 60 Min", 4), ("Last 30 Min", 2), ("Last 15 Min", 1))
AD_COLUMNS = [label for label, _ in AD_WINDOWS + AD_LAST_WINDOWS]
AD_ORDER = ["NIFTY 50", "BANKNIFTY", "MIDCPNIFTY", "FINNIFTY"]
AD_INDEX_YF = {
    "NIFTY 50": ["^NSEI"], "BANKNIFTY": ["^NSEBANK"],
    "MIDCPNIFTY": ["NIFTY_MID_SELECT.NS"], "FINNIFTY": ["NIFTY_FIN_SERVICE.NS"],
}
AD_ICONS = {"NIFTY 50": "📊", "BANKNIFTY": "🏦", "MIDCPNIFTY": "🗂️", "FINNIFTY": "💹"}
TABLE_BOX = ("background:#F4F8FD;border:1px solid #D6E2F1;border-radius:16px;padding:8px;"
             "box-shadow:0 2px 8px rgba(30,78,140,0.10);margin-bottom:8px;")
TABLE_HEAD = ("background:linear-gradient(180deg,#2A5FA5,#1E4E8C);color:#FFFFFF;padding:12px 6px;"
              "font-size:19px;font-weight:900;text-align:center;border-radius:10px;")


def _window_close(day, session, end, now_ist):
    """Close of the 15-min candle that ends at `end`, or None if that time has not been reached."""
    end_ts = pd.Timestamp(datetime.combine(session, end), tz=IST)
    if session == now_ist.date() and now_ist < end_ts:
        return None
    bar = day[day.index == end_ts - pd.Timedelta(minutes=15)]
    return None if bar.empty else float(bar["close"].iloc[0])


def _counts(changes):
    adv = sum(c > 0 for c in changes)
    dec = sum(c < 0 for c in changes)
    return adv, dec, len(changes) - adv - dec


@st.cache_data(ttl=120, show_spinner=False)
def fetch_ad_history():
    """
    At 09:45, 10:15 and 10:45: advances / declines / unchanged of each index's constituents and the
    index's own % change, both versus the previous close. Rebuilt from 15-minute candles.
    """
    now_ist = datetime.now(IST)
    codes = sorted({c for spec in ADV_DEC_INDEX_MAP.values() for c in spec["constituents"]})

    def _prepared(ticker):
        df = _to_15m(fetch_candles(ticker, "15m", "5d"))
        if df.empty:
            return None
        session = df.index[-1].date()
        prev = df[df.index.date < session]
        if prev.empty:
            return None
        return df[df.index.date == session], session, float(prev["close"].iloc[-1]), float(df["close"].iloc[-1])

    def _stock(code):
        prep = _prepared(f"{YF_ALIAS.get(code, code)}.NS")
        if not prep:
            return code, None
        day, session, prev_close, _ = prep
        out = {}
        for label, end in AD_WINDOWS:
            close = _window_close(day, session, end, now_ist)
            out[label] = None if close is None else close - prev_close
        for label, n_bars in AD_LAST_WINDOWS:
            out[label] = last_window_change(day, now_ist, n_bars)[0]
        return code, out

    def _index(idx):
        for ticker in AD_INDEX_YF[idx]:
            prep = _prepared(ticker)
            if prep:
                day, session, prev_close, last = prep
                out = {}
                for label, end in AD_WINDOWS:
                    close = _window_close(day, session, end, now_ist)
                    out[label] = None if close is None else (close / prev_close - 1) * 100
                for label, n_bars in AD_LAST_WINDOWS:
                    out[label] = last_window_change(day, now_ist, n_bars)[0]
                out["live"] = (last / prev_close - 1) * 100
                return idx, out, session
        return idx, {}, None

    with ThreadPoolExecutor(max_workers=12) as pool:
        stock_snaps = dict(pool.map(_stock, codes))
        index_snaps = {idx: (out, session) for idx, out, session in pool.map(_index, AD_ORDER)}
    data = {}
    for idx, spec in ADV_DEC_INDEX_MAP.items():
        data[idx] = {}
        for label in AD_COLUMNS:
            changes = [stock_snaps[c][label] for c in spec["constituents"]
                       if stock_snaps.get(c) and stock_snaps[c][label] is not None]
            data[idx][label] = {
                "counts": _counts(changes) if changes else None,
                "pct": index_snaps.get(idx, ({}, None))[0].get(label),
            }
    sessions = [v[1] for v in index_snaps.values() if v[1]]
    return {
        "data": data, "session": max(sessions) if sessions else None,
        "live_pct": {idx: v[0].get("live") for idx, v in index_snaps.items()},
    }


@st.cache_data(ttl=30, show_spinner=False)
def fetch_index_pct_map():
    """Live index % change from NSE allIndices."""
    nse_map = _fetch_nse_all_indices()
    out = {}
    for idx, spec in ADV_DEC_INDEX_MAP.items():
        for name in spec["nse_names"]:
            hit = nse_map.get(name.upper())
            if hit and hit.get("percentChange") is not None:
                out[idx] = float(hit["percentChange"])
                break
    return out


def _ad_cell(counts, pct, bias=None, pcr=None):
    if counts is None and pct is None:
        return ('<td style="background:#F3F4F6;color:#6B7280;text-align:center;padding:16px 8px;'
                'font-size:18px;font-weight:900;border-radius:14px;border:1px solid #E5E7EB;">⏳ --</td>')
    if pct is None:
        pct_html, tone = '<span style="color:#6B7280;">--</span>', 0
    else:
        tone = 1 if pct > 0 else (-1 if pct < 0 else 0)
        arrow = "▲" if tone > 0 else ("▼" if tone < 0 else "●")
        col = "#15803D" if tone > 0 else ("#B91C1C" if tone < 0 else "#4B5563")
        pct_html = f'<span style="color:{col};">{arrow} {pct:+.2f}%</span>'
    bg, border = {1: ("linear-gradient(180deg,#F0FDF4,#DCFCE7)", "#86EFAC"),
                  -1: ("linear-gradient(180deg,#FEF2F2,#FEE2E2)", "#FCA5A5"),
                  0: ("linear-gradient(180deg,#F9FAFB,#F3F4F6)", "#D1D5DB")}[tone]
    count_html = ""
    if counts:
        adv, dec, unch = counts
        count_html = (
            '<div style="font-size:13px;font-weight:900;margin-top:4px;">'
            f'<span style="color:#15803D;">▲{adv}</span> '
            f'<span style="color:#B91C1C;">▼{dec}</span> '
            f'<span style="color:#4B5563;">●{unch}</span></div>')
    if pcr is not None:
        value = pcr[0]
        tone_col = "#4B5563" if value is None or value == 1 else ("#15803D" if value > 1 else "#B91C1C")
        count_html += (f'<div style="font-size:13px;font-weight:900;margin-top:4px;color:{tone_col};">'
                       f'{_pcr_text(pcr)}</div>')
    pill = ""
    if bias:
        pbg = {"Bullish": "#15803D", "Bearish": "#B91C1C"}.get(bias, "#6B7280")
        sym = {"Bullish": "▲", "Bearish": "▼"}.get(bias, "●")
        pill = (f'<div style="margin-top:6px;"><span style="background:{pbg};color:#FFFFFF;padding:3px 6px;'
                f'border-radius:8px;font-size:13px;font-weight:900;">{sym} {bias}</span></div>')
    return (
        f'<td style="background:{bg};border:1px solid {border};border-radius:14px;text-align:center;padding:8px 2px;">'
        f'<div style="font-size:20px;font-weight:900;line-height:1.15;">{pct_html}</div>{count_html}{pill}</td>'
    )


def fetch_vix_ad_row():
    """India VIX level and % change vs previous close for each A/D table column."""
    now_ist = datetime.now(IST)
    out = {label: (None, None) for label in AD_COLUMNS + ["live"]}
    df = _to_15m(fetch_candles("^INDIAVIX", "15m", "5d"))
    if not df.empty:
        session = df.index[-1].date()
        day = df[df.index.date == session]
        prev = df[df.index.date < session]
        if not prev.empty:
            prev_close = float(prev["close"].iloc[-1])
            for label, end in AD_WINDOWS:
                close = _window_close(day, session, end, now_ist)
                if close is not None:
                    out[label] = (float(close), (close / prev_close - 1) * 100)
            done = day[day.index + pd.Timedelta(minutes=15) <= now_ist]
            for label, n_bars in AD_LAST_WINDOWS:
                pct = last_window_change(day, now_ist, n_bars)[0]
                if pct is not None:
                    out[label] = (float(done["close"].iloc[-1]), pct)
            last = float(df["close"].iloc[-1])
            out["live"] = (last, (last / prev_close - 1) * 100)
    hit = _fetch_nse_all_indices().get("INDIA VIX")
    if hit:
        try:
            out["live"] = (float(hit["last"]), float(hit["percentChange"]))
        except (KeyError, TypeError, ValueError):
            pass
    return out


def _vix_cell(value):
    level, pct = value
    if level is None:
        return _ad_cell(None, None)
    # Green when VIX rises, red when it falls
    colour, bg, border = (
        ("#15803D", "#DCFCE7", "#86EFAC") if pct > 0 else
        ("#B91C1C", "#FEE2E2", "#FCA5A5") if pct < 0 else
        ("#4B5563", "#F3F4F6", "#D1D5DB"))
    arrow = "▲" if pct > 0 else ("▼" if pct < 0 else "●")
    return (
        f'<td style="background:{bg};border:1px solid {border};border-radius:14px;text-align:center;padding:8px 2px;">'
        f'<div style="font-size:20px;font-weight:900;line-height:1.15;color:{colour};">{arrow} {pct:+.2f}%</div>'
        f'<div style="font-size:13px;font-weight:900;margin-top:4px;color:#111827;">{level:,.2f}</div></td>'
    )


DOT_SLOTS = 26  # 09:15, 09:30 ... 15:30
# light to dark: each further candle of the same colour moves one step darker
DOT_SHADES = {
    "green": ["#86EFAC", "#4ADE80", "#22C55E", "#15803D", "#0B4F26"],
    "red": ["#FCA5A5", "#F87171", "#EF4444", "#B91C1C", "#6B0F0F"],
    "flat": ["#9CA3AF"],
}


def candle_dots(day):
    """{candle start time: (kind, streak)} for one session's 15-min candles."""
    out, prev_kind, streak = {}, None, 0
    for start, c in day.iterrows():
        kind = "green" if c["close"] > c["open"] else ("red" if c["close"] < c["open"] else "flat")
        streak = streak + 1 if kind == prev_kind else 1
        out[start.time()] = (kind, streak)
        prev_kind = kind
    return out


VWAP_SIGNAL_MINUTES = 30      # candle size for the VWAP BUY / SELL / WAIT signal
VWAP_BAND_PCT = 0.05          # within this % of VWAP counts as "in between" (WAIT)
TREND_COLOURS = {"green": ("#15803D", "#DCFCE7"), "red": ("#B91C1C", "#FEE2E2"),
                 "yellow": ("#854D0E", "#FEF9C3")}


def _session_candles(df15, minutes):
    """Join 15-min candles into `minutes` candles that restart at 09:15 every day."""
    slot = (df15.index.hour * 60 + df15.index.minute - 555) // minutes
    start = df15.index.normalize() + pd.to_timedelta(555 + slot * minutes, unit="min")
    return df15.groupby(start).agg({"open": "first", "high": "max", "low": "min", "close": "last"})


def nifty_trend_data(df15, volume, now_ist):
    """7/30 EMA position on 3h and 45m, plus the VWAP signal and crossover warning."""
    df15 = df15[(df15.index.time >= dtime(9, 15)) & (df15.index.time < dtime(15, 30))]
    if df15.empty:
        return None
    price = float(df15["close"].iloc[-1])
    out = {"price": price, "ema": [], "signal": None}
    for label, minutes in (("3 hour", 180), ("45 min", 45)):
        close = _session_candles(df15, minutes)["close"]
        ema7, ema30 = (float(close.ewm(span=n, adjust=False).mean().iloc[-1]) for n in (7, 30))
        if price > max(ema7, ema30):
            status = ("Above both EMAs", "green")
        elif price < min(ema7, ema30):
            status = ("Below both EMAs", "red")
        else:
            status = ("In between EMAs", "yellow")
        out["ema"].append((label, ema7, ema30, status))

    # The index itself has no volume, so NIFTYBEES ETF volume is used as the weight
    session = df15.index[-1].date()
    day = df15[df15.index.date == session]
    vol = volume.reindex(day.index).fillna(0)
    typical = (day["high"] + day["low"] + day["close"]) / 3
    vwap = (typical * vol).cumsum() / vol.cumsum().replace(0, float("nan"))
    bars = _session_candles(day, VWAP_SIGNAL_MINUTES)
    step = timedelta(minutes=VWAP_SIGNAL_MINUTES)
    session_end = bars.index[0].replace(hour=15, minute=30)
    done = []  # (candle end, close, vwap at that close)
    for start, bar in bars.iterrows():
        end = min(start + step, session_end)
        level = vwap[(vwap.index >= start) & (vwap.index < start + step)].dropna()
        if end <= now_ist and not level.empty:
            done.append((end, float(bar["close"]), float(level.iloc[-1])))
    if not done:
        return out
    end, close, level = done[-1]
    gap = (close / level - 1) * 100
    if gap > VWAP_BAND_PCT:
        signal = ("BUY", "green")
    elif gap < -VWAP_BAND_PCT:
        signal = ("SELL", "red")
    else:
        signal = ("WAIT", "yellow")
    sides = [(e, c >= v) for e, c, v in done]
    switches = [(e, above) for (_, prev), (e, above) in zip(sides, sides[1:]) if above != prev]
    out.update(signal=signal, vwap=level, close=close, gap=gap, at=end,
               switch=switches[-1] if switches else None)
    return out


def get_nifty_trend():
    """(data, latest 15-min candle time) for the trend cards."""
    df15 = _to_15m(fetch_candles("^NSEI", "15m", "60d"))
    if df15.empty:
        return None, None
    bees = _to_15m(fetch_candles("NIFTYBEES.NS", "15m", "60d"))
    volume = bees["volume"] if not bees.empty else pd.Series(dtype=float)
    return nifty_trend_data(df15, volume, datetime.now(IST)), df15.index[-1]


def aligned_side(data):
    """'CE' to sell when all three are red, 'PE' when all three are green, else None."""
    if not data or not data["signal"]:
        return None
    spot, band = data["price"], data["vwap"] * VWAP_BAND_PCT / 100
    colours = [status[1] for _, _, _, status in data["ema"]]
    colours.append("green" if spot - data["vwap"] > band else ("red" if data["vwap"] - spot > band else "yellow"))
    return {"red": "CE", "green": "PE"}.get(colours[0]) if len(set(colours)) == 1 else None


def two_strikes_itm(spot, side, step=50):
    atm = int(spot / step + 0.5) * step
    return atm - 2 * step if side == "CE" else atm + 2 * step


def update_trend_trade(data):
    """Record the entry when the signals first align. Returns (trade, current price, side now)."""
    now = datetime.now(IST)
    today = now.strftime("%Y-%m-%d")
    side = aligned_side(data)
    with closing(sqlite3.connect(DB_FILE, timeout=15)) as conn, conn:
        conn.execute("CREATE TABLE IF NOT EXISTS trend_trade (date TEXT PRIMARY KEY, payload TEXT)")
        row = conn.execute("SELECT payload FROM trend_trade WHERE date=?", (today,)).fetchone()
    trade = json.loads(row[0]) if row else None
    live = is_market_open(now)[0] and dtime(9, 15) <= now.time() <= dtime(15, 30) and data["at"].date() == now.date() \
        if data and data["signal"] else False
    new_entry = live and side and (not trade or trade["side"] != side)
    if not (trade or new_entry):
        return None, None, side
    chain, _ = fetch_week_chain("NIFTY")
    if new_entry and chain:
        strike = two_strikes_itm(data["price"], side)
        price = chain["ltp"][side].get(float(strike), 0)
        if price > 0:
            trade = {"side": side, "strike": strike, "entry": price, "time": now.strftime("%H:%M"),
                     "expiry": chain["expiry"]}
            with closing(sqlite3.connect(DB_FILE, timeout=15)) as conn, conn:
                conn.execute("INSERT OR REPLACE INTO trend_trade VALUES (?,?)", (today, json.dumps(trade)))
    current = None
    if trade and chain and chain["expiry"] == trade["expiry"]:
        current = chain["ltp"][trade["side"]].get(float(trade["strike"])) or None
    return trade, current, side


def trend_trade_line(data):
    try:
        trade, current, side = update_trend_trade(data)
    except sqlite3.Error as e:
        return f"Trade line unavailable: {e}"
    if not trade:
        if side:
            return (f"Signals aligned: SELL {two_strikes_itm(data['price'], side)} {side}. "
                    "No entry recorded (market closed or option price unavailable).")
        return "No trade: the three signals are not aligned."
    text = (f"SELL NIFTY {trade['strike']} {trade['side']} ({trade['expiry']}) · "
            f"Entry ₹{trade['entry']:,.2f} at {trade['time']} · ")
    text += "Current price unavailable" if current is None else (
        f"Current ₹{current:,.2f} · P/L {trade['entry'] - current:+,.2f} points")
    return text + ("" if side == trade["side"] else " · ⚠️ signals no longer aligned")


def render_nifty_trend_table():
    st.markdown("#### 🚦 NIFTY 50 Trend & VWAP Signal")
    data, last_candle = get_nifty_trend()
    if not data:
        st.info("NIFTY 50 candles are unavailable right now.")
        return
    st.markdown(nifty_trend_cards_html(data), unsafe_allow_html=True)
    st.markdown(f'<div style="border:2px solid #1E4E8C;border-radius:10px;padding:10px 12px;margin:6px 0;'
                f'font-size:16px;font-weight:800;">{trend_trade_line(data)}</div>', unsafe_allow_html=True)
    st.caption(f"Latest 15-min candle starts {last_candle:%d-%b %H:%M} (Yahoo, may be delayed). "
               "VWAP is estimated using NIFTYBEES volume. The trade line is a paper record; no order is placed.")


def nifty_trend_cards_html(data):
    """Sideways-bar cards: a bar to the right means NIFTY spot is above that level."""
    spot = data["price"]
    groups = [(f"{label} EMA", [("7 EMA", e7), ("30 EMA", e30)], colour)
              for label, e7, e30, (_, colour) in data["ema"]]
    if data["signal"]:
        above = spot - data["vwap"]
        band = data["vwap"] * VWAP_BAND_PCT / 100
        colour = "green" if above > band else ("red" if above < -band else "yellow")
        groups.append((f"{VWAP_SIGNAL_MINUTES} min VWAP", [("VWAP", data["vwap"])], colour))

    def _gap(level):
        return (spot / level - 1) * 100

    scale = max([abs(_gap(v)) for _, levels, _ in groups for _, v in levels] + [0.5])
    tone = lambda up: "#15803D" if up else "#B91C1C"
    border = {"green": "#15803D", "red": "#B91C1C", "yellow": "#EAB308"}

    cards = ""
    for title, levels, colour in groups:
        body = ""
        for label, level in levels:
            gap, up = _gap(level), spot >= level
            side = "left:50%;" if up else "right:50%;"
            body += (
                '<div style="display:grid;grid-template-columns:56px 1fr 104px;align-items:center;gap:8px;'
                f'font-size:13px;line-height:26px;"><span style="color:#4B5563;">{label}</span>'
                f'<span style="position:relative;height:13px;"><span style="position:absolute;top:0;bottom:0;{side}'
                f'width:{abs(gap) / scale * 50:.1f}%;min-width:1px;background:{tone(up)};"></span></span>'
                f'<span style="text-align:right;font-weight:700;color:{tone(up)};">'
                f'{level:,.2f} {"▲" if up else "▼"}</span></div>'
            )
        main_label, main_level = levels[-1]
        main = _gap(main_level)
        cards += (
            f'<div style="background:#FFFFFF;border:1px solid #D1D5DB;border-top:6px solid {border[colour]};'
            'border-radius:10px;padding:14px;color:#111827;">'
            f'<div style="font-size:15px;font-weight:800;">{title}</div>'
            f'<div style="margin:6px 0 10px;"><span style="font-size:28px;font-weight:900;color:{tone(main >= 0)};">'
            f'{main:+.2f}%</span> <span style="font-size:12px;color:#6B7280;">vs {main_label}</span></div>{body}</div>'
        )

    warning = ""
    if data["signal"] and data["switch"]:
        when, above = data["switch"]
        move = "below to ABOVE" if above else "above to BELOW"
        text = f"NIFTY closed from {move} VWAP at {when:%H:%M}"
        if when == data["at"]:  # the latest completed candle is the one that switched
            bg = "#DCFCE7" if above else "#FEE2E2"
            warning = (f'<div style="border:3px solid {tone(above)};background:{bg};color:{tone(above)};'
                       f'border-radius:12px;padding:12px;margin:8px 0;font-size:18px;font-weight:900;">⚠️ WARNING: {text}</div>')
        else:
            warning = f'<div style="margin:6px 2px;color:#475569;">Last VWAP switch: {text}</div>'

    note = (f'<div style="color:#6B7280;font-size:13px;margin-bottom:10px;">NIFTY 50 spot <b>{spot:,.2f}</b>. '
            'Bar right of the line: spot is above the level. Card top: green above, red below, yellow in between.</div>')
    return (warning + note + '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));'
            f'gap:12px;margin-bottom:6px;">{cards}</div>')


def render_nifty_candle_dot():
    """One dot per Nifty 50 15-min candle of the latest session."""
    df = _to_15m(fetch_candles("^NSEI", "15m", "5d"))
    if df.empty:
        return
    session = df.index[-1].date()
    dots = candle_dots(df[df.index.date == session])
    now_ist = datetime.now(IST)
    first = datetime.combine(session, dtime(9, 15))
    points = []
    for r in fetch_historical_data("NIFTY", session.strftime("%Y-%m-%d"), expiry_type="current_week"):
        try:
            hh, mm = str(r["time"]).split(":")[:2]
            if float(r["pcr"]) > 0:
                points.append((int(hh) * 60 + int(mm), float(r["pcr"])))
        except (KeyError, TypeError, ValueError):
            continue
    cells, prev_pcr = "", None
    for i in range(DOT_SLOTS):
        at = first + timedelta(minutes=15 * i)
        hit = dots.get(at.time())
        tip = f"{at:%H:%M}: no candle"
        style = "background:transparent;border:2px dashed #CBD5E1;"
        if hit:
            kind, streak = hit
            shades = DOT_SHADES[kind]
            style = f"background:{shades[min(streak, len(shades)) - 1]};border:2px solid transparent;"
            forming = session == now_ist.date() and at + timedelta(minutes=15) > now_ist.replace(tzinfo=None)
            if forming:
                style = style.replace("solid transparent", "solid #111827")
            tip = f"{at:%H:%M}: {kind}, {streak} in a row" + (" (still forming)" if forming else "")
        pcr = None
        if at <= now_ist.replace(tzinfo=None):
            pcr = pcr_at(points, at.time(), tolerance=7)
        pcr_text, pcr_colour = "--", "#94A3B8"
        if pcr is not None:
            pcr_text, pcr_colour = f"{pcr:.2f}", "#475569"
            if prev_pcr is not None and round(pcr, 2) != round(prev_pcr, 2):
                up = pcr > prev_pcr
                pcr_text = ("\u25b2" if up else "\u25bc") + pcr_text
                pcr_colour = "#15803D" if up else "#B91C1C"
            prev_pcr = pcr
        cells += (
            f'<div title="{tip}" style="display:flex;flex-direction:column;align-items:center;gap:6px;min-width:0;">'
            f'<span style="width:100%;max-width:56px;aspect-ratio:1;border-radius:50%;box-sizing:border-box;{style}"></span>'
            f'<span style="font-size:12px;font-weight:700;color:#475569;white-space:nowrap;">{at:%H:%M}</span>'
            f'<span style="font-size:12px;font-weight:800;color:{pcr_colour};white-space:nowrap;">{pcr_text}</span></div>'
        )
    st.markdown(
        f'<div style="{TABLE_BOX}margin:6px 0 12px;padding:12px 14px;color:#111827;"><b>NIFTY 50 — 15-min candles, {session:%d-%b}</b>'
        f'<span style="font-size:12px;color:#6B7280;"> · PCR below each time (▲▼ vs previous reading)</span>'
        f'<div style="overflow-x:auto;"><div style="display:grid;grid-template-columns:repeat({DOT_SLOTS},minmax(0,1fr));'
        f'column-gap:6px;min-width:900px;margin-top:12px;">{cells}</div></div></div>',
        unsafe_allow_html=True)


PCR_SYMBOLS = {"NIFTY 50": "NIFTY", "BANKNIFTY": "BANKNIFTY",
               "MIDCPNIFTY": "MIDCPNIFTY", "FINNIFTY": "FINNIFTY"}


@st.cache_data(ttl=180, show_spinner=False)
def fetch_index_pcr():
    """Nearest-expiry PCR (total put OI / total call OI) for each A/D table index."""
    def _one(item):
        idx, sym = item
        try:
            m = fetch_multi_expiry_oi(sym).get("current_week") or {}
            return idx, (m.get("pcr") or None, m.get("expiry_date", ""))
        except Exception:
            return idx, (None, "")

    with ThreadPoolExecutor(max_workers=4) as pool:
        return dict(pool.map(_one, PCR_SYMBOLS.items()))


def pcr_at(points, hhmm, tolerance=10):
    """Saved PCR closest to clock time `hhmm` (within `tolerance` minutes), else None."""
    target = hhmm.hour * 60 + hhmm.minute
    near = [(abs(m - target), v) for m, v in points if abs(m - target) <= tolerance]
    return min(near)[1] if near else None


def fetch_ad_pcr(session):
    """{index: {column: (pcr, change over the window or None)}} from the snapshots the app has saved."""
    live = fetch_index_pcr()
    now_ist = datetime.now(IST)
    session = session or now_ist.date()
    end = datetime.combine(session, dtime(15, 30))
    if session == now_ist.date():
        done = now_ist.replace(tzinfo=None, minute=now_ist.minute // 15 * 15, second=0, microsecond=0)
        end = min(end, done)
    out = {}
    for idx, sym in PCR_SYMBOLS.items():
        points = []
        for r in fetch_historical_data(sym, session.strftime("%Y-%m-%d"), expiry_type="current_week"):
            try:
                hh, mm = str(r["time"]).split(":")[:2]
                if float(r["pcr"]) > 0:
                    points.append((int(hh) * 60 + int(mm), float(r["pcr"])))
            except (KeyError, TypeError, ValueError):
                continue
        row = {label: (pcr_at(points, at), None) for label, at in AD_WINDOWS}
        for label, n_bars in AD_LAST_WINDOWS:
            last = pcr_at(points, end.time())
            first = pcr_at(points, (end - timedelta(minutes=15 * n_bars)).time())
            chg = None if last is None or first is None else last - first
            row[label] = (last, chg)
        row["live"] = (live[idx][0], None)
        out[idx] = row
    return out


def _pcr_text(value):
    pcr, chg = value
    if pcr is None:
        return "PCR --"
    return f"PCR {pcr:.2f}" + (f" ({chg:+.2f})" if chg is not None else "")


def render_ad_table(ad_list):
    hist = fetch_ad_history()
    live_pct = {**{k: v for k, v in hist["live_pct"].items() if v is not None}, **fetch_index_pct_map()}
    current = {row["index"]: row for row in ad_list}
    head = "".join(
        f'<th style="{TABLE_HEAD}font-size:15px;">{h}</th>'
        for h in ["Index"] + AD_COLUMNS + ["Current Status"]
    )
    body = ""
    pcr = fetch_ad_pcr(hist["session"])
    for idx in AD_ORDER:
        cur = current.get(idx)
        cur_counts, bias = None, None
        if cur:
            cur_counts = (cur["advances"], cur["declines"], cur["unchanged"])
            bias = "Bullish" if cur["advances"] > cur["declines"] else (
                "Bearish" if cur["advances"] < cur["declines"] else "Neutral")
        cells = "".join(
            _ad_cell(hist["data"].get(idx, {}).get(label, {}).get("counts"),
                     hist["data"].get(idx, {}).get(label, {}).get("pct"),
                     pcr=pcr[idx][label])
            for label in AD_COLUMNS
        )
        weight = INDEX_WEIGHTS.get(idx)
        weight_html = ""
        if idx != "NIFTY 50":
            weight_html = (f'<div style="font-size:14px;font-weight:700;color:#6B7280;">'
                           f'({weight:.2f}%)</div>' if weight is not None else
                           '<div style="font-size:14px;font-weight:700;color:#6B7280;">(N/A)</div>')
        body += (
            '<tr><td style="background:#FFFFFF;border:1px solid #E2E8F0;border-radius:14px;padding:10px 12px;">'
            f'<div style="display:flex;align-items:center;gap:10px;"><span style="font-size:20px;">{AD_ICONS[idx]}</span>'
            f'<div><div style="font-size:15px;font-weight:900;color:#111827;line-height:1.15;">{idx}</div>{weight_html}</div></div></td>'
            f'{cells}{_ad_cell(cur_counts, live_pct.get(idx), bias, pcr[idx]["live"])}</tr>'
        )
    vix = fetch_vix_ad_row()
    body += (
        '<tr><td style="background:#FFFFFF;border:1px solid #E2E8F0;border-radius:14px;padding:10px 12px;">'
        '<div style="display:flex;align-items:center;gap:10px;"><span style="font-size:20px;">⚡</span>'
        '<div style="font-size:15px;font-weight:900;color:#111827;">INDIA VIX</div></div></td>'
        + "".join(_vix_cell(vix[label]) for label in AD_COLUMNS + ["live"])
        + '</tr>'
    )
    st.markdown(
        f'<div style="{TABLE_BOX}overflow-x:auto;"><table style="width:100%;min-width:1150px;table-layout:fixed;border-collapse:separate;'
        f'border-spacing:4px;"><tr>{head}</tr>{body}</table></div>', unsafe_allow_html=True)
    note = ""
    if hist["session"] and hist["session"] != datetime.now(IST).date():
        note = f" History shown is for the last session ({hist['session'].strftime('%d-%b-%Y')})."
    st.caption(
        "Each cell: index % change with ▲advances ▼declines ●unchanged of its stocks. First 15/30/60/90 Min are "
        "vs previous close at 09:30, 09:45, 10:15 and 10:45. Last 60/30/15 Min are the move over the latest 4/2/1 "
        "completed 15-min candles. Current Status uses NSE's live count and index %. PCR is put OI / call OI for the "
        "nearest expiry (green above 1, red below 1): at that clock time in the First columns, at the window end "
        "with its change over the window in the Last columns, and live in Current Status. PCR -- means no snapshot "
        "was saved near that time. INDIA VIX is green when up, red when down." + note
    )


OR_INDICES = [
    ("NIFTY", ["^NSEI"]), ("BANKNIFTY", ["^NSEBANK"]),
    ("MIDCPNIFTY", ["NIFTY_MID_SELECT.NS"]), ("FINNIFTY", ["NIFTY_FIN_SERVICE.NS"]),
]


def _orb_status(spot, high, low, forming):
    if high is None or low is None or not spot:
        return "UNAVAILABLE"
    if forming:
        return "FORMING"
    return "ABOVE" if spot > high else "BELOW" if spot < low else "IN-BETWEEN"


@st.cache_data(ttl=30, show_spinner=False)
def fetch_opening_range_table():
    now_ist = datetime.now(IST)
    trading_day = now_ist.weekday() < 5 and now_ist.strftime("%Y-%m-%d") not in NSE_HOLIDAYS
    rows = []
    for label, tickers in OR_INDICES:
        high = low = high60 = low60 = candle_spot = None
        for ticker in tickers:
            df = _to_15m(fetch_candles.__wrapped__(ticker, "15m", "5d"))
            if df.empty:
                continue
            session = df.index[-1].date()
            sess = df[(df.index.date == session) & (df.index.time >= dtime(9, 15))]
            part = sess[sess.index.time < dtime(9, 45)]
            part60 = sess[sess.index.time < dtime(10, 15)]
            if not part60.empty:
                high60, low60 = float(part60["high"].max()), float(part60["low"].min())
            if not part.empty:
                high, low, candle_spot = float(part["high"].max()), float(part["low"].min()), float(df["close"].iloc[-1])
                break
        if high is None and label == "NIFTY":  # existing multi-source Nifty logic as fallback
            rng = get_nifty_915_945_range_status()
            high, low, candle_spot = rng["range_high"], rng["range_low"], rng["spot"] or None
        live = get_live_stock_quote(label).get("ltp", 0.0)
        # The live quote feed can return a wrong instrument; trust candles if the two disagree by >5%.
        if live and candle_spot and abs(live / candle_spot - 1) > 0.05:
            live = 0.0
        spot = live or candle_spot
        forming30 = trading_day and now_ist.time() < dtime(9, 45)
        forming60 = trading_day and now_ist.time() < dtime(10, 15)
        rows.append({
            "index": label, "spot": float(spot) if spot else spot,
            "low": low, "high": high, "status": _orb_status(spot, high, low, forming30),
            "low60": low60, "high60": high60, "status60": _orb_status(spot, high60, low60, forming60),
        })
    return rows


def _orb_label(status, spot, high, low):
    if status == "ABOVE":
        return f"▲ ABOVE (+{spot - high:,.2f} pts)"
    if status == "BELOW":
        return f"▼ BELOW (-{low - spot:,.2f} pts)"
    if status == "IN-BETWEEN":
        return "● IN-BETWEEN"
    if status == "FORMING":
        return "⏳ RANGE FORMING"
    return "Not available"


def render_opening_range_table():
    st.markdown("#### 🎯 Opening Range")
    styles = {
        "ABOVE": ("linear-gradient(180deg,#22A559,#15803D)", "#FFFFFF"),
        "IN-BETWEEN": ("linear-gradient(180deg,#FDE047,#EAB308)", "#422006"),
        "BELOW": ("linear-gradient(180deg,#EF4444,#B91C1C)", "#FFFFFF"),
        "FORMING": ("linear-gradient(180deg,#FEF3C7,#FDE68A)", "#78350F"),
        "UNAVAILABLE": ("#E5E7EB", "#374151"),
    }
    head = "".join(
        f'<th style="{TABLE_HEAD}">{h}</th>'
        for h in ["Index", "Spot Price", "30-Min Opening Range (Low – High)", "30-Min ORB Status",
                  "60-Min Opening Range (Low – High)", "60-Min ORB Status"]
    )
    cell = ("background:#FFFFFF;color:#111827;padding:12px 8px;font-weight:900;font-size:19px;"
            "text-align:center;border:1px solid #E2E8F0;border-radius:12px;")

    def _range(lo, hi):
        return f"{lo:,.2f} – {hi:,.2f}" if lo is not None and hi is not None else "--"

    def _status_cell(status, spot, hi, lo):
        bg, fg = styles[status]
        return (f'<td style="background:{bg};color:{fg};padding:12px 8px;font-weight:900;font-size:19px;'
                f'text-align:center;border-radius:12px;">{_orb_label(status, spot, hi, lo)}</td>')

    body = ""
    for r in fetch_opening_range_table():
        spot = f"{r['spot']:,.2f}" if r["spot"] else "--"
        body += (
            f'<tr><td style="{cell}text-align:left;padding-left:14px;font-size:20px;">{r["index"]}</td>'
            f'<td style="{cell}">{spot}</td><td style="{cell}">{_range(r["low"], r["high"])}</td>'
            f'{_status_cell(r["status"], r["spot"], r["high"], r["low"])}'
            f'<td style="{cell}">{_range(r["low60"], r["high60"])}</td>'
            f'{_status_cell(r["status60"], r["spot"], r["high60"], r["low60"])}</tr>'
        )
    st.markdown(
        f'<div style="{TABLE_BOX}"><table style="width:100%;table-layout:fixed;border-collapse:separate;'
        f'border-spacing:6px;"><tr>{head}</tr>{body}</table></div>', unsafe_allow_html=True)
    st.caption("30-Min range = 09:15–09:45 candles, 60-Min range = 09:15–10:15 candles. ORB status compares the live spot price with each range.")


# ---------------------------------------------------------------------------
# Scorecard tab: NIFTY 50 strength / bias for the rest of the day
# Every reading is rebuilt "as of" its time from completed 15-min candles and saved OI rows.
# ---------------------------------------------------------------------------
SC_WEIGHTS = {"OI": 25, "VWAP": 15, "Heavy": 15, "OR": 10, "EMA": 10, "A/D": 10, "Sector": 8, "PCR": 7}
SC_WINDOWS = (15, 30, 60, None)  # minutes back; None = since 09:15
SC_BLEND_EARLY = (0.20, 0.25, 0.30, 0.25)
SC_BLEND_LATE = (0.35, 0.30, 0.20, 0.15)  # readings from 14:00
SC_TIMES = (dtime(10, 15), dtime(11, 15), dtime(12, 15), dtime(13, 15), dtime(14, 15), dtime(15, 15))
SC_OI_MIN_CHANGE = 0.01  # OI moves under 1% of CE+PE count as tiny
SC_VIX_JUMP_PCT = 3.0  # VIX move over 60 minutes that lowers the bias one level
SC_MIN_COVERAGE = 60  # no score if less than this much weight has data
SC_SKIP_SECTORS = {"FinNifty", "Nifty Oil & Gas"}  # overlap Nifty Bank / Nifty Energy
SC_LABELS = ("Strong bearish", "Mild bearish", "Sideways", "Mild bullish", "Strong bullish")


def _sc_clip(x):
    return max(-1.0, min(1.0, x))


@st.cache_data(ttl=60, show_spinner=False)
def _sc_load_candles():
    """{ticker: 15-min candles} for everything the scorecard needs."""
    stocks = set(ADV_DEC_INDEX_MAP["NIFTY 50"]["constituents"]) | {c for c, _ in fetch_nifty_top7_weights()[0]}
    jobs = {f"{YF_ALIAS.get(c, c)}.NS": "5d" for c in stocks}
    for spec in SECTOR_SPECS:
        jobs.update({t: "5d" for t in spec["yf_tickers"]})
    jobs.update({"^NSEI": "60d", "NIFTYBEES.NS": "5d", "^INDIAVIX": "5d"})
    with ThreadPoolExecutor(max_workers=12) as pool:
        frames = pool.map(lambda kv: _to_15m(fetch_candles(kv[0], "15m", kv[1])), jobs.items())
        return dict(zip(jobs, frames))


def _sc_day(df, at):
    """Candles of at's session that had finished by `at`."""
    if df is None or df.empty:
        return None
    start = datetime.combine(at.date(), dtime(9, 15)).replace(tzinfo=IST)
    end = at.replace(tzinfo=IST) - timedelta(minutes=15)
    day = df[(df.index >= start) & (df.index <= end)]
    return None if day.empty else day


def _sc_move(df, at, minutes):
    """% change of price over the window ending at `at`."""
    day = _sc_day(df, at)
    if day is None or at - (day.index[-1].replace(tzinfo=None) + timedelta(minutes=15)) > timedelta(minutes=15):
        return None
    base = float(day["open"].iloc[0])
    if minutes:
        earlier = _sc_day(df, at - timedelta(minutes=minutes))
        if earlier is not None:
            base = float(earlier["close"].iloc[-1])
    return (float(day["close"].iloc[-1]) / base - 1) * 100


def _sc_blend(values, at):
    """Weighted mix of the window scores, ignoring windows with no data."""
    blend = SC_BLEND_LATE if at.hour >= 14 else SC_BLEND_EARLY
    have = [(w, v) for w, v in zip(blend, values) if v is not None]
    return sum(w * v for w, v in have) / sum(w for w, _ in have) if have else None


def _sc_oi_rows(date_str, db_source):
    rows = []
    for r in fetch_historical_data("NIFTY", date_str, expiry_type="current_week", db_source=db_source):
        try:
            hh, mm = str(r["time"]).split(":")[:2]
            rows.append((int(hh) * 60 + int(mm), float(r["total_ce_oi"]), float(r["total_pe_oi"])))
        except (KeyError, TypeError, ValueError):
            continue
    return sorted(x for x in rows if x[0] >= 555 and x[1] > 0 and x[2] > 0)


def _sc_oi_pcr(rows, at):
    """(OI score, PCR score) from saved current-week readings."""
    now_m = at.hour * 60 + at.minute

    def near(target):
        hits = [r for r in rows if abs(r[0] - target) <= 10 and r[0] <= now_m]
        return min(hits, key=lambda r: abs(r[0] - target)) if hits else None

    end = near(now_m)
    oi, pcr = [], []
    for minutes in SC_WINDOWS:
        if minutes:
            start = near(now_m - minutes)
        else:
            start = next((r for r in rows if r[0] <= 585), None)  # first reading by 09:45
        if not end or not start or start[0] >= end[0]:
            oi.append(None)
            pcr.append(None)
            continue
        d_ce, d_pe = end[1] - start[1], end[2] - start[2]
        size = abs(d_ce) + abs(d_pe)
        oi.append(0.0 if size < SC_OI_MIN_CHANGE * (end[1] + end[2]) else (d_pe - d_ce) / size)
        pcr.append(_sc_clip((end[2] / end[1] - start[2] / start[1]) / 0.10))
    return _sc_blend(oi, at), _sc_blend(pcr, at)


def _sc_factors(candles, oi_rows, weights, at):
    """{factor: score from -1 to +1, or None} plus the Nifty spot, as of `at`."""
    out = dict.fromkeys(SC_WEIGHTS)
    nifty = candles.get("^NSEI")
    day = _sc_day(nifty, at)
    if day is None or at - (day.index[-1].replace(tzinfo=None) + timedelta(minutes=15)) > timedelta(minutes=15):
        return out, None
    spot = float(day["close"].iloc[-1])
    out["OI"], out["PCR"] = _sc_oi_pcr(oi_rows, at)

    bees = candles.get("NIFTYBEES.NS")
    if bees is not None and not bees.empty:
        vol = bees["volume"].reindex(day.index).fillna(0)
        if vol.sum() > 0:
            vwap = float(((day["high"] + day["low"] + day["close"]) / 3 * vol).sum() / vol.sum())
            gap = (spot / vwap - 1) * 100
            out["VWAP"] = 0.0 if abs(gap) <= VWAP_BAND_PCT else _sc_clip(gap / 0.20)

    first30 = day[day.index.time < dtime(9, 45)]
    first60 = day[day.index.time < dtime(10, 15)]
    if at.time() >= dtime(10, 15) and not first30.empty:
        if spot > first60["high"].max():
            out["OR"] = 1.0
        elif spot < first60["low"].min():
            out["OR"] = -1.0
        else:
            out["OR"] = 0.5 if spot > first30["high"].max() else (-0.5 if spot < first30["low"].min() else 0.0)

    history = nifty[nifty.index <= day.index[-1]]
    history = history[(history.index.time >= dtime(9, 15)) & (history.index.time < dtime(15, 30))]
    ema_score = 0.0
    for minutes in (45, 180):
        close = _session_candles(history, minutes)["close"]
        emas = [float(close.ewm(span=n, adjust=False).mean().iloc[-1]) for n in (7, 30)]
        ema_score += 0.5 if spot > max(emas) else (-0.5 if spot < min(emas) else 0.0)
    out["EMA"] = ema_score

    def stock_moves(codes, minutes):
        moves = {c: _sc_move(candles.get(f"{YF_ALIAS.get(c, c)}.NS"), at, minutes) for c in codes}
        return {c: v for c, v in moves.items() if v is not None}

    constituents = ADV_DEC_INDEX_MAP["NIFTY 50"]["constituents"]
    heavy, ad, sector = [], [], []
    for minutes in SC_WINDOWS:
        moves = stock_moves([c for c, _ in weights], minutes)
        total = sum(w for c, w in weights if c in moves)
        heavy.append(_sc_clip(sum(w * moves[c] for c, w in weights if c in moves) / total / 0.30)
                     if len(moves) >= 6 else None)

        moves = stock_moves(constituents, minutes)
        ad.append(sum((v > 0) - (v < 0) for v in moves.values()) / len(moves)
                  if len(moves) >= 0.8 * len(constituents) else None)

        parts = []
        for spec in SECTOR_SPECS:
            if spec["label"] in SC_SKIP_SECTORS:
                continue
            for ticker in spec["yf_tickers"]:
                move = _sc_move(candles.get(ticker), at, minutes)
                if move is not None:
                    parts.append((SECTOR_WEIGHTS.get(spec["label"], 0), move))
                    break
        total = sum(w for w, _ in parts)
        sector.append(_sc_clip(sum(w * m for w, m in parts) / total / 0.50) if total else None)
    out["Heavy"], out["A/D"], out["Sector"] = (_sc_blend(v, at) for v in (heavy, ad, sector))
    return out, spot


def _sc_reading(candles, oi_rows, weights, at):
    factors, spot = _sc_factors(candles, oi_rows, weights, at)
    points = {k: None if v is None else v * SC_WEIGHTS[k] for k, v in factors.items()}
    coverage = sum(SC_WEIGHTS[k] for k, v in points.items() if v is not None)
    total = level = None
    note = ""
    if coverage >= SC_MIN_COVERAGE:
        total = round(sum(v for v in points.values() if v is not None) * 100 / coverage, 1)
        level = 2 if total >= 40 else 1 if total >= 15 else 0 if total > -15 else -1 if total > -40 else -2
        vix = _sc_move(candles.get("^INDIAVIX"), at, 60)
        if vix is not None and level * vix > 0 and abs(vix) >= SC_VIX_JUMP_PCT:
            level -= 1 if level > 0 else -1
            note = f"VIX {vix:+.1f}%: lowered one level"
    return {"spot": spot, "points": points, "coverage": coverage, "total": total,
            "bias": "Not enough data" if level is None else SC_LABELS[level + 2], "note": note}


def _sc_side(score):
    return 1 if score >= 15 else (-1 if score <= -15 else 0)


def _sc_verdict(score, previous):
    """previous: earlier hourly scores, oldest first."""
    if not previous:
        return "Starting bias"
    last, side = previous[-1], _sc_side(score)
    direction = next((_sc_side(p) for p in reversed(previous) if _sc_side(p)), 0)
    if side and direction == -side:
        return "Reversal"
    if _sc_side(last) and (not side or abs(last) - abs(score) >= 15):
        return "Fading"
    if not side:
        return "No trend"
    if abs(score) - abs(last) >= 15:
        return "Strengthening"
    return "Continuation" if _sc_side(last) == side else "New bias"


def render_scorecard(db_source="Auto (Supabase -> SQLite)"):
    st.markdown("### 🧮 NIFTY 50 Strength / Bias Scorecard")
    with st.spinner("Building the scorecard..."):
        candles = _sc_load_candles()
    nifty = candles.get("^NSEI")
    if nifty is None or nifty.empty:
        st.info("Nifty candles are not available right now. The scorecard will retry on the next refresh.")
        return
    sessions = sorted(set(nifty.index.date), reverse=True)[:5]
    session = st.selectbox("Session", sessions, format_func=lambda d: d.strftime("%a %d-%b-%Y"), key="sc_session")
    now = datetime.now(IST).replace(tzinfo=None)
    weights = fetch_nifty_top7_weights()[0]
    oi_rows = _sc_oi_rows(session.strftime("%Y-%m-%d"), db_source)

    latest = min(now.replace(minute=now.minute // 15 * 15, second=0, microsecond=0),
                 datetime.combine(session, dtime(15, 30)))
    if latest >= datetime.combine(session, dtime(9, 30)):
        cur = _sc_reading(candles, oi_rows, weights, latest)
        c1, c2, c3 = st.columns(3)
        c1.metric(f"Score at {latest:%H:%M}", "--" if cur["total"] is None else f"{cur['total']:+.1f}")
        c2.metric("Bias", cur["bias"])
        c3.metric("Weight with data", f"{cur['coverage']} / 100")
        if cur["note"]:
            st.caption(cur["note"])

    rows, previous = [], []
    for t in SC_TIMES:
        at = datetime.combine(session, t)
        if at > now:
            break
        r = _sc_reading(candles, oi_rows, weights, at)
        score = r["total"]
        change = "--" if score is None or not previous else f"{score - previous[-1]:+.1f}"
        rows.append({
            "Time": f"{t:%H:%M}", "Spot": "--" if r["spot"] is None else f"{r['spot']:,.2f}",
            **{k: "--" if v is None else f"{v:+.1f}" for k, v in r["points"].items()},
            "Total": "--" if score is None else f"{score:+.1f}", "Bias": r["bias"], "Change": change,
            "Verdict": "--" if score is None else _sc_verdict(score, previous), "Note": r["note"],
        })
        if score is not None:
            previous.append(score)

    st.markdown("#### Hourly bias tracker")
    if not rows:
        st.info("The first hourly reading appears at 10:15.")
    else:
        table = pd.DataFrame(rows)
        shade = lambda v: ("background-color:#DCFCE7;color:#15803D" if "bullish" in v else
                           "background-color:#FEE2E2;color:#B91C1C" if "bearish" in v else "")
        st.dataframe(table.style.map(shade, subset=["Bias"]), hide_index=True, width="stretch")
        st.download_button("Download this day (CSV)", table.to_csv(index=False),
                           file_name=f"nifty_scorecard_{session}.csv", mime="text/csv", key="sc_csv")
    if not oi_rows:
        st.warning("No saved OI readings for this session, so OI and PCR are left out of the score.")
    st.caption("Factor columns are weighted points: " + ", ".join(f"{k} {v}" for k, v in SC_WEIGHTS.items())
               + ". Missing factors (--) are left out and the total is rescaled to 100. "
               "Judgment-based weights, not backtested.")


def render_auto_refresh_watchdog(every_sec):
    """
    Safety net for browsers (e.g. Edge sleeping tabs) that pause Streamlit's timer or drop the
    connection: reloads the page if the live panels stop updating. every_sec=None switches it off.
    """
    stamp = int(time.time() * 1000)

    def script(target):
        if every_sec is None:
            return f"var p = {target}; if (p.__ndWatch) {{ clearInterval(p.__ndWatch); p.__ndWatch = null; }}"
        return f"""
        var p = {target}; p.__ndLast = Date.now(); p.__ndEvery = {int(every_sec)} * 1000;
        if (!p.__ndWatch) {{
          p.document.addEventListener('visibilitychange', function () {{
            if (p.document.visibilityState === 'visible') p.__ndGrace = Date.now() + 30000;
          }});
          p.__ndWatch = setInterval(function () {{
            if (p.document.visibilityState !== 'visible' || Date.now() < (p.__ndGrace || 0)) return;
            if (Date.now() - p.__ndLast > Math.max(p.__ndEvery * 4, 120000)) p.location.reload();
          }}, 10000);
        }}"""

    try:  # newer Streamlit: script runs directly in the page
        st.html(f"<script>/* {stamp} */ try {{ {script('window')} }} catch (e) {{}}</script>",
                unsafe_allow_javascript=True)
    except TypeError:  # older Streamlit: run it from a zero-height iframe
        import streamlit.components.v1 as components
        components.html(f"<script>/* {stamp} */ try {{ {script('window.parent')} }} catch (e) {{}}</script>", height=0)


# One-click "copy everything" market snapshot
def _fmt_pct(v):
    return "--" if v is None else f"{v:+.2f}%"


def snapshot_ad_text(ad_list):
    hist = fetch_ad_history()
    live = {**{k: v for k, v in hist["live_pct"].items() if v is not None}, **fetch_index_pct_map()}
    current = {row["index"]: row for row in ad_list}
    lines = ["INDEX ADVANCE / DECLINE (index % vs previous close; A=advances D=declines U=unchanged)"]
    for idx in AD_ORDER:
        parts = []
        for label in AD_COLUMNS:
            d = hist["data"].get(idx, {}).get(label, {})
            c = d.get("counts")
            parts.append(f"{label}: {_fmt_pct(d.get('pct'))} " + (f"(A{c[0]} D{c[1]} U{c[2]})" if c else "(pending)"))
        cur = current.get(idx)
        if cur:
            bias = "Bullish" if cur["advances"] > cur["declines"] else ("Bearish" if cur["advances"] < cur["declines"] else "Neutral")
            parts.append(f"Current: {_fmt_pct(live.get(idx))} (A{cur['advances']} D{cur['declines']} U{cur['unchanged']}) {bias}")
        row = fetch_ad_pcr(hist["session"])[idx]
        parts.append(", ".join(
            f"{'Current' if label == 'live' else label} {_pcr_text(row[label])}"
            for label in AD_COLUMNS + ["live"]))
        lines.append(f"- {idx}: " + " | ".join(parts))
    vix = fetch_vix_ad_row()
    lines.append("- INDIA VIX: " + " | ".join(
        f"{'Current' if label == 'live' else label}: {_fmt_pct(vix[label][1])}"
        + (f" ({vix[label][0]:,.2f})" if vix[label][0] is not None else "")
        for label in AD_COLUMNS + ["live"]))
    return "\n".join(lines)


def snapshot_opening_range_text():
    lines = ["OPENING RANGE (30-min = 09:15-09:45, 60-min = 09:15-10:15)"]

    def _rng(lo, hi):
        return f"{lo:,.2f} - {hi:,.2f}" if lo is not None and hi is not None else "n/a"

    def _extra(status, spot, hi, lo):
        if status == "ABOVE":
            return f" (+{spot - hi:,.2f} pts)"
        if status == "BELOW":
            return f" (-{lo - spot:,.2f} pts)"
        return ""

    for r in fetch_opening_range_table():
        spot = f"{r['spot']:,.2f}" if r["spot"] else "n/a"
        lines.append(
            f"- {r['index']}: spot {spot} | 30-Min range {_rng(r['low'], r['high'])} | 30-Min ORB "
            f"{r['status']}{_extra(r['status'], r['spot'], r['high'], r['low'])} | 60-Min range "
            f"{_rng(r['low60'], r['high60'])} | 60-Min ORB "
            f"{r['status60']}{_extra(r['status60'], r['spot'], r['high60'], r['low60'])}")
    return "\n".join(lines)


def snapshot_heavyweights_text(symbol, items):
    now_ist = datetime.now(IST)
    lines = [f"TOP 8 HEAVYWEIGHTS OF {symbol} (weights: {items[0]['weight_note'] or 'n/a'})"]
    for item in items:
        m = heavyweight_metrics(
            fetch_candles(f"{YF_ALIAS.get(item['code'], item['code'])}.NS", "15m", "5d"), now_ist)
        ltp = item["ltp"] or m["close"] or 0.0
        weight = f" ({item['weight']:.2f}%)" if item["weight"] is not None else ""

        def level(value):
            return "n/a" if value is None else f"{value:,.2f} ({'price above' if ltp >= value else 'price below'})"

        lines.append(
            f"- {item['name']}{weight}: LTP {ltp:,.2f} ({item['chg_pct']:+.2f}%) | first 30m {_fmt_pct(m['first30'])} | "
            f"last 15m (to {m['last15_at'] or '--'}) {_fmt_pct(m['last15'])} | last 30m (to {m['last30_at'] or '--'}) {_fmt_pct(m['last30'])} | "
            f"last 60m (to {m['last60_at'] or '--'}) {_fmt_pct(m['last60'])} | "
            f"9EMA(15m) {level(m['ema9'])} | VWAP(15m) {level(m['vwap'])}")
    return "\n".join(lines)


def snapshot_divergence_text():
    tf_label = st.session_state.get("div_timeframe", "4 Hour")
    scan = scan_rsi_divergence(4 if tf_label == "4 Hour" else 1)
    lines = [f"CLASSIC RSI DIVERGENCE - F&O STOCKS & COMMODITIES ({tf_label}, scanned {scan['scanned']}/{scan['total']})"]
    lines += [f"- {r['Stock']}: {r['Divergence']} at {r['Date & Time (IST)']}" for r in scan["rows"]] or ["- none"]
    return "\n".join(lines)


def snapshot_scorecard_text():
    movers, source = fetch_fno_movers()
    gainers = sorted((m for m in movers if m[1] > 0), key=lambda m: m[1], reverse=True)[:5]
    losers = sorted((m for m in movers if m[1] < 0), key=lambda m: m[1])[:5]
    now_ist = datetime.now(IST)
    lines = [f"F&O TOP 5 GAINERS & LOSERS SCORECARD (ranked by % change, {source}; criteria: Price, Vol, VWAP, 9-EMA, PDH/L)"]
    for title, picks, side in (("Gainers", gainers, "gain"), ("Losers", losers, "lose")):
        lines.append(f"{title}:")
        for sym, pct, ltp in picks:
            card = evaluate_scorecard(fetch_candles(f"{sym}.NS", "15m", "5d"), side, now_ist)
            res = card["res"]
            score = sum(r["state"] == "pass" for r in res.values())
            issues = [r["why"] for r in res.values() if r["state"] != "pass" and r["why"]]
            lines.append(f"- {sym} {pct:+.2f}% @ {card['ltp'] or ltp:,.2f}: {score}/5"
                         + (" | " + "; ".join(issues) if issues else " | all criteria met"))
        if not picks:
            lines.append("- none")
    return "\n".join(lines)


def snapshot_vix_text():
    with VIX_LOCK:
        state = dict(VIX_STATE)
    if state["ltp"] is None:
        return "INDIA VIX: no reading yet"
    text = f"INDIA VIX: {state['ltp']:,.2f}, current 15-min change {state['live_pct']:+.2f}%"
    if state["alerts"]:
        text += " | alerts today: " + "; ".join(f"{at} {pct:+.2f}%" for at, pct, _, _ in state["alerts"])
    return text


def render_copy_snapshot(slot, symbol, data_mode, sections, header=None):
    """Fill `slot` with a button that copies the whole page's data as plain text."""
    from html import escape
    now_ist = datetime.now(IST)
    text = "\n\n".join(
        [header or f"MARKET SNAPSHOT | selected index: {symbol} | {data_mode} | {now_ist.strftime('%d-%b-%Y %H:%M:%S')} IST",
         snapshot_vix_text()] + [sec for sec in sections if sec]
    )
    button = (
        '<button id="nd-copy-btn" type="button" style="background:linear-gradient(180deg,#2A5FA5,#1E4E8C);'
        'color:#FFFFFF;border:none;border-radius:10px;padding:10px 22px;font-size:16px;font-weight:800;cursor:pointer;">'
        '📋 Copy Market Snapshot</button> '
        '<span id="nd-copy-msg" style="font-weight:700;color:#15803D;margin-left:10px;"></span>'
    )
    script = """
    (function () {
      if (window.__ndCopyBound) return;
      window.__ndCopyBound = true;
      function done(ok) {
        var m = document.getElementById('nd-copy-msg');
        if (m) { m.style.color = ok ? '#15803D' : '#B91C1C'; m.textContent = ok ? '✅ Copied! Paste it in the chat.' : '❌ Copy blocked - use the text box below.'; setTimeout(function () { m.textContent = ''; }, 3500); }
      }
      function fallback(t) {
        var a = document.createElement('textarea'); a.value = t; a.style.position = 'fixed'; a.style.opacity = '0';
        document.body.appendChild(a); a.select(); var ok = false;
        try { ok = document.execCommand('copy'); } catch (e) {}
        document.body.removeChild(a); done(ok);
      }
      document.addEventListener('click', function (e) {
        if (!e.target.closest || !e.target.closest('#nd-copy-btn')) return;
        var src = document.getElementById('nd-snap-text'); if (!src) return;
        var t = src.value;
        if (navigator.clipboard && window.isSecureContext) { navigator.clipboard.writeText(t).then(function () { done(true); }, function () { fallback(t); }); }
        else { fallback(t); }
      });
    })();"""
    with slot.container():
        try:
            st.html(f'{button}<textarea id="nd-snap-text" readonly style="display:none">{escape(text)}</textarea>'
                    f'<script>{script}</script>', unsafe_allow_javascript=True)
        except TypeError:  # older Streamlit: use the code box below instead
            pass
        with st.expander("📄 Snapshot text (use the copy icon at the top-right of this box if the button is blocked)"):
            st.code(text, language=None, wrap_lines=True)


def start_ml_logger():
    """Log one numeric row per 5-min candle for later model training (see ml_logger.py)."""
    ml_logger.start(SimpleNamespace(
        is_market_open=is_market_open, fetch_week_chain=fetch_week_chain,
        fetch_from_sqlite_historical=fetch_from_sqlite_historical,
        fetch_all_advance_declines=fetch_all_advance_declines,
        get_google_sheets_secrets=get_google_sheets_secrets, get_gspread_client=_get_gspread_client))


def render_ml_logger_status():
    st.markdown("---")
    st.subheader("ML row logger")
    rows = ml_logger.load_rows()
    live = rows[rows["source"] == "live"]
    st.caption(f"**Live rows:** {len(live)} over {live['ts'].str[:10].nunique()} sessions "
               f"(+{len(rows) - len(live)} backfilled)")
    st.caption(f"**Status:** {ml_logger.STATE['status']}")
    st.caption(f"**Labels:** {ml_logger.STATE['label_status']}")
    st.caption(f"**Sheet backup:** {ml_logger.STATE['sheet_status']}")
    if st.button("Backfill ~60 days of prices", width="stretch"):
        with st.spinner("Downloading past candles..."):
            st.success(f"Added {ml_logger.backfill()} rows.")
        ml_logger.STATE["labelled_for"] = None  # label them and copy to the sheet now
    if len(rows):
        st.download_button("Download data (CSV)", ml_logger.dataset().to_csv(index=False),
                           "ml_dataset.csv", "text/csv")


# ---------------------------------------------------------------------------
# Streamlit UI
# ---------------------------------------------------------------------------
def _load_records_for_view(symbol, date_str, exp_type, db_source):
    return fetch_historical_data(symbol, date_str, expiry_type=exp_type, db_source=db_source)


@st.cache_data(ttl=60, show_spinner=False)
def fetch_mcx_yf_ref_prices():
    """Fetch reference futures prices concurrently for Gold, Silver, Crude Oil, Natural Gas."""
    tickers = sorted({c["yf_ticker"] for c in MCX_COMMODITIES})
    out = {}
    with ThreadPoolExecutor(max_workers=len(tickers)) as pool:
        futs = {pool.submit(_fetch_yf_quote, t): t for t in tickers}
        for fut in as_completed(futs):
            t = futs[fut]
            out[t] = fut.result().get("ltp", 0.0)
    return out


def run_streamlit_ui():
    st.set_page_config(
        page_title="Trending OI & MCX Option Chain Analytics",
        page_icon=":material/analytics:",
        layout="wide",
    )

    st.markdown(
        """
        <style>
            @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&family=JetBrains+Mono:wght@500;600;700&display=swap');
            html, body, [class*="css"] { font-family: 'Inter', sans-serif; }
            .stApp { background-color: #FAFAFA; color: #1F2937; }
            .stRadio label { font-weight: 600; color: #7F1D1D; }
            div[data-baseweb="select"] > div {
                border-radius: 6px;
                border: 1.5px solid #FCA5A5 !important;
                background-color: #FFFFFF;
            }
            .status-banner {
                background: #FFFFFF;
                border: 1px solid #E5E7EB;
                border-left: 5px solid #2563EB;
                border-radius: 8px;
                padding: 10px 16px;
                margin-bottom: 8px;
                font-size: 0.93rem;
                font-weight: 600;
                display: flex;
                align-items: center;
                justify-content: space-between;
                flex-wrap: wrap;
                gap: 10px;
            }
            .ad-row {
                background: #FFFFFF;
                border: 1px solid #E5E7EB;
                border-left: 4px solid #1D4ED8;
                border-radius: 6px;
                padding: 7px 14px;
                margin-bottom: 6px;
                font-size: 0.9rem;
                font-weight: 600;
                display: flex;
                align-items: center;
                justify-content: space-between;
                flex-wrap: wrap;
                gap: 8px;
            }
            .ad-metrics {
                display: flex;
                align-items: center;
                gap: 8px;
                flex-wrap: wrap;
            }
            .pill-green { background: #DCFCE7; color: #15803D; padding: 3px 10px; border-radius: 6px; font-weight: 700; }
            .pill-red   { background: #FEE2E2; color: #B91C1C; padding: 3px 10px; border-radius: 6px; font-weight: 700; }
            .pill-amber { background: #FEF3C7; color: #92400E; padding: 3px 10px; border-radius: 6px; font-weight: 700; }
            .pill-gray  { background: #F3F4F6; color: #374151; padding: 3px 10px; border-radius: 6px; font-weight: 700; }
        </style>
        """,
        unsafe_allow_html=True,
    )

    # Ensure background collector thread is running continuously in this server process
    start_background_collector()
    start_vix_monitor()
    start_ml_logger()

    # Sidebar
    with st.sidebar:
        st.header("App & automation settings", icon=":material/settings:")
        bypass_market_hours = st.checkbox(
            "Bypass market hours (09:00–15:30 IST)",
            value=False,
            key="bypass_market_hours",
            help="Allow background collector to fetch even outside Mon-Fri 9:00 AM - 3:30 PM IST.",
        )

        auto_fetch_interval = st.selectbox(
            "Background fetch interval",
            options=["1 min", "3 min", "5 min", "10 min", "15 min"],
            index=4,
            key="bg_fetch_interval",
        )
        bg_sec_map = {"1 min": 60, "3 min": 180, "5 min": 300, "10 min": 600, "15 min": 900}

        st.markdown("---")
        st.header("Google Sheets auto-sync", icon=":material/table_chart:")
        st.caption("Automatically syncs Current Week, Next Week, and Current Month OI tables Mon–Fri 09:30 AM – 03:00 PM IST.")
        gs_cfg = get_google_sheets_secrets()
        if gs_cfg:
            st.success(f"Connected: `{gs_cfg['spreadsheet_id'][:14]}...`")
        else:
            st.info("Configure `[google_sheets]` in `.streamlit/secrets.toml` to enable auto-sync.")

        with st.expander("Configure Google Sheet in UI"):
            in_sheet_id = st.text_input("Spreadsheet ID", value=gs_cfg["spreadsheet_id"] if gs_cfg else "")
            in_creds_file = st.text_input(
                "Service Account JSON path",
                value=gs_cfg["credentials_file"] if gs_cfg else "service_account.json",
            )
            in_sync_sym = st.selectbox(
                "Index to sync",
                options=TRACKED_INDICES,
                index=TRACKED_INDICES.index(gs_cfg["sync_symbol"]) if gs_cfg and gs_cfg["sync_symbol"] in TRACKED_INDICES else 0,
            )
            tf_sync_opts = ["3 min", "5 min", "10 min", "15 min", "30 min", "60 min"]
            default_sync_idx = (
                tf_sync_opts.index(gs_cfg["sync_timeframe"])
                if gs_cfg and gs_cfg.get("sync_timeframe") in tf_sync_opts
                else 3
            )
            in_sync_tf = st.selectbox("Sheet interval", options=tf_sync_opts, index=default_sync_idx)
            if st.button("Save Google Sheet config", icon=":material/save:", width="stretch"):
                ok, _, save_msg = _save_config_section(
                    "google_sheets",
                    {
                        "spreadsheet_id": in_sheet_id.strip(),
                        "credentials_file": in_creds_file.strip(),
                        "sync_symbol": in_sync_sym,
                        "sync_timeframe": in_sync_tf,
                    },
                )
                st.session_state["_gsheet_save_feedback"] = (ok, save_msg)
                st.rerun()
            gs_fb = st.session_state.pop("_gsheet_save_feedback", None)
            if gs_fb:
                if gs_fb[0]:
                    st.success(gs_fb[1])
                else:
                    st.error(gs_fb[1])

        force_gsheet_sync = st.checkbox(
            "Force sync outside 09:30–15:00",
            value=False,
            key="force_gsheet_sync",
        )
        if st.button("Sync Google Sheet now", icon=":material/sync:", width="stretch"):
            ok, msg = sync_tables_to_gsheets(
                symbol=st.session_state.get("selected_symbol", "NIFTY"),
                timeframe=st.session_state.get("selected_timeframe", "15 min"),
            )
            if ok:
                st.success(msg)
            else:
                st.warning(msg)

        st.markdown("---")
        st.header("MCX Dhan API (Commodities)", icon=":material/currency_exchange:")
        dh_cfg = get_dhan_secrets()
        if dh_cfg:
            st.success(f"Dhan MCX connected: `{dh_cfg['client_id']}`")
        else:
            st.info("Add Dhan client ID & access token for live MCX Option Chain OI.")

        with st.expander("Configure Dhan MCX API"):
            in_dhan_cid = st.text_input("Dhan Client ID", value=dh_cfg["client_id"] if dh_cfg else "", key="dhan_cid_in")
            in_dhan_tok = st.text_input(
                "Dhan Access Token",
                value="",
                placeholder="Saved. Paste a new token to replace it." if dh_cfg else "",
                type="password",
                key="dhan_tok_in",
            )
            if st.button("Save Dhan MCX config", icon=":material/save:", width="stretch"):
                if in_dhan_cid.strip() and in_dhan_tok.strip():
                    ok, target, save_msg = _save_config_section(
                        "dhan",
                        {"client_id": in_dhan_cid.strip(), "access_token": in_dhan_tok.strip()},
                    )
                    if ok and target == "secrets.toml":
                        save_msg = "Saved Dhan credentials to `.streamlit/secrets.toml`!"
                    st.session_state["_dhan_save_feedback"] = (ok, save_msg)
                    st.rerun()
                else:
                    st.warning("Enter both Client ID and Access Token.")
            dhan_fb = st.session_state.pop("_dhan_save_feedback", None)
            if dhan_fb:
                if dhan_fb[0]:
                    st.success(dhan_fb[1])
                else:
                    st.error(dhan_fb[1])

        st.markdown("---")
        st.header("Database storage", icon=":material/database:")
        st.success("SQLite local DB: Active (`nse_data.db`)")
        if get_supabase_secrets():
            st.success("Supabase Cloud: Active")
        else:
            st.info("Supabase Cloud: Not configured")

        st.selectbox(
            "Screen auto-refresh",
            options=[15, 30, 60],
            index=1,
            format_func=lambda x: f"Every {x} seconds",
            key="ui_refresh_choice",
        )
        db_source = st.radio(
            "Historical query source",
            options=["Auto (Supabase -> SQLite)", "Supabase Cloud Only", "Local SQLite Only"],
            index=0,
        )

        with COLLECTOR_STATE_LOCK:
            COLLECTOR_STATE["fetch_interval_sec"] = bg_sec_map.get(auto_fetch_interval, 900)
            COLLECTOR_STATE["force_market_hours"] = bypass_market_hours
            COLLECTOR_STATE["force_gsheet_sync"] = force_gsheet_sync
            if gs_cfg:
                COLLECTOR_STATE["gsheet_symbol"] = gs_cfg["sync_symbol"]
                COLLECTOR_STATE["gsheet_timeframe"] = gs_cfg["sync_timeframe"]
            c_state = dict(COLLECTOR_STATE)

        st.markdown("---")
        st.subheader("Background worker status")
        st.caption(f"**State:** Running (Cycles: {c_state['cycles']})")
        st.caption(f"**NSE last fetch:** {c_state['last_fetch_at'] or 'Pending'}")
        st.caption(f"**NSE info:** {c_state['last_fetch_status']}")
        st.caption(f"**MCX last fetch:** {c_state['last_mcx_fetch_at'] or 'Pending'}")
        st.caption(f"**MCX info:** {c_state['last_mcx_status']}")
        st.caption(f"**Last GSheet sync:** {c_state['last_gsheet_sync_at'] or 'Pending'}")
        st.caption(f"**GSheet info:** {c_state['last_gsheet_status']}")
        render_ml_logger_status()

    # Top Title & Page Tabs
    st.title("NSE & MCX Options Trending OI Analytics", icon=":material/analytics:", anchor=False)
    tab_nse, tab_stocks, tab_mcx, tab_score = st.tabs(
        ["📈 Index Dashboard", "📊 Stocks", "🪙 MCX Commodities Option Chain (Hourly)", "🧮 Scorecard"],
        on_change="rerun",
        key="main_tabs",
    )

    if tab_nse.open:
        with tab_nse:
            c_sym, c_tf, c_mode = st.columns([1, 1, 1], vertical_alignment="bottom")
            with c_sym:
                symbol = st.selectbox("Select NSE index", options=TRACKED_INDICES, index=0, key="selected_symbol")
            with c_tf:
                timeframe = st.selectbox(
                    "Select timeframe",
                    options=["3 min", "5 min", "10 min", "15 min", "30 min", "60 min", "Manual"],
                    index=3,
                    key="selected_timeframe",
                )
            with c_mode:
                data_mode = st.segmented_control(
                    "Data source",
                    options=["Live Data", "Historical Data"],
                    default="Live Data",
                    required=True,
                    key="nse_data_mode",
                )

            selected_date = None
            if data_mode == "Historical Data":
                selected_date = st.date_input("Select historical date", value=datetime.now(IST).date(), key="nse_hist_date")

            def _render_live_panels():
                copy_slot = st.empty()
                snap = []
                render_vix_line()

                # Requirement 2: One-line Advance / Decline Ratio for each of the 4 indices
                render_nifty_candle_dot()
                st.markdown("#### 📈 Index Advance / Decline Ratio")
                ad_list = fetch_all_advance_declines()
                render_ad_table(ad_list)
                snap.append(snapshot_ad_text(ad_list))

                # Nifty 50 Spot vs 9:15 AM - 9:45 AM Range Line
                render_opening_range_table()
                snap.append(snapshot_opening_range_text())

                # Top 7 Heavyweight Stocks
                st.markdown(f"#### 🏢 The Top 8 Heavyweight Stocks ({symbol})")
                top8 = fetch_top7_heavyweights(symbol)
                if top8:
                    st.markdown(heatmap_html(top8, datetime.now(IST)), unsafe_allow_html=True)
                    snap.append(snapshot_heavyweights_text(symbol, top8))
                    st.caption(
                        f"{symbol} weights: {top8[0]['weight_note'] or 'n/a'}. First/second 30m and last 30m / 60m figures are candle open-to-close (last 30m / 60m = the most recent completed 2 / 4 candles). "
                        "▲/▼ on 9 EMA and VWAP means price is above/below. * = candle still forming."
                    )
                else:
                    st.info(f"Heavyweight data is not available for {symbol} right now.")

                # Sectoral Position Table (%)
                st.markdown("### 🏭 Sectoral Current Position (%)")
                sector_df = fetch_sectoral_positions()
                sector_keys = [sector_sort_key(n) for n in sector_df["Sector"]]
                order = sorted(range(len(sector_keys)), key=sector_keys.__getitem__)
                metrics = fetch_sector_metrics()  # same order as SECTOR_SPECS, like sector_df
                cards, text_rows = [], []
                for i in order:
                    name, m = sector_df["Sector"].iloc[i], metrics[i]
                    weight = SECTOR_WEIGHTS.get(name)
                    chg = pd.to_numeric(sector_df["Change (%)"].iloc[i], errors="coerce")
                    chg = None if pd.isna(chg) else float(chg)
                    cards.append((name, "" if weight is None else f"{weight:.2f}%", chg, m))
                    text_rows.append({"Sector": with_weight(name, SECTOR_WEIGHTS),
                                      **{label: _arrow_pct(m[key], key in m["forming"]) for label, key in SECTOR_WINDOWS},
                                      "Change (%)": _signed(chg)})
                st.markdown(sideways_cards_html(cards, SECTOR_WINDOWS, fixed_four=True), unsafe_allow_html=True)
                sector_df = pd.DataFrame(text_rows)
                snap.append("SECTORAL CURRENT POSITION (%) (Sector weight in NIFTY 50 in brackets)\n" + sector_df.to_string(index=False))
                st.caption("Bracketed figures: NIFTY 50 sector weight, factsheet of 30-Nov-2026. Nifty Bank and FinNifty are pinned to the top; the rest are sorted by weight. Opening windows are open-to-close of 15-minute candles from 09:15 (* = still forming); Day Change (%) is vs previous close.")

                # Three Trending OI Tables (Current Week, Next Week, Current Month)
                target_date = (
                    selected_date.strftime("%Y-%m-%d")
                    if (data_mode == "Historical Data" and selected_date)
                    else datetime.now(IST).strftime("%Y-%m-%d")
                )

                if data_mode == "Live Data":
                    existing_cw = fetch_from_sqlite_historical(symbol, target_date, expiry_type="current_week")
                    existing_nw = fetch_from_sqlite_historical(symbol, target_date, expiry_type="next_week")
                    existing_cm = fetch_from_sqlite_historical(symbol, target_date, expiry_type="current_month")
                    checked_keys = st.session_state.setdefault("_initial_oi_checked", set())
                    check_key = f"{symbol}:{target_date}"
                    needs_initial = (not existing_cw) or (
                        check_key not in checked_keys and (not existing_nw or not existing_cm)
                    )
                    if needs_initial and (is_market_open()[0] or bypass_market_hours):
                        checked_keys.add(check_key)
                        with st.spinner(f"Fetching initial multi-expiry OI snapshot for {symbol}..."):
                            spot_val = get_live_stock_quote(symbol).get("ltp", 0.0)
                            exp_data = fetch_multi_expiry_oi(symbol)
                            now_str = datetime.now(IST).strftime("%H:%M:00")
                            for exp_type, m in exp_data.items():
                                rec = {
                                    "date": target_date,
                                    "time": now_str,
                                    "symbol": symbol,
                                    "expiry_type": exp_type,
                                    "expiry_date": m["expiry_date"],
                                    "spot_price": spot_val,
                                    "total_ce_oi": m["total_ce_oi"],
                                    "total_pe_oi": m["total_pe_oi"],
                                    "pcr": m["pcr"],
                                }
                                insert_to_sqlite(symbol, rec)
                                insert_to_supabase(symbol, rec)

                if symbol in OI_ERRORS:
                    st.error(f"No live OI for {symbol}: {OI_ERRORS[symbol]}")
                with st.expander("🩺 OI data source check"):
                    if st.button("Test OI data sources", key="test_oi_sources"):
                        st.code("\n".join(test_oi_sources(symbol)))

                oi_col_cfg = get_trending_oi_column_config()
                oi_records = {
                    exp_type: _load_records_for_view(symbol, target_date, exp_type, db_source)
                    for exp_type, _, _ in EXPIRY_TYPES
                }
                latest_expiry = {
                    exp_type: max((str(r.get("expiry_date") or "") for r in rows), default="")
                    for exp_type, rows in oi_records.items()
                }
                same_expiry = latest_expiry["next_week"]
                if same_expiry in ("", "Latest") or same_expiry != latest_expiry["current_month"]:
                    same_expiry = None

                for exp_type, _, heading in EXPIRY_TYPES:
                    recs = oi_records[exp_type]
                    df_oi = build_trending_oi_df(recs, timeframe)
                    expiry_text = ""
                    if not df_oi.empty:
                        expiry = pd.to_datetime(df_oi["Expiry Date"].iloc[0], format="%Y-%m-%d", errors="coerce")
                        expiry_text = f" · {expiry:%d-%b-%Y}" if pd.notna(expiry) else ""
                        df_oi = df_oi.drop(columns=["Expiry Date"])
                        if symbol == "NIFTY":  # show quantity, not lots
                            df_oi["Total CE OI"] *= NIFTY_LOT_SIZE
                            df_oi["Total PE OI"] *= NIFTY_LOT_SIZE
                            df_oi["Diff in OI"] = [format_diff_symbol(v) for v in df_oi["Total PE OI"] - df_oi["Total CE OI"]]
                        text_df = df_oi
                        if exp_type == "current_week":
                            text_df = df_oi.assign(Strength=[f"{oi_strength(c, p):+.0f}%" for c, p in
                                                             zip(df_oi["Total CE OI"], df_oi["Total PE OI"])])
                        snap.append(f"{heading}{expiry_text} ({symbol}, {target_date}, {timeframe})\n"
                                    + text_df.to_string(index=False))
                    st.markdown(f"### {heading}{expiry_text}")
                    if same_expiry and exp_type in ("next_week", "current_month"):
                        note = (f"Next Week and Current Month expiries are the same ({same_expiry}), "
                                "so both tables show the same contract.")
                        st.warning(note, icon="ℹ️")
                        snap.append(f"NOTE: {note}")
                    if df_oi.empty:
                        st.info(f"No records available yet for {exp_type.replace('_', ' ')} ({symbol} on {target_date}).")
                    elif exp_type == "current_week":
                        breaks = nifty_breaks_for(df_oi, target_date) if symbol == "NIFTY" else None
                        st.markdown(trending_oi_html(df_oi, breaks), unsafe_allow_html=True)
                    else:
                        st.dataframe(
                            style_trending_oi_table(df_oi),
                            column_config={k: v for k, v in oi_col_cfg.items() if k in df_oi.columns},
                            width="stretch",
                            hide_index=True,
                            row_height=38,
                            alt=f"{heading} for {symbol} on {target_date}",
                        )

                render_nifty_agent()
                render_nifty_trend_table()
                render_top3_oi_table(symbol, target_date, data_mode == "Live Data")

                render_copy_snapshot(copy_slot, symbol, data_mode, snap)

                with COLLECTOR_STATE_LOCK:
                    snap_state = dict(COLLECTOR_STATE)
                st.caption(
                    f"Last auto-fetch: {snap_state['last_fetch_at'] or 'Running initial cycle...'} | "
                    f"Google Sheet sync: {snap_state['last_gsheet_status']}"
                )

            ui_refresh_sec = st.session_state.get("ui_refresh_choice", 30) if data_mode == "Live Data" else None

            if hasattr(st, "fragment") and data_mode == "Live Data":
                @st.fragment(run_every=ui_refresh_sec)
                def _auto_refresh_fragment():
                    _render_live_panels()
                    render_auto_refresh_watchdog(ui_refresh_sec)

                _auto_refresh_fragment()
            else:
                _render_live_panels()
                render_auto_refresh_watchdog(None)

    if tab_stocks.open:
        with tab_stocks:
            def _render_stock_panels():
                stock_copy_slot = st.empty()
                stock_snap = []
                stock_snap.append(structure_scanner.render(fetch_fno_symbols, fetch_candles.__wrapped__, YF_ALIAS))
                render_divergence_table()
                stock_snap.append(snapshot_divergence_text())

                render_fno_scorecards()
                stock_snap.append(snapshot_scorecard_text())
                stock_snap.append(render_rs_section())
                render_copy_snapshot(
                    stock_copy_slot, "", "", stock_snap,
                    header=f"STOCKS SNAPSHOT | {datetime.now(IST).strftime('%d-%b-%Y %H:%M:%S')} IST",
                )

            stocks_refresh_sec = st.session_state.get("ui_refresh_choice", 30)
            if hasattr(st, "fragment"):
                @st.fragment(run_every=stocks_refresh_sec)
                def _stocks_auto_refresh_fragment():
                    _render_stock_panels()
                    render_auto_refresh_watchdog(stocks_refresh_sec)

                _stocks_auto_refresh_fragment()
            else:
                _render_stock_panels()
                render_auto_refresh_watchdog(None)

    if tab_score.open:
        with tab_score:
            score_refresh_sec = max(60, st.session_state.get("ui_refresh_choice", 30) or 60)
            if hasattr(st, "fragment"):
                @st.fragment(run_every=score_refresh_sec)
                def _score_auto_refresh_fragment():
                    render_scorecard()
                    render_auto_refresh_watchdog(score_refresh_sec)

                _score_auto_refresh_fragment()
            else:
                render_scorecard()
                render_auto_refresh_watchdog(None)

    if tab_mcx.open:
        with tab_mcx:
            mcx_col1, mcx_col2, mcx_col3 = st.columns([1.2, 1, 1], vertical_alignment="bottom")
            with mcx_col1:
                mcx_filter = st.selectbox(
                    "Select commodity",
                    options=["ALL"] + [c["symbol"] for c in MCX_COMMODITIES],
                    format_func=lambda x: "All 8 Commodities" if x == "ALL" else MCX_SYMBOL_LABELS.get(x, x),
                    index=0,
                    key="mcx_selected_commodity",
                )
            with mcx_col2:
                mcx_mode = st.segmented_control(
                    "Commodity data source",
                    options=["Live Data", "Historical Data"],
                    default="Live Data",
                    required=True,
                    key="mcx_data_mode",
                )
            with mcx_col3:
                manual_mcx_fetch = st.button(
                    "Fetch MCX hourly snapshot now",
                    icon=":material/refresh:",
                    key="mcx_manual_fetch",
                    width="stretch",
                )

            mcx_hist_date = None
            if mcx_mode == "Historical Data":
                mcx_hist_date = st.date_input("Select MCX date", value=datetime.now(IST).date(), key="mcx_hist_date")

            st.caption(dhan_token_status())
            st.caption(
                "Option chain OI is read from mcxindia.com once an hour through an off-screen browser (needs Playwright). "
                "Dhan credentials in the sidebar are an optional backup. Full strike data is saved in mcx_snapshots."
            )

            if manual_mcx_fetch:
                with st.spinner("Fetching MCX commodity option chain hourly snapshot..."):
                    targets = None if mcx_filter == "ALL" else [mcx_filter]
                    saved_mcx, mcx_msg = collect_mcx_commodities_once(target_symbols=targets)
                    with COLLECTOR_STATE_LOCK:
                        COLLECTOR_STATE["last_mcx_status"] = mcx_msg
                        COLLECTOR_STATE["last_mcx_fetch_at"] = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
                if saved_mcx > 0:
                    st.success(mcx_msg)
                else:
                    st.warning(mcx_msg)

            def _render_mcx_panels():
                target_mcx_date = (
                    mcx_hist_date.strftime("%Y-%m-%d")
                    if (mcx_mode == "Historical Data" and mcx_hist_date)
                    else datetime.now(IST).strftime("%Y-%m-%d")
                )
                meta_map = fetch_mcx_contract_metadata()
                yf_quotes = fetch_mcx_yf_ref_prices()
                all_mcx_recs = fetch_mcx_from_sqlite(target_mcx_date, commodity="ALL")

                # Auto-populate initial hourly snapshot once if Dhan credentials are configured
                if mcx_mode == "Live Data" and get_dhan_secrets():
                    current_hr = datetime.now(IST).strftime("%H:00:00")
                    has_current_hr = any(r.get("time") == current_hr for r in all_mcx_recs)
                    mcx_init_set = st.session_state.setdefault("_mcx_initial_checked", set())
                    hr_key = f"{target_mcx_date}:{current_hr}"
                    if (not has_current_hr) and (hr_key not in mcx_init_set) and (is_mcx_market_open()[0] or bypass_market_hours):
                        mcx_init_set.add(hr_key)
                        with st.spinner("Capturing hourly MCX Option Chain OI snapshot..."):
                            collect_mcx_commodities_once()
                        all_mcx_recs = fetch_mcx_from_sqlite(target_mcx_date, commodity="ALL")

                mcx_col_cfg = get_mcx_column_config()

                st.markdown("### 🪙 MCX Commodities Overview — Latest Hourly Snapshot & Expiry Dates")
                summary_df = build_mcx_summary_df(meta_map, all_mcx_recs, yf_quotes=yf_quotes)
                st.dataframe(
                    style_mcx_table(summary_df),
                    column_config=mcx_col_cfg,
                    width="stretch",
                    hide_index=True,
                    row_height=38,
                    alt="Latest hourly MCX commodity option chain OI and active expiry dates for Gold, Silver, Crude Oil, and Natural Gas contracts",
                )

                st.markdown("### ⏱️ Hourly Option Chain OI History (With Date & Expiry)")
                filtered_recs = (
                    all_mcx_recs
                    if mcx_filter == "ALL"
                    else [r for r in all_mcx_recs if str(r.get("commodity", "")).upper() == mcx_filter]
                )
                hourly_df = build_mcx_hourly_df(filtered_recs)
                if hourly_df.empty:
                    st.info(
                        f"No hourly MCX option chain OI records saved yet for {target_mcx_date}. "
                        "Hourly snapshots are captured automatically once Dhan API credentials are configured."
                    )
                else:
                    st.dataframe(
                        style_mcx_table(hourly_df),
                        column_config=mcx_col_cfg,
                        width="stretch",
                        hide_index=True,
                        row_height=38,
                        alt=f"Hourly MCX commodity option chain OI history for {mcx_filter} on {target_mcx_date}",
                    )

                with COLLECTOR_STATE_LOCK:
                    snap_state = dict(COLLECTOR_STATE)
                st.caption(
                    f"MCX hourly collector: {snap_state['last_mcx_status']} | "
                    f"Last MCX fetch: {snap_state['last_mcx_fetch_at'] or 'Pending'}"
                )

            if hasattr(st, "fragment") and mcx_mode == "Live Data":
                @st.fragment(run_every=300)
                def _mcx_auto_refresh_fragment():
                    _render_mcx_panels()

                _mcx_auto_refresh_fragment()
            else:
                _render_mcx_panels()


def run_cli_collector():
    """Headless mode: python app.py --collector"""
    print(f"[{datetime.now(IST).strftime('%Y-%m-%d %H:%M:%S IST')}] Starting headless NSE OI collector & Google Sheets sync...")
    start_ml_logger()
    _background_collector_loop()


if __name__ == "__main__":
    if "--collector" in sys.argv:
        run_cli_collector()
    else:
        run_streamlit_ui()
