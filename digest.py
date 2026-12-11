"""Weekly crypto digest on Telegram.

Sends one Telegram message a week with:
- Ethena: USDe supply and its progress toward the ENA buyback milestones,
  sUSDe yield, and how much USDe is staked.
- Chainlink: total value secured (TVS) versus the next biggest oracle, and
  how much LINK the Chainlink Reserve buys compared with how much Chainlink unlocks.
- Aero: volume, revenue to sAERO stakers, and its share of DEX volume against
  the biggest rival on each chain it runs on.
- Whole market: total stablecoin supply and DeFi TVL, as adoption signals.

Meant to run once a week from GitHub Actions. Alerts compare with a week earlier,
so nothing that changed between digests is missed. Uses only the standard library.

  python digest.py              fetch, record this week's snapshot, and send
  python digest.py --dry-run    print the message instead of sending it
  python digest.py --find-chat  show the chat ID of whoever messaged the bot
"""

import csv
import html
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"
HISTORY_FILE = BASE_DIR / "data" / "history.csv"

SGT = timezone(timedelta(hours=8))
USER_AGENT = "Mozilla/5.0 (compatible; crypto-digest/1.0)"

USDE_CHART_URL = "https://stablecoins.llama.fi/stablecoincharts/all?stablecoin=146"
ALL_STABLECOINS_CHART_URL = "https://stablecoins.llama.fi/stablecoincharts/all"
DEFI_TVL_URL = "https://api.llama.fi/v2/historicalChainTvl"
ETHENA_YIELD_URL = "https://ethena.fi/api/yields/protocol-and-staking-yield"
# The Reserve Fund absorbs negative funding so sUSDe yield doesn't go below zero.
ETHENA_RESERVE_FUND_URL = "https://ethena.fi/api/solvency/reserve-fund"  # hourly USD balance
ETHENA_COLLATERAL_URL = "https://ethena.fi/api/positions/current/collateral"
RESERVE_FUND_ALERT_DROP = 0.01  # alert when the fund falls this much in 7 days
# Ethena Pay holds balances as USDe on Avalanche; USDtb is Ethena's T-bill stablecoin.
USDE_AVALANCHE_CHART_URL = "https://stablecoins.llama.fi/stablecoincharts/Avalanche?stablecoin=146"
USDTB_CHART_URL = "https://stablecoins.llama.fi/stablecoincharts/all?stablecoin=221"
# The last one keeps past state, which the LINK Reserve comparison needs.
ETH_RPC_URLS = ["https://ethereum-rpc.publicnode.com", "https://eth.drpc.org", "https://eth-mainnet.public.blastapi.io"]
SUSDE_ADDRESS = "0x9D39A5DE30e57443BfF2A8307A4256c8797A3497"
TOTAL_ASSETS_SELECTOR = "0x01e1d114"  # ERC-4626 totalAssets()

# LINK Reserve (https://chain.link/blog/chainlink-reserve-strategic-link-reserve) versus
# LINK leaving the wallets Chainlink lists as non-circulating supply.
LINK_SUPPLY_URL = "https://supply.chain.link/supply"
LINK_TOKEN = "0x514910771AF9Ca656af840dff83E8264EcF986CA"
LINK_RESERVE = "0x9A709B7B69EA42D5eeb1ceBC48674C69E1569eC6"
LINK_USD_FEED = "0x2c1d072e956AFFC0D435Cb7AC38EF18d24d9127c"  # Chainlink price feed, 8 decimals
MULTICALL3 = "0xcA11bde05977b3631167028862bE2a173976CA11"
AGGREGATE_SELECTOR = "0x252dba42"  # Multicall3 aggregate((address,bytes)[])
BALANCE_OF_SELECTOR = "0x70a08231"
LATEST_ANSWER_SELECTOR = "0x50d25bcd"
COMMUNITY_STAKING_POOL = "0xBc10f2E862ED4502144c7d632a3459F49DFCDB5e"
OPERATOR_STAKING_POOL = "0xA1d76A7cA72128541E9FCAcafBdA3a92EF94fDc5"
COMMUNITY_POOL_CAP = 40.875e6
BLOCKS_PER_DAY = 7200  # one block every 12 seconds
RESERVE_SPANS = (90, 365)
LINK_HISTORY_DAYS = (7, 28, *RESERVE_SPANS)
# Value-accrual test from a May 2026 thread: enterprise adoption only reaches LINK
# if Reserve buying rises about 10x from roughly $1M a week.
BUYBACK_TARGET_PER_WEEK = 10e6
STEP_CHANGE = 3  # alert when the 4-week pace is this multiple of the 90-day pace

# Aero, the Oct 2026 merger of Aerodrome and Velodrome. All of its revenue goes to
# sAERO stakers; the question is whether volume, revenue and DEX market share hold up.
AERO_PARENT = "parent#aero-protocol"  # DefiLlama's group for Aero, Aerodrome and Velodrome
AERO_CHAINS = ["Base", "Ethereum", "Robinhood Chain", "Arbitrum", "Arc", "OP Mainnet", "Ink"]
DEX_CHAIN_URL = "https://api.llama.fi/overview/dexs/{}?excludeTotalDataChart=true&excludeTotalDataChartBreakdown=true"
AERO_REVENUE_URL = "https://api.llama.fi/summary/fees/aero-protocol?dataType=dailyHoldersRevenue&excludeTotalDataChartBreakdown=true"
# The merged token. CoinGecko's old "aerodrome-finance" listing shrinks as holders migrate.
AERO_GECKO_ID = "aero"
AERO_MCAP_URL = f"https://api.coingecko.com/api/v3/simple/price?ids={AERO_GECKO_ID}&vs_currencies=usd&include_market_cap=true"

# ENA buyback milestones approved in Sep 2026
# (https://gov.ethenafoundation.com/t/ena-fee-switch-activation/830):
# (USDe supply, % of protocol revenue used to buy back ENA). The vote doesn't
# define how supply is measured; the Risk Committee recommends a 14-day average.
BUYBACK_MILESTONES = [(7.5e9, 5), (10e9, 10), (15e9, 15), (20e9, 20), (25e9, 25)]
AVG_DAYS = 14
TREND_DAYS = 30

SNAPSHOT_FIELDS = [
    "date",
    "usde_supply",
    "usde_avg14",
    "susde_yield_30d",
    "susde_staked",
    "ethena_reserve_fund",
    "usde_avalanche",
    "usdtb_supply",
    "chainlink_tvs",
    "rival_tvs",
    "chainlink_share",
    "link_reserve",
    "link_circulating",
    "link_staked",
    "aero_volume_30d",
    "aero_share_30d",
    "aero_staker_revenue_30d",
    "stablecoins_total",
    "defi_tvl",
]

# Oracle TVS. DefiLlama's oracle rankings API is paid, so TVS is rebuilt from its
# free protocol data using its published method
# (https://docs.llama.fi/list-your-project/oracles-tvs): a protocol's TVL counts
# toward its primary oracles only, on the chains where each one is used.
PROTOCOLS_URL = "https://api.llama.fi/protocols"  # oracle used by each protocol
PROTOCOLS_LITE_URL = "https://api.llama.fi/lite/protocols2"  # TVL now and 1/7/30 days ago
TVS_FIELDS = {0: "tvl", 1: "tvlPrevDay", 7: "tvlPrevWeek", 30: "tvlPrevMonth"}  # days ago -> field
NOT_ORACLE_PROVIDERS = {"Internal", "TWAP", "Uniswap V3"}  # in-house or DEX prices
CHAIN_ALIASES = {"binance": "bsc", "optimism": "opmainnet", "xdai": "gnosis", "rsk": "rootstock", "klaytn": "kaia"}


def log(message):
    print(message, file=sys.stderr)


# --- Formatting and series math (unit tested) ---------------------------------


def fmt_usd(value):
    if value >= 10e9:
        return f"${value / 1e9:.1f}B"
    if value >= 1e9:
        return f"${value / 1e9:.2f}B"
    return f"${value / 1e6:.1f}M"


def fmt_milestone(value):
    return f"${value / 1e9:g}B"


def fmt_pct(fraction, decimals=1):
    if fraction is None:
        return "n/a"
    sign = "+" if fraction >= 0 else "−"
    return f"{sign}{abs(fraction) * 100:.{decimals}f}%"


def progress_bar(fraction, width=10):
    filled = max(0, min(width, int(fraction * width)))
    return "▓" * filled + "░" * (width - filled)


def value_on_or_before(series, day):
    for d, value in reversed(series):
        if d <= day:
            return value
    return None


def change(series, days):
    """Fractional change of the latest value versus `days` days earlier."""
    latest_day, latest = series[-1]
    old = value_on_or_before(series, latest_day - timedelta(days=days))
    return latest / old - 1 if old else None


def changes_line(series, spans=(7, 30)):
    return " · ".join(f"{days}d {fmt_pct(change(series, days))}" for days in spans)


def trailing_average(series, days, end_offset=0):
    """Average of the `days` daily points ending `end_offset` points before the latest."""
    end = len(series) - end_offset
    window = [value for _, value in series[max(0, end - days) : end]]
    return sum(window) / len(window) if window else None


def buyback_tier(avg):
    """The highest (supply, take %) milestone reached, or None."""
    reached = [m for m in BUYBACK_MILESTONES if avg >= m[0]]
    return reached[-1] if reached else None


def buyback_lines(avg_now, avg_week_ago, avg_month_ago, today):
    tier = buyback_tier(avg_now)
    lines = []
    if avg_week_ago is not None:
        prev_tier = buyback_tier(avg_week_ago)
        if tier != prev_tier:
            if tier and (prev_tier is None or tier[0] > prev_tier[0]):
                lines.append(f"🚨 14-day avg crossed {fmt_milestone(tier[0])} this week: buybacks now {tier[1]}% of revenue")
            else:
                now = f"{tier[1]}% of revenue" if tier else "off"
                lines.append(f"⚠️ 14-day avg fell below {fmt_milestone(prev_tier[0])} this week: buybacks now {now}")
    if tier:
        lines.append(f"🎯 ENA buybacks: {tier[1]}% of revenue (14-day avg ≥ {fmt_milestone(tier[0])})")

    upcoming = next((m for m in BUYBACK_MILESTONES if avg_now < m[0]), None)
    if upcoming is None:
        lines.append("Top buyback milestone reached.")
        return lines
    target, rate = upcoming
    if tier:
        lines.append(f"Next: {rate}% at {fmt_milestone(target)}")
    else:
        lines.append(f"🎯 ENA buybacks start at a {fmt_milestone(target)} 14-day avg ({rate}% of revenue)")
    needed = target - avg_now
    lines.append(f"{progress_bar(avg_now / target)} {avg_now / target:.0%}, needs +{fmt_usd(needed)} ({fmt_pct(needed / avg_now, 0)})")
    lines.append(eta_line(avg_now, avg_month_ago, needed, today))
    return lines


def eta_line(avg_now, avg_month_ago, needed, today):
    """Linear ETA from how much the 14-day average moved over the last TREND_DAYS."""
    if not avg_month_ago:
        return "ETA: not enough history yet"
    per_day = (avg_now - avg_month_ago) / TREND_DAYS
    if per_day <= 0:
        return f"ETA: none, the 14-day avg hasn't grown over the last {TREND_DAYS} days"
    days = needed / per_day
    pace = f"ETA at the last {TREND_DAYS} days' pace"
    if days > 3 * 365:
        return f"{pace}: 3+ years"
    span = f"~{round(days)} days" if days < 60 else f"~{round(days / 30.4)} months"
    return f"{pace}: {span} (≈ {today + timedelta(days=days):%b %Y})"


def chain_key(name):
    """DefiLlama spells chains differently across endpoints ("Binance", "bsc", "BSC")."""
    key = name.lower().replace(" ", "").replace("_", "")
    return CHAIN_ALIASES.get(key, key)


def primary_oracles(protocol):
    """{oracle: chain keys it's used on, or None for all chains} for one DefiLlama protocol."""
    breakdown = protocol.get("oraclesBreakdown")
    if not breakdown:  # older listings only name their oracles
        return dict.fromkeys(protocol.get("oracles") or [])
    oracles = {}
    for entry in breakdown:
        if entry.get("type") != "Primary" or entry.get("endDate"):
            continue
        name, chains = entry["name"], entry.get("chains")
        if not chains or (name in oracles and oracles[name] is None):
            oracles[name] = None
        else:
            oracles[name] = (oracles.get(name) or set()) | {chain_key(c["chain"]) for c in chains}
    return oracles


def oracle_tvs(protocols, lite_protocols):
    """({oracle: {days ago: TVS}}, {oracle: protocols secured}), using today's oracle assignments."""
    tvls = {p["defillamaId"]: p for p in lite_protocols}
    tvs = {}
    counts = Counter()
    for protocol in protocols:
        tvl = tvls.get(protocol["id"])
        if not tvl:
            continue
        for oracle, chains in primary_oracles(protocol).items():
            if oracle in NOT_ORACLE_PROVIDERS:
                continue
            counts[oracle] += 1
            parts = [tvl] if chains is None else [v for k, v in tvl["chainTvls"].items() if chain_key(k) in chains]
            totals = tvs.setdefault(oracle, dict.fromkeys(TVS_FIELDS, 0.0))
            for days, field in TVS_FIELDS.items():
                totals[days] += sum(part.get(field) or 0 for part in parts)
    return tvs, counts


def tvs_lines(tvs, counts, today):
    def ranked(days):
        return sorted(tvs, key=lambda oracle: tvs[oracle][days], reverse=True)

    def rival(days):
        return next(oracle for oracle in ranked(days) if oracle != "Chainlink")

    def lead(days):
        rival_tvs = tvs[rival(days)][days]
        return tvs["Chainlink"][days] / rival_tvs if rival_tvs else None

    def share(days):
        total = sum(t[days] for t in tvs.values())
        return tvs["Chainlink"][days] / total if total else None

    def series(oracle):
        return [(today - timedelta(days=days), tvs[oracle][days]) for days in sorted(TVS_FIELDS, reverse=True)]

    order, closest = ranked(0), rival(0)
    others = [oracle for oracle in order if oracle not in ("Chainlink", closest)][:2]
    lines = []
    if order[0] != "Chainlink":
        lines.append(f"🚨 {order[0]} has passed Chainlink as the #1 oracle by TVS")
    elif ranked(7)[0] != "Chainlink":
        lines.append("✅ Chainlink is back to #1 by TVS")
    if closest != rival(7):
        lines.append(f"⚠️ {closest} passed {rival(7)} as the closest rival this week")
    lead_then, share_then = lead(30), share(30)
    lines += [
        f"Chainlink TVS: {fmt_usd(tvs['Chainlink'][0])} · #{order.index('Chainlink') + 1} · {counts['Chainlink']} protocols",
        f"  {changes_line(series('Chainlink'))}",
        f"Closest rival: {closest} {fmt_usd(tvs[closest][0])} · {counts[closest]} protocols",
        f"  {changes_line(series(closest))}",
        f"Lead: {lead(0):.1f}x" + (f" (30d ago {lead_then:.1f}x)" if lead_then else ""),
        f"Share of all oracle TVS: {share(0):.0%}" + (f" (30d ago {share_then:.0%})" if share_then else ""),
        "Next: " + " · ".join(f"{oracle} {fmt_usd(tvs[oracle][0])}" for oracle in others),
    ]
    return lines


def fmt_link(amount):
    sign = "−" if amount < 0 else ""
    amount = abs(amount)
    return f"{sign}{amount / 1e6:.1f}M" if amount >= 10e6 else f"{sign}{amount / 1e6:.2f}M"


def daily_last(points):
    """[(date, value)] keeping the last reading of each UTC day, from [{"timestamp": ISO, "value"}]."""
    days = {}
    for point in sorted(points, key=lambda p: p["timestamp"]):
        days[date.fromisoformat(point["timestamp"][:10])] = point["value"]
    return sorted(days.items())


def reserve_fund_lines(fund, usde_supply):
    """fund: daily [(date, USD)] for Ethena's Reserve Fund."""
    lines = []
    week = change(fund, 7)
    if week is not None and week <= -RESERVE_FUND_ALERT_DROP:
        lines.append(f"🚨 Reserve Fund {fmt_pct(week)} in 7 days: it's paying for negative funding or a loss")
    lines += [
        f"Reserve Fund: {fmt_usd(fund[-1][1])} · {fund[-1][1] / usde_supply:.2%} of USDe supply",
        f"  {changes_line(fund, spans=(7, 30, 90))}",
    ]
    return lines


def backing_line(collateral):
    """Share of USDe backing in liquid cash versus perp-hedged assets that earn or pay funding."""
    total = sum(c["usdAmount"] or 0 for c in collateral)
    cash = sum(c["usdAmount"] or 0 for c in collateral if c["asset"] == "Liquid Cash")
    return f"Backing: {cash / total:.0%} liquid cash · {1 - cash / total:.0%} perp-hedged ({fmt_usd(total - cash)})"


def fmt_link_small(amount):
    return f"{amount / 1e3:.0f}k" if abs(amount) < 1e6 else fmt_link(amount)


def reserve_lines(link_usd, history, staked):
    """history: {days ago: (Reserve LINK, circulating LINK)} for today and any of LINK_HISTORY_DAYS.

    staked: (community pool LINK, operator pool LINK).
    """
    reserve, circulating = history[0]
    bought = {d: reserve - history[d][0] for d in LINK_HISTORY_DAYS if d in history}
    released = {d: circulating - history[d][1] for d in LINK_HISTORY_DAYS if d in history}
    alerts, lines = [], [f"Reserve: {fmt_link(reserve)} LINK ({fmt_usd(reserve * link_usd)}) · {reserve / circulating:.2%} of circulating"]

    spans = [d for d in RESERVE_SPANS if d in history]
    if spans:
        ratios = [f"{bought[d] / released[d]:.0%} ({d}d)" for d in spans if released[d] > 0]
        lines += [
            "  " + " · ".join(f"{d}d {'+' if bought[d] >= 0 else ''}{fmt_link(bought[d])}" for d in spans),
            "Unlocked by Chainlink:",
            "  " + " · ".join(f"{d}d {fmt_link(released[d])}" for d in spans),
        ]
        if ratios:
            lines.append("Reserve buys vs unlocks: " + " · ".join(ratios))
    else:
        lines.append("Reserve buys vs unlocks: unavailable")

    # Weekly pace, valued at today's price.
    if 7 in bought and 28 in bought:
        week, month_avg = bought[7], bought[28] / 4
        lines += [
            f"Weekly buying: last 7d {fmt_link_small(week)} LINK ({fmt_usd(week * link_usd)})"
            f" · 4-wk avg {fmt_usd(month_avg * link_usd)}/wk",
            f"  {month_avg * link_usd / BUYBACK_TARGET_PER_WEEK:.1f}× the {fmt_usd(BUYBACK_TARGET_PER_WEEK)}/wk success threshold",
        ]
        if month_avg * link_usd >= BUYBACK_TARGET_PER_WEEK:
            alerts.append(f"🎯 Reserve buying averaged {fmt_usd(month_avg * link_usd)}/wk over 4 weeks, past the 10× threshold")
        if 90 in bought and bought[90] > 0 and month_avg >= STEP_CHANGE * bought[90] / (90 / 7):
            alerts.append(f"🚨 Reserve buying jumped: 4-week pace is {month_avg / (bought[90] / (90 / 7)):.1f}× its 90-day pace")
    if 90 in bought:
        # Price cancels out: LINK bought per year over circulating LINK.
        lines.append(f"Buyback yield: {bought[90] * 365 / 90 / circulating:.2%} of market cap a year (90d pace)")

    community, operators = staked
    lines.append(f"Staked: {fmt_link(community + operators)} LINK (community pool {community / COMMUNITY_POOL_CAP:.0%} full)")
    return alerts + lines


def parent_volumes(protocols):
    """{protocol group: (volume last 30d, volume the 30d before)} from one chain's DefiLlama DEX list."""
    volumes = {}
    for protocol in protocols:
        key = protocol.get("parentProtocol") or protocol["name"]
        last, before = volumes.get(key, (0, 0))
        volumes[key] = (last + (protocol.get("total30d") or 0), before + (protocol.get("total60dto30d") or 0))
    return volumes


def merge_volumes(volume_maps):
    merged = {}
    for volumes in volume_maps:
        for key, (last, before) in volumes.items():
            m_last, m_before = merged.get(key, (0, 0))
            merged[key] = (m_last + last, m_before + before)
    return merged


def group_name(key):
    if key == AERO_PARENT:
        return "Aero"
    if not key.startswith("parent#"):
        return key
    return " ".join(word[:1].upper() + word[1:] for word in key.removeprefix("parent#").split("-"))


def fmt_share(fraction):
    return f"{fraction:.0%}" if fraction >= 0.1 else f"{fraction:.1%}"


def share_line(label, volumes):
    """'Base $29.7B: Aero 53% (49%) · Uniswap 27% (25%)', 30d share with the prior 30d in brackets."""
    totals = [sum(v[i] for v in volumes.values()) for i in (0, 1)]

    def shares(key):
        last, before = (volumes.get(key, (0, 0))[i] / totals[i] if totals[i] else 0 for i in (0, 1))
        return f"{fmt_share(last)} ({fmt_share(before)})"

    rivals = [key for key in volumes if key != AERO_PARENT]
    leader = max(rivals, key=lambda key: volumes[key][0]) if rivals else None
    line = f"{label} {fmt_usd(totals[0])}: Aero {shares(AERO_PARENT)}"
    return line + (f" · {group_name(leader)} {shares(leader)}" if leader else "")


def aero_lines(chain_volumes, revenue, mcap):
    """chain_volumes: {chain: parent_volumes()}; revenue: daily staker revenue, oldest first."""
    everywhere = merge_volumes(chain_volumes.values())
    volume, volume_before = everywhere.get(AERO_PARENT, (0, 0))
    earned, earned_before = sum(revenue[-30:]), sum(revenue[-60:-30])
    lines = [
        f"Volume 30d: {fmt_usd(volume)}" + (f" ({fmt_pct(volume / volume_before - 1)} vs prior 30d)" if volume_before else ""),
        f"Revenue to sAERO stakers 30d: {fmt_usd(earned)}"
        + (f" ({fmt_pct(earned / earned_before - 1)} vs prior 30d)" if earned_before else ""),
    ]
    if volume and volume_before:
        lines.append(f"  {earned / volume:.3%} of volume (prior 30d {earned_before / volume_before:.3%})")
    if mcap:
        yearly = earned * 365 / 30
        lines.append(f"  Annualized {fmt_usd(yearly)} = {yearly / mcap:.1%} of AERO market cap ({fmt_usd(mcap)})")
    lines += [
        "DEX volume share, 30d (prior 30d):",
        "  " + share_line(f"All {len(chain_volumes)} chains", everywhere),
    ]
    by_size = sorted(chain_volumes.items(), key=lambda item: -sum(v[0] for v in item[1].values()))
    lines += ["  " + share_line(chain, volumes) for chain, volumes in by_size]
    return lines


# --- Ethereum call encoding (unit tested) ---------------------------------------


def abi_word(value):
    return f"{value:064x}"


def encode_aggregate(calls):
    """Calldata for Multicall3 aggregate((address,bytes)[]) from [(target, calldata hex)]."""
    tuples = []
    for target, data in calls:
        data = data.removeprefix("0x")
        tuples.append(abi_word(int(target, 16)) + abi_word(64) + abi_word(len(data) // 2) + data + "0" * (-len(data) % 64))
    offsets, position = [], 32 * len(tuples)
    for encoded in tuples:
        offsets.append(abi_word(position))
        position += len(encoded) // 2
    return AGGREGATE_SELECTOR + abi_word(32) + abi_word(len(tuples)) + "".join(offsets) + "".join(tuples)


def decode_aggregate(result):
    """Each call's return value as an integer, from aggregate's (uint256 block, bytes[] results)."""
    raw = bytes.fromhex(result.removeprefix("0x"))

    def uint(position):
        return int.from_bytes(raw[position : position + 32], "big")

    array = uint(32)
    items = array + 32
    return [uint(items + uint(items + 32 * i) + 32) for i in range(uint(array))]


# --- Data sources --------------------------------------------------------------


def get_json(url, payload=None, timeout=60):
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def utc_day(timestamp):
    return datetime.fromtimestamp(int(timestamp), timezone.utc).date()


def stablecoin_series(url):
    """Daily [(date, USD value)] from a DefiLlama stablecoin chart, all pegs summed."""
    return [(utc_day(p["date"]), sum(p["totalCirculatingUSD"].values())) for p in get_json(url) if p.get("totalCirculatingUSD")]


def defi_tvl_series():
    return [(utc_day(p["date"]), p["tvl"]) for p in get_json(DEFI_TVL_URL)]


def eth_rpc(method, *params):
    """Ethereum JSON-RPC result, trying each public endpoint in turn."""
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": list(params)}
    last_error = None
    for rpc in ETH_RPC_URLS:
        try:
            body = get_json(rpc, payload, timeout=30)
            if "result" in body:
                return body["result"]
            raise ValueError(body.get("error"))
        except (OSError, ValueError) as e:
            last_error = e
            log(f"RPC {rpc} {method} failed: {e}")
    raise last_error


def susde_total_assets():
    """USDe staked in sUSDe, read from Ethereum."""
    return int(eth_rpc("eth_call", {"to": SUSDE_ADDRESS, "data": TOTAL_ASSETS_SELECTOR}, "latest"), 16) / 1e18


def link_reserve_history():
    """(LINK/USD, {days ago: (Reserve LINK, circulating LINK)}, (community staked, operator staked)).

    Reads each point in time with one call. Past points need an RPC that keeps old
    state; any that fail are left out.
    """
    supply = get_json(LINK_SUPPLY_URL)
    total = int(supply["totalSupply"]) / 1e18
    holders = [LINK_RESERVE, COMMUNITY_STAKING_POOL, OPERATOR_STAKING_POOL, *(b["address"] for b in supply["balances"])]
    calls = [(LINK_USD_FEED, LATEST_ANSWER_SELECTOR)]
    calls += [(LINK_TOKEN, BALANCE_OF_SELECTOR + abi_word(int(holder, 16))) for holder in holders]
    latest = int(eth_rpc("eth_blockNumber"), 16)
    link_usd, staked, history = None, None, {}
    for days in (0, *LINK_HISTORY_DAYS):
        block = hex(latest - days * BLOCKS_PER_DAY)
        try:
            price, reserve, community, operators, *locked = decode_aggregate(
                eth_rpc("eth_call", {"to": MULTICALL3, "data": encode_aggregate(calls)}, block)
            )
        except (OSError, ValueError) as e:
            if days == 0:
                raise
            log(f"LINK supply {days} days ago unavailable: {e}")
            continue
        if days == 0:
            link_usd, staked = price / 1e8, (community / 1e18, operators / 1e18)
        history[days] = (reserve / 1e18, total - sum(locked) / 1e18)
    return link_usd, history, staked


# --- Sections --------------------------------------------------------------------
# Each section returns (message lines, snapshot values). To add a metric, write a
# section function and list it in SECTIONS.


def ethena_section(today):
    usde = stablecoin_series(USDE_CHART_URL)
    supply = usde[-1][1]
    avg_now = trailing_average(usde, AVG_DAYS)
    avg_month_ago = trailing_average(usde, AVG_DAYS, end_offset=TREND_DAYS) if len(usde) >= AVG_DAYS + TREND_DAYS else None
    avg_trend = f" ({TREND_DAYS}d {fmt_pct(avg_now / avg_month_ago - 1)})" if avg_month_ago else ""
    lines = [
        f"USDe supply: {fmt_usd(supply)}",
        f"  {changes_line(usde, spans=(7, 30, 90))}",
        f"  14-day avg: {fmt_usd(avg_now)}{avg_trend}",
        "",
        *buyback_lines(avg_now, trailing_average(usde, AVG_DAYS, end_offset=7), avg_month_ago, today),
        "",
    ]
    values = {"usde_supply": supply, "usde_avg14": avg_now}

    try:
        yields = get_json(ETHENA_YIELD_URL)
        y = yields["avg30dSusdeYield"]
        try:
            as_of = datetime.strptime(y["lastUpdated"], "%d %b %y").strftime("%d %b")
        except ValueError:
            as_of = y["lastUpdated"]
        protocol = yields.get("avg30dProtocolYield", {}).get("value")
        protocol_part = f" · protocol {protocol:.2f}%" if protocol is not None else ""
        lines.append(f"sUSDe yield (30d avg): {y['value']:.2f}%{protocol_part} (as of {as_of})")
        values["susde_yield_30d"] = y["value"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        log(f"sUSDe yield unavailable: {e}")
        lines.append("sUSDe yield: unavailable")

    try:
        staked = susde_total_assets()
        lines.append(f"Staked as sUSDe: {fmt_usd(staked)} ({staked / supply:.0%} of supply)")
        values["susde_staked"] = staked
    except (OSError, ValueError, KeyError) as e:
        log(f"sUSDe staked unavailable: {e}")
        lines.append("Staked as sUSDe: unavailable")

    lines.append("")
    try:
        fund = daily_last(get_json(ETHENA_RESERVE_FUND_URL)["queryIndex"][0]["yields"])
        lines += reserve_fund_lines(fund, supply)
        values["ethena_reserve_fund"] = fund[-1][1]
    except (OSError, ValueError, KeyError, IndexError) as e:
        log(f"Ethena Reserve Fund unavailable: {e}")
        lines.append("Reserve Fund: unavailable")
    try:
        lines.append(backing_line(get_json(ETHENA_COLLATERAL_URL)["collateral"]))
    except (OSError, ValueError, KeyError, ZeroDivisionError) as e:
        log(f"Ethena backing unavailable: {e}")

    lines.append("")
    for label, url, key in [
        ("USDe on Avalanche (Ethena Pay)", USDE_AVALANCHE_CHART_URL, "usde_avalanche"),
        ("USDtb supply", USDTB_CHART_URL, "usdtb_supply"),
    ]:
        try:
            series = stablecoin_series(url)
            lines.append(f"{label}: {fmt_usd(series[-1][1])} · {changes_line(series, spans=(7, 30))}")
            values[key] = series[-1][1]
        except (OSError, ValueError, KeyError, IndexError) as e:
            log(f"{label} unavailable: {e}")
            lines.append(f"{label}: unavailable")
    return lines, values


def chainlink_section(today):
    tvs, counts = oracle_tvs(get_json(PROTOCOLS_URL), get_json(PROTOCOLS_LITE_URL)["protocols"])
    now = {oracle: t[0] for oracle, t in tvs.items()}
    rival = max((oracle for oracle in now if oracle != "Chainlink"), key=now.get)
    values = {
        "chainlink_tvs": now["Chainlink"],
        "rival_tvs": now[rival],
        "chainlink_share": now["Chainlink"] / sum(now.values()),
    }
    return tvs_lines(tvs, counts, today), values


def link_reserve_section(today):
    link_usd, history, staked = link_reserve_history()
    reserve, circulating = history[0]
    values = {"link_reserve": reserve, "link_circulating": circulating, "link_staked": sum(staked)}
    return reserve_lines(link_usd, history, staked), values


def aero_section(today):
    chain_volumes = {
        chain: parent_volumes(get_json(DEX_CHAIN_URL.format(urllib.parse.quote(chain)))["protocols"]) for chain in AERO_CHAINS
    }
    # Drop today's partial day.
    revenue = [value for timestamp, value in get_json(AERO_REVENUE_URL)["totalDataChart"] if utc_day(timestamp) < today]
    try:
        mcap = get_json(AERO_MCAP_URL)[AERO_GECKO_ID]["usd_market_cap"]
    except (OSError, ValueError, KeyError) as e:
        log(f"AERO market cap unavailable: {e}")
        mcap = None
    everywhere = merge_volumes(chain_volumes.values())
    volume = everywhere.get(AERO_PARENT, (0, 0))[0]
    values = {
        "aero_volume_30d": volume,
        "aero_share_30d": volume / sum(v[0] for v in everywhere.values()),
        "aero_staker_revenue_30d": sum(revenue[-30:]),
    }
    return aero_lines(chain_volumes, revenue, mcap), values


def market_section(today):
    stablecoins = stablecoin_series(ALL_STABLECOINS_CHART_URL)
    tvl = defi_tvl_series()
    lines = [
        f"Stablecoin supply: {fmt_usd(stablecoins[-1][1])}",
        f"  {changes_line(stablecoins, spans=(7, 30))}",
        f"DeFi TVL: {fmt_usd(tvl[-1][1])}",
        f"  {changes_line(tvl, spans=(7, 30))}",
    ]
    return lines, {"stablecoins_total": stablecoins[-1][1], "defi_tvl": tvl[-1][1]}


SECTIONS = [
    ("Ethena", ethena_section),
    ("Chainlink", chainlink_section),
    ("LINK Reserve", link_reserve_section),
    ("Aero", aero_section),
    ("Whole market", market_section),
]


def build_digest(now):
    parts = [f"📊 <b>Weekly crypto digest</b> · {now:%a %d %b %Y}"]
    snapshot = {}
    for title, section in SECTIONS:
        try:
            lines, values = section(now.date())
            snapshot.update(values)
        except Exception as e:  # one broken source shouldn't block the rest of the digest
            log(f"{title} section failed: {e!r}")
            lines = [f"unavailable ({html.escape(str(e))[:150]})"]
        parts.append("\n".join([f"<b>{title}</b>", *lines]).rstrip())
    return "\n\n".join(parts), snapshot


# --- Snapshot history ----------------------------------------------------------


def save_snapshot(day, values):
    """Write today's values to data/history.csv, replacing any row for the same day."""
    rows = []
    if HISTORY_FILE.exists():
        with HISTORY_FILE.open(newline="", encoding="utf-8") as f:
            rows = [r for r in csv.DictReader(f) if r["date"] != day.isoformat()]
    row = {"date": day.isoformat()}
    for key, value in values.items():
        row[key] = f"{value:.0f}" if abs(value) >= 1000 else f"{value:.4f}"
    rows.append(row)
    HISTORY_FILE.parent.mkdir(exist_ok=True)
    with HISTORY_FILE.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=SNAPSHOT_FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


# --- Telegram ----------------------------------------------------------------------


def load_env():
    """Read KEY=value lines from .env (local runs; GitHub Actions passes secrets as env vars)."""
    if not ENV_FILE.exists():
        return
    for line in ENV_FILE.read_text(encoding="utf-8-sig").splitlines():
        key, sep, value = line.partition("=")
        if sep and not line.lstrip().startswith("#"):
            os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def telegram(method, **params):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        sys.exit("Missing TELEGRAM_BOT_TOKEN (GitHub secret, or .env for local runs).")
    try:
        body = get_json(f"https://api.telegram.org/bot{token}/{method}", params, timeout=30)
    except urllib.error.HTTPError as e:
        try:
            description = json.load(e).get("description", str(e))
        except ValueError:
            description = str(e)
        sys.exit(f"Telegram {method} failed: {description}")
    return body["result"]


def send(text):
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not chat_id:
        sys.exit("Missing TELEGRAM_CHAT_ID (GitHub secret, or .env for local runs).")
    telegram(
        "sendMessage",
        chat_id=chat_id,
        text=text,
        parse_mode="HTML",
        link_preview_options={"is_disabled": True},
    )


def find_chat():
    chats = {}
    for update in telegram("getUpdates"):
        chat = (update.get("message") or {}).get("chat")
        if chat:
            chats[chat["id"]] = chat.get("username") or chat.get("first_name") or chat.get("title")
    if not chats:
        print("No messages yet. Send /start to your bot in Telegram, then run this again.")
    for chat_id, name in chats.items():
        print(f"{chat_id}  ({name})")


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    load_env()
    if "--find-chat" in sys.argv:
        find_chat()
        return
    now = datetime.now(SGT)
    text, snapshot = build_digest(now)
    if "--dry-run" in sys.argv:
        print(text)
        return
    if snapshot:
        save_snapshot(now.date(), snapshot)
    send(text)
    log("Digest sent.")


if __name__ == "__main__":
    main()
