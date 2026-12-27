import datetime as dt
import unittest
from dataclasses import replace
from unittest.mock import patch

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
