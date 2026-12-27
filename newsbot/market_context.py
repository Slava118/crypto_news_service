"""Optional, time-aligned context for verified capital-return posts."""

import datetime as dt
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

from .burn_history import burn_comparison
from .capital_returns import WATCH
from .exchange import SLUG, get_json, number
from .http import ServiceError

PROFILES = {
    "SPK": ("Spark", "Spark offers stablecoin savings and lending through Spark Savings and SparkLend."),
    "AAVE": ("Aave", "Aave lets users supply crypto assets for interest and borrow against collateral."),
    "MORPHO": ("Morpho", "Morpho provides lending markets and vaults that allocate deposits across them."),
    "ENA": ("Ethena", "Ethena issues USDe, a synthetic dollar backed by assets and hedging positions."),
    "SKY": ("Sky", "Sky issues the USDS stablecoin and offers a savings rate on deposits."),
    "LINK": ("Chainlink", "Chainlink connects smart contracts to external data and other blockchains."),
    "KMNO": ("Kamino", "Kamino provides lending and automated liquidity strategies on Solana."),
    "HYPE": ("Hyperliquid", "Hyperliquid operates a blockchain with spot and perpetual futures markets."),
    "GMX": ("GMX", "GMX is a decentralized exchange for perpetual futures and token swaps."),
    "DYDX": ("dYdX", "dYdX is a decentralized exchange for perpetual futures on its own blockchain."),
    "LIT": ("Lighter", "Lighter operates an order book for decentralized perpetual futures trading."),
    "ASTER": ("Aster", "Aster offers decentralized spot and perpetual futures trading."),
    "GRVT": ("GRVT", "GRVT is a derivatives exchange that settles trades on-chain."),
    "JUP": ("Jupiter", "Jupiter routes token swaps across Solana exchanges and offers perpetual futures."),
}
PEER_GROUPS = (("AAVE", "MORPHO", "SPK", "KMNO"), ("HYPE", "DYDX", "GMX", "LIT", "ASTER", "GRVT"),
               ("ENA", "SKY"))
TAGS = {"treasury_burn": "burn", "new_buyback": "buyback", "resumed_buyback": "buyback",
        "revenue_allocation": "revenueshare"}


def price_url(ids, target):
    stamp = int(target.timestamp())
    coins = ",".join(f"coingecko:{coin}" for coin in ids.values())
    return f"https://coins.llama.fi/prices/historical/{stamp}/{coins}?searchWidth=10m"


def quotes_at(ids, target):
    stamp = int(target.timestamp())
    prices = {}
    try:
        data = get_json(price_url(ids, target), "DefiLlama price history")
        for symbol, coin in ids.items():
            row = data["coins"].get(f"coingecko:{coin}")
            if not isinstance(row, dict) or str(row.get("symbol")).upper() != symbol:
                continue
            price = number(row.get("price"))
            observed = number(row.get("timestamp"))
            if (price and observed and abs(observed - stamp) <= 120
                    and (number(row.get("confidence")) or 0) >= 0.9):
                prices[symbol] = price
    except (ServiceError, KeyError, TypeError, AttributeError, ValueError):
        logging.warning("DefiLlama price history unavailable for %s", target)
    return prices


def market_note(event, token, kind, now, prior_approval):
    coin = WATCH.get(token, (event.coin_id,))[0]
    if not coin or not SLUG.fullmatch(coin):
        return "", False, ()
    ids = {token: coin}
    group = next((group for group in PEER_GROUPS if token in group), ())
    for peer in group:
        if peer != token and WATCH[peer][0] and len(ids) < 3:
            ids[peer] = WATCH[peer][0]

    # Date-only decisions support a calendar-day comparison, never an intraday reaction.
    if event.executed_at:
        anchor = dt.datetime.fromisoformat(event.executed_at)
        start = anchor - dt.timedelta(minutes=5)
        hours = [1, 24]
    else:
        anchor = start = dt.datetime.fromisoformat(event.date).replace(tzinfo=dt.UTC)
        completed = int((now - start - dt.timedelta(minutes=2)).total_seconds() // 3600)
        hours = [min(24, completed)] if completed > 0 else []
    windows = {h: anchor + dt.timedelta(hours=h) for h in hours
               if anchor + dt.timedelta(hours=h, minutes=2) <= now}
    if not windows:
        return "", False, ()
    with ThreadPoolExecutor(max_workers=3) as pool:
        initial, *ends = pool.map(lambda target: quotes_at(ids, target), [start, *windows.values()])
    if token not in initial:
        return "", False, ()
    moves = {}
    for hour, final in zip(windows, ends):
        if token in final:
            moves[hour] = {symbol: 100 * (final[symbol] / initial[symbol] - 1)
                           for symbol in ids if symbol in initial and symbol in final}
    if not moves:
        return "", False, ()

    latest = moves[max(moves)]
    change = latest[token]
    if event.executed_at:
        returns = " · ".join(f"{hour}h {row[token]:+.2f}%" for hour, row in moves.items())
        text = f"{token} · {returns} (vs. 5 min before execution)."
    else:
        text = f"{token} moved {change:+.2f}% from 00:00 to {max(moves):02d}:00 UTC on the decision day. The approval time is unverified."
    peers = [symbol for symbol in latest if symbol != token]
    if peers:
        comparison = ", ".join(f"{symbol} {latest[symbol]:+.2f}%" for symbol in peers)
        label = f"Peers at +{max(moves)}h" if event.executed_at else "Peers that day"
        text += f"\n{label} · {comparison}."

    quiet = all(abs(row[token]) < 0.5 for row in moves.values())
    if quiet and prior_approval:
        text += (f"\nThe plan was approved on {prior_approval}. Traders may have priced in the decision"
                 " before execution.")
    elif kind == "treasury_burn" and abs(moves[min(moves)][token]) < 0.5:
        period = "first hour" if 1 in moves else "first day"
        text += (f"\nThe muted {period} may reflect the timing of demand."
                 " The treasury had already bought the tokens.")
    elif quiet and not event.executed_at and kind != "revenue_allocation":
        text += "\nApproval sets the terms. Actual demand depends on when purchases begin."
    elif quiet and peers and all(abs(latest[p]) < 0.5 for p in peers):
        text += "\nThe peer tokens were also little changed."
    elif peers and all(change - latest[p] >= 1 for p in peers):
        text += f"\n{token} beat its closest peer in this comparison by {change - max(latest[p] for p in peers):.2f} percentage points."
    elif peers and all(change - latest[p] <= -1 for p in peers):
        text += f"\n{token} trailed {peers[0]} by {latest[peers[0]] - change:.2f} percentage points."
    elif len(moves) == 2 and moves[1][token] * change < 0 and abs(moves[1][token]) >= 0.5:
        text += "\nThe initial move reversed by the next day."
    elif quiet:
        text += "\nThe price data alone cannot establish whether traders expected the decision."
    elif kind == "revenue_allocation":
        text += "\nThe payout effect depends on how much revenue the protocol generates."
    elif kind in {"new_buyback", "resumed_buyback"}:
        text += "\nThe pace of future purchases will determine how much demand the program adds."
    sources = [("Baseline", price_url(ids, start))]
    sources.extend((f"{hour}h", price_url(ids, windows[hour])) for hour in moves)
    return text, quiet, tuple(sources)


def with_context(story, event, now, posts=()):
    _, token, _, kind, stage = event.key.split(":")
    approval_key = event.key.removesuffix(":executed") + ":approved"
    prior = next((post["event_date"] for post in posts
                  if stage == "executed" and post.get("event_key") == approval_key
                  and post.get("event_date") and post["event_date"] < event.date), None)
    note, quiet, prices = market_note(event, token, kind, now, prior)
    sections = []
    comparison, evidence = burn_comparison(event, token, quotes_at, price_url)
    if comparison:
        sections.append(("Burn history", comparison))
    elif prior and not quiet:
        sections.append(("Earlier decision", f"The program received approval on {prior}."))
    if note:
        sections.append(("Market reaction · USD" if stage == "executed" else "Market context · USD", note))
    if token in PROFILES:
        name, description = PROFILES[token]
        sections.append((f"What is {name}?", description))
    return replace(story, context=tuple(sections), extra_tag="" if quiet else TAGS.get(kind, ""),
                   price_sources=prices, context_sources=evidence)
