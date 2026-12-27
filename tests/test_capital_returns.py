import datetime as dt
import unittest
from decimal import Decimal
from unittest.mock import patch

from newsbot.capital_returns import (
    SPARK_BURN, SPARK_TOKEN, SPARK_TREASURY, TRANSFER, ZERO, evm_execution, extract_official_events,
    official_record, sol_balance_change, spark_treasury_burn, supports_amount, verified_event,
)
from newsbot.exchange import already_reported, token_events, Thresholds

NOW = dt.datetime(2026, 12, 23, 18, tzinfo=dt.UTC)
DAY = NOW.date()
URL = "https://governance.aave.com/t/buyback/123"
QUOTE = ("The DAO approved the buyback using protocol revenue, with a budget of $1 million per week. "
         "Purchased tokens will be retained in the treasury.")
PAYER = "0x" + "1" * 40
PAYEE = "0x" + "2" * 40
BUYER = "0x" + "3" * 40
MARKET = "0x" + "4" * 40
ASSET = "0x" + "5" * 40
PAYMENT = "0x" + "6" * 40
TX = "0x" + "a" * 64
BLOCK_HASH = "0x" + "b" * 64
PROOF = dict(chain="ethereum", tx=TX, payer=PAYER, payee=PAYEE, buyer=BUYER,
             asset_from=MARKET, asset=ASSET, payment_token=PAYMENT)
RECORD = dict(token="AAVE", program_id="dao-2026", kind="new_buyback", stage="approved",
              date=DAY.isoformat(), official_url=URL, official_quote=QUOTE,
              funding_source="protocol revenue", disposition="retained", budget_usd=1_000_000,
              budget_period="per week")
QUOTE_DATA = {"aave": {"symbol": "aave", "market_cap": 100_000_000, "current_price": 100,
                       "last_updated": NOW.isoformat()}}


def transfer(token, sender, receiver, amount):
    return {"address": token, "topics": [TRANSFER, "0x" + "0" * 24 + sender[2:],
                                         "0x" + "0" * 24 + receiver[2:]],
            "data": f"0x{amount:064x}"}


class CapitalReturnsTests(unittest.TestCase):
    @patch("newsbot.capital_returns.get_json")
    def test_official_verification_rejects_proposals_and_unrecognized_domains(self, get):
        get.return_value = {"post_stream": {"posts": [{"cooked": f"<p>{QUOTE}</p>"}]}}
        self.assertEqual(official_record(RECORD, "AAVE")[:2], (URL, QUOTE))
        with self.assertRaises(ValueError):
            official_record(dict(RECORD, official_url="https://aave.example/t/example/123"), "AAVE")
        for language in (
            "If the DAO proposal is approved, the buyback will be funded by protocol revenue.",
            "The buyback using protocol revenue was not approved by the community.",
        ):
            with self.assertRaises(ValueError):
                official_record(dict(RECORD, official_quote=language), "AAVE")

    def test_quote_supports_units_and_scaled_amounts(self):
        self.assertTrue(supports_amount(QUOTE, 1_000_000, "USD"))
        self.assertTrue(supports_amount("from 10% to 20 percent", 20, "%"))
        self.assertFalse(supports_amount("from 10% to 20 percent", 20, "USD"))
        self.assertFalse(supports_amount("from 10 to 20 percent", 10, "%"))

    @patch("newsbot.capital_returns.official_record", return_value=(URL, QUOTE, QUOTE))
    def test_approval_is_distinct_from_proposal_and_purchase(self, official):
        self.assertIsNone(verified_event(dict(RECORD, stage="proposal"), NOW, QUOTE_DATA, 5))
        official.assert_not_called()
        event = verified_event(RECORD, NOW, QUOTE_DATA, 5)
        self.assertIn("approved", event.title)
        self.assertIn("$1,000,000 per week", event.summary)
        self.assertIn("1% of market cap", event.summary)
        self.assertIn("Planned disposition: Retained by treasury", event.summary)
        self.assertNotIn("Bought", event.summary)
        self.assertIsNone(verified_event(dict(RECORD, stage="executed"), NOW, QUOTE_DATA, 5))

    @patch("newsbot.capital_returns.official_record")
    def test_material_allocation_and_resumption_use_the_official_record(self, official):
        text = "The DAO approved a revenue allocation from 10% to 20% of protocol revenue to the Safety Reserve."
        official.return_value = (URL, text, text)
        allocation = dict(RECORD, kind="revenue_allocation", budget_usd=None,
                          previous_pct=10, new_pct=20, recipient_label="Safety Reserve")
        self.assertIn("10% → 20%", verified_event(allocation, NOW, QUOTE_DATA, 5).summary)
        self.assertIsNone(verified_event(dict(allocation, new_pct=12), NOW, QUOTE_DATA, 5))
        text = "The DAO approved resuming the paused buyback funded from protocol revenue."
        official.return_value = (URL, text, text)
        resumed = dict(RECORD, kind="resumed_buyback", paused_since="2026-12-01", budget_usd=None)
        self.assertIn("resumption approved", verified_event(resumed, NOW, QUOTE_DATA, 5).title)

    @patch("newsbot.capital_returns.evm_execution")
    @patch("newsbot.capital_returns.official_record")
    def test_execution_is_a_unique_milestone_and_reports_observed_amount(self, official, verify):
        text = "The DAO approved the buyback using protocol revenue and executed the first purchase."
        official.return_value = (URL, text, f"{text} {PAYER} {BUYER} {ASSET} {PAYMENT}")
        verify.return_value = (NOW, Decimal("20000"), Decimal("200"), "https://etherscan.io/tx/first")
        row = dict(RECORD, stage="executed", disposition="burned", first_execution=True,
                   execution=PROOF, funding_symbol="USDC", budget_usd=None)
        event = verified_event(row, NOW, QUOTE_DATA, 5)
        self.assertIn("first execution confirmed", event.title)
        self.assertIn("20,000 USDC", event.summary)
        self.assertIn("Bought 200 AAVE", event.summary)
        self.assertIn("Burned", event.summary)
        self.assertIn("0.02% of market cap", event.summary)
        self.assertTrue(already_reported(event, [{"event_key": event.key, "event_date": event.date}]))
        self.assertFalse(already_reported(event, [{"event_key": event.key.replace("executed", "approved"),
                                                  "event_date": event.date}]))

    @patch("newsbot.capital_returns.token_decimal", side_effect=lambda _, token, amount: Decimal(amount))
    @patch("newsbot.capital_returns.rpc")
    def test_finalized_receipt_must_prove_payment_and_disposition(self, rpc, decimals):
        block = {"hash": BLOCK_HASH, "number": "0x10", "timestamp": hex(int(NOW.timestamp()))}
        receipt = {"status": "0x1", "transactionHash": TX, "blockHash": BLOCK_HASH, "blockNumber": "0x10",
                   "logs": [transfer(PAYMENT, PAYER, PAYEE, 30), transfer(ASSET, MARKET, BUYER, 20),
                            transfer(ASSET, BUYER, ZERO, 20)]}
        rpc.side_effect = [receipt, block, {"number": "0x20"}, block]
        self.assertEqual(evm_execution(PROOF, "new_buyback", "burned")[:3], (NOW, 30, 20))
        rpc.side_effect = [receipt, block, {"number": "0x20"}, block]
        with self.assertRaises(ValueError):
            evm_execution(PROOF, "new_buyback", "retained")
        rpc.side_effect = [receipt, block, {"number": "0x0f"}]
        with self.assertRaises(ValueError):
            evm_execution(PROOF, "new_buyback", "burned")

    def test_solana_balance_sums_token_accounts_by_owner_and_mint(self):
        def entry(owner, mint, amount):
            return {"owner": owner, "mint": mint, "uiTokenAmount": {"amount": amount, "decimals": 1}}
        meta = {"preTokenBalances": [entry("treasury", "asset", "100")],
                "postTokenBalances": [entry("treasury", "asset", "100"), entry("treasury", "asset", "40"),
                                      entry("other", "asset", "30"), entry("treasury", "other", "200")]}
        self.assertEqual(sol_balance_change(meta, "asset", "treasury"), 4)

    def test_generic_exchange_evidence_does_not_bypass_buyback_verification(self):
        generic = {"kind": "buybacks", "venue": "aave", "id": "test", "date": DAY.isoformat(),
                   "title": "AAVE buyback resumed", "summary": "Treasury bought some tokens."}
        self.assertEqual(token_events([generic], {}, Thresholds()), [])

    @patch("newsbot.capital_returns.token_decimal", return_value=SPARK_BURN)
    @patch("newsbot.capital_returns.finalized_receipt")
    @patch("newsbot.capital_returns.public_record")
    def test_spark_treasury_burn_is_one_verified_event(self, public, receipt, decimal):
        time = dt.datetime(2026, 12, 25, 17, 16, 35, tzinfo=dt.UTC)
        public.side_effect = [("", "Spark proxy spell"),
                              (f"{SPARK_BURN} SPK from 10,000,000,000 supply. "
                               "Split between burning (30%) and stSPK staking rewards (70%).",
                               f"{SPARK_TOKEN} {SPARK_TREASURY}")]
        log = dict(transfer(SPARK_TOKEN, SPARK_TREASURY, ZERO, int(SPARK_BURN * 10**18)),
                   logIndex="0x369", removed=False)
        receipt.return_value = ({"timestamp": hex(int(time.timestamp())), "number": hex(26708801)}, {"logs": [log]})
        event = spark_treasury_burn(time + dt.timedelta(days=2))
        self.assertIn("2.04% of the 10B genesis supply", event.summary)
        self.assertIn("previously repurchased", event.summary)
        self.assertTrue(already_reported(event, [{"event_key": event.key, "event_date": event.date}]))

    def test_discovered_approval_uses_primary_identity_and_visible_date(self):
        primary = {"official_url": URL, "token": "AAVE", "text": f"{QUOTE} December 23, 2026"}
        extracted = dict(RECORD, document=0, official_url="https://untrusted.example/", token="FAKE",
                         official_quote=f"AAVE. {QUOTE}")
        [verified] = extract_official_events([primary], lambda _: {"records": [dict(extracted)]})
        self.assertEqual((verified["official_url"], verified["token"]), (URL, "AAVE"))
        self.assertEqual(extract_official_events([primary], lambda _: {"records": [
            dict(extracted, date="2026-12-24"),
        ]}), [])
