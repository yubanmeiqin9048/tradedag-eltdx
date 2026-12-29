import ast
from datetime import date, datetime, timedelta
from decimal import Decimal
from http.client import RemoteDisconnected
from threading import Event
from types import SimpleNamespace as Row
from unittest.mock import Mock

import pytest
from eltdx.exceptions import EltdxError, ResponseTimeoutError, TransportError
from eltdx.models import AuctionPoint, AuctionSeries
from helpers import BEIJING, END, PLUGIN_DIR, STOCK, Clock, open_capability, record, sdk
from tradedag_sdk import HistoricalDayFacts, Problem, Rejected, Security, load_plugin

STAR = Security("SH", "688001")
CHINEXT = Security("SZ", "300001")
ETF = Security("SH", "510300")
ETF_551 = Security("SH", "551000")
HS300 = Security("SH", "000300")


def _silent_client() -> Mock:
    client = sdk()
    client.helpers.daily_price_limits.return_value = Row(codes=(), rows=())
    client.corporate.capital_changes.return_value = None
    client.corporate.finance_batch.return_value = Row(records=())
    client.trades.opening_match_history.return_value = None
    client.auctions.series.return_value = None
    client.money_flow.daily.return_value = None
    client.money_flow.history.return_value = None
    return client


def _facts(out: dict[Security, HistoricalDayFacts | Problem], security: Security) -> HistoricalDayFacts:
    entry = out[security]
    assert isinstance(entry, HistoricalDayFacts)
    return entry


def test_historical_day_facts_validates_securities_and_isolates_invalid_etf_directory() -> None:
    client = _silent_client()
    client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        []
        if start
        else [
            Row(exchange="sh", code="551000", name="错位ETF", category="etf", multiple=100, decimal=2),
            Row(exchange="sh", code="000300", name="沪深300", category="index", multiple=100, decimal=2),
        ]
        if market == "sh"
        else [record(name="平安银行", category="a_share", multiple=100, decimal=2)]
    )
    plugin, cap = open_capability(Clock(), client)
    try:
        assert cap.historical_day_facts((), date(2026, 8, 10), END) == {}

        with pytest.raises(Rejected) as unsupported:
            cap.historical_day_facts((Security("SH", "510301"),), date(2026, 8, 10), END)
        assert unsupported.value.problem.code == "unsupported"

        out = cap.historical_day_facts((STOCK, ETF_551, HS300), date(2026, 8, 10), END)
        assert set(out) == {STOCK, ETF_551, HS300}
        etf_problem = out[ETF_551]
        assert isinstance(etf_problem, Problem)
        assert etf_problem.code == "read_failed"
        _facts(out, STOCK)
        hs300_facts = _facts(out, HS300)
        assert hs300_facts.upper_limit is None
        assert hs300_facts.lower_limit is None
        assert hs300_facts.total_shares is None
        assert hs300_facts.circulating_shares is None
        assert hs300_facts.opening_auction_price is None
        assert hs300_facts.opening_auction_shares is None
        assert hs300_facts.opening_auction_unmatched_shares is None
        assert hs300_facts.daily_main_net_inflow is None
    finally:
        plugin.close()


def test_historical_day_facts_reads_unambiguous_limits_and_never_fabricates_ambiguous_or_etf_limits() -> None:
    client = _silent_client()
    events: list[str] = []

    def list_codes(market: str, start: int = 0, limit: int = 1600) -> list[Row]:
        if start:
            return []
        events.append(f"codes:{market}")
        if market == "sh":
            return [
                Row(exchange="sh", code="688001", name="华兴源创", category="a_share", multiple=100, decimal=2),
                Row(exchange="sh", code="510300", name="沪深300ETF", category="etf", multiple=100, decimal=3),
                Row(exchange="sh", code="000300", name="沪深300", category="index", multiple=100, decimal=2),
            ]
        return [
            Row(exchange="sz", code="000001", name="平安银行", category="a_share", multiple=100, decimal=2),
            Row(exchange="sz", code="300001", name="特锐德", category="a_share", multiple=100, decimal=2),
        ]

    client.codes.list.side_effect = list_codes

    def limits_side_effect(codes: list[str], *, trade_date: date) -> Row:
        events.append(f"limits:{','.join(codes)}:{trade_date.isoformat()}")
        rows = []
        for code in codes:
            if code == "sh688001":
                rows.append(
                    Row(
                        full_code="sh688001",
                        trade_date=trade_date,
                        name="华兴源创",
                        limit_up_price=30.004,
                        limit_down_price=19.996,
                        limit_status="normal",
                    )
                )
            elif code == "sz300001":
                rows.append(
                    Row(
                        full_code="sz300001",
                        trade_date=trade_date,
                        name="特锐德",
                        limit_up_price=24.0,
                        limit_down_price=16.0,
                        limit_status="normal",
                    )
                )
            elif code == "sz000001":
                rows.append(
                    Row(
                        full_code="sz000001",
                        trade_date=trade_date,
                        name="平安银行",
                        limit_up_price=11.0,
                        limit_down_price=9.0,
                        limit_status="normal",
                    )
                )
        return Row(codes=tuple(codes), rows=tuple(rows))

    client.helpers.daily_price_limits.side_effect = limits_side_effect
    clock = Clock(datetime(2026, 11, 20, 16, 0, tzinfo=BEIJING))
    deadline = clock.now() + timedelta(minutes=1)
    plugin, cap = open_capability(clock, client)
    try:
        pre_reform = date(2024, 5, 10)
        out_2024 = cap.historical_day_facts((STAR, CHINEXT, STOCK, ETF, HS300), pre_reform, deadline)
        assert events[0].startswith("codes:")
        assert any(e == "limits:sh688001,sz300001:2024-05-10" for e in events)
        assert _facts(out_2024, STAR).upper_limit == Decimal("30.00")
        assert _facts(out_2024, STAR).lower_limit == Decimal("20.00")
        assert _facts(out_2024, CHINEXT).upper_limit == Decimal("24.00")
        assert _facts(out_2024, CHINEXT).lower_limit == Decimal("16.00")
        assert _facts(out_2024, STOCK).upper_limit is None
        assert _facts(out_2024, STOCK).lower_limit is None
        assert _facts(out_2024, ETF).upper_limit is None
        assert _facts(out_2024, ETF).lower_limit is None
        assert _facts(out_2024, HS300).upper_limit is None
        assert _facts(out_2024, HS300).lower_limit is None

        post_reform = date(2026, 8, 10)
        out_2026 = cap.historical_day_facts((STOCK,), post_reform, deadline)
        assert _facts(out_2026, STOCK).upper_limit == Decimal("11.00")
        assert _facts(out_2026, STOCK).lower_limit == Decimal("9.00")

        client.helpers.daily_price_limits.reset_mock()
        out_pre_chinext = cap.historical_day_facts((CHINEXT,), date(2020, 8, 20), deadline)
        assert _facts(out_pre_chinext, CHINEXT).upper_limit is None
        assert _facts(out_pre_chinext, CHINEXT).lower_limit is None
        client.helpers.daily_price_limits.assert_not_called()

        client.helpers.daily_price_limits.side_effect = lambda codes, *, trade_date: Row(
            codes=tuple(codes),
            rows=(
                Row(
                    full_code="sh688001",
                    trade_date=date(2024, 5, 9),
                    name="华兴源创",
                    limit_up_price=30.0,
                    limit_down_price=20.0,
                    limit_status="normal",
                ),
                Row(
                    full_code="sz300001",
                    trade_date=trade_date,
                    name="特锐德",
                    limit_up_price=None,
                    limit_down_price=None,
                    limit_status="no_price_limit",
                ),
            ),
        )
        out_bad = cap.historical_day_facts((STAR, CHINEXT), pre_reform, deadline)
        assert _facts(out_bad, STAR).upper_limit is None
        assert _facts(out_bad, STAR).lower_limit is None
        assert _facts(out_bad, CHINEXT).upper_limit is None
        assert _facts(out_bad, CHINEXT).lower_limit is None
    finally:
        plugin.close()


def test_historical_day_facts_reconstructs_share_capital_step_function_and_guards_finance_fallback() -> None:
    s_step = Security("SZ", "000001")
    s_fallback = Security("SH", "600519")
    s_later_change = Security("SZ", "000002")
    s_pre_ipo = Security("SH", "688001")
    client = _silent_client()
    client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        []
        if start
        else [
            Row(exchange="sh", code="600519", name="贵州茅台", category="a_share", multiple=100, decimal=2),
            Row(exchange="sh", code="688001", name="华兴源创", category="a_share", multiple=100, decimal=2),
            Row(exchange="sh", code="510300", name="沪深300ETF", category="etf", multiple=100, decimal=3),
            Row(exchange="sh", code="000300", name="沪深300", category="index", multiple=100, decimal=2),
        ]
        if market == "sh"
        else [
            Row(exchange="sz", code="000001", name="平安银行", category="a_share", multiple=100, decimal=2),
            Row(exchange="sz", code="000002", name="万科A", category="a_share", multiple=100, decimal=2),
        ]
    )

    def cap_changes(code: str | list[str]) -> Row:
        if isinstance(code, list):
            return Row(blocks=tuple(cap_changes(item) for item in code))
        if code == "sz000001":
            return Row(
                exchange="sz",
                code="000001",
                market_id=0,
                records=[
                    Row(
                        exchange="sz",
                        code="000001",
                        market_id=0,
                        date=date(2025, 8, 1),
                        category_raw=5,
                        c1_value=0.0,
                        c2_value=0.0,
                        c3_value=140_000_000.0,
                        c4_value=150_000_000.0,
                    ),
                    Row(
                        exchange="sz",
                        code="000001",
                        market_id=0,
                        date=date(2024, 3, 15),
                        category_raw=2,
                        c1_value=0.0,
                        c2_value=0.0,
                        c3_value=110_000_000.0,
                        c4_value=120_000_000.0,
                    ),
                    Row(
                        exchange="sz",
                        code="000001",
                        market_id=0,
                        date=date(2024, 9, 10),
                        category_raw=10,
                        c1_value=0.0,
                        c2_value=0.0,
                        c3_value=0.0,
                        c4_value=125_000_000.0,
                    ),
                    Row(
                        exchange="sz",
                        code="000001",
                        market_id=0,
                        date=date(2024, 10, 1),
                        category_raw=1,
                        c1_value=2.0,
                        c2_value=0.0,
                        c3_value=999.0,
                        c4_value=999.0,
                    ),
                    Row(
                        exchange="sz",
                        code="000001",
                        market_id=0,
                        date=date(2024, 10, 2),
                        category_raw=13,
                        c1_value=0.0,
                        c2_value=0.0,
                        c3_value=888.0,
                        c4_value=888.0,
                    ),
                ],
            )
        if code == "sh600519":
            return Row(exchange="sh", code="600519", market_id=1, records=[])
        if code == "sz000002":
            return Row(
                exchange="sz",
                code="000002",
                market_id=0,
                records=[
                    Row(
                        exchange="sz",
                        code="000002",
                        market_id=0,
                        date=date(2025, 6, 1),
                        category_raw=5,
                        c1_value=0.0,
                        c2_value=0.0,
                        c3_value=200_000_000.0,
                        c4_value=210_000_000.0,
                    )
                ],
            )
        if code == "sh688001":
            return Row(exchange="sh", code="688001", market_id=1, records=[])
        raise AssertionError(f"unexpected capital_changes call for {code}")

    client.corporate.capital_changes.side_effect = cap_changes

    def finance_batch(codes: list[str], on_missing: str = "raise") -> Row:
        assert on_missing == "skip"
        rows = []
        if "sh600519" in codes:
            rows.append(
                Row(
                    exchange="sh",
                    code="600519",
                    market_id=1,
                    total_shares=1_256_197_800.0,
                    circulating_shares=1_256_197_800.0,
                    ipo_date=date(2001, 8, 27),
                )
            )
        if "sh688001" in codes:
            rows.append(
                Row(
                    exchange="sh",
                    code="688001",
                    market_id=1,
                    total_shares=440_000_000.0,
                    circulating_shares=400_000_000.0,
                    ipo_date=date(2025, 2, 1),
                )
            )
        return Row(records=tuple(rows))

    client.corporate.finance_batch.side_effect = finance_batch

    plugin, cap = open_capability(Clock(), client)
    try:
        out = cap.historical_day_facts(
            (s_step, s_fallback, s_later_change, s_pre_ipo, ETF, HS300),
            date(2025, 1, 15),
            END,
        )
        assert _facts(out, s_step).circulating_shares == Decimal("110000000.0")
        assert _facts(out, s_step).total_shares == Decimal("125000000.0")

        assert _facts(out, s_fallback).total_shares == Decimal("1256197800.0")
        assert _facts(out, s_fallback).circulating_shares == Decimal("1256197800.0")

        assert _facts(out, s_later_change).total_shares is None
        assert _facts(out, s_later_change).circulating_shares is None

        assert _facts(out, s_pre_ipo).total_shares is None
        assert _facts(out, s_pre_ipo).circulating_shares is None

        assert _facts(out, ETF).total_shares is None
        assert _facts(out, ETF).circulating_shares is None

        assert _facts(out, HS300).total_shares is None
        assert _facts(out, HS300).circulating_shares is None

        called_finance_codes = [c for call in client.corporate.finance_batch.call_args_list for c in call.args[0]]
        assert "sz000001" not in called_finance_codes
        assert "sz000002" not in called_finance_codes
        assert "sh510300" not in called_finance_codes
        assert "sh000300" not in called_finance_codes
    finally:
        plugin.close()


def _auction_point(time_seconds: int, unmatched_signed_raw: int, matched_volume: int = 1000) -> AuctionPoint:
    hour, rem = divmod(time_seconds, 3600)
    minute, second = divmod(rem, 60)
    return AuctionPoint(
        index=0,
        minute_of_day_raw=hour * 60 + minute,
        second_raw=second,
        time_label=f"{hour:02d}:{minute:02d}:{second:02d}",
        time_seconds=time_seconds,
        price=10.0,
        price_milli=10000,
        matched_volume=matched_volume,
        unmatched_signed_raw=unmatched_signed_raw,
        unmatched_volume=abs(unmatched_signed_raw),
        unmatched_direction_raw=1 if unmatched_signed_raw >= 0 else -1,
        reserved_zero_0e=0,
    )


def _auction_series(security: Security, points: tuple[AuctionPoint, ...], trading_date: date | None) -> AuctionSeries:
    return AuctionSeries(
        exchange=security.market.lower(),
        market_id=1 if security.market == "SH" else 0,
        code=security.code,
        trading_date=trading_date,
        mode_or_selector_raw=0,
        start_raw=0,
        limit_or_count_raw=len(points),
        points=points,
    )


def test_historical_day_facts_decodes_opening_auction_and_unmatched_filtering_afternoon_points() -> None:
    target_day = date(2025, 3, 10)
    client = _silent_client()
    events: list[str] = []

    def list_codes(market: str, start: int = 0, limit: int = 1600) -> list[Row]:
        if start:
            return []
        events.append(f"codes:{market}")
        if market == "sh":
            return [
                Row(exchange="sh", code="551000", name="样本551ETF", category="etf", multiple=100, decimal=3),
                Row(exchange="sh", code="000300", name="沪深300", category="index", multiple=100, decimal=2),
            ]
        return [Row(exchange="sz", code="000001", name="平安银行", category="a_share", multiple=100, decimal=2)]

    client.codes.list.side_effect = list_codes

    def opening_match(code: str | list[str], day: date) -> object:
        if isinstance(code, list):
            return {item: opening_match(item, day) for item in code}
        events.append(f"open:{code}:{day.isoformat()}")
        if code == "sz000001":
            return Row(
                time_minutes=565,
                trade_datetime=datetime(2025, 3, 10, 9, 25, tzinfo=BEIJING),
                price=11.42,
                price_acc_raw=1142,
                volume=320,
                status_raw=2,
                event_kind="opening_match",
            )
        if code == "sh551000":
            return Row(
                time_minutes=565,
                trade_datetime=datetime(2025, 3, 10, 9, 25, tzinfo=BEIJING),
                price=38.42,
                price_acc_raw=3842,
                volume=150,
                status_raw=2,
                event_kind="opening_match",
            )
        raise AssertionError(f"unexpected opening_match_history call for {code}")

    def auction_series(code: str, *, date: date | None = None) -> AuctionSeries:
        events.append(f"series:{code}:{date.isoformat() if date else 'none'}")
        if code == "sz000001":
            return _auction_series(
                STOCK,
                (
                    _auction_point(33299, 9999),
                    _auction_point(33300, 100),
                    _auction_point(33900, -450),
                    _auction_point(33960, -320),
                    _auction_point(53880, 8888),
                    _auction_point(54000, 7777),
                ),
                trading_date=date,
            )
        if code == "sh551000":
            return _auction_series(
                ETF_551,
                (
                    _auction_point(33895, 250),
                    _auction_point(53995, -900),
                ),
                trading_date=date,
            )
        raise AssertionError(f"unexpected auctions.series call for {code}")

    client.trades.opening_match_history.side_effect = opening_match
    client.auctions.series.side_effect = auction_series

    plugin, cap = open_capability(Clock(), client)
    try:
        out = cap.historical_day_facts((STOCK, ETF_551, HS300), target_day, END)
        assert events.index("codes:sh") < events.index("open:sh551000:2025-03-10")
        assert events.index("codes:sh") < events.index("series:sh551000:2025-03-10")

        stock_facts = out[STOCK]
        assert isinstance(stock_facts, HistoricalDayFacts)
        assert stock_facts.opening_auction_price == Decimal("11.42")
        assert stock_facts.opening_auction_shares == 32000
        assert type(stock_facts.opening_auction_shares) is int
        assert stock_facts.opening_auction_unmatched_shares == -32000
        assert type(stock_facts.opening_auction_unmatched_shares) is int

        etf_facts = out[ETF_551]
        assert isinstance(etf_facts, HistoricalDayFacts)
        assert etf_facts.opening_auction_price == Decimal("3.842")
        assert etf_facts.opening_auction_shares == 15000
        assert etf_facts.opening_auction_unmatched_shares == 25000

        idx_facts = out[HS300]
        assert isinstance(idx_facts, HistoricalDayFacts)
        assert idx_facts.opening_auction_price is None
        assert idx_facts.opening_auction_shares is None
        assert idx_facts.opening_auction_unmatched_shares is None
    finally:
        plugin.close()


def test_historical_day_facts_rejects_mismatched_auction_dates_snapshots_and_pre_open() -> None:
    target_day = date(2025, 3, 10)
    client = _silent_client()
    plugin, cap = open_capability(Clock(), client)
    try:
        client.trades.opening_match_history.return_value = Row(
            time_minutes=565,
            trade_datetime=datetime(2025, 3, 11, 9, 25, tzinfo=BEIJING),
            price_acc_raw=1050,
            volume=100,
            status_raw=2,
            event_kind="opening_match",
        )
        client.auctions.series.return_value = _auction_series(
            STOCK,
            (_auction_point(33900, 120),),
            trading_date=target_day,
        )
        out_bad_open = cap.historical_day_facts((STOCK,), target_day, END)[STOCK]
        assert isinstance(out_bad_open, HistoricalDayFacts)
        assert out_bad_open.opening_auction_price is None
        assert out_bad_open.opening_auction_shares is None
        assert out_bad_open.opening_auction_unmatched_shares == 12000

        client.trades.opening_match_history.return_value = Row(
            time_minutes=565,
            trade_datetime=datetime(2025, 3, 10, 9, 25, tzinfo=BEIJING),
            price_acc_raw=1050,
            volume=100,
            status_raw=8,
            event_kind="auction_snapshot",
        )
        client.auctions.series.return_value = _auction_series(
            STOCK,
            (_auction_point(33900, 120),),
            trading_date=date(2025, 3, 11),
        )
        out_snapshot = cap.historical_day_facts((STOCK,), target_day, END)[STOCK]
        assert isinstance(out_snapshot, HistoricalDayFacts)
        assert out_snapshot.opening_auction_price is None
        assert out_snapshot.opening_auction_shares is None
        assert out_snapshot.opening_auction_unmatched_shares is None
    finally:
        plugin.close()

    pre_open_client = _silent_client()
    early_clock = Clock(datetime(2026, 11, 20, 9, 20, tzinfo=BEIJING))
    early_plugin, early_cap = open_capability(early_clock, pre_open_client)
    try:
        out_early = early_cap.historical_day_facts(
            (STOCK,),
            date(2026, 11, 20),
            early_clock.now() + timedelta(minutes=1),
        )[STOCK]
        assert isinstance(out_early, HistoricalDayFacts)
        assert out_early.opening_auction_price is None
        assert out_early.opening_auction_shares is None
        assert out_early.opening_auction_unmatched_shares is None
        pre_open_client.trades.opening_match_history.assert_not_called()
        pre_open_client.auctions.series.assert_not_called()
    finally:
        early_plugin.close()


def test_historical_day_facts_reads_closed_day_money_flow_from_daily_or_60d_history() -> None:
    s_daily = Security("SZ", "000001")
    s_hist = Security("SH", "600519")
    s_outside = Security("SZ", "000002")
    s_bad = Security("SH", "688001")
    target_day = date(2026, 11, 18)

    client = _silent_client()
    client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        []
        if start
        else [
            Row(exchange="sh", code="600519", name="贵州茅台", category="a_share", multiple=100, decimal=2),
            Row(exchange="sh", code="688001", name="华兴源创", category="a_share", multiple=100, decimal=2),
            Row(exchange="sh", code="510300", name="沪深300ETF", category="etf", multiple=100, decimal=3),
            Row(exchange="sh", code="000300", name="沪深300", category="index", multiple=100, decimal=2),
        ]
        if market == "sh"
        else [
            Row(exchange="sz", code="000001", name="平安银行", category="a_share", multiple=100, decimal=2),
            Row(exchange="sz", code="000002", name="万科A", category="a_share", multiple=100, decimal=2),
        ]
    )

    def daily_flow(code: str | list[str]) -> object:
        if isinstance(code, list):
            blocks = tuple(b for item in code if (b := daily_flow(item)) is not None)
            return Row(blocks=blocks)
        if code == "sz000001":
            return Row(
                exchange="sz",
                code="000001",
                full_code="sz000001",
                records=(
                    Row(date=date(2026, 11, 19), main_net=123456.0),
                    Row(date=target_day, main_net=-9876543.25),
                ),
            )
        if code == "sh600519":
            return Row(
                exchange="sh",
                code="600519",
                full_code="sh600519",
                records=(Row(date=date(2026, 11, 19), main_net=500000.0),),
            )
        if code == "sz000002":
            return Row(exchange="sz", code="000002", full_code="sz000002", records=())
        if code == "sh688001":
            return Row(
                exchange="sh",
                code="688001",
                full_code="sh688001",
                records=(Row(date=target_day, main_net=float("nan")),),
            )
        raise AssertionError(f"unexpected money_flow.daily call for {code}")

    history_calls: list[tuple[str, int]] = []

    def history_flow(code: str | list[str], *, days: int = 60) -> object:
        if isinstance(code, list):
            return {item: history_flow(item, days=days) for item in code}
        history_calls.append((code, days))
        if code == "sh600519":
            return Row(
                code="sh600519",
                days=days,
                rows=(
                    {"N001": "2026-11-19", "N002": "600519", "N004": "100.0"},
                    {"N001": "20261118", "N002": "600519", "N004": "4567890.5"},
                ),
            )
        if code == "sz000002":
            return Row(
                code="sz000002",
                days=days,
                rows=({"N001": "2026-11-19", "N002": "000002", "N004": 100.0},),
            )
        if code == "sh688001":
            return Row(
                code="sh688001",
                days=days,
                rows=({"N001": 20261118, "N002": "688001", "N004": float("inf")},),
            )
        raise AssertionError(f"unexpected money_flow.history call for {code}")

    client.money_flow.daily.side_effect = daily_flow
    client.money_flow.history.side_effect = history_flow

    plugin, cap = open_capability(Clock(), client)
    try:
        out = cap.historical_day_facts((s_daily, s_hist, s_outside, s_bad, ETF, HS300), target_day, END)
        assert _facts(out, s_daily).daily_main_net_inflow == Decimal("-9876543.25")
        assert _facts(out, s_hist).daily_main_net_inflow == Decimal("4567890.5")
        assert _facts(out, s_outside).daily_main_net_inflow is None
        assert _facts(out, s_bad).daily_main_net_inflow is None
        assert _facts(out, ETF).daily_main_net_inflow is None
        assert _facts(out, HS300).daily_main_net_inflow is None

        assert history_calls == [("sh600519", 60), ("sz000002", 60), ("sh688001", 60)]
    finally:
        plugin.close()

    intraday_client = _silent_client()
    intraday_clock = Clock(datetime(2026, 11, 20, 14, 30, tzinfo=BEIJING))
    intraday_plugin, intraday_cap = open_capability(intraday_clock, intraday_client)
    try:
        out_unclosed = intraday_cap.historical_day_facts(
            (STOCK,),
            date(2026, 11, 20),
            intraday_clock.now() + timedelta(minutes=1),
        )[STOCK]
        assert isinstance(out_unclosed, HistoricalDayFacts)
        assert out_unclosed.daily_main_net_inflow is None
        intraday_client.money_flow.daily.assert_not_called()
        intraday_client.money_flow.history.assert_not_called()
    finally:
        intraday_plugin.close()


def test_historical_day_facts_isolates_per_security_per_subfeature_soft_failures() -> None:
    target_day = date(2026, 11, 10)
    client = _silent_client()
    client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        []
        if start
        else [Row(exchange="sh", code="688001", name="华兴源创", category="a_share", multiple=100, decimal=2)]
        if market == "sh"
        else [Row(exchange="sz", code="300001", name="特锐德", category="a_share", multiple=100, decimal=2)]
    )

    def limits_side_effect(codes: list[str], *, trade_date: date) -> Row:
        if "sh688001" in codes:
            raise EltdxError("limits unavailable for sh688001")
        return Row(
            codes=tuple(codes),
            rows=(
                Row(
                    full_code="sz300001",
                    trade_date=trade_date,
                    name="特锐德",
                    limit_up_price=24.0,
                    limit_down_price=16.0,
                    limit_status="normal",
                ),
            ),
        )

    def cap_changes(code: str | list[str]) -> Row:
        if isinstance(code, list):
            return Row(blocks=tuple(cap_changes(item) for item in code))
        if code == "sz300001":
            raise EltdxError("xdxr missing")
        return Row(
            exchange="sh",
            code="688001",
            market_id=1,
            records=(
                Row(
                    exchange="sh",
                    code="688001",
                    market_id=1,
                    date=date(2024, 1, 1),
                    category_raw=2,
                    c1_value=0.0,
                    c2_value=0.0,
                    c3_value=400_000_000.0,
                    c4_value=440_000_000.0,
                ),
            ),
        )

    def opening_match(code: str | list[str], day: date) -> object:
        if isinstance(code, list):
            return {item: opening_match(item, day) for item in code}
        if code == "sh688001":
            raise EltdxError("opening match decode failed")
        return Row(
            time_minutes=565,
            trade_datetime=datetime(day.year, day.month, day.day, 9, 25, tzinfo=BEIJING),
            price_acc_raw=2010,
            volume=50,
            status_raw=2,
            event_kind="opening_match",
        )

    def auction_series(code: str, *, date: date | None = None) -> AuctionSeries:
        if code == "sz300001":
            raise EltdxError("auction series decode failed")
        return _auction_series(STAR, (_auction_point(33900, -80),), trading_date=date)

    def daily_flow(code: str | list[str]) -> object:
        raise EltdxError(f"daily flow soft miss for {code}")

    def history_flow(code: str | list[str], *, days: int = 60) -> object:
        if isinstance(code, list):
            return {item: history_flow(item, days=days) for item in code}
        if code == "sz300001":
            raise EltdxError("history flow soft miss")
        return Row(
            code="sh688001",
            days=days,
            rows=({"N001": target_day.isoformat(), "N002": "688001", "N004": "0"},),
        )

    client.helpers.daily_price_limits.side_effect = limits_side_effect
    client.corporate.capital_changes.side_effect = cap_changes
    client.trades.opening_match_history.side_effect = opening_match
    client.auctions.series.side_effect = auction_series
    client.money_flow.daily.side_effect = daily_flow
    client.money_flow.history.side_effect = history_flow

    plugin, cap = open_capability(Clock(), client)
    try:
        out = cap.historical_day_facts((STAR, CHINEXT), target_day, END)
        star_facts = out[STAR]
        assert isinstance(star_facts, HistoricalDayFacts)
        assert star_facts.upper_limit is None
        assert star_facts.lower_limit is None
        assert star_facts.total_shares == Decimal("440000000.0")
        assert star_facts.circulating_shares == Decimal("400000000.0")
        assert star_facts.opening_auction_price is None
        assert star_facts.opening_auction_shares is None
        assert star_facts.opening_auction_unmatched_shares == -8000
        assert star_facts.daily_main_net_inflow == Decimal(0)

        chinext_facts = out[CHINEXT]
        assert isinstance(chinext_facts, HistoricalDayFacts)
        assert chinext_facts.upper_limit == Decimal("24.00")
        assert chinext_facts.lower_limit == Decimal("16.00")
        assert chinext_facts.total_shares is None
        assert chinext_facts.circulating_shares is None
        assert chinext_facts.opening_auction_price == Decimal("20.10")
        assert chinext_facts.opening_auction_shares == 5000
        assert chinext_facts.opening_auction_unmatched_shares is None
        assert chinext_facts.daily_main_net_inflow is None
        client.corporate.finance_batch.assert_not_called()
    finally:
        plugin.close()


@pytest.mark.parametrize(
    ("failing_attr", "exc", "expected_code"),
    [
        ("helpers.daily_price_limits", TransportError("socket reset"), "read_failed"),
        ("corporate.capital_changes", OSError("connection lost"), "read_failed"),
        ("trades.opening_match_history", ResponseTimeoutError("timed out"), "timeout"),
        ("auctions.series", TimeoutError("timed out"), "timeout"),
    ],
)
def test_historical_day_facts_propagates_transport_and_timeout_failures(
    failing_attr: str,
    exc: BaseException,
    expected_code: str,
) -> None:
    target_day = date(2025, 3, 10)
    client = _silent_client()
    client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        []
        if start
        else [Row(exchange="sh", code="688001", name="华兴源创", category="a_share", multiple=100, decimal=2)]
        if market == "sh"
        else []
    )
    namespace, method = failing_attr.split(".")
    getattr(getattr(client, namespace), method).side_effect = exc

    plugin, cap = open_capability(Clock(), client)
    try:
        with pytest.raises(Rejected) as rejected:
            cap.historical_day_facts((STAR,), target_day, END)
        assert rejected.value.problem.code == expected_code
    finally:
        plugin.close()


def test_historical_day_facts_prunes_money_flow_windows() -> None:
    client = _silent_client()
    client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        []
        if start
        else [Row(exchange="sh", code="688001", name="华兴源创", category="a_share", multiple=100, decimal=2)]
        if market == "sh"
        else []
    )
    clock = Clock(datetime(2026, 11, 20, 16, 0, tzinfo=BEIJING))
    deadline = clock.now() + timedelta(minutes=1)
    plugin, cap = open_capability(clock, client)
    try:
        cap.historical_day_facts((STAR,), date(2026, 11, 5), deadline)
        client.money_flow.daily.assert_called_once_with("sh688001")
        client.money_flow.history.assert_called_once_with("sh688001", days=60)

        client.money_flow.daily.reset_mock()
        client.money_flow.history.reset_mock()
        cap.historical_day_facts((STAR,), date(2026, 11, 4), deadline)
        client.money_flow.daily.assert_not_called()
        client.money_flow.history.assert_called_once_with("sh688001", days=60)

        client.money_flow.daily.reset_mock()
        client.money_flow.history.reset_mock()
        cap.historical_day_facts((STAR,), date(2026, 7, 23), deadline)
        client.money_flow.daily.assert_not_called()
        client.money_flow.history.assert_called_once_with("sh688001", days=60)

        client.money_flow.daily.reset_mock()
        client.money_flow.history.reset_mock()
        out_old = _facts(cap.historical_day_facts((STAR,), date(2026, 7, 22), deadline), STAR)
        assert out_old.daily_main_net_inflow is None
        client.money_flow.daily.assert_not_called()
        client.money_flow.history.assert_not_called()
    finally:
        plugin.close()


@pytest.mark.parametrize(
    ("failing_method", "exc", "expected_error_code"),
    [
        ("daily", TransportError("secret-daily-token"), "TransportError"),
        ("history", RemoteDisconnected("secret-remote-response"), "RemoteDisconnected"),
        ("history", ResponseTimeoutError("secret-timeout-detail"), "ResponseTimeoutError"),
    ],
)
def test_historical_day_facts_isolates_money_flow_transport_errors_and_logs_sanitized_warning(
    caplog: pytest.LogCaptureFixture,
    failing_method: str,
    exc: BaseException,
    expected_error_code: str,
) -> None:
    target_day = date(2026, 11, 10)
    client = _silent_client()
    client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        []
        if start
        else [Row(exchange="sh", code="688001", name="华兴源创", category="a_share", multiple=100, decimal=2)]
        if market == "sh"
        else []
    )
    client.helpers.daily_price_limits.return_value = Row(
        codes=("sh688001",),
        rows=(
            Row(
                full_code="sh688001",
                trade_date=target_day,
                name="华兴源创",
                limit_up_price=24.0,
                limit_down_price=16.0,
                limit_status="normal",
            ),
        ),
    )
    client.trades.opening_match_history.return_value = Row(
        time_minutes=565,
        trade_datetime=datetime(2026, 11, 10, 9, 25, tzinfo=BEIJING),
        price_acc_raw=2010,
        volume=50,
        status_raw=2,
        event_kind="opening_match",
    )
    getattr(client.money_flow, failing_method).side_effect = exc

    plugin, cap = open_capability(Clock(), client)
    try:
        with caplog.at_level("WARNING", logger="tradedag"):
            out = _facts(cap.historical_day_facts((STAR,), target_day, END), STAR)
        assert out.upper_limit == Decimal("24.00")
        assert out.lower_limit == Decimal("16.00")
        assert out.opening_auction_price == Decimal("20.10")
        assert out.opening_auction_shares == 5000
        assert out.daily_main_net_inflow is None
        captured = [ast.literal_eval(rec.getMessage()) for rec in caplog.records if rec.name == "tradedag"]
        assert all(entry["event"] != "eltdx.transport_failed" for entry in captured)
        warnings = [entry for entry in captured if entry["event"] == "eltdx.money_flow_failed"]
        assert len(warnings) == 1
        assert warnings[0]["level"] == "WARNING"
        assert warnings[0]["plugin_id"] == "eltdx"
        assert warnings[0]["operation"] == f"money_flow.{failing_method}"
        assert warnings[0]["error_code"] == expected_error_code
        assert "secret-" not in caplog.text
    finally:
        plugin.close()


def test_historical_day_facts_money_flow_failure_still_respects_stop_signal() -> None:
    target_day = date(2026, 11, 10)
    client = _silent_client()
    client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        []
        if start
        else [Row(exchange="sh", code="688001", name="华兴源创", category="a_share", multiple=100, decimal=2)]
        if market == "sh"
        else []
    )
    stop = Event()

    def drop_and_stop(code: str, *, days: int = 60) -> Row:
        stop.set()
        raise RemoteDisconnected("disconnected during stop")

    client.money_flow.history.side_effect = drop_and_stop
    plugin, cap = open_capability(Clock(), client)
    try:
        with pytest.raises(Rejected) as rejected:
            cap.historical_day_facts((STAR,), target_day, END, stop=stop)
        assert rejected.value.problem.code == "timeout"
    finally:
        plugin.close()


def test_historical_day_facts_caches_share_changes_and_finance_shares_per_live_day() -> None:
    s_step = Security("SZ", "000001")
    s_fin = Security("SH", "600519")
    client = _silent_client()
    client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        []
        if start
        else [Row(exchange="sh", code="600519", name="贵州茅台", category="a_share", multiple=100, decimal=2)]
        if market == "sh"
        else [Row(exchange="sz", code="000001", name="平安银行", category="a_share", multiple=100, decimal=2)]
    )

    def cap_changes(code: str | list[str]) -> Row:
        if isinstance(code, list):
            return Row(blocks=tuple(cap_changes(item) for item in code))
        if code == "sz000001":
            return Row(
                exchange="sz",
                code="000001",
                market_id=0,
                records=(
                    Row(
                        exchange="sz",
                        code="000001",
                        market_id=0,
                        date=date(2025, 1, 1),
                        category_raw=2,
                        c1_value=0.0,
                        c2_value=0.0,
                        c3_value=110_000_000.0,
                        c4_value=120_000_000.0,
                    ),
                    Row(
                        exchange="sz",
                        code="000001",
                        market_id=0,
                        date=date(2025, 6, 1),
                        category_raw=5,
                        c1_value=0.0,
                        c2_value=0.0,
                        c3_value=140_000_000.0,
                        c4_value=150_000_000.0,
                    ),
                ),
            )
        return Row(exchange="sh", code="600519", market_id=1, records=())

    client.corporate.capital_changes.side_effect = cap_changes
    client.corporate.finance_batch.return_value = Row(
        records=(
            Row(
                exchange="sh",
                code="600519",
                market_id=1,
                total_shares=1_256_197_800.0,
                circulating_shares=1_256_197_800.0,
                ipo_date=date(2025, 2, 1),
            ),
        )
    )
    clock = Clock()
    plugin, cap = open_capability(clock, client)
    try:
        day1 = cap.historical_day_facts((s_step, s_fin), date(2025, 1, 15), clock.now() + timedelta(minutes=1))
        assert _facts(day1, s_step).total_shares == Decimal("120000000.0")
        assert _facts(day1, s_fin).total_shares is None

        day2 = cap.historical_day_facts((s_step, s_fin), date(2025, 6, 15), clock.now() + timedelta(minutes=1))
        assert _facts(day2, s_step).total_shares == Decimal("150000000.0")
        assert _facts(day2, s_step).circulating_shares == Decimal("140000000.0")
        assert _facts(day2, s_fin).total_shares == Decimal("1256197800.0")
        assert _facts(day2, s_fin).circulating_shares == Decimal("1256197800.0")
        assert client.corporate.capital_changes.call_count == 1
        assert client.corporate.finance_batch.call_count == 1

        clock.at += timedelta(days=1)
        cap.historical_day_facts((s_step, s_fin), date(2025, 6, 16), clock.now() + timedelta(minutes=1))
        assert client.corporate.capital_changes.call_count == 2
        assert client.corporate.finance_batch.call_count == 2
    finally:
        plugin.close()


def test_historical_entity_cache_enforces_lru_bound() -> None:
    import importlib

    plugin_cls = load_plugin(PLUGIN_DIR).plugin_class
    historical = importlib.import_module(f"{plugin_cls.__module__.rsplit('.', 1)[0]}.historical")
    cache = historical.HistoricalEntityCache(max_entries=2)
    live_day = date(2026, 11, 20)
    s1, s2, s3 = Security("SZ", "000001"), Security("SZ", "000002"), Security("SH", "600000")
    cache.put_share_changes(live_day, s1, ())
    cache.put_share_changes(live_day, s2, ())
    assert cache.get_share_changes(live_day, s1) == ()
    cache.put_share_changes(live_day, s3, ())
    assert cache.get_share_changes(live_day, s2) is None
    assert cache.get_share_changes(live_day, s1) == ()
    assert cache.get_share_changes(live_day, s3) == ()


def test_historical_day_facts_isolates_finance_fallback_soft_error_and_propagates_transport() -> None:
    s_bad = Security("SH", "688001")
    s_ok = Security("SH", "600519")
    s_uncached = Security("SH", "600036")
    target_day = date(2025, 3, 10)
    client = _silent_client()
    client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        []
        if start
        else [
            Row(exchange="sh", code="688001", name="华兴源创", category="a_share", multiple=100, decimal=2),
            Row(exchange="sh", code="600519", name="贵州茅台", category="a_share", multiple=100, decimal=2),
            Row(exchange="sh", code="600036", name="招商银行", category="a_share", multiple=100, decimal=2),
        ]
        if market == "sh"
        else []
    )

    def empty_cap_changes(code: str | list[str]) -> Row:
        if isinstance(code, list):
            return Row(blocks=tuple(empty_cap_changes(item) for item in code))
        return Row(exchange=code[:2], code=code[2:], market_id=1, records=())

    client.corporate.capital_changes.side_effect = empty_cap_changes

    def finance_side_effect(codes: list[str], on_missing: str = "raise") -> Row:
        if "sh688001" in codes:
            raise EltdxError("finance missing for sh688001")
        return Row(
            records=(
                Row(
                    exchange="sh",
                    code="600519",
                    market_id=1,
                    total_shares=1_256_197_800.0,
                    circulating_shares=1_256_197_800.0,
                    ipo_date=date(2001, 8, 27),
                ),
            )
        )

    client.corporate.finance_batch.side_effect = finance_side_effect
    plugin, cap = open_capability(Clock(), client)
    try:
        out = cap.historical_day_facts((s_bad, s_ok), target_day, END)
        assert _facts(out, s_bad).total_shares is None
        assert _facts(out, s_bad).circulating_shares is None
        assert _facts(out, s_ok).total_shares == Decimal("1256197800.0")
        assert _facts(out, s_ok).circulating_shares == Decimal("1256197800.0")

        client.corporate.finance_batch.side_effect = TransportError("finance transport failed")
        with pytest.raises(Rejected) as rejected:
            cap.historical_day_facts((s_uncached,), target_day, END)
        assert rejected.value.problem.code == "read_failed"
    finally:
        plugin.close()


def test_historical_day_facts_honors_stop_signal() -> None:
    client = _silent_client()
    stop = Event()
    stop.set()
    plugin, cap = open_capability(Clock(), client)
    try:
        with pytest.raises(Rejected) as rejected:
            cap.historical_day_facts((STOCK,), date(2025, 3, 10), END, stop=stop)
        assert rejected.value.problem.code == "timeout"
    finally:
        plugin.close()


def test_historical_day_facts_batches_capital_changes_at_75_and_isolates_soft_fallback() -> None:
    target_day = date(2025, 3, 10)
    many = tuple(Security("SZ", f"{i:06d}") for i in range(1, 77))
    client = _silent_client()
    client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        []
        if start or market != "sz"
        else [
            Row(exchange="sz", code=sec.code, name=f"股票{sec.code}", category="a_share", multiple=100, decimal=2)
            for sec in many
        ]
    )

    def share_block(sec_code: str, total: float, circulating: float) -> Row:
        return Row(
            exchange=sec_code[:2],
            code=sec_code[2:],
            full_code=sec_code,
            market_id=int(sec_code.startswith("sh")),
            records=(
                Row(
                    exchange=sec_code[:2],
                    code=sec_code[2:],
                    market_id=int(sec_code.startswith("sh")),
                    date=date(2025, 1, 1),
                    category_raw=2,
                    c1_value=0.0,
                    c2_value=0.0,
                    c3_value=circulating,
                    c4_value=total,
                ),
            ),
        )

    batch_args: list[str | list[str]] = []

    def batch_cap_changes(codes: str | list[str]) -> Row:
        batch_args.append(codes)
        if isinstance(codes, str):
            return share_block(codes, 200_000_000.0, 180_000_000.0)
        return Row(blocks=tuple(share_block(code, 200_000_000.0, 180_000_000.0) for code in codes))

    client.corporate.capital_changes.side_effect = batch_cap_changes
    plugin, cap = open_capability(Clock(), client)
    try:
        out = cap.historical_day_facts(many, target_day, END)
        assert len(batch_args) == 2
        assert isinstance(batch_args[0], list) and len(batch_args[0]) == 75
        assert batch_args[1] == "sz000076"
        assert all(_facts(out, sec).total_shares == Decimal("200000000.0") for sec in many)

        s_ok, s_soft, s_bad_block = many[0], many[1], many[2]
        fallback_calls: list[str | list[str]] = []

        def soft_fallback_changes(code: str | list[str]) -> Row:
            fallback_calls.append(code)
            if isinstance(code, list):
                raise EltdxError("batch capital_changes rejected")
            if code == "sz000002":
                raise EltdxError("single capital_changes failed")
            return share_block(code, 300_000_000.0, 250_000_000.0)

        fresh_plugin, fresh_cap = open_capability(Clock(), client)
        try:
            client.corporate.capital_changes.side_effect = soft_fallback_changes
            res = fresh_cap.historical_day_facts((s_ok, s_soft), target_day, END)
            assert fallback_calls == [["sz000001", "sz000002"], "sz000001", "sz000002"]
            assert _facts(res, s_ok).total_shares == Decimal("300000000.0")
            assert _facts(res, s_soft).total_shares is None
        finally:
            fresh_plugin.close()

        block_plugin, block_cap = open_capability(Clock(), client)
        try:
            block_calls: list[str | list[str]] = []

            def partial_bad_batch(codes: str | list[str]) -> Row:
                block_calls.append(codes)
                assert isinstance(codes, list)
                return Row(
                    blocks=(
                        share_block("sz000001", 400_000_000.0, 350_000_000.0),
                        Row(
                            exchange="sz",
                            code="000003",
                            market_id=0,
                            records=(
                                Row(
                                    exchange="sz",
                                    code="000003",
                                    market_id=0,
                                    date=None,
                                    category_raw=2,
                                    c1_value=0.0,
                                    c2_value=0.0,
                                    c3_value=10.0,
                                    c4_value=20.0,
                                ),
                            ),
                        ),
                    )
                )

            client.corporate.capital_changes.side_effect = partial_bad_batch
            res_partial = block_cap.historical_day_facts((s_ok, s_bad_block), target_day, END)
            assert block_calls == [["sz000001", "sz000003"]]
            assert _facts(res_partial, s_ok).total_shares == Decimal("400000000.0")
            assert _facts(res_partial, s_bad_block).total_shares is None
        finally:
            block_plugin.close()
    finally:
        plugin.close()
