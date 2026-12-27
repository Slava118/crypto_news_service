import datetime as dt
import unittest
from dataclasses import replace
from decimal import Decimal
from unittest.mock import patch

from newsbot.capital_returns import SPARK_TOKEN, SPARK_TREASURY, SPARK_TX, TRANSFER, burn_reference
from newsbot.exchange import Event
from newsbot.exchange_publisher import as_story
from newsbot.http import ServiceError
from newsbot.market_context import with_context
from newsbot.telegram import Telegram

AT = dt.datetime(2026, 12, 25, 17, 16, 35, tzinfo=dt.UTC)
BURN = Event("capital-return:SPK:saep-27:treasury_burn:executed", "2026-12-25",
             "Spark treasury burn", "Treasury holdings retired.", [["Decision", "https://spark.fi"]],
             3, ["onchain", "corporate"], executed_at=AT.isoformat())


def preview(event=BURN, hours=25):
    story = as_story(event, 8)
    post = with_context(story, event, AT + dt.timedelta(hours=hours))
    assert story.record(1, event.date) == post.record(1, event.date)
    return Telegram.message(post)


class MarketContextTests(unittest.TestCase):
    @patch("newsbot.market_context.quotes_at")
    @patch("newsbot.burn_history.token_decimal", return_value=Decimal("100000000"))
    @patch("newsbot.burn_history.finalized_receipt")
    @patch("newsbot.burn_history.get_json")
    def test_comparison_requires_matching_finalized_burn(self, index, receipt, decimals, quotes):
        earlier = AT - dt.timedelta(days=180)
        old_tx = "0x" + "1" * 64
        topics = [TRANSFER, "0x" + SPARK_TREASURY[2:].zfill(64), "0x" + "0" * 64]
        old = dict(address=SPARK_TOKEN, topics=topics, data=f"0x{10**26:064x}",
                   transactionHash=old_tx, blockNumber="0x1", transactionIndex="0x0")
        current = dict(old, transactionHash=SPARK_TX, blockNumber="0x2")
        event = replace(BURN, burn=burn_reference("ethereum", SPARK_TOKEN, SPARK_TREASURY,
                                                 SPARK_TX, 200000000))
        index.return_value = {"status": "1", "result": [old]}
        self.assertNotIn("Burn history", preview(event, hours=0))
        receipt.assert_not_called()
        index.return_value["result"].append(current)
        receipt.return_value = ({"timestamp": hex(int(earlier.timestamp()))}, {"logs": [old]})
        quotes.return_value = {"SPK": 0.02}
        text = preview(event, hours=0)
        self.assertIn("$2.00M at the time", text)
        self.assertIn("2.0×", text)
        self.assertIn(old_tx, text)
        quotes.assert_called_once_with({"SPK": "spark-2"}, earlier)
        quotes.return_value = {}
        text = preview(event, hours=0)
        self.assertIn("100.00M SPK", text)
        self.assertNotIn("Historical USD", text)
        receipt.return_value[1]["logs"] = [dict(old, removed=True)]
        self.assertNotIn("Burn history", preview(event, hours=0))
        receipt.side_effect = ServiceError("unavailable")
        self.assertNotIn("Burn history", preview(event, hours=0))

    @patch("newsbot.market_context.get_json")
    def test_matched_peers_and_quiet_first_hour(self, fetch):
        def prices(url, service):
            stamp = int(url.split("/")[5])
            elapsed = stamp - int(AT.timestamp())
            price = {-300: 100, 3600: 100.1, 86400: 98}[elapsed]
            return {"coins": {
                "coingecko:spark-2": dict(symbol="SPK", price=price, timestamp=stamp, confidence=1),
                "coingecko:aave": dict(symbol="AAVE", price=100, timestamp=stamp, confidence=1),
                "coingecko:morpho": dict(symbol="MORPHO", price=100, timestamp=stamp-600, confidence=1),
            }}

        fetch.side_effect = prices
        text = preview()
        for term in ("1h +0.10%", "24h -2.00%", "AAVE +0.00%", "muted first hour",
                     "What is Spark?", "#burn", "DefiLlama"):
            self.assertIn(term, text)
        self.assertNotIn("MORPHO", text)
        quiet = preview(hours=2)
        self.assertNotIn("#burn", quiet)
        self.assertNotIn("24h", quiet)

    @patch("newsbot.market_context.get_json")
    def test_no_fabricated_move(self, fetch):
        self.assertNotIn("Market reaction", preview(hours=0))
        fetch.assert_not_called()
        fetch.side_effect = ServiceError("unavailable")
        self.assertNotIn("Market reaction", preview())
        fetch.side_effect = None
        fetch.return_value = {"coins": {"coingecko:spark-2": {"symbol": "OTHER", "price": 1}}}
        self.assertNotIn("DefiLlama", preview())

    @patch("newsbot.market_context.quotes_at", return_value={"AAVE": 100})
    def test_expectations_require_matching_earlier_approval(self, quotes):
        buy = replace(BURN, key="capital-return:AAVE:p:new_buyback:executed")
        self.assertNotIn("priced in", preview(buy))
        post = {"event_key": "capital-return:AAVE:p:new_buyback:approved", "event_date": "2026-12-20"}
        story = with_context(as_story(buy, 8), buy, AT + dt.timedelta(hours=3), [post])
        self.assertIn("may have priced in", Telegram.message(story))

    @patch("newsbot.market_context.quotes_at", return_value={"AAVE": 100})
    def test_date_only_decision(self, quotes):
        approval = replace(BURN, key="capital-return:AAVE:p:new_buyback:approved", executed_at="")
        text = preview(approval)
        self.assertIn("decision day", text)
        self.assertNotIn("Market reaction", text)
        self.assertNotIn("#buyback", text)
        self.assertIn("#onchain #corporate", text)
