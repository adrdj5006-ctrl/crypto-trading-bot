import os
import json
import time
import threading
import logging
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests
import numpy as np
import pandas as pd
from flask import Flask, jsonify, render_template

# ==========================================================
# MARKET BRAIN AI (v2 Strategy Port)
# Coins: BTCUSDT (Bitcoin) + ETHUSDT (Ethereum)
# Strategy: 20-candle High/Low + Body break & next-candle
# confirmation with counter-trend block + 1H EMA context.
# Paper trading only. No real orders are placed.
# ==========================================================

app = Flask(__name__)

# ---------------- CONFIGURATION ----------------

APP_NAME = "MARKET BRAIN AI"
PORT = int(os.environ.get("PORT", "5000"))

SCAN_SECONDS = int(os.environ.get("SCAN_SECONDS", "60"))
CANDLE_LIMIT = 250
MAX_NEW_TRADES_PER_SCAN = 2
MAX_OPEN_TRADES = 2

LOOKBACK = 20
SL_SWING_LOOKBACK = 20
SL_ATR_MULT = 0.50
ATR_PERIOD = 14
HTF_FAST_EMA = 20
HTF_SLOW_EMA = 50
MIN_RR = 2.0
MAX_HOLD_BARS = 288

BINANCE_BASE = os.environ.get(
    "BINANCE_BASE",
    "https://data-api.binance.vision"
).rstrip("/")

# BTC (Bitcoin) and ETH (Ethereum; Binance has no lithium spot pair).
SYMBOLS = [
    "BTCUSDT",
    "ETHUSDT",
]

TIMEFRAMES = ["1d", "4h", "1h", "15m"]
PKT = ZoneInfo("Asia/Karachi")

DATA_DIR = os.environ.get("DATA_DIR", "market_brain_data")
os.makedirs(DATA_DIR, exist_ok=True)

STATE_FILE = os.path.join(DATA_DIR, "bot_state.json")
TRADES_FILE = os.path.join(DATA_DIR, "paper_trades.json")
DASHBOARD_FILE = os.environ.get("DASHBOARD_FILE", "dashboard.json")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)
logger = logging.getLogger("market_brain")

session = requests.Session()
session.headers.update({
    "User-Agent": "MARKET-BRAIN-AI/3.2-v2"
})

# ---------------- GLOBAL STATE ----------------

lock = threading.RLock()

state = {
    "app": APP_NAME,
    "status": "STARTING",
    "last_scan": None,
    "last_error": None,
    "market": {},
    "signals": [],
    "logs": [],
    "scan_count": 0
}

trades = {
    "active": [],
    "closed": []
}


# ---------------- TIME HELPERS ----------------

def now_utc():
    return datetime.now(timezone.utc)


def now_pkt():
    return datetime.now(PKT).isoformat(timespec="seconds")


# ---------------- PERSISTENT DATA ----------------

def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return default


def save_json(path, data):
    temporary = path + ".tmp"
    try:
        with open(temporary, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(temporary, path)
    except OSError:
        logger.exception("Could not save %s", path)


def load_saved_data():
    global state, trades

    saved_state = load_json(STATE_FILE, {})
    saved_trades = load_json(TRADES_FILE, {})

    if isinstance(saved_state, dict):
        state.update(saved_state)

    if isinstance(saved_trades, dict):
        active = saved_trades.get("active", [])
        closed = saved_trades.get("closed", [])
        trades["active"] = active if isinstance(active, list) else []
        trades["closed"] = closed if isinstance(closed, list) else []

    state.setdefault("app", APP_NAME)
    state.setdefault("status", "STARTING")
    state.setdefault("last_scan", None)
    state.setdefault("last_error", None)
    state.setdefault("market", {})
    state.setdefault("signals", [])
    state.setdefault("logs", [])
    state.setdefault("scan_count", 0)

    if not isinstance(state["market"], dict):
        state["market"] = {}
    if not isinstance(state["signals"], list):
        state["signals"] = []
    if not isinstance(state["logs"], list):
        state["logs"] = []


def save_all():
    with lock:
        save_json(STATE_FILE, state)
        save_json(TRADES_FILE, trades)


def add_log(message, level="INFO"):
    with lock:
        logs = state.setdefault("logs", [])
        logs.insert(0, {
            "time": now_pkt(),
            "level": level,
            "message": str(message)
        })
        state["logs"] = logs[:100]


def performance_summary():
    with lock:
        closed = list(trades["closed"])
        active = list(trades["active"])

    wins = sum(1 for t in closed if t.get("result") == "WIN")
    losses = sum(1 for t in closed if t.get("result") == "LOSS")
    total = wins + losses

    return {
        "wins": wins,
        "losses": losses,
        "closed_trades": len(closed),
        "active_trades": len(active),
        "win_rate": round(wins / total * 100, 2) if total else 0.0,
        "total_pnl_percent": round(
            sum(float(t.get("pnl_percent") or 0) for t in closed),
            4
        )
    }


def save_dashboard_json():
    with lock:
        payload = {
            "app": APP_NAME,
            "status": state.get("status", "UNKNOWN"),
            "last_scan": state.get("last_scan"),
            "server_time_pkt": now_pkt(),
            "symbols_count": len(SYMBOLS),
            "signals": list(state.get("signals", [])),
            "market": dict(state.get("market", {})),
            "active_trades": list(trades.get("active", [])),
            "closed_trades": list(trades.get("closed", [])[:100]),
            "performance": performance_summary(),
            "logs": list(state.get("logs", [])[:50])
        }

    path = os.path.abspath(DASHBOARD_FILE)
    temporary = path + ".tmp"
    try:
        with open(temporary, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False, allow_nan=False)
        os.replace(temporary, path)
        logger.info("Dashboard JSON updated: %s", path)
    except (OSError, TypeError, ValueError):
        logger.exception("Could not export dashboard JSON")
        raise


# ---------------- BINANCE MARKET DATA ----------------

def get_candles(symbol, interval, limit=CANDLE_LIMIT):
    for base in (BINANCE_BASE, "https://api.binance.com"):
        try:
            response = session.get(
                base.rstrip("/") + "/api/v3/klines",
                params={"symbol": symbol, "interval": interval, "limit": limit},
                timeout=15
            )
            response.raise_for_status()
            rows = response.json()
            if not rows:
                continue

            columns = [
                "open_time", "open", "high", "low", "close",
                "volume", "close_time", "quote_volume",
                "trades", "taker_buy_base", "taker_buy_quote",
                "ignore"
            ]
            df = pd.DataFrame(rows, columns=columns)
            for col in (
                "open", "high", "low", "close",
                "volume", "quote_volume",
                "taker_buy_base", "taker_buy_quote"
            ):
                df[col] = pd.to_numeric(df[col], errors="coerce")

            df["open_time"] = pd.to_datetime(df["open_time"], unit="ms", utc=True)
            df["close_time"] = pd.to_datetime(df["close_time"], unit="ms", utc=True)
            df = df[df["close_time"] <= pd.Timestamp.now(tz="UTC")]
            return df.dropna().reset_index(drop=True)
        except Exception:
            continue

    raise ValueError(f"No candles returned for {symbol} {interval}")


# ---------------- v2 STRATEGY ENGINE ----------------

def calc_atr(df, period=ATR_PERIOD):
    prev = df["close"].shift(1)
    tr = pd.concat(
        [(df["high"] - df["low"]), (df["high"] - prev).abs(), (df["low"] - prev).abs()],
        axis=1
    ).max(axis=1)
    return tr.rolling(period, min_periods=period).mean()


def prepare_v2_signals(d5, d1h):
    h1 = d1h.sort_values("close_time").copy()
    h1["ema_fast"] = h1["close"].ewm(span=HTF_FAST_EMA, adjust=False).mean()
    h1["ema_slow"] = h1["close"].ewm(span=HTF_SLOW_EMA, adjust=False).mean()
    h1["htf_dir"] = np.where(
        h1["ema_fast"] > h1["ema_slow"],
        "BUY",
        np.where(h1["ema_fast"] < h1["ema_slow"], "SELL", None)
    )

    m5 = d5.sort_values("close_time").reset_index(drop=True)
    df = pd.merge_asof(m5, h1[["close_time", "htf_dir"]], on="close_time", direction="backward")
    df["atr"] = calc_atr(df).fillna(0.0)
    df["body_top"] = np.maximum(df["open"], df["close"])
    df["body_bot"] = np.minimum(df["open"], df["close"])

    sig_list = ["NONE"] * len(df)
    setup_list = ["NONE"] * len(df)
    active_break_dir = None

    for i in range(max(LOOKBACK, ATR_PERIOD) + 2, len(df)):
        prev = df.iloc[i - LOOKBACK:i]
        res_level = float(prev.high.max())
        sup_level = float(prev.low.min())
        body_res_level = float(prev.body_top.max())
        body_sup_level = float(prev.body_bot.min())

        prev_row = df.iloc[i - 1]
        c_prev = float(prev_row.close)
        body_top_prev = float(prev_row.body_top)
        body_bot_prev = float(prev_row.body_bot)

        h = float(df.high.iloc[i])
        l = float(df.low.iloc[i])
        c = float(df.close.iloc[i])
        body_top_curr = float(df.body_top.iloc[i])
        body_bot_curr = float(df.body_bot.iloc[i])

        buy_sweep = (l < sup_level) and (c > sup_level)
        sell_sweep = (h > res_level) and (c < res_level)

        prev_broke_res = (c_prev > res_level) and (body_top_prev > body_res_level)
        prev_broke_sup = (c_prev < sup_level) and (body_bot_prev < body_sup_level)
        curr_holds_res = (c > res_level) and (body_top_curr > body_res_level)
        curr_holds_sup = (c < sup_level) and (body_bot_curr < body_sup_level)

        if prev_broke_res and curr_holds_res:
            active_break_dir = "BUY"
            sig_list[i] = "BUY"
            setup_list[i] = "SR_BODY_BREAK_BUY"
            continue

        if prev_broke_sup and curr_holds_sup:
            active_break_dir = "SELL"
            sig_list[i] = "SELL"
            setup_list[i] = "SR_BODY_BREAK_SELL"
            continue

        if active_break_dir == "BUY" and (c < sup_level) and (body_bot_curr < body_sup_level):
            active_break_dir = None
        elif active_break_dir == "SELL" and (c > res_level) and (body_top_curr > body_res_level):
            active_break_dir = None

        trend = df.htf_dir.iloc[i]
        candidate = None
        if buy_sweep and trend == "BUY":
            candidate = "BUY"
        elif sell_sweep and trend == "SELL":
            candidate = "SELL"

        if candidate and active_break_dir and candidate != active_break_dir:
            sig_list[i] = "NONE"
            setup_list[i] = f"BLOCKED_AGAINST_{active_break_dir}"
        elif candidate:
            sig_list[i] = candidate
            setup_list[i] = "SWEEP"

    df["signal"] = sig_list
    df["setup_type"] = setup_list
    return df


def build_v2_levels(df, sig, entry, atr):
    recent = df.iloc[max(0, len(df) - SL_SWING_LOOKBACK):]
    buffer = max(atr * SL_ATR_MULT, entry * 0.00005)
    if sig == "BUY":
        sl = float(recent["low"].min()) - buffer
        risk_abs = entry - sl
        tp = entry + MIN_RR * risk_abs
    else:
        sl = float(recent["high"].max()) + buffer
        risk_abs = sl - entry
        tp = entry - MIN_RR * risk_abs
    return sl, tp, risk_abs


def summarize_tf(df):
    last = df.iloc[-1]
    ema20 = float(df["close"].ewm(span=20, adjust=False).mean().iloc[-1])
    ema50 = float(df["close"].ewm(span=50, adjust=False).mean().iloc[-1])
    bias = "BULLISH" if ema20 > ema50 else "BEARISH" if ema20 < ema50 else "NEUTRAL"
    recent = df.iloc[-LOOKBACK:]
    return {
        "bias": bias,
        "price": float(last["close"]),
        "ema20": ema20,
        "ema50": ema50,
        "support": float(recent["low"].min()),
        "resistance": float(recent["high"].max()),
        "close_time": str(last["close_time"])
    }


# ---------------- PAPER TRADE TRACKER ----------------

def has_active_trade_for_symbol(symbol):
    with lock:
        return any(
            t.get("symbol") == symbol and t.get("status") == "ACTIVE"
            for t in trades["active"]
        )


def create_paper_trade(signal):
    with lock:
        if has_active_trade_for_symbol(signal["symbol"]):
            return False
        if len(trades["active"]) >= MAX_OPEN_TRADES:
            return False

        trade = dict(signal)
        trade["id"] = f"{signal['symbol']}-{signal['direction']}-{int(time.time())}"
        trade["status"] = "ACTIVE"
        trade["opened_at"] = now_pkt()
        trade["exit_price"] = None
        trade["pnl_percent"] = None
        trade["current_price"] = trade["entry"]
        trades["active"].insert(0, trade)

    add_log(
        f"NEW v2 PAPER TRADE: {trade['symbol']} {trade['direction']} "
        f"({trade.get('setup_type')})"
    )
    save_all()
    return True


def close_trade(trade_id, exit_price, outcome):
    with lock:
        trade = next((item for item in trades["active"] if item.get("id") == trade_id), None)
        if trade is None:
            return

        trades["active"].remove(trade)
        entry = float(trade["entry"])
        pnl = (exit_price - entry) / entry * 100 if trade["direction"] == "BUY" else (entry - exit_price) / entry * 100

        trade["exit_price"] = float(exit_price)
        trade["current_price"] = float(exit_price)
        trade["pnl_percent"] = round(pnl, 4)
        trade["result"] = outcome
        trade["status"] = "CLOSED"
        trade["closed_at"] = now_pkt()

        trades["closed"].insert(0, trade)
        trades["closed"] = trades["closed"][:1000]

    add_log(f"TRADE CLOSED: {trade['symbol']} {outcome} PnL {trade['pnl_percent']}%")
    save_all()


def update_paper_trades():
    with lock:
        active_snapshot = [dict(t) for t in trades["active"]]

    for trade in active_snapshot:
        symbol = trade["symbol"]
        try:
            response = session.get(
                BINANCE_BASE + "/api/v3/ticker/price",
                params={"symbol": symbol},
                timeout=10
            )
            response.raise_for_status()
            price = float(response.json()["price"])
        except Exception as exc:
            logger.warning("Price update failed for %s: %s", symbol, exc)
            continue

        direction = trade["direction"]
        stop = float(trade["stop_loss"])
        target = float(trade["take_profit"])
        entry = float(trade["entry"])
        outcome = None

        if direction == "BUY":
            if price <= stop:
                outcome = "LOSS"
            elif price >= target:
                outcome = "WIN"
            pnl = (price - entry) / entry * 100
        else:
            if price >= stop:
                outcome = "LOSS"
            elif price <= target:
                outcome = "WIN"
            pnl = (entry - price) / entry * 100

        opened_ts = pd.to_datetime(trade.get("opened_at"), errors="coerce")
        if pd.notna(opened_ts):
            if opened_ts.tzinfo is None:
                opened_ts = opened_ts.tz_localize(PKT)
            bars = int((datetime.now(PKT) - opened_ts).total_seconds() // 300)
            if outcome is None and bars >= MAX_HOLD_BARS:
                outcome = "WIN" if pnl > 0 else "LOSS"

        with lock:
            for current in trades["active"]:
                if current.get("id") == trade.get("id"):
                    current["current_price"] = price
                    current["pnl_percent"] = round(pnl, 4)
                    break

        if outcome:
            close_trade(trade["id"], price, outcome)

    save_all()


# ---------------- MARKET SCANNER ----------------

def scan_symbol(symbol):
    d5 = get_candles(symbol, "5m", CANDLE_LIMIT)
    d1h = get_candles(symbol, "1h", 180)
    d15 = get_candles(symbol, "15m", 100)
    d4h = get_candles(symbol, "4h", 100)
    d1d = get_candles(symbol, "1d", 100)

    df = prepare_v2_signals(d5, d1h)
    last = df.iloc[-1]
    price = float(last["close"])
    sig = str(last["signal"])
    setup_type = str(last["setup_type"])

    signal = None
    if sig in ("BUY", "SELL"):
        atr = float(last["atr"]) if np.isfinite(last["atr"]) else 0.0
        sl, tp, risk = build_v2_levels(df, sig, price, atr)
        if risk > 0 and np.isfinite(risk):
            score = 85 if "SR_BODY_BREAK" in setup_type else 72
            signal = {
                "symbol": symbol,
                "direction": sig,
                "score": score,
                "entry": price,
                "stop_loss": round(sl, 4),
                "take_profit": round(tp, 4),
                "risk_reward": MIN_RR,
                "setup_type": setup_type,
                "reasons": [setup_type, f"1H EMA: {last['htf_dir'] or 'NONE'}"],
                "status": "SIGNAL",
                "created_at": now_pkt(),
                "timeframe": "5M"
            }

    tf_summary = {
        "1d": summarize_tf(d1d),
        "4h": summarize_tf(d4h),
        "1h": summarize_tf(d1h),
        "15m": summarize_tf(d15),
    }

    with lock:
        state.setdefault("market", {})[symbol] = {
            "symbol": symbol,
            "price": price,
            "signal_5m": sig,
            "setup_type": setup_type,
            "timeframes": tf_summary,
            "signal": signal,
            "updated_at": now_pkt()
        }

    return signal


def scan_once():
    add_log("v2 market scan started (BTCUSDT, ETHUSDT)")
    found_signals = []

    for symbol in SYMBOLS:
        try:
            signal = scan_symbol(symbol)
            if signal:
                found_signals.append(signal)
        except Exception as exc:
            logger.warning("Scan failed for %s: %s", symbol, exc)
            add_log(f"Scan failed for {symbol}: {exc}", "ERROR")
        time.sleep(0.15)

    found_signals.sort(key=lambda item: item["score"], reverse=True)

    with lock:
        state["signals"] = found_signals
        state["last_scan"] = now_pkt()
        state["scan_count"] = int(state.get("scan_count", 0)) + 1
        state["status"] = "RUNNING"
        state["last_error"] = None

    created = 0
    for signal in found_signals:
        if created >= MAX_NEW_TRADES_PER_SCAN:
            break
        if create_paper_trade(signal):
            created += 1

    update_paper_trades()

    add_log(f"Scan completed. Signals: {len(found_signals)}; new paper trades: {created}")
    save_all()
    save_dashboard_json()


def scanner_loop():
    while True:
        try:
            scan_once()
        except Exception as exc:
            logger.exception("Scanner loop error")
            with lock:
                state["status"] = "DEGRADED"
                state["last_error"] = str(exc)
            add_log("Scanner error: " + str(exc), "ERROR")
            save_all()
            try:
                save_dashboard_json()
            except Exception:
                logger.exception("Dashboard export failed")
        time.sleep(max(10, SCAN_SECONDS))


# ---------------- FLASK DASHBOARD API ----------------

@app.route("/")
def dashboard():
    return render_template("index.html")


@app.route("/api/status")
def api_status():
    with lock:
        return jsonify({
            "app": APP_NAME,
            "status": state["status"],
            "last_scan": state["last_scan"],
            "last_error": state["last_error"],
            "scan_count": state["scan_count"],
            "server_time_pkt": now_pkt(),
            "symbols_count": len(SYMBOLS),
            "symbols": SYMBOLS,
            "timeframes": TIMEFRAMES
        })


@app.route("/api/dashboard")
def api_dashboard():
    with lock:
        payload = {
            "app": APP_NAME,
            "status": state["status"],
            "last_scan": state["last_scan"],
            "server_time_pkt": now_pkt(),
            "symbols_count": len(SYMBOLS),
            "signals": list(state["signals"]),
            "market": dict(state["market"]),
            "active_trades": list(trades["active"]),
            "closed_trades": list(trades["closed"][:100]),
            "performance": performance_summary(),
            "logs": list(state["logs"][:50])
        }
    return jsonify(payload)


@app.route("/api/signals")
def api_signals():
    with lock:
        return jsonify(state["signals"])


@app.route("/api/trades")
def api_trades():
    with lock:
        return jsonify({
            "active": trades["active"],
            "closed": trades["closed"][:100],
            "performance": performance_summary()
        })


@app.route("/health")
def health():
    return jsonify({"ok": True, "time": now_pkt()})


# ---------------- STARTUP ----------------

load_saved_data()


def start_background_scanner():
    thread = threading.Thread(target=scanner_loop, daemon=True, name="market-scanner")
    thread.start()


if __name__ == "__main__":
    if os.environ.get("RUN_ONCE", "0") == "1":
        logger.info("RUN_ONCE enabled; starting one v2 market scan")
        try:
            scan_once()
        except Exception as exc:
            logger.exception("One-time scan failed")
            with lock:
                state["status"] = "DEGRADED"
                state["last_error"] = str(exc)
            add_log("One-time scan failed: " + str(exc), "ERROR")
            save_all()
            try:
                save_dashboard_json()
            except Exception:
                logger.exception("Could not export dashboard JSON")
            raise
    else:
        start_background_scanner()
        app.run(host="0.0.0.0", port=PORT, debug=False, use_reloader=False)
