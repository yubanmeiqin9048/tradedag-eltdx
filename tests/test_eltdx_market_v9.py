from datetime import date, datetime, timedelta
from decimal import Decimal
from threading import Barrier, Event, get_ident
from types import SimpleNamespace as Row
from unittest.mock import Mock

import pytest
from eltdx.exceptions import EltdxError, ResponseTimeoutError, TransportError
from eltdx.models import AuctionPoint, AuctionSeries
from helpers import BEIJING, END, STOCK, Clock, open_capability, record, sdk
from tradedag_sdk import (
    HistoricalDailyBars,
    HistoricalDailyMoneyFlow,
    HistoricalDailyMoneyFlows,
    HistoricalIntraday,
    HistoricalOpeningAuction,
    Problem,
    Rejected,
    Security,
)

SH_STOCK = Security("SH", "600519")
ETF = Security("SH", "510300")
ETF_551 = Security("SH", "551000")
HS300 = Security("SH", "000300")


def _kline(
    at: datetime,
    *,
    open_milli: int,
    high_milli: int,
    low_milli: int,
    close_milli: int,
    volume_lots: float | None = 10.0,
    amount: float = 10000.0,
    last_close_price_milli: int | None = None,
) -> Row:
    return Row(
        time=at,
        open=open_milli / 1000.0,
        high=high_milli / 1000.0,
        low=low_milli / 1000.0,
        close=close_milli / 1000.0,
        open_price_milli=open_milli,
        high_price_milli=high_milli,
        low_price_milli=low_milli,
        close_price_milli=close_milli,
        last_close_price_milli=last_close_price_milli,
        volume_lots=volume_lots,
        amount=amount,
    )


def _day_1m_bars(day: date, base_milli: int) -> list[Row]:
    rows: list[Row] = []
    for start_h, start_m in ((9, 30), (13, 0)):
        anchor = datetime(day.year, day.month, day.day, start_h, start_m, tzinfo=BEIJING)
        for minute in range(1, 121):
            milli = base_milli + minute - 1
            rows.append(
                _kline(
                    anchor + timedelta(minutes=minute),
                    open_milli=milli,
                    high_milli=milli + 5,
                    low_milli=milli - 5,
                    close_milli=milli,
                )
            )
    return rows


def _auction_point(
    time_seconds: int,
    *,
    matched_volume: int = 1000,
    unmatched_signed_raw: int = 0,
    price: float = 10.0,
) -> AuctionPoint:
    hour, rem = divmod(time_seconds, 3600)
    minute, second = divmod(rem, 60)
    return AuctionPoint(
        index=0,
        minute_of_day_raw=hour * 60 + minute,
        second_raw=second,
        time_label=f"{hour:02d}:{minute:02d}:{second:02d}",
        time_seconds=time_seconds,
        price=price,
        price_milli=round(price * 1000),
        matched_volume=matched_volume,
        unmatched_signed_raw=unmatched_signed_raw,
        unmatched_volume=abs(unmatched_signed_raw),
        unmatched_direction_raw=1 if unmatched_signed_raw >= 0 else -1,
        reserved_zero_0e=0,
    )


def _auction_series(
    security: Security,
    points: tuple[AuctionPoint, ...],
    trading_date: date | None,
) -> AuctionSeries:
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


def test_historical_price_limits_use_sdk_default_without_upstream_reads() -> None:
    client = sdk()
    mac_reader = Mock()
    plugin, cap = open_capability(Clock(), client, mac_reader=mac_reader)
    try:
        client.reset_mock()
        assert not cap.supports_historical_price_limits
        assert cap.historical_price_limits((STOCK, ETF), date(2026, 11, 19), END) == {}
        assert client.mock_calls == []
        mac_reader.assert_not_called()
    finally:
        plugin.close()


def test_daily_bars_range_returns_lossless_bounds_and_exhausted_start_flags() -> None:
    client = sdk()
    days = [date(2026, 1, 5) + timedelta(days=i) for i in range(10)]
    all_bars = [
        _kline(
            datetime(d.year, d.month, d.day, 9, 30, tzinfo=BEIJING),
            open_milli=10000 + i * 10,
            high_milli=10200 + i * 10,
            low_milli=9900 + i * 10,
            close_milli=10100 + i * 10,
        )
        for i, d in enumerate(days)
    ]

    def get_bars(code: str, *, start: int = 0, count: int = 800, **_kw: object) -> Row:
        chunk = list(reversed(all_bars))[start : start + count][::-1]
        return record(bars=chunk)

    client.bars.get.side_effect = get_bars
    plugin, cap = open_capability(Clock(), client)
    try:
        mid = cap.daily_bars_range((STOCK,), days[3], days[6], END)[STOCK]
        assert isinstance(mid, HistoricalDailyBars)
        assert mid.start_date == days[0]
        assert mid.end_date == days[-1]
        assert mid.exhausted_start is False
        assert [b.trading_date for b in mid.bars] == days

        exhausted = cap.daily_bars_range((STOCK,), date(2025, 1, 1), days[6], END)[STOCK]
        assert isinstance(exhausted, HistoricalDailyBars)
        assert exhausted.start_date == date(2025, 1, 1)
        assert exhausted.end_date == days[-1]
        assert exhausted.exhausted_start is True
        assert [b.trading_date for b in exhausted.bars] == days
    finally:
        plugin.close()


def test_intraday_bars_offset_jump_hits_target_in_one_rpc_and_emits_interior_extra_days() -> None:
    now = datetime(2026, 11, 20, 15, 30, tzinfo=BEIJING)
    deadline = now + timedelta(minutes=1)
    trading_days = [
        date(2026, 11, 6),
        date(2026, 11, 9),
        date(2026, 11, 10),
        date(2026, 11, 11),
        date(2026, 11, 12),
        date(2026, 11, 13),
        date(2026, 11, 16),
        date(2026, 11, 17),
        date(2026, 11, 18),
        date(2026, 11, 19),
        date(2026, 11, 20),
    ]
    all_bars = [row for idx, day in enumerate(trading_days) for row in _day_1m_bars(day, 10000 + idx * 100)]
    starts: list[int] = []

    def get_bars(code: str, *, start: int = 0, count: int = 800, **_kw: object) -> Row:
        starts.append(start)
        chunk = list(reversed(all_bars))[start : start + count][::-1]
        return record(bars=chunk)

    client = sdk()
    client.bars.get.side_effect = get_bars
    plugin, cap = open_capability(Clock(now), client)
    try:
        target = date(2026, 11, 10)
        res = cap.intraday_bars((STOCK,), target, deadline)[STOCK]
        assert isinstance(res, HistoricalIntraday)
        assert res.series_kind == "ohlc"
        assert res.trading_date == target
        assert len(res.bars) == 240
        assert res.previous_close == Decimal("10.22")
        assert starts == [1440]
        assert [d.trading_date for d in res.extra_days] == [date(2026, 11, 11)]
        assert res.extra_days[0].previous_close == Decimal("10.32")
        assert len(res.extra_days[0].bars) == 240
        assert all(d.trading_date < now.date() for d in res.extra_days)
    finally:
        plugin.close()


def test_intraday_bars_overshoot_recovers_back_to_target_without_truncating() -> None:
    now = datetime(2026, 11, 20, 15, 30, tzinfo=BEIJING)
    deadline = now + timedelta(minutes=1)
    trading_days = [
        date(2026, 10, 20),
        date(2026, 10, 21),
        date(2026, 10, 22),
        date(2026, 10, 23),
        date(2026, 10, 26),
        date(2026, 10, 27),
        date(2026, 10, 28),
        date(2026, 10, 29),
        date(2026, 10, 30),
        date(2026, 11, 5),
        date(2026, 11, 6),
        date(2026, 11, 18),
        date(2026, 11, 19),
        date(2026, 11, 20),
    ]
    all_bars = [row for idx, day in enumerate(trading_days) for row in _day_1m_bars(day, 10000 + idx * 100)]
    starts: list[int] = []

    def get_bars(code: str, *, start: int = 0, count: int = 800, **_kw: object) -> Row:
        starts.append(start)
        chunk = list(reversed(all_bars))[start : start + count][::-1]
        return record(bars=chunk)

    client = sdk()
    client.bars.get.side_effect = get_bars
    plugin, cap = open_capability(Clock(now), client)
    try:
        target = date(2026, 11, 6)
        res = cap.intraday_bars((STOCK,), target, deadline)[STOCK]
        assert isinstance(res, HistoricalIntraday)
        assert res.series_kind == "ohlc"
        assert res.trading_date == target
        assert len(res.bars) == 240
        assert res.bars[0].start == datetime(2026, 11, 6, 9, 30, tzinfo=BEIJING)
        assert res.bars[-1].end == datetime(2026, 11, 6, 15, 0, tzinfo=BEIJING)
        assert starts[0] == 2160
        assert any(s < starts[0] for s in starts[1:])
        assert all(d.trading_date < now.date() for d in res.extra_days)
    finally:
        plugin.close()


def test_intraday_bars_never_emits_today_in_extra_days_and_confirms_suspended_without_gap() -> None:
    midday = datetime(2026, 11, 20, 11, 56, tzinfo=BEIJING)
    deadline = midday + timedelta(minutes=1)
    d1 = date(2026, 11, 16)
    d2 = date(2026, 11, 17)
    d3_suspended = date(2026, 11, 18)
    d4 = date(2026, 11, 19)
    d5_today = date(2026, 11, 20)
    all_bars = [
        *_day_1m_bars(d1, 10000),
        *_day_1m_bars(d2, 10200),
        *_day_1m_bars(d4, 10400),
        _kline(
            datetime(2026, 11, 20, 11, 29, tzinfo=BEIJING),
            open_milli=10500,
            high_milli=10520,
            low_milli=10490,
            close_milli=10510,
        ),
        _kline(
            datetime(2026, 11, 20, 13, 0, tzinfo=BEIJING),
            open_milli=10510,
            high_milli=10530,
            low_milli=10500,
            close_milli=10520,
        ),
    ]

    def get_bars(code: str, *, start: int = 0, count: int = 800, **_kw: object) -> Row:
        chunk = list(reversed(all_bars))[start : start + count][::-1]
        return record(bars=chunk)

    client = sdk()
    client.bars.get.side_effect = get_bars
    plugin, cap = open_capability(Clock(midday), client)
    try:
        suspended = cap.intraday_bars((STOCK,), d3_suspended, deadline)[STOCK]
        assert isinstance(suspended, HistoricalIntraday)
        assert suspended.series_kind == "ohlc"
        assert suspended.bars == ()
        assert suspended.open_price is None
        assert suspended.previous_close == Decimal("10.32")
        assert d5_today not in {d.trading_date for d in suspended.extra_days}
        assert {d.trading_date for d in suspended.extra_days} == {d2, d4}

        today = cap.intraday_bars((STOCK,), d5_today, deadline)[STOCK]
        assert isinstance(today, HistoricalIntraday)
        assert today.bars[-1].end == datetime(2026, 11, 20, 11, 30, tzinfo=BEIJING)
        assert d5_today not in {d.trading_date for d in today.extra_days}
    finally:
        plugin.close()


def test_daily_money_flows_routes_recent_to_daily_falls_back_to_history_and_skips_non_stocks() -> None:
    clock = Clock(datetime(2026, 11, 20, 16, 0, tzinfo=BEIJING))
    deadline = clock.now() + timedelta(minutes=1)
    s_hit = STOCK
    s_fallback = SH_STOCK
    start_d = date(2026, 11, 17)
    end_d = date(2026, 11, 19)

    client = sdk()
    client.money_flow.daily.return_value = Row(
        blocks=(
            Row(
                full_code="sz000001",
                records=(
                    Row(date=date(2026, 11, 20), main_net=3000.0),
                    Row(date=date(2026, 11, 18), main_net=-1500.5),
                    Row(date=date(2026, 11, 16), main_net=2000.0),
                ),
            ),
            Row(
                full_code="sh600519",
                records=(Row(date=date(2026, 11, 19), main_net=8888.0),),
            ),
        )
    )
    client.money_flow.history.return_value = Row(
        code="sh600519",
        rows=(
            {"N001": "2026-11-18", "N002": "600519", "N004": "4500.25"},
            {"N001": "2026-11-17", "N002": "600519", "N004": "-1000.0"},
        ),
    )

    plugin, cap = open_capability(clock, client)
    try:
        with pytest.raises(Rejected) as invalid:
            cap.daily_money_flows((s_hit,), end_d, start_d, deadline)
        assert invalid.value.problem.code == "invalid"

        out = cap.daily_money_flows((s_hit, s_fallback, ETF, HS300, Security("SH", "510301")), start_d, end_d, deadline)
        client.money_flow.daily.assert_called_once_with(["sz000001", "sh600519"])
        client.money_flow.history.assert_called_once_with("sh600519", days=60)

        hit_res = out[s_hit]
        assert isinstance(hit_res, HistoricalDailyMoneyFlows)
        assert hit_res.start_date == date(2026, 11, 16)
        assert hit_res.end_date == date(2026, 11, 20)
        assert hit_res.exhausted_start is False
        assert hit_res.flows == (
            HistoricalDailyMoneyFlow(date(2026, 11, 16), Decimal("2000.0")),
            HistoricalDailyMoneyFlow(date(2026, 11, 18), Decimal("-1500.5")),
            HistoricalDailyMoneyFlow(date(2026, 11, 20), Decimal("3000.0")),
        )

        fb_res = out[s_fallback]
        assert isinstance(fb_res, HistoricalDailyMoneyFlows)
        assert fb_res.start_date == date(2026, 11, 17)
        assert fb_res.end_date == date(2026, 11, 19)
        assert fb_res.exhausted_start is True
        assert fb_res.flows == (
            HistoricalDailyMoneyFlow(date(2026, 11, 17), Decimal("-1000.0")),
            HistoricalDailyMoneyFlow(date(2026, 11, 18), Decimal("4500.25")),
            HistoricalDailyMoneyFlow(date(2026, 11, 19), Decimal("8888.0")),
        )

        for non_stock in (ETF, HS300):
            ns_res = out[non_stock]
            assert isinstance(ns_res, HistoricalDailyMoneyFlows)
            assert ns_res.flows == ()
            assert ns_res.exhausted_start is True

        bad_sec = Security("SH", "510301")
        bad_res = out[bad_sec]
        assert isinstance(bad_res, Problem) and bad_res.code == "unsupported"
    finally:
        plugin.close()


def test_daily_money_flows_older_range_uses_history_directly_isolates_soft_errors_and_propagates_transport() -> None:
    clock = Clock(datetime(2026, 11, 20, 16, 0, tzinfo=BEIJING))
    deadline = clock.now() + timedelta(minutes=1)
    start_d = date(2026, 10, 1)
    end_d = date(2026, 11, 19)
    s_ok = STOCK
    s_exhausted = SH_STOCK
    s_bad = Security("SZ", "000002")

    client = sdk()
    history_calls: list[str | list[str]] = []

    def fake_history(code: str | list[str], *, days: int = 60) -> object:
        assert days == 60
        history_calls.append(code)
        if isinstance(code, list):
            return {
                "sz000001": Row(
                    code="sz000001",
                    rows=(
                        {"N001": "2026-11-19", "N002": "000001", "N004": "100"},
                        {"N001": "2026-09-25", "N002": "000001", "N004": "-50"},
                    ),
                ),
                "sh600519": Row(
                    code="sh600519",
                    rows=({"N001": "2026-10-08", "N002": "600519", "N004": "200"},),
                ),
                "sz000002": Row(
                    code="sz999999",
                    rows=({"N001": "2026-10-08", "N002": "999999", "N004": "1"},),
                ),
            }
        raise AssertionError("should not fall back to serial single calls")

    client.money_flow.history.side_effect = fake_history
    plugin, cap = open_capability(clock, client)
    try:
        out = cap.daily_money_flows((s_ok, s_exhausted, s_bad), start_d, end_d, deadline)
        client.money_flow.daily.assert_not_called()
        assert history_calls == [["sz000001", "sh600519", "sz000002"]]

        ok_res = out[s_ok]
        assert isinstance(ok_res, HistoricalDailyMoneyFlows)
        assert ok_res.start_date == date(2026, 9, 25)
        assert ok_res.end_date == end_d
        assert ok_res.exhausted_start is False

        ex_res = out[s_exhausted]
        assert isinstance(ex_res, HistoricalDailyMoneyFlows)
        assert ex_res.start_date == start_d
        assert ex_res.exhausted_start is True

        bad_res = out[s_bad]
        assert isinstance(bad_res, Problem) and bad_res.code == "read_failed"

        transport_calls: list[object] = []

        def failing_history(code: str | list[str], *, days: int = 60) -> object:
            transport_calls.append(code)
            raise ResponseTimeoutError("7615 timed out")

        client.money_flow.history.side_effect = failing_history
        with pytest.raises(Rejected) as timed_out:
            cap.daily_money_flows((s_ok, s_exhausted), start_d, end_d, deadline)
        assert timed_out.value.problem.code == "timeout"
        assert len(transport_calls) == 2
        assert all(isinstance(call, list) for call in transport_calls)
    finally:
        plugin.close()


def test_opening_auctions_parses_concurrently_for_stocks_etfs_skips_indices_and_isolates_errors() -> None:
    target_day = date(2026, 11, 19)
    clock = Clock(datetime(2026, 11, 20, 10, 0, tzinfo=BEIJING))
    deadline = clock.now() + timedelta(minutes=1)
    s_stock = STOCK
    s_etf = ETF_551
    s_empty = SH_STOCK
    s_bad = Security("SZ", "000002")

    client = sdk()
    client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        []
        if start
        else [
            Row(exchange="sh", code="551000", name="样本551ETF", category="etf", multiple=100, decimal=3),
            Row(exchange="sh", code="600519", name="贵州茅台", category="a_share", multiple=100, decimal=2),
            Row(exchange="sh", code="000300", name="沪深300", category="index", multiple=100, decimal=2),
        ]
        if market == "sh"
        else [
            Row(exchange="sz", code="000001", name="平安银行", category="a_share", multiple=100, decimal=2),
            Row(exchange="sz", code="000002", name="万科A", category="a_share", multiple=100, decimal=2),
        ]
    )
    barrier = Barrier(4, timeout=3.0)
    seen_threads: set[int] = set()

    def series_side_effect(code: str, *, date: date | None = None) -> AuctionSeries:
        seen_threads.add(get_ident())
        barrier.wait()
        if code == "sz000001":
            return _auction_series(
                s_stock,
                (
                    _auction_point(33900, matched_volume=320, unmatched_signed_raw=-450, price=11.42),
                    _auction_point(53995, matched_volume=999, unmatched_signed_raw=888, price=11.50),
                ),
                trading_date=date,
            )
        if code == "sh551000":
            return _auction_series(
                s_etf,
                (_auction_point(33895, matched_volume=150, unmatched_signed_raw=250, price=3.842),),
                trading_date=date,
            )
        if code == "sh600519":
            return _auction_series(s_empty, (), trading_date=date)
        if code == "sz000002":
            raise EltdxError("auction decode error")
        raise AssertionError(f"unexpected code {code}")

    client.auctions.series.side_effect = series_side_effect
    plugin, cap = open_capability(clock, client)
    try:
        out = cap.opening_auctions((s_stock, s_etf, s_empty, s_bad, HS300), target_day, deadline)
        assert len(seen_threads) >= 2

        st = out[s_stock]
        assert isinstance(st, HistoricalOpeningAuction)
        assert st.price == Decimal("11.42")
        assert st.matched_shares == 32000
        assert st.unmatched_shares == -45000
        assert st.unmatched_amount == Decimal("-513900.00")

        etf_res = out[s_etf]
        assert isinstance(etf_res, HistoricalOpeningAuction)
        assert etf_res.price == Decimal("3.842")
        assert etf_res.matched_shares == 15000
        assert etf_res.unmatched_shares == 25000
        assert etf_res.unmatched_amount == Decimal("96050.000")

        empty_res = out[s_empty]
        assert isinstance(empty_res, HistoricalOpeningAuction)
        assert (
            empty_res.price is None
            and empty_res.matched_shares is None
            and empty_res.unmatched_shares is None
            and empty_res.unmatched_amount is None
        )

        bad_res = out[s_bad]
        assert isinstance(bad_res, Problem) and bad_res.code == "read_failed"

        idx_res = out[HS300]
        assert isinstance(idx_res, HistoricalOpeningAuction)
        assert idx_res.price is None and idx_res.matched_shares is None
    finally:
        plugin.close()


def test_opening_auctions_skips_before_0925_and_propagates_transport_and_stop() -> None:
    early_clock = Clock(datetime(2026, 11, 20, 9, 20, tzinfo=BEIJING))
    client = sdk()
    plugin, cap = open_capability(early_clock, client)
    try:
        pre = cap.opening_auctions((STOCK,), date(2026, 11, 20), early_clock.now() + timedelta(minutes=1))[STOCK]
        assert isinstance(pre, HistoricalOpeningAuction)
        assert pre.price is None and pre.matched_shares is None
        client.auctions.series.assert_not_called()
    finally:
        plugin.close()

    client2 = sdk()
    client2.auctions.series.side_effect = TransportError("auction pool broken")
    plugin2, cap2 = open_capability(Clock(), client2)
    try:
        with pytest.raises(Rejected) as transport_err:
            cap2.opening_auctions((STOCK, SH_STOCK), date(2026, 11, 19), END)
        assert transport_err.value.problem.code == "read_failed"

        stop = Event()
        stop.set()
        with pytest.raises(Rejected) as stopped:
            cap2.opening_auctions((STOCK,), date(2026, 11, 19), END, stop=stop)
        assert stopped.value.problem.code == "timeout"
    finally:
        plugin2.close()


def test_opening_auctions_handles_zero_unmatched_zero_price_wrong_date_and_bad_etf_directory() -> None:
    target_day = date(2026, 11, 19)
    s_zero = STOCK
    s_no_price = SH_STOCK
    s_wrong_date = Security("SZ", "000002")
    client = sdk()
    client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        []
        if start
        else [
            Row(exchange="sh", code="551000", name="错位ETF", category="etf", multiple=100, decimal=2),
            Row(exchange="sh", code="600519", name="贵州茅台", category="a_share", multiple=100, decimal=2),
        ]
        if market == "sh"
        else [
            Row(exchange="sz", code="000001", name="平安银行", category="a_share", multiple=100, decimal=2),
            Row(exchange="sz", code="000002", name="万科A", category="a_share", multiple=100, decimal=2),
        ]
    )

    def series_side_effect(code: str, *, date: date | None = None) -> AuctionSeries:
        if code == "sz000001":
            return _auction_series(
                s_zero,
                (_auction_point(33900, matched_volume=100, unmatched_signed_raw=0, price=0.0),),
                trading_date=date,
            )
        if code == "sh600519":
            return _auction_series(
                s_no_price,
                (_auction_point(33900, matched_volume=0, unmatched_signed_raw=50, price=0.0),),
                trading_date=date,
            )
        if code == "sz000002":
            return _auction_series(
                s_wrong_date,
                (_auction_point(33900, matched_volume=100, unmatched_signed_raw=10, price=10.0),),
                trading_date=date - timedelta(days=1) if date is not None else None,
            )
        raise AssertionError(f"unexpected code {code}")

    client.auctions.series.side_effect = series_side_effect
    plugin, cap = open_capability(Clock(), client)
    try:
        out = cap.opening_auctions((s_zero, s_no_price, s_wrong_date, ETF_551), target_day, END)
        z_res = out[s_zero]
        assert isinstance(z_res, HistoricalOpeningAuction)
        assert z_res.price is None
        assert z_res.matched_shares == 10000
        assert z_res.unmatched_shares == 0
        assert z_res.unmatched_amount == Decimal(0)

        np_res = out[s_no_price]
        assert isinstance(np_res, HistoricalOpeningAuction)
        assert np_res.price is None
        assert np_res.unmatched_shares == 5000
        assert np_res.unmatched_amount is None

        wd_res = out[s_wrong_date]
        assert isinstance(wd_res, Problem) and wd_res.code == "read_failed"

        etf_res = out[ETF_551]
        assert isinstance(etf_res, Problem) and etf_res.code == "read_failed"
    finally:
        plugin.close()


def test_daily_money_flows_chunks_history_at_40_and_isolates_batch_soft_error() -> None:
    clock = Clock(datetime(2026, 11, 20, 16, 0, tzinfo=BEIJING))
    deadline = clock.now() + timedelta(minutes=1)
    start_d = date(2026, 10, 1)
    end_d = date(2026, 11, 19)
    many = tuple(Security("SZ", f"{i:06d}") for i in range(1, 43))
    client = sdk()
    chunk_sizes: list[int] = []

    def chunked_history(code: str | list[str], *, days: int = 60) -> object:
        assert days == 60
        if isinstance(code, list):
            chunk_sizes.append(len(code))
            return {
                item: Row(code=item, rows=({"N001": "2026-10-10", "N002": item[2:], "N004": "10"},)) for item in code
            }
        raise AssertionError("unexpected scalar")

    client.money_flow.history.side_effect = chunked_history
    plugin, cap = open_capability(clock, client)
    try:
        out = cap.daily_money_flows(many, start_d, end_d, deadline)
        assert chunk_sizes == [40, 2]
        assert all(isinstance(out[sec], HistoricalDailyMoneyFlows) for sec in many)

        s_ok, s_bad = many[0], many[1]

        def flaky_batch(code: str | list[str], *, days: int = 60) -> object:
            if isinstance(code, list):
                raise EltdxError("batch parse error")
            if code == "sz000002":
                raise EltdxError("single parse error")
            return Row(code=code, rows=({"N001": "2026-09-25", "N002": code[2:], "N004": "123"},))

        client.money_flow.history.side_effect = flaky_batch
        isolated = cap.daily_money_flows((s_ok, s_bad), start_d, end_d, deadline)
        ok_entry = isolated[s_ok]
        bad_entry = isolated[s_bad]
        assert isinstance(ok_entry, HistoricalDailyMoneyFlows) and ok_entry.exhausted_start is False
        assert isinstance(bad_entry, Problem) and bad_entry.code == "read_failed"
    finally:
        plugin.close()


def test_intraday_bars_stitches_older_and_newer_page_boundaries_after_offset_jump() -> None:
    now = datetime(2026, 11, 20, 11, 30, tzinfo=BEIJING)
    deadline = now + timedelta(minutes=1)
    morning_today = _day_1m_bars(date(2026, 11, 20), 10900)[:120]

    older_straddle_days = [
        date(2026, 11, 12),
        date(2026, 11, 13),
        date(2026, 11, 16),
        date(2026, 11, 17),
        date(2026, 11, 18),
        date(2026, 11, 19),
    ]
    all_bars_older = [
        *(row for idx, day in enumerate(older_straddle_days) for row in _day_1m_bars(day, 10000 + idx * 100)),
        *morning_today,
    ]
    starts: list[int] = []

    def get_bars_older(code: str, *, start: int = 0, count: int = 800, **_kw: object) -> Row:
        starts.append(start)
        chunk = list(reversed(all_bars_older))[start : start + count][::-1]
        return record(bars=chunk)

    client = sdk()
    client.bars.get.side_effect = get_bars_older
    plugin, cap = open_capability(Clock(now), client)
    try:
        target = date(2026, 11, 16)
        res = cap.intraday_bars((STOCK,), target, deadline)[STOCK]
        assert isinstance(res, HistoricalIntraday)
        assert res.series_kind == "ohlc"
        assert res.trading_date == target
        assert len(res.bars) == 240
        assert res.bars[0].start == datetime(2026, 11, 16, 9, 30, tzinfo=BEIJING)
        assert res.bars[-1].end == datetime(2026, 11, 16, 15, 0, tzinfo=BEIJING)
        assert starts == [240, 1040]

        newer_straddle_days = [
            date(2026, 11, 11),
            date(2026, 11, 12),
            date(2026, 11, 13),
            date(2026, 11, 16),
            date(2026, 11, 18),
            date(2026, 11, 19),
        ]
        all_bars_newer = [
            *(row for idx, day in enumerate(newer_straddle_days) for row in _day_1m_bars(day, 10000 + idx * 100)),
            *morning_today,
        ]
        starts.clear()

        def get_bars_newer(code: str, *, start: int = 0, count: int = 800, **_kw: object) -> Row:
            starts.append(start)
            chunk = list(reversed(all_bars_newer))[start : start + count][::-1]
            return record(bars=chunk)

        client.bars.get.side_effect = get_bars_newer
        target_newer = date(2026, 11, 13)
        res_newer = cap.intraday_bars((STOCK,), target_newer, deadline)[STOCK]
        assert isinstance(res_newer, HistoricalIntraday)
        assert res_newer.series_kind == "ohlc"
        assert res_newer.trading_date == target_newer
        assert len(res_newer.bars) == 240
        assert res_newer.bars[0].start == datetime(2026, 11, 13, 9, 30, tzinfo=BEIJING)
        assert res_newer.bars[-1].end == datetime(2026, 11, 13, 15, 0, tzinfo=BEIJING)
        assert starts == [960, 160]
    finally:
        plugin.close()
