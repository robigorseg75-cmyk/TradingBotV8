
import os
import json
import time
import re
import threading
from datetime import datetime, timezone
from urllib.request import Request, urlopen
from urllib.parse import quote, urlparse, parse_qs
from urllib.error import HTTPError, URLError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ============================================================
# COINSENTRA AI BUYER PLATFORM 7.0
# SOLANA / ETHEREUM / BNB / BASE
# ============================================================

HOST = "0.0.0.0"
PORT = int(os.environ.get("PORT", "8080"))
API = "https://api.geckoterminal.com/api/v2"
TIMEOUT = 18
REFRESH_SECONDS = 90
MAX_POOLS_PER_NETWORK = 30

NETWORKS = {
    "solana": {
        "name": "Solana",
        "id": "solana",
        "explorer": "https://solscan.io/token/"
    },
    "ethereum": {
        "name": "Ethereum",
        "id": "eth",
        "explorer": "https://etherscan.io/token/"
    },
    "bnb": {
        "name": "BNB Chain",
        "id": "bsc",
        "explorer": "https://bscscan.com/token/"
    },
    "base": {
        "name": "Base",
        "id": "base",
        "explorer": "https://basescan.org/token/"
    }
}

lock = threading.Lock()
pools_cache = []
network_status = {}
last_update = None


# ============================================================
# UTILITIES
# ============================================================

def number(value):
    try:
        n = float(value)
        if n != n or abs(n) == float("inf"):
            return 0.0
        return n
    except (TypeError, ValueError):
        return 0.0


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def get_age(created):
    if not created:
        return 999999999
    try:
        d = datetime.fromisoformat(
            str(created).replace("Z", "+00:00")
        )
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return max(
            0,
            int((datetime.now(timezone.utc) - d).total_seconds())
        )
    except Exception:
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


def api_get(url):
    request = Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "CoinSentraAI/7.0"
        }
    )
    with urlopen(request, timeout=TIMEOUT) as response:
        return json.loads(response.read().decode("utf-8"))


# ============================================================
# MARKET SCORING
# ============================================================

def calculate_scores(liquidity, volume, age):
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

    if age <= 300:
        score += 20
        risk += 25
    elif age <= 1800:
        score += 18
        risk += 15
    elif age <= 7200:
        score += 12
        risk += 8
    elif age <= 86400:
        score += 8
    else:
        score += 4

    if liquidity > 0 and volume > liquidity * 10:
        risk += 15

    return min(100, score), min(100, risk)


# ============================================================
# TOKEN PARSING
# ============================================================

def parse_pool(pool, included, network_key):
    attrs = pool.get("attributes", {})
    relationships = pool.get("relationships", {})

    tokens = {}

    for item in included:
        if item.get("type") == "token":
            tokens[item.get("id", "")] = item.get("attributes", {})

    base = relationships.get("base_token", {}).get("data") or {}
    token = tokens.get(base.get("id", ""), {})

    pool_address = attrs.get("address", "")
    token_address = token.get("address", "")

    pool_name = attrs.get("name", "Unknown")
    name = token.get("name") or pool_name.split(" / ")[0]
    symbol = token.get("symbol") or name[:15]

    liquidity = number(attrs.get("reserve_in_usd"))

    volume_data = attrs.get("volume_usd", {})
    if not isinstance(volume_data, dict):
        volume_data = {}

    volume = number(volume_data.get("h24"))
    price = number(attrs.get("base_token_price_usd"))

    market_cap = number(attrs.get("market_cap_usd"))
    if market_cap <= 0:
        market_cap = number(attrs.get("fdv_usd"))

    age = get_age(attrs.get("pool_created_at"))
    score, risk = calculate_scores(liquidity, volume, age)

    network = NETWORKS[network_key]

    return {
        "network": network_key,
        "networkName": network["name"],
        "name": str(name)[:100],
        "symbol": str(symbol)[:30],
        "address": str(pool_address),
        "tokenAddress": str(token_address),
        "price": price,
        "liquidity": liquidity,
        "volume": volume,
        "marketCap": market_cap,
        "ageSeconds": age,
        "age": age_text(age),
        "score": score,
        "riskScore": risk,
        "explorer": network["explorer"] + quote(
            str(token_address), safe=""
        ),
        "dex": "https://dexscreener.com/" +
               network["id"] + "/" +
               quote(str(pool_address), safe="")
    }


# ============================================================
# NEW POOL SCANNER: FOUR INDEPENDENT NETWORKS
# ============================================================

def fetch_network(network_key):
    network = NETWORKS[network_key]

    url = (
        API + "/networks/" +
        network["id"] +
        "/new_pools?include=base_token,quote_token"
    )

    payload = api_get(url)

    data = payload.get("data", [])
    included = payload.get("included", [])

    results = []

    for pool in data[:MAX_POOLS_PER_NETWORK]:
        try:
            item = parse_pool(pool, included, network_key)

            if item["tokenAddress"] and item["address"]:
                results.append(item)

        except Exception as error:
            print("Pool parsing error:", error)

    return results


def market_worker():
    global pools_cache, network_status, last_update

    while True:
        combined = []

        for network_key in NETWORKS:
            try:
                results = fetch_network(network_key)

                combined.extend(results)

                with lock:
                    network_status[network_key] = {
                        "ok": True,
                        "count": len(results),
                        "updated": utc_now(),
                        "error": None
                    }

                print(
                    network_key,
                    "success:",
                    len(results),
                    "pools"
                )

            except Exception as error:
                message = str(error)[:200]

                with lock:
                    previous = network_status.get(network_key, {})
                    network_status[network_key] = {
                        "ok": False,
                        "count": previous.get("count", 0),
                        "updated": previous.get("updated"),
                        "error": message
                    }

                print(network_key, "FAILED:", message)

        with lock:
            # Preserve the last successful data for a network
            # when another network or its refresh fails.
            successful_networks = {
                k for k, v in network_status.items()
                if v.get("ok")
            }

            # Update individual networks independently.
            # Existing data is retained for failed feeds.
            for key in successful_networks:
                pools_cache = [
                    p for p in pools_cache
                    if p["network"] != key
                ]

            # Results from this refresh are added below.
            # Fetch successful networks again is unnecessary:
            # collect results using the current refresh list.

        # Build a new snapshot from successful feeds and retain
        # cached results for failed feeds.
        with lock:
            failed = {
                k for k in NETWORKS
                if not network_status.get(k, {}).get("ok")
            }

            old_failed = [
                p for p in pools_cache
                if p["network"] in failed
            ]

            # combined includes every successful result.
            # Retain previously cached data for failed networks.
            existing = [
                p for p in pools_cache
                if p["network"] in failed
            ]

            fresh_keys = {
                p["network"] for p in combined
            }

            snapshot = combined + [
                p for p in existing
                if p["network"] not in fresh_keys
            ]

            # Deduplicate pools.
            unique = {}
            for p in snapshot:
                unique[p["network"] + ":" + p["address"]] = p

            pools_cache = list(unique.values())

            if combined:
                last_update = utc_now()

        time.sleep(REFRESH_SECONDS)


# ============================================================
# SEARCH: NAME, SYMBOL OR CONTRACT
# ALL FOUR NETWORKS
# ============================================================

def search_tokens(query, selected_network):
    query = query.strip()[:100]

    if len(query) < 2:
        raise ValueError("Enter at least two characters.")

    if selected_network != "all" and selected_network not in NETWORKS:
        raise ValueError("Invalid network.")

    # GeckoTerminal global search.
    url = (
        API + "/search/pools?query=" +
        quote(query, safe="") +
        "&include=base_token,quote_token"
    )

    payload = api_get(url)

    data = payload.get("data", [])
    included = payload.get("included", [])

    results = []

    for pool in data:
        pool_id = str(pool.get("id", "")).lower()

        matched_network = None

        for key, network in NETWORKS.items():
            prefix = network["id"].lower() + "_"

            if pool_id.startswith(prefix):
                matched_network = key
                break

        if matched_network is None:
            continue

        if selected_network != "all":
            if matched_network != selected_network:
                continue

        try:
            item = parse_pool(
                pool,
                included,
                matched_network
            )

            if item["tokenAddress"]:
                results.append(item)

        except Exception as error:
            print("Search parse error:", error)

    results.sort(
        key=lambda x: (x["liquidity"], x["volume"]),
        reverse=True
    )

    # Remove duplicate pool results.
    unique = {}
    for item in results:
        key = item["network"] + ":" + item["address"]
        unique[key] = item

    return list(unique.values())[:40]


# ============================================================
# TOKEN CONTRACT LOOKUP
# ============================================================

def validate_address(address):
    return bool(
        re.fullmatch(r"[A-Za-z0-9]{20,100}", address.strip())
    )


def token_pool_lookup(network_key, address):
    network = NETWORKS[network_key]

    url = (
        API + "/networks/" +
        network["id"] +
        "/tokens/" +
        quote(address, safe="") +
        "/pools?include=base_token,quote_token"
    )

    payload = api_get(url)

    data = payload.get("data", [])
    included = payload.get("included", [])

    results = []

    for pool in data[:15]:
        try:
            results.append(
                parse_pool(pool, included, network_key)
            )
        except Exception:
            continue

    return results


# ============================================================
# SECURITY RESEARCH
# ============================================================

def security_report(network, address):
    if network == "solana":
        url = (
            "https://api.rugcheck.xyz/v1/tokens/" +
            quote(address, safe="") +
            "/report"
        )

        payload = api_get(url)

        token = payload.get("token", {})
        warnings = []
        checks = []
        risk = 0

        for key, label in [
            ("mintAuthority", "Mint authority"),
            ("freezeAuthority", "Freeze authority")
        ]:
            active = bool(token.get(key))

            checks.append({
                "name": label,
                "status": "WARNING" if active else "PASSED"
            })

            if active:
                risk += 25
                warnings.append(label + " is enabled.")

        for item in payload.get("risks", []):
            if not isinstance(item, dict):
                continue

            level = str(item.get("level", "")).lower()
            description = str(
                item.get("description") or item.get("name") or "Risk detected"
            )[:200]

            warnings.append(description)

            if level in ("danger", "critical", "high"):
                risk += 20
            elif level in ("warn", "warning", "medium"):
                risk += 10
            else:
                risk += 5

        return {
            "provider": "RugCheck",
            "riskScore": min(100, risk),
            "warnings": warnings[:30],
            "checks": checks
        }

    chain_ids = {
        "ethereum": "1",
        "bnb": "56",
        "base": "8453"
    }

    url = (
        "https://api.gopluslabs.io/api/v1/token_security/" +
        chain_ids[network] +
        "?contract_addresses=" +
        quote(address, safe="")
    )

    payload = api_get(url)

    result = payload.get("result", {})

    if not isinstance(result, dict):
        raise ValueError("Security result unavailable.")

    token = result.get(address.lower()) or result.get(address)

    if not isinstance(token, dict):
        raise ValueError("Security report not found.")

    flags = [
        ("is_honeypot", "Honeypot detected", 60),
        ("cannot_buy", "Buying restricted", 50),
        ("cannot_sell_all", "Selling restrictions", 40),
        ("is_mintable", "Minting enabled", 20),
        ("hidden_owner", "Hidden owner", 30),
        ("can_take_back_ownership", "Ownership can be reclaimed", 30),
        ("owner_change_balance", "Owner can change balances", 45),
        ("transfer_pausable", "Transfers can be paused", 20),
        ("is_blacklisted", "Blacklist function", 20),
        ("is_open_source", "Contract source not verified", 15),
        ("is_proxy", "Proxy contract", 5)
    ]

    warnings = []
    checks = []
    risk = 0

    for key, description, points in flags:
        value = str(token.get(key, "")).lower()

        if value in ("1", "true", "yes"):
            warnings.append(description)
            risk += points
            status = "WARNING"
        elif value in ("0", "false", "no"):
            status = "PASSED"
        else:
            status = "UNKNOWN"

        checks.append({
            "name": description,
            "status": status
        })

    buy_tax = number(token.get("buy_tax"))
    sell_tax = number(token.get("sell_tax"))

    if buy_tax > 10:
        risk += 20
        warnings.append("High buy tax: " + str(buy_tax) + "%")

    if sell_tax > 10:
        risk += 25
        warnings.append("High sell tax: " + str(sell_tax) + "%")

    return {
        "provider": "GoPlus",
        "riskScore": min(100, risk),
        "warnings": warnings,
        "checks": checks,
        "buyTax": buy_tax,
        "sellTax": sell_tax
    }


# ============================================================
# FULL TOKEN RESEARCH
# ============================================================

def analyze_token(network, address):
    if network not in NETWORKS:
        raise ValueError("Invalid network.")

    if not validate_address(address):
        raise ValueError("Invalid contract address.")

    security = security_report(network, address)

    try:
        markets = token_pool_lookup(network, address)
    except Exception as error:
        print("Market lookup error:", error)
        markets = []

    market = markets[0] if markets else None

    if security["riskScore"] >= 60:
        assessment = "HIGH RISK"
    elif security["riskScore"] >= 30:
        assessment = "CAUTION"
    elif market and market["liquidity"] < 1000:
        assessment = "LOW LIQUIDITY"
    else:
        assessment = "NO MAJOR FLAGS DETECTED"

    return {
        "ok": True,
        "network": network,
        "networkName": NETWORKS[network]["name"],
        "address": address,
        "assessment": assessment,
        "security": security,
        "market": market,
        "generated": utc_now(),
        "limitations": [
            "Automated checks are not a full security audit.",
            "No detected warning does not prove a token is safe.",
            "Opportunity scores are not price predictions.",
            "Market and security data may be incomplete."
        ]
    }


# ============================================================
# WEBSITE
# ============================================================

HTML = r"""
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>CoinSentraAI Buyer Platform</title>

<style>
*{box-sizing:border-box}
body{margin:0;background:#080a12;color:#eeeefb;font-family:Arial,sans-serif}
header{padding:22px 16px;background:#101020;border-bottom:1px solid #302852}
.logo{font-size:28px;font-weight:bold;color:#a78bfa}
.subtitle{font-size:12px;color:#aaa9c7;margin-top:7px}
.status{color:#73f4ae;font-size:12px;margin-top:12px}
main{max-width:1150px;margin:auto;padding:16px}
h2{font-size:20px;margin:25px 0 12px}
.stats{display:grid;grid-template-columns:repeat(2,1fr);gap:10px}
.stat,.panel,.token{background:#111323;border:1px solid #292944;border-radius:12px;padding:14px}
.stat-label{font-size:11px;color:#aaa9c7}
.stat-value{font-size:25px;color:#b6a0ff;font-weight:bold;margin-top:9px}
.toolbar{display:flex;flex-wrap:wrap;gap:8px;margin:12px 0}
input,select,button{background:#17172a;color:#eeeefb;border:1px solid #45406c;border-radius:8px;padding:12px;font-size:13px;max-width:100%}
input{flex:1;min-width:120px}
button{cursor:pointer}
button:disabled{opacity:.5}
.primary{background:#453276}
.notice{background:#151426;border:1px solid #383052;padding:13px;border-radius:10px;color:#c5c4dc;font-size:12px;line-height:1.6;margin:15px 0}
#message{font-size:12px;color:#aaa9c7;line-height:1.7;margin:12px 0}
.token{margin-bottom:11px;overflow-wrap:anywhere}
.token-top{display:flex;justify-content:space-between;gap:10px}
.token-name{font-size:17px;font-weight:bold}
.token-symbol{font-size:12px;color:#aaa9c7;margin-top:5px}
.score{font-size:22px;color:#73f4ae;font-weight:bold;text-align:right}
.score-label{font-size:10px;color:#aaa9c7;text-align:right}
.badge{display:inline-block;padding:5px 8px;border-radius:6px;font-size:10px;font-weight:bold;margin-top:9px}
.green{background:#123c2d;color:#73f4ae}
.yellow{background:#38301a;color:#ffd56b}
.red{background:#461e2a;color:#ff899f}
.metrics{display:grid;grid-template-columns:repeat(2,1fr);gap:8px;margin-top:14px}
.metric{background:#0b0d18;padding:10px;border-radius:7px}
.metric-label{font-size:10px;color:#999ab8}
.metric-value{font-size:14px;font-weight:bold;margin-top:6px}
.address{font-size:11px;color:#a78bfa;margin-top:12px;word-break:break-all}
.links{display:flex;gap:12px;flex-wrap:wrap;margin-top:12px}
.links a{color:#b9a6ff;text-decoration:none;font-size:12px}
.analyze{width:100%;margin-top:13px;background:#33275a}
.empty{text-align:center;padding:30px;color:#aaa9c7}
#report{display:none;margin-top:16px}
.check{padding:10px;background:#0b0d18;border-radius:7px;margin:7px 0;font-size:12px;overflow-wrap:anywhere}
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
<div class="logo">COINSENTRA AI</div>
<div class="subtitle">MULTI-CHAIN BUYER INTELLIGENCE · BETA 7.0</div>
<div class="status" id="status">● STARTING</div>
</header>

<main>

<div class="notice">
<b>Research before you buy.</b><br>
Discover tokens, compare market activity and investigate
security warnings across four blockchain networks.
No automatic trading or wallet access.
</div>

<div class="stats">
<div class="stat"><div class="stat-label">TOTAL POOLS</div><div class="stat-value" id="total">0</div></div>
<div class="stat"><div class="stat-label">SOLANA</div><div class="stat-value" id="sol">0</div></div>
<div class="stat"><div class="stat-label">ETHEREUM + BNB</div><div class="stat-value" id="evm">0</div></div>
<div class="stat"><div class="stat-label">BASE</div><div class="stat-value" id="base">0</div></div>
</div>

<h2>Four-Chain New Token Scanner</h2>

<div class="toolbar">
<select id="network" onchange="renderPools()">
<option value="all">All Four Networks</option>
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
<option value="volume">24h Volume</option>
<option value="age">Newest First</option>
</select>

<button class="primary" onclick="loadPools()">Refresh Scanner</button>
</div>

<div id="message">Connecting to four market feeds...</div>
<div id="networkStatus"></div>
<section id="tokens"></section>

<h2>Search Tokens Across All Four Networks</h2>

<div class="panel">
<div class="small">
Search by token name, symbol or contract address.
Choose one network or search all four networks together.
</div>

<div class="toolbar">
<select id="searchNetwork">
<option value="all">All Four Networks</option>
<option value="solana">Solana</option>
<option value="ethereum">Ethereum</option>
<option value="bnb">BNB Chain</option>
<option value="base">Base</option>
</select>
<input id="query" placeholder="Token name, symbol or contract">
<button class="primary" onclick="searchTokens()">Search</button>
</div>

<div id="searchResults"></div>
</div>

<div id="report" class="panel">
<h2>Token Security Research</h2>
<div id="reportContent"></div>
</div>

<div class="notice">
<b>Important:</b> Market opportunity and security risk are
different measurements. A high opportunity score is not a buy
recommendation. Security screening is not a complete audit.
</div>

</main>

<footer>
CoinSentraAI Buyer Platform 7.0<br>
Market data: GeckoTerminal<br>
Security data: GoPlus and RugCheck<br>
Research only. No profit guarantees.
</footer>

<script>
let pools=[];
let loading=false;

function n(v){
let x=Number(v);
return Number.isFinite(x)?x:0;
}

function money(v){
v=n(v);
if(v>=1e9)return "$"+(v/1e9).toFixed(2)+"B";
if(v>=1e6)return "$"+(v/1e6).toFixed(2)+"M";
if(v>=1000)return "$"+(v/1000).toFixed(2)+"K";
return "$"+v.toFixed(v<1?6:2);
}

function esc(v){
return String(v??"").replace(/[&<>"']/g,c=>({
"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"
})[c]);
}

async function loadPools(){
if(loading)return;
loading=true;

document.getElementById("status").textContent="● UPDATING FOUR NETWORKS";

try{
let r=await fetch("/api/pools",{cache:"no-store"});
let d=await r.json();

if(!r.ok||!d.ok)throw Error(d.error||"Market data unavailable");

pools=d.pools||[];

document.getElementById("total").textContent=pools.length;
document.getElementById("sol").textContent=pools.filter(p=>p.network==="solana").length;
document.getElementById("evm").textContent=pools.filter(p=>p.network==="ethereum"||p.network==="bnb").length;
document.getElementById("base").textContent=pools.filter(p=>p.network==="base").length;

document.getElementById("status").textContent="● MARKET DATA SERVICE ONLINE";

document.getElementById("message").textContent=
"Last update: "+(d.updated?new Date(d.updated).toLocaleString():"Waiting")+
". Data refresh every 90 seconds.";

let status=d.networks||{};

document.getElementById("networkStatus").innerHTML=
Object.keys(status).map(k=>{
let s=status[k];
return `<div class="check">
<strong>${esc(k.toUpperCase())}</strong>:
<span class="${s.ok?"passed":"warning"}">${s.ok?"CONNECTED":"ERROR"}</span>
 · ${n(s.count)} pools
 ${s.error?" · "+esc(s.error):""}
</div>`;
}).join("");

renderPools();

}catch(e){
document.getElementById("status").textContent="● DATA ERROR";
document.getElementById("message").textContent=e.message;
}finally{
loading=false;
}
}

function card(p){
let badge="WATCH",cls="yellow";

if(p.riskScore>=60){
badge="HIGH MARKET RISK";
cls="red";
}else if(p.score>=70){
badge="OPPORTUNITY TO RESEARCH";
cls="green";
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
<div class="score">${n(p.score)}/100</div>
<div class="score-label">OPPORTUNITY</div>
</div>
</div>

<div class="metrics">
<div class="metric"><div class="metric-label">Price</div><div class="metric-value">${money(p.price)}</div></div>
<div class="metric"><div class="metric-label">Liquidity</div><div class="metric-value">${money(p.liquidity)}</div></div>
<div class="metric"><div class="metric-label">24h Volume</div><div class="metric-value">${money(p.volume)}</div></div>
<div class="metric"><div class="metric-label">Market Cap / FDV</div><div class="metric-value">${money(p.marketCap)}</div></div>
<div class="metric"><div class="metric-label">Pool Age</div><div class="metric-value">${esc(p.age)}</div></div>
<div class="metric"><div class="metric-label">Market Risk</div><div class="metric-value">${n(p.riskScore)}/100</div></div>
</div>

<div class="address">Contract: ${esc(p.tokenAddress)}</div>

<div class="links">
<a href="${esc(p.dex)}" target="_blank" rel="noopener">DEX Screener</a>
<a href="${esc(p.explorer)}" target="_blank" rel="noopener">Blockchain Explorer</a>
</div>

<button class="analyze" onclick="analyzeToken('${esc(p.network)}','${esc(p.tokenAddress)}')">
Research Token Security
</button>
</article>`;
}

function renderPools(){
let network=document.getElementById("network").value;
let filter=document.getElementById("filter").value;
let sort=document.getElementById("sort").value;

let list=pools.slice();

if(network!=="all")list=list.filter(p=>p.network===network);
if(filter==="opportunities")list=list.filter(p=>p.score>=70);
if(filter==="risk")list=list.filter(p=>p.riskScore>=60);
if(filter==="liquid")list=list.filter(p=>p.liquidity>=1000);

if(sort==="score")list.sort((a,b)=>b.score-a.score);
if(sort==="liquidity")list.sort((a,b)=>b.liquidity-a.liquidity);
if(sort==="volume")list.sort((a,b)=>b.volume-a.volume);
if(sort==="age")list.sort((a,b)=>a.ageSeconds-b.ageSeconds);

document.getElementById("tokens").innerHTML=
list.length?list.map(card).join(""):'<div class="empty">No matching tokens found.</div>';
}

async function searchTokens(){
let query=document.getElementById("query").value.trim();
let network=document.getElementById("searchNetwork").value;
let output=document.getElementById("searchResults");

if(query.length<2){
output.textContent="Enter at least two characters.";
return;
}

output.textContent="Searching selected network or all four networks...";

try{
let url="/api/search?network="+encodeURIComponent(network)+
"&q="+encodeURIComponent(query);

let r=await fetch(url);
let d=await r.json();

if(!r.ok||!d.ok)throw Error(d.error||"Search failed");

output.innerHTML=d.results.length?
`<div class="small">Found ${d.results.length} matching pools.</div>`+
d.results.map(card).join("") :
'<div class="empty">No matching pools found. Try another name, symbol or contract.</div>';

}catch(e){
output.textContent="Search failed: "+e.message;
}
}

async function analyzeToken(network,address){
let box=document.getElementById("report");
let content=document.getElementById("reportContent");

box.style.display="block";
content.textContent="Checking security providers...";
box.scrollIntoView({behavior:"smooth"});

try{
let url="/api/analyze?network="+encodeURIComponent(network)+
"&address="+encodeURIComponent(address);

let r=await fetch(url);
let d=await r.json();

if(!r.ok||!d.ok)throw Error(d.error||"Analysis failed");

let s=d.security||{};

let html=`
<h3>${esc(d.assessment)}</h3>
<div class="small">${esc(d.networkName)} · ${esc(d.address)}</div>

<div class="metrics">
<div class="metric"><div class="metric-label">Security Risk</div><div class="metric-value">${n(s.riskScore)}/100</div></div>
<div class="metric"><div class="metric-label">Provider</div><div class="metric-value">${esc(s.provider)}</div></div>
</div>

<h3>Security checks</h3>`;

html+=(s.checks||[]).map(c=>{
let cls=c.status==="PASSED"?"passed":c.status==="WARNING"?"warning":"unknown";
return `<div class="check">${esc(c.name)}: <strong class="${cls}">${esc(c.status)}</strong></div>`;
}).join("");

html+="<h3>Warnings</h3>";

html+=s.warnings&&s.warnings.length?
s.warnings.map(w=>`<div class="check warning">⚠ ${esc(w)}</div>`).join("") :
'<div class="check">No warnings returned. This does not prove safety.</div>';

if(s.buyTax!==undefined){
html+=`<div class="check">Buy tax: ${n(s.buyTax)}% · Sell tax: ${n(s.sellTax)}%</div>`;
}

if(d.market){
let p=d.market;
html+=`
<h3>Market data</h3>
<div class="metrics">
<div class="metric"><div class="metric-label">Liquidity</div><div class="metric-value">${money(p.liquidity)}</div></div>
<div class="metric"><div class="metric-label">Volume</div><div class="metric-value">${money(p.volume)}</div></div>
<div class="metric"><div class="metric-label">Price</div><div class="metric-value">${money(p.price)}</div></div>
<div class="metric"><div class="metric-label">Pool Age</div><div class="metric-value">${esc(p.age)}</div></div>
</div>`;
}else{
html+='<div class="check">Market data unavailable for this token.</div>';
}

html+="<h3>Limitations</h3>";
html+=(d.limitations||[]).map(x=>`<div class="check">${esc(x)}</div>`).join("");

html+=`<div class="small">Report generated: ${esc(d.generated)}</div>`;

content.innerHTML=html;

}catch(e){
content.textContent="Analysis failed: "+e.message;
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
        data = content.encode("utf-8")

        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()

        self.wfile.write(data)

    def send_json(self, status, data):
        self.send_content(
            status,
            json.dumps(data, ensure_ascii=False),
            "application/json; charset=utf-8"
        )

    def do_GET(self):
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)

        if parsed.path == "/":
            self.send_content(
                200,
                HTML,
                "text/html; charset=utf-8"
            )
            return

        if parsed.path == "/health":
            self.send_json(200, {
                "ok": True,
                "service": "CoinSentraAI Buyer Platform 7.0",
                "networks": list(NETWORKS.keys()),
                "updated": last_update
            })
            return

        if parsed.path == "/api/pools":
            with lock:
                snapshot = list(pools_cache)
                updated = last_update
                statuses = dict(network_status)

            self.send_json(200, {
                "ok": True,
                "pools": snapshot,
                "count": len(snapshot),
                "updated": updated,
                "networks": statuses
            })
            return

        if parsed.path == "/api/search":
            try:
                network = params.get("network", ["all"])[0].lower()
                query = params.get("q", [""])[0]

                results = search_tokens(query, network)

                self.send_json(200, {
                    "ok": True,
                    "query": query,
                    "network": network,
                    "count": len(results),
                    "results": results
                })

            except HTTPError as error:
                self.send_json(502, {
                    "ok": False,
                    "error": "Search provider HTTP " + str(error.code)
                })

            except Exception as error:
                self.send_json(400, {
                    "ok": False,
                    "error": str(error)[:250]
                })

            return

        if parsed.path == "/api/analyze":
            try:
                network = params.get("network", [""])[0].lower()
                address = params.get("address", [""])[0]

                result = analyze_token(network, address)
                self.send_json(200, result)

            except HTTPError as error:
                self.send_json(502, {
                    "ok": False,
                    "error": "Security provider HTTP " + str(error.code)
                })

            except Exception as error:
                self.send_json(400, {
                    "ok": False,
                    "error": str(error)[:250]
                })

            return

        self.send_content(404, "Not found", "text/plain")

    def log_message(self, format_string, *args):
        return


# ============================================================
# APPLICATION START
# ============================================================

def main():
    worker = threading.Thread(
        target=market_worker,
        daemon=True
    )
    worker.start()

    server = ThreadingHTTPServer(
        (HOST, PORT),
        Handler
    )

    print("======================================")
    print("COINSENTRA AI BUYER PLATFORM 7.0")
    print("======================================")
    print("Server:", PORT)
    print("Solana: ENABLED")
    print("Ethereum: ENABLED")
    print("BNB Chain: ENABLED")
    print("Base: ENABLED")
    print("All-network token search: ENABLED")
    print("Security research: ENABLED")
    print("Automatic buying: DISABLED")
    print("======================================")

    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
