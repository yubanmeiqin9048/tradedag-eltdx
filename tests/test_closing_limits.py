from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace as Row

import pytest
from helpers import END, START, STOCK, Clock, bar, open_capability, record, sdk
from tradedag_sdk import Rejected, Security, SecurityFacts

SESSIONS = tuple(date(2026, 11, n) for n in (11, 12, 13, 16, 17, 18, 19))
DAY = SESSIONS[-1]


def _client(close=11):
    client = sdk()
    client.corporate.finance_batch.return_value = Row(records=[record(ipo_date=date(2000, 1, 1))])
    client.corporate.capital_changes.return_value = record(records=[])
    previous = bar(START - timedelta(days=2))
    target = bar(START - timedelta(days=1), close)
    target.high, target.low = max(close, 10), min(close, 10)
    client.bars.get.return_value = record(bars=[previous, target, bar(START)])
    return client


@pytest.mark.parametrize("close, expected", [(11, "sealed"), (10.99, "unsealed"), (9, "unsealed")])
def test_closed_day_compares_unadjusted_cents_without_inventing_event_details(close, expected):
    client = _client(close)
    plugin, cap = open_capability(
        Clock(),
        client,
        mac_reader=lambda secs, fields, budget: {STOCK: {"buy_price_limit": 11.0, "sell_price_limit": 9.0}},
    )
    try:
        result = cap.closing_limits(STOCK, (DAY,), SESSIONS, START, END)
        assert result is not None and not result.complete_days
        (event,) = result.events
        assert event.status == expected and event.broken_count is event.seal_amount is None
        (basis,) = result.stamp.limit_basis
        assert basis.trading_date == DAY and basis.previous_date == SESSIONS[-2]
        facts = cap.facts((STOCK,), END, fields=("upper_limit", "lower_limit"))[STOCK]
        assert isinstance(facts, SecurityFacts)
        assert basis.upper_limit == facts.upper_limit == Decimal("11.00")
        assert basis.reference == 10 and basis.ratio == Decimal("0.10") and not basis.adjusted
        assert client.bars.get.call_args.kwargs["adjust"] == "none"
    finally:
        plugin.close()


def test_multi_day_window_adjusts_ex_date_and_skips_unclosed_sessions():
    client = _client(11)
    rows = client.bars.get.return_value.bars
    rows.insert(0, bar(START - timedelta(days=3), 12.1))
    rows[1].high = rows[1].low = 10
    client.corporate.capital_changes.return_value = record(
        records=[record(date=SESSIONS[-2], category_raw=1, c1_value=1, c2_value=0, c3_value=2, c4_value=0)]
    )
    plugin, cap = open_capability(Clock(), client)
    try:
        days = (*SESSIONS[-2:], START.date())
        result = cap.closing_limits(STOCK, days, (*SESSIONS, START.date()), START, END)
        assert result is not None
        assert [item.status for item in result.events] == ["unsealed", "sealed"]
        assert [(b.reference, b.adjusted) for b in result.stamp.limit_basis] == [(10, True), (10, False)]
        client.bars.get.assert_called_once()
    finally:
        plugin.close()


@pytest.mark.parametrize(
    "case", ["listing", "ipo", "gap", "no_volume", "bad_high", "missing_action", "invalid_action", "bad_price"]
)
def test_missing_or_conflicting_evidence_keeps_day_unknown(case):
    client = _client(10)
    rows = client.bars.get.return_value.bars
    if case == "listing":
        client.corporate.finance_batch.return_value.records[0].ipo_date = None
    elif case == "ipo":
        client.corporate.finance_batch.return_value.records[0].ipo_date = SESSIONS[-5]
    elif case == "gap":
        rows[0].time -= timedelta(days=1)
    elif case == "no_volume":
        rows[1].volume_lots = 0
    elif case == "bad_high":
        rows[1].high = 11.01
    elif case == "missing_action":
        client.corporate.capital_changes.return_value = None
    elif case == "invalid_action":
        client.corporate.capital_changes.return_value.records = [record(category_raw=1, date=DAY, c1_value=None)]
    elif case == "bad_price":
        rows[1].close = 10.001
    plugin, cap = open_capability(Clock(), client)
    try:
        result = cap.closing_limits(STOCK, (DAY,), SESSIONS, START, END)
        assert result is None or not result.events
    finally:
        plugin.close()


def test_capital_transport_failure_cannot_be_treated_as_an_empty_event_list():
    client = _client()
    client.corporate.capital_changes.side_effect = OSError("connection lost")
    plugin, cap = open_capability(Clock(), client)
    try:
        with pytest.raises(Rejected) as exc:
            cap.closing_limits(STOCK, (DAY,), SESSIONS, START, END)
        assert exc.value.problem.code == "read_failed"
        client.bars.get.assert_not_called()
    finally:
        plugin.close()


@pytest.mark.parametrize(
    "etf",
    [
        Security("SH", "510300"),
        Security("SH", "588000"),
        Security("SZ", "158000"),
        Security("SZ", "159915"),
    ],
)
def test_closing_limits_returns_none_for_etf_without_guessing_or_querying_upstream(etf: Security) -> None:
    client = _client()
    plugin, cap = open_capability(Clock(), client)
    try:
        assert cap.closing_limits(etf, (DAY,), SESSIONS, START, END) is None
        client.codes.list.assert_not_called()
        client.corporate.finance_batch.assert_not_called()
        client.corporate.capital_changes.assert_not_called()
        client.bars.get.assert_not_called()
    finally:
        plugin.close()


def test_closing_limits_rejects_out_of_scope_primary_market_etf_code() -> None:
    client = _client()
    plugin, cap = open_capability(Clock(), client)
    try:
        with pytest.raises(Rejected) as exc:
            cap.closing_limits(Security("SH", "510301"), (DAY,), SESSIONS, START, END)
        assert exc.value.problem.code == "unsupported"
    finally:
        plugin.close()
