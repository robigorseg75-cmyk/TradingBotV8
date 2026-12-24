import os
import json
import time
import threading
import logging
import math
import re
import uuid
import copy
from decimal import Decimal, ROUND_DOWN
from datetime import datetime, timezone, date
from email.utils import parsedate_to_datetime
from html import unescape
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError
from xml.etree import ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed

from flask import Flask, jsonify, render_template_string
from pybit.unified_trading import HTTP

# ============================================================
# COINSENTRA TRADING BRAIN V16.10
# BYBIT MAINNET | LIVE HEDGE MODE | RENDER | LOCAL JSON
# CORRECTED CLOSED PNL | CLOSED TRADE RECOVERY
# CORRECTED WILDER INDICATORS | 5M ONLY
# LIVE MOMENTUM SCORE | RSI6 ENTRY LOGIC
# BTC 5M MARKET DIRECTION FILTER
# ============================================================

VERSION = "16.12-LIVE-PER-COIN-REVERSAL-PROTECTION"

SYMBOLS = [
    "ETHUSDT", "XRPUSDT", "SOLUSDT",
    "SUIUSDT", "ADAUSDT", "NEARUSDT"
]

CATEGORY = "linear"
LEVERAGE = 12
MAX_POSITIONS = 3
MIN_TRADE_NOTIONAL = 6.0
POSITION_MARGIN_USDT = 7.0
DAILY_LOSS_LIMIT = 14.0
START_BALANCE = 10000.0
RISK_PER_TRADE = 3.0
MAX_EQUITY_EXPOSURE = 1.4

SCAN_SECONDS = 20
ENTRY_SCORE = 47
ENTRY_SCORE_GAP = 6
THREE_CANDLE_ENTRY_SCORE = 58
CANDLE_INTERVAL = "5"

LONG_RSI_MIN = 50
LONG_RSI_MAX = 80
SHORT_RSI_MIN = 20
SHORT_RSI_MAX = 45

STOP_LOSS_PERCENT = 0.012
TAKE_PROFIT_PERCENT = 0.015
COOLDOWN_SECONDS = 60
FEE_RATE = 0.00055
PAPER_TRADING = False
MAX_HISTORY = 500
MAX_PENDING_CLOSED = 300

# Live momentum score adjustment.
LIVE_MOMENTUM_MAX_SCORE = 12
LIVE_MOMENTUM_ATR_MULTIPLIER = 25.0
LIVE_EMA9_BONUS = 3
LIVE_EMA21_BONUS = 2
LIVE_OPPOSITE_SCORE_REDUCTION = 0.35

# Do not chase a move after it has already become extended.
# Exhaustion requires at least TWO independent stretch conditions.
MOMENTUM_EXHAUSTION_MIN_MOVE_ATR = 1.15
MOMENTUM_EXHAUSTION_EMA9_DISTANCE_ATR = 0.90
MOMENTUM_EXHAUSTION_LONG_RSI6 = 78.0
MOMENTUM_EXHAUSTION_SHORT_RSI6 = 22.0

# BTC direction score adjustment (entry scoring only).
BTC_DIRECTION_BONUS = 8
BTC_OPPOSITE_REDUCTION = 4

# Per-coin reversal protection uses completed 5-minute candles only.
# A reversal is confirmed only when three consecutive candles point the
# same way and EMA9/EMA21 plus RSI6 agree.
COIN_REVERSAL_CONFIRM_CANDLES = 3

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

# News is a small score modifier only; it never creates a trade signal alone.
NEWS_REFRESH_SECONDS = 240
NEWS_MAX_AGE_HOURS = 48
NEWS_MAX_ITEMS = 200
NEWS_MAX_SCORE = 10
NEWS_FEEDS = [
    ("CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/"),
    ("Cointelegraph", "https://cointelegraph.com/rss"),
    ("Decrypt", "https://decrypt.co/feed"),
    ("The Block", "https://www.theblock.co/rss.xml"),
    ("Bitcoin Magazine", "https://bitcoinmagazine.com/feed"),
    ("CryptoSlate", "https://cryptoslate.com/feed/"),
    ("Bitcoin.com News", "https://news.bitcoin.com/feed/"),
    ("The Defiant", "https://thedefiant.io/feed"),
]
NEWS_POSITIVE = {
    "approval", "approved", "adoption", "bullish", "突破", "breakout",
    "partnership", "integration", "inflow", "surge", "rally", "record",
    "upgrade", "launch", "growth", "gains", "etf inflow", "buying",
    "accumulate", "accumulation", "listing", "funding secured"
}
NEWS_NEGATIVE = {
    "hack", "hacked", "exploit", "lawsuit", "sued", "ban", "banned",
    "crash", "selloff", "liquidation", "outflow", "fraud", "scam",
    "breach", "bankruptcy", "investigation", "delist", "delisted",
    "warning", "sanction", "attack", "stolen", "rug pull"
}
NEWS_SYMBOL_TERMS = {
    "BTCUSDT": ("bitcoin", "btc"),
    "ETHUSDT": ("ethereum", "ether", "eth"),
    "XRPUSDT": ("xrp", "ripple"),
    "SOLUSDT": ("solana", "sol"),
    "SUIUSDT": ("sui",),
    "ADAUSDT": ("cardano", "ada"),
    "NEARUSDT": ("near protocol", "near"),
}

# ============================================================
# ENVIRONMENT
# ============================================================

DATA_DIR = os.environ.get("DATA_DIR", "/tmp")
STATE_FILE = os.path.join(DATA_DIR, "coinsentra_v16.json")

BYBIT_API_KEY = os.environ.get("BYBIT_API_KEY", "").strip()
BYBIT_API_SECRET = os.environ.get("BYBIT_API_SECRET", "").strip()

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
worker_started = False

news_lock = threading.RLock()
news_cache = {
    "items": [],
    "last_refresh": None,
    "last_refresh_ts": 0.0,
    "last_error": None,
    "source_count": 0,
}

# ============================================================
# BYBIT MAINNET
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
        raise RuntimeError(result.get("retMsg", "Bybit API error"))
    return result


def decimal_floor(value, step):
    value = Decimal(str(value))
    step = Decimal(str(step))
    if step <= 0:
        return float(value)
    return float(
        (value / step).to_integral_value(rounding=ROUND_DOWN) * step
    )


def hedge_index(side):
    return 1 if side == "LONG" else 2


def exchange_side(side):
    return "Buy" if side == "LONG" else "Sell"


def opposite_exchange_side(side):
    return "Sell" if side == "LONG" else "Buy"


def private_ready():
    return private_api is not None


def position_matches(a, b):
    """Match the same Bybit hedge position using symbol, index and entry."""
    if a.get("symbol") != b.get("symbol"):
        return False

    if int(number(a.get("position_idx"))) != int(
        number(b.get("position_idx"))
    ):
        return False

    entry_a = number(a.get("entry"))
    entry_b = number(b.get("entry"))

    if entry_a > 0 and entry_b > 0:
        if abs(entry_a - entry_b) / max(entry_a, entry_b) > 0.02:
            return False

    return True


def close_timestamp_ms(row):
    return int(number(
        row.get("updatedTime"),
        number(row.get("createdTime"))
    ))


def exchange_close_key(symbol, row):
    updated = str(row.get("updatedTime") or row.get("createdTime") or "")
    order_id = str(row.get("orderId") or "")
    if not order_id:
        order_id = (
            str(row.get("closedSize") or row.get("qty") or "")
            + "-"
            + str(row.get("avgEntryPrice") or "")
            + "-"
            + str(row.get("avgExitPrice") or "")
        )
    return f"{symbol}-{updated}-{order_id}"


def close_time_text(timestamp_ms):
    if timestamp_ms <= 0:
        return now_text()
    try:
        return datetime.fromtimestamp(
            timestamp_ms / 1000, timezone.utc
        ).isoformat()
    except Exception:
        return now_text()


# ============================================================
# LEARNING STATE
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
    "balance": START_BALANCE,
    "positions": [],
    "pending_closed_positions": [],
    "history": [],
    "daily_pnl": 0.0,
    "daily_date": str(date.today()),
    "running": True,
    "last_scan": None,
    "last_error": None,
    "private_status": "NOT CONFIGURED",
    "account_balance": None,
    "symbols": {},
    "btc_market": {
        "symbol": "BTCUSDT",
        "direction": "NEUTRAL",
        "price": 0.0,
        "rsi6": 50.0,
        "rsi14": 50.0,
        "ema9": 0.0,
        "ema21": 0.0,
        "ema50": 0.0,
        "updated": None,
        "data_error": "Waiting for first BTC scan"
    },
    "scan_count": 0,
    "last_closed_by_symbol": {},
    "version": VERSION,
    "learning": default_learning()
}


def state_snapshot():
    with lock:
        snapshot = copy.deepcopy({
            "balance": state["balance"],
            "positions": state["positions"],
            "pending_closed_positions": state["pending_closed_positions"],
            "history": state["history"][:MAX_HISTORY],
            "daily_pnl": state["daily_pnl"],
            "daily_date": state["daily_date"],
            "running": state["running"],
            "last_scan": state["last_scan"],
            "last_error": state["last_error"],
            "private_status": state["private_status"],
            "account_balance": state["account_balance"],
            "symbols": state["symbols"],
            "btc_market": state["btc_market"],
            "scan_count": state["scan_count"],
            "last_closed_by_symbol": state["last_closed_by_symbol"],
            "version": VERSION,
            "learning": state["learning"]
        })
    return json.loads(json.dumps(snapshot, allow_nan=False))


# ============================================================
# SAVE STATE - LOCAL JSON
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
            directory_fd = os.open(DATA_DIR, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except Exception:
            pass

        return True

    except Exception:
        log.exception("Local JSON state save failed")
        try:
            if os.path.exists(STATE_FILE + ".tmp"):
                os.remove(STATE_FILE + ".tmp")
        except Exception:
            pass
        return False


# ============================================================
# LOAD STATE
# ============================================================

def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as file:
            loaded = json.load(file)
    except FileNotFoundError:
        log.warning("No saved JSON state found. Starting new state.")
        return
    except Exception:
        log.exception("Could not load JSON state")
        return

    if not isinstance(loaded, dict):
        log.error("Invalid JSON state format")
        return

    with lock:
        saved_positions = [
            p for p in loaded.get("positions", [])
            if isinstance(p, dict)
        ]

        saved_pending = [
            p for p in loaded.get("pending_closed_positions", [])
            if isinstance(p, dict)
        ]

        state["positions"] = []
        state["pending_closed_positions"] = (
            saved_pending + saved_positions
        )[-MAX_PENDING_CLOSED:]

        state["balance"] = number(
            loaded.get("balance"), START_BALANCE
        )
        state["history"] = [
            t for t in loaded.get("history", [])
            if isinstance(t, dict)
        ][:MAX_HISTORY]

        state["daily_pnl"] = number(loaded.get("daily_pnl"))
        state["daily_date"] = loaded.get(
            "daily_date", str(date.today())
        )
        state["running"] = bool(loaded.get("running", True))
        state["last_scan"] = loaded.get("last_scan")
        state["last_error"] = loaded.get("last_error")
        state["private_status"] = loaded.get(
            "private_status", "NOT CONFIGURED"
        )
        state["account_balance"] = loaded.get("account_balance")

        symbols = loaded.get("symbols", {})
        state["symbols"] = symbols if isinstance(symbols, dict) else {}

        btc_market = loaded.get("btc_market", {})
        if isinstance(btc_market, dict):
            state["btc_market"].update(btc_market)

        state["scan_count"] = int(number(loaded.get("scan_count")))

        closed = loaded.get("last_closed_by_symbol", {})
        state["last_closed_by_symbol"] = (
            closed if isinstance(closed, dict) else {}
        )

        state["version"] = VERSION

        learning = loaded.get("learning", default_learning())
        if not isinstance(learning, dict):
            learning = default_learning()

        merged = default_learning()
        merged.update(learning)

        old_weights = learning.get("weights", {})
        if not isinstance(old_weights, dict):
            old_weights = {}

        merged["weights"] = default_weights()
        for key in LEARNING_FEATURES:
            merged["weights"][key] = clamp(
                number(old_weights.get(key), 1.0),
                LEARNING_MIN_WEIGHT,
                LEARNING_MAX_WEIGHT
            )

        if not isinstance(merged.get("processed_ids"), list):
            merged["processed_ids"] = []

        merged["samples"] = max(
            0, int(number(merged.get("samples")))
        )
        merged["updates"] = max(
            0, int(number(merged.get("updates")))
        )
        state["learning"] = merged

    log.info(
        "JSON STATE RECOVERED | History %s | Pending metadata %s | Live positions will be verified with Bybit",
        len(state["history"]),
        len(state["pending_closed_positions"])
    )


# ============================================================
# DAILY RESET
# ============================================================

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
# LEARNING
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


def clean_trade(trade):
    if not isinstance(trade, dict):
        return None
    if trade.get("status") != "COMPLETED":
        return None

    for key in ("entry", "exit", "quantity", "pnl"):
        if key not in trade:
            return None

    entry = number(trade.get("entry"))
    exit_price = number(trade.get("exit"))
    quantity = number(trade.get("quantity"))

    if entry <= 0 or exit_price <= 0 or quantity <= 0:
        return None

    result = dict(trade)
    result["entry"] = entry
    result["exit"] = exit_price
    result["quantity"] = quantity
    result["pnl"] = number(trade.get("pnl"))
    result["net_pnl"] = number(
        trade.get("net_pnl"), result["pnl"]
    )
    result["gross_pnl"] = number(trade.get("gross_pnl"))
    result["fees"] = number(trade.get("fees"))
    result["trade_id"] = str(
        trade.get("trade_id") or uuid.uuid4().hex
    )
    result["status"] = "COMPLETED"
    return result


def update_learning(trade):
    trade = clean_trade(trade)
    if trade is None:
        return

    trade_id = trade["trade_id"]

    with lock:
        learning = state["learning"]
        if trade_id in learning["processed_ids"]:
            return

        learning["processed_ids"].append(trade_id)
        learning["processed_ids"] = learning["processed_ids"][-1000:]

        snapshot = trade.get("feature_snapshot", {})
        outcome = 1 if trade["pnl"] > 0 else -1

        for name in LEARNING_FEATURES:
            value = number(snapshot.get(name))
            if value == 0:
                continue
            adjustment = LEARNING_RATE * outcome * value
            learning["weights"][name] = clamp(
                learning["weights"][name] + adjustment,
                LEARNING_MIN_WEIGHT,
                LEARNING_MAX_WEIGHT
            )

        learning["samples"] += 1
        learning["updates"] += 1
        learning["last_update"] = now_text()
        learning["last_result"] = (
            "WIN" if trade["pnl"] > 0 else "LOSS"
        )

    save_state()


def recover_learning():
    with lock:
        trades = list(state["history"])
    for trade in reversed(trades):
        update_learning(trade)


# ============================================================
# MARKET DATA - BYBIT
# ============================================================

def get_price(symbol):
    result = check_bybit_result(
        public_api.get_tickers(category=CATEGORY, symbol=symbol)
    )
    data = result.get("result", {}).get("list", [])
    if not data:
        raise RuntimeError("No ticker returned")

    price_value = number(data[0].get("lastPrice"))
    if price_value <= 0:
        raise RuntimeError("Invalid price")
    return price_value


def get_candles(symbol, interval=CANDLE_INTERVAL, limit=200):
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

        if all(
            candle[k] > 0
            for k in ("open", "high", "low", "close")
        ):
            candles.append(candle)

    completed = candles[:-1]
    if len(completed) < 60:
        raise RuntimeError("Insufficient completed 5-minute candles")
    return completed


def get_orderbook(symbol):
    try:
        result = check_bybit_result(
            public_api.get_orderbook(
                category=CATEGORY, symbol=symbol, limit=50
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
        log.exception("Orderbook error for %s", symbol)
        return 0.0


def get_funding(symbol):
    try:
        result = check_bybit_result(
            public_api.get_tickers(category=CATEGORY, symbol=symbol)
        )
        data = result.get("result", {}).get("list", [])
        if data:
            return number(data[0].get("fundingRate"))
    except Exception:
        log.exception("Funding error for %s", symbol)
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
        log.exception("Open interest error for %s", symbol)

    return 0.0


# ============================================================
# CRYPTO NEWS - PUBLIC RSS/ATOM FEEDS
# ============================================================

def _xml_text(element, names):
    for name in names:
        found = element.find(name)
        if found is None:
            # Namespace-independent fallback.
            found = next(
                (child for child in list(element)
                 if child.tag.split("}")[-1].lower() == name.lower()),
                None
            )
        if found is not None and found.text:
            return unescape(found.text).strip()
    return ""


def _parse_news_date(value):
    if not value:
        return datetime.now(timezone.utc)
    try:
        parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except Exception:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)
        except Exception:
            return datetime.now(timezone.utc)


def _clean_news_text(value):
    value = re.sub(r"<[^>]+>", " ", value or "")
    value = unescape(value)
    return re.sub(r"\s+", " ", value).strip()


def _fetch_news_feed(source, url):
    request = Request(
        url,
        headers={
            "User-Agent": "CoinSentraAI/16.8 (+https://coinsentra-ai-2.onrender.com)",
            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml"
        }
    )
    with urlopen(request, timeout=5) as response:
        payload = response.read(1_500_000)
    root = ET.fromstring(payload)

    entries = []
    for element in root.iter():
        tag = element.tag.split("}")[-1].lower()
        if tag not in ("item", "entry"):
            continue

        title = _xml_text(element, ("title",))
        summary = _xml_text(
            element, ("description", "summary", "content", "encoded")
        )
        published = (
            _xml_text(element, ("pubDate", "published", "updated", "date"))
        )
        link = _xml_text(element, ("link",))
        if not link:
            for child in list(element):
                if child.tag.split("}")[-1].lower() == "link":
                    link = child.attrib.get("href", "")
                    if link:
                        break

        if not title:
            continue

        published_dt = _parse_news_date(published)
        age_hours = (
            datetime.now(timezone.utc) - published_dt
        ).total_seconds() / 3600.0
        if age_hours < -2 or age_hours > NEWS_MAX_AGE_HOURS:
            continue

        entries.append({
            "source": source,
            "title": _clean_news_text(title)[:240],
            "summary": _clean_news_text(summary)[:500],
            "published": published_dt.isoformat(),
            "age_hours": round(max(0.0, age_hours), 1),
            "url": link[:1000],
        })

    return entries


def refresh_news(force=False):
    now = time.time()
    with news_lock:
        if (
            not force
            and now - news_cache["last_refresh_ts"] < NEWS_REFRESH_SECONDS
        ):
            return
        news_cache["last_refresh_ts"] = now

    collected = []
    errors = []
    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = {
            executor.submit(_fetch_news_feed, source, url): source
            for source, url in NEWS_FEEDS
        }
        for future in as_completed(futures):
            source = futures[future]
            try:
                collected.extend(future.result())
            except Exception as error:
                errors.append(f"{source}: {str(error)[:100]}")

    # Deduplicate similar headlines across providers.
    unique = {}
    for item in collected:
        key = re.sub(r"[^a-z0-9]", "", item["title"].lower())
        if key and key not in unique:
            unique[key] = item

    items = sorted(
        unique.values(),
        key=lambda item: item["published"],
        reverse=True
    )[:NEWS_MAX_ITEMS]

    with news_lock:
        if items:
            news_cache["items"] = items
            news_cache["last_refresh"] = now_text()
            news_cache["source_count"] = len({
                item["source"] for item in items
            })
            news_cache["last_error"] = (
                "; ".join(errors[:3]) if errors else None
            )
        elif errors:
            # Keep the last good cache if providers temporarily fail.
            news_cache["last_error"] = "; ".join(errors[:4])


def get_news_analysis(symbol):
    """Return a capped per-coin news score and its matching headlines."""
    terms = NEWS_SYMBOL_TERMS.get(symbol, ())
    if not terms:
        return {"score": 0, "headlines": []}

    now = datetime.now(timezone.utc)
    positive = 0.0
    negative = 0.0
    matched = []
    with news_lock:
        items = list(news_cache["items"])

    for item in items:
        published = _parse_news_date(item.get("published"))
        age = max(0.0, (now - published).total_seconds() / 3600.0)
        if age > NEWS_MAX_AGE_HOURS:
            continue

        text_value = (
            item.get("title", "") + " " + item.get("summary", "")
        ).lower()
        if not any(
            re.search(r"\b" + re.escape(term) + r"\b", text_value)
            for term in terms
        ):
            continue

        # Newer headlines carry more weight; generic headlines count less.
        recency_weight = max(0.15, 1.0 - age / NEWS_MAX_AGE_HOURS)
        positive_hits = sum(
            1 for word in NEWS_POSITIVE
            if re.search(r"\b" + re.escape(word) + r"\b", text_value)
        )
        negative_hits = sum(
            1 for word in NEWS_NEGATIVE
            if re.search(r"\b" + re.escape(word) + r"\b", text_value)
        )
        positive_part = min(2, positive_hits) * recency_weight
        negative_part = min(2, negative_hits) * recency_weight
        positive += positive_part
        negative += negative_part

        if positive_hits and negative_hits:
            sentiment = "MIXED"
        elif positive_hits:
            sentiment = "POSITIVE"
        elif negative_hits:
            sentiment = "NEGATIVE"
        else:
            sentiment = "NEUTRAL"

        matched.append({
            "source": item.get("source", "Unknown"),
            "title": item.get("title", ""),
            "published": item.get("published", ""),
            "sentiment": sentiment,
        })

    score = int(round(clamp(
        (positive - negative) * 2.0,
        -NEWS_MAX_SCORE,
        NEWS_MAX_SCORE
    )))
    return {"score": score, "headlines": matched[:8]}


def get_news_bias(symbol):
    return get_news_analysis(symbol)["score"]


def news_snapshot():
    with news_lock:
        items = copy.deepcopy(news_cache["items"][:30])
        snapshot = {
            "items": items,
            "last_refresh": news_cache["last_refresh"],
            "last_error": news_cache["last_error"],
            "source_count": news_cache["source_count"],
            "refresh_seconds": NEWS_REFRESH_SECONDS,
            "max_score": NEWS_MAX_SCORE,
        }

    snapshot["by_symbol"] = {
        symbol: get_news_analysis(symbol)
        for symbol in NEWS_SYMBOL_TERMS
    }
    return snapshot


# ============================================================
# INDICATORS
# ============================================================

def ema_series(values, period):
    if period <= 0 or len(values) < period:
        return [None] * len(values)

    output = [None] * len(values)
    previous = sum(float(x) for x in values[:period]) / period
    output[period - 1] = previous
    multiplier = 2.0 / (period + 1.0)

    for i in range(period, len(values)):
        previous = (
            float(values[i]) * multiplier
            + previous * (1.0 - multiplier)
        )
        output[i] = previous

    return output


def ema(values, period):
    if len(values) < period:
        return 0.0
    return number(ema_series(values, period)[-1])


def rsi(values, period=14):
    if len(values) < period + 1:
        return 50.0

    gains = []
    losses = []

    for i in range(1, len(values)):
        change = float(values[i]) - float(values[i - 1])
        gains.append(max(change, 0.0))
        losses.append(max(-change, 0.0))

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
    return 100.0 - (100.0 / (1.0 + rs))


def macd_details(values):
    if len(values) < 35:
        return 0.0, 0.0, 0.0

    fast = ema_series(values, 12)
    slow = ema_series(values, 26)
    macd_values = []

    for i in range(len(values)):
        if fast[i] is not None and slow[i] is not None:
            macd_values.append(fast[i] - slow[i])

    if len(macd_values) < 9:
        return 0.0, 0.0, 0.0

    signal_values = ema_series(macd_values, 9)
    line = number(macd_values[-1])
    signal_line = number(signal_values[-1])

    return line, signal_line, line - signal_line


def macd(values):
    return macd_details(values)[0]


def bollinger(values, period=20, multiplier=2):
    if len(values) < period:
        return 0.0, 0.0, 0.0

    subset = [float(x) for x in values[-period:]]
    middle = sum(subset) / period
    variance = sum((x - middle) ** 2 for x in subset) / period
    deviation = math.sqrt(variance)

    return (
        middle + multiplier * deviation,
        middle,
        middle - multiplier * deviation
    )


def true_ranges(candles):
    if not candles:
        return []

    ranges = [
        max(0.0, candles[0]["high"] - candles[0]["low"])
    ]

    for i in range(1, len(candles)):
        current = candles[i]
        previous = candles[i - 1]
        ranges.append(max(
            current["high"] - current["low"],
            abs(current["high"] - previous["close"]),
            abs(current["low"] - previous["close"])
        ))

    return ranges


def wilder_average(values, period):
    if period <= 0 or len(values) < period:
        return 0.0

    average = sum(values[:period]) / period

    for value in values[period:]:
        average = (
            average * (period - 1) + value
        ) / period

    return average


def atr(candles, period=14):
    ranges = true_ranges(candles)
    if len(ranges) < period:
        return 0.0
    return wilder_average(ranges, period)


def adx_approx(candles, period=14):
    if len(candles) < (period * 2 + 1):
        return 0.0

    tr_values = []
    plus_dm = []
    minus_dm = []

    for i in range(1, len(candles)):
        current = candles[i]
        previous = candles[i - 1]

        up_move = current["high"] - previous["high"]
        down_move = previous["low"] - current["low"]

        plus_dm.append(
            up_move if up_move > down_move and up_move > 0 else 0.0
        )
        minus_dm.append(
            down_move if down_move > up_move and down_move > 0 else 0.0
        )

        tr_values.append(max(
            current["high"] - current["low"],
            abs(current["high"] - previous["close"]),
            abs(current["low"] - previous["close"])
        ))

    if len(tr_values) < period * 2:
        return 0.0

    smoothed_tr = sum(tr_values[:period])
    smoothed_plus = sum(plus_dm[:period])
    smoothed_minus = sum(minus_dm[:period])
    dx_values = []

    def calculate_dx(tr, plus, minus):
        if tr <= 1e-14:
            return 0.0

        plus_di = 100.0 * plus / tr
        minus_di = 100.0 * minus / tr
        denominator = plus_di + minus_di

        if denominator <= 1e-14:
            return 0.0

        return 100.0 * abs(plus_di - minus_di) / denominator

    dx_values.append(
        calculate_dx(smoothed_tr, smoothed_plus, smoothed_minus)
    )

    for i in range(period, len(tr_values)):
        smoothed_tr = (
            smoothed_tr - smoothed_tr / period + tr_values[i]
        )
        smoothed_plus = (
            smoothed_plus - smoothed_plus / period + plus_dm[i]
        )
        smoothed_minus = (
            smoothed_minus - smoothed_minus / period + minus_dm[i]
        )

        dx_values.append(
            calculate_dx(smoothed_tr, smoothed_plus, smoothed_minus)
        )

    if len(dx_values) < period:
        return 0.0

    adx_value = sum(dx_values[:period]) / period

    for value in dx_values[period:]:
        adx_value = (
            adx_value * (period - 1) + value
        ) / period

    return adx_value


# ============================================================
# THREE-CANDLE DIRECTION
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


# ============================================================
# CANDLESTICK PATTERN RECOGNITION
# ============================================================

def candle_parts(candle):
    open_price = candle["open"]
    close_price = candle["close"]
    high = candle["high"]
    low = candle["low"]

    body = abs(close_price - open_price)
    candle_range = max(high - low, 1e-12)
    upper_wick = high - max(open_price, close_price)
    lower_wick = min(open_price, close_price) - low

    return {
        "body": body,
        "range": candle_range,
        "upper": max(0, upper_wick),
        "lower": max(0, lower_wick),
        "bullish": close_price > open_price,
        "bearish": close_price < open_price,
        "body_ratio": body / candle_range,
        "upper_ratio": max(0, upper_wick) / candle_range,
        "lower_ratio": max(0, lower_wick) / candle_range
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

    body1 = p1["body"]
    body2 = p2["body"]

    if (
        p2["bearish"] and p1["bullish"]
        and c1["open"] <= c2["close"]
        and c1["close"] >= c2["open"]
        and body1 >= body2 * 1.05
    ):
        result["bullish"].append("Bullish Engulfing")

    if (
        p1["lower"] >= body1 * 2
        and p1["upper"] <= body1 * 0.6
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

    if len(candles) >= 4:
        a, b, c, d = candles[-4:]
        pb, pc, pd = (
            candle_parts(b), candle_parts(c), candle_parts(d)
        )

        if (
            pb["bullish"] and pc["bullish"] and pd["bullish"]
            and b["close"] > a["close"]
            and c["close"] > b["close"]
            and d["close"] > c["close"]
            and pb["body_ratio"] > 0.45
            and pc["body_ratio"] > 0.45
            and pd["body_ratio"] > 0.45
        ):
            result["bullish"].append("Three White Soldiers")

    if (
        p2["bullish"] and p1["bearish"]
        and c1["open"] >= c2["close"]
        and c1["close"] <= c2["open"]
        and body1 >= body2 * 1.05
    ):
        result["bearish"].append("Bearish Engulfing")

    if (
        p1["upper"] >= body1 * 2
        and p1["lower"] <= body1 * 0.6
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

    if len(candles) >= 4:
        a, b, c, d = candles[-4:]
        pb, pc, pd = (
            candle_parts(b), candle_parts(c), candle_parts(d)
        )

        if (
            pb["bearish"] and pc["bearish"] and pd["bearish"]
            and c["close"] < b["close"]
            and d["close"] < c["close"]
            and pb["body_ratio"] > 0.45
            and pc["body_ratio"] > 0.45
            and pd["body_ratio"] > 0.45
        ):
            result["bearish"].append("Three Black Crows")

    if p1["body_ratio"] <= 0.10:
        result["neutral"].append("Doji")
    if p1["lower_ratio"] >= 0.55:
        result["neutral"].append("Long Lower Wick")
    if p1["upper_ratio"] >= 0.55:
        result["neutral"].append("Long Upper Wick")

    bullish_count = len(result["bullish"])
    bearish_count = len(result["bearish"])

    result["score"] = (
        bullish_count * CANDLE_PATTERN_SCORE
        - bearish_count * CANDLE_PATTERN_SCORE
    )

    if "Three White Soldiers" in result["bullish"]:
        result["score"] += CANDLE_STRONG_PATTERN_SCORE
    if "Three Black Crows" in result["bearish"]:
        result["score"] -= CANDLE_STRONG_PATTERN_SCORE

    if result["score"] > 0:
        result["signal"] = "BULLISH"
    elif result["score"] < 0:
        result["signal"] = "BEARISH"

    all_patterns = (
        result["bullish"] + result["bearish"] + result["neutral"]
    )

    result["display"] = (
        " | ".join(all_patterns) if all_patterns else "No pattern"
    )

    return result


# ============================================================
# CANDLE ANALYSIS - 5 MINUTE ONLY
# ============================================================

def analyze_candles(candles):
    closes = [x["close"] for x in candles]
    volumes = [x["volume"] for x in candles]

    if len(closes) < 60:
        raise ValueError("Insufficient 5-minute candles")

    e9 = ema(closes, 9)
    e21 = ema(closes, 21)
    e50 = ema(closes, 50)
    upper, middle, lower = bollinger(closes)

    previous_volumes = volumes[-21:-1]
    average_volume = (
        sum(previous_volumes) / len(previous_volumes)
        if previous_volumes else 0.0
    )

    volume_ratio = (
        volumes[-1] / average_volume if average_volume > 0 else 0.0
    )

    macd_line, macd_signal, macd_histogram = macd_details(closes)

    return {
        "price": closes[-1],
        "last_close": closes[-1],
        "ema9": e9,
        "ema21": e21,
        "ema50": e50,
        "rsi": rsi(closes, 14),
        "rsi6": rsi(closes, 6),
        "macd": macd_line,
        "macd_signal": macd_signal,
        "macd_histogram": macd_histogram,
        "bb_upper": upper,
        "bb_middle": middle,
        "bb_lower": lower,
        "volume_ratio": volume_ratio,
        "adx": adx_approx(candles, 14),
        "atr": atr(candles, 14)
    }


# ============================================================
# BTC MARKET DIRECTION - 5 MINUTE ONLY
# ============================================================

def get_btc_market_context():
    """
    BTC is a market-direction filter only; BTC is never traded.

    Use a weighted 5-minute direction score instead of requiring the
    complete EMA9/EMA21/EMA50 stack and RSI to agree. The old all-or-nothing
    rule labelled normal early trends NEUTRAL too often.
    """

    try:
        candles = get_candles("BTCUSDT", CANDLE_INTERVAL, 200)
        five = analyze_candles(candles)
        live_price = get_price("BTCUSDT")

        bullish_score = (
            (2 if five["ema9"] > five["ema21"] else 0)
            + (2 if live_price > five["ema21"] else 0)
            + (1 if five["ema21"] > five["ema50"] else 0)
            + (1 if five["rsi6"] >= 50 else 0)
        )
        bearish_score = (
            (2 if five["ema9"] < five["ema21"] else 0)
            + (2 if live_price < five["ema21"] else 0)
            + (1 if five["ema21"] < five["ema50"] else 0)
            + (1 if five["rsi6"] <= 50 else 0)
        )

        # Two-stage BTC detection:
        # EARLY direction reacts to EMA9/EMA21 + RSI6 momentum.
        # Confirmed direction still uses the existing weighted score.
        if bullish_score >= 3 and bullish_score > bearish_score:
            direction = "BULLISH"
        elif bearish_score >= 3 and bearish_score > bullish_score:
            direction = "BEARISH"
        elif five["ema9"] > five["ema21"] and five["rsi6"] > 50:
            direction = "EARLY BULLISH"
        elif five["ema9"] < five["ema21"] and five["rsi6"] < 50:
            direction = "EARLY BEARISH"
        else:
            direction = "NEUTRAL"

        return {
            "symbol": "BTCUSDT",
            "direction": direction,
            "bullish_score": bullish_score,
            "bearish_score": bearish_score,
            "price": live_price,
            "rsi6": round(five["rsi6"], 2),
            "rsi14": round(five["rsi"], 2),
            "ema9": round(five["ema9"], 8),
            "ema21": round(five["ema21"], 8),
            "ema50": round(five["ema50"], 8),
            "updated": now_text(),
            "data_error": None
        }

    except Exception as error:
        log.exception("BTC market direction scan failed")

        return {
            "symbol": "BTCUSDT",
            "direction": "NEUTRAL",
            "price": 0.0,
            "rsi6": 50.0,
            "rsi14": 50.0,
            "ema9": 0.0,
            "ema21": 0.0,
            "ema50": 0.0,
            "updated": now_text(),
            "data_error": str(error)[:180]
        }


def btc_entry_block_reason(btc_direction, side):
    """BTC direction gate; early and confirmed trends share the same side."""
    bullish = btc_direction in ("BULLISH", "EARLY BULLISH")
    bearish = btc_direction in ("BEARISH", "EARLY BEARISH")

    if bullish and side == "SHORT":
        return f"BLOCKED: BTC is {btc_direction}; SHORT entries are disabled"
    if bearish and side == "LONG":
        return f"BLOCKED: BTC is {btc_direction}; LONG entries are disabled"
    if not bullish and not bearish:
        return "BLOCKED: BTC direction is NEUTRAL or unavailable; waiting"
    return None


# ============================================================
# LIVE MOMENTUM SCORE
# ============================================================

def calculate_live_momentum(five):
    """
    Measures current live price movement against the last completed
    5-minute close, with EMA9 and EMA21 position as confirmation.
    """

    live_price = number(five.get("price"))
    last_close = number(five.get("last_close"))
    ema9_value = number(five.get("ema9"))
    ema21_value = number(five.get("ema21"))
    atr_value = number(five.get("atr"))

    if live_price <= 0 or last_close <= 0:
        return 0, 0.0

    if atr_value <= 0:
        atr_value = max(live_price * 0.001, 1e-12)

    move_atr = (live_price - last_close) / atr_value
    raw_score = move_atr * LIVE_MOMENTUM_ATR_MULTIPLIER

    if live_price > ema9_value:
        raw_score += LIVE_EMA9_BONUS
    elif live_price < ema9_value:
        raw_score -= LIVE_EMA9_BONUS

    if live_price > ema21_value:
        raw_score += LIVE_EMA21_BONUS
    elif live_price < ema21_value:
        raw_score -= LIVE_EMA21_BONUS

    momentum_score = int(round(clamp(
        raw_score,
        -LIVE_MOMENTUM_MAX_SCORE,
        LIVE_MOMENTUM_MAX_SCORE
    )))

    return momentum_score, move_atr


def detect_momentum_exhaustion(five, side, live_move_atr):
    """Return (exhausted, reason, condition_count) for the requested side."""
    price = number(five.get("price"))
    ema9_value = number(five.get("ema9"))
    atr_value = max(number(five.get("atr")), price * 0.001, 1e-12)
    rsi6_value = number(five.get("rsi6"), 50.0)

    if side == "LONG":
        conditions = {
            "price already moved >= 1.15 ATR": live_move_atr >= MOMENTUM_EXHAUSTION_MIN_MOVE_ATR,
            "price stretched >= 0.90 ATR above EMA9": (price - ema9_value) / atr_value >= MOMENTUM_EXHAUSTION_EMA9_DISTANCE_ATR,
            "RSI6 is overbought (>= 78)": rsi6_value >= MOMENTUM_EXHAUSTION_LONG_RSI6,
        }
    else:
        conditions = {
            "price already moved >= 1.15 ATR": live_move_atr <= -MOMENTUM_EXHAUSTION_MIN_MOVE_ATR,
            "price stretched >= 0.90 ATR below EMA9": (ema9_value - price) / atr_value >= MOMENTUM_EXHAUSTION_EMA9_DISTANCE_ATR,
            "RSI6 is oversold (<= 22)": rsi6_value <= MOMENTUM_EXHAUSTION_SHORT_RSI6,
        }

    triggered = [label for label, active in conditions.items() if active]
    exhausted = len(triggered) >= 2
    reason = "Momentum exhausted: " + "; ".join(triggered) if exhausted else None
    return exhausted, reason, len(triggered)


# ============================================================
# SIGNAL ENGINE - ALL INDICATORS USE 5M
# ============================================================

def calculate_signal(
    five,
    imbalance,
    funding,
    oi_change,
    candle_patterns=None,
    btc_context=None,
    news_bias=0
):
    weights = get_learning_weights()

    candle_patterns = candle_patterns or {
        "bullish": [], "bearish": [], "neutral": [],
        "score": 0, "signal": "NEUTRAL",
        "display": "No pattern", "three_candle_direction": None
    }

    btc_context = btc_context or {"direction": "NEUTRAL"}
    btc_direction = btc_context.get("direction", "NEUTRAL")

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

    # RSI6 is used for entry scoring.
    if LONG_RSI_MIN <= five["rsi6"] <= LONG_RSI_MAX:
        features["rsi"] = 1
        long_score += 8 * weights["rsi"]
    elif SHORT_RSI_MIN <= five["rsi6"] <= SHORT_RSI_MAX:
        features["rsi"] = -1
        short_score += 8 * weights["rsi"]

    # MACD contributes to scoring but is never a mandatory gate.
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

    if five["ema9"] > five["ema21"] and five["ema21"] > five["ema50"]:
        features["higher_timeframe"] = 1
        long_score += 20 * weights["higher_timeframe"]
    elif five["ema9"] < five["ema21"] and five["ema21"] < five["ema50"]:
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

    candle_score = number(candle_patterns.get("score"))

    if candle_score > 0:
        long_score += candle_score
    elif candle_score < 0:
        short_score += abs(candle_score)

    # Live price momentum adjustment.
    live_momentum_score, live_move_atr = calculate_live_momentum(five)
    long_exhausted, long_exhaustion_reason, long_exhaustion_count = detect_momentum_exhaustion(
        five, "LONG", live_move_atr
    )
    short_exhausted, short_exhaustion_reason, short_exhaustion_count = detect_momentum_exhaustion(
        five, "SHORT", live_move_atr
    )

    if live_momentum_score > 0:
        long_score += live_momentum_score
        short_score = max(
            0,
            short_score - (
                live_momentum_score * LIVE_OPPOSITE_SCORE_REDUCTION
            )
        )
    elif live_momentum_score < 0:
        short_score += abs(live_momentum_score)
        long_score = max(
            0,
            long_score - (
                abs(live_momentum_score)
                * LIVE_OPPOSITE_SCORE_REDUCTION
            )
        )

    # Coin-specific news bias is deliberately capped and secondary.
    news_bias = int(clamp(number(news_bias), -NEWS_MAX_SCORE, NEWS_MAX_SCORE))
    if news_bias > 0:
        long_score += news_bias
        short_score = max(0, short_score - news_bias * 0.5)
    elif news_bias < 0:
        short_score += abs(news_bias)
        long_score = max(0, long_score - abs(news_bias) * 0.5)

    # BTC direction influence:
    # BTC bullish favours LONG and reduces SHORT score.
    # BTC bearish favours SHORT and reduces LONG score.
    # Neutral BTC leaves normal altcoin scores unchanged.
    btc_score_adjustment = 0

    if btc_direction in ("BULLISH", "EARLY BULLISH"):
        long_score += BTC_DIRECTION_BONUS
        short_score = max(
            0, short_score - BTC_OPPOSITE_REDUCTION
        )
        btc_score_adjustment = BTC_DIRECTION_BONUS

    elif btc_direction in ("BEARISH", "EARLY BEARISH"):
        short_score += BTC_DIRECTION_BONUS
        long_score = max(
            0, long_score - BTC_OPPOSITE_REDUCTION
        )
        btc_score_adjustment = -BTC_DIRECTION_BONUS

    long_score = int(clamp(round(long_score), 0, 100))
    short_score = int(clamp(round(short_score), 0, 100))

    # Earlier 5-minute entries:
    # EMA9/EMA21 establishes immediate direction; EMA50 and ADX are
    # supporting context rather than hard mandatory gates. This avoids
    # waiting for a fully mature EMA stack after much of the move is gone.
    long_confirmed = (
        LONG_RSI_MIN <= five["rsi6"] <= LONG_RSI_MAX
        and five["ema9"] > five["ema21"]
        and five["price"] > five["ema9"]
        and (five["adx"] >= 10 or five["volume_ratio"] >= 0.75)
    )

    short_confirmed = (
        SHORT_RSI_MIN <= five["rsi6"] <= SHORT_RSI_MAX
        and five["ema9"] < five["ema21"]
        and five["price"] < five["ema9"]
        and (five["adx"] >= 10 or five["volume_ratio"] >= 0.75)
    )

    signal = "WAIT"
    entry_reason = "Waiting for early trend + momentum confirmation"
    three_direction = candle_patterns.get("three_candle_direction")

    # A three-candle sequence is a direct price-action entry trigger.
    # The previous code also demanded a high indicator score AND a narrow
    # RSI range, so valid three-candle moves were frequently discarded.
    # Keep the anti-chase exhaustion check, but apply it only to the same side.
    if three_direction == "LONG":
        if not long_exhausted:
            signal = "LONG"
            entry_reason = "THREE RISING COMPLETED CANDLES"
        else:
            signal = "WAIT"
            entry_reason = long_exhaustion_reason or "Long momentum is extended"

    elif three_direction == "SHORT":
        if not short_exhausted:
            signal = "SHORT"
            entry_reason = "THREE FALLING COMPLETED CANDLES"
        else:
            signal = "WAIT"
            entry_reason = short_exhaustion_reason or "Short momentum is extended"

    elif long_exhausted and short_exhausted:
        signal = "WAIT"
        entry_reason = "Momentum exhaustion filter: no entry"

    elif long_exhausted:
        if (
            short_score >= ENTRY_SCORE
            and short_score - long_score >= ENTRY_SCORE_GAP
            and short_confirmed
        ):
            signal = "SHORT"
            entry_reason = "EARLY SHORT: EMA9<EMA21 + LIVE PRICE + RSI6 + SCORE"
        else:
            signal = "WAIT"
            entry_reason = long_exhaustion_reason or "Long momentum is extended"

    elif short_exhausted:
        if (
            long_score >= ENTRY_SCORE
            and long_score - short_score >= ENTRY_SCORE_GAP
            and long_confirmed
        ):
            signal = "LONG"
            entry_reason = "EARLY LONG: EMA9>EMA21 + LIVE PRICE + RSI6 + SCORE"
        else:
            signal = "WAIT"
            entry_reason = short_exhaustion_reason or "Short momentum is extended"

    elif (
        long_score >= ENTRY_SCORE
        and long_score - short_score >= ENTRY_SCORE_GAP
        and long_confirmed
    ):
        signal = "LONG"
        entry_reason = "EARLY LONG: EMA9>EMA21 + LIVE PRICE + RSI6 + SCORE"

    elif (
        short_score >= ENTRY_SCORE
        and short_score - long_score >= ENTRY_SCORE_GAP
        and short_confirmed
    ):
        signal = "SHORT"
        entry_reason = "EARLY SHORT: EMA9<EMA21 + LIVE PRICE + RSI6 + SCORE"

    return {
        "long_score": long_score,
        "short_score": short_score,
        "live_momentum_score": live_momentum_score,
        "live_move_atr": round(live_move_atr, 3),
        "momentum_exhausted_long": long_exhausted,
        "momentum_exhausted_short": short_exhausted,
        "momentum_exhaustion_reason": long_exhaustion_reason or short_exhaustion_reason,
        "momentum_exhaustion_conditions_long": long_exhaustion_count,
        "momentum_exhaustion_conditions_short": short_exhaustion_count,
        "btc_direction": btc_direction,
        "btc_score_adjustment": btc_score_adjustment,
        "news_bias": news_bias,
        "signal": signal,
        "entry_reason": entry_reason,
        "three_candle_direction": three_direction,
        "features": features,
        "candle_pattern": candle_patterns.get("display", "No pattern"),
        "candle_signal": candle_patterns.get("signal", "NEUTRAL"),
        "candle_score": candle_score,
        "bullish_patterns": candle_patterns.get("bullish", []),
        "bearish_patterns": candle_patterns.get("bearish", []),
        "neutral_patterns": candle_patterns.get("neutral", [])
    }


# ============================================================
# LIVE ACCOUNT AND HEDGE MODE
# ============================================================

def get_wallet():
    if private_api is None:
        raise RuntimeError("Bybit API credentials are not configured")

    result = check_bybit_result(
        private_api.get_wallet_balance(
            accountType="UNIFIED",
            coin="USDT"
        )
    )

    accounts = result.get("result", {}).get("list", [])
    if not accounts:
        raise RuntimeError("Bybit returned no unified account")

    account = accounts[0]
    coins = account.get("coin", [])

    usdt = next(
        (item for item in coins if item.get("coin") == "USDT"),
        {}
    )

    wallet_balance = number(
        usdt.get("walletBalance"),
        number(account.get("totalWalletBalance"))
    )

    equity = number(
        account.get("totalEquity"),
        number(account.get("totalWalletBalance"), wallet_balance)
    )

    available = number(
        account.get("totalAvailableBalance"),
        wallet_balance
    )

    return {
        "wallet_balance": wallet_balance,
        "equity": equity,
        "available_balance": available
    }


def ensure_hedge_and_leverage(symbol):
    if private_api is None:
        raise RuntimeError("Private Bybit API is not configured")

    try:
        check_bybit_result(
            private_api.switch_position_mode(
                category=CATEGORY,
                symbol=symbol,
                mode=3
            )
        )
    except Exception as error:
        log.warning(
            "Position mode switch response for %s: %s",
            symbol, str(error)[:160]
        )

    result = check_bybit_result(
        private_api.get_positions(
            category=CATEGORY,
            symbol=symbol
        )
    )

    rows = result.get("result", {}).get("list", [])

    if rows:
        indexes = {
            int(number(row.get("positionIdx")))
            for row in rows
        }

        if indexes and not indexes.issubset({1, 2}):
            raise RuntimeError(
                "Bybit account is not confirmed in Hedge Mode"
            )

    try:
        check_bybit_result(
            private_api.set_leverage(
                category=CATEGORY,
                symbol=symbol,
                buyLeverage=str(LEVERAGE),
                sellLeverage=str(LEVERAGE)
            )
        )
    except Exception as error:
        message = str(error).lower()
        if "not modified" not in message and "same" not in message:
            log.warning(
                "Set leverage response for %s: %s",
                symbol, str(error)[:180]
            )


def get_symbol_rules(symbol):
    result = check_bybit_result(
        public_api.get_instruments_info(
            category=CATEGORY,
            symbol=symbol
        )
    )

    rows = result.get("result", {}).get("list", [])
    if not rows:
        raise RuntimeError("Instrument information unavailable: " + symbol)

    item = rows[0]
    lot = item.get("lotSizeFilter", {})
    price_filter = item.get("priceFilter", {})

    return {
        "qty_step": number(lot.get("qtyStep"), 0.001),
        "min_qty": number(lot.get("minOrderQty"), 0.001),
        "min_notional": number(
            lot.get("minNotionalValue"), MIN_TRADE_NOTIONAL
        ),
        "tick_size": number(price_filter.get("tickSize"), 0.01)
    }


def get_exchange_positions():
    if private_api is None:
        raise RuntimeError("Bybit private API is not configured")

    result = check_bybit_result(
        private_api.get_positions(
            category=CATEGORY,
            settleCoin="USDT"
        )
    )

    rows = result.get("result", {}).get("list", [])
    positions = []

    for row in rows:
        size = number(row.get("size"))
        if size <= 0:
            continue

        side = "LONG" if row.get("side") == "Buy" else "SHORT"
        index = int(number(row.get("positionIdx")))

        if index not in (1, 2):
            raise RuntimeError(
                "Non-hedge position detected; refusing live position sync"
            )

        if index != hedge_index(side):
            raise RuntimeError(
                "Bybit position side/index mismatch; refusing sync"
            )

        entry = number(row.get("avgPrice"))
        if entry <= 0:
            continue

        symbol = row.get("symbol")
        current_price = number(row.get("markPrice"))

        if current_price <= 0:
            current_price = number(row.get("positionValue")) / size

        unrealized = number(row.get("unrealisedPnl"))

        positions.append({
            "trade_id": f"{symbol}-{index}",
            "symbol": symbol,
            "side": side,
            "position_idx": index,
            "entry": entry,
            "current_price": current_price or entry,
            "quantity": size,
            "notional": number(row.get("positionValue"), entry * size),
            "margin": number(row.get("positionIM")),
            "leverage": number(row.get("leverage"), LEVERAGE),
            "take_profit": number(row.get("takeProfit")),
            "stop_loss": number(row.get("stopLoss")),
            "unrealized_pnl": unrealized,
            "gross_unrealized_pnl": unrealized,
            "opened": "",
            "feature_snapshot": {},
            "exchange_position": True
        })

    return positions


def refresh_account_state():
    if private_api is None:
        with lock:
            state["private_status"] = "NOT CONFIGURED"
        return

    wallet = get_wallet()
    exchange_positions = get_exchange_positions()

    with lock:
        state["balance"] = wallet["wallet_balance"]
        state["account_balance"] = wallet["wallet_balance"]
        state["private_status"] = "CONNECTED - LIVE HEDGE MODE"
        state["positions"] = exchange_positions

    save_state()


# ============================================================
# ACCOUNTING
# ============================================================

def position_gross_pnl(position, price):
    entry = number(position.get("entry"))
    quantity = number(position.get("quantity"))
    direction = 1 if position.get("side") == "LONG" else -1
    return (price - entry) * quantity * direction


def position_fees(position, price):
    entry = number(position.get("entry"))
    quantity = number(position.get("quantity"))
    return (
        entry * quantity * FEE_RATE
        + price * quantity * FEE_RATE
    )


def position_net_pnl(position, price):
    return position_gross_pnl(position, price) - position_fees(
        position, price
    )


def account_totals():
    try:
        wallet = get_wallet()

        with lock:
            positions = [dict(p) for p in state["positions"]]

        unrealized = sum(
            number(p.get("unrealized_pnl")) for p in positions
        )
        used_margin = sum(
            number(p.get("margin")) for p in positions
        )

        return {
            "balance": round(wallet["wallet_balance"], 4),
            "unrealized": round(unrealized, 4),
            "equity": round(wallet["equity"], 4),
            "used_margin": round(used_margin, 4),
            "available_balance": round(
                wallet["available_balance"], 4
            )
        }

    except Exception:
        log.exception("Could not read live account totals")

        with lock:
            balance = number(state["balance"])
            positions = [dict(p) for p in state["positions"]]

        unrealized = sum(
            number(p.get("unrealized_pnl")) for p in positions
        )
        used_margin = sum(
            number(p.get("margin")) for p in positions
        )

        return {
            "balance": round(balance, 4),
            "unrealized": round(unrealized, 4),
            "equity": round(balance + unrealized, 4),
            "used_margin": round(used_margin, 4),
            "available_balance": round(balance - used_margin, 4)
        }


# ============================================================
# COOLDOWN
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


# ============================================================
# ENTRY BLOCK REASON
# ============================================================

def get_entry_block_reason(symbol, side, price):
    if side not in ("LONG", "SHORT"):
        return "Invalid trade direction"

    if price <= 0:
        return "Invalid entry price"

    if private_api is None:
        return "Bybit private API is not configured"

    if symbol_in_cooldown(symbol):
        with lock:
            closed_at = number(
                state["last_closed_by_symbol"].get(symbol)
            )

        remaining = max(
            0,
            int(COOLDOWN_SECONDS - (time.time() - closed_at))
        )

        return f"Cooldown active: {remaining}s remaining"

    with lock:
        if not state["running"]:
            return "Trading is stopped"

        positions = [dict(p) for p in state["positions"]]

        if len(positions) >= MAX_POSITIONS:
            return f"Maximum positions reached: {MAX_POSITIONS}"

        if any(p.get("symbol") == symbol for p in positions):
            return "Position already open for this symbol"

        if state["daily_pnl"] <= -DAILY_LOSS_LIMIT:
            return "Daily loss limit reached"

    try:
        wallet = get_wallet()
        balance = wallet["equity"]
        available_balance = wallet["available_balance"]

        if balance <= 0:
            return "Account equity is zero or negative"

        if available_balance <= 0:
            return "No available USDT balance"

        target_notional = POSITION_MARGIN_USDT * LEVERAGE
        max_notional = min(
            balance * MAX_EQUITY_EXPOSURE,
            available_balance * LEVERAGE
        )
        # Enforce the configured per-trade risk budget against the fixed
        # stop distance and estimated entry/exit fees. This is a ceiling;
        # current target sizing remains unchanged when it is below the cap.
        risk_fraction = STOP_LOSS_PERCENT + (2 * FEE_RATE)
        risk_limited_notional = (
            RISK_PER_TRADE / risk_fraction
            if risk_fraction > 0 else 0.0
        )
        notional = min(target_notional, max_notional, risk_limited_notional)

        if notional < MIN_TRADE_NOTIONAL:
            return "Insufficient balance for minimum $6 position"

        quantity = notional / price

        if quantity <= 0 or quantity * price < MIN_TRADE_NOTIONAL:
            return "Position is below minimum $6 notional"

        margin = quantity * price / LEVERAGE

        if margin > available_balance:
            return "Insufficient available balance for margin"

    except Exception as error:
        return "Account check failed: " + str(error)[:140]

    return None


# ============================================================
# LIVE ORDER EXECUTION
# ============================================================

def wait_for_live_position(symbol, side, timeout=12):
    expected_idx = hedge_index(side)
    deadline = time.time() + timeout

    while time.time() < deadline:
        result = check_bybit_result(
            private_api.get_positions(
                category=CATEGORY,
                symbol=symbol
            )
        )

        for row in result.get("result", {}).get("list", []):
            if (
                int(number(row.get("positionIdx"))) == expected_idx
                and row.get("side") == exchange_side(side)
                and number(row.get("size")) > 0
            ):
                return row

        time.sleep(0.7)

    return None


def emergency_close_live(symbol, side, position_idx, quantity):
    try:
        check_bybit_result(
            private_api.place_order(
                category=CATEGORY,
                symbol=symbol,
                side=opposite_exchange_side(side),
                orderType="Market",
                qty=str(quantity),
                positionIdx=position_idx,
                reduceOnly=True,
                orderLinkId=("csai-close-" + uuid.uuid4().hex[:20])
            )
        )

        log.error(
            "EMERGENCY REDUCE-ONLY CLOSE SENT | %s | %s",
            symbol, side
        )
        return True

    except Exception:
        log.exception("EMERGENCY CLOSE FAILED | %s | %s", symbol, side)
        return False


def open_live_position(
    symbol, side, price, features=None, atr_value=0.0
):
    if side not in ("LONG", "SHORT") or price <= 0:
        return False, "Invalid live trade request"

    if private_api is None:
        return False, "Bybit private API is not configured"

    # Final fail-safe immediately before any live order is submitted.
    with lock:
        btc_direction = state.get("btc_market", {}).get("direction", "NEUTRAL")
    btc_block_reason = btc_entry_block_reason(btc_direction, side)
    if btc_block_reason:
        return False, btc_block_reason

    block_reason = get_entry_block_reason(symbol, side, price)

    if block_reason:
        return False, block_reason

    try:
        ensure_hedge_and_leverage(symbol)

        wallet = get_wallet()
        rules = get_symbol_rules(symbol)

        balance = wallet["equity"]
        available = wallet["available_balance"]

        target_notional = POSITION_MARGIN_USDT * LEVERAGE
        max_notional = min(
            balance * MAX_EQUITY_EXPOSURE,
            available * LEVERAGE
        )
        # Match the pre-check sizing with the same $3 risk ceiling.
        risk_fraction = STOP_LOSS_PERCENT + (2 * FEE_RATE)
        risk_limited_notional = (
            RISK_PER_TRADE / risk_fraction
            if risk_fraction > 0 else 0.0
        )
        notional = min(target_notional, max_notional, risk_limited_notional)

        quantity = notional / price
        quantity = decimal_floor(quantity, rules["qty_step"])

        min_notional = max(
            MIN_TRADE_NOTIONAL, rules["min_notional"]
        )

        if quantity < rules["min_qty"]:
            return False, "Calculated quantity is below Bybit minimum"

        if quantity * price < min_notional:
            return False, "Order is below Bybit minimum notional"

        if quantity * price / LEVERAGE > available:
            return False, "Insufficient available margin"

        position_idx = hedge_index(side)
        link_id = "csai-" + uuid.uuid4().hex[:24]

        result = check_bybit_result(
            private_api.place_order(
                category=CATEGORY,
                symbol=symbol,
                side=exchange_side(side),
                orderType="Market",
                qty=str(quantity),
                positionIdx=position_idx,
                orderLinkId=link_id
            )
        )

        order_id = result.get("result", {}).get("orderId", "")

        log.info(
            "LIVE MARKET ORDER ACCEPTED | %s | %s | qty=%s | order=%s",
            side, symbol, quantity, order_id
        )

        filled_position = wait_for_live_position(symbol, side)

        if not filled_position:
            return False, (
                "Order submitted but exchange position fill was not confirmed; "
                "check Bybit order history and open positions"
            )

        entry = number(filled_position.get("avgPrice"), price)
        actual_qty = number(filled_position.get("size"), quantity)
        tick = rules["tick_size"]

        if side == "LONG":
            stop_price = decimal_floor(
                entry * (1 - STOP_LOSS_PERCENT), tick
            )
            target_price = decimal_floor(
                entry * (1 + TAKE_PROFIT_PERCENT), tick
            )
        else:
            stop_price = decimal_floor(
                entry * (1 + STOP_LOSS_PERCENT), tick
            )
            target_price = decimal_floor(
                entry * (1 - TAKE_PROFIT_PERCENT), tick
            )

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

        except Exception:
            log.exception(
                "Exchange TP/SL setup failed; attempting reduce-only close"
            )

            emergency_close_live(
                symbol, side, position_idx, actual_qty
            )

            return False, "Exchange TP/SL failed; emergency close requested"

        live_position = {
            "trade_id": f"{symbol}-{position_idx}",
            "symbol": symbol,
            "side": side,
            "position_idx": position_idx,
            "entry": entry,
            "current_price": number(
                filled_position.get("markPrice"), entry
            ),
            "quantity": actual_qty,
            "notional": entry * actual_qty,
            "margin": number(filled_position.get("positionIM")),
            "leverage": number(
                filled_position.get("leverage"), LEVERAGE
            ),
            "take_profit": target_price,
            "stop_loss": stop_price,
            "unrealized_pnl": number(
                filled_position.get("unrealisedPnl")
            ),
            "gross_unrealized_pnl": number(
                filled_position.get("unrealisedPnl")
            ),
            "opened": now_text(),
            "feature_snapshot": learning_snapshot_for_side(
                features or {}, side
            ),
            "exchange_position": True
        }

        with lock:
            state["positions"] = [
                p for p in state["positions"]
                if not position_matches(p, live_position)
            ]

            state["pending_closed_positions"] = [
                p for p in state["pending_closed_positions"]
                if not position_matches(p, live_position)
            ]

            state["positions"].append(live_position)

        save_state()

        log.info(
            "LIVE POSITION CONFIRMED | %s | %s | Entry %.8f | Qty %s | SL %.8f | TP %.8f",
            side, symbol, entry, actual_qty, stop_price, target_price
        )

        return True, "Live Bybit position opened with exchange TP/SL"

    except Exception as error:
        log.exception("LIVE ENTRY FAILED | %s | %s", symbol, side)
        return False, str(error)[:200]


# ============================================================
# LIVE POSITION CLOSE
# ============================================================

def close_live_position(position, reason="MANUAL CLOSE"):
    if private_api is None or not isinstance(position, dict):
        return False

    symbol = position.get("symbol")
    side = position.get("side")

    position_idx = int(number(
        position.get("position_idx"), hedge_index(side)
    ))

    try:
        result = check_bybit_result(
            private_api.get_positions(
                category=CATEGORY,
                symbol=symbol
            )
        )

        exchange_position = next(
            (
                row for row in result.get("result", {}).get("list", [])
                if int(number(row.get("positionIdx"))) == position_idx
                and number(row.get("size")) > 0
            ),
            None
        )

        if not exchange_position:
            return True

        quantity = number(exchange_position.get("size"))

        check_bybit_result(
            private_api.place_order(
                category=CATEGORY,
                symbol=symbol,
                side=opposite_exchange_side(side),
                orderType="Market",
                qty=str(quantity),
                positionIdx=position_idx,
                reduceOnly=True,
                orderLinkId="csai-close-" + uuid.uuid4().hex[:20]
            )
        )

        log.info(
            "LIVE REDUCE-ONLY CLOSE SUBMITTED | %s | %s | %s",
            symbol, side, reason
        )

        return True

    except Exception:
        log.exception("Live close failed for %s", symbol)
        return False


# ============================================================
# CLOSED TRADE RECOVERY HELPERS
# ============================================================

def add_pending_position(position):
    if not isinstance(position, dict):
        return

    with lock:
        for existing in state["pending_closed_positions"]:
            if position_matches(existing, position):
                if not existing.get("feature_snapshot"):
                    existing["feature_snapshot"] = position.get(
                        "feature_snapshot", {}
                    )
                if not existing.get("opened"):
                    existing["opened"] = position.get("opened", "")
                return

        state["pending_closed_positions"].append(dict(position))
        state["pending_closed_positions"] = (
            state["pending_closed_positions"][-MAX_PENDING_CLOSED:]
        )


def find_position_metadata(symbol, side, entry):
    with lock:
        candidates = (
            [dict(p) for p in state["positions"]]
            + [dict(p) for p in state["pending_closed_positions"]]
        )

    best = None
    best_difference = None

    for position in candidates:
        if position.get("symbol") != symbol:
            continue
        if position.get("side") != side:
            continue

        old_entry = number(position.get("entry"))
        if old_entry <= 0 or entry <= 0:
            continue

        difference = abs(old_entry - entry) / max(old_entry, entry)

        if difference > 0.02:
            continue

        if best is None or difference < best_difference:
            best = position
            best_difference = difference

    return best or {}


def remove_pending_for_close(symbol, side, entry, closed_quantity):
    with lock:
        kept = []

        for position in state["pending_closed_positions"]:
            if (
                position.get("symbol") == symbol
                and position.get("side") == side
            ):
                old_entry = number(position.get("entry"))
                old_qty = number(position.get("quantity"))

                entry_matches = (
                    old_entry > 0
                    and entry > 0
                    and abs(old_entry - entry) / max(old_entry, entry) <= 0.02
                )

                quantity_matches = (
                    old_qty <= 0
                    or closed_quantity >= old_qty * 0.98
                )

                if entry_matches and quantity_matches:
                    continue

            kept.append(position)

        state["pending_closed_positions"] = kept


# ============================================================
# BYBIT CLOSED PNL RECONCILIATION
# ============================================================

def record_exchange_closed_trades():
    """
    Recover closed trades directly from Bybit's closed-PnL endpoint.

    Bybit closedPnl already includes trading fees and funding.
    Therefore net PnL must NOT subtract openFee and closeFee again.

    Bybit's closed-PnL side is the closing order side:
      Sell closes a LONG.
      Buy closes a SHORT.
    """

    if private_api is None:
        return

    for symbol in SYMBOLS:
        try:
            closed_result = check_bybit_result(
                private_api.get_closed_pnl(
                    category=CATEGORY,
                    symbol=symbol,
                    limit=100
                )
            )

            closed_rows = closed_result.get(
                "result", {}
            ).get("list", [])

            for row in closed_rows:
                closing_side = row.get("side")

                if closing_side == "Sell":
                    position_side = "LONG"
                elif closing_side == "Buy":
                    position_side = "SHORT"
                else:
                    continue

                key = exchange_close_key(symbol, row)

                with lock:
                    already_recorded = any(
                        t.get("exchange_close_id") == key
                        for t in state["history"]
                    )

                if already_recorded:
                    continue

                entry = number(row.get("avgEntryPrice"))
                exit_price = number(row.get("avgExitPrice"))

                quantity = number(
                    row.get("closedSize"),
                    number(row.get("qty"))
                )

                if quantity <= 0:
                    continue

                if entry <= 0 or exit_price <= 0:
                    continue

                closed_pnl = number(row.get("closedPnl"))
                open_fee = number(row.get("openFee"))
                close_fee = number(row.get("closeFee"))
                fees = open_fee + close_fee

                # Bybit closedPnl already accounts for fees/funding.
                # Do not deduct fees a second time.
                net = closed_pnl

                # Estimate before trading fees. Funding remains included
                # in closedPnl, so this is not fully funding-adjusted gross.
                gross = closed_pnl + fees

                metadata = find_position_metadata(
                    symbol, position_side, entry
                )

                timestamp_ms = close_timestamp_ms(row)
                closed_text = close_time_text(timestamp_ms)

                trade = {
                    "trade_id": "bybit-" + key,
                    "exchange_close_id": key,
                    "exchange_updated_time": timestamp_ms,
                    "status": "COMPLETED",
                    "symbol": symbol,
                    "side": position_side,
                    "entry": entry,
                    "exit": exit_price,
                    "quantity": quantity,
                    "notional": entry * quantity,
                    "leverage": number(
                        metadata.get("leverage"), LEVERAGE
                    ),
                    "margin": number(metadata.get("margin")),
                    "gross_pnl": round(gross, 8),
                    "fees": round(fees, 8),
                    "pnl": round(net, 8),
                    "net_pnl": round(net, 8),
                    "reason": "BYBIT EXCHANGE CLOSED PNL",
                    "opened": metadata.get("opened", ""),
                    "closed": closed_text,
                    "feature_snapshot": dict(
                        metadata.get("feature_snapshot", {})
                    )
                }

                added = False

                with lock:
                    if not any(
                        t.get("exchange_close_id") == key
                        for t in state["history"]
                    ):
                        state["history"].insert(0, trade)
                        state["history"] = state["history"][:MAX_HISTORY]
                        added = True

                        close_day = (
                            datetime.fromtimestamp(
                                timestamp_ms / 1000, timezone.utc
                            ).date()
                            if timestamp_ms > 0
                            else date.today()
                        )

                        if str(close_day) == state["daily_date"]:
                            state["daily_pnl"] += net

                        if timestamp_ms > 0:
                            state["last_closed_by_symbol"][symbol] = (
                                timestamp_ms / 1000
                            )
                        else:
                            state["last_closed_by_symbol"][symbol] = (
                                time.time()
                            )

                        if state["daily_pnl"] <= -DAILY_LOSS_LIMIT:
                            state["running"] = False

                remove_pending_for_close(
                    symbol, position_side, entry, quantity
                )

                if added:
                    save_state()
                    update_learning(trade)

                    log.info(
                        "BYBIT CLOSED TRADE RECOVERED | %s | %s | NET %.8f | FEES %.8f",
                        symbol, position_side, net, fees
                    )

        except Exception:
            log.exception(
                "Closed PnL recovery failed for %s", symbol
            )


# ============================================================
# LIVE POSITION MONITOR / RECONCILIATION
# ============================================================

def monitor_positions():
    if private_api is None:
        return

    try:
        record_exchange_closed_trades()

        exchange_positions = get_exchange_positions()

        with lock:
            old_positions = [dict(p) for p in state["positions"]]
            pending_positions = [
                dict(p) for p in state["pending_closed_positions"]
            ]

        metadata_positions = old_positions + pending_positions

        for live in exchange_positions:
            old = next(
                (
                    p for p in metadata_positions
                    if position_matches(p, live)
                ),
                None
            )

            if old:
                live["opened"] = old.get("opened", "")
                live["feature_snapshot"] = old.get(
                    "feature_snapshot", {}
                )

        for old in old_positions:
            still_open = any(
                position_matches(old, live)
                for live in exchange_positions
            )

            if not still_open:
                add_pending_position(old)

        with lock:
            remaining_pending = []

            for pending in state["pending_closed_positions"]:
                is_open = any(
                    position_matches(pending, live)
                    for live in exchange_positions
                )

                if not is_open:
                    remaining_pending.append(pending)

            state["pending_closed_positions"] = remaining_pending
            state["positions"] = exchange_positions

        wallet = get_wallet()

        with lock:
            state["balance"] = wallet["wallet_balance"]
            state["account_balance"] = wallet["wallet_balance"]
            state["private_status"] = "CONNECTED - LIVE HEDGE MODE"

        save_state()
        record_exchange_closed_trades()

    except Exception:
        log.exception("Live position monitor failed")

        with lock:
            state["private_status"] = "LIVE SYNC ERROR"


# ============================================================
# DAILY RISK
# ============================================================

def risk_check():
    with lock:
        realized = number(state["daily_pnl"])
        unrealized = sum(
            number(p.get("unrealized_pnl"))
            for p in state["positions"]
        )

        total = realized + unrealized

        if total <= -DAILY_LOSS_LIMIT:
            state["running"] = False
            log.warning("DAILY LOSS LIMIT REACHED | %.4f", total)
            return False

    return True


# ============================================================
# PRIVATE ACCOUNT CHECK
# ============================================================

def check_private_account():
    if private_api is None:
        with lock:
            state["private_status"] = "NOT CONFIGURED"
        return

    try:
        wallet = get_wallet()

        with lock:
            state["account_balance"] = wallet["wallet_balance"]
            state["balance"] = wallet["wallet_balance"]
            state["private_status"] = "CONNECTED - LIVE HEDGE MODE"

    except Exception:
        with lock:
            state["private_status"] = "CONNECTION FAILED"

        log.exception("Private account check failed")

    save_state()


def get_coin_5m_direction(candles, five):
    """Return BULLISH/BEARISH only after completed-candle confirmation."""
    candle_direction = three_candle_direction(candles)
    if candle_direction == "LONG":
        if five["ema9"] > five["ema21"] and five["rsi6"] >= 50:
            return "BULLISH"
    elif candle_direction == "SHORT":
        if five["ema9"] < five["ema21"] and five["rsi6"] <= 50:
            return "BEARISH"
    return "NEUTRAL"


def apply_coin_reversal_protection(symbol, direction):
    """Close only this coin's open position that opposes its confirmed 5m trend."""
    if direction not in ("BULLISH", "BEARISH"):
        return []

    expected_side = "LONG" if direction == "BULLISH" else "SHORT"
    with lock:
        opposing = [
            dict(position) for position in state["positions"]
            if position.get("symbol") == symbol
            and position.get("side") in ("LONG", "SHORT")
            and position.get("side") != expected_side
        ]

    actions = []
    for position in opposing:
        reason = "PER-COIN 5M REVERSAL TO " + direction
        if close_live_position(position, reason=reason):
            actions.append({
                "side": position.get("side"),
                "status": "CLOSE SENT",
                "reason": reason
            })
            log.warning(
                "PER-COIN REVERSAL CLOSE SENT | %s | old=%s | new=%s",
                symbol, position.get("side"), direction
            )
        else:
            actions.append({
                "side": position.get("side"),
                "status": "CLOSE FAILED",
                "reason": reason
            })
            log.error(
                "PER-COIN REVERSAL CLOSE FAILED | %s | old=%s | new=%s",
                symbol, position.get("side"), direction
            )
    return actions


# ============================================================
# SCANNER - 5M ONLY + RSI6 + PER-COIN REVERSAL PROTECTION
# ============================================================

def scan_symbol(symbol, btc_context=None):
    btc_context = btc_context or {"direction": "NEUTRAL"}

    five_candles = get_candles(symbol, CANDLE_INTERVAL, 200)
    five = analyze_candles(five_candles)

    live_price = get_price(symbol)

    # Keep the last completed candle close separately.
    five["last_close"] = five["price"]

    # Use current live Bybit price for momentum calculation.
    five["price"] = live_price

    candle_patterns = detect_candlestick_patterns(five_candles)
    coin_direction = get_coin_5m_direction(five_candles, five)
    reversal_actions = apply_coin_reversal_protection(
        symbol, coin_direction
    )
    imbalance = get_orderbook(symbol)
    funding = get_funding(symbol)
    oi_change = get_open_interest(symbol)
    news_bias = get_news_bias(symbol)

    signal = calculate_signal(
        five,
        imbalance,
        funding,
        oi_change,
        candle_patterns,
        btc_context,
        news_bias
    )

    # Strict BTC master filter: only trade in BTC's direction.
    # NEUTRAL or missing BTC data blocks all new entries.
    if signal["signal"] in ("LONG", "SHORT"):
        btc_block_reason = btc_entry_block_reason(
            btc_context.get("direction", "NEUTRAL"),
            signal["signal"]
        )
        if btc_block_reason:
            signal["signal"] = "WAIT"
            signal["entry_reason"] = btc_block_reason

    trend = (
        "BULLISH"
        if five["ema9"] > five["ema21"] and five["ema21"] > five["ema50"]
        else "BEARISH"
        if five["ema9"] < five["ema21"] and five["ema21"] < five["ema50"]
        else "MIXED"
    )

    live_momentum = (
        "BULLISH"
        if signal["live_momentum_score"] > 0
        else "BEARISH"
        if signal["live_momentum_score"] < 0
        else "NEUTRAL"
    )

    data = {
        "symbol": symbol,
        "price": live_price,
        "timeframe": "5m",

        # RSI6 is the entry RSI.
        "rsi6": round(five["rsi6"], 2),
        "rsi6_5m": round(five["rsi6"], 2),

        # RSI14 remains available for monitoring.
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
        "coin_direction_5m": coin_direction,
        "reversal_actions": reversal_actions,

        # Kept for dashboard compatibility; all calculations are 5m.
        "trend_15m": trend,
        "hourly_trend": trend,

        "live_momentum": live_momentum,
        "btc_direction": signal["btc_direction"],
        "btc_score_adjustment": signal["btc_score_adjustment"],

        **signal,

        "entry_status": "WAITING",
        "entry_block_reason": signal.get(
            "entry_reason", "No signal"
        ),
        "updated": now_text(),
        "data_error": None
    }

    if coin_direction in ("BULLISH", "BEARISH"):
        allowed_side = "LONG" if coin_direction == "BULLISH" else "SHORT"
        if signal["signal"] in ("LONG", "SHORT") and signal["signal"] != allowed_side:
            signal["signal"] = "WAIT"
            signal["entry_reason"] = (
                "BLOCKED: coin 5m direction confirmed " + coin_direction
            )
            data["signal"] = "WAIT"
            data["entry_reason"] = signal["entry_reason"]
            data["entry_block_reason"] = signal["entry_reason"]

    if signal["signal"] in ("LONG", "SHORT"):
        block_reason = get_entry_block_reason(
            symbol, signal["signal"], live_price
        )

        if block_reason:
            data["entry_status"] = "BLOCKED"
            data["entry_block_reason"] = block_reason
        else:
            data["entry_status"] = "READY"
            data["entry_block_reason"] = (
                "Live entry conditions approved"
            )

    else:
        data["entry_status"] = "WAITING"
        data["entry_block_reason"] = signal.get(
            "entry_reason", "No valid signal"
        )

    with lock:
        state["symbols"][symbol] = data
        should_open = (
            state["running"]
            and signal["signal"] in ("LONG", "SHORT")
        )

    if should_open:
        opened, open_reason = open_live_position(
            symbol,
            signal["signal"],
            live_price,
            signal["features"],
            five["atr"]
        )

        if opened:
            data["entry_status"] = "OPENED"
            data["entry_block_reason"] = "Live Bybit position opened"

            log.info(
                "LIVE ENTRY TRIGGERED | %s | %s | %s",
                symbol, signal["signal"], signal.get("entry_reason")
            )

        else:
            data["entry_status"] = "BLOCKED"
            data["entry_block_reason"] = open_reason

            log.info(
                "LIVE ENTRY BLOCKED | %s | %s | %s",
                symbol, signal["signal"], open_reason
            )

        with lock:
            state["symbols"][symbol] = data

    return data


# ============================================================
# BACKGROUND WORKER
# ============================================================

def background_worker():
    log.info("CoinSentra V16.12 LIVE per-coin reversal worker started")
    last_private_check = 0.0

    while True:
        cycle_start = time.time()

        try:
            reset_daily()
            monitor_positions()
            refresh_news()

            # Fetch BTC direction once per scan cycle.
            # If it fails, use NEUTRAL and continue scanning altcoins.
            btc_context = get_btc_market_context()

            with lock:
                state["btc_market"] = btc_context

            for symbol in SYMBOLS:
                try:
                    scan_symbol(symbol, btc_context)

                except Exception as error:
                    log.exception("Scan failed for %s", symbol)

                    with lock:
                        existing = dict(
                            state["symbols"].get(symbol, {})
                        )

                        existing["symbol"] = symbol
                        existing["data_error"] = str(error)[:180]
                        existing["entry_status"] = "SCAN ERROR"
                        existing["entry_block_reason"] = str(error)[:180]

                        state["symbols"][symbol] = existing

            risk_check()

            with lock:
                state["last_scan"] = now_text()
                state["scan_count"] += 1
                state["last_error"] = None

            save_state()

        except Exception:
            log.exception("Worker cycle failed")

            with lock:
                state["last_error"] = "Worker cycle failed"

            save_state()

        if time.time() - last_private_check >= 300:
            check_private_account()
            last_private_check = time.time()

        elapsed = time.time() - cycle_start
        time.sleep(max(1, SCAN_SECONDS - elapsed))


def start_worker_once():
    global worker_started

    with worker_lock:
        if worker_started:
            return

        thread = threading.Thread(
            target=background_worker,
            name="CoinSentraV16_12Worker",
            daemon=True
        )

        thread.start()
        worker_started = True


# ============================================================
# PERFORMANCE
# ============================================================

def trade_statistics():
    with lock:
        trades = [
            dict(t) for t in state["history"] if clean_trade(t)
        ]

    pnls = [number(t.get("pnl")) for t in trades]
    wins_list = [p for p in pnls if p > 0]
    losses_list = [p for p in pnls if p < 0]

    wins = len(wins_list)
    losses = len(losses_list)
    count = len(pnls)

    realized = sum(pnls)
    fees = sum(number(t.get("fees")) for t in trades)

    gross_wins = sum(wins_list)
    gross_losses = abs(sum(losses_list))

    profit_factor = (
        gross_wins / gross_losses
        if gross_losses
        else (gross_wins if gross_wins else 0)
    )

    average_win = gross_wins / wins if wins else 0
    average_loss = gross_losses / losses if losses else 0

    chronological = list(reversed(pnls))
    running_equity = START_BALANCE
    peak_equity = START_BALANCE
    max_drawdown = 0.0

    for pnl in chronological:
        running_equity += pnl
        peak_equity = max(peak_equity, running_equity)

        if peak_equity > 0:
            drawdown = (
                (peak_equity - running_equity) / peak_equity * 100
            )
            max_drawdown = max(max_drawdown, drawdown)

    return {
        "completed_count": count,
        "wins": wins,
        "losses": losses,
        "breakeven": count - wins - losses,
        "win_rate": round(wins / count * 100, 2) if count else 0,
        "history_realized_pnl": round(realized, 4),
        "total_fees": round(fees, 4),
        "profit_factor": round(profit_factor, 3),
        "average_win": round(average_win, 4),
        "average_loss": round(average_loss, 4),
        "max_drawdown": round(max_drawdown, 2)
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
        "weights": dict(learning["weights"])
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
<title>CoinSentra Trading Brain V16.8 LIVE NEWS</title>
<style>
*{box-sizing:border-box}
body{background:#080d18;color:#e9efff;font-family:Arial;margin:0;padding:15px}
h1{color:#36d9ff;font-size:25px}
h2{color:#36d9ff;font-size:18px}
.card{background:#121d30;border:1px solid #263a58;border-radius:12px;padding:14px;margin:10px 0}
.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
.big{font-size:22px;font-weight:bold;color:#35e0b0;margin-top:7px;overflow-wrap:anywhere}
.small{font-size:12px;color:#9bb0ce;line-height:1.6}
button{padding:13px;border:0;border-radius:8px;font-weight:bold;margin:5px 2px;cursor:pointer}
.start{background:#16b981;color:white}
.stop{background:#dc2525;color:white}
table{width:100%;border-collapse:collapse;font-size:12px;min-width:650px}
td,th{padding:9px 6px;border-bottom:1px solid #293a50;text-align:left;white-space:nowrap}
th{color:#9bb0ce}
.green{color:#39df9a}
.red{color:#ff7070}
.yellow{color:#ffcf65}
.scroll{overflow-x:auto}
.statgrid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px}
.stat{background:#0c1728;border-radius:8px;padding:10px}
.stat strong{display:block;font-size:18px;margin-top:5px}
.weight{display:flex;justify-content:space-between;padding:6px 0;border-bottom:1px solid #293a50}
.pattern{font-weight:bold}
.entry-block{color:#ffcf65;font-weight:bold}
.entry-ready{color:#39df9a;font-weight:bold}
.entry-opened{color:#36d9ff;font-weight:bold}
</style>
</head>
<body>

<h1>COINSENTRA AI</h1>
<div class="small">TRADING BRAIN V16.11 | BYBIT MAINNET | LIVE HEDGE MODE | 12X LEVERAGE | 5M INDICATORS | BTC DIRECTION FILTER | MAX 3 POSITIONS</div>

<div class="grid">
<div class="card">Wallet Balance<div class="big" id="balance">$0.00</div></div>
<div class="card">Total Equity<div class="big" id="equity">$0.00</div></div>
<div class="card">Unrealized PNL<div class="big" id="unrealized">$0.00</div></div>
<div class="card">Daily Net PNL<div class="big" id="daily">$0.00</div></div>
<div class="card">Available Balance<div class="big" id="available">$0.00</div></div>
<div class="card">Open Positions<div class="big" id="count">0 / 3</div></div>
</div>

<div class="card">
<h2>BITCOIN MARKET DIRECTION - 5M</h2>
<div class="big" id="btc-direction">WAITING</div>
<div class="small" id="btc-details">Waiting for BTC market data...</div>
</div>

<div class="card">
<h2>CRYPTO NEWS INTELLIGENCE</h2>
<div class="small" id="news-status">Waiting for RSS news refresh...</div>
<div class="small">News score range: -10 to +10. Positive supports LONG scoring; negative supports SHORT scoring. News alone never opens a trade.</div>
<h3>NEWS SCORE BY COIN</h3>
<div id="news-coins" class="small">Waiting for coin news analysis...</div>
<h3>Latest headlines</h3>
<div id="news-items" class="small">News headlines will appear here.</div>
</div>

<div class="card">
<h2>CONTROL CENTER</h2>
<button class="stop" onclick="control('stop')">END TRADING (C)</button>
<button class="start" onclick="control('start')">START TRADING (V)</button>
<p id="control" class="small">Loading...</p>
<p class="small">Stopping disables new entries. Existing live positions remain monitored by the bot and their exchange-side TP/SL remains active.</p>
</div>

<div class="card">
<h2>ADAPTIVE AI LEARNING</h2>
<div class="statgrid">
<div class="stat"><span class="small">Learning samples</span><strong id="learnsamples">0</strong></div>
<div class="stat"><span class="small">Weight updates</span><strong id="learnupdates">0</strong></div>
<div class="stat"><span class="small">Last result</span><strong id="learnresult">Waiting</strong></div>
<div class="stat"><span class="small">Learning status</span><strong id="learnstatus">Collecting data</strong></div>
</div>
<p class="small" id="learnmessage">Learning uses completed exchange trades.</p>
<h2>INDICATOR WEIGHTS</h2>
<div id="weights" class="small">Waiting...</div>
</div>

<div class="card">
<h2>TRADE PERFORMANCE</h2>
<div class="statgrid">
<div class="stat"><span class="small">Completed trades</span><strong id="completed">0</strong></div>
<div class="stat"><span class="small">Win rate</span><strong id="winrate">0%</strong></div>
<div class="stat"><span class="small">Winning trades</span><strong class="green" id="wins">0</strong></div>
<div class="stat"><span class="small">Losing trades</span><strong class="red" id="losses">0</strong></div>
<div class="stat"><span class="small">Realized net PNL</span><strong id="realized">$0.00</strong></div>
<div class="stat"><span class="small">Recorded fees</span><strong id="fees">$0.00</strong></div>
<div class="stat"><span class="small">Profit factor</span><strong id="profitfactor">0</strong></div>
<div class="stat"><span class="small">Average win / loss</span><strong id="averages">0 / 0</strong></div>
<div class="stat"><span class="small">Maximum drawdown</span><strong id="drawdown">0%</strong></div>
</div>
</div>

<div class="card">
<h2>BYBIT MAINNET CONNECTION</h2>
<div id="private">Checking...</div>
<div id="account" class="small"></div>
<div class="small">Live Unified USDT account connection. Orders use Hedge Mode position indexes. Exchange-side TP/SL is attached to each confirmed position.</div>
</div>

<div class="card">
<h2>MARKET SCANNER</h2>
<div id="scanner" class="small">WAITING FOR MARKET DATA</div>
<div class="scroll">
<table>
<thead><tr><th>COIN</th><th>PRICE</th><th>LONG</th><th>SHORT</th><th>SIGNAL</th><th>5M TREND</th><th>BTC</th><th>ENTRY STATUS</th></tr></thead>
<tbody id="markets"></tbody>
</table>
</div>
</div>

<div class="card">
<h2>INDICATORS (5M ONLY)</h2>
<div id="indicators" class="small">Waiting for market data...</div>
</div>

<div class="card">
<h2>OPEN LIVE POSITIONS</h2>
<div class="scroll">
<table>
<thead><tr><th>COIN</th><th>SIDE</th><th>ENTRY</th><th>LIVE PRICE</th><th>UNREALIZED PNL</th><th>MARGIN</th><th>TP</th><th>SL</th></tr></thead>
<tbody id="positions"></tbody>
</table>
</div>
</div>

<div class="card">
<h2>COMPLETED TRADE HISTORY</h2>
<div class="small">Closed exchange trades only. Net PNL uses Bybit closedPnl without deducting trading fees twice.</div>
<div class="scroll">
<table>
<thead><tr><th>CLOSED</th><th>COIN</th><th>SIDE</th><th>ENTRY</th><th>EXIT</th><th>GROSS PNL</th><th>FEES</th><th>NET PNL</th><th>REASON</th></tr></thead>
<tbody id="history"></tbody>
</table>
</div>
</div>

<div class="card small">
Version 16.12 LIVE NEWS | 12x leverage | Per-coin 5m reversal protection | Corrected Wilder RSI, ATR and ADX<br>
5-minute candles only | Per-coin reversal: 3 completed candles + EMA9/21 + RSI6<br>
BTC direction is a score modifier only; each coin controls its own 5m reversal protection<br>
Live momentum + news score refreshed on 20-second scan; RSS refresh every 4 minutes<br>
Early entry: EMA9/EMA21 + live price + RSI6 + score 50, 8-point score lead<br>Three-candle confirmation remains as an alternate entry<br>
Patterns: Engulfing, Hammer, Shooting Star, Morning/Evening Star, Three Soldiers/Crows, Doji, Wicks<br>
Maximum 3 positions | Exchange minimum notional applies<br>
Stop loss 1.2% | Take profit 1.5%<br>
60-second cooldown | Live Bybit mainnet trading<br>
Hedge Mode | Exchange-side Mark Price TP/SL<br>
Storage: Local JSON file | Closed-trade recovery enabled<br>
Last scan: <span id="last">Waiting</span><br>
Last error: <span id="error">None</span>
</div>

<script>
async function control(action){
 const message=document.getElementById('control');
 if(action==='stop'){
  if(!confirm('Stop new entries? Existing live positions remain monitored.'))return;
 }
 message.textContent='Sending command...';
 try{
  const response=await fetch('/control/'+action,{method:'POST'});
  const data=await response.json();
  message.textContent=data.message||data.error||'Command received';
  update();
 }catch(e){
  message.textContent='Could not contact bot.';
 }
}

document.addEventListener('keydown',function(e){
 if(e.target.tagName==='INPUT'||e.target.tagName==='TEXTAREA')return;
 if(e.key.toLowerCase()==='c')control('stop');
 if(e.key.toLowerCase()==='v')control('start');
});

function money(x){return '$'+Number(x||0).toFixed(2);}
function price(x){let n=Number(x||0);return n?n.toPrecision(8):'-';}
function safe(x){
 return String(x??'').replace(/[&<>"']/g,c=>({
  '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'
 }[c]));
}
function color(x){return x==='LONG'?'green':x==='SHORT'?'red':'yellow';}
function pnlColor(x){return Number(x)>=0?'green':'red';}
function entryClass(x){
 if(x==='OPENED')return 'entry-opened';
 if(x==='READY')return 'entry-ready';
 if(x==='BLOCKED'||x==='SCAN ERROR')return 'entry-block';
 return 'yellow';
}

async function update(){
 try{
  let r=await fetch('/api/data',{cache:'no-store'});
  if(!r.ok)throw new Error('API error');
  let d=await r.json();

  document.getElementById('balance').textContent=money(d.balance);
  document.getElementById('equity').textContent=money(d.equity);
  document.getElementById('unrealized').textContent=money(d.unrealized);
  document.getElementById('daily').textContent=money(d.daily_pnl);
  document.getElementById('available').textContent=money(d.available_balance);
  document.getElementById('count').textContent=d.positions.length+' / 3';

  document.getElementById('control').textContent=
   d.running?'LIVE TRADING ACTIVE - NEW ENTRIES ENABLED':'LIVE TRADING STOPPED - MONITORING POSITIONS';

  document.getElementById('private').textContent=d.private_status;
  document.getElementById('account').textContent=
   d.account_balance===null?'Account balance unavailable':'Bybit USDT wallet: '+money(d.account_balance);

  document.getElementById('last').textContent=d.last_scan||'Waiting';
  document.getElementById('error').textContent=d.last_error||'None';

  let btc=d.btc_market||{};
  let btcDirection=btc.direction||'NEUTRAL';
  document.getElementById('btc-direction').textContent=
   'BTC '+btcDirection;

  document.getElementById('btc-direction').className=
   'big '+(btcDirection==='BULLISH'?'green':btcDirection==='BEARISH'?'red':'yellow');

  document.getElementById('btc-details').textContent=
   'Price: '+price(btc.price)+
   ' | RSI6: '+(btc.rsi6??'-')+
   ' | RSI14: '+(btc.rsi14??'-')+
   ' | EMA9: '+price(btc.ema9)+
   ' | EMA21: '+price(btc.ema21)+
   ' | EMA50: '+price(btc.ema50)+
   ' | Direction score: '+(btc.bullish_score??'-')+'/'+(btc.bearish_score??'-')+
   ' | Updated: '+(btc.updated||'Waiting')+
   (btc.data_error?' | ERROR: '+btc.data_error:'');

  let news=d.news||{};
  document.getElementById('news-status').textContent=
   'Sources: '+(news.source_count||0)+' | Updated: '+(news.last_refresh||'Waiting')+
   ' | Maximum influence: +/-'+(news.max_score??10)+' points'+
   (news.last_error?' | Some feeds unavailable':'');

  let coinNewsHtml='';
  let coinNews=news.by_symbol||{};
  for(let symbol of ['BTCUSDT','ETHUSDT','XRPUSDT','SOLUSDT','SUIUSDT','ADAUSDT','NEARUSDT']){
   let analysis=coinNews[symbol]||{score:0,headlines:[]};
   let score=Number(analysis.score||0);
   let scoreClass=score>0?'news-positive':score<0?'news-negative':'news-neutral';
   let headlineHtml='';
   for(let item of (analysis.headlines||[]).slice(0,5)){
    let sentiment=String(item.sentiment||'NEUTRAL').toUpperCase();
    let sentimentClass=sentiment==='POSITIVE'?'news-positive':sentiment==='NEGATIVE'?'news-negative':sentiment==='MIXED'?'news-mixed':'news-neutral';
    headlineHtml+=`<p><span class="${sentimentClass}">${safe(sentiment)}</span> <b>${safe(item.source)}:</b> ${safe(item.title)} <span class="small">${safe(item.published||'')}</span></p>`;
   }
   coinNewsHtml+=`<div class="news-coin"><div><b>${safe(symbol.replace('USDT',''))}</b> NEWS SCORE: <span class="news-score ${scoreClass}">${score>0?'+':''}${score}</span> / +/-10</div>${headlineHtml||'<p>No matching recent headlines.</p>'}</div>`;
  }
  document.getElementById('news-coins').innerHTML=coinNewsHtml;

  let newsRows='';
  for(let item of (news.items||[]).slice(0,15)){
   newsRows+=`<p><b>${safe(item.source)}:</b> ${safe(item.title)}
   <span class="small">(${safe(item.published||'')})</span></p>`;
  }
  document.getElementById('news-items').innerHTML=
   newsRows||'No recent headlines received yet.';

  let s=d.stats;
  document.getElementById('completed').textContent=s.completed_count;
  document.getElementById('winrate').textContent=s.win_rate+'%';
  document.getElementById('wins').textContent=s.wins;
  document.getElementById('losses').textContent=s.losses;
  document.getElementById('realized').textContent=money(s.history_realized_pnl);
  document.getElementById('fees').textContent=money(s.total_fees);
  document.getElementById('profitfactor').textContent=s.profit_factor;
  document.getElementById('averages').textContent=money(s.average_win)+' / '+money(s.average_loss);
  document.getElementById('drawdown').textContent=s.max_drawdown+'%';

  let learning=d.learning;
  document.getElementById('learnsamples').textContent=learning.samples+'/'+learning.minimum_samples+' minimum';
  document.getElementById('learnupdates').textContent=learning.updates;
  document.getElementById('learnresult').textContent=learning.last_result||'Waiting';
  document.getElementById('learnstatus').textContent=
   learning.samples>=learning.minimum_samples?'ADAPTIVE':'COLLECTING';

  document.getElementById('learnmessage').textContent=
   learning.samples>=learning.minimum_samples
   ?'Adaptive learning active. Last update: '+(learning.last_update||'N/A')
   :'Waiting for '+Math.max(0,learning.minimum_samples-learning.samples)+' eligible completed trades.';

  let weightRows='';
  for(let [name,value] of Object.entries(learning.weights||{})){
   weightRows+=`<div class="weight"><span>${safe(name.replaceAll('_',' ').toUpperCase())}</span><b>${Number(value).toFixed(3)}x</b></div>`;
  }
  document.getElementById('weights').innerHTML=weightRows||'Waiting...';
  document.getElementById('scanner').textContent=d.last_scan?'ACTIVE':'WAITING';

  let rows='';
  let details='';

  for(let s of Object.values(d.symbols)){
   rows+=`<tr>
   <td>${safe(s.symbol)}</td><td>${price(s.price)}</td>
   <td class="green">${s.long_score??0}</td>
   <td class="red">${s.short_score??0}</td>
   <td class="${color(s.signal)}">${safe(s.signal||'WAIT')}</td>
   <td>${safe(s.trend_5m||'-')}</td>
   <td>${safe(s.btc_direction||'NEUTRAL')}</td>
   <td class="${entryClass(s.entry_status)}">${safe(s.entry_status||'WAITING')}</td></tr>`;

   details+=`<p><b>${safe(s.symbol)}</b> |
   5M RSI6 ${s.rsi6_5m??s.rsi6??'-'} |
   5M RSI14 ${s.rsi_5m??'-'} |
   5M ADX ${s.adx??'-'} |
   5M ATR ${price(s.atr)} |
   5M Volume ${s.volume_ratio??'-'}x |
   Orderbook ${s.orderbook_imbalance??'-'} |
   Funding ${s.funding??'-'} |
   OI ${s.oi_change??'-'}% |
   BTC SCORE MODIFIER ${s.btc_score_adjustment??0} |
   COIN 5M DIRECTION ${safe(s.coin_direction_5m||'NEUTRAL')} |
   NEWS BIAS ${s.news_bias??0} |
   LIVE MOMENTUM ${safe(s.live_momentum||'NEUTRAL')}
   (${s.live_momentum_score??0} points; ${s.live_move_atr??0} ATR) |
   <span class="pattern">CANDLE: ${safe(s.candle_pattern||'No pattern')} (${safe(s.candle_signal||'NEUTRAL')})</span> |
   THREE CANDLE: ${safe(s.three_candle_direction||'NONE')} |
   ENTRY: ${safe(s.entry_reason||'-')} |
   <span class="${entryClass(s.entry_status)}">STATUS: ${safe(s.entry_status||'WAITING')}</span> |
   <span class="entry-block">REASON: ${safe(s.entry_block_reason||'-')}</span>
   ${s.data_error?' | ERROR: '+safe(s.data_error):''}</p>`;
  }

  document.getElementById('markets').innerHTML=rows||'<tr><td colspan="8">Waiting for market scan</td></tr>';
  document.getElementById('indicators').innerHTML=details||'Waiting for data';

  let positionRows='';

  for(let p of d.positions){
   positionRows+=`<tr>
    <td>${safe(p.symbol)}</td><td>${safe(p.side)}</td>
    <td>${price(p.entry)}</td><td>${price(p.current_price)}</td>
    <td class="${pnlColor(p.unrealized_pnl)}">${money(p.unrealized_pnl)}</td>
    <td>${money(p.margin)}</td><td>${price(p.take_profit)}</td>
    <td>${price(p.stop_loss)}</td></tr>`;
  }

  document.getElementById('positions').innerHTML=
   positionRows||'<tr><td colspan="8">No open live positions</td></tr>';

  let historyRows='';

  for(let p of d.history){
   historyRows+=`<tr>
    <td>${safe(p.closed||'-')}</td><td>${safe(p.symbol)}</td>
    <td>${safe(p.side)}</td><td>${price(p.entry)}</td>
    <td>${price(p.exit)}</td><td>${money(p.gross_pnl)}</td>
    <td>${money(p.fees)}</td>
    <td class="${pnlColor(p.pnl)}">${money(p.pnl)}</td>
    <td>${safe(p.reason)}</td></tr>`;
  }

  document.getElementById('history').innerHTML=
   historyRows||'<tr><td colspan="9">No completed trades yet</td></tr>';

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
        "paper_trading": False,
        "trading_mode": "LIVE HEDGE MODE",
        "leverage": LEVERAGE,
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
            "version": state["version"],
            "running": state["running"],
            "last_scan": state["last_scan"],
            "last_error": state["last_error"],
            "symbols": state["symbols"],
            "btc_market": state["btc_market"],
            "scan_count": state["scan_count"],
            "open_positions": len(state["positions"]),
            "pending_closed_positions": len(
                state["pending_closed_positions"]
            ),
            "completed_trades": len(state["history"]),
            "learning": state["learning"],
            "trading_mode": "LIVE HEDGE MODE",
            "leverage": LEVERAGE
        })


@app.route("/api/data")
def api_data():
    start_worker_once()

    with lock:
        positions = [dict(p) for p in state["positions"]]
        history = []

        for item in state["history"]:
            trade = clean_trade(item)
            if trade:
                history.append(trade)

        symbols = copy.deepcopy(state["symbols"])
        btc_market = copy.deepcopy(state["btc_market"])
        daily_pnl = number(state["daily_pnl"])
        running = state["running"]
        last_scan = state["last_scan"]
        private_status = state["private_status"]
        account_balance = state["account_balance"]
        last_error = state["last_error"]

    totals = account_totals()

    return jsonify({
        **totals,
        "daily_pnl": round(daily_pnl, 4),
        "positions": positions,
        "history": history[:100],
        "symbols": symbols,
        "btc_market": btc_market,
        "news": news_snapshot(),
        "running": running,
        "last_scan": last_scan,
        "private_status": private_status,
        "account_balance": account_balance,
        "last_error": last_error,
        "stats": trade_statistics(),
        "learning": learning_statistics(),
        "trading_mode": "LIVE HEDGE MODE",
        "leverage": LEVERAGE
    })


@app.route("/api/history")
def api_history():
    with lock:
        history = [
            trade
            for item in state["history"]
            if (trade := clean_trade(item)) is not None
        ]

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
        "message": "Live trading stopped. Existing positions remain monitored."
    })


@app.route("/control/start", methods=["POST"])
def start():
    if private_api is None:
        return jsonify({
            "status": "error",
            "error": "Bybit private API is not configured"
        }), 503

    try:
        wallet = get_wallet()

        if wallet["equity"] <= 0:
            return jsonify({
                "status": "blocked",
                "error": "Bybit account equity is zero or negative"
            }), 403

    except Exception as error:
        return jsonify({
            "status": "error",
            "error": "Bybit account check failed: " + str(error)[:160]
        }), 503

    with lock:
        if state["daily_pnl"] <= -DAILY_LOSS_LIMIT:
            return jsonify({
                "status": "blocked",
                "error": "Daily loss limit reached"
            }), 403

        state["running"] = True

    saved = save_state()

    if not saved:
        with lock:
            state["running"] = False

        return jsonify({
            "status": "error",
            "error": "Could not save state. Trading remains stopped."
        }), 500

    return jsonify({
        "status": "started",
        "message": "Live Bybit trading started"
    })


# ============================================================
# STARTUP
# ============================================================

load_state()
recover_learning()

if __name__ == "__main__":
    start_worker_once()

    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 8080)),
        debug=False,
        use_reloader=False,
        threaded=True
    )