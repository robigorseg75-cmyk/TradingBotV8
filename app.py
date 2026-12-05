
import os
import json
import time
import uuid
import math
import logging
import threading
import copy
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from datetime import datetime, timezone, date

from flask import Flask, jsonify, render_template_string
from pybit.unified_trading import HTTP

# ============================================================
# COINSENTRA TRADING BRAIN V16.8
# BYBIT | RENDER | LIVE TRADING | LOCAL JSON
# 5M ONLY | HEDGE MODE | CROSS MARGIN
# EXCHANGE-SIDE STOP LOSS AND TAKE PROFIT
# ============================================================

VERSION = "16.8"

SYMBOLS = [
    "ETHUSDT", "XRPUSDT", "SOLUSDT",
    "SUIUSDT", "ADAUSDT", "NEARUSDT"
]

CATEGORY = "linear"
LEVERAGE = 10
MAX_POSITIONS = 3
MIN_TRADE_NOTIONAL = 100.0
DAILY_LOSS_LIMIT = 13.0
RISK_PER_TRADE = 3.0
MAX_EQUITY_EXPOSURE = 0.10

SCAN_SECONDS = 30
ENTRY_SCORE = 55
THREE_CANDLE_ENTRY_SCORE = 60
CANDLE_INTERVAL = "5"

LONG_RSI_MIN = 50
LONG_RSI_MAX = 75
SHORT_RSI_MIN = 25
SHORT_RSI_MAX = 40

STOP_LOSS_PERCENT = 0.012
TAKE_PROFIT_PERCENT = 0.015
COOLDOWN_SECONDS = 60
FEE_RATE = 0.00055
MAX_HISTORY = 500

LEARNING_FEATURES = [
    "trend_fast", "trend_slow", "rsi", "macd",
    "volume", "orderbook", "confirmation",
    "higher_timeframe", "adx", "funding",
    "open_interest"
]

LEARNING_MIN_SAMPLES = 10
LEARNING_WINDOW = 30
LEARNING_MIN_WEIGHT = 0.75
LEARNING_MAX_WEIGHT = 1.25
LEARNING_RATE = 0.15

CANDLE_PATTERN_SCORE = 8
CANDLE_STRONG_PATTERN_SCORE = 10

# ============================================================
# ENVIRONMENT AND SAFETY
# ============================================================

DATA_DIR = os.environ.get("DATA_DIR", "/tmp")
STATE_FILE = os.path.join(DATA_DIR, "coinsentra_v16.json")

BYBIT_API_KEY = os.environ.get("SJMzvavxqzLN1x7bq8", "").strip()
BYBIT_API_SECRET = os.environ.get("19ZxwySPp6rLRiEe0KHeuCQhgdwznf90pGsl", "").strip()

# Must be explicitly set to YES in Render to allow real orders.
LIVE_TRADING_ENABLED = (
    os.environ.get("LIVE_TRADING_ENABLED", "YES").strip().upper() == "YES"
)

# ============================================================
# LOGGING / APP
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
log = logging.getLogger("CoinSentra")

app = Flask(__name__)

lock = threading.RLock()
worker_lock = threading.Lock()
order_lock = threading.Lock()
worker_started = False

# ============================================================
# BYBIT CONNECTION
# ============================================================

public_api = HTTP(testnet=False, timeout=15)
private_api = None

if BYBIT_API_KEY and BYBIT_API_SECRET:
    try:
        private_api = HTTP(
            testnet=False,
            api_key=BYBIT_API_KEY,
            api_secret=BYBIT_API_SECRET,
            timeout=15
        )
    except Exception:
        log.exception("Private Bybit initialization failed")


# ============================================================
# HELPERS
# ============================================================

def now_text():
    return datetime.now(timezone.utc).isoformat()


def number(value, default=0.0):
    try:
        result = float(value)
        if math.isfinite(result):
            return result
    except (TypeError, ValueError):
        pass
    return default


def clamp(value, low, high):
    return max(low, min(high, value))


def check_bybit_result(result):
    if not isinstance(result, dict):
        raise RuntimeError("Invalid Bybit response")

    if result.get("retCode", 0) != 0:
        raise RuntimeError(
            f"Bybit error {result.get('retCode')}: "
            f"{result.get('retMsg', 'Unknown error')}"
        )

    return result


def decimal_floor(value, step):
    value = Decimal(str(value))
    step = Decimal(str(step))

    if step <= 0:
        return float(value)

    return float(
        (value / step).to_integral_value(rounding=ROUND_DOWN) * step
    )


def decimal_price(value, tick, direction):
    value = Decimal(str(value))
    tick = Decimal(str(tick))

    if tick <= 0:
        return float(value)

    rounding = ROUND_UP if direction == "UP" else ROUND_DOWN

    return float(
        (value / tick).to_integral_value(rounding=rounding) * tick
    )


def private_ready():
    return private_api is not None


def live_armed():
    return LIVE_TRADING_ENABLED and private_ready()


# ============================================================
# LEARNING
# ============================================================

def default_weights():
    return {name: 1.0 for name in LEARNING_FEATURES}


def default_learning():
    return {
        "enabled": True,
        "samples": 0,
        "updates": 0,
        "last_update": None,
        "last_result": "Waiting",
        "processed_ids": [],
        "weights": default_weights()
    }


# ============================================================
# STATE
# ============================================================

state = {
    "balance": 0.0,
    "equity": 0.0,
    "available_balance": 0.0,
    "positions": [],
    "history": [],
    "daily_pnl": 0.0,
    "daily_date": str(date.today()),
    "running": True,
    "last_scan": None,
    "last_error": None,
    "private_status": "NOT CONFIGURED",
    "account_balance": None,
    "account_equity": None,
    "available_margin": None,
    "symbols": {},
    "scan_count": 0,
    "last_closed_by_symbol": {},
    "version": VERSION,
    "learning": default_learning()
}


def state_snapshot():
    with lock:
        snapshot = copy.deepcopy(state)
    return json.loads(json.dumps(snapshot, allow_nan=False))


# ============================================================
# SAVE / LOAD
# ============================================================

def save_state():
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        snapshot = state_snapshot()
        temporary = STATE_FILE + ".tmp"

        with open(temporary, "w", encoding="utf-8") as file:
            json.dump(
                snapshot,
                file,
                ensure_ascii=False,
                allow_nan=False
            )
            file.flush()
            os.fsync(file.fileno())

        os.replace(temporary, STATE_FILE)

        try:
            fd = os.open(DATA_DIR, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except Exception:
            pass

        return True

    except Exception:
        log.exception("State save failed")
        return False


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as file:
            loaded = json.load(file)
    except FileNotFoundError:
        log.info("No previous state found")
        return
    except Exception:
        log.exception("Could not load state")
        return

    if not isinstance(loaded, dict):
        return

    with lock:
        state["history"] = [
            x for x in loaded.get("history", [])
            if isinstance(x, dict)
        ][:MAX_HISTORY]

        state["daily_pnl"] = number(loaded.get("daily_pnl"))
        state["daily_date"] = loaded.get(
            "daily_date", str(date.today())
        )
        state["running"] = bool(loaded.get("running", True))
        state["last_scan"] = loaded.get("last_scan")
        state["last_error"] = loaded.get("last_error")
        state["scan_count"] = int(number(loaded.get("scan_count")))

        symbols = loaded.get("symbols", {})
        state["symbols"] = symbols if isinstance(symbols, dict) else {}

        closed = loaded.get("last_closed_by_symbol", {})
        state["last_closed_by_symbol"] = (
            closed if isinstance(closed, dict) else {}
        )

        learning = loaded.get("learning", default_learning())
        if not isinstance(learning, dict):
            learning = default_learning()

        merged = default_learning()
        merged.update(learning)
        merged["weights"] = default_weights()

        old_weights = learning.get("weights", {})
        if not isinstance(old_weights, dict):
            old_weights = {}

        for name in LEARNING_FEATURES:
            merged["weights"][name] = clamp(
                number(old_weights.get(name), 1.0),
                LEARNING_MIN_WEIGHT,
                LEARNING_MAX_WEIGHT
            )

        if not isinstance(merged.get("processed_ids"), list):
            merged["processed_ids"] = []

        state["learning"] = merged

    log.info("Local history and learning state loaded")


def reset_daily():
    today = str(date.today())
    changed = False

    with lock:
        if state["daily_date"] != today:
            state["daily_date"] = today
            state["daily_pnl"] = 0.0
            changed = True

    if changed:
        save_state()


# ============================================================
# LEARNING ENGINE
# ============================================================

def get_learning_weights():
    with lock:
        return dict(state["learning"]["weights"])


def learning_snapshot_for_side(features, side):
    direction = 1 if side == "LONG" else -1
    return {
        name: number(features.get(name)) * direction
        for name in LEARNING_FEATURES
    }


def update_learning(trade):
    if not isinstance(trade, dict):
        return

    if trade.get("status") != "COMPLETED":
        return

    trade_id = str(trade.get("trade_id", ""))
    if not trade_id:
        return

    with lock:
        learning = state["learning"]

        if trade_id in learning["processed_ids"]:
            return

        learning["processed_ids"].append(trade_id)
        learning["processed_ids"] = learning["processed_ids"][-1000:]

        snapshot = trade.get("feature_snapshot", {})
        outcome = 1 if number(trade.get("pnl")) > 0 else -1

        for name in LEARNING_FEATURES:
            value = number(snapshot.get(name))
            if value == 0:
                continue

            learning["weights"][name] = clamp(
                learning["weights"][name]
                + LEARNING_RATE * outcome * value,
                LEARNING_MIN_WEIGHT,
                LEARNING_MAX_WEIGHT
            )

        learning["samples"] += 1
        learning["updates"] += 1
        learning["last_update"] = now_text()
        learning["last_result"] = "WIN" if outcome > 0 else "LOSS"

    save_state()


# ============================================================
# BYBIT ACCOUNT / WALLET
# ============================================================

def get_wallet():
    if not private_ready():
        raise RuntimeError("Private API not configured")

    result = check_bybit_result(
        private_api.get_wallet_balance(
            accountType="UNIFIED",
            coin="USDT"
        )
    )

    accounts = result.get("result", {}).get("list", [])
    if not accounts:
        raise RuntimeError("No Unified account returned")

    account = accounts[0]
    coins = account.get("coin", [])

    usdt = next(
        (x for x in coins if x.get("coin") == "USDT"),
        {}
    )

    # Bybit returns these Unified account values in USD.
    # USDT is treated conservatively as approximately USD 1.
    equity = number(account.get("totalEquity"))
    available = number(account.get("totalAvailableBalance"))
    wallet_balance = number(usdt.get("walletBalance"))

    if equity <= 0:
        equity = wallet_balance

    if available < 0:
        available = 0.0

    with lock:
        state["account_balance"] = wallet_balance
        state["account_equity"] = equity
        state["available_margin"] = available
        state["balance"] = equity
        state["equity"] = equity
        state["available_balance"] = available
        state["private_status"] = "CONNECTED - LIVE API"

    return {
        "wallet_balance": wallet_balance,
        "equity": equity,
        "available": available
    }


def check_private_account():
    if not private_ready():
        with lock:
            state["private_status"] = "NOT CONFIGURED"
        return

    try:
        get_wallet()
    except Exception as error:
        with lock:
            state["private_status"] = "CONNECTION FAILED"
            state["last_error"] = str(error)[:200]
        log.exception("Wallet check failed")

    save_state()


# ============================================================
# BYBIT POSITIONS
# ============================================================

def get_remote_positions():
    if not private_ready():
        raise RuntimeError("Private API not configured")

    result = check_bybit_result(
        private_api.get_positions(
            category=CATEGORY,
            settleCoin="USDT"
        )
    )

    positions = []

    for item in result.get("result", {}).get("list", []):
        qty = number(item.get("size"))

        if qty <= 0:
            continue

        side = item.get("side")
        if side not in ("Buy", "Sell"):
            continue

        positions.append({
            "symbol": item.get("symbol"),
            "side": "LONG" if side == "Buy" else "SHORT",
            "position_idx": int(number(item.get("positionIdx"))),
            "quantity": qty,
            "entry": number(item.get("avgPrice")),
            "current_price": number(item.get("markPrice")),
            "unrealized_pnl": number(item.get("unrealisedPnl")),
            "leverage": number(item.get("leverage"), LEVERAGE),
            "stop_loss": number(item.get("stopLoss")),
            "take_profit": number(item.get("takeProfit")),
            "position_value": number(item.get("positionValue")),
            "margin": number(item.get("positionIM")),
            "exchange_position": True
        })

    return positions


def reconcile_positions():
    if not private_ready():
        return

    remote = get_remote_positions()

    with lock:
        old = state["positions"]
        tracked = []

        for remote_position in remote:
            match = next(
                (
                    p for p in old
                    if p.get("symbol") == remote_position["symbol"]
                    and p.get("side") == remote_position["side"]
                    and int(number(p.get("position_idx")))
                    == remote_position["position_idx"]
                ),
                None
            )

            if match:
                updated = dict(match)
                updated.update(remote_position)
                tracked.append(updated)
            else:
                # Do not claim ownership of manual or unknown positions.
                remote_position["trade_id"] = (
                    "EXTERNAL-" + uuid.uuid4().hex[:12]
                )
                remote_position["external"] = True
                remote_position["opened"] = now_text()
                tracked.append(remote_position)

        state["positions"] = tracked

    save_state()


# ============================================================
# MARKET DATA
# ============================================================

def get_price(symbol):
    result = check_bybit_result(
        public_api.get_tickers(
            category=CATEGORY,
            symbol=symbol
        )
    )

    data = result.get("result", {}).get("list", [])
    if not data:
        raise RuntimeError("No ticker returned")

    price = number(data[0].get("lastPrice"))
    if price <= 0:
        raise RuntimeError("Invalid ticker price")

    return price


def get_candles(symbol, interval="5", limit=200):
    result = check_bybit_result(
        public_api.get_kline(
            category=CATEGORY,
            symbol=symbol,
            interval=interval,
            limit=limit
        )
    )

    raw = result.get("result", {}).get("list", [])
    candles = []

    for row in reversed(raw):
        if len(row) < 6:
            continue

        candle = {
            "time": int(row[0]),
            "open": number(row[1]),
            "high": number(row[2]),
            "low": number(row[3]),
            "close": number(row[4]),
            "volume": number(row[5])
        }

        if all(candle[k] > 0 for k in (
            "open", "high", "low", "close"
        )):
            candles.append(candle)

    completed = candles[:-1]

    if len(completed) < 60:
        raise RuntimeError("Insufficient completed 5m candles")

    return completed


def get_orderbook(symbol):
    try:
        result = check_bybit_result(
            public_api.get_orderbook(
                category=CATEGORY,
                symbol=symbol,
                limit=50
            )
        )

        book = result.get("result", {})
        bids = book.get("b", [])
        asks = book.get("a", [])

        bid_volume = sum(number(x[1]) for x in bids)
        ask_volume = sum(number(x[1]) for x in asks)
        total = bid_volume + ask_volume

        if total <= 0:
            return 0.0

        return (bid_volume - ask_volume) / total

    except Exception:
        log.exception("Orderbook error %s", symbol)
        return 0.0


def get_funding(symbol):
    try:
        result = check_bybit_result(
            public_api.get_tickers(
                category=CATEGORY,
                symbol=symbol
            )
        )

        data = result.get("result", {}).get("list", [])
        if data:
            return number(data[0].get("fundingRate"))
    except Exception:
        log.exception("Funding error %s", symbol)

    return 0.0


def get_open_interest(symbol):
    try:
        result = check_bybit_result(
            public_api.get_open_interest(
                category=CATEGORY,
                symbol=symbol,
                intervalTime="5min",
                limit=6
            )
        )

        values = [
            number(x.get("openInterest"))
            for x in result.get("result", {}).get("list", [])
        ]

        if len(values) >= 2 and values[-2] > 0:
            return (
                (values[-1] - values[-2])
                / values[-2] * 100
            )

    except Exception:
        log.exception("Open interest error %s", symbol)

    return 0.0


# ============================================================
# INDICATORS
# ============================================================

def ema_series(values, period):
    if len(values) < period:
        return [None] * len(values)

    output = [None] * len(values)
    previous = sum(values[:period]) / period
    output[period - 1] = previous
    multiplier = 2.0 / (period + 1.0)

    for i in range(period, len(values)):
        previous = (
            values[i] * multiplier
            + previous * (1.0 - multiplier)
        )
        output[i] = previous

    return output


def ema(values, period):
    series = ema_series(values, period)
    return number(series[-1]) if series else 0.0


def rsi(values, period=14):
    if len(values) < period + 1:
        return 50.0

    changes = [
        values[i] - values[i - 1]
        for i in range(1, len(values))
    ]

    gains = [max(x, 0) for x in changes]
    losses = [max(-x, 0) for x in changes]

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    for i in range(period, len(gains)):
        avg_gain = (
            avg_gain * (period - 1) + gains[i]
        ) / period
        avg_loss = (
            avg_loss * (period - 1) + losses[i]
        ) / period

    if avg_loss <= 1e-14:
        return 100.0 if avg_gain > 1e-14 else 50.0

    if avg_gain <= 1e-14:
        return 0.0

    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


def macd_details(values):
    if len(values) < 35:
        return 0.0, 0.0, 0.0

    fast = ema_series(values, 12)
    slow = ema_series(values, 26)

    macd_values = [
        fast[i] - slow[i]
        for i in range(len(values))
        if fast[i] is not None and slow[i] is not None
    ]

    signal_values = ema_series(macd_values, 9)
    line = number(macd_values[-1])
    signal = number(signal_values[-1])

    return line, signal, line - signal


def bollinger(values, period=20, multiplier=2):
    if len(values) < period:
        return 0.0, 0.0, 0.0

    subset = values[-period:]
    middle = sum(subset) / period
    variance = sum((x - middle) ** 2 for x in subset) / period
    deviation = math.sqrt(variance)

    return (
        middle + multiplier * deviation,
        middle,
        middle - multiplier * deviation
    )


def atr(candles, period=14):
    if len(candles) < period + 1:
        return 0.0

    ranges = []

    for i in range(1, len(candles)):
        c = candles[i]
        p = candles[i - 1]

        ranges.append(max(
            c["high"] - c["low"],
            abs(c["high"] - p["close"]),
            abs(c["low"] - p["close"])
        ))

    value = sum(ranges[:period]) / period

    for x in ranges[period:]:
        value = (value * (period - 1) + x) / period

    return value


def adx_approx(candles, period=14):
    if len(candles) < period * 2 + 1:
        return 0.0

    tr_values = []
    plus_dm = []
    minus_dm = []

    for i in range(1, len(candles)):
        c = candles[i]
        p = candles[i - 1]

        up = c["high"] - p["high"]
        down = p["low"] - c["low"]

        plus_dm.append(
            up if up > down and up > 0 else 0.0
        )
        minus_dm.append(
            down if down > up and down > 0 else 0.0
        )

        tr_values.append(max(
            c["high"] - c["low"],
            abs(c["high"] - p["close"]),
            abs(c["low"] - p["close"])
        ))

    tr = sum(tr_values[:period])
    plus = sum(plus_dm[:period])
    minus = sum(minus_dm[:period])
    dx = []

    def calc_dx(t, p, m):
        if t <= 1e-14:
            return 0.0
        pdi = 100 * p / t
        mdi = 100 * m / t
        total = pdi + mdi
        return 100 * abs(pdi - mdi) / total if total else 0.0

    dx.append(calc_dx(tr, plus, minus))

    for i in range(period, len(tr_values)):
        tr = tr - tr / period + tr_values[i]
        plus = plus - plus / period + plus_dm[i]
        minus = minus - minus / period + minus_dm[i]
        dx.append(calc_dx(tr, plus, minus))

    if len(dx) < period:
        return 0.0

    value = sum(dx[:period]) / period

    for x in dx[period:]:
        value = (value * (period - 1) + x) / period

    return value


def analyze_candles(candles):
    closes = [x["close"] for x in candles]
    volumes = [x["volume"] for x in candles]

    e9 = ema(closes, 9)
    e21 = ema(closes, 21)
    e50 = ema(closes, 50)

    upper, middle, lower = bollinger(closes)

    previous = volumes[-21:-1]
    average_volume = sum(previous) / len(previous) if previous else 0
    volume_ratio = (
        volumes[-1] / average_volume if average_volume > 0 else 0
    )

    macd_line, macd_signal, macd_hist = macd_details(closes)

    return {
        "price": closes[-1],
        "ema9": e9,
        "ema21": e21,
        "ema50": e50,
        "rsi": rsi(closes, 14),
        "macd": macd_line,
        "macd_signal": macd_signal,
        "macd_histogram": macd_hist,
        "bb_upper": upper,
        "bb_middle": middle,
        "bb_lower": lower,
        "volume_ratio": volume_ratio,
        "adx": adx_approx(candles, 14),
        "atr": atr(candles, 14)
    }


# ============================================================
# THREE CANDLE CONFIRMATION AND PATTERNS
# ============================================================

def three_candle_direction(candles):
    if len(candles) < 3:
        return None

    a, b, c = candles[-3:]

    bullish = (
        a["close"] > a["open"]
        and b["close"] > b["open"]
        and c["close"] > c["open"]
        and b["close"] > a["close"]
        and c["close"] > b["close"]
    )

    bearish = (
        a["close"] < a["open"]
        and b["close"] < b["open"]
        and c["close"] < c["open"]
        and b["close"] < a["close"]
        and c["close"] < b["close"]
    )

    if bullish:
        return "LONG"
    if bearish:
        return "SHORT"
    return None


def candle_parts(c):
    body = abs(c["close"] - c["open"])
    span = max(c["high"] - c["low"], 1e-12)

    return {
        "body": body,
        "range": span,
        "upper": max(0, c["high"] - max(c["open"], c["close"])),
        "lower": max(0, min(c["open"], c["close"]) - c["low"]),
        "bullish": c["close"] > c["open"],
        "bearish": c["close"] < c["open"],
        "body_ratio": body / span,
        "upper_ratio": max(
            0, c["high"] - max(c["open"], c["close"])
        ) / span,
        "lower_ratio": max(
            0, min(c["open"], c["close"]) - c["low"]
        ) / span
    }


def detect_candlestick_patterns(candles):
    result = {
        "bullish": [],
        "bearish": [],
        "neutral": [],
        "score": 0,
        "signal": "NEUTRAL",
        "display": "No pattern",
        "three_candle_direction": three_candle_direction(candles)
    }

    if len(candles) < 5:
        return result

    c1, c2, c3 = candles[-1], candles[-2], candles[-3]
    p1, p2, p3 = (
        candle_parts(c1), candle_parts(c2), candle_parts(c3)
    )

    if (
        p2["bearish"] and p1["bullish"]
        and c1["open"] <= c2["close"]
        and c1["close"] >= c2["open"]
        and p1["body"] >= p2["body"] * 1.05
    ):
        result["bullish"].append("Bullish Engulfing")

    if (
        p1["lower"] >= p1["body"] * 2
        and p1["upper"] <= p1["body"] * 0.6
        and p1["body_ratio"] <= 0.45
        and p1["lower_ratio"] >= 0.50
    ):
        result["bullish"].append("Hammer")

    if (
        p3["bearish"] and p3["body_ratio"] > 0.5
        and p2["body_ratio"] < 0.35
        and p1["bullish"]
        and c1["close"] > (c3["open"] + c3["close"]) / 2
    ):
        result["bullish"].append("Morning Star")

    if (
        p2["bullish"] and p1["bearish"]
        and c1["open"] >= c2["close"]
        and c1["close"] <= c2["open"]
        and p1["body"] >= p2["body"] * 1.05
    ):
        result["bearish"].append("Bearish Engulfing")

    if (
        p1["upper"] >= p1["body"] * 2
        and p1["lower"] <= p1["body"] * 0.6
        and p1["body_ratio"] <= 0.45
        and p1["upper_ratio"] >= 0.50
    ):
        result["bearish"].append("Shooting Star")

    if (
        p3["bullish"] and p3["body_ratio"] > 0.5
        and p2["body_ratio"] < 0.35
        and p1["bearish"]
        and c1["close"] < (c3["open"] + c3["close"]) / 2
    ):
        result["bearish"].append("Evening Star")

    if p1["body_ratio"] <= 0.10:
        result["neutral"].append("Doji")

    if p1["lower_ratio"] >= 0.55:
        result["neutral"].append("Long Lower Wick")

    if p1["upper_ratio"] >= 0.55:
        result["neutral"].append("Long Upper Wick")

    score = (
        len(result["bullish"]) * CANDLE_PATTERN_SCORE
        - len(result["bearish"]) * CANDLE_PATTERN_SCORE
    )

    if score > 0:
        result["signal"] = "BULLISH"
    elif score < 0:
        result["signal"] = "BEARISH"

    result["score"] = score

    patterns = (
        result["bullish"]
        + result["bearish"]
        + result["neutral"]
    )

    result["display"] = " | ".join(patterns) if patterns else "No pattern"

    return result


# ============================================================
# SIGNAL ENGINE
# ============================================================

def calculate_signal(five, imbalance, funding, oi_change, patterns):
    weights = get_learning_weights()

    long_score = 0.0
    short_score = 0.0
    features = {name: 0.0 for name in LEARNING_FEATURES}

    if five["ema9"] > five["ema21"]:
        features["trend_fast"] = 1
        long_score += 14 * weights["trend_fast"]
    elif five["ema9"] < five["ema21"]:
        features["trend_fast"] = -1
        short_score += 14 * weights["trend_fast"]

    if five["ema21"] > five["ema50"]:
        features["trend_slow"] = 1
        long_score += 12 * weights["trend_slow"]
    elif five["ema21"] < five["ema50"]:
        features["trend_slow"] = -1
        short_score += 12 * weights["trend_slow"]

    if LONG_RSI_MIN <= five["rsi"] <= LONG_RSI_MAX:
        features["rsi"] = 1
        long_score += 8 * weights["rsi"]
    elif SHORT_RSI_MIN <= five["rsi"] <= SHORT_RSI_MAX:
        features["rsi"] = -1
        short_score += 8 * weights["rsi"]

    if five["macd"] > 0:
        features["macd"] = 1
        long_score += 8 * weights["macd"]
    elif five["macd"] < 0:
        features["macd"] = -1
        short_score += 8 * weights["macd"]

    if five["volume_ratio"] >= 1.0:
        if five["ema9"] > five["ema21"]:
            features["volume"] = 1
            long_score += 8 * weights["volume"]
        elif five["ema9"] < five["ema21"]:
            features["volume"] = -1
            short_score += 8 * weights["volume"]

    if imbalance > 0.10:
        features["orderbook"] = 1
        long_score += 5 * weights["orderbook"]
    elif imbalance < -0.10:
        features["orderbook"] = -1
        short_score += 5 * weights["orderbook"]

    if five["ema9"] > five["ema21"]:
        features["confirmation"] = 1
        long_score += 15 * weights["confirmation"]
    elif five["ema9"] < five["ema21"]:
        features["confirmation"] = -1
        short_score += 15 * weights["confirmation"]

    if five["ema9"] > five["ema21"] > five["ema50"]:
        features["higher_timeframe"] = 1
        long_score += 20 * weights["higher_timeframe"]
    elif five["ema9"] < five["ema21"] < five["ema50"]:
        features["higher_timeframe"] = -1
        short_score += 20 * weights["higher_timeframe"]

    if five["adx"] >= 16:
        if five["ema9"] > five["ema21"]:
            features["adx"] = 1
            long_score += 6 * weights["adx"]
        elif five["ema9"] < five["ema21"]:
            features["adx"] = -1
            short_score += 6 * weights["adx"]

    if funding > 0.0005:
        features["funding"] = -1
        short_score += 2 * weights["funding"]
    elif funding < -0.0005:
        features["funding"] = 1
        long_score += 2 * weights["funding"]

    if oi_change > 0.2:
        if five["ema9"] > five["ema21"]:
            features["open_interest"] = 1
            long_score += 2 * weights["open_interest"]
        elif five["ema9"] < five["ema21"]:
            features["open_interest"] = -1
            short_score += 2 * weights["open_interest"]

    candle_score = number(patterns.get("score"))
    if candle_score > 0:
        long_score += candle_score
    elif candle_score < 0:
        short_score += abs(candle_score)

    long_score = min(100, round(long_score))
    short_score = min(100, round(short_score))

    long_confirmed = (
        LONG_RSI_MIN <= five["rsi"] <= LONG_RSI_MAX
        and five["ema9"] > five["ema21"]
        and five["ema21"] > five["ema50"]
        and five["adx"] >= 16
        and five["volume_ratio"] >= 1.0
    )

    short_confirmed = (
        SHORT_RSI_MIN <= five["rsi"] <= SHORT_RSI_MAX
        and five["ema9"] < five["ema21"]
        and five["ema21"] < five["ema50"]
        and five["adx"] >= 16
        and five["volume_ratio"] >= 1.0
    )

    signal = "WAIT"
    reason = "Standard confirmation not met"
    three = patterns.get("three_candle_direction")

    if (
        three == "LONG"
        and long_score >= THREE_CANDLE_ENTRY_SCORE
        and long_score > short_score
        and LONG_RSI_MIN <= five["rsi"] <= LONG_RSI_MAX
    ):
        signal = "LONG"
        reason = "THREE RISING CANDLES + SCORE 60+"

    elif (
        three == "SHORT"
        and short_score >= THREE_CANDLE_ENTRY_SCORE
        and short_score > long_score
        and SHORT_RSI_MIN <= five["rsi"] <= SHORT_RSI_MAX
    ):
        signal = "SHORT"
        reason = "THREE FALLING CANDLES + SCORE 60+"

    elif (
        long_score >= ENTRY_SCORE
        and long_score - short_score >= 12
        and long_confirmed
        and five["price"] > five["ema21"]
    ):
        signal = "LONG"
        reason = "STANDARD LONG CONFIRMATION"

    elif (
        short_score >= ENTRY_SCORE
        and short_score - long_score >= 12
        and short_confirmed
        and five["price"] < five["ema21"]
    ):
        signal = "SHORT"
        reason = "STANDARD SHORT CONFIRMATION"

    return {
        "long_score": long_score,
        "short_score": short_score,
        "signal": signal,
        "entry_reason": reason,
        "three_candle_direction": three,
        "features": features,
        "candle_pattern": patterns.get("display", "No pattern"),
        "candle_signal": patterns.get("signal", "NEUTRAL"),
        "candle_score": candle_score,
        "bullish_patterns": patterns.get("bullish", []),
        "bearish_patterns": patterns.get("bearish", []),
        "neutral_patterns": patterns.get("neutral", [])
    }


# ============================================================
# EXCHANGE INSTRUMENT RULES
# ============================================================

def get_instrument(symbol):
    result = check_bybit_result(
        public_api.get_instruments_info(
            category=CATEGORY,
            symbol=symbol
        )
    )

    items = result.get("result", {}).get("list", [])
    if not items:
        raise RuntimeError("Instrument information unavailable")

    item = items[0]
    lot = item.get("lotSizeFilter", {})
    price_filter = item.get("priceFilter", {})

    return {
        "qty_step": number(lot.get("qtyStep"), 0.001),
        "min_qty": number(lot.get("minOrderQty"), 0.001),
        "max_qty": number(lot.get("maxMktOrderQty"), 0),
        "min_notional": number(
            lot.get("minNotionalValue"), MIN_TRADE_NOTIONAL
        ),
        "tick": number(price_filter.get("tickSize"), 0.0001)
    }


def set_symbol_leverage(symbol):
    result = private_api.set_leverage(
        category=CATEGORY,
        symbol=symbol,
        buyLeverage=str(LEVERAGE),
        sellLeverage=str(LEVERAGE)
    )

    if result.get("retCode", 0) in (0, 110043):
        return True

    check_bybit_result(result)
    return True


# ============================================================
# COOLDOWN / ENTRY VALIDATION
# ============================================================

def symbol_in_cooldown(symbol):
    with lock:
        closed_at = number(
            state["last_closed_by_symbol"].get(symbol)
        )

    return (
        closed_at > 0
        and time.time() - closed_at < COOLDOWN_SECONDS
    )


def get_entry_block_reason(symbol, side, price):
    if not LIVE_TRADING_ENABLED:
        return "LIVE TRADING LOCKED: set LIVE_TRADING_ENABLED=YES"

    if not private_ready():
        return "Private Bybit API not configured"

    if side not in ("LONG", "SHORT") or price <= 0:
        return "Invalid trade request"

    if symbol_in_cooldown(symbol):
        return "Symbol cooldown active"

    try:
        wallet = get_wallet()
        remote = get_remote_positions()
    except Exception as error:
        return "Account/position check failed: " + str(error)[:120]

    with lock:
        if not state["running"]:
            return "Trading is stopped"

        if state["daily_pnl"] <= -DAILY_LOSS_LIMIT:
            return "Daily loss limit reached"

    if len(remote) >= MAX_POSITIONS:
        return "Maximum exchange positions reached"

    if any(p["symbol"] == symbol for p in remote):
        return "An exchange position already exists for this symbol"

    if wallet["equity"] <= 0:
        return "Invalid account equity"

    if wallet["available"] <= 0:
        return "No available cross-margin balance"

    return None


# ============================================================
# LIVE ORDER EXECUTION
# ============================================================

def confirm_exchange_position(symbol, side, position_idx):
    for attempt in range(6):
        time.sleep(0.5)

        positions = get_remote_positions()

        for position in positions:
            if (
                position["symbol"] == symbol
                and position["side"] == side
                and position["position_idx"] == position_idx
                and position["quantity"] > 0
            ):
                return position

    return None


def emergency_close(symbol, side, quantity, position_idx):
    close_side = "Sell" if side == "LONG" else "Buy"

    return check_bybit_result(
        private_api.place_order(
            category=CATEGORY,
            symbol=symbol,
            side=close_side,
            orderType="Market",
            qty=str(quantity),
            timeInForce="IOC",
            positionIdx=position_idx,
            reduceOnly=True,
            orderLinkId="CSAICLOSE" + uuid.uuid4().hex[:16]
        )
    )


def open_live_position(symbol, side, price, features=None):
    if not live_armed():
        return False, "Live trading is not armed"

    if side not in ("LONG", "SHORT") or price <= 0:
        return False, "Invalid order request"

    # Prevent concurrent duplicate entries.
    if not order_lock.acquire(blocking=False):
        return False, "Another order is being processed"

    try:
        reason = get_entry_block_reason(symbol, side, price)
        if reason:
            return False, reason

        wallet = get_wallet()
        remote = get_remote_positions()

        if len(remote) >= MAX_POSITIONS:
            return False, "Maximum positions reached"

        if any(p["symbol"] == symbol for p in remote):
            return False, "Position already exists on Bybit"

        equity = wallet["equity"]
        available = wallet["available"]

        if equity <= 0 or available <= 0:
            return False, "No usable account equity or margin"

        risk_amount = min(RISK_PER_TRADE, equity * 0.005)
        stop_distance = price * STOP_LOSS_PERCENT

        if stop_distance <= 0:
            return False, "Invalid stop distance"

        # Risk-based quantity.
        raw_qty = risk_amount / stop_distance

        # Do not increase quantity to force a minimum order.
        max_notional = min(
            equity * MAX_EQUITY_EXPOSURE,
            available * LEVERAGE
        )

        if max_notional < MIN_TRADE_NOTIONAL:
            return False, "Insufficient available margin for minimum order"

        raw_qty = min(raw_qty, max_notional / price)

        rules = get_instrument(symbol)
        minimum_notional = max(
            MIN_TRADE_NOTIONAL,
            rules["min_notional"]
        )

        quantity = decimal_floor(raw_qty, rules["qty_step"])

        if rules["max_qty"] > 0:
            quantity = min(
                quantity,
                decimal_floor(rules["max_qty"], rules["qty_step"])
            )

        notional = quantity * price

        if quantity < rules["min_qty"]:
            return False, "Calculated quantity is below Bybit minimum"

        if notional < minimum_notional:
            return False, "Risk-based order is below exchange minimum notional"

        margin_required = notional / LEVERAGE

        if margin_required > available:
            return False, "Insufficient available margin"

        # Hedge Mode: 1 = Buy/Long, 2 = Sell/Short.
        position_idx = 1 if side == "LONG" else 2
        order_side = "Buy" if side == "LONG" else "Sell"

        set_symbol_leverage(symbol)

        # Exchange-side prices are rounded to the symbol tick.
        if side == "LONG":
            stop_price = decimal_price(
                price * (1 - STOP_LOSS_PERCENT),
                rules["tick"],
                "DOWN"
            )
            target_price = decimal_price(
                price * (1 + TAKE_PROFIT_PERCENT),
                rules["tick"],
                "UP"
            )
        else:
            stop_price = decimal_price(
                price * (1 + STOP_LOSS_PERCENT),
                rules["tick"],
                "UP"
            )
            target_price = decimal_price(
                price * (1 - TAKE_PROFIT_PERCENT),
                rules["tick"],
                "DOWN"
            )

        order_id = "CSAI" + uuid.uuid4().hex[:20]

        log.warning(
            "LIVE ORDER SUBMITTING | %s %s | qty=%s | price=%s",
            side, symbol, quantity, price
        )

        # Acknowledgement is not proof of fill.
        check_bybit_result(
            private_api.place_order(
                category=CATEGORY,
                symbol=symbol,
                side=order_side,
                orderType="Market",
                qty=str(quantity),
                timeInForce="IOC",
                positionIdx=position_idx,
                orderLinkId=order_id
            )
        )

        filled = confirm_exchange_position(
            symbol, side, position_idx
        )

        if not filled:
            return False, "Order sent but exchange position fill not confirmed"

        actual_qty = filled["quantity"]
        actual_entry = filled["entry"] or price

        # Apply exchange-side full-position TP and SL.
        try:
            check_bybit_result(
                private_api.set_trading_stop(
                    category=CATEGORY,
                    symbol=symbol,
                    tpslMode="Full",
                    positionIdx=position_idx,
                    takeProfit=str(target_price),
                    stopLoss=str(stop_price),
                    tpTriggerBy="MarkPrice",
                    slTriggerBy="MarkPrice"
                )
            )
        except Exception as protection_error:
            log.exception("TP/SL placement failed - emergency close")

            try:
                emergency_close(
                    symbol,
                    side,
                    actual_qty,
                    position_idx
                )
            except Exception:
                log.critical(
                    "CRITICAL: EMERGENCY CLOSE FAILED for %s %s",
                    symbol, side
                )

            return False, (
                "Exchange TP/SL protection failed. "
                "Emergency close was requested. Check Bybit immediately. "
                + str(protection_error)[:100]
            )

        position = {
            "trade_id": order_id,
            "symbol": symbol,
            "side": side,
            "position_idx": position_idx,
            "entry": actual_entry,
            "current_price": filled["current_price"] or actual_entry,
            "quantity": actual_qty,
            "notional": actual_entry * actual_qty,
            "margin": actual_entry * actual_qty / LEVERAGE,
            "leverage": LEVERAGE,
            "take_profit": target_price,
            "stop_loss": stop_price,
            "risk_amount": actual_qty * abs(actual_entry - stop_price),
            "reward_risk": TAKE_PROFIT_PERCENT / STOP_LOSS_PERCENT,
            "opened": now_text(),
            "unrealized_pnl": filled["unrealized_pnl"],
            "feature_snapshot": learning_snapshot_for_side(
                features or {}, side
            ),
            "exchange_position": True,
            "external": False
        }

        with lock:
            state["positions"] = [
                p for p in state["positions"]
                if not (
                    p.get("symbol") == symbol
                    and p.get("side") == side
                )
            ]
            state["positions"].append(position)

        save_state()

        log.warning(
            "LIVE POSITION CONFIRMED AND PROTECTED | %s %s | "
            "Entry %.8f | Qty %.8f | SL %.8f | TP %.8f",
            side, symbol, actual_entry, actual_qty,
            stop_price, target_price
        )

        return True, "Live position confirmed; exchange TP/SL attached"

    except Exception as error:
        log.exception("Live order failed")
        return False, str(error)[:200]

    finally:
        order_lock.release()


# ============================================================
# LIVE POSITION MONITOR
# ============================================================

def monitor_positions():
    if not private_ready():
        return

    try:
        reconcile_positions()
        wallet = get_wallet()
        remote = get_remote_positions()
    except Exception:
        log.exception("Live position reconciliation failed")
        return

    with lock:
        state["positions"] = remote
        state["balance"] = wallet["equity"]
        state["equity"] = wallet["equity"]
        state["available_balance"] = wallet["available"]

        unrealized = sum(
            number(p.get("unrealized_pnl")) for p in remote
        )

        state["daily_unrealized"] = unrealized

    # The exchange holds the TP/SL orders.
    # The bot does not close positions based on local price guesses.
    save_state()


# ============================================================
# LIVE RISK CHECK
# ============================================================

def risk_check():
    with lock:
        realized = number(state["daily_pnl"])
        unrealized = number(state.get("daily_unrealized"))
        total = realized + unrealized

        if total <= -DAILY_LOSS_LIMIT:
            state["running"] = False
            log.warning(
                "DAILY LOSS LIMIT REACHED: %.4f. New entries stopped.",
                total
            )
            return False

    return True


# ============================================================
# SCANNER
# ============================================================

def scan_symbol(symbol):
    candles = get_candles(symbol, CANDLE_INTERVAL, 200)
    five = analyze_candles(candles)

    live_price = get_price(symbol)
    five["price"] = live_price

    patterns = detect_candlestick_patterns(candles)
    imbalance = get_orderbook(symbol)
    funding = get_funding(symbol)
    oi_change = get_open_interest(symbol)

    signal = calculate_signal(
        five, imbalance, funding, oi_change, patterns
    )

    trend = (
        "BULLISH"
        if five["ema9"] > five["ema21"] > five["ema50"]
        else "BEARISH"
        if five["ema9"] < five["ema21"] < five["ema50"]
        else "MIXED"
    )

    data = {
        "symbol": symbol,
        "price": live_price,
        "timeframe": "5m",
        "rsi": round(five["rsi"], 2),
        "rsi_5m": round(five["rsi"], 2),
        "macd": round(five["macd"], 8),
        "macd_signal": round(five["macd_signal"], 8),
        "macd_histogram": round(five["macd_histogram"], 8),
        "adx": round(five["adx"], 2),
        "atr": round(five["atr"], 8),
        "ema9": round(five["ema9"], 8),
        "ema21": round(five["ema21"], 8),
        "ema50": round(five["ema50"], 8),
        "volume_ratio": round(five["volume_ratio"], 2),
        "orderbook_imbalance": round(imbalance, 3),
        "funding": funding,
        "oi_change": round(oi_change, 3),
        "trend_5m": trend,
        "trend_15m": trend,
        "hourly_trend": trend,
        **signal,
        "entry_status": "WAITING",
        "entry_block_reason": signal["entry_reason"],
        "updated": now_text(),
        "data_error": None
    }

    if signal["signal"] in ("LONG", "SHORT"):
        reason = get_entry_block_reason(
            symbol, signal["signal"], live_price
        )

        if reason:
            data["entry_status"] = "BLOCKED"
            data["entry_block_reason"] = reason
        else:
            data["entry_status"] = "READY"
            data["entry_block_reason"] = "Live entry checks passed"

    with lock:
        state["symbols"][symbol] = data
        should_open = (
            state["running"]
            and signal["signal"] in ("LONG", "SHORT")
        )

    if should_open:
        opened, reason = open_live_position(
            symbol,
            signal["signal"],
            live_price,
            signal["features"]
        )

        data["entry_status"] = "OPENED" if opened else "BLOCKED"
        data["entry_block_reason"] = reason

        with lock:
            state["symbols"][symbol] = data

    return data


# ============================================================
# BACKGROUND WORKER
# ============================================================

def background_worker():
    log.info("CoinSentra V16.8 live worker started")

    last_private_check = 0.0

    while True:
        started = time.time()

        try:
            reset_daily()

            if private_ready():
                monitor_positions()

            for symbol in SYMBOLS:
                try:
                    scan_symbol(symbol)
                except Exception as error:
                    log.exception("Scan failed for %s", symbol)

                    with lock:
                        old = dict(state["symbols"].get(symbol, {}))
                        old["symbol"] = symbol
                        old["data_error"] = str(error)[:180]
                        old["entry_status"] = "SCAN ERROR"
                        old["entry_block_reason"] = str(error)[:180]
                        state["symbols"][symbol] = old

            risk_check()

            with lock:
                state["last_scan"] = now_text()
                state["scan_count"] += 1
                state["last_error"] = None

            save_state()

        except Exception as error:
            log.exception("Worker cycle failed")
            with lock:
                state["last_error"] = str(error)[:200]
            save_state()

        if time.time() - last_private_check >= 60:
            check_private_account()
            last_private_check = time.time()

        elapsed = time.time() - started
        time.sleep(max(1, SCAN_SECONDS - elapsed))


def start_worker_once():
    global worker_started

    with worker_lock:
        if worker_started:
            return

        thread = threading.Thread(
            target=background_worker,
            name="CoinSentraLiveWorker",
            daemon=True
        )
        thread.start()
        worker_started = True


# ============================================================
# PERFORMANCE / LEARNING STATISTICS
# ============================================================

def trade_statistics():
    with lock:
        trades = [
            dict(t) for t in state["history"]
            if t.get("status") == "COMPLETED"
        ]

    pnls = [number(t.get("pnl")) for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]

    gross_wins = sum(wins)
    gross_losses = abs(sum(losses))

    profit_factor = (
        gross_wins / gross_losses
        if gross_losses > 0 else 0
    )

    return {
        "completed_count": len(pnls),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(
            len(wins) / len(pnls) * 100, 2
        ) if pnls else 0,
        "history_realized_pnl": round(sum(pnls), 4),
        "total_fees": round(
            sum(number(t.get("fees")) for t in trades), 4
        ),
        "profit_factor": round(profit_factor, 3),
        "average_win": round(
            gross_wins / len(wins), 4
        ) if wins else 0,
        "average_loss": round(
            gross_losses / len(losses), 4
        ) if losses else 0,
        "max_drawdown": 0
    }


def learning_statistics():
    with lock:
        learning = copy.deepcopy(state["learning"])

    return {
        "enabled": learning["enabled"],
        "samples": learning["samples"],
        "updates": learning["updates"],
        "last_update": learning["last_update"],
        "last_result": learning["last_result"],
        "minimum_samples": LEARNING_MIN_SAMPLES,
        "window": LEARNING_WINDOW,
        "weights": learning["weights"]
    }


# ============================================================
# DASHBOARD
# ============================================================

HTML = """
<!DOCTYPE html>
<html>
<head>
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta charset="UTF-8">
<title>CoinSentra Live Trading Brain</title>
<style>
*{box-sizing:border-box}
body{background:#080d18;color:#e9efff;font-family:Arial;margin:0;padding:14px}
h1{color:#36d9ff;font-size:24px}
h2{color:#36d9ff;font-size:18px}
.card{background:#121d30;border:1px solid #263a58;border-radius:12px;padding:13px;margin:10px 0}
.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px}
.big{font-size:21px;font-weight:bold;color:#35e0b0;margin-top:7px;overflow-wrap:anywhere}
.small{font-size:12px;color:#9bb0ce;line-height:1.6}
button{padding:13px;border:0;border-radius:8px;font-weight:bold;margin:5px 2px}
.start{background:#16b981;color:white}
.stop{background:#dc2525;color:white}
table{width:100%;border-collapse:collapse;font-size:12px;min-width:650px}
td,th{padding:8px 6px;border-bottom:1px solid #293a50;text-align:left;white-space:nowrap}
th{color:#9bb0ce}
.green{color:#39df9a}
.red{color:#ff7070}
.yellow{color:#ffcf65}
.scroll{overflow-x:auto}
.statgrid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px}
.stat{background:#0c1728;border-radius:8px;padding:10px}
.stat strong{display:block;font-size:17px;margin-top:5px}
</style>
</head>
<body>
<h1>COINSENTRA AI</h1>
<div class="small">
TRADING BRAIN V16.8 | BYBIT LIVE API | 5M STRATEGY |
HEDGE MODE | CROSS MARGIN
</div>

<div class="card">
<h2>LIVE SAFETY STATUS</h2>
<div id="live" class="big">CHECKING</div>
<div id="private" class="small">Checking Bybit...</div>
<div id="mode" class="small"></div>
</div>

<div class="grid">
<div class="card">Bybit Wallet Balance<div class="big" id="balance">-</div></div>
<div class="card">Bybit Equity<div class="big" id="equity">-</div></div>
<div class="card">Available Margin<div class="big" id="available">-</div></div>
<div class="card">Daily PNL<div class="big" id="daily">-</div></div>
<div class="card">Exchange Positions<div class="big" id="count">0 / 3</div></div>
<div class="card">Unrealized PNL<div class="big" id="unrealized">-</div></div>
</div>

<div class="card">
<h2>CONTROL CENTER</h2>
<button class="stop" onclick="control('stop')">STOP NEW TRADES</button>
<button class="start" onclick="control('start')">START SCANNING</button>
<p id="control" class="small">Loading...</p>
<div class="small">
Stop disables new entries. Exchange-side TP/SL remains active on existing positions.
</div>
</div>

<div class="card">
<h2>ADAPTIVE LEARNING</h2>
<div class="statgrid">
<div class="stat">Samples<strong id="samples">0</strong></div>
<div class="stat">Updates<strong id="updates">0</strong></div>
<div class="stat">Last result<strong id="lastresult">Waiting</strong></div>
<div class="stat">Status<strong id="learnstatus">Collecting</strong></div>
</div>
<div id="weights" class="small"></div>
</div>

<div class="card">
<h2>MARKET SCANNER</h2>
<div id="scanner" class="small">WAITING</div>
<div class="scroll">
<table>
<thead><tr>
<th>COIN</th><th>PRICE</th><th>LONG</th><th>SHORT</th>
<th>SIGNAL</th><th>RSI</th><th>ADX</th><th>STATUS</th>
</tr></thead>
<tbody id="markets"></tbody>
</table>
</div>
<div id="details" class="small"></div>
</div>

<div class="card">
<h2>EXCHANGE POSITIONS</h2>
<div class="small">
These are positions returned by Bybit. External/manual positions are identified as external.
</div>
<div class="scroll">
<table>
<thead><tr>
<th>COIN</th><th>SIDE</th><th>ENTRY</th><th>QTY</th>
<th>MARK</th><th>UPNL</th><th>TP</th><th>SL</th>
</tr></thead>
<tbody id="positions"></tbody>
</table>
</div>
</div>

<div class="card">
<h2>TRADE PERFORMANCE</h2>
<div class="statgrid">
<div class="stat">Completed<strong id="completed">0</strong></div>
<div class="stat">Win rate<strong id="winrate">0%</strong></div>
<div class="stat">Wins<strong id="wins">0</strong></div>
<div class="stat">Losses<strong id="losses">0</strong></div>
<div class="stat">Recorded net PNL<strong id="realized">$0</strong></div>
<div class="stat">Recorded fees<strong id="fees">$0</strong></div>
</div>
</div>

<div class="card small">
Version 16.8 | Live Bybit API | 5-minute indicators only<br>
LONG RSI 50-75 | SHORT RSI 25-40<br>
Three-candle score 60+ | Standard score 55+<br>
Maximum 3 positions | 10x leverage setting<br>
Cross margin account setting is not changed by this bot<br>
Stop loss 1.2% | Take profit 1.5%<br>
Last scan: <span id="lastscan">Waiting</span><br>
Last error: <span id="error">None</span>
</div>

<script>
async function control(action){
 const message=document.getElementById('control');
 if(action==='stop'&&!confirm('Stop new entries? Existing exchange TP/SL remains active.'))return;
 message.textContent='Sending...';
 try{
  const r=await fetch('/control/'+action,{method:'POST'});
  const d=await r.json();
  message.textContent=d.message||d.error||'Done';
  update();
 }catch(e){message.textContent='Connection error';}
}
function money(x){return '$'+Number(x||0).toFixed(2);}
function price(x){let n=Number(x||0);return n?n.toPrecision(8):'-';}
function safe(x){
 return String(x??'').replace(/[&<>"']/g,c=>({
 '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'
 }[c]));
}
function color(x){return x==='LONG'?'green':x==='SHORT'?'red':'yellow';}
function pnlcolor(x){return Number(x)>=0?'green':'red';}

async function update(){
 try{
  const r=await fetch('/api/data',{cache:'no-store'});
  if(!r.ok)throw new Error('API error');
  const d=await r.json();

  document.getElementById('live').textContent=d.live_armed?'LIVE TRADING ARMED':'LIVE TRADING LOCKED';
  document.getElementById('live').className=d.live_armed?'green':'yellow';
  document.getElementById('private').textContent=d.private_status;
  document.getElementById('mode').textContent=
   d.live_armed?'Real order placement is enabled.':'No live orders can be placed while the safety lock is OFF.';

  document.getElementById('balance').textContent=money(d.account_balance);
  document.getElementById('equity').textContent=money(d.equity);
  document.getElementById('available').textContent=money(d.available_balance);
  document.getElementById('daily').textContent=money(d.daily_pnl);
  document.getElementById('unrealized').textContent=money(d.unrealized);
  document.getElementById('count').textContent=d.positions.length+' / 3';

  document.getElementById('control').textContent=
   d.running?'SCANNING ACTIVE':'NEW ENTRIES STOPPED';

  document.getElementById('lastscan').textContent=d.last_scan||'Waiting';
  document.getElementById('error').textContent=d.last_error||'None';
  document.getElementById('scanner').textContent=d.last_scan?'ACTIVE':'WAITING';

  let s=d.stats;
  document.getElementById('completed').textContent=s.completed_count;
  document.getElementById('winrate').textContent=s.win_rate+'%';
  document.getElementById('wins').textContent=s.wins;
  document.getElementById('losses').textContent=s.losses;
  document.getElementById('realized').textContent=money(s.history_realized_pnl);
  document.getElementById('fees').textContent=money(s.total_fees);

  let l=d.learning;
  document.getElementById('samples').textContent=l.samples;
  document.getElementById('updates').textContent=l.updates;
  document.getElementById('lastresult').textContent=l.last_result||'Waiting';
  document.getElementById('learnstatus').textContent=
   l.samples>=l.minimum_samples?'ADAPTIVE':'COLLECTING';

  let w='';
  for(let [k,v] of Object.entries(l.weights||{})){
   w+=`<p>${safe(k)}: ${Number(v).toFixed(3)}x</p>`;
  }
  document.getElementById('weights').innerHTML=w;

  let rows='',details='';
  for(let s of Object.values(d.symbols||{})){
   rows+=`<tr>
   <td>${safe(s.symbol)}</td><td>${price(s.price)}</td>
   <td class="green">${s.long_score??0}</td>
   <td class="red">${s.short_score??0}</td>
   <td class="${color(s.signal)}">${safe(s.signal)}</td>
   <td>${s.rsi??'-'}</td><td>${s.adx??'-'}</td>
   <td>${safe(s.entry_status)}</td></tr>`;

   details+=`<p><b>${safe(s.symbol)}</b> |
   RSI ${s.rsi} | MACD ${s.macd} | ADX ${s.adx} |
   Volume ${s.volume_ratio}x | Trend ${safe(s.trend_5m)} |
   Candle ${safe(s.candle_pattern)} |
   Entry ${safe(s.entry_reason)} |
   Status ${safe(s.entry_status)} |
   Reason ${safe(s.entry_block_reason)}</p>`;
  }
  document.getElementById('markets').innerHTML=rows||'<tr><td colspan="8">Waiting</td></tr>';
  document.getElementById('details').innerHTML=details;

  let p='';
  for(let x of d.positions){
   p+=`<tr>
   <td>${safe(x.symbol)}${x.external?' (external)':''}</td>
   <td>${safe(x.side)}</td>
   <td>${price(x.entry)}</td>
   <td>${Number(x.quantity||0).toFixed(5)}</td>
   <td>${price(x.current_price)}</td>
   <td class="${pnlcolor(x.unrealized_pnl)}">${money(x.unrealized_pnl)}</td>
   <td>${price(x.take_profit)}</td>
   <td>${price(x.stop_loss)}</td></tr>`;
  }
  document.getElementById('positions').innerHTML=
   p||'<tr><td colspan="8">No exchange positions</td></tr>';

 }catch(e){
  document.getElementById('scanner').textContent='CONNECTION ERROR';
 }
}
update();
setInterval(update,5000);
</script>
</body>
</html>
"""


# ============================================================
# ROUTES
# ============================================================

@app.route("/")
def home():
    start_worker_once()
    return render_template_string(HTML)


@app.route("/health")
def health():
    start_worker_once()
    return jsonify({
        "status": "ok",
        "version": VERSION,
        "live_trading_enabled": LIVE_TRADING_ENABLED,
        "live_armed": live_armed(),
        "storage": "LOCAL JSON",
        "data_dir": DATA_DIR
    })


@app.route("/api/status")
@app.route("/status")
def status():
    start_worker_once()

    with lock:
        return jsonify({
            "status": "ok",
            "version": VERSION,
            "running": state["running"],
            "last_scan": state["last_scan"],
            "last_error": state["last_error"],
            "symbols": state["symbols"],
            "scan_count": state["scan_count"],
            "open_positions": len(state["positions"]),
            "live_armed": live_armed()
        })


@app.route("/api/data")
def api_data():
    start_worker_once()

    with lock:
        positions = copy.deepcopy(state["positions"])
        symbols = copy.deepcopy(state["symbols"])
        balance = number(state["balance"])
        equity = number(state["equity"])
        available = number(state["available_balance"])
        daily = number(state["daily_pnl"])
        running = state["running"]
        last_scan = state["last_scan"]
        private_status = state["private_status"]
        account_balance = state["account_balance"]
        last_error = state["last_error"]
        history = copy.deepcopy(state["history"])

    unrealized = sum(
        number(p.get("unrealized_pnl")) for p in positions
    )

    return jsonify({
        "balance": balance,
        "equity": equity,
        "available_balance": available,
        "unrealized": unrealized,
        "daily_pnl": daily + unrealized,
        "positions": positions,
        "history": history[:100],
        "symbols": symbols,
        "running": running,
        "last_scan": last_scan,
        "private_status": private_status,
        "account_balance": account_balance,
        "last_error": last_error,
        "live_armed": live_armed(),
        "stats": trade_statistics(),
        "learning": learning_statistics()
    })


@app.route("/api/history")
def api_history():
    with lock:
        history = copy.deepcopy(state["history"])

    return jsonify({
        "count": len(history),
        "history": history[:MAX_HISTORY],
        "stats": trade_statistics()
    })


@app.route("/control/stop", methods=["POST"])
@app.route("/control/end", methods=["POST"])
def stop():
    with lock:
        state["running"] = False

    saved = save_state()

    return jsonify({
        "status": "stopped",
        "saved": saved,
        "message": "New entries stopped. Existing Bybit positions remain open with exchange-side TP/SL."
    })


@app.route("/control/start", methods=["POST"])
def start():
    with lock:
        if state["daily_pnl"] <= -DAILY_LOSS_LIMIT:
            return jsonify({
                "status": "blocked",
                "error": "Daily loss limit reached"
            }), 403

        state["running"] = True

    if not save_state():
        with lock:
            state["running"] = False

        return jsonify({
            "status": "error",
            "error": "Could not save state"
        }), 500

    return jsonify({
        "status": "started",
        "message": "Scanner started. Live orders still depend on LIVE_TRADING_ENABLED."
    })


# ============================================================
# STARTUP
# ============================================================

load_state()

if __name__ == "__main__":
    start_worker_once()

    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 8080)),
        debug=False,
        use_reloader=False,
        threaded=True
    )
