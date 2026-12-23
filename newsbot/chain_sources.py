"""Adapters for public chain economics and finalized Solana feature accounts."""

import base64
import binascii
import datetime as dt
import logging
import math
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

from .chain import DAY, Series, chain_events, latest_snapshot, ratio
from .exchange import Event, evidence, get_json, number, token_events
from .feeds import CAPITAL_RETURN_SIGNAL
from .http import ServiceError, fetch, request_json

LLAMA = "https://api.llama.fi"
STABLE = "https://stablecoins.llama.fi/stablecoincharts"
GROW = "https://api.growthepie.com/v1"
OBSERVER = "https://data.solana-observer.com/data/current"
OBSERVER_SOURCE = ("Solana Observer", "https://solana-observer.com/methodology")
ULTRA = "https://ultrasound.money/api/v2/fees"
ULTRA_SOURCE = ("ultrasound.money", "https://ultrasound.money")
ETHWATCH = "https://data.ethwatch.org"
ETHWATCH_SOURCE = ("ethwatch · CC BY 4.0", "https://ethwatch.org/methodology/issuance/")
RPCS = ("https://api.mainnet-beta.solana.com", "https://solana-rpc.publicnode.com")
SIMD_GATE = "3jcLEDNBGKmoMcr92WadR7ZWKHqX52im2V7vRrrStz7v"
INTEGER_GATE = "CJytyQPpbdLUwqyDHdDYxWK4p8opzVd1mXS1gP5NZgAX"
FEATURE_OWNER = "Feature111111111111111111111111111111111111"
SYSTEM_OWNER = "11111111111111111111111111111111"
SIMD_SOURCE = ("Solana Foundation", "https://solana.com/upgrades/faster-sol-disinflation")
CHAINS = ("Solana", "Ethereum", "BSC", "Tron", "Sui", "Monad", "Base", "Arbitrum",
          "OP Mainnet", "Starknet", "ZKsync Era", "Linea")
ROLLUPS = {
    "Base": "base", "Arbitrum": "arbitrum", "OP Mainnet": "optimism", "Starknet": "starknet",
    "ZKsync Era": "zksync_era", "Linea": "linea",
}
WINDOW_DAYS = 63


def fetch_optional(url, name, maximum=8_000_000):
    try:
        return get_json(url, name, maximum)
    except ServiceError as exc:
        logging.warning("Chain source unavailable: %s (%s)", name, exc)
        return None


def daily_series(rows, date, sources, unit, signed=False):
    values, conflicts = {}, set()
    for day, value in rows:
        valid = number(abs(value) if signed and type(value) in (int, float) else value)
        if valid is None or not date - (WINDOW_DAYS - 1) * DAY <= day <= date:
            continue
        if day in values and values[day] != value:
            conflicts.add(day)
        values[day] = value
    for day in conflicts:
        del values[day]
    return Series(values, sources, unit)


def utc_date(value):
    return dt.datetime.fromtimestamp(int(value), dt.UTC).date()


def iso_instant(value):
    timestamp = value if isinstance(value, dt.datetime) else dt.datetime.fromisoformat(value)
    if timestamp.tzinfo is None:
        raise ValueError
    return timestamp.astimezone(dt.UTC)


def unix_chart(data, date, sources, unit="USD"):
    return daily_series(((utc_date(ts), value) for ts, value in data["totalDataChart"]),
                        date, sources, unit)


def stable_chart(data, date, sources):
    return daily_series(((utc_date(row["date"]), row.get("totalCirculatingUSD", {}).get("peggedUSD"))
                         for row in data), date, sources, "USD")


def tvl_chart(data, date, sources):
    return daily_series(((utc_date(row["date"]), row["tvl"]) for row in data), date, sources, "USD")


def parse_optional(data, parser, date, sources, label):
    if data is not None:
        try:
            return parser(data, date, sources)
        except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError):
            logging.warning("Chain source has invalid %s observations", label)
    return Series({}, sources, "USD")


def rpc(host, method, params):
    response = request_json(host, service=f"Solana RPC {method}",
                            payload={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    if not isinstance(response, dict) or "result" not in response:
        raise ServiceError(f"Solana RPC rejected {method}")
    return response["result"]


def feature_slot(account):
    if account is None:
        return None
    data, encoding = account["data"]
    if account.get("executable") is not False or encoding != "base64":
        raise ValueError("Invalid feature account")
    owner = account["owner"]
    if owner == SYSTEM_OWNER and data == "":
        return None
    if owner != FEATURE_OWNER:
        raise ValueError("Unexpected feature owner")
    raw = base64.b64decode(data, validate=True)
    if not raw or len(raw) > 9:
        raise ValueError("Invalid feature data")
    if raw[0] == 0:
        return None
    if raw[0] != 1 or len(raw) != 9:
        raise ValueError("Invalid feature slot")
    slot = int.from_bytes(raw[1:], "little")
    if slot <= 0:
        raise ValueError("Invalid feature slot")
    return slot


def simd_status(payloads):
    results = []
    for payload in payloads:
        activation, prerequisite = map(feature_slot, payload["value"])
        if activation and (not prerequisite or not prerequisite <= activation <= payload["context"]["slot"]):
            raise ValueError("Invalid SIMD activation order")
        results.append((activation, prerequisite))
    if len(results) != 2 or results[0] != results[1]:
        raise ValueError("Mainnet RPCs disagree about SIMD-0550")
    return results[0][0]


def activation_event(slot, active_at, now):
    if not slot or not 0 <= (now.date() - active_at.date()).days <= 7 or active_at > now:
        return None
    return Event(
        f"chain:Solana:simd-0550:{slot}", active_at.date().isoformat(),
        "Solana activates SIMD-0550 faster disinflation",
        f"Finalized on Solana mainnet at slot {slot:,} on {active_at.date()} UTC. The annual taper on "
        "SOL inflation rises from 15% to 30%, with a 1.5% terminal rate. Issuance does not jump at "
        "activation. Future staking rewards funded by inflation decline faster under the new schedule.",
        [list(SIMD_SOURCE), ["Finalized mainnet feature account", f"https://explorer.solana.com/address/{SIMD_GATE}"]],
        3, ["onchain", "tech"],
    )


def solana_activation(now):
    try:
        params = [[SIMD_GATE, INTEGER_GATE], {"encoding": "base64", "commitment": "finalized"}]
        payloads = [rpc(host, "getMultipleAccounts", params) for host in RPCS]
        slot = simd_status(payloads)
        if slot is None:
            return {"status": "inactive", "sources": [list(SIMD_SOURCE)]}, None
        block_times = [rpc(host, "getBlockTime", [slot]) for host in RPCS]
        if type(block_times[0]) is not int or block_times[0] != block_times[1]:
            raise ValueError("Mainnet RPCs disagree about activation time")
        active_at = dt.datetime.fromtimestamp(block_times[0], dt.UTC)
        if active_at > now:
            raise ValueError("Activation timestamp is in the future")
        event = activation_event(slot, active_at, now)
        return {"status": "active", "slot": slot, "at": active_at.isoformat(),
                "sources": [list(SIMD_SOURCE), list(RPCS)]}, event
    except (AttributeError, binascii.Error, IndexError, KeyError, OverflowError, ServiceError, TypeError, ValueError) as exc:
        logging.warning("SIMD-0550 activation could not be verified (%s)", type(exc).__name__)
        return {"status": "unverified", "sources": [list(SIMD_SOURCE)]}, None


def staking_rpc():
    host = RPCS[0]
    rate = rpc(host, "getInflationRate", [])
    supply = rpc(host, "getSupply", [{"commitment": "finalized",
                                     "excludeNonCirculatingAccountsList": True}])["value"]
    total, circulating = number(supply["total"]), number(supply["circulating"])
    if not total or circulating is None or circulating > total:
        raise ValueError
    return {"circulating_supply": circulating / 1e9, "total_supply": total / 1e9,
            "inflation_rate_pct": 100 * rate["total"], "source": host}


def parquet(table, columns):
    import duckdb

    raw = fetch(f"{OBSERVER}/{table}.parquet", service="Solana Observer")
    if not raw.startswith(b"PAR1") or not raw.endswith(b"PAR1"):
        raise ServiceError("Solana Observer response is not a Parquet data file")
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "observations.parquet"
        path.write_bytes(raw)
        with duckdb.connect() as db:
            projection = ", ".join(f'"{column}"' for column in columns)
            rows = db.execute(f"SELECT {projection} FROM read_parquet(?)", [str(path)]).fetchall()
    return [dict(zip(columns, row, strict=True)) for row in rows]


def epoch_daily(rows, date):
    """Allocate finalized epoch rewards by elapsed time, requiring full UTC-day coverage."""
    measurements = {}
    coverage = {}
    intervals = set()
    first = date - (WINDOW_DAYS - 1) * DAY
    for row in rows:
        if row["is_projected"] is not False:
            continue
        start, end = (row[key].replace(tzinfo=dt.UTC) for key in ("epoch_start_time", "epoch_end_time"))
        seconds = (end - start).total_seconds()
        gross, staking, voting = (number(row[key]) for key in
                                  ("total_inflation_sol", "staking_inflation_sol", "voting_inflation_sol"))
        if (seconds <= 0 or None in (gross, staking, voting)
                or not math.isclose(gross, staking + voting, abs_tol=0.01)):
            continue
        if (start, end) in intervals:
            raise ValueError("Duplicate finalized epoch")
        intervals.add((start, end))
        day = max(start.date(), first)
        while day <= min(end.date(), date):
            midnight = dt.datetime.combine(day, dt.time(), dt.UTC)
            overlap = (min(end, midnight + DAY) - max(start, midnight)).total_seconds()
            if overlap > 0:
                prev = measurements.get(day, (0, 0, 0))
                measurements[day] = tuple(value + count * overlap / seconds
                                          for value, count in zip(prev, (gross, staking, voting), strict=True))
                coverage[day] = coverage.get(day, 0) + overlap
            day += DAY
    return {day: values for day, values in measurements.items()
            if math.isclose(coverage[day], 86_400, abs_tol=1)}


def sol_observer_tile(filename, metric, date, unit):
    data = get_json(f"{OBSERVER}/tiles/{filename}.json", "Solana Observer")
    if data["metric_id"] != metric or data["scope"] != "network":
        raise ValueError
    return daily_series(((dt.date.fromisoformat(day), value) for day, value in data["data"]),
                        date, (OBSERVER_SOURCE,), unit)


def net_changes(series):
    return Series({day: value - series.values[day - DAY] for day, value in series.values.items()
                   if day - DAY in series.values}, series.sources, series.unit)


def safe_call(name, function, *args):
    try:
        return function(*args)
    except Exception as exc:
        logging.warning("Chain data unavailable for %s (%s)", name, type(exc).__name__)
        return None


def solana_metrics(date, now, pool):
    rows = {}
    tiles = {
        "rev": ("explorer-rev-daily", "rev_daily", "SOL"),
        "burn": ("explorer-auto-network-sol-burned-daily-network-line-total-burned-sol",
                 "network_sol_burned_daily", "SOL"),
        "total_supply": ("explorer-auto-total-supply-network-line-total-supply-sol", "total_supply", "SOL"),
        "staked_supply_share_circulating": ("explorer-auto-active-stake-share-circulating-network-line-active-stake-share-circulating-pct",
                                           "active_stake_share_circulating", "%"),
        "active_stake": ("explorer-active-stake", "active_stake", "SOL"),
        "staking_apy": ("explorer-auto-compound-overall-apy-network-line-compound-overall-apy",
                        "compound_overall_apy", "%"),
    }
    results = {name: pool.submit(safe_call, f"Solana {name}", sol_observer_tile, file, metric, date, unit)
               for name, (file, metric, unit) in tiles.items()}
    fields = ("date", "epoch_start_time", "epoch_end_time", "is_projected",
              "total_inflation_sol", "staking_inflation_sol", "voting_inflation_sol")
    epochs = pool.submit(safe_call, "Solana verified epoch rewards", parquet, "facts_solana_issuance_epoch", fields)
    part = pool.submit(fetch_optional, f"{OBSERVER}/tiles/explorer-auto-rev-breakdown-network-line-total-value-sol.json",
                       "Solana Observer REV breakdown")
    reward_fields = {"jito_tips_apy_pct": "%",
                     "non_jito_tips_apy_pct": "%",
                     "holder_fee_burn": "SOL"}
    reward_columns = {"holder_fee_burn": "rev_fees_burned_sol"}
    reward_data = pool.submit(safe_call, "Solana fee burn and tip yields", parquet, "facts_network_rev_daily",
                              ("date", *(reward_columns.get(field, field) for field in reward_fields)))
    rpc_supply = pool.submit(safe_call, "Solana finalized supply and inflation", staking_rpc)
    for key, future in results.items():
        value = future.result()
        if value is not None:
            rows[key] = value
    if "total_supply" in rows:
        rows["net_supply"] = net_changes(rows["total_supply"])
    raw_epochs = epochs.result()
    if raw_epochs:
        earned = safe_call("Solana reward attribution", epoch_daily, raw_epochs, date) or {}
        for index, key in enumerate(("gross_issuance", "staking_inflation_rewards", "voting_inflation_rewards")):
            rows[key] = Series({day: values[index] for day, values in earned.items()}, (OBSERVER_SOURCE,), "SOL")
    data = part.result()
    if data:
        components = safe_call("Solana fee and tip attribution", solana_components, data, date) or {}
        rows.update(components)
        if "rev" in rows:
            # The separately published REV total must reconcile with its fee and tip components.
            reported = components.get("fees_plus_tips", Series({}, (), "")).values
            rows["rev"] = Series({day: value for day, value in rows["rev"].values.items()
                                  if day in reported and math.isclose(value, reported[day], rel_tol=0.02)},
                                 (OBSERVER_SOURCE,), "SOL")
    samples = reward_data.result()
    if samples:
        for field, unit in reward_fields.items():
            column = reward_columns.get(field, field)
            rows[field] = daily_series(((row["date"], row[column]) for row in samples),
                                       date, (OBSERVER_SOURCE,), unit)
    if "staking_inflation_rewards" in rows and "active_stake" in rows:
        rows["inflation_funded_staking_rate"] = ratio(rows["staking_inflation_rewards"], rows["active_stake"],
                                                      "% annualized", multiplier=365 * 100)
    if "chain_fees" in rows and "holder_fee_burn" in rows:
        fees = rows["chain_fees"].values
        rows["validator_fees_after_burn"] = Series({day: fees[day] - value
                                                   for day, value in rows["holder_fee_burn"].values.items()
                                                   if day in fees and fees[day] >= value},
                                                  (OBSERVER_SOURCE,), "SOL")
    return rows, rpc_supply.result() or {}


def solana_components(data, date):
    names = ("base_fees_total", "priority_fees", "tips_jito", "tips_other_inclusion", "tips_rakurai")
    if (data["metric_id"], data["scope"]) != ("rev_breakdown", "network"):
        raise ValueError
    parts = {row["name"]: row["data"] for row in data["chart_series"]}
    if set(parts) != set(names):
        raise ValueError
    output = {"chain_fees": [], "mev_tips": [], "fees_plus_tips": []}
    for iso, *values in zip(data["dates"], *(parts[key] for key in names), strict=True):
        if any(number(value) is None for value in values):
            continue
        day = dt.date.fromisoformat(iso)
        fees, tips = sum(values[:2]), sum(values[2:])
        output["chain_fees"].append((day, fees))
        output["mev_tips"].append((day, tips))
        output["fees_plus_tips"].append((day, fees + tips))
    return {key: daily_series(series, date, (OBSERVER_SOURCE,), "SOL") for key, series in output.items()}


def ethereum_supply(data, date):
    # Midnight on D+1 closes day D. Exclude intraday samples and never interpolate gaps.
    observations = []
    for point in data["since_merge"]:
        instant = iso_instant(point["timestamp"])
        if instant.time() == dt.time():
            observations.append((instant.date() - DAY, point["supply"]))
    return daily_series(observations, date, (ULTRA_SOURCE,), "ETH")


def ethereum_burn(data, date, collected):
    if data["schema"] != "ethwatch.node.burn/1":
        raise ValueError
    head = iso_instant(data["head"]["timestamp"])
    if not dt.timedelta(0) <= collected - head < dt.timedelta(hours=3):
        raise ValueError
    rows = {"burn": [], "execution_base_fee_burn": [], "blob_fee_burn": []}
    for row in data["days"]:
        if row["complete"] is not True:
            continue
        total, blob = number(row["burnEth"]), number(row["blobBurnEth"])
        if total is None or blob is None or blob > total:
            continue
        day = dt.date.fromisoformat(row["day"])
        rows["burn"].append((day, total))
        rows["blob_fee_burn"].append((day, blob))
        rows["execution_base_fee_burn"].append((day, total - blob))
    return {key: daily_series(values, date, (ETHWATCH_SOURCE,), "ETH") for key, values in rows.items()}


def ethereum_live(data, gauge, now):
    fields = {}
    if gauge:
        latest = gauge["d1"]
        if dt.timedelta(0) <= now - iso_instant(latest["timestamp"]) <= dt.timedelta(hours=2):
            issuance = number(latest["issuance_rate_yearly"]["eth"])
            if issuance is not None:
                fields["consensus_issuance_rolling_24h_eth"] = issuance / 365.25
                fields["issuance_source"] = list(ULTRA_SOURCE)
    if not data or not dt.timedelta(0) <= now - iso_instant(data["generatedAt"]) <= dt.timedelta(hours=2):
        return fields
    provenance = data.get("meta", {}).get("metrics", {})
    mapping = (("totalStaked", "total_staked_eth", "totalStaked"),
               ("pct", "staked_share_of_total_supply_pct", "totalStaked"),
               ("aprNominal", "consensus_yield_pct", "rocketPool"),
               ("tips30d", "execution_priority_tips_30d_eth_estimate", "tips30d"))
    for field, provider, provenance_key in mapping:
        identity = f"staking.{provenance_key}"
        value = number(data["staking"].get(field))
        detail = provenance.get(identity, {})
        if (value is not None and detail.get("status") == "live" and detail.get("asOf")
                and dt.timedelta(0) <= now - iso_instant(detail["asOf"]) <= dt.timedelta(hours=2)):
            fields[provider] = {"value": value, "source": list(ETHWATCH_SOURCE)}
    return fields


def ethereum_metrics(date, now, pool):
    results = {key: pool.submit(fetch_optional, url, key) for key, url in {
        "ETH supply": f"{ULTRA}/supply-over-time", "ETH issuance": f"{ULTRA}/gauge-rates",
        "ETH burn ledger": f"{ETHWATCH}/node/burn.json", "ETH staking": f"{ETHWATCH}/snapshot.json",
        "ETH L1 fees": f"{LLAMA}/summary/fees/ethereum?dataType=dailyFees",
        "ETH L1 burn in USD": f"{LLAMA}/summary/fees/ethereum?dataType=dailyHoldersRevenue",
        "ETH circulating quote": "https://api.coingecko.com/api/v3/coins/markets?vs_currency=usd&ids=ethereum",
    }.items()}
    data = {key: future.result() for key, future in results.items()}
    rows = {}
    if data["ETH supply"]:
        supply = safe_call("ETH supply timestamps", ethereum_supply, data["ETH supply"], date)
        if supply:
            rows.update(total_supply=supply, net_supply=net_changes(supply))
    if data["ETH burn ledger"]:
        rows.update(safe_call("ETH finalized fee burns", ethereum_burn, data["ETH burn ledger"], date, now) or {})
        if "burn" in rows:
            rows["holder_fee_burn"] = rows["burn"]
    source = (("DefiLlama Ethereum fees", "https://defillama.com/fees/chain/ethereum"),)
    rows["chain_fees"] = parse_optional(data["ETH L1 fees"], unix_chart, date, source, "ETH L1 fees")
    burned_usd = parse_optional(data["ETH L1 burn in USD"], unix_chart, date, source, "ETH burn in USD")
    fees = rows["chain_fees"].values
    rows["execution_priority_fees_usd"] = Series({day: fees[day] - amount
                                                 for day, amount in burned_usd.values.items()
                                                 if day in fees and fees[day] >= amount}, source, "USD")
    fields = safe_call("ETH issuance and staking source checks", ethereum_live,
                       data["ETH staking"], data["ETH issuance"], now) or {}
    quote_data = data["ETH circulating quote"]
    if isinstance(quote_data, list) and quote_data:
        row = quote_data[0]
        updated = safe_call("ETH circulating quote timestamp", iso_instant, row.get("last_updated"))
        if row.get("id") == "ethereum" and updated and dt.timedelta(0) <= now - updated <= dt.timedelta(hours=48):
            fields["circulating_supply"] = {
                "value": number(row.get("circulating_supply")), "as_of": updated.isoformat(),
                "source": ["CoinGecko", "https://www.coingecko.com/en/coins/ethereum"],
            }
    return rows, fields


def l2_series(rollups, fundamentals, rents, date):
    source = (("growthepie · Rent Paid to L1", "https://www.growthepie.com/fundamentals/rent-paid"),)
    fees_source = (("growthepie · Chain Revenue", "https://www.growthepie.com/fundamentals/fees-paid-by-users"),)
    mapping = {"fees_paid_usd": "chain_fees", "rent_paid_usd": "l1_rent_usd",
               "txcount": "transactions", "costs_blobs_usd": "blob_posting_cost_usd"}
    by_origin = {origin: {key: [] for key in mapping.values()} for origin in rollups.values()}
    for row in fundamentals:
        origin = row["origin_key"]
        key = mapping.get(row["metric_key"])
        if origin in by_origin and key:
            by_origin[origin][key].append((dt.date.fromisoformat(row["date"]), row["value"]))
    results = {}
    for name, origin in rollups.items():
        metrics = {}
        for key, values in by_origin[origin].items():
            metrics[key] = daily_series(values, date, fees_source if key == "chain_fees" else source,
                                        "transactions" if key == "transactions" else "USD")
        rent = rents.get(name)
        if rent:
            daily = rent["details"]["timeseries"]["daily"]
            if daily["types"] == ["unix", "usd", "eth"]:
                # Require agreement with the separately surfaced USD rent view where both are available.
                usd = metrics["l1_rent_usd"].values
                points = []
                for timestamp, dollars, eth in daily["data"]:
                    day = utc_date(timestamp // 1000)
                    if day in usd and number(dollars) is not None and math.isclose(usd[day], dollars, abs_tol=0.01):
                        points.append((day, eth))
                metrics["l1_rent"] = daily_series(points, date, source, "ETH")
        results[name] = metrics
    return results


def rollup_origins(registry, chain_names):
    known = dict(ROLLUPS)
    for origin, item in (registry or {}).get("chains", {}).items():
        names = {item.get("name"), item.get("name_short")}
        if "rollup" not in (item.get("technology") or "").lower():
            continue
        for name in names.intersection(chain_names):
            known.setdefault(name, origin)
    return known


def application_revenue(overview, chain_data, chain_slug, date):
    if not overview or not chain_data:
        return None
    chain_entries = [row for row in overview["protocols"] if row.get("category") == "Chain"]
    if len(chain_entries) != 1 or chain_entries[0].get("slug") != chain_slug:
        return None
    source = (("DefiLlama · chain protocol revenue", f"https://defillama.com/fees/chain/{chain_slug}"),)
    all_revenue = unix_chart(overview, date, source)
    chain_revenue = unix_chart(chain_data, date, source)
    values = {day: total - chain_revenue.values[day] for day, total in all_revenue.values.items()
              if day in chain_revenue.values and total >= chain_revenue.values[day]}
    return Series(values, source, "USD")


def merge_history(chains, snapshots):
    rows = chains["Ethereum"]
    for snapshot in snapshots:
        date = dt.date.fromisoformat(snapshot["date"])
        prior = snapshot["chains"].get("Ethereum", {}).get("metrics", {})
        for name in ("burn", "execution_base_fee_burn", "blob_fee_burn"):
            series, row = rows.get(name), prior.get(name)
            if (series and row and row["unit"] == series.unit and number(row["value"]) is not None
                    and row["sources"] == [list(source) for source in series.sources]):
                series.values.setdefault(date, row["value"])


def reviewed_events(records, thresholds):
    verified = [row for row in records if row.get("confirmed") is True]
    events = token_events([row for row in verified if row["kind"] == "unlock"],
                          {"solana": {"symbol": "SOL"}, "ethereum": {"symbol": "ETH"}},
                          thresholds)
    for row in verified:
        if row["kind"] == "unlock":
            continue
        title, summary = row.get("title"), row.get("summary")
        if not isinstance(title, str) or not 1 <= len(title) <= 160:
            continue
        if not isinstance(summary, str) or not 1 <= len(summary) <= 500:
            continue
        if CAPITAL_RETURN_SIGNAL.search(f"{title} {summary}"):
            continue
        text = f"{row['id']} {title} {summary}".lower()
        if row["venue"] == "solana" and any(term in text for term in
                                           ("0550", "double disinflation", "faster disinflation")):
            # This activation has a dedicated finalized-feature check.
            continue
        events.append(Event(f"chain-policy:{row['venue']}:{row['kind']}:{row['id']}", row["date"], title,
                            f"{row['date']} UTC • {summary}", row["sources"], 3, ["onchain", "tech"]))
    return events


def collect_chains(now, thresholds, evidence_path=None, history=()):
    date = now.date() - DAY
    try:
        records = evidence(evidence_path, now.date(), {"upgrade", "fee_policy", "treasury",
                                                       "unlock", "emissions", "burn", "staking"})
    except ServiceError as exc:
        logging.warning("Chain evidence skipped: %s", exc)
        records = []
    with ThreadPoolExecutor(max_workers=10) as pool:
        initial = {key: pool.submit(fetch_optional, url, key) for key, url in {
            "registry": f"{LLAMA}/v2/chains",
            "dex_volume": f"{LLAMA}/overview/dexs?excludeTotalDataChartBreakdown=true",
            "stablecoins": f"{STABLE}/all", "tvl": f"{LLAMA}/v2/historicalChainTvl",
            "l2_registry": f"{GROW}/master.json", "fundamentals": f"{GROW}/fundamentals.json",
        }.items()}
        gate = pool.submit(solana_activation, now)
        registry = initial["registry"].result() or []
        discovered = sorted((row for row in registry if number(row.get("tvl"))),
                            key=lambda row: -row["tvl"])
        names = list(CHAINS) + [row["name"] for row in discovered if row["name"] not in CHAINS][:4]
        rollups = rollup_origins(initial["l2_registry"].result(), names)
        loaders = {"dex_volume": (unix_chart, f"{LLAMA}/overview/dexs/{{}}?excludeTotalDataChartBreakdown=true", "https://defillama.com/dexs/chains"),
                   "stablecoins": (stable_chart, f"{STABLE}/{{}}", "https://defillama.com/stablecoins/chains"),
                   "tvl": (tvl_chart, f"{LLAMA}/v2/historicalChainTvl/{{}}", "https://defillama.com/chains")}
        markets, totals = {}, {}
        for metric, (parser, endpoint, dashboard) in loaders.items():
            sources = (("DefiLlama", dashboard),)
            data = initial[metric].result()
            totals[metric] = parse_optional(data, parser, date, sources, metric)
            eligible = data.get("allChains", []) if metric == "dex_volume" and isinstance(data, dict) else names
            for chain in names:
                if chain in eligible:
                    markets[chain, metric] = pool.submit(fetch_optional, endpoint.format(quote(chain, safe="")),
                                                          f"{chain} {metric}")
        rents = {chain: pool.submit(fetch_optional, f"{GROW}/metrics/chains/{origin}/rent_paid.json",
                                    f"{chain} rent paid to Ethereum") for chain, origin in rollups.items()}
        app_data = {
            (chain, group): pool.submit(fetch_optional, url, f"{chain} {group} revenue")
            for chain in ("Solana", "Ethereum")
            for group, url in (
                ("overview", f"{LLAMA}/overview/fees/{chain}?dataType=dailyRevenue&excludeTotalDataChartBreakdown=true"),
                ("base", f"{LLAMA}/summary/fees/{chain.lower()}?dataType=dailyRevenue"),
            )
        }
        sol, sol_observation = solana_metrics(date, now, pool)
        eth, eth_observation = ethereum_metrics(date, now, pool)
        chains = {name: {} for name in names}
        chains["Solana"].update(sol)
        chains["Ethereum"].update(eth)
        for (chain, metric), future in markets.items():
            parser, _, dashboard = loaders[metric]
            source = (("DefiLlama", dashboard),)
            rows = parse_optional(future.result(), parser, date, source, f"{chain} {metric}")
            if rows.values:
                chains[chain][metric] = rows
        for name in ("Solana", "Ethereum"):
            result = safe_call(f"{name} application revenue", application_revenue,
                               app_data[name, "overview"].result(), app_data[name, "base"].result(),
                               name.lower(), date)
            if result:
                chains[name]["app_revenue"] = result
        l2 = safe_call("Ethereum L2 attribution", l2_series, rollups, initial["fundamentals"].result() or [],
                       {name: future.result() for name, future in rents.items()}, date) or {}
        for name, metrics in l2.items():
            chains[name].update(metrics)
        gate_state, activation = gate.result()
    merge_history(chains, history)
    layers = {"Ethereum": "Ethereum L1", **{chain: "Ethereum L2" for chain in rollups}}
    events = chain_events(chains, totals, date, thresholds) + reviewed_events(records, thresholds)
    if activation:
        events.insert(0, activation)
    latest = latest_snapshot(chains, totals, layers, date)
    latest["Solana"]["rpc_observation"] = sol_observation
    latest["Solana"]["simd_0550"] = gate_state
    latest["Ethereum"]["live_observation"] = eth_observation
    snapshot = {"date": date.isoformat(), "checked_at": now.isoformat(),
                "chains": latest, "verified_evidence": records}
    return snapshot, events
