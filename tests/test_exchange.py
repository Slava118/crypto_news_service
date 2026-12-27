import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from newsbot.exchange import Event, Thresholds, already_reported, evidence, market_events, parse_market, token_events
from newsbot.exchange_publisher import exchange_stories, score_events
from newsbot.http import ServiceError


TODAY = dt.date(2026, 12, 23)
NOW = dt.datetime(2026, 12, 23, 18, tzinfo=dt.UTC)
SOURCES = [["Schedule", "https://foundation.example/vesting"],
           ["Actual outcome", "https://explorer.example/tx/unlock"]]


def snapshot(before=10, after=16, prior_week=10, week=16, lifetime=99):
    return {
        "date": "2026-12-22",
        "total": dict(day=100, month=100, prior_month=100, week=100, prior_week=100),
        "venues": {"emerging": {
            "name": "Emerging Exchange", "lifetime": lifetime,
            "volume": dict(day=40, month=after, prior_month=before, week=week, prior_week=prior_week),
        }},
    }


class ExchangeTests(unittest.TestCase):
    def test_substantial_change_and_relative_threshold(self):
        [absolute] = market_events("perps", snapshot(), Thresholds())
        self.assertIn("10.00% → 16.00% (+6.00 pp)", absolute.summary)
        self.assertIn("perp DEX", absolute.title)
        [relative] = market_events("spot", snapshot(2, 3, 2, 3), Thresholds())
        self.assertIn("2.00% → 3.00%", relative.summary)
        self.assertEqual(market_events("spot", snapshot(1, 1.8, 1, 1.8), Thresholds()), [])

    def test_daily_spike_and_unconfirmed_week_do_not_qualify(self):
        self.assertEqual(market_events("spot", snapshot(10, 11, 10, 14), Thresholds()), [])
        self.assertEqual(market_events("perps", snapshot(10, 16, 10, 9), Thresholds()), [])

    def test_material_entrant_needs_evidence_of_no_prior_activity(self):
        [event] = market_events("perps", snapshot(None, 3, None, 3, lifetime=3), Thresholds())
        self.assertIn("enters", event.title)
        self.assertEqual(market_events("perps", snapshot(None, 3, None, 3), Thresholds()), [])
        self.assertEqual(market_events("perps", snapshot(10, 16, 8, None), Thresholds()), [])

    def test_rank_change_and_shrinking_peers(self):
        market = snapshot(1.9, 3, 1.9, 3)
        for i, (before, after) in enumerate([(4, 4), (2.9, 2), (2.5, 2)]):
            market["venues"][f"peer-{i}"] = {"name": f"Peer {i}", "lifetime": 99,
                "volume": dict(day=1, month=after, prior_month=before, week=after, prior_week=before)}
        [event] = market_events("spot", market, Thresholds())
        self.assertIn("Rank #4 → #2", event.summary)
        self.assertIn("Peer volume fell", event.summary)

    def test_actual_unlock_and_same_period_buybacks_are_distinct(self):
        outcome = {"venue": "hyperliquid", "kind": "unlock", "id": "dec-release", "date": "2026-12-22",
                   "symbol": "HYPE", "scheduled": 1000, "circulating_supply_before": 50_000,
                   "sources": SOURCES, "new_supply": 650, "buybacks": 80}
        self.assertEqual(token_events([outcome], {}, Thresholds()), [])
        [event] = token_events([dict(outcome, actual=650)], {}, Thresholds())
        self.assertIn("Scheduled 1,000.00 HYPE, released 650.00", event.summary)
        self.assertIn("buybacks were 80.00", event.summary)
        self.assertIn("Sales are unverified", event.summary)
        self.assertEqual(event.sentiment, 3)

    def test_evidence_requires_a_fresh_outcome_with_separate_sources(self):
        record = {"venue": "hyperliquid", "kind": "unlock", "id": "dec-release",
                  "date": "2026-12-22", "sources": SOURCES}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "evidence.json"
            path.write_text(json.dumps([record, dict(record, date="2026-12-01")]))
            self.assertEqual(evidence(path, TODAY), [record])
            path.write_text(json.dumps([dict(record, sources=[
                SOURCES[0], ["Outcome", "https://data.foundation.example/tx"],
            ])]))
            with self.assertRaises(ServiceError):
                evidence(path, TODAY)

    def test_deduplication_uses_event_identity_and_cooldown(self):
        [event] = market_events("spot", snapshot(), Thresholds())
        self.assertTrue(already_reported(event, [{"event_key": event.key, "event_date": "2026-12-21"}]))
        self.assertFalse(already_reported(event, [{"event_key": event.key, "event_date": "2026-11-21"}]))
        self.assertFalse(already_reported(event, [{"event_key": event.key.replace("spot", "perps"),
                                                   "event_date": event.date}]))

    def test_stale_incomplete_and_inconsistent_market_data_are_rejected(self):
        one_day = dt.timedelta(days=1)
        clock = int(NOW.timestamp())
        series = [[int(dt.datetime.combine(TODAY - offset * one_day, dt.time(), dt.UTC).timestamp()) * 1000,
                   100] for offset in range(60, 0, -1)]
        row = dict(slug="sample", name="Sample", totalLastFullDay=100, total7d=700,
                   total14dto7d=700, total30d=3000, total60dto30d=3000)
        chart = {"dimensions": ["timestamp", "DEX Volume"], "source": series}
        page = {"chain": "All", "pageClockSec": clock, "protocols": [row], "chartData": {"data": chart}}

        def raw(data):
            payload = {"props": {"pageProps": data}}
            return ('<script id="__NEXT_DATA__" type="application/json">'
                    + json.dumps(payload) + "</script>").encode()

        self.assertEqual(parse_market(raw(page), "spot", TODAY)["date"], "2026-12-22")
        for invalid in (dict(page, pageClockSec=clock - 86_400),
                        dict(page, chartData={"data": dict(chart, source=series[:-1])}),
                        dict(page, protocols=[dict(row, total30d=4000)])):
            with self.assertRaises(ServiceError):
                parse_market(raw(invalid), "spot", TODAY)

    @patch("newsbot.exchange_publisher.gemini")
    def test_empty_batch_never_calls_gemini(self, gemini):
        self.assertEqual(score_events([], "placeholder", "test"), [])
        gemini.assert_not_called()

    @patch("newsbot.exchange_publisher.gemini")
    def test_all_structural_events_at_threshold_are_retained(self, gemini):
        events = [Event(f"test:{i}", "2026-12-22", f"Event {i}", "Verified event", SOURCES, 3, ["onchain"])
                  for i in range(7)]
        gemini.return_value = {"stories": [{"id": i, "score": 8 if i < 6 else 7} for i in range(7)]}
        scores = score_events(events, "placeholder", "test")
        self.assertEqual([row["key"] for row in scores], [event.key for event in events[:6]])

    @patch("newsbot.exchange_publisher.persist")
    @patch("newsbot.exchange_publisher.snapshot_and_events")
    @patch("newsbot.exchange_publisher.gemini")
    def test_daily_snapshot_reused_and_dry_run_does_not_persist(self, gemini, collect, save):
        [event] = market_events("spot", snapshot(), Thresholds())
        collect.return_value = ({"markets": {"spot": {}, "perps": {}}}, [event])
        gemini.return_value = {"stories": [{"id": 0, "score": 8}]}
        state = {"posts": []}
        key = lambda: "placeholder"
        [preview] = exchange_stories("history.json", state, NOW, True, key, "test")
        self.assertEqual(preview.event_key, event.key)
        self.assertEqual(state, {"posts": []})
        save.assert_not_called()
        collect.reset_mock()
        gemini.reset_mock()
        [story] = exchange_stories("history.json", state, NOW, False, key, "test")
        self.assertEqual(story.event_date, event.date)
        self.assertEqual(save.call_count, 2)
        state["posts"].append(story.record(1, "2026-12-23"))
        self.assertEqual(exchange_stories("history.json", state, NOW, False, key, "test"), [])
        collect.assert_called_once()
        gemini.assert_called_once()
