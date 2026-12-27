"""Verify significant token buyback and revenue allocation milestones."""

import datetime as dt
import json
import logging
import re
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from .exchange import Event, SLUG, get_json, number
from .feeds import CAPITAL_RETURN_SIGNAL as SIGNAL, Feed, canonical_url, parse_feed
from .http import ServiceError, fetch, request_json

WATCH = {
    "SPK": ("spark-2", "spark.fi", "skyeco.com", "sky.money"),
    "AAVE": ("aave", "aave.com"),
    "ENA": ("ethena", "ethena.fi", "ethenafoundation.com"),
    "SKY": ("sky", "sky.money", "skyeco.com", "makerdao.com"),
    "LINK": ("chainlink", "chain.link"),
    "KMNO": ("kamino", "kamino.com", "kamino.finance"),
    "MORPHO": ("morpho", "morpho.org"),
    "HYPE": ("hyperliquid", "hyperliquid.xyz", "hyperliquid.gitbook.io"),
    "GMX": ("gmx", "gmx.io"),
    "DYDX": ("dydx-chain", "dydx.foundation", "dydx.forum", "dydx.exchange"),
    "LIT": ("lighter", "lighter.xyz"),
    "ASTER": ("aster-2", "asterdex.com"),
    "GRVT": (None, "grvt.io"),
    "JUP": ("jupiter-exchange-solana", "jup.ag"),
}
FORUMS = {
    "AAVE": "https://governance.aave.com/latest.rss",
    "ENA": "https://gov.ethenafoundation.com/latest.rss",
    "SKY": "https://forum.skyeco.com/latest.rss",
    "MORPHO": "https://forum.morpho.org/latest.rss",
    "GMX": "https://gov.gmx.io/latest.rss",
    "DYDX": "https://dydx.forum/latest.rss",
}
APPROVAL = re.compile(r"\b(?:has|have|was|were) (?:been )?(?:approved|ratified|adopted)\b|"
                      r"\b(?:governance|dao|council|board|vote|proposal)\b.{0,65}"
                      r"\b(?:passed|approved|ratified|adopted)\b|"
                      r"\b(?:launches?|resumes?|has restarted|has resumed|is now live)\b", re.I)
UNCONFIRMED = re.compile(r"\b(?:if|once|when) (?:this |the |it is |it has been )?[^.]{0,40}"
                         r"\b(?:approved|passed|ratified|adopted)\b|"
                         r"\b(?:not|never|yet to be) (?:been )?(?:approved|passed|ratified|adopted)\b", re.I)
KINDS = {"new_buyback", "resumed_buyback", "revenue_allocation"}
EVM = {
    "ethereum": ("https://ethereum-rpc.publicnode.com", "https://etherscan.io"),
    "arbitrum": ("https://arb1.arbitrum.io/rpc", "https://arbiscan.io"),
    "base": ("https://mainnet.base.org", "https://basescan.org"),
    "optimism": ("https://mainnet.optimism.io", "https://optimistic.etherscan.io"),
}
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
ZERO = "0x" + "0" * 40
DEAD = "0x" + "0" * 36 + "dead"
ADDR = re.compile(r"0x[0-9a-f]{40}\Z")
HASH = re.compile(r"0x[0-9a-f]{64}\Z")
SOL_ACCOUNT = re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,44}\Z")
SOL_SIGNATURE = re.compile(r"[1-9A-HJ-NP-Za-km-z]{64,88}\Z")
MARKET_API = "https://api.coingecko.com/api/v3/coins/markets"
SPARK_TOPIC = "https://forum.skyeco.com/t/saep-27-update-subproxy-management-to-fund-stspk-staking-rewards-from-spk-buybacks/28563"
SPARK_SPELL = ("https://vote.sky.money/executive/template-executive-vote-upgrade-dssexeclib-to-v010-"
               "monthly-settlement-cycle-for-november-2026-treasury-management-function-execution-"
               "stusds-beam-parameter-updates-safe-harbor-agreement-update-prime-agent-proxy-spells-december-17-2026")
SPARK_TOKEN = "0xc20059e0317de91738d13af027dfc4a50781b066"
SPARK_TREASURY = "0x3300f198988e4c9c63f75df86de36421f06af8c4"
SPARK_TX = "0xe174e68143958af858c587ab69a22132a7066def95ccbec0685e95d41e7d745b"
SPARK_BURN = Decimal("203814464.427426847666843817")


class PublicText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.chunks = []
        self.hidden = set()

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "template", "noscript"}:
            self.hidden.add(tag)

    def handle_endtag(self, tag):
        self.hidden.discard(tag)

    def handle_data(self, data):
        if not self.hidden:
            self.chunks.append(data)


def compact(text):
    return " ".join(text.split())


def host_matches(host, domain):
    return host == domain or host.endswith("." + domain)


def public_record(url):
    host = urlsplit(url).hostname or ""
    # Discourse's public topic representation preserves the post text without JS or page chrome.
    forum = re.search(r"/t/[^/]+/(\d+)(?:/|$)", urlsplit(url).path)
    if forum:
        payload = get_json(f"https://{host}/t/{forum[1]}.json", "Official governance topic")
        raw = " ".join(post["cooked"] for post in payload["post_stream"]["posts"])
    else:
        raw = fetch(url, service="Official governance record").decode("utf-8")
    parser = PublicText()
    parser.feed(raw)
    return compact(" ".join(parser.chunks)), raw


def official_record(record, token):
    url = canonical_url(record["official_url"])
    host = urlsplit(url).hostname or ""
    domains = WATCH.get(token, (None, record.get("official_domain")))[1:]
    if not any(domain and host_matches(host, domain) for domain in domains):
        raise ValueError("unrecognized official governance source")
    if not urlsplit(url).path.strip("/"):
        raise ValueError("a direct governance or policy record is required")
    quote = compact(record["official_quote"])
    if len(quote) < 30 or not SIGNAL.search(quote) or not APPROVAL.search(quote) or UNCONFIRMED.search(quote):
        raise ValueError("official quotation does not establish a confirmed decision")
    official_text, raw = public_record(url)
    if quote.casefold() not in official_text.casefold():
        raise ValueError("official quotation could not be located")
    return url, quote, raw


def supports_amount(text, amount, unit=None):
    pattern = r"(?<![\w.])([0-9][0-9,]*(?:\.[0-9]+)?)(?:\s*(million|billion|thousand|[kmb])(?![a-z]))?"
    scale = {"million": 10**6, "m": 10**6, "billion": 10**9, "b": 10**9, "thousand": 1000, "k": 1000}
    for match in re.finditer(pattern, text, re.I):
        value = Decimal(match[1].replace(",", "")) * scale.get((match[2] or "").lower(), 1)
        if value != Decimal(str(amount)):
            continue
        prefix, suffix = text[:match.start()].rstrip(), text[match.end():].lstrip()
        if unit == "%" and not re.match(r"(?:%|percent\b)", suffix, re.I):
            continue
        if unit == "USD" and not (prefix.endswith("$") or re.match(r"USD\b", suffix, re.I)):
            continue
        if unit and unit not in {"%", "USD"} and not re.match(re.escape(unit) + r"\b", suffix, re.I):
            continue
        return True
    return False


def hex_arg(value, pattern=ADDR):
    result = value.lower()
    if not pattern.fullmatch(result):
        raise ValueError("invalid EVM identifier")
    return result


def rpc(url, method, params):
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    result = request_json(url, service=f"On-chain {method}", payload=payload)
    if not isinstance(result, dict) or result.get("result") is None:
        raise ValueError("transaction or block could not be verified")
    return result["result"]


def transfer_rows(receipt):
    for row in receipt["logs"]:
        topics = row["topics"]
        if (row.get("removed") or len(topics) != 3 or topics[0].lower() != TRANSFER
                or not all(HASH.fullmatch(topic.lower()) and topic[2:26] == "0" * 24 for topic in topics[1:])
                or not HASH.fullmatch(row["data"].lower())):
            continue
        yield (hex_arg(row["address"]), "0x" + topics[1][-40:].lower(),
               "0x" + topics[2][-40:].lower(), int(row["data"], 16))


def flow(rows, token, sender, recipient):
    return sum(value for contract, source, target, value in rows
               if contract == token and source == sender and target == recipient)


def token_decimal(url, token, value):
    digits = int(rpc(url, "eth_call", [{"to": token, "data": "0x313ce567"}, "finalized"]), 16)
    if not 0 <= digits <= 30:
        raise ValueError("invalid token decimals")
    return Decimal(value) / Decimal(10) ** digits


def finalized_receipt(endpoint, txid):
    receipt = rpc(endpoint, "eth_getTransactionReceipt", [txid])
    block = rpc(endpoint, "eth_getBlockByHash", [receipt["blockHash"], False])
    finalized = rpc(endpoint, "eth_getBlockByNumber", ["finalized", False])
    if (receipt.get("status") != "0x1" or receipt["transactionHash"].lower() != txid
            or block["hash"].lower() != receipt["blockHash"].lower()
            or int(block["number"], 16) != int(receipt["blockNumber"], 16)
            or int(block["number"], 16) > int(finalized["number"], 16)):
        raise ValueError("EVM transaction has not been finalized successfully")
    # The canonical block hash must still point to this receipt after finality.
    canonical = rpc(endpoint, "eth_getBlockByNumber", [receipt["blockNumber"], False])
    if canonical["hash"].lower() != receipt["blockHash"].lower():
        raise ValueError("receipt is outside the finalized chain")
    return block, receipt


def evm_execution(proof, kind, disposition):
    endpoint, explorer = EVM[proof["chain"]]
    txid = hex_arg(proof["tx"], HASH)
    block, receipt = finalized_receipt(endpoint, txid)
    rows = list(transfer_rows(receipt))
    payment = hex_arg(proof["payment_token"])
    payer, payee = (hex_arg(proof[field]) for field in ("payer", "payee"))
    spent = flow(rows, payment, payer, payee)
    if not spent or payer == payee:
        raise ValueError("expected treasury funding transfer is absent")
    amount = token_decimal(endpoint, payment, spent)
    acquired = None
    if kind != "revenue_allocation":
        asset, buyer, market = (hex_arg(proof[field]) for field in ("asset", "buyer", "asset_from"))
        acquired_raw = flow(rows, asset, market, buyer)
        if not acquired_raw or asset == payment or market == buyer:
            raise ValueError("expected asset purchase transfer is absent")
        burns = flow(rows, asset, buyer, ZERO)
        sink = flow(rows, asset, buyer, DEAD)
        out = sum(value for contract, source, _, value in rows if contract == asset and source == buyer)
        if ((disposition == "burned" and not burns == out == acquired_raw)
                or (disposition == "burn_address" and not sink == out == acquired_raw)
                or (disposition == "retained" and out)):
            raise ValueError("claimed disposition differs from the purchase receipt")
        acquired = token_decimal(endpoint, asset, acquired_raw)
    day = dt.datetime.fromtimestamp(int(block["timestamp"], 16), dt.UTC).date()
    return day, amount, acquired, f"{explorer}/tx/{txid}"


def spark_treasury_burn(now):
    """Reconcile the known SAEP-27 discovery lead with official policy and Ethereum."""
    expected_day = dt.date(2026, 12, 25)
    if not 0 <= (now.date() - expected_day).days <= 7:
        return None
    _, spell = public_record(SPARK_SPELL)
    text, raw = public_record(SPARK_TOPIC)
    if (SPARK_TOKEN not in raw.lower() or SPARK_TREASURY not in raw.lower()
            or "spark proxy spell" not in spell.lower()
            or not supports_amount(text, SPARK_BURN, "SPK")
            or not supports_amount(text, 10_000_000_000)
            or not re.search(r"burning \(30%\).*?staking rewards \(70%\)", text, re.I)):
        raise ValueError("SAEP-27 official terms could not be verified")
    endpoint, explorer = EVM["ethereum"]
    block, receipt = finalized_receipt(endpoint, SPARK_TX)
    timestamp = dt.datetime.fromtimestamp(int(block["timestamp"], 16), dt.UTC)
    if timestamp.date() != expected_day or timestamp > now or int(block["number"], 16) != 26708801:
        raise ValueError("SAEP-27 receipt did not match the execution block")
    matching = [row for row in receipt["logs"] if row.get("logIndex") == "0x369"
                and row.get("removed") is False]
    observed = flow(transfer_rows({"logs": matching}), SPARK_TOKEN, SPARK_TREASURY, ZERO)
    if len(matching) != 1 or token_decimal(endpoint, SPARK_TOKEN, observed) != SPARK_BURN:
        raise ValueError("SAEP-27 burn amount could not be verified")
    summary = (
        f"{timestamp:%Y-%m-%d %H:%M} UTC. Spark burned 203.81M previously repurchased SPK held by its "
        "SubProxy, equal to 2.04% of the 10B genesis supply. The transaction retired treasury holdings. "
        "No new buyback spending is attributed to the burn. SAEP-27 directs 30% of future repurchased "
        "SPK to burns and 70% to stSPK staking rewards. The supply percentage uses genesis supply."
    )
    return Event("capital-return:SPK:saep-27:treasury_burn:executed", expected_day.isoformat(),
                 "Spark permanently burns 203.81M treasury SPK under SAEP-27", summary,
                 [["Official SAEP-27", SPARK_TOPIC], ["Sky executive proposal", SPARK_SPELL],
                  ["Finalized Ethereum burn", f"{explorer}/tx/{SPARK_TX}"]], 3, ["onchain", "corporate"])


def sol_balance_change(meta, mint, owner):
    def balance(key):
        return sum(Decimal(row["uiTokenAmount"]["amount"]) / Decimal(10) ** row["uiTokenAmount"]["decimals"]
                   for row in meta[key] if row.get("owner") == owner and row.get("mint") == mint)
    return balance("postTokenBalances") - balance("preTokenBalances")


def sol_execution(proof, kind, disposition):
    txid = proof["tx"]
    if not SOL_SIGNATURE.fullmatch(txid):
        raise ValueError("invalid Solana transaction signature")
    transaction = rpc("https://api.mainnet-beta.solana.com", "getTransaction",
                      [txid, {"commitment": "finalized", "encoding": "jsonParsed",
                              "maxSupportedTransactionVersion": 0}])
    meta = transaction["meta"]
    if meta["err"] is not None or transaction["transaction"]["signatures"][0] != txid:
        raise ValueError("Solana transaction did not finalize successfully")
    payment, payer, payee = (proof[field] for field in ("payment_token", "payer", "payee"))
    if payer == payee or not all(SOL_ACCOUNT.fullmatch(value) for value in (payment, payer, payee)):
        raise ValueError("invalid Solana funding accounts")
    paid = -sol_balance_change(meta, payment, payer)
    if paid <= 0 or sol_balance_change(meta, payment, payee) != paid:
        raise ValueError("Solana payment did not match both named owners")
    acquired = None
    if kind != "revenue_allocation":
        asset, buyer, market = (proof[field] for field in ("asset", "buyer", "asset_from"))
        if asset == payment or buyer == market or not all(SOL_ACCOUNT.fullmatch(v) for v in (asset, buyer, market)):
            raise ValueError("invalid Solana purchase accounts")
        acquired = -sol_balance_change(meta, asset, market)
        retained = sol_balance_change(meta, asset, buyer)
        if acquired <= 0:
            raise ValueError("Solana token purchase was not observed")
        if disposition == "retained":
            if retained != acquired:
                raise ValueError("Solana treasury did not receive purchased tokens")
        elif disposition == "burned":
            instructions = list(transaction["transaction"]["message"]["instructions"])
            for group in meta.get("innerInstructions") or []:
                instructions.extend(group["instructions"])
            burned = Decimal(0)
            for instruction in instructions:
                parsed = instruction.get("parsed")
                if (instruction.get("program") not in {"spl-token", "spl-token-2022"}
                        or not isinstance(parsed, dict) or parsed.get("type") != "burnChecked"):
                    continue
                info = parsed["info"]
                if info.get("mint") == asset and info.get("authority") == buyer:
                    quantity = info["tokenAmount"]
                    burned += Decimal(quantity["amount"]) / Decimal(10) ** quantity["decimals"]
            if retained != 0 or burned != acquired:
                raise ValueError("a confirmed token purchase and burn were not both observed")
        else:
            raise ValueError("unsupported Solana token disposition")
    day = dt.datetime.fromtimestamp(transaction["blockTime"], dt.UTC).date()
    return day, paid, acquired, f"https://explorer.solana.com/tx/{txid}"


def market_quotes(records, now):
    ids = {row.get("coingecko_id") or WATCH.get(row.get("token"), (None,))[0] for row in records}
    ids.update(row.get("funding_coingecko_id") for row in records)
    ids = sorted(value for value in ids if isinstance(value, str) and SLUG.fullmatch(value))
    if not ids:
        return {}
    try:
        query = urlencode({"vs_currency": "usd", "ids": ",".join(ids)})
        data = get_json(f"{MARKET_API}?{query}", "CoinGecko")
        return {row["id"]: row for row in data
                if dt.timedelta(0) <= now - dt.datetime.fromisoformat(row["last_updated"])
                <= dt.timedelta(hours=36)}
    except (AttributeError, KeyError, TypeError, ValueError, ServiceError):
        logging.warning("Current market cap unavailable for capital return events")
        return {}


def compact_amount(value):
    return f"{value:,.4f}".rstrip("0").rstrip(".")


def format_event(record, day, token, kind, stage, sources, funding, spent, acquired, quotes):
    instructions = {
        "new_buyback": "buyback launch", "resumed_buyback": "buyback resumption",
        "revenue_allocation": "revenue allocation change",
    }
    terms = [f"{day} UTC • {funding}"]
    if kind == "revenue_allocation":
        terms.append(f"Revenue share to {record['recipient_label']}: {record['previous_pct']:g}% → "
                     f"{record['new_pct']:g}%.")
    if spent is not None:
        terms.append(f"Confirmed funding transfer: {compact_amount(spent)} {record['funding_symbol']}.")
    budget = record.get("budget_usd")
    if acquired is not None:
        terms.append(f"Bought {compact_amount(acquired)} {token}.")
    elif stage == "approved" and budget is not None:
        terms.append(f"Approved budget: ${budget:,.0f}{' ' + record['budget_period'] if record.get('budget_period') else ''}.")
    elif stage == "approved":
        terms.append("Amount undisclosed.")
    if kind != "revenue_allocation":
        delivery = {"burned": "Burned", "burn_address": "Sent to a burn address", "retained": "Retained by treasury",
                    "undisclosed": "Token disposition undisclosed"}[record["disposition"]]
        terms.append(f"{'Planned disposition: ' if stage == 'approved' else ''}{delivery}.")
        if stage == "executed" and record["disposition"] == "retained":
            terms.append("Treasury custody leaves total supply unchanged.")
    coin = record.get("coingecko_id") or WATCH.get(token, (None,))[0]
    quote = quotes.get(coin, {})
    if str(quote.get("symbol", "")).upper() != token:
        quote = {}
    cap, price = number(quote.get("market_cap")), number(quote.get("current_price"))
    quoted_at = dt.datetime.fromisoformat(quote["last_updated"]).astimezone(dt.UTC).date() if cap else None
    cap_basis = budget if stage == "approved" else (float(acquired) * price if acquired is not None and price else None)
    basis_label = "Budget" if stage == "approved" else "Tokens acquired at quoted price"
    if stage == "executed" and acquired is None and spent is not None:
        funding_quote = quotes.get(record.get("funding_coingecko_id"), {})
        funding_price = number(funding_quote.get("current_price"))
        if (funding_price and str(funding_quote.get("symbol", "")).upper() == record["funding_symbol"]
                and abs((day - dt.datetime.fromisoformat(funding_quote["last_updated"]).astimezone(dt.UTC).date()).days) <= 1):
            cap_basis = float(spent) * funding_price
            basis_label = "Transferred funding at quoted price"
    if cap and cap_basis is not None and abs((day - quoted_at).days) <= 1:
        terms.append(f"{basis_label} ≈ {cap_basis / cap * 100:.3g}% of market cap ({quoted_at}).")
        sources.append(["CoinGecko", f"https://www.coingecko.com/en/coins/{coin}"])
    else:
        terms.append("Market cap share unavailable.")
    offsets = []
    for field in ("issuance", "unlocks"):
        amount = number(record.get(field))
        if amount is not None:
            offsets.append(f"{field} {compact_amount(amount)} {token}")
    if offsets:
        terms.append(f"{record['comparison_period']} • {' and '.join(offsets)}.")
        if (acquired is not None and record.get("issuance") is not None
                and record.get("comparison_start") == record.get("comparison_end") == day.isoformat()):
            comparison = Decimal(str(record["issuance"])) - acquired
            if comparison:
                benchmark = "the confirmed burn" if record["disposition"] == "burned" else "the purchase"
                terms.append(f"Verified issuance {'exceeded' if comparison > 0 else 'was below'} "
                             f"{benchmark} by {compact_amount(abs(comparison))} {token}.")
        if record.get("unlocks") is not None:
            terms.append("Unlocks measure release into eligible supply.")
    else:
        terms.append("Same-period issuance and unlocks unverified.")
    status = "approved" if stage == "approved" else "first execution confirmed"
    return Event(f"capital-return:{token}:{record['program_id']}:{kind}:{stage}", day.isoformat(),
                 f"{token} {instructions[kind]} {status}", " ".join(terms), sources, 3, ["onchain", "corporate"])


def verified_event(record, now, quotes, minimum_points):
    kind, stage, token = (record[key] for key in ("kind", "stage", "token"))
    if kind not in KINDS or stage not in {"approved", "executed"}:
        return None
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9-]{0,14}", token) or not SLUG.fullmatch(record["program_id"]):
        raise ValueError("invalid token or program identity")
    day = dt.date.fromisoformat(record["date"])
    if not 0 <= (now.date() - day).days <= 7:
        return None
    if stage == "executed" and record.get("first_execution") is not True:
        return None
    if kind == "resumed_buyback":
        paused = dt.date.fromisoformat(record["paused_since"])
        if paused >= day:
            raise ValueError("resumption requires a documented earlier pause")
    if kind == "revenue_allocation":
        before, after = number(record.get("previous_pct")), number(record.get("new_pct"))
        if before is None or after is None or max(before, after) > 100 or abs(after - before) < minimum_points:
            return None
    elif record.get("disposition") not in {"burned", "burn_address", "retained", "undisclosed"}:
        raise ValueError("invalid disposition")
    official, quote, official_raw = official_record(record, token)
    funding = compact(record["funding_source"])
    if not 3 <= len(funding) <= 100 or funding.casefold() not in quote.casefold():
        raise ValueError("funding source not supported by the official record")
    if kind == "resumed_buyback" and (not re.search(r"resum|restart|reinstat", quote, re.I)
                                      or not re.search(r"paus|suspend|halt", quote, re.I)):
        raise ValueError("official record does not confirm the resumption")
    if kind == "revenue_allocation":
        label = compact(record["recipient_label"])
        if not 2 <= len(label) <= 65 or label.casefold() not in quote.casefold():
            raise ValueError("recipient is absent from the official allocation record")
        if not all(supports_amount(quote, pct, "%") for pct in (before, after)):
            raise ValueError("allocation percentages are absent from the official decision")
    budget = record.get("budget_usd")
    if budget is not None and (number(budget) is None or not supports_amount(quote, budget, "USD")):
        raise ValueError("budget is absent from the official decision")
    if record.get("budget_period") not in (None, "per day", "per week", "per month", "per year", "total"):
        raise ValueError("invalid budget period")
    if budget is not None and record.get("budget_period") and record["budget_period"] not in quote.lower():
        raise ValueError("budget period is absent from the official decision")
    if stage == "approved" and kind != "revenue_allocation":
        required_words = {"retained": r"treasury|reserve|retain", "burned": r"\bburn",
                          "burn_address": r"burn address|dead address"}
        disposition = record["disposition"]
        if disposition in required_words and not re.search(required_words[disposition], quote, re.I):
            record = dict(record, disposition="undisclosed")
    if any(record.get(field) is not None for field in ("issuance", "unlocks")):
        comparison = compact(record["comparison_period"])
        start = dt.date.fromisoformat(record["comparison_start"])
        end = dt.date.fromisoformat(record["comparison_end"])
        offset_link = canonical_url(record["supply_evidence_url"])
        supply_quote = compact(record["supply_quote"])
        if (not offset_link or not start <= end <= now.date()
                or not 1 <= len(comparison) <= 80 or len(supply_quote) < 25
                or comparison.casefold() not in supply_quote.casefold()):
            raise ValueError("supply offsets need a comparable period and source")
        supply_text, _ = public_record(offset_link)
        offsets = (("issuance", r"issu(?:ed|ance)|mint"), ("unlocks", r"unlock(?:ed|s)|releas"))
        for field, term in offsets:
            value = record.get(field)
            if value is not None and (number(value) is None or not supports_amount(supply_quote, value, token)
                                      or not re.search(term, supply_quote, re.I)):
                raise ValueError("supply amount is absent from the evidence")
        if supply_quote.casefold() not in supply_text.casefold():
            raise ValueError("supply quotation could not be located")
    sources = [["Official decision", official]]
    spent, acquired = None, None
    if stage == "executed":
        proof = record["execution"]
        symbol = record["funding_symbol"]
        if not re.fullmatch(r"[A-Z0-9-]{1,14}", symbol):
            raise ValueError("invalid funding token symbol")
        disposition = record.get("disposition")
        if kind != "revenue_allocation" and disposition == "undisclosed":
            raise ValueError("execution needs a verified disposition")
        if not re.search(r"\b(?:first|initial|began|commenced)\b", quote, re.I):
            raise ValueError("the official record does not identify the initial execution")
        account_record = record.get("account_reference_url")
        if account_record:
            account_record = canonical_url(account_record)
            host = urlsplit(account_record).hostname or ""
            domains = WATCH.get(token, (None, record.get("official_domain")))[1:]
            if not any(domain and host_matches(host, domain) for domain in domains):
                raise ValueError("unrecognized official account reference")
            _, reference_raw = public_record(account_record)
            official_raw += reference_raw
            sources.append(["Official account reference", account_record])
        required_accounts = (("payer", "payee", "payment_token") if kind == "revenue_allocation"
                             else ("payer", "buyer", "asset", "payment_token"))
        if any(proof[field].casefold() not in official_raw.casefold() for field in required_accounts):
            raise ValueError("the official record does not identify the on-chain token and treasury accounts")
        verify = sol_execution if proof["chain"] == "solana" else evm_execution
        settled, spent, acquired, tx_url = verify(proof, kind, disposition)
        if settled != day:
            raise ValueError("on-chain execution date does not match the record")
        sources.append(["Finalized transaction", tx_url])
    if any(record.get(field) is not None for field in ("issuance", "unlocks")):
        sources.append(["Supply evidence", offset_link])
    return format_event(record, day, token, kind, stage, sources,
                        funding, spent, acquired, quotes)


def scan_forum(token, url, now):
    try:
        return [article for article in parse_feed(fetch(url, service=f"{token} governance feed"),
                Feed(token, url, urlsplit(url).hostname), now, lookback_hours=168)
                if SIGNAL.search(article.title) or "burn" in article.title.lower()]
    except (ET.ParseError, ServiceError):
        logging.warning("Capital return discovery feed unavailable for %s", token)
        return []


def discover(articles, now):
    candidates = [article for article in articles if SIGNAL.search(article.title)]
    with ThreadPoolExecutor(max_workers=len(FORUMS)) as pool:
        futures = [pool.submit(scan_forum, token, url, now) for token, url in FORUMS.items()]
        for future in futures:
            candidates.extend(future.result())
    return sorted({canonical_url(article.url) for article in candidates})


def collect_capital_returns(now, articles, path=None, minimum_points=5):
    candidates = discover(articles, now)
    records = []
    if path:
        try:
            records = json.loads(Path(path).read_text(encoding="utf-8"))
            if not isinstance(records, list) or not all(isinstance(row, dict) for row in records):
                raise ValueError
        except (OSError, ValueError):
            logging.warning("Capital return evidence is unavailable or invalid")
            records = []
    quotes = market_quotes([row for row in records if row.get("stage") in {"approved", "executed"}], now)
    events = []
    try:
        spark = spark_treasury_burn(now)
        if spark:
            events.append(spark)
    except (ArithmeticError, AttributeError, IndexError, KeyError, OSError, ServiceError, TypeError, ValueError):
        logging.warning("SAEP-27 remains pending finalized evidence verification")
    for record in records:
        try:
            event = verified_event(record, now, quotes, minimum_points)
            if event:
                events.append(event)
        except (ArithmeticError, AttributeError, IndexError, KeyError, OSError, ServiceError, TypeError, ValueError):
            logging.warning("Capital return record skipped because its evidence could not be verified")
    counts = {}
    for event in events:
        counts[event.key] = counts.get(event.key, 0) + 1
    events = [event for event in events if counts[event.key] == 1]
    return {"checked_at": now.isoformat(), "candidate_urls": candidates}, events
