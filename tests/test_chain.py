import base64
import datetime as dt
import unittest
from unittest.mock import patch

from newsbot.chain import DAY, ChainThresholds, Series, chain_events, latest_snapshot
from newsbot.chain_sources import (
    FEATURE_OWNER, SYSTEM_OWNER, activation_event, application_revenue, epoch_daily, ethereum_burn,
    ethereum_supply, feature_slot, l2_series, reviewed_events, simd_status, solana_components,
)
from newsbot.exchange_publisher import chain_stories

DATE = dt.date(2026, 12, 22)
NOW = dt.datetime(2026, 12, 23, 18, tzinfo=dt.UTC)
SOURCE = (("Public data", "https://data.example/chain"),)


def series(before, after, unit="USD", latest=None):
    values = {DATE - index * DAY: (before if index >= 30 else after) for index in range(63)}
    for index in range(7, 14):
        values[DATE - index * DAY] = before
    if latest is not None:
        for index, value in enumerate(latest):
            values[DATE - index * DAY] = value
    return Series(values, SOURCE, unit)


def account(slot, owner=FEATURE_OWNER):
    raw = bytes(9) if slot is None else b"\x01" + slot.to_bytes(8, "little")
    return {"owner": owner, "executable": False, "data": [base64.b64encode(raw).decode(), "base64"]}


class EventTests(unittest.TestCase):
    def test_sustained_rev_change_qualifies_and_daily_spike_does_not(self):
        [event] = chain_events({"Solana": {"rev": series(100, 145, "SOL")}}, {}, DATE, ChainThresholds())
        self.assertIn("real economic value rises", event.title)
        self.assertIn("3,000.00 → 4,035.00 SOL", event.summary)
        spike = series(100, 100, "SOL", [1_100, 101, 101, 101, 101, 101, 101])
        self.assertEqual(chain_events({"Solana": {"rev": spike}}, {}, DATE, ChainThresholds()), [])

    def test_chain_share_uses_the_sector_denominator_and_rejects_gaps(self):
        sol = series(10, 20)
        total = series(100, 100)
        [event] = chain_events({"Solana": {"dex_volume": sol}}, {"dex_volume": total},
                               DATE, ChainThresholds())
        self.assertIn("10.00% → 17.67%", event.summary)
        self.assertEqual(chain_events({"Solana": {"dex_volume": sol}}, {"dex_volume": series(100, 200)},
                                      DATE, ChainThresholds()), [])
        del sol.values[DATE - 17 * DAY]
        self.assertEqual(chain_events({"Solana": {"dex_volume": sol}}, {"dex_volume": total},
                                      DATE, ChainThresholds()), [])

    def test_l2_activity_cannot_trigger_an_ethereum_fee_capture_alert(self):
        rows = {"Base": {"transactions": series(100, 200, "transactions")}}
        self.assertEqual(chain_events(rows, {}, DATE, ChainThresholds()), [])
        rows["Base"]["l1_rent"] = series(1, 3, "ETH")
        [event] = chain_events(rows, {}, DATE, ChainThresholds())
        self.assertIn("settlement payments to Ethereum L1", event.title)
        self.assertIn("Tracked L2 transactions changed", event.summary)

    def test_annualized_net_growth_allows_negative_days(self):
        rows = {"Ethereum": {"net_supply": series(8, -8, "ETH"),
                             "total_supply": Series({DATE - i * DAY: 1_000_000 for i in range(64)},
                                                    SOURCE, "ETH")}}
        [event] = chain_events(rows, {}, DATE, ChainThresholds())
        self.assertIn("net supply growth falls", event.title)
        self.assertIn("0.29% → -0.16%", event.summary)


class SourceTests(unittest.TestCase):
    def test_simd_requires_both_finalized_gates_and_rpcs_to_agree(self):
        fund_only = {"owner": SYSTEM_OWNER, "executable": False, "data": ["", "base64"]}
        self.assertIsNone(feature_slot(fund_only))
        self.assertIsNone(feature_slot(account(None)))
        inactive = {"context": {"slot": 100}, "value": [fund_only, fund_only]}
        self.assertIsNone(simd_status([inactive, inactive]))
        active = {"context": {"slot": 100}, "value": [account(90), account(80)]}
        self.assertEqual(simd_status([active, active]), 90)
        for conflicting in (inactive, dict(active, value=[account(91), account(80)]),
                            dict(active, value=[account(90), account(91)]),
                            dict(active, context={"slot": 89})):
            with self.assertRaises(ValueError):
                simd_status([active, conflicting])
        event = activation_event(90, NOW - DAY, NOW)
        self.assertIn("15% to 30%", event.summary)
        self.assertIsNone(activation_event(90, NOW + DAY, NOW))
        self.assertIsNone(activation_event(90, NOW - 8 * DAY, NOW))

    def test_sol_epoch_accounting_requires_complete_finalized_coverage(self):
        start = dt.datetime.combine(DATE, dt.time())
        row = dict(epoch_start_time=start - DAY / 2, epoch_end_time=start + DAY / 2,
                   total_inflation_sol=100, staking_inflation_sol=80, voting_inflation_sol=20,
                   is_projected=False)
        next_epoch = dict(row, epoch_start_time=start + DAY / 2, epoch_end_time=start + DAY * 1.5)
        self.assertEqual(epoch_daily([row, next_epoch], DATE)[DATE], (100, 80, 20))
        self.assertEqual(epoch_daily([row, dict(next_epoch, is_projected=True)], DATE), {})

    def test_sol_rev_components_do_not_double_count_net_or_gross_tips(self):
        parts = dict(base_fees_total=10, priority_fees=20, tips_jito=5, tips_other_inclusion=7, tips_rakurai=3)
        data = {"metric_id": "rev_breakdown", "scope": "network", "dates": [DATE.isoformat()],
                "chart_series": [{"name": key, "data": [value]} for key, value in parts.items()]}
        rows = solana_components(data, DATE)
        self.assertEqual(rows["chain_fees"].values[DATE], 30)
        self.assertEqual(rows["mev_tips"].values[DATE], 15)
        self.assertEqual(rows["fees_plus_tips"].values[DATE], 45)

    def test_ethereum_supply_excludes_partial_day_and_burn_splits_blob_fees(self):
        data = {"since_merge": [{"timestamp": "2026-12-23T00:00:00Z", "supply": 100},
                                {"timestamp": "2026-12-23T01:00:00Z", "supply": 999}]}
        self.assertEqual(ethereum_supply(data, DATE).values, {DATE: 100})
        ledger = {"schema": "ethwatch.node.burn/1", "head": {"timestamp": NOW.isoformat()},
                  "days": [{"day": DATE.isoformat(), "complete": True, "burnEth": 10, "blobBurnEth": 3},
                           {"day": "2026-12-23", "complete": False, "burnEth": 40, "blobBurnEth": 2}]}
        captured = ethereum_burn(ledger, DATE, NOW)
        self.assertEqual(captured["burn"].values, {DATE: 10})
        self.assertEqual(captured["execution_base_fee_burn"].values, {DATE: 7})
        self.assertEqual(captured["blob_fee_burn"].values, {DATE: 3})

    def test_l2_user_fees_remain_separate_from_eth_rent_and_app_revenue(self):
        timestamp = int(dt.datetime.combine(DATE, dt.time(), dt.UTC).timestamp())
        daily = {"types": ["unix", "usd", "eth"], "data": [[1000 * timestamp, 20, 0.01]]}
        rent = {"details": {"timeseries": {"daily": daily}}}
        fundamentals = [{"origin_key": "base", "date": DATE.isoformat(), "metric_key": key, "value": value}
                        for key, value in {"fees_paid_usd": 500, "rent_paid_usd": 20}.items()]
        rows = l2_series({"Base": "base"}, fundamentals, {"Base": rent}, DATE)
        snap = latest_snapshot(rows, {}, {"Base": "Ethereum L2"}, DATE)
        metrics = snap["Base"]["metrics"]
        self.assertEqual(metrics["chain_fees"]["value"], 500)
        self.assertEqual(metrics["l1_rent"]["value"], 0.01)
        overview = {"protocols": [{"slug": "ethereum", "category": "Chain"}],
                    "totalDataChart": [[timestamp, 100]]}
        chain = {"totalDataChart": [[timestamp, 20]]}
        self.assertEqual(application_revenue(overview, chain, "ethereum", DATE).values, {DATE: 80})

    def test_reviewed_evidence_requires_confirmation_and_cannot_override_simd(self):
        row = {"venue": "solana", "kind": "upgrade", "id": "test", "date": DATE.isoformat(),
               "title": "SIMD-0550 activates", "summary": "A proposal passed", "sources": [list(SOURCE[0])]}
        self.assertEqual(reviewed_events([dict(row, confirmed=True)], ChainThresholds()), [])
        self.assertEqual(reviewed_events([dict(row, title="Another proposal")], ChainThresholds()), [])

    @patch("newsbot.exchange_publisher.persist")
    @patch("newsbot.exchange_publisher.gemini")
    @patch("newsbot.exchange_publisher.chain_snapshot_and_events", return_value=({"date": DATE.isoformat()}, []))
    def test_chain_dry_run_writes_nothing_and_scores_no_routine_report(self, collect, model, persist):
        state = {"posts": []}
        self.assertEqual(chain_stories("history.json", state, NOW, True, lambda: "key", "model"), [])
        self.assertEqual(state, {"posts": []})
        collect.assert_called_once_with(NOW, [])
        model.assert_not_called()
        persist.assert_not_called()
