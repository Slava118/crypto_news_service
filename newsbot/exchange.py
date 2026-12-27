"""Verify daily structural changes in on-chain exchange markets."""

import datetime as dt
import json
import logging
import math
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from .feeds import CAPITAL_RETURN_SIGNAL, canonical_url
from .http import ServiceError, fetch

MARKETS = {"spot": "https://defillama.com/dexs", "perps": "https://defillama.com/perps"}
LLAMA_API = "https://api.llama.fi"
GECKO_API = "https://api.coingecko.com/api/v3/coins/markets"
WATCH = {
    "hyperliquid": ("HYPE", "hyperliquid"), "lighter": ("LIT", "lighter"),
    "aster": ("ASTER", "aster-2"), "edgex": ("EDGE", "edgex"),
    "grvt": ("GRVT", None), "gmx": ("GMX", "gmx"),
    "jupiter": ("JUP", "jupiter-exchange-solana"), "dydx": ("DYDX", "dydx-chain"),
}
WINDOWS = {"day": ("totalLastFullDay", 0, 1), "week": ("total7d", 0, 7),
           "prior_week": ("total14dto7d", 7, 14), "month": ("total30d", 0, 30),
           "prior_month": ("total60dto30d", 30, 60)}
EVIDENCE_TYPES = {"unlock", "emissions", "buybacks", "burn", "fee_distribution", "governance",
                  "product", "regulatory", "incentives", "volume"}
SLUG = re.compile(r"[a-z0-9][a-z0-9_.+()-]{0,80}\Z")


@dataclass(frozen=True)
class Thresholds:
    points: float = 5
    relative: float = 50
    minimum_share: float = 2
    weekly_points: float = 0.25
    rank_change: int = 2
    rank_ceiling: int = 5
    rank_points: float = 1
    unlock_deviation: float = 10
    unlock_supply_share: float = 0.25

    @classmethod
    def from_json(cls, raw):
        try:
            config = cls(**json.loads(raw))
            for name, value in vars(config).items():
                if number(value) is None or value <= 0 or (name.endswith("share") and value > 100):
                    raise ValueError
                if name in {"rank_change", "rank_ceiling"} and type(value) is not int:
                    raise ValueError
            return config
        except (TypeError, ValueError):
            raise ServiceError("Invalid EXCHANGE_THRESHOLDS configuration") from None


@dataclass(frozen=True)
class Event:
    key: str
    date: str
    title: str
    summary: str
    sources: list[list[str]]
    sentiment: int
    topics: list[str]
    cooldown: int = 0
    executed_at: str = ""
    coin_id: str = ""
    burn: dict | None = None


def number(value):
    if type(value) in (int, float) and 0 <= value <= 1e22 and math.isfinite(value):
        return value
    return None


def money(value):
    for divisor, suffix in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
        if value >= divisor:
            return f"${value / divisor:.2f}{suffix}"
    return f"${value:,.2f}"


def source_pair(value):
    if not isinstance(value, list) or not 1 <= len(value) <= 2:
        raise ValueError
    result = []
    for pair in value:
        label, url = pair
        canonical = canonical_url(url)
        if not isinstance(label, str) or not 1 <= len(label) <= 60 or not canonical:
            raise ValueError
        result.append([label, canonical])
    return result


def distinct_sources(sources):
    hosts = [urlsplit(url).hostname for _, url in sources]
    if len(hosts) != 2:
        return False
    first, second = hosts
    return first != second and not first.endswith("." + second) and not second.endswith("." + first)


def evidence(path, date, kinds=EVIDENCE_TYPES):
    """Load operator-verified records, retaining source links with each observation."""
    if not path:
        return []
    try:
        records = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(records, list):
            raise ValueError
        verified = []
        seen = set()
        for row in records:
            day = dt.date.fromisoformat(row["date"])
            if not 0 <= (date - day).days <= 7:
                continue
            if (row["kind"] not in kinds or not SLUG.fullmatch(row["venue"])
                    or not SLUG.fullmatch(row["id"])):
                raise ValueError
            sources = source_pair(row["sources"])
            identity = (row["venue"], row["kind"], row["id"])
            if identity in seen or not distinct_sources(sources):
                raise ValueError
            seen.add(identity)
            verified.append(dict(row, sources=sources))
        return verified
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise ServiceError("Exchange evidence must contain dated records with distinct source links") from None


def parse_market(raw, market, today):
    """Read published venue rankings and cross-check volumes against the sector chart."""
    try:
        script = re.search(rb'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>',
                           raw, re.DOTALL)
        page = json.loads(script[1])["props"]["pageProps"]
        dimension = "DEX Volume" if market == "spot" else "Perp Volume"
        chart = page["chartData"]["data"]
        if page["chain"] != "All" or chart["dimensions"][1] != dimension:
            raise ValueError
        date = dt.datetime.fromtimestamp(page["pageClockSec"], dt.UTC).date() - dt.timedelta(days=1)
        if date != today - dt.timedelta(days=1):
            raise ValueError
        series = {}
        for timestamp, volume, *_ in chart["source"]:
            day = dt.datetime.fromtimestamp(timestamp / 1000, dt.UTC).date()
            if date - dt.timedelta(days=59) <= day <= date:
                if day in series or number(volume) is None or volume <= 0:
                    raise ValueError
                series[day] = volume
        if len(series) != 60:
            raise ValueError
        venues = {}
        for row in page["protocols"]:
            slug, name = row["slug"], row["name"]
            if not SLUG.fullmatch(slug) or slug in venues or not isinstance(name, str) or not 1 <= len(name) <= 90:
                raise ValueError
            volumes = {}
            for window, (key, _, _) in WINDOWS.items():
                value = row[key]
                if value is not None and number(value) is None:
                    raise ValueError
                volumes[window] = value
            venues[slug] = {"name": name, "volume": volumes, "lifetime": number(row.get("totalAllTime")),
                            "open_interest_usd": number(row.get("openInterest")) if market == "perps" else None,
                            "market_cap_usd": number(row.get("mcap"))}
        totals = {}
        for window, (_, start, end) in WINDOWS.items():
            chart_total = sum(value for day, value in series.items() if start <= (date - day).days < end)
            venue_total = sum(row["volume"][window] or 0 for row in venues.values())
            if not math.isclose(venue_total, chart_total, rel_tol=0.02):
                raise ValueError
            totals[window] = chart_total
        return {"date": date.isoformat(), "total": totals, "venues": venues}
    except (AttributeError, IndexError, KeyError, OverflowError, TypeError, ValueError):
        raise ServiceError(f"DefiLlama {market} rankings are stale, incomplete or inconsistent") from None


def market_events(market, snapshot, thresholds, records=()):
    venues, totals = snapshot["venues"], snapshot["total"]
    ranks = {
        window: {slug: rank for rank, (slug, volume) in enumerate(sorted(
            ((slug, v["volume"][window]) for slug, v in venues.items() if v["volume"][window]),
            key=lambda row: (-row[1], row[0]),
        ), 1)}
        for window in ("month", "prior_month")
    }
    events = []
    for slug, venue in venues.items():
        volume = venue["volume"]
        current, previous, week, prior_week = (volume[key] for key in
                                                ("month", "prior_month", "week", "prior_week"))
        if volume.get("day") is None or current is None or week is None:
            continue
        lifetime = venue["lifetime"]
        # A missing baseline alone is never evidence of a launch.
        entrant = (previous in (None, 0) and current > 0 and lifetime is not None
                   and math.isclose(lifetime, current, rel_tol=0.01))
        if entrant and prior_week is None and math.isclose(week, current, rel_tol=0.01):
            prior_week = 0
        if prior_week is None or (previous is None and not entrant):
            continue
        previous = previous or 0
        before = 100 * previous / totals["prior_month"]
        after = 100 * current / totals["month"]
        week_before = 100 * prior_week / totals["prior_week"]
        week_after = 100 * week / totals["week"]
        delta = after - before
        direction = 1 if delta > 0 else -1
        if (week_after - week_before) * direction < thresholds.weekly_points:
            continue
        material = after >= thresholds.minimum_share
        rank_before, rank_after = (ranks[key].get(slug) for key in ("prior_month", "month"))
        rank_change = (rank_before is not None and rank_after is not None
                       and min(rank_before, rank_after) <= thresholds.rank_ceiling
                       and (rank_before - rank_after) * direction >= thresholds.rank_change
                       and abs(delta) >= thresholds.rank_points)
        relative = before > 0 and 100 * abs(delta) / before >= thresholds.relative
        if not (abs(delta) >= thresholds.points or (material and (relative or entrant or rank_change))):
            continue
        sector = "perp DEX" if market == "perps" else "spot DEX"
        name = venue["name"]
        verb = "gains" if direction > 0 else "loses"
        title = f"{name} {verb} {sector} volume share"
        rank_text = f" Rank #{rank_before} → #{rank_after}." if rank_before and rank_after else ""
        if entrant:
            title = f"{name} enters the {sector} volume rankings"
            rank_text = f" New to the reported window at #{rank_after}."
        peers_now = totals["month"] - current
        peers_then = totals["prior_month"] - previous
        peers = "rose" if peers_now > peers_then else "fell" if peers_now < peers_then else "was flat"
        origin = "Incentive contribution and organic demand are unverified."
        sources = [["DefiLlama", MARKETS[market]]]
        for row in records:
            if row["venue"] != slug or row.get("market") != market:
                continue
            if row["kind"] == "incentives" and row.get("active") is True:
                origin = "Trading incentives were active. Their share of volume is unverified."
                if len(sources) == 1:
                    sources.append(row["sources"][0])
            if row["kind"] == "volume" and row.get("direction") == verb:
                corroboration = [["DefiLlama", MARKETS[market]], row["sources"][0]]
                if distinct_sources(corroboration):
                    sources = corroboration
        summary = (f"Through {snapshot['date']} UTC, trailing vs. prior 30 days: {before:.2f}% → "
                   f"{after:.2f}% ({delta:+.2f} pp). Latest vs. prior 7 days: {week_before:.2f}% → "
                   f"{week_after:.2f}%. Venue volume: {money(previous)} → {money(current)}. "
                   f"Peer volume {peers}.{rank_text} {origin} Volume share measures competitive "
                   "position. Holder value depends on fee capture.")
        events.append(Event(f"share:{market}:{slug}:{verb}", snapshot["date"], title, summary,
                            sources, 4 if direction > 0 else 2,
                            ["derivatives" if market == "perps" else "flows", "onchain"], 30))
    return events


def token_events(records, tokens, thresholds):
    events = []
    for row in records:
        kind, venue = row["kind"], row["venue"]
        if kind in {"incentives", "volume", "buybacks", "fee_distribution"}:
            continue
        if kind == "unlock":
            scheduled, actual = number(row.get("scheduled")), number(row.get("actual"))
            supply = number(row.get("circulating_supply_before"))
            if scheduled is None or actual is None or not supply or not (scheduled or actual):
                continue
            deviation = 100 * abs(actual - scheduled) / max(scheduled, 1)
            if (deviation < thresholds.unlock_deviation
                    and 100 * actual / supply < thresholds.unlock_supply_share):
                continue
            symbol = row.get("symbol")
            if not isinstance(symbol, str) or not re.fullmatch(r"[A-Z0-9-]{1,14}", symbol):
                continue
            tracked_symbol = tokens.get(venue, {}).get("symbol") or WATCH.get(venue, (None, None))[0]
            if tracked_symbol and tracked_symbol != symbol:
                continue
            title = f"{symbol} unlock outcome confirmed"
            summary = (f"{row['date']} UTC • Scheduled {scheduled:,.2f} {symbol}, released "
                       f"{actual:,.2f} ({100 * actual / supply:.2f}% of pre-event circulating supply). "
                       "The release changes the amount eligible to circulate. Sales are unverified.")
            new_supply, buybacks = number(row.get("new_supply")), number(row.get("buybacks"))
            if new_supply is not None and buybacks is not None:
                summary += (f" Over the same verified period, new supply was {new_supply:,.2f} "
                            f"and buybacks were {buybacks:,.2f} {symbol}.")
            sentiment = 3
        else:
            title, detail = row.get("title"), row.get("summary")
            if (not isinstance(title, str) or not 1 <= len(title) <= 160
                    or not isinstance(detail, str) or not 1 <= len(detail) <= 500):
                continue
            if CAPITAL_RETURN_SIGNAL.search(f"{title} {detail}"):
                continue
            summary = f"{row['date']} UTC • {detail}"
            new_supply, buybacks = number(row.get("new_supply")), number(row.get("buybacks"))
            if new_supply is not None and buybacks is not None and len(detail) <= 360:
                summary += (f" Same-period new supply: {new_supply:,.2f} tokens. "
                            f"Buybacks: {buybacks:,.2f} tokens.")
            sentiment = 3
        events.append(Event(f"token:{venue}:{kind}:{row['id']}", row["date"], title, summary,
                            row["sources"], sentiment, ["onchain", "regulation" if kind == "regulatory"
                                                        else "corporate"]))
    return events


def get_json(url, service, max_bytes=8_000_000):
    try:
        return json.loads(fetch(url, service=service, max_bytes=max_bytes))
    except ValueError:
        raise ServiceError(f"{service} returned invalid JSON") from None


def revenue(data, slugs):
    by_venue = {}
    for row in data["protocols"]:
        parent = row.get("parentProtocol") or ""
        slug = parent.removeprefix("parent#") or row.get("slug")
        value = number(row.get("totalLastFullDay"))
        if slug in slugs and value is not None:
            by_venue.setdefault(slug, []).append((row.get("slug"), value))
    return {slug: next((value for member, value in rows if member == slug),
                       sum(value for _, value in rows)) for slug, rows in by_venue.items()}


def token_snapshots(markets, records, now):
    slugs = set(WATCH)
    for version in markets.values():
        ranked = sorted(version["venues"], key=lambda slug: -(version["venues"][slug]["volume"]["month"] or 0))
        slugs.update(ranked[:20])
    tokens = {slug: {"symbol": WATCH.get(slug, (None, None))[0], "protocol_revenue_usd": None,
                    "holder_revenue_usd": None, "market_cap_usd": None, "fdv_usd": None,
                    "circulating_supply": None} for slug in slugs}
    ids = {slug: WATCH.get(slug, (None, None))[1] for slug in slugs}
    with ThreadPoolExecutor(max_workers=3) as pool:
        fees = {}
        for field, datatype in (("protocol_revenue_usd", "dailyRevenue"),
                                ("holder_revenue_usd", "dailyHoldersRevenue")):
            query = urlencode({"dataType": datatype, "excludeTotalDataChartBreakdown": "true"})
            fees[field] = pool.submit(get_json, f"{LLAMA_API}/overview/fees?{query}", "DefiLlama fees")
        registry = pool.submit(get_json, f"{LLAMA_API}/protocols", "DefiLlama protocol registry", 16_000_000)
        try:
            for row in registry.result():
                slug, gecko = row.get("slug"), row.get("gecko_id")
                if slug in slugs and gecko:
                    ids[slug] = gecko
        except (ServiceError, AttributeError, TypeError) as exc:
            logging.warning("Protocol token mappings unavailable (%s)", type(exc).__name__)
        for field, future in fees.items():
            try:
                data = future.result()
                chart = data["totalDataChart"]
                complete_day = (now.date() - dt.timedelta(days=1))
                if not any(dt.datetime.fromtimestamp(row[0], dt.UTC).date() == complete_day for row in chart[-3:]):
                    raise ValueError
                for slug, value in revenue(data, slugs).items():
                    tokens[slug][field] = value
            except (ServiceError, AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
                logging.warning("Daily %s unavailable (%s)", field, type(exc).__name__)
    coin_ids = sorted({value for value in ids.values() if value})
    try:
        if coin_ids:
            quotes = get_json(f"{GECKO_API}?{urlencode({'vs_currency': 'usd', 'ids': ','.join(coin_ids)})}",
                              "CoinGecko")
            by_id = {row["id"]: row for row in quotes}
            for slug, coin_id in ids.items():
                quote = by_id.get(coin_id)
                if not quote or not quote.get("last_updated"):
                    continue
                quoted = dt.datetime.fromisoformat(quote["last_updated"])
                if not dt.timedelta(0) <= now - quoted <= dt.timedelta(hours=48):
                    continue
                fields = {"market_cap_usd": "market_cap", "fdv_usd": "fully_diluted_valuation",
                          "circulating_supply": "circulating_supply"}
                tokens[slug].update({k: number(quote.get(v)) for k, v in fields.items()})
                tokens[slug].update(symbol=quote["symbol"].upper(), priced_at=quoted.isoformat(),
                                    source=f"https://www.coingecko.com/en/coins/{coin_id}")
    except (ServiceError, AttributeError, KeyError, TypeError, ValueError) as exc:
        logging.warning("Token market data unavailable (%s)", type(exc).__name__)
    for row in records:
        if row["venue"] in tokens and row["date"] == (now.date() - dt.timedelta(days=1)).isoformat():
            tokens[row["venue"]].setdefault("verified_token_events", []).append(row)
    return tokens


def collect_daily(now, thresholds, evidence_path=None):
    markets = {}
    for market, url in MARKETS.items():
        try:
            markets[market] = parse_market(fetch(url, service=f"DefiLlama {market}"), market, now.date())
        except ServiceError as exc:
            logging.warning("%s", exc)
    try:
        records = evidence(evidence_path, now.date())
    except ServiceError as exc:
        logging.warning("%s", exc)
        records = []
    tokens = token_snapshots(markets, records, now)
    events = token_events(records, tokens, thresholds)
    stored = {}
    for market, snapshot in markets.items():
        events.extend(market_events(market, snapshot, thresholds, records))
        selected = {}
        for slug, row in snapshot["venues"].items():
            if slug in tokens:
                row["share_pct"] = {key: 100 * value / snapshot["total"][key] if value is not None else None
                                    for key, value in row["volume"].items()}
                selected[slug] = row
        stored[market] = dict(snapshot, venues=selected)
    snapshot = {"checked_at": now.isoformat(), "markets": stored, "tokens": tokens}
    return snapshot, events


def already_reported(event, posts):
    date = dt.date.fromisoformat(event.date)
    for post in posts:
        if event.key.startswith("capital-return:") and post.get("event_key", "").startswith("capital-return:"):
            new = event.key.split(":")
            old = post["event_key"].split(":")
            if len(new) == len(old) == 5 and new[1] == old[1] and new[-2:] == old[-2:]:
                links = {canonical_url(url) for label, url in event.sources
                         if label.startswith("Finalized") or url == event.sources[0][1]}
                if links.intersection(post.get("urls", [])):
                    return True
        if post.get("event_key") == event.key:
            if not event.cooldown or abs((date - dt.date.fromisoformat(post["event_date"])).days) < event.cooldown:
                return True
    return False
