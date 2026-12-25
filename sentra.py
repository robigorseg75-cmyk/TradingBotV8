import json
import os
import re
import time
import threading
from datetime import datetime, timezone
from urllib.parse import urlparse, parse_qs, quote
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

# ============================================================
# COINSENTRA AI BUYER BETA 6.0
# Multi-chain crypto discovery and buyer research
# ============================================================

HOST = "0.0.0.0"
PORT = int(os.environ.get("PORT", "8080"))

GECKO = "https://api.geckoterminal.com/api/v2"
GOPLUS = "https://api.gopluslabs.io/api/v1"
RUGCHECK = "https://api.rugcheck.xyz/v1"

REQUEST_TIMEOUT = 15
REFRESH_SECONDS = 90
MAX_RETRY_SECONDS = 600
MAX_POOLS_PER_CHAIN = 20

NETWORKS = {
    "solana": {
        "name": "Solana",
        "gecko": "solana",
        "chain_id": None,
        "explorer": "https://solscan.io/token/"
    },
    "ethereum": {
        "name": "Ethereum",
        "gecko": "eth",
        "chain_id": "1",
        "explorer": "https://etherscan.io/token/"
    },
    "bnb": {
        "name": "BNB Chain",
        "gecko": "bsc",
        "chain_id": "56",
        "explorer": "https://bscscan.com/token/"
    },
    "base": {
        "name": "Base",
        "gecko": "base",
        "chain_id": "8453",
        "explorer": "https://basescan.org/token/"
    }
}

cache_lock = threading.Lock()
cached_pools = []
last_success = None
last_errors = {}
analysis_cache = {}
analysis_lock = threading.Lock()


# ============================================================
# GENERAL HELPERS
# ============================================================

def safe_number(value):
    try:
        result = float(value)
        if result != result or result in (float("inf"), float("-inf")):
            return 0.0
        return result
    except (TypeError, ValueError):
        return 0.0


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def get_age_seconds(created_at):
    if not created_at:
        return 999999999
    try:
        created = datetime.fromisoformat(
            str(created_at).replace("Z", "+00:00")
        )
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        return max(
            0,
            int((datetime.now(timezone.utc) - created).total_seconds())
        )
    except (ValueError, TypeError):
        return 999999999


def age_text(seconds):
    if seconds >= 999999999:
        return "Unknown"
    if seconds < 60:
        return str(seconds) + " sec"
    if seconds < 3600:
        return str(seconds // 60) + " min"
    if seconds < 86400:
        return str(seconds // 3600) + " hr"
    return str(seconds // 86400) + " days"


def api_get(url, extra_headers=None):
    headers = {
        "Accept": "application/json",
        "User-Agent": "CoinSentraAI/6.0 BuyerResearch"
    }
    if extra_headers:
        headers.update(extra_headers)

    request = Request(url, headers=headers)

    with urlopen(request, timeout=REQUEST_TIMEOUT) as response:
        return json.loads(response.read().decode("utf-8"))


def clamp(value, minimum=0, maximum=100):
    return max(minimum, min(maximum, int(round(value))))


# ============================================================
# OPPORTUNITY SCORING
# This is a market-data heuristic, not a buy signal.
# ============================================================

def calculate_scores(liquidity, volume, age_seconds):
    score = 0
    risk = 0

    if liquidity >= 50000:
        score += 30
    elif liquidity >= 20000:
        score += 25
    elif liquidity >= 10000:
        score += 20
    elif liquidity >= 5000:
        score += 15
    elif liquidity >= 1000:
        score += 8
    else:
        risk += 35

    if volume >= 100000:
        score += 25
    elif volume >= 25000:
        score += 20
    elif volume >= 5000:
        score += 15
    elif volume >= 1000:
        score += 8

    if age_seconds <= 300:
        score += 20
        risk += 25
    elif age_seconds <= 1800:
        score += 18
        risk += 15
    elif age_seconds <= 7200:
        score += 12
        risk += 8
    elif age_seconds <= 86400:
        score += 8
    else:
        score += 4

    if liquidity > 0 and volume > liquidity * 10:
        risk += 15

    return clamp(score), clamp(risk)


# ============================================================
# GECKOTERMINAL DATA
# ============================================================

def parse_pool(pool, included, network_key):
    attributes = pool.get("attributes", {})
    relationships = pool.get("relationships", {})

    token_map = {}
    for item in included:
        if item.get("type") == "token":
            token_map[item.get("id", "")] = item.get("attributes", {})

    base_data = relationships.get("base_token", {}).get("data") or {}
    base_id = base_data.get("id", "")
    token = token_map.get(base_id, {})

    pool_address = attributes.get("address", "")
    token_address = token.get("address", "")

    pool_name = attributes.get("name", "Unknown Pool")
    token_name = token.get("name") or pool_name.split(" / ")[0].strip()
    token_symbol = token.get("symbol") or token_name[:12]

    liquidity = safe_number(attributes.get("reserve_in_usd"))

    volume_data = attributes.get("volume_usd", {})
    if not isinstance(volume_data, dict):
        volume_data = {}

    volume = safe_number(volume_data.get("h24"))
    price = safe_number(attributes.get("base_token_price_usd"))

    market_cap = safe_number(attributes.get("market_cap_usd"))
    if market_cap <= 0:
        market_cap = safe_number(attributes.get("fdv_usd"))

    age_seconds = get_age_seconds(attributes.get("pool_created_at"))
    score, risk = calculate_scores(liquidity, volume, age_seconds)

    network = NETWORKS[network_key]

    return {
        "network": network_key,
        "networkName": network["name"],
        "name": str(token_name)[:100],
        "symbol": str(token_symbol)[:30],
        "address": str(pool_address),
        "tokenAddress": str(token_address),
        "price": price,
        "liquidity": liquidity,
        "volume": volume,
        "marketCap": market_cap,
        "ageSeconds": age_seconds,
        "age": age_text(age_seconds),
        "score": score,
        "riskScore": risk,
        "securityStatus": "NOT CHECKED",
        "securityRisk": None,
        "securityWarnings": [],
        "explorer": network["explorer"] + quote(str(token_address), safe=""),
        "dex": "https://dexscreener.com/" + network["gecko"] + "/" + quote(str(pool_address), safe="")
    }


def fetch_network_pools(network_key):
    network = NETWORKS[network_key]
    url = (
        GECKO + "/networks/" + network["gecko"] +
        "/new_pools?include=base_token,quote_token"
    )

    payload = api_get(url)
    data = payload.get("data", [])
    included = payload.get("included", [])

    results = []

    for pool in data[:MAX_POOLS_PER_CHAIN]:
        try:
            item = parse_pool(pool, included, network_key)
            if item["tokenAddress"] and item["address"]:
                results.append(item)
        except Exception as error:
            print("Pool parsing error:", error)

    return results


def market_data_worker():
    global cached_pools, last_success, last_errors

    retry_seconds = REFRESH_SECONDS

    while True:
        errors = {}
        all_pools = []

        for network_key in NETWORKS:
            try:
                results = fetch_network_pools(network_key)
                all_pools.extend(results)
                errors.pop(network_key, None)
                print(network_key, "updated:", len(results), "pools")

            except Exception as error:
                message = str(error)[:250]
                errors[network_key] = message
                print(network_key, "data error:", message)

        with cache_lock:
            if all_pools:
                cached_pools = all_pools
                last_success = utc_now()

            last_errors = errors

        if all_pools:
            retry_seconds = REFRESH_SECONDS
            time.sleep(REFRESH_SECONDS)
        else:
            retry_seconds = min(
                MAX_RETRY_SECONDS,
                max(60, retry_seconds * 2)
            )
            time.sleep(retry_seconds)


# ============================================================
# TOKEN SEARCH
# ============================================================

def search_tokens(query, network_key):
    if network_key not in NETWORKS:
        raise ValueError("Unsupported network.")

    query = query.strip()[:100]
    if len(query) < 2:
        raise ValueError("Enter at least two characters.")

    network = NETWORKS[network_key]

    url = GECKO + "/search/pools?query=" + quote(query, safe="")

    payload = api_get(url)
    included = payload.get("included", [])
    data = payload.get("data", [])

    results = []

    for pool in data:
        try:
            item = parse_pool(pool, included, network_key)

            # Search results can include other networks.
            pool_id = str(pool.get("id", "")).lower()
            expected = network["gecko"].lower()

            if not pool_id.startswith(expected + "_"):
                continue

            if item["tokenAddress"]:
                results.append(item)

        except Exception:
            continue

    results.sort(
        key=lambda item: item["liquidity"],
        reverse=True
    )

    return results[:15]


# ============================================================
# BUYER SECURITY ANALYSIS
# ============================================================

def analyze_evm_security(network_key, token_address):
    network = NETWORKS[network_key]
    chain_id = network["chain_id"]

    url = (
        GOPLUS + "/token_security/" + chain_id +
        "?contract_addresses=" + quote(token_address, safe="")
    )

    payload = api_get(url)
    result = payload.get("result", {})

    if not isinstance(result, dict):
        raise ValueError("Unexpected GoPlus response.")

    token_data = result.get(token_address.lower())

    if not token_data:
        token_data = result.get(token_address)

    if not isinstance(token_data, dict):
        raise ValueError("Security information not returned.")

    warnings = []
    risk = 0
    checks = []

    def flag(name, description, points):
        nonlocal risk

        value = str(token_data.get(name, "")).lower()

        if value in ("1", "true", "yes"):
            warnings.append(description)
            risk += points
            checks.append({
                "name": description,
                "status": "WARNING"
            })
        elif value in ("0", "false", "no"):
            checks.append({
                "name": description,
                "status": "PASSED"
            })
        else:
            checks.append({
                "name": description,
                "status": "UNKNOWN"
            })

    flag("is_honeypot", "Honeypot detected", 60)
    flag("cannot_buy", "Buying restricted", 50)
    flag("cannot_sell_all", "Selling restrictions detected", 40)
    flag("is_mintable", "Token can be minted", 20)
    flag("hidden_owner", "Hidden owner detected", 30)
    flag("can_take_back_ownership", "Ownership can be reclaimed", 30)
    flag("owner_change_balance", "Owner can change balances", 45)
    flag("transfer_pausable", "Transfers can be paused", 20)
    flag("is_blacklisted", "Blacklist function detected", 20)
    flag("is_open_source", "Contract source not verified", 15)
    flag("is_proxy", "Proxy contract detected", 5)

    buy_tax = safe_number(token_data.get("buy_tax"))
    sell_tax = safe_number(token_data.get("sell_tax"))

    if buy_tax > 10:
        warnings.append("High buy tax: " + str(buy_tax) + "%")
        risk += 20

    if sell_tax > 10:
        warnings.append("High sell tax: " + str(sell_tax) + "%")
        risk += 25

    if buy_tax > 50 or sell_tax > 50:
        risk += 20
        warnings.append("Extremely high transaction tax")

    risk = clamp(risk)

    if risk >= 60:
        level = "HIGH RISK"
    elif risk >= 30:
        level = "CAUTION"
    else:
        level = "LOW DETECTED RISK"

    return {
        "available": True,
        "provider": "GoPlus",
        "riskScore": risk,
        "level": level,
        "warnings": warnings,
        "checks": checks,
        "buyTax": buy_tax,
        "sellTax": sell_tax,
        "source": "GoPlus Token Security API"
    }


def analyze_solana_security(token_address):
    url = RUGCHECK + "/tokens/" + quote(token_address, safe="") + "/report"

    payload = api_get(url)

    if not isinstance(payload, dict):
        raise ValueError("Unexpected RugCheck response.")

    warnings = []
    checks = []
    risk = 0

    token_data = payload.get("token", {})
    if not isinstance(token_data, dict):
        token_data = {}

    mint_authority = token_data.get("mintAuthority")
    freeze_authority = token_data.get("freezeAuthority")

    if mint_authority:
        warnings.append("Mint authority is still enabled")
        checks.append({
            "name": "Mint authority",
            "status": "WARNING"
        })
        risk += 25
    else:
        checks.append({
            "name": "Mint authority",
            "status": "PASSED"
        })

    if freeze_authority:
        warnings.append("Freeze authority is still enabled")
        checks.append({
            "name": "Freeze authority",
            "status": "WARNING"
        })
        risk += 25
    else:
        checks.append({
            "name": "Freeze authority",
            "status": "PASSED"
        })

    risks = payload.get("risks", [])

    for item in risks:
        if not isinstance(item, dict):
            continue

        description = str(
            item.get("description") or item.get("name") or "Detected risk"
        )[:200]

        level = str(item.get("level", "")).lower()

        warnings.append(description)

        if level in ("danger", "critical", "high"):
            risk += 20
        elif level in ("warn", "warning", "medium"):
            risk += 10
        else:
            risk += 5

    rugcheck_score = payload.get("score_normalised")

    if rugcheck_score is None:
        rugcheck_score = payload.get("score_normalized")

    # Do not assume the raw RugCheck score has the same scale
    # as our own 0-100 security risk score.
    if rugcheck_score is not None:
        rugcheck_score = safe_number(rugcheck_score)
        risk = max(risk, clamp(rugcheck_score))

    risk = clamp(risk)

    if risk >= 60:
        level = "HIGH RISK"
    elif risk >= 30:
        level = "CAUTION"
    else:
        level = "LOW DETECTED RISK"

    return {
        "available": True,
        "provider": "RugCheck",
        "riskScore": risk,
        "level": level,
        "warnings": warnings[:30],
        "checks": checks,
        "rugcheckScore": rugcheck_score,
        "source": "RugCheck Solana Token Report"
    }


def perform_analysis(network_key, token_address):
    if network_key not in NETWORKS:
        raise ValueError("Unsupported network.")

    token_address = token_address.strip()

    if not token_address or len(token_address) > 100:
        raise ValueError("Invalid token address.")

    # Only accept a basic safe address format.
    if not re.fullmatch(r"[A-Za-z0-9]{20,100}", token_address):
        raise ValueError("Invalid token address format.")

    cache_key = network_key + ":" + token_address.lower()

    with analysis_lock:
        cached = analysis_cache.get(cache_key)

        if cached and time.time() - cached["time"] < 300:
            return cached["data"]

    if network_key == "solana":
        security = analyze_solana_security(token_address)
    else:
        security = analyze_evm_security(network_key, token_address)

    with cache_lock:
        matching = [
            p for p in cached_pools
            if p["network"] == network_key
            and p["tokenAddress"].lower() == token_address.lower()
        ]

    if matching:
        market = max(matching, key=lambda p: p["liquidity"])
    else:
        market = None

    opportunity = market["score"] if market else None
    market_risk = market["riskScore"] if market else None

    if security["available"]:
        security_risk = security["riskScore"]
    else:
        security_risk = None

    if security_risk is None:
        assessment = "SECURITY DATA UNAVAILABLE"
    elif security_risk >= 60:
        assessment = "HIGH RISK"
    elif security_risk >= 30:
        assessment = "CAUTION"
    elif market and market["liquidity"] < 1000:
        assessment = "LOW LIQUIDITY"
    else:
        assessment = "NO MAJOR FLAGS DETECTED"

    report = {
        "ok": True,
        "network": network_key,
        "networkName": NETWORKS[network_key]["name"],
        "tokenAddress": token_address,
        "assessment": assessment,
        "security": security,
        "opportunityScore": opportunity,
        "marketRiskScore": market_risk,
        "market": market,
        "generated": utc_now(),
        "limitations": [
            "This is automated screening, not a complete security audit.",
            "A low detected risk does not prove a token is safe.",
            "Security providers may have incomplete or delayed information.",
            "Opportunity scores are not price predictions or buy recommendations."
        ]
    }

    with analysis_lock:
        analysis_cache[cache_key] = {
            "time": time.time(),
            "data": report
        }

    return report


# ============================================================
# WEBSITE
# ============================================================

HTML = r"""
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CoinSentraAI Buyer Beta</title>

<style>
*{box-sizing:border-box}
body{
 margin:0;background:#080a12;color:#eeeefb;
 font-family:Arial,sans-serif
}
header{
 padding:23px 16px;background:#101020;
 border-bottom:1px solid #302852
}
.logo{font-size:27px;font-weight:bold;color:#a78bfa}
.subtitle{font-size:12px;color:#a3a2bd;margin-top:6px}
.status{font-size:11px;color:#75efb0;margin-top:12px}
main{max-width:1150px;margin:auto;padding:16px}
h2{font-size:19px;margin:22px 0 12px}
.stats{
 display:grid;grid-template-columns:repeat(2,1fr);
 gap:10px;margin-bottom:18px
}
.stat,.panel,.token{
 background:#111323;border:1px solid #292944;
 border-radius:12px;padding:14px
}
.stat-label{font-size:11px;color:#a6a7c5}
.stat-value{font-size:24px;color:#b6a0ff;font-weight:bold;margin-top:8px}
.toolbar{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:12px}
input,select,button{
 background:#17172a;color:#eeeefb;border:1px solid #45406c;
 border-radius:8px;padding:12px;font-size:13px
}
input{min-width:0;flex:1}
button{cursor:pointer}
button:disabled{opacity:.5}
.primary{background:#453276;border-color:#7959b9}
.notice{
 background:#151426;border:1px solid #383052;
 border-radius:10px;padding:13px;color:#c5c4dc;
 font-size:12px;line-height:1.6;margin:14px 0
}
#message{font-size:12px;color:#aaa9c7;margin:12px 0;line-height:1.6}
.token{margin-bottom:11px;overflow-wrap:anywhere}
.token-top{display:flex;justify-content:space-between;gap:10px}
.token-name{font-size:17px;font-weight:bold}
.token-symbol{font-size:12px;color:#aaa9c7;margin-top:5px}
.score{font-size:22px;color:#73f4ae;font-weight:bold;text-align:right}
.score-label{font-size:10px;color:#aaa9c7;text-align:right}
.badge{
 display:inline-block;padding:5px 8px;border-radius:6px;
 font-size:10px;font-weight:bold;margin-top:9px
}
.green{background:#123c2d;color:#73f4ae}
.yellow{background:#38301a;color:#ffd56b}
.red{background:#461e2a;color:#ff899f}
.metrics{
 display:grid;grid-template-columns:repeat(2,1fr);
 gap:8px;margin-top:14px
}
.metric{background:#0b0d18;padding:10px;border-radius:7px}
.metric-label{font-size:10px;color:#999ab8}
.metric-value{font-size:14px;font-weight:bold;margin-top:6px}
.address{font-size:11px;color:#a78bfa;margin-top:12px;word-break:break-all}
.links{display:flex;gap:12px;flex-wrap:wrap;margin-top:12px}
.links a{color:#b9a6ff;text-decoration:none;font-size:12px}
.analyze{width:100%;margin-top:13px;background:#33275a}
.empty{text-align:center;padding:30px;color:#aaa9c7}
#report{display:none;margin-top:15px}
.report-title{font-size:20px;font-weight:bold;margin-bottom:10px}
.check{padding:10px;background:#0b0d18;border-radius:7px;margin:7px 0;font-size:12px}
.passed{color:#73f4ae}
.warning{color:#ff899f}
.unknown{color:#ffd56b}
.small{font-size:11px;color:#aaa9c7;line-height:1.7}
footer{text-align:center;padding:25px;color:#777892;font-size:11px;line-height:1.7}
@media(min-width:700px){
 .stats{grid-template-columns:repeat(4,1fr)}
 .metrics{grid-template-columns:repeat(4,1fr)}
}
</style>
</head>

<body>
<header>
 <div class="logo">CoinSentraAI</div>
 <div class="subtitle">MULTI-CHAIN AI CRYPTO INTELLIGENCE</div>
 <div class="status" id="status">● STARTING BUYER BETA</div>
</header>

<main>

 <div class="stats">
  <div class="stat">
   <div class="stat-label">Total Pools Found</div>
   <div class="stat-value" id="total">0</div>
  </div>
  <div class="stat">
   <div class="stat-label">Solana Pools</div>
   <div class="stat-value" id="sol">0</div>
  </div>
  <div class="stat">
   <div class="stat-label">EVM Pools</div>
   <div class="stat-value" id="evm">0</div>
  </div>
  <div class="stat">
   <div class="stat-label">Opportunities 70+</div>
   <div class="stat-value" id="opportunities">0</div>
  </div>
 </div>

 <div class="notice">
  <strong>CoinSentraAI Buyer Beta 6.0</strong><br>
  Discover new tokens on Solana, Ethereum, BNB Chain and Base.
  Research liquidity, volume and security warnings before making
  your own decisions.
  No wallet connection or automatic purchases.
 </div>

 <h2>Multi-chain Scanner</h2>

 <div class="toolbar">
  <select id="network" onchange="renderPools()">
   <option value="all">All Networks</option>
   <option value="solana">Solana</option>
   <option value="ethereum">Ethereum</option>
   <option value="bnb">BNB Chain</option>
   <option value="base">Base</option>
  </select>

  <select id="filter" onchange="renderPools()">
   <option value="all">All Tokens</option>
   <option value="opportunities">Opportunity 70+</option>
   <option value="risk">Market Risk 60+</option>
   <option value="liquid">Liquidity $1,000+</option>
  </select>

  <select id="sort" onchange="renderPools()">
   <option value="score">Opportunity Score</option>
   <option value="liquidity">Liquidity</option>
   <option value="volume">Volume</option>
   <option value="age">Newest First</option>
  </select>

  <button class="primary" onclick="loadPools()">Refresh</button>
 </div>

 <div id="message">Loading market data...</div>
 <section id="tokens"></section>

 <h2>Search and Research a Token</h2>

 <div class="panel">
  <div class="small">
   Enter a token name, symbol or contract address.
   Select its blockchain.
  </div>

  <div class="toolbar" style="margin-top:12px">
   <select id="searchNetwork">
    <option value="solana">Solana</option>
    <option value="ethereum">Ethereum</option>
    <option value="bnb">BNB Chain</option>
    <option value="base">Base</option>
   </select>
   <input id="query" placeholder="Token name, symbol or contract address">
   <button class="primary" onclick="searchTokens()">Search</button>
  </div>

  <div id="searchResults"></div>
 </div>

 <div id="report" class="panel">
  <h2>Buyer Research Report</h2>
  <div id="reportContent"></div>
 </div>

 <div class="notice">
  <strong>Important risk information</strong><br>
  Opportunity score is a market-data heuristic, not a prediction.
  Market risk and contract security are different measurements.
  Security data can be unavailable or incomplete. No automated
  scan can guarantee that a token is safe or profitable.
 </div>

</main>

<footer>
 CoinSentraAI Buyer Beta 6.0<br>
 Market data: GeckoTerminal<br>
 EVM security: GoPlus<br>
 Solana security: RugCheck<br>
 Research only — no investment guarantee.
</footer>

<script>
let pools = [];
let loading = false;

function num(v){
 const n = Number(v);
 return Number.isFinite(n) ? n : 0;
}

function money(v){
 v = num(v);
 if(v >= 1e9) return "$" + (v/1e9).toFixed(2) + "B";
 if(v >= 1e6) return "$" + (v/1e6).toFixed(2) + "M";
 if(v >= 1000) return "$" + (v/1000).toFixed(2) + "K";
 return "$" + v.toFixed(v < 1 ? 6 : 2);
}

function esc(v){
 return String(v ?? "").replace(/[&<>"']/g,c=>({
 "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"
 })[c]);
}

async function loadPools(){
 if(loading) return;
 loading = true;
 document.getElementById("status").textContent =
  "● UPDATING FOUR NETWORKS";

 try{
  const response = await fetch("/api/pools",{cache:"no-store"});
  const data = await response.json();

  if(!response.ok || !data.ok) throw new Error(data.error || "Unavailable");

  pools = data.pools || [];

  document.getElementById("total").textContent = pools.length;
  document.getElementById("sol").textContent =
   pools.filter(p=>p.network==="solana").length;
  document.getElementById("evm").textContent =
   pools.filter(p=>p.network!=="solana").length;
  document.getElementById("opportunities").textContent =
   pools.filter(p=>p.score>=70).length;

  document.getElementById("status").textContent =
   "● MARKET DATA CONNECTED";

  const errors = Object.keys(data.errors || {});

  document.getElementById("message").textContent =
   "Last successful update: " +
   (data.updated ? new Date(data.updated).toLocaleString() : "Not yet available") +
   (errors.length ? ". Networks with errors: " + errors.join(", ") : "") +
   ". Data refresh approximately every 90 seconds.";

  renderPools();

 }catch(e){
  document.getElementById("status").textContent =
   "● DATA SERVICE ISSUE";
  document.getElementById("message").textContent =
   "Market data unavailable: " + e.message;
 }finally{
  loading = false;
 }
}

function tokenCard(p){
 const risk = num(p.riskScore);
 let badge = "WATCH";
 let cls = "yellow";

 if(risk >= 60){
  badge = "HIGH MARKET RISK";
  cls = "red";
 }else if(p.score >= 70){
  badge = "OPPORTUNITY TO RESEARCH";
  cls = "green";
 }

 return `
 <article class="token">
  <div class="token-top">
   <div>
    <div class="token-name">${esc(p.name)}</div>
    <div class="token-symbol">${esc(p.symbol)} · ${esc(p.networkName)}</div>
    <span class="badge ${cls}">${badge}</span>
   </div>
   <div>
    <div class="score">${num(p.score)}/100</div>
    <div class="score-label">OPPORTUNITY</div>
   </div>
  </div>

  <div class="metrics">
   <div class="metric">
    <div class="metric-label">Price</div>
    <div class="metric-value">${money(p.price)}</div>
   </div>
   <div class="metric">
    <div class="metric-label">Liquidity</div>
    <div class="metric-value">${money(p.liquidity)}</div>
   </div>
   <div class="metric">
    <div class="metric-label">24h Volume</div>
    <div class="metric-value">${money(p.volume)}</div>
   </div>
   <div class="metric">
    <div class="metric-label">Market Cap / FDV</div>
    <div class="metric-value">${money(p.marketCap)}</div>
   </div>
   <div class="metric">
    <div class="metric-label">Pool Age</div>
    <div class="metric-value">${esc(p.age)}</div>
   </div>
   <div class="metric">
    <div class="metric-label">Market Risk</div>
    <div class="metric-value">${risk}/100</div>
   </div>
  </div>

  <div class="address">Contract: ${esc(p.tokenAddress)}</div>

  <div class="links">
   <a href="${esc(p.dex)}" target="_blank" rel="noopener">DEX Screener</a>
   <a href="${esc(p.explorer)}" target="_blank" rel="noopener">Blockchain Explorer</a>
  </div>

  <button class="analyze"
   onclick="analyzeToken('${esc(p.network)}','${esc(p.tokenAddress)}')">
   Analyze Before Buying
  </button>
 </article>`;
}

function renderPools(){
 const network = document.getElementById("network").value;
 const filter = document.getElementById("filter").value;
 const sort = document.getElementById("sort").value;

 let list = pools.slice();

 if(network!=="all") list=list.filter(p=>p.network===network);

 if(filter==="opportunities") list=list.filter(p=>p.score>=70);
 if(filter==="risk") list=list.filter(p=>p.riskScore>=60);
 if(filter==="liquid") list=list.filter(p=>p.liquidity>=1000);

 if(sort==="score") list.sort((a,b)=>b.score-a.score);
 if(sort==="liquidity") list.sort((a,b)=>b.liquidity-a.liquidity);
 if(sort==="volume") list.sort((a,b)=>b.volume-a.volume);
 if(sort==="age") list.sort((a,b)=>a.ageSeconds-b.ageSeconds);

 document.getElementById("tokens").innerHTML =
  list.length ? list.map(tokenCard).join("") :
  '<div class="empty">No matching tokens found.</div>';
}

async function searchTokens(){
 const network = document.getElementById("searchNetwork").value;
 const query = document.getElementById("query").value.trim();
 const output = document.getElementById("searchResults");

 if(!query){
  output.textContent = "Enter a token name or contract address.";
  return;
 }

 output.textContent = "Searching market data...";

 try{
  const url = "/api/search?network=" + encodeURIComponent(network) +
   "&q=" + encodeURIComponent(query);

  const response = await fetch(url,{cache:"no-store"});
  const data = await response.json();

  if(!response.ok || !data.ok) throw new Error(data.error || "Search failed");

  output.innerHTML = data.results.length ?
   data.results.map(tokenCard).join("") :
   '<div class="empty">No matching pools found.</div>';

 }catch(e){
  output.textContent = "Search error: " + e.message;
 }
}

async function analyzeToken(network,address){
 const box = document.getElementById("report");
 const content = document.getElementById("reportContent");

 box.style.display = "block";
 content.textContent = "Checking token security and market information...";

 box.scrollIntoView({behavior:"smooth"});

 try{
  const url = "/api/analyze?network=" + encodeURIComponent(network) +
   "&address=" + encodeURIComponent(address);

  const response = await fetch(url,{cache:"no-store"});
  const data = await response.json();

  if(!response.ok || !data.ok) throw new Error(data.error || "Analysis failed");

  const sec = data.security || {};
  const warnings = sec.warnings || [];
  const checks = sec.checks || [];

  let html = `
   <div class="report-title">${esc(data.assessment)}</div>
   <div class="small">${esc(data.networkName)}</div>
   <div class="address">${esc(data.tokenAddress)}</div>

   <div class="metrics">
    <div class="metric">
     <div class="metric-label">Security Risk</div>
     <div class="metric-value">
      ${sec.available ? num(sec.riskScore)+"/100" : "Unavailable"}
     </div>
    </div>
    <div class="metric">
     <div class="metric-label">Security Provider</div>
     <div class="metric-value">${esc(sec.provider || "None")}</div>
    </div>
    <div class="metric">
     <div class="metric-label">Opportunity</div>
     <div class="metric-value">
      ${data.opportunityScore===null ? "No market data" : data.opportunityScore+"/100"}
     </div>
    </div>
    <div class="metric">
     <div class="metric-label">Market Risk</div>
     <div class="metric-value">
      ${data.marketRiskScore===null ? "Unknown" : data.marketRiskScore+"/100"}
     </div>
    </div>
   </div>
  `;

  if(sec.available){
   html += "<h3>Security checks</h3>";

   if(checks.length){
    html += checks.map(c=>{
     const status = c.status || "UNKNOWN";
     const cls = status==="PASSED" ? "passed" :
      status==="WARNING" ? "warning" : "unknown";

     return `<div class="check">
      ${esc(c.name)}:
      <strong class="${cls}">${esc(status)}</strong>
     </div>`;
    }).join("");
   }

   if(warnings.length){
    html += "<h3>Detected warnings</h3>";
    html += warnings.map(w=>
     `<div class="check warning">⚠ ${esc(w)}</div>`
    ).join("");
   }else{
    html += '<div class="check passed">No warnings returned by this provider. This is not proof of safety.</div>';
   }

   if(sec.buyTax!==undefined){
    html += `<div class="check">
     Buy tax: ${num(sec.buyTax)}% · Sell tax: ${num(sec.sellTax)}%
    </div>`;
   }
  }else{
   html += '<div class="check warning">Security data unavailable. Do not treat this token as verified safe.</div>';
  }

  if(data.market){
   html += `
    <h3>Market information</h3>
    <div class="metrics">
     <div class="metric"><div class="metric-label">Liquidity</div>
      <div class="metric-value">${money(data.market.liquidity)}</div></div>
     <div class="metric"><div class="metric-label">24h Volume</div>
      <div class="metric-value">${money(data.market.volume)}</div></div>
     <div class="metric"><div class="metric-label">Price</div>
      <div class="metric-value">${money(data.market.price)}</div></div>
     <div class="metric"><div class="metric-label">Pool Age</div>
      <div class="metric-value">${esc(data.market.age)}</div></div>
    </div>`;
  }else{
   html += '<div class="check">No matching market pool was found in the current scanner cache.</div>';
  }

  html += "<h3>Important limitations</h3>";
  html += (data.limitations || []).map(x=>
   `<div class="check">${esc(x)}</div>`
  ).join("");

  html += `<div class="small">Report generated: ${esc(data.generated)}</div>`;

  content.innerHTML = html;

 }catch(e){
  content.textContent = "Analysis error: " + e.message;
 }
}

loadPools();
setInterval(loadPools,90000);
</script>
</body>
</html>
"""


# ============================================================
# HTTP SERVER
# ============================================================

class Handler(BaseHTTPRequestHandler):

    def send_content(self, status, content, content_type):
        encoded = content.encode("utf-8")

        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()

        self.wfile.write(encoded)

    def send_json(self, status, data):
        self.send_content(
            status,
            json.dumps(data, ensure_ascii=False),
            "application/json; charset=utf-8"
        )

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        params = parse_qs(parsed.query)

        if path == "/":
            self.send_content(
                200,
                HTML,
                "text/html; charset=utf-8"
            )
            return

        if path == "/health":
            self.send_json(200, {
                "ok": True,
                "service": "CoinSentraAI Buyer Beta 6.0",
                "networks": list(NETWORKS.keys()),
                "updated": last_success
            })
            return

        if path == "/api/pools":
            with cache_lock:
                pools_snapshot = list(cached_pools)
                updated_snapshot = last_success
                errors_snapshot = dict(last_errors)

            if updated_snapshot is None:
                self.send_json(503, {
                    "ok": False,
                    "error": "Market data is loading for the first time.",
                    "errors": errors_snapshot
                })
                return

            self.send_json(200, {
                "ok": True,
                "pools": pools_snapshot,
                "count": len(pools_snapshot),
                "updated": updated_snapshot,
                "errors": errors_snapshot
            })
            return

        if path == "/api/search":
            network = params.get("network", [""])[0].lower()
            query = params.get("q", [""])[0]

            try:
                results = search_tokens(query, network)
                self.send_json(200, {
                    "ok": True,
                    "results": results,
                    "count": len(results)
                })
            except Exception as error:
                self.send_json(400, {
                    "ok": False,
                    "error": str(error)[:250]
                })
            return

        if path == "/api/analyze":
            network = params.get("network", [""])[0].lower()
            address = params.get("address", [""])[0]

            try:
                report = perform_analysis(network, address)
                self.send_json(200, report)
            except HTTPError as error:
                self.send_json(502, {
                    "ok": False,
                    "error": "Security provider HTTP error: " + str(error.code)
                })
            except Exception as error:
                self.send_json(400, {
                    "ok": False,
                    "error": str(error)[:250]
                })
            return

        self.send_content(
            404,
            "Not found",
            "text/plain; charset=utf-8"
        )

    def log_message(self, format_string, *args):
        return


# ============================================================
# START SERVER
# ============================================================

def main():
    worker = threading.Thread(
        target=market_data_worker,
        daemon=True
    )
    worker.start()

    server = ThreadingHTTPServer(
        (HOST, PORT),
        Handler
    )

    print("======================================")
    print("CoinSentraAI Buyer Beta 6.0")
    print("======================================")
    print("Server running on port:", PORT)
    print("Networks: Solana, Ethereum, BNB, Base")
    print("Market refresh:", REFRESH_SECONDS, "seconds")
    print("Buyer research: ENABLED")
    print("Wallet connections: DISABLED")
    print("Automatic purchases: DISABLED")
    print("======================================")

    try:
        server.serve_forever()

    except KeyboardInterrupt:
        print("CoinSentraAI stopped.")

    finally:
        server.server_close()


if __name__ == "__main__":
    main()