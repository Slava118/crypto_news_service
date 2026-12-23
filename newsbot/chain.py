"""Material changes in blockchain economics, measured over completed UTC days."""

import datetime as dt
import json
from dataclasses import dataclass
from statistics import median

from .exchange import Event, money, number
from .http import ServiceError

DAY = dt.timedelta(days=1)
CHAIN_LABELS = {
    "Ethereum": "Ethereum L1", "Solana": "Solana", "BSC": "BNB Chain",
    "Tron": "Tron", "Sui": "Sui", "Monad": "Monad",
}


@dataclass(frozen=True)
class ChainThresholds:
    rev_pct: float = 25
    share_points: float = 5
    net_inflation_points: float = 0.25
    burn_pct: float = 50
    min_burn_supply_points: float = 0.02
    confirmation_days: int = 3
    application_revenue_pct: float = 35
    minimum_revenue_usd: float = 1_000_000
    rent_pct: float = 50
    minimum_rent_eth: float = 30
    unlock_deviation: float = 10
    unlock_supply_share: float = 0.25

    @classmethod
    def from_json(cls, raw):
        try:
            config = cls(**json.loads(raw))
            if any(number(value) is None or value <= 0 for value in vars(config).values()):
                raise ValueError
            days = config.confirmation_days
            if type(days) is not int or not 2 <= days <= 7:
                raise ValueError
            return config
        except (TypeError, ValueError):
            raise ServiceError("Invalid CHAIN_THRESHOLDS configuration") from None


@dataclass(frozen=True)
class Series:
    values: dict
    sources: tuple
    unit: str


def ratio(numerator, denominator, unit, multiplier=100):
    values = {day: multiplier * value / denominator.values[day] for day, value in numerator.values.items()
              if denominator.values.get(day, 0) > 0}
    return Series(values, numerator.sources, unit)


def window(series, date, days, lag=0):
    try:
        return [series.values[date - index * DAY] for index in range(lag, lag + days)]
    except KeyError:
        return None


def confirmed_change(series, date, days, denominator=None, scale=1):
    """Return prior and current 30-day values with directional confirmation."""
    current, previous = window(series, date, 30), window(series, date, 30, 30)
    if current is None or previous is None:
        return None
    if denominator is None:
        base, recent = sum(previous) * scale, sum(current) * scale
        daily = series
        confirmation_floor = abs(recent - base) / (30 * scale) * 0.2
    else:
        current_total, previous_total = window(denominator, date, 30), window(denominator, date, 30, 30)
        if not current_total or not previous_total or min(current_total + previous_total) <= 0:
            return None
        if any(value > total * 1.01 for value, total in zip(current + previous, current_total + previous_total)):
            return None
        base, recent = 100 * sum(previous) / sum(previous_total), 100 * sum(current) / sum(current_total)
        daily = ratio(series, denominator, "%")
        confirmation_floor = abs(recent - base) * 0.2
    direction = 1 if recent > base else -1
    week, prior_week = window(daily, date, 7), window(daily, date, 7, 7)
    if not week or not prior_week or (median(week) - median(prior_week)) * direction <= confirmation_floor:
        return None
    baseline = median(prior_week)
    if any((value - baseline) * direction <= confirmation_floor for value in week[:days]):
        return None
    return base, recent


def relative_change(before, after):
    return abs(after - before) / before * 100 if before > 0 else 0


def comparison_text(before, after, unit):
    if unit == "%":
        return f"{before:.2f}% → {after:.2f}% ({after - before:+.2f} pp)"
    if unit == "USD":
        return f"{money(before)} → {money(after)}"
    return f"{before:,.2f} → {after:,.2f} {unit}"


def make_event(chain, metric, label, date, series, before, after, detail, points=False):
    direction = "rises" if after > before else "falls"
    name = CHAIN_LABELS.get(chain, chain)
    unit = "%" if points else series.unit
    summary = (f"Through {date} UTC, trailing vs. prior 30 days: "
               f"{comparison_text(before, after, unit)}. The latest week confirms the direction. {detail}")
    return Event(f"chain:{chain}:{metric}:{direction}", date.isoformat(),
                 f"{name} {label} {direction}", summary, [list(source) for source in series.sources[:2]],
                 3, ["onchain", "flows"], 30)


def chain_events(chains, totals, date, thresholds):
    events = []
    for chain, rows in chains.items():
        for key, label in (("dex_volume", "spot DEX share"),
                           ("stablecoins", "USD stablecoin supply share"),
                           ("tvl", "DeFi TVL share")):
            if key not in rows or key not in totals:
                continue
            values = confirmed_change(rows[key], date, thresholds.confirmation_days, totals[key])
            if values is None or abs(values[1] - values[0]) < thresholds.share_points:
                continue
            events.append(make_event(
                chain, key, label, date, rows[key], *values,
                "The change alters the chain's share of measured activity. Token-holder value depends on how that activity pays fees.",
                points=True,
            ))
        metrics = (
            ("rev", "real economic value", thresholds.rev_pct, 0,
             "REV measures reported network fees plus tips. Validator income and holder value depend on how those payments are distributed."),
            ("app_revenue", "application revenue", thresholds.application_revenue_pct, thresholds.minimum_revenue_usd,
             "These proceeds accrue to applications. Chain fees and token-holder distributions are measured separately."),
            ("l1_rent", "settlement payments to Ethereum L1", thresholds.rent_pct, thresholds.minimum_rent_eth,
             "These are payments for settlement and data availability on Ethereum L1. They include fees that may go to validators and fees that are burned."),
        )
        for key, label, threshold, minimum, detail in metrics:
            if key not in rows:
                continue
            values = confirmed_change(rows[key], date, thresholds.confirmation_days)
            if values is None or max(values) < minimum or relative_change(*values) < threshold:
                continue
            if key == "l1_rent" and "transactions" in rows:
                adoption = confirmed_change(rows["transactions"], date, thresholds.confirmation_days)
                if adoption and adoption[0] > 0:
                    detail += f" Tracked L2 transactions changed {(adoption[1] / adoption[0] - 1) * 100:+.1f}%."
            events.append(make_event(chain, key, label, date, rows[key], *values, detail))
        if "net_supply" in rows and "total_supply" in rows:
            supply = Series({day + DAY: value for day, value in rows["total_supply"].values.items()},
                            rows["total_supply"].sources, rows["total_supply"].unit)
            rates = ratio(rows["net_supply"], supply, "%")
            values = confirmed_change(rates, date, thresholds.confirmation_days, scale=365 / 30)
            if values and abs(values[1] - values[0]) >= thresholds.net_inflation_points:
                events.append(make_event(
                    chain, "net_supply", "annualized net supply growth", date, rates, *values,
                    "This measures the recent change in supply after burns and other protocol adjustments. Future issuance depends on network policy and demand.",
                    points=True,
                ))
        if "burn" in rows and "total_supply" in rows:
            values = confirmed_change(rows["burn"], date, thresholds.confirmation_days)
            supply = rows["total_supply"].values.get(date)
            if (values and supply and relative_change(*values) >= thresholds.burn_pct
                    and abs(values[1] - values[0]) / supply * 100 >= thresholds.min_burn_supply_points):
                events.append(make_event(chain, "burn", "token burns", date, rows["burn"], *values,
                                         "The burn offsets issuance and changes the net rate of supply growth."))
    return events


def latest_snapshot(chains, totals, layers, date):
    snapshot = {}
    for chain, rows in chains.items():
        metrics, latest_reported = {}, {}
        for key, series in rows.items():
            if date in series.values:
                metrics[key] = {"value": series.values[date], "unit": series.unit,
                                "sources": [list(source) for source in series.sources]}
                if key in totals and totals[key].values.get(date, 0) > 0:
                    metrics[key]["share_pct"] = 100 * series.values[date] / totals[key].values[date]
            elif series.values and key in {"gross_issuance", "staking_inflation_rewards",
                                            "voting_inflation_rewards", "inflation_funded_staking_rate",
                                            "burn", "staking_apy"}:
                as_of = max(series.values)
                if 0 < (date - as_of).days <= 3:
                    latest_reported[key] = {"value": series.values[as_of], "unit": series.unit,
                                            "date": as_of.isoformat(), "sources": [list(x) for x in series.sources]}
        snapshot[chain] = {"layer": layers.get(chain, "L1 or standalone"), "metrics": metrics}
        if latest_reported:
            snapshot[chain]["latest_reported"] = latest_reported
    return snapshot
