"""Compare burns by the same treasury on the same token contract."""

import datetime as dt
import logging
from decimal import Decimal
from urllib.parse import urlencode

from .capital_returns import (
    EVM, HASH, TRANSFER, WATCH, ZERO, finalized_receipt, flow, hex_arg, token_decimal, transfer_rows,
)
from .exchange import SLUG, get_json
from .http import ServiceError

INDEXES = {
    "ethereum": "https://api.routescan.io/v2/network/mainnet/evm/1/etherscan/api",
    "base": "https://base.blockscout.com/api",
    "optimism": "https://optimism.blockscout.com/api",
    "arbitrum": "https://arbitrum.blockscout.com/api",
}


def earlier_transaction(burn):
    params = {
        "module": "logs", "action": "getLogs", "fromBlock": 0, "toBlock": "latest",
        "address": burn["asset"], "topic0": TRANSFER,
        "topic1": "0x" + burn["treasury"][2:].zfill(64), "topic2": "0x" + "0" * 64,
        "topic0_1_opr": "and", "topic0_2_opr": "and", "topic1_2_opr": "and",
    }
    url = INDEXES[burn["chain"]] + "?" + urlencode(params)
    data = get_json(url, "Treasury burn index")
    rows = data["result"]
    if data["status"] != "1" or not isinstance(rows, list) or len(rows) >= 1000:
        return None
    # Require the known event as a positive control. Never infer a first burn from an empty index.
    ordered = {}
    for row in rows:
        amount = flow(transfer_rows({"logs": [row]}), burn["asset"], burn["treasury"], ZERO)
        if amount:
            tx = hex_arg(row["transactionHash"], HASH)
            ordered[tx] = (int(row["blockNumber"], 16), int(row["transactionIndex"], 16))
    current = ordered.get(burn["tx"])
    if current is None:
        return None
    earlier = [tx for tx, position in ordered.items() if position < current]
    return max(earlier, key=ordered.get, default=None)


def short_amount(value):
    for scale, suffix in ((10**9, "B"), (10**6, "M"), (1000, "K")):
        if value >= scale:
            return f"{value / scale:.2f}{suffix}"
    return f"{value:,.2f}"


def burn_comparison(event, token, quotes_at, price_url):
    burn = event.burn
    if not burn:
        return "", ()
    try:
        tx = earlier_transaction(burn)
        if not tx:
            return "", ()
        endpoint, explorer = EVM[burn["chain"]]
        block, receipt = finalized_receipt(endpoint, tx)
        when = dt.datetime.fromtimestamp(int(block["timestamp"], 16), dt.UTC)
        elapsed = dt.datetime.fromisoformat(event.executed_at) - when
        raw = flow(transfer_rows(receipt), burn["asset"], burn["treasury"], ZERO)
        if not raw or elapsed.days < 1:
            return "", ()
        previous = token_decimal(endpoint, burn["asset"], raw)
        current = Decimal(burn["quantity"])
        change = (current / previous - 1) * 100
        if previous < Decimal("0.01") or (elapsed.days < 30 and abs(change) < 20):
            return "", ()
        links = [("Earlier burn", f"{explorer}/tx/{tx}")]
        coin = WATCH.get(token, (event.coin_id,))[0]
        valuation = ""
        if coin and SLUG.fullmatch(coin):
            ids = {token: coin}
            price = quotes_at(ids, when).get(token)
            value = previous * Decimal(str(price or 0))
            if value >= 1:
                valuation = f" (about ${short_amount(value)} at the time)"
                links.append(("Historical USD", price_url(ids, when)))
        text = (f"On {when:%d %b %Y}, the same treasury burned "
                f"{short_amount(previous)} {token}{valuation}.")
        if abs(change) >= 20:
            if current >= 2 * previous:
                text += f" This burn was {current / previous:.1f}× as large."
            elif current * 100 < previous:
                text += " This burn was less than 1% of that amount."
            else:
                direction = "larger" if change > 0 else "smaller"
                text += f" This burn was {abs(change):.1f}% {direction} by token count."
        return text, tuple(links)
    except (ServiceError, KeyError, TypeError, ValueError, ArithmeticError, AttributeError, OSError):
        logging.warning("Could not verify an earlier treasury burn for %s", token)
        return "", ()
