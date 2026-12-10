"""
RSI Discord Alert Bot — Combined Alerts + Hourly :50 Digest
--------------------------------------------------
Two kinds of Discord alerts:

1. COMBINED ALERT (any time): when BOTH the 5-minute and 1-hour RSI (14
   period) of an instrument are below 30, or both above 70. One alert when
   it starts; the next only after it has ended and happens again.

2. HOURLY DIGEST (at :50 of every hour, 10 minutes before the 1h candle
   closes): one message listing every instrument whose 5m and/or 1h RSI is
   below 30 or above 70 at that moment, showing both RSI values.
   Times are UTC, which matches TradingView's 1h candles.

Data sources:
- TradingView (via tradingview-ta) for crypto, forex, and gold.
- Yahoo Finance for Nasdaq 100, S&P 500, US Oil, Silver and UK 100
  (RSI calculated with Wilder's method, the same formula TradingView uses).

Note on UK 100: it uses the plain cash FTSE index, so its RSI may be
unreliable outside London trading hours (8 AM-4:30 PM UK time).

You should NOT need to understand this code. Just edit the settings and
watchlists below if you want to change something.
"""

import os
import json
import threading
import requests
import pandas as pd
import yfinance as yf
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
from tradingview_ta import TA_Handler, Interval

# ======================= SETTINGS =======================

DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")

OVERSOLD = 30
OVERBOUGHT = 70
RSI_PERIOD = 14

# --- Combined alert (5m and 1h both extreme at the same time) ---
ENABLE_COMBINED_ALERTS = True

# --- Old separate alerts for each timeframe on its own ---
ALSO_ALERT_INDIVIDUAL = False

# --- Hourly digest, sent 10 minutes before the 1h candle closes ---
ENABLE_HOURLY_DIGEST = True
DIGEST_MINUTE = 50           # minute of the hour (UTC) the digest is sent
DIGEST_WINDOW_MINUTES = 4    # allows for small delays: sends if the run lands on :50 to :53
DIGEST_REQUIRE_BOTH = False  # False = list instruments where 5m OR 1h is extreme
                             # True  = list only instruments where BOTH are extreme (same direction)

STATE_FILE = "state.json"
LOG_FILE = "rsi_log.csv"
MAX_LOG_LINES = 5000

MAX_WORKERS = 10

# ---- Source 1: TradingView (crypto, forex, gold) ----
TV_WATCHLIST = [
    {"name": "BTC/USD",   "symbol": "BTCUSDT",    "exchange": "BINANCE", "screener": "crypto"},
    {"name": "ETH/USD",   "symbol": "ETHUSDT",    "exchange": "BINANCE", "screener": "crypto"},
    {"name": "XAU/USD",   "symbol": "XAUUSD",     "exchange": "OANDA",   "screener": "cfd"},
    {"name": "EUR/USD",   "symbol": "EURUSD",     "exchange": "OANDA",   "screener": "forex"},
    {"name": "GBP/USD",   "symbol": "GBPUSD",     "exchange": "OANDA",   "screener": "forex"},
    {"name": "USD/JPY",   "symbol": "USDJPY",     "exchange": "OANDA",   "screener": "forex"},
    {"name": "USD/CHF",   "symbol": "USDCHF",     "exchange": "OANDA",   "screener": "forex"},
    {"name": "AUD/USD",   "symbol": "AUDUSD",     "exchange": "FOREXCOM","screener": "forex"},
    {"name": "USD/CAD",   "symbol": "USDCAD",     "exchange": "OANDA",   "screener": "forex"},
]

TV_TIMEFRAMES = [
    {"label": "5m", "interval": Interval.INTERVAL_5_MINUTES},
    {"label": "1h", "interval": Interval.INTERVAL_1_HOUR},
]

# ---- Source 2: Yahoo Finance (indices/commodities) ----
YF_WATCHLIST = [
    {"name": "US OIL",     "ticker": "CL=F"},
    {"name": "NASDAQ 100", "ticker": "NQ=F"},
    {"name": "US 500",     "ticker": "ES=F"},
    {"name": "XAG/USD",    "ticker": "SI=F"},
    {"name": "UK 100",     "ticker": "^FTSE"},
]

YF_TIMEFRAMES = [
    {"label": "5m", "yf_interval": "5m"},
    {"label": "1h", "yf_interval": "60m"},
]

# ===========================================================================

_state_lock = threading.Lock()

# Collects the latest RSI of every instrument: {"EUR/USD": {"5m": 41.2, "1h": 55.0}, ...}
results = {}


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r") as f:
            return json.load(f)
    return {}


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


def send_discord_alert(message):
    if not DISCORD_WEBHOOK_URL:
        print("No DISCORD_WEBHOOK_URL set, skipping send. Message was:")
        print(message)
        return
    try:
        response = requests.post(DISCORD_WEBHOOK_URL, json={"content": message}, timeout=10)
        if response.status_code not in (200, 204):
            print(f"Discord error: {response.status_code} - {response.text}")
    except Exception as e:
        print(f"Failed to send Discord alert: {e}")


def log_rsi(name, timeframe_label, rsi, status):
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    line = f"{timestamp},{name},{timeframe_label},{rsi},{status}\n"

    lines = []
    if os.path.exists(LOG_FILE):
        with open(LOG_FILE, "r") as f:
            lines = f.readlines()

    lines.append(line)
    lines = lines[-MAX_LOG_LINES:]

    with open(LOG_FILE, "w") as f:
        f.writelines(lines)


def get_status(rsi):
    if rsi is None:
        return "neutral"
    if rsi <= OVERSOLD:
        return "oversold"
    elif rsi >= OVERBOUGHT:
        return "overbought"
    return "neutral"


def record_result(key, name, timeframe_label, rsi, state):
    """Stores the reading so the combined check and digest can use it later."""
    with _state_lock:
        results.setdefault(name, {})[timeframe_label] = rsi
        status = get_status(rsi)
        log_rsi(name, timeframe_label, rsi, status)

        if ALSO_ALERT_INDIVIDUAL:
            old_status = state.get(key, "neutral")
            if status != old_status and status != "neutral":
                emoji = "📉" if status == "oversold" else "📈"
                send_discord_alert(
                    f"{emoji} **{name}** ({timeframe_label}) RSI is **{rsi}** — {status.upper()}"
                )
            state[key] = status


def check_combined(state):
    """Alerts when BOTH 5m and 1h RSI are oversold, or both overbought."""
    for name, readings in results.items():
        if "5m" not in readings or "1h" not in readings:
            continue  # one timeframe failed this run, so skip and keep old state

        rsi_5m = readings["5m"]
        rsi_1h = readings["1h"]

        if rsi_5m <= OVERSOLD and rsi_1h <= OVERSOLD:
            new_status = "oversold"
        elif rsi_5m >= OVERBOUGHT and rsi_1h >= OVERBOUGHT:
            new_status = "overbought"
        else:
            new_status = "neutral"

        key = f"COMBINED_{name}"
        old_status = state.get(key, "neutral")

        if new_status != old_status and new_status != "neutral":
            emoji = "📉" if new_status == "oversold" else "📈"
            send_discord_alert(
                f"{emoji} **{name}** — 5m RSI **{rsi_5m}** and 1h RSI **{rsi_1h}** "
                f"are both {new_status.upper()}"
            )

        state[key] = new_status


def _tag(status):
    if status == "oversold":
        return " OVERSOLD"
    if status == "overbought":
        return " OVERBOUGHT"
    return ""


def send_hourly_digest(state, now=None):
    """At :50 of each hour, lists instruments with 5m and/or 1h RSI past 30/70."""
    now = now or datetime.now(timezone.utc)

    if not (DIGEST_MINUTE <= now.minute < DIGEST_MINUTE + DIGEST_WINDOW_MINUTES):
        return

    hour_key = now.strftime("%Y-%m-%d-%H")
    if state.get("DIGEST_LAST_SENT") == hour_key:
        return  # already handled this hour
    state["DIGEST_LAST_SENT"] = hour_key

    lines = []
    for name in sorted(results):
        rsi_5m = results[name].get("5m")
        rsi_1h = results[name].get("1h")
        status_5m = get_status(rsi_5m)
        status_1h = get_status(rsi_1h)

        if DIGEST_REQUIRE_BOTH:
            flagged = status_5m != "neutral" and status_5m == status_1h
        else:
            flagged = status_5m != "neutral" or status_1h != "neutral"
        if not flagged:
            continue

        statuses = {status_5m, status_1h} - {"neutral"}
        if statuses == {"oversold"}:
            emoji = "📉"
        elif statuses == {"overbought"}:
            emoji = "📈"
        else:
            emoji = "⚠️"

        text_5m = "n/a" if rsi_5m is None else f"{rsi_5m}{_tag(status_5m)}"
        text_1h = "n/a" if rsi_1h is None else f"{rsi_1h}{_tag(status_1h)}"
        lines.append(f"{emoji} **{name}** — 5m: {text_5m} | 1h: {text_1h}")

    if not lines:
        print("Hourly digest: nothing past 30/70, no message sent.")
        return

    send_discord_alert("⏰ **10 min before 1h candle close**\n" + "\n".join(lines))


def check_tv_symbol(entry, timeframe, state):
    key = f"{entry['symbol']}_{timeframe['label']}"
    try:
        handler = TA_Handler(
            symbol=entry["symbol"],
            exchange=entry["exchange"],
            screener=entry["screener"],
            interval=timeframe["interval"],
        )
        analysis = handler.get_analysis()
        rsi = round(analysis.indicators["RSI"], 2)
        print(f"{entry['name']} [{timeframe['label']}]: RSI = {rsi}")
        record_result(key, entry["name"], timeframe["label"], rsi, state)

    except Exception as e:
        print(f"Error checking {entry['name']} [{timeframe['label']}]: {e}")


def calculate_rsi(closes, period=14):
    """Wilder's RSI — the same standard method TradingView uses internally."""
    delta = closes.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)

    avg_gain = gain.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()

    rs = avg_gain / avg_loss
    rsi = 100 - (100 / (1 + rs))
    return rsi


def check_yf_symbol(entry, timeframe, state):
    key = f"{entry['ticker']}_{timeframe['label']}"
    try:
        data = yf.download(
            entry["ticker"],
            period="5d" if timeframe["yf_interval"] == "5m" else "60d",
            interval=timeframe["yf_interval"],
            progress=False,
        )
        if data.empty or len(data) < RSI_PERIOD + 1:
            print(f"Not enough data for {entry['name']} [{timeframe['label']}], skipping.")
            return

        closes = data["Close"]
        if isinstance(closes, pd.DataFrame):
            closes = closes.iloc[:, 0]

        rsi_series = calculate_rsi(closes, RSI_PERIOD)
        rsi = round(float(rsi_series.iloc[-1]), 2)
        print(f"{entry['name']} [{timeframe['label']}]: RSI = {rsi}")
        record_result(key, entry["name"], timeframe["label"], rsi, state)

    except Exception as e:
        print(f"Error checking {entry['name']} [{timeframe['label']}]: {e}")


def main():
    state = load_state()

    tasks = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        for entry in TV_WATCHLIST:
            for timeframe in TV_TIMEFRAMES:
                tasks.append(executor.submit(check_tv_symbol, entry, timeframe, state))

        for entry in YF_WATCHLIST:
            for timeframe in YF_TIMEFRAMES:
                tasks.append(executor.submit(check_yf_symbol, entry, timeframe, state))

        for task in as_completed(tasks):
            task.result()

    if ENABLE_COMBINED_ALERTS:
        check_combined(state)
    if ENABLE_HOURLY_DIGEST:
        send_hourly_digest(state)
    save_state(state)


if __name__ == "__main__":
    main()
