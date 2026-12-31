from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from threading import Event
from types import SimpleNamespace as Row

import pytest
from eltdx.exceptions import EltdxError, ResponseTimeoutError, TransportError
from helpers import BEIJING, END, START, STOCK, Clock, open_capability, record, sdk
from tradedag_sdk import (
    CapitalChanges,
    CorporateAction,
    HistoricalDailyBars,
    HistoricalIntraday,
    Problem,
    Rejected,
    Security,
)

ETF = Security("SH", "510300")
ETF_551 = Security("SH", "551000")
HS300 = Security("SH", "000300")


def test_capital_changes_parses_xdxr_and_share_changes_sorted_by_ex_date() -> None:
    client = sdk()
    client.corporate.capital_changes.return_value = record(
        records=[
            record(
                date=date(2024, 7, 1),
                category_raw=5,
                c1_value=100_000_000.0,
                c2_value=120_000_000.0,
                c3_value=110_000_000.0,
                c4_value=130_000_000.0,
            ),
            record(
                date=date(2023, 6, 15),
                category_raw=1,
                c1_value=2.5,
                c2_value=8.0,
                c3_value=3.0,
                c4_value=1.5,
            ),
            record(
                date=date(2023, 6, 15),
                category_raw=2,
                c1_value=0.0,
                c2_value=0.0,
                c3_value=95_000_000.0,
                c4_value=100_000_000.0,
            ),
            record(
                date=date(2024, 1, 10),
                category_raw=13,
                c1_value=1.0,
                c2_value=2.0,
                c3_value=3.0,
                c4_value=4.0,
            ),
            record(
                date=date(2025, 5, 20),
                category_raw=10,
                c1_value=0.0,
                c2_value=0.0,
                c3_value=0.0,
                c4_value=135_000_000.0,
            ),
        ]
    )
    plugin, cap = open_capability(Clock(), client)
    try:
        result = cap.capital_changes((STOCK,), END)[STOCK]
        assert isinstance(result, CapitalChanges)
        assert result.security == STOCK
        assert result.stamp.source == "eltdx"
        assert result.actions == (
            CorporateAction(
                ex_date=date(2023, 6, 15),
                cash_dividend_per_10=Decimal("2.5"),
                bonus_shares_per_10=Decimal("3.0"),
                rights_shares_per_10=Decimal("1.5"),
                rights_price=Decimal("8.0"),
            ),
            CorporateAction(
                ex_date=date(2023, 6, 15),
                circulating_shares_after=Decimal("95000000.0"),
                total_shares_after=Decimal("100000000.0"),
            ),
            CorporateAction(
                ex_date=date(2024, 7, 1),
                circulating_shares_after=Decimal("110000000.0"),
                total_shares_after=Decimal("130000000.0"),
            ),
            CorporateAction(
                ex_date=date(2025, 5, 20),
                circulating_shares_after=None,
                total_shares_after=Decimal("135000000.0"),
            ),
        )
        client.corporate.capital_changes.assert_called_once_with("sz000001")
    finally:
        plugin.close()


def test_capital_changes_returns_empty_for_indices_without_upstream_call() -> None:
    client = sdk()
    plugin, cap = open_capability(Clock(), client)
    try:
        result = cap.capital_changes((HS300,), END)[HS300]
        assert isinstance(result, CapitalChanges)
        assert result.security == HS300
        assert result.actions == ()
        client.corporate.capital_changes.assert_not_called()
    finally:
        plugin.close()


def test_capital_changes_supports_etf_and_rejects_identity_or_date_mismatch() -> None:
    client = sdk()
    client.corporate.capital_changes.return_value = Row(
        exchange="sh",
        code="510300",
        market_id=1,
        records=[
            Row(
                exchange="sh",
                code="510300",
                market_id=1,
                date=date(2024, 12, 20),
                category_raw=1,
                c1_value=0.65,
                c2_value=0.0,
                c3_value=0.0,
                c4_value=0.0,
            )
        ],
    )
    plugin, cap = open_capability(Clock(), client)
    try:
        result = cap.capital_changes((ETF,), END)[ETF]
        assert isinstance(result, CapitalChanges)
        assert result.security == ETF
        assert result.actions == (CorporateAction(ex_date=date(2024, 12, 20), cash_dividend_per_10=Decimal("0.65")),)

        client.corporate.capital_changes.return_value = Row(
            exchange="sh",
            code="510300",
            market_id=1,
            records=[
                Row(
                    exchange="sh",
                    code="510300",
                    market_id=1,
                    date=None,
                    category_raw=1,
                    c1_value=0.5,
                    c2_value=0.0,
                    c3_value=0.0,
                    c4_value=0.0,
                )
            ],
        )
        missing_date = cap.capital_changes((ETF,), END)[ETF]
        assert isinstance(missing_date, Problem) and missing_date.code == "read_failed"

        client.corporate.capital_changes.return_value = Row(
            exchange="sz",
            code="000001",
            market_id=0,
            records=[],
        )
        wrong_id = cap.capital_changes((ETF,), END)[ETF]
        assert isinstance(wrong_id, Problem) and wrong_id.code == "read_failed"
    finally:
        plugin.close()


def _kline(
    at: datetime,
    *,
    open_milli: int,
    high_milli: int,
    low_milli: int,
    close_milli: int,
    volume_lots: float | None = 120.0,
    amount: float = 123456.78,
    last_close_price_milli: int | None = None,
) -> Row:
    return Row(
        time=at,
        open=open_milli / 1000.0 + 1e-9,
        high=high_milli / 1000.0 + 1e-9,
        low=low_milli / 1000.0 - 1e-9,
        close=close_milli / 1000.0 + 1e-9,
        open_price_milli=open_milli,
        high_price_milli=high_milli,
        low_price_milli=low_milli,
        close_price_milli=close_milli,
        last_close_price_milli=last_close_price_milli,
        volume_lots=volume_lots,
        amount=amount,
    )


def test_daily_bars_range_paginates_stops_early_and_uses_milli_prices() -> None:
    client = sdk()
    all_days = [date(2024, 1, 1) + timedelta(days=i) for i in range(1200)]
    all_bars = [
        _kline(
            datetime(d.year, d.month, d.day, 9, 30, tzinfo=BEIJING),
            open_milli=10000 + i * 10,
            high_milli=10500 + i * 10,
            low_milli=9800 + i * 10,
            close_milli=10250 + i * 10,
            volume_lots=50.5,
            amount=51234.5,
        )
        for i, d in enumerate(all_days)
    ]
    calls: list[tuple[int, int, str]] = []

    def get_bars(
        code: str,
        *,
        period: str,
        adjust: str,
        start: int,
        count: int,
        all_pages: bool,
        bar_time: str,
    ) -> Row:
        assert (code, period, adjust, all_pages, bar_time) == ("sz000001", "day", "none", False, "start")
        calls.append((start, count, adjust))
        chunk = list(reversed(all_bars))[start : start + count][::-1]
        return record(bars=chunk)

    client.bars.get.side_effect = get_bars
    plugin, cap = open_capability(Clock(), client)
    try:
        start_d = all_days[395]
        end_d = all_days[405]
        result = cap.daily_bars_range((STOCK,), start_d, end_d, END)[STOCK]
        assert isinstance(result, HistoricalDailyBars)
        assert result.security == STOCK
        assert result.start_date == all_days[0]
        assert result.end_date == all_days[-1]
        assert result.delisted is False
        assert result.exhausted_start is False
        assert len(result.bars) == 1200
        assert [b.trading_date for b in result.bars] == all_days
        assert result.bars[395].open == Decimal("13.95")
        assert result.bars[395].close == Decimal("14.20")
        assert result.bars[395].volume_shares == Decimal("5050.0")
        assert result.bars[395].amount == Decimal("51234.5")
        assert calls == [(0, 800, "none"), (800, 800, "none")]
        client.delisted_bars.get.assert_not_called()
    finally:
        plugin.close()


def test_short_intermediate_pages_under_800_continue_until_empty_page() -> None:
    client = sdk()
    daily_pages = {
        0: [
            _kline(
                datetime(2025, 3, 4, 9, 30, tzinfo=BEIJING),
                open_milli=10300,
                high_milli=10400,
                low_milli=10250,
                close_milli=10350,
            ),
            _kline(
                datetime(2025, 3, 5, 9, 30, tzinfo=BEIJING),
                open_milli=10350,
                high_milli=10500,
                low_milli=10300,
                close_milli=10450,
            ),
        ],
        2: [
            _kline(
                datetime(2025, 3, 2, 9, 30, tzinfo=BEIJING),
                open_milli=10100,
                high_milli=10200,
                low_milli=10050,
                close_milli=10150,
            ),
            _kline(
                datetime(2025, 3, 3, 9, 30, tzinfo=BEIJING),
                open_milli=10150,
                high_milli=10300,
                low_milli=10100,
                close_milli=10250,
            ),
        ],
        4: [
            _kline(
                datetime(2025, 3, 1, 9, 30, tzinfo=BEIJING),
                open_milli=10000,
                high_milli=10100,
                low_milli=9950,
                close_milli=10050,
            ),
        ],
    }
    minute_pages = {
        0: [
            _kline(
                datetime(2026, 11, 20, 9, 31, tzinfo=BEIJING),
                open_milli=10300,
                high_milli=10350,
                low_milli=10280,
                close_milli=10320,
            ),
        ],
        1: [
            _kline(
                datetime(2026, 11, 19, 9, 32, tzinfo=BEIJING),
                open_milli=10150,
                high_milli=10220,
                low_milli=10130,
                close_milli=10200,
            ),
        ],
        2: [
            _kline(
                datetime(2026, 11, 18, 15, 0, tzinfo=BEIJING),
                open_milli=9980,
                high_milli=10020,
                low_milli=9970,
                close_milli=10000,
            ),
            _kline(
                datetime(2026, 11, 19, 9, 31, tzinfo=BEIJING),
                open_milli=10100,
                high_milli=10160,
                low_milli=10080,
                close_milli=10150,
            ),
        ],
    }
    daily_starts: list[int] = []
    minute_starts: list[int] = []

    def get_bars(code: str, *, period: str, start: int = 0, **_kwargs: object) -> Row:
        if period == "day":
            daily_starts.append(start)
            return record(bars=daily_pages.get(start, []))
        minute_starts.append(start)
        return record(bars=minute_pages.get(start, []))

    client.bars.get.side_effect = get_bars
    plugin, cap = open_capability(Clock(), client)
    try:
        daily = cap.daily_bars_range((STOCK,), date(2025, 3, 1), date(2025, 3, 5), END)[STOCK]
        assert isinstance(daily, HistoricalDailyBars)
        assert daily.exhausted_start is True
        assert daily_starts == [0, 2, 4, 5]
        assert [b.trading_date for b in daily.bars] == [
            date(2025, 3, 1),
            date(2025, 3, 2),
            date(2025, 3, 3),
            date(2025, 3, 4),
            date(2025, 3, 5),
        ]

        intraday = cap.intraday_bars((STOCK,), date(2026, 11, 19), END)[STOCK]
        assert isinstance(intraday, HistoricalIntraday)
        assert minute_starts == [0, 1, 2]
        assert intraday.series_kind == "ohlc"
        assert intraday.previous_close == Decimal("10.00")
        assert intraday.open_price == Decimal("10.10")
        assert [b.close for b in intraday.bars] == [Decimal("10.15"), Decimal("10.20")]
        client.minutes.history.assert_not_called()
    finally:
        plugin.close()


def test_daily_bars_range_preloads_directory_for_etf_three_decimals_and_supports_index() -> None:
    events: list[str] = []
    client = sdk()

    def list_codes(market: str, start: int = 0, limit: int = 1600) -> list[Row]:
        if start:
            return []
        events.append(f"codes:{market}")
        return [
            Row(exchange="sh", code="551000", name="样本551ETF", category="etf", multiple=100, decimal=3),
            Row(exchange="sh", code="000300", name="沪深300", category="index", multiple=100, decimal=2),
        ]

    def get_bars(code: str, **kwargs: object) -> Row:
        events.append(f"bars:{code}")
        if kwargs.get("start"):
            return Row(exchange="sh", code=code[2:], market_id=1, bars=[])
        if code == "sh551000":
            return Row(
                exchange="sh",
                code="551000",
                market_id=1,
                bars=[
                    _kline(
                        datetime(2025, 3, 10, 9, 30, tzinfo=BEIJING),
                        open_milli=3841,
                        high_milli=3865,
                        low_milli=3830,
                        close_milli=3842,
                        volume_lots=200,
                        amount=76840.0,
                    )
                ],
            )
        return Row(
            exchange="sh",
            code="000300",
            market_id=1,
            bars=[
                _kline(
                    datetime(2025, 3, 10, 9, 30, tzinfo=BEIJING),
                    open_milli=3900120,
                    high_milli=3920500,
                    low_milli=3880000,
                    close_milli=3915250,
                    volume_lots=99999,
                    amount=250000000000.0,
                )
            ],
        )

    client.codes.list.side_effect = list_codes
    client.bars.get.side_effect = get_bars
    plugin, cap = open_capability(Clock(), client)
    try:
        etf_res = cap.daily_bars_range((ETF_551,), date(2025, 3, 1), date(2025, 3, 31), END)[ETF_551]
        assert isinstance(etf_res, HistoricalDailyBars)
        assert events[:2] == ["codes:sh", "bars:sh551000"]
        assert len(etf_res.bars) == 1
        assert etf_res.bars[0].open == Decimal("3.841")
        assert etf_res.bars[0].close == Decimal("3.842")
        assert etf_res.bars[0].volume_shares == Decimal(20000)

        idx_res = cap.daily_bars_range((HS300,), date(2025, 3, 1), date(2025, 3, 31), END)[HS300]
        assert isinstance(idx_res, HistoricalDailyBars)
        assert len(idx_res.bars) == 1
        assert idx_res.bars[0].close == Decimal("3915.25")
        assert idx_res.bars[0].volume_shares is None
        assert idx_res.bars[0].amount == Decimal("250000000000.0")
    finally:
        plugin.close()


def test_daily_bars_range_falls_back_to_delisted_bars_for_ordinary_stock() -> None:
    delisted_stock = Security("SZ", "000018")
    client = sdk()
    client.bars.get.return_value = Row(exchange="sz", code="000018", market_id=0, bars=[])
    delisted_page_0 = [
        _kline(
            datetime(2022, 6, 1, 0, 0, tzinfo=BEIJING),
            open_milli=1200,
            high_milli=1250,
            low_milli=1180,
            close_milli=1230,
            volume_lots=300,
            amount=36900.0,
        ),
        _kline(
            datetime(2022, 6, 2, 0, 0, tzinfo=BEIJING),
            open_milli=1230,
            high_milli=1260,
            low_milli=1190,
            close_milli=1210,
            volume_lots=150,
            amount=18150.0,
        ),
        _kline(
            datetime(2022, 6, 10, 0, 0, tzinfo=BEIJING),
            open_milli=1100,
            high_milli=1120,
            low_milli=1050,
            close_milli=1080,
            volume_lots=80,
            amount=8640.0,
        ),
    ]
    delisted_calls: list[tuple[str, str, int, int]] = []

    def get_delisted(code: str, *, period: str = "day", start: int = 0, count: int = 800, **_kw: object) -> Row:
        delisted_calls.append((code, period, start, count))
        return Row(exchange="sz", code="000018", market_id=0, bars=delisted_page_0 if start == 0 else [])

    client.delisted_bars.get.side_effect = get_delisted
    plugin, cap = open_capability(Clock(), client)
    try:
        result = cap.daily_bars_range((delisted_stock,), date(2022, 6, 1), date(2022, 6, 5), END)[delisted_stock]
        assert isinstance(result, HistoricalDailyBars)
        assert result.security == delisted_stock
        assert result.delisted is True
        assert result.exhausted_start is True
        assert result.start_date == date(2022, 6, 1)
        assert result.end_date == date(2022, 6, 10)
        assert [b.trading_date for b in result.bars] == [date(2022, 6, 1), date(2022, 6, 2), date(2022, 6, 10)]
        assert result.bars[0].close == Decimal("1.23")
        assert result.bars[0].volume_shares == Decimal(30000)
        assert delisted_calls == [("sz000018", "day", 0, 800), ("sz000018", "day", 3, 800)]

        client.delisted_bars.get.side_effect = None
        client.delisted_bars.get.return_value = Row(exchange="sz", code="000018", market_id=0, bars=[])
        empty_res = cap.daily_bars_range((delisted_stock,), date(2022, 6, 1), date(2022, 6, 5), END)[delisted_stock]
        assert isinstance(empty_res, HistoricalDailyBars)
        assert empty_res.bars == ()
        assert empty_res.delisted is False
        assert empty_res.exhausted_start is True

        with pytest.raises(Rejected) as invalid_range:
            cap.daily_bars_range((delisted_stock,), date(2022, 6, 5), date(2022, 6, 1), END)
        assert invalid_range.value.problem.code == "invalid"

        client.delisted_bars.get.reset_mock()
        client.bars.get.return_value = Row(exchange="sh", code="510300", market_id=1, bars=[])
        etf_empty = cap.daily_bars_range((ETF,), date(2022, 6, 1), date(2022, 6, 5), END)[ETF]
        assert isinstance(etf_empty, HistoricalDailyBars)
        assert etf_empty.bars == () and etf_empty.delisted is False and etf_empty.exhausted_start is True
        client.delisted_bars.get.assert_not_called()
    finally:
        plugin.close()


def test_delisted_bars_paginates_stops_early_isolates_soft_miss_and_propagates_transport() -> None:
    delisted_stock = Security("SZ", "000018")
    client = sdk()
    client.bars.get.return_value = Row(exchange="sz", code="000018", market_id=0, bars=[])
    pages = {
        0: [
            _kline(
                datetime(2022, 6, 6, 0, 0, tzinfo=BEIJING),
                open_milli=1150,
                high_milli=1180,
                low_milli=1120,
                close_milli=1140,
            ),
            _kline(
                datetime(2022, 6, 7, 0, 0, tzinfo=BEIJING),
                open_milli=1140,
                high_milli=1160,
                low_milli=1100,
                close_milli=1110,
            ),
        ],
        2: [
            _kline(
                datetime(2022, 5, 31, 0, 0, tzinfo=BEIJING),
                open_milli=1210,
                high_milli=1240,
                low_milli=1190,
                close_milli=1200,
            ),
            _kline(
                datetime(2022, 6, 1, 0, 0, tzinfo=BEIJING),
                open_milli=1200,
                high_milli=1250,
                low_milli=1180,
                close_milli=1230,
            ),
        ],
        4: [
            _kline(
                datetime(2022, 5, 20, 0, 0, tzinfo=BEIJING),
                open_milli=1300,
                high_milli=1320,
                low_milli=1280,
                close_milli=1290,
            ),
        ],
    }
    starts: list[int] = []

    def paginated_delisted(code: str, *, period: str = "day", start: int = 0, count: int = 800) -> Row:
        assert (code, period, count) == ("sz000018", "day", 800)
        starts.append(start)
        return Row(exchange="sz", code="000018", market_id=0, bars=pages.get(start, []))

    client.delisted_bars.get.side_effect = paginated_delisted
    plugin, cap = open_capability(Clock(), client)
    try:
        res = cap.daily_bars_range((delisted_stock,), date(2022, 6, 1), date(2022, 6, 6), END)[delisted_stock]
        assert isinstance(res, HistoricalDailyBars)
        assert starts == [0, 2]
        assert res.delisted is True
        assert res.exhausted_start is False
        assert res.start_date == date(2022, 5, 31)
        assert res.end_date == date(2022, 6, 7)
        assert [b.trading_date for b in res.bars] == [
            date(2022, 5, 31),
            date(2022, 6, 1),
            date(2022, 6, 6),
            date(2022, 6, 7),
        ]

        stop_between = Event()
        stop_starts: list[int] = []

        def stop_after_first_page(code: str, *, period: str = "day", start: int = 0, count: int = 800) -> Row:
            stop_starts.append(start)
            stop_between.set()
            return Row(exchange="sz", code="000018", market_id=0, bars=pages[0])

        client.delisted_bars.get.side_effect = stop_after_first_page
        with pytest.raises(Rejected) as mid_stopped:
            cap.daily_bars_range((delisted_stock,), date(2022, 6, 1), date(2022, 6, 6), END, stop=stop_between)
        assert mid_stopped.value.problem.code == "timeout"
        assert stop_starts == [0]

        client.delisted_bars.get.side_effect = EltdxError("code not in delisted directory")
        soft_miss = cap.daily_bars_range((delisted_stock,), date(2022, 6, 1), date(2022, 6, 6), END)[delisted_stock]
        assert isinstance(soft_miss, HistoricalDailyBars)
        assert soft_miss.bars == ()
        assert soft_miss.delisted is False

        client.delisted_bars.get.side_effect = TransportError("socket reset")
        with pytest.raises(Rejected) as transport_err:
            cap.daily_bars_range((delisted_stock,), date(2022, 6, 1), date(2022, 6, 6), END)
        assert transport_err.value.problem.code == "read_failed"

        client.delisted_bars.get.side_effect = ResponseTimeoutError("delisted read timed out")
        with pytest.raises(Rejected) as timeout_err:
            cap.daily_bars_range((delisted_stock,), date(2022, 6, 1), date(2022, 6, 6), END)
        assert timeout_err.value.problem.code == "timeout"
    finally:
        plugin.close()


def _minute_points(trading_date: date, *, base_milli: int, step_milli: int = 10, volume: int | None = 5) -> list[Row]:
    points: list[Row] = []
    idx = 0
    for session_start in (
        datetime(trading_date.year, trading_date.month, trading_date.day, 9, 31, tzinfo=BEIJING),
        datetime(trading_date.year, trading_date.month, trading_date.day, 13, 1, tzinfo=BEIJING),
    ):
        for offset in range(120):
            at = session_start + timedelta(minutes=offset)
            milli = base_milli + (idx % 5) * step_milli
            points.append(
                Row(
                    index=idx,
                    time_label=at.strftime("%H:%M"),
                    time=at,
                    price=milli / 1000.0 + 1e-9,
                    price_milli=milli,
                    volume=volume,
                )
            )
            idx += 1
    return points


def test_intraday_bars_prefers_native_1m_ohlc_when_within_window() -> None:
    events: list[str] = []
    client = sdk()

    def list_codes(market: str, start: int = 0, limit: int = 1600) -> list[Row]:
        if start:
            return []
        events.append(f"codes:{market}")
        return [Row(exchange="sz", code="000001", name="平安银行", category="a_share", multiple=100, decimal=2)]

    target_day = date(2026, 11, 19)
    prev_day = date(2026, 11, 18)
    next_day = date(2026, 11, 20)

    bars = [
        _kline(
            datetime(prev_day.year, prev_day.month, prev_day.day, 15, 0, tzinfo=BEIJING),
            open_milli=10000,
            high_milli=10050,
            low_milli=9980,
            close_milli=10020,
            volume_lots=10,
            amount=10020.0,
        ),
        _kline(
            datetime(target_day.year, target_day.month, target_day.day, 9, 31, tzinfo=BEIJING),
            open_milli=10100,
            high_milli=10180,
            low_milli=10080,
            close_milli=10150,
            volume_lots=25,
            amount=25375.0,
        ),
        _kline(
            datetime(target_day.year, target_day.month, target_day.day, 9, 32, tzinfo=BEIJING),
            open_milli=10150,
            high_milli=10200,
            low_milli=10120,
            close_milli=10190,
            volume_lots=30,
            amount=30570.0,
        ),
        _kline(
            datetime(next_day.year, next_day.month, next_day.day, 9, 31, tzinfo=BEIJING),
            open_milli=10200,
            high_milli=10250,
            low_milli=10180,
            close_milli=10220,
            volume_lots=12,
            amount=12264.0,
        ),
    ]

    def get_bars(code: str, **kwargs: object) -> Row:
        events.append(f"bars:{code}:{kwargs['period']}:{kwargs['start']}")
        assert kwargs["period"] == "1m"
        assert kwargs["adjust"] == "none"
        return record(bars=bars if kwargs["start"] == 0 else [])

    client.codes.list.side_effect = list_codes
    client.bars.get.side_effect = get_bars
    plugin, cap = open_capability(Clock(), client)
    try:
        result = cap.intraday_bars((STOCK,), target_day, END)[STOCK]
        assert isinstance(result, HistoricalIntraday)
        assert events[:2] == ["codes:sz", "bars:sz000001:1m:0"]
        assert result.security == STOCK
        assert result.trading_date == target_day
        assert result.series_kind == "ohlc"
        assert result.previous_close == Decimal("10.02")
        assert result.open_price == Decimal("10.10")
        assert len(result.bars) == 2
        assert result.bars[0].start == datetime(2026, 11, 19, 9, 30, tzinfo=BEIJING)
        assert result.bars[0].end == datetime(2026, 11, 19, 9, 31, tzinfo=BEIJING)
        assert result.bars[0].open == Decimal("10.10")
        assert result.bars[0].high == Decimal("10.18")
        assert result.bars[0].low == Decimal("10.08")
        assert result.bars[0].close == Decimal("10.15")
        assert result.bars[0].volume_shares == Decimal(2500)
        assert result.bars[0].amount == Decimal("25375.0")
        assert result.bars[1].close == Decimal("10.19")
        client.minutes.history.assert_not_called()
    finally:
        plugin.close()


def test_intraday_bars_stitches_target_day_split_across_multiple_1m_pages() -> None:
    client = sdk()
    prev_day = date(2026, 11, 16)
    target_day = date(2026, 11, 17)
    newer_days = [date(2026, 11, 18), date(2026, 11, 19), date(2026, 11, 20)]

    def day_1m_bars(day: date, base_milli: int) -> list[Row]:
        rows: list[Row] = []
        for start_h, start_m in ((9, 30), (13, 0)):
            anchor = datetime(day.year, day.month, day.day, start_h, start_m, tzinfo=BEIJING)
            for minute in range(1, 121):
                milli = base_milli + minute - 1
                rows.append(
                    _kline(
                        anchor + timedelta(minutes=minute),
                        open_milli=milli,
                        high_milli=milli + 10,
                        low_milli=milli - 10,
                        close_milli=milli,
                        volume_lots=5,
                        amount=5000.0,
                    )
                )
        return rows

    all_bars = [
        _kline(
            datetime(prev_day.year, prev_day.month, prev_day.day, 15, 0, tzinfo=BEIJING),
            open_milli=9900,
            high_milli=9950,
            low_milli=9880,
            close_milli=9910,
        ),
        *day_1m_bars(target_day, 10000),
        *(bar_row for d in newer_days for bar_row in day_1m_bars(d, 10500)),
    ]
    starts: list[int] = []

    def get_bars(
        code: str,
        *,
        period: str,
        adjust: str,
        start: int,
        count: int,
        all_pages: bool,
        bar_time: str,
    ) -> Row:
        assert (code, period, adjust, all_pages, bar_time) == ("sz000001", "1m", "none", False, "start")
        starts.append(start)
        chunk = list(reversed(all_bars))[start : start + count][::-1]
        return record(bars=chunk)

    client.bars.get.side_effect = get_bars
    plugin, cap = open_capability(Clock(), client)
    try:
        result = cap.intraday_bars((STOCK,), target_day, END)[STOCK]
        assert isinstance(result, HistoricalIntraday)
        assert starts == [240]
        assert result.series_kind == "ohlc"
        assert result.previous_close == Decimal("9.91")
        assert result.open_price == Decimal("10.00")
        assert len(result.bars) == 240
        assert result.bars[0].start == datetime(2026, 11, 17, 9, 30, tzinfo=BEIJING)
        assert result.bars[-1].end == datetime(2026, 11, 17, 15, 0, tzinfo=BEIJING)
        assert [b.start for b in result.bars] == sorted(b.start for b in result.bars)
        assert [extra.trading_date for extra in result.extra_days] == [date(2026, 11, 18)]
        assert len(result.extra_days[0].bars) == 240
        client.minutes.history.assert_not_called()
    finally:
        plugin.close()


def test_intraday_bars_returns_empty_ohlc_when_suspended_day_bracketed_by_1m_window() -> None:
    client = sdk()
    client.bars.get.return_value = record(
        bars=[
            _kline(
                datetime(2026, 11, 17, 15, 0, tzinfo=BEIJING),
                open_milli=10000,
                high_milli=10010,
                low_milli=9990,
                close_milli=10000,
            ),
            _kline(
                datetime(2026, 11, 19, 9, 31, tzinfo=BEIJING),
                open_milli=10200,
                high_milli=10250,
                low_milli=10180,
                close_milli=10220,
            ),
        ]
    )
    plugin, cap = open_capability(Clock(), client)
    try:
        result = cap.intraday_bars((STOCK,), date(2026, 11, 18), END)[STOCK]
        assert isinstance(result, HistoricalIntraday)
        assert result.series_kind == "ohlc"
        assert result.previous_close == Decimal("10.00")
        assert result.open_price is None
        assert result.bars == ()
        client.minutes.history.assert_not_called()
    finally:
        plugin.close()


def test_intraday_bars_falls_back_to_minutes_history_when_target_day_straddles_oldest_1m_buffer_edge() -> None:
    target_day = date(2026, 10, 12)
    next_day = date(2026, 10, 13)
    client = sdk()
    straddling_1m_bars = [
        _kline(
            datetime(target_day.year, target_day.month, target_day.day, 13, 31, tzinfo=BEIJING),
            open_milli=10360,
            high_milli=10400,
            low_milli=10340,
            close_milli=10380,
            last_close_price_milli=10350,
        ),
        _kline(
            datetime(target_day.year, target_day.month, target_day.day, 15, 0, tzinfo=BEIJING),
            open_milli=10420,
            high_milli=10450,
            low_milli=10400,
            close_milli=10440,
        ),
        _kline(
            datetime(next_day.year, next_day.month, next_day.day, 9, 31, tzinfo=BEIJING),
            open_milli=10450,
            high_milli=10500,
            low_milli=10430,
            close_milli=10480,
        ),
    ]
    client.bars.get.side_effect = lambda code, **kwargs: record(bars=straddling_1m_bars if kwargs["start"] == 0 else [])
    client.minutes.history.return_value = Row(
        exchange="sz",
        code="000001",
        market_id=0,
        trading_date=target_day,
        prev_close=9.80,
        open_price=9.85,
        points=tuple(_minute_points(target_day, base_milli=9850, step_milli=10, volume=8)),
    )
    plugin, cap = open_capability(Clock(), client)
    try:
        result = cap.intraday_bars((STOCK,), target_day, END)[STOCK]
        assert isinstance(result, HistoricalIntraday)
        assert result.series_kind == "tick_series"
        assert result.previous_close == Decimal("9.80")
        assert result.open_price == Decimal("9.85")
        assert len(result.bars) == 240
        assert result.bars[0].start == datetime(2026, 10, 12, 9, 30, tzinfo=BEIJING)
        client.minutes.history.assert_called_once_with("sz000001", target_day)
    finally:
        plugin.close()


def test_intraday_bars_falls_back_to_240_point_minutes_history_for_multi_year_stock_etf_and_index() -> None:
    client = sdk()
    old_day = date(2022, 8, 12)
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

    recent_bar = _kline(
        datetime(2026, 11, 19, 15, 0, tzinfo=BEIJING),
        open_milli=10000,
        high_milli=10100,
        low_milli=9950,
        close_milli=10050,
    )

    def get_bars(code: str, **_kwargs: object) -> Row:
        return Row(exchange=code[:2], code=code[2:], market_id=int(code.startswith("sh")), bars=[recent_bar])

    def get_minutes_history(code: str, trading_date: date) -> Row:
        events.append(f"minutes:{code}:{trading_date.isoformat()}")
        if code == "sz000001":
            return Row(
                exchange="sz",
                code="000001",
                market_id=0,
                trading_date=trading_date,
                prev_close=12.34000015258789,
                open_price=None,
                points=tuple(_minute_points(trading_date, base_milli=12400, step_milli=10, volume=7)),
            )
        if code == "sh551000":
            return Row(
                exchange="sh",
                code="551000",
                market_id=1,
                trading_date=trading_date,
                prev_close=3.841999999,
                open_price=3.845,
                points=tuple(_minute_points(trading_date, base_milli=3842, step_milli=1, volume=10)),
            )
        return Row(
            exchange="sh",
            code="000300",
            market_id=1,
            trading_date=trading_date,
            prev_close=4150.25,
            open_price=None,
            points=tuple(_minute_points(trading_date, base_milli=4160000, step_milli=500, volume=999)),
        )

    client.codes.list.side_effect = list_codes
    client.bars.get.side_effect = get_bars
    client.minutes.history.side_effect = get_minutes_history
    plugin, cap = open_capability(Clock(), client)
    try:
        stock_res = cap.intraday_bars((STOCK,), old_day, END)[STOCK]
        assert isinstance(stock_res, HistoricalIntraday)
        assert stock_res.series_kind == "tick_series"
        assert stock_res.trading_date == old_day
        assert stock_res.previous_close == Decimal("12.34")
        assert stock_res.open_price is None
        assert len(stock_res.bars) == 240
        assert stock_res.bars[0].start == datetime(2022, 8, 12, 9, 30, tzinfo=BEIJING)
        assert stock_res.bars[0].end == datetime(2022, 8, 12, 9, 31, tzinfo=BEIJING)
        assert stock_res.bars[119].end == datetime(2022, 8, 12, 11, 30, tzinfo=BEIJING)
        assert stock_res.bars[120].start == datetime(2022, 8, 12, 13, 0, tzinfo=BEIJING)
        assert stock_res.bars[-1].end == datetime(2022, 8, 12, 15, 0, tzinfo=BEIJING)
        assert stock_res.bars[0].open == Decimal("12.40")
        assert stock_res.bars[0].close == Decimal("12.40")
        assert stock_res.bars[0].volume_shares == Decimal(700)
        assert stock_res.bars[0].amount == Decimal("8680.00")

        etf_res = cap.intraday_bars((ETF_551,), old_day, END)[ETF_551]
        assert isinstance(etf_res, HistoricalIntraday)
        assert events.index("codes:sh") < events.index(f"minutes:sh551000:{old_day.isoformat()}")
        assert etf_res.series_kind == "tick_series"
        assert etf_res.previous_close == Decimal("3.842")
        assert etf_res.open_price == Decimal("3.845")
        assert len(etf_res.bars) == 240
        assert etf_res.bars[0].close == Decimal("3.842")
        assert etf_res.bars[1].close == Decimal("3.843")
        assert etf_res.bars[0].volume_shares == Decimal(1000)
        assert etf_res.bars[0].amount == Decimal("3842.00")

        idx_res = cap.intraday_bars((HS300,), old_day, END)[HS300]
        assert isinstance(idx_res, HistoricalIntraday)
        assert idx_res.series_kind == "tick_series"
        assert idx_res.previous_close == Decimal("4150.25")
        assert idx_res.open_price is None
        assert len(idx_res.bars) == 240
        assert idx_res.bars[0].volume_shares is None
        assert idx_res.bars[0].amount is None
    finally:
        plugin.close()


def test_intraday_bars_handles_suspended_minutes_history_and_rejects_bad_date_or_etf_precision() -> None:
    client = sdk()
    old_day = date(2022, 9, 1)
    client.bars.get.return_value = record(bars=[])
    plugin, cap = open_capability(Clock(), client)
    try:
        client.minutes.history.return_value = Row(
            exchange="sz",
            code="000001",
            market_id=0,
            trading_date=old_day,
            prev_close=10.5,
            open_price=None,
            points=(),
        )
        empty_res = cap.intraday_bars((STOCK,), old_day, END)[STOCK]
        assert isinstance(empty_res, HistoricalIntraday)
        assert empty_res.series_kind == "tick_series"
        assert empty_res.previous_close == Decimal("10.50")
        assert empty_res.open_price is None
        assert empty_res.bars == ()

        client.minutes.history.return_value = Row(
            exchange="sz",
            code="000001",
            market_id=0,
            trading_date=old_day,
            prev_close=10.5,
            open_price=None,
            points=tuple(_minute_points(old_day, base_milli=10500, step_milli=0, volume=0)),
        )
        zero_vol_res = cap.intraday_bars((STOCK,), old_day, END)[STOCK]
        assert isinstance(zero_vol_res, HistoricalIntraday)
        assert zero_vol_res.bars == ()
        assert zero_vol_res.open_price is None
        assert zero_vol_res.previous_close == Decimal("10.50")

        client.minutes.history.return_value = Row(
            exchange="sz",
            code="000001",
            market_id=0,
            trading_date=date(2022, 9, 2),
            prev_close=10.5,
            open_price=None,
            points=tuple(_minute_points(date(2022, 9, 2), base_milli=10500)),
        )
        wrong_date = cap.intraday_bars((STOCK,), old_day, END)[STOCK]
        assert isinstance(wrong_date, Problem) and wrong_date.code == "read_failed"
    finally:
        plugin.close()

    bad_client = sdk()
    bad_client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        [] if start else [Row(exchange="sh", code="551000", name="错位ETF", category="etf", multiple=100, decimal=2)]
    )
    bad_plugin, bad_cap = open_capability(Clock(), bad_client)
    try:
        bad_precision = bad_cap.intraday_bars((ETF_551,), old_day, END)[ETF_551]
        assert isinstance(bad_precision, Problem) and bad_precision.code == "read_failed"
    finally:
        bad_plugin.close()


def test_market_v5_optional_stubs_follow_contract() -> None:
    client = sdk()
    plugin, cap = open_capability(Clock(), client)
    try:
        with pytest.raises(Rejected) as trades_missing:
            cap.historical_trades(STOCK, START.date(), END)
        assert trades_missing.value.problem.code == "missing_input"
        assert trades_missing.value.problem.subject == STOCK

        assert not hasattr(cap, "historical_day_facts")
        assert not hasattr(cap, "closing_limits")
    finally:
        plugin.close()


def test_intraday_bars_handles_midday_1300_alias_and_skips_1m_for_old_dates() -> None:
    midday = datetime(2026, 12, 28, 11, 56, tzinfo=BEIJING)
    deadline = midday + timedelta(minutes=1)
    prev_day = date(2026, 12, 24)
    recent_day = date(2026, 12, 25)
    old_day = date(2023, 12, 25)
    client = sdk()
    client.bars.get.side_effect = lambda code, **kwargs: record(
        bars=[
            _kline(
                datetime(prev_day.year, prev_day.month, prev_day.day, 15, 0, tzinfo=BEIJING),
                open_milli=10000,
                high_milli=10020,
                low_milli=9990,
                close_milli=10010,
            ),
            _kline(
                datetime(recent_day.year, recent_day.month, recent_day.day, 9, 31, tzinfo=BEIJING),
                open_milli=10050,
                high_milli=10080,
                low_milli=10030,
                close_milli=10060,
            ),
            _kline(
                datetime(recent_day.year, recent_day.month, recent_day.day, 15, 0, tzinfo=BEIJING),
                open_milli=10060,
                high_milli=10100,
                low_milli=10040,
                close_milli=10090,
            ),
            _kline(
                datetime(2026, 12, 28, 11, 29, tzinfo=BEIJING),
                open_milli=10090,
                high_milli=10120,
                low_milli=10080,
                close_milli=10100,
            ),
            _kline(
                datetime(2026, 12, 28, 13, 0, tzinfo=BEIJING),
                open_milli=10100,
                high_milli=10130,
                low_milli=10090,
                close_milli=10120,
            ),
        ]
        if kwargs["start"] == 0
        else []
    )
    client.minutes.history.return_value = Row(
        exchange="sz",
        code="000001",
        market_id=0,
        trading_date=old_day,
        prev_close=9.50,
        open_price=None,
        points=tuple(_minute_points(old_day, base_milli=9520, step_milli=10, volume=4)),
    )
    plugin, cap = open_capability(Clock(midday), client)
    try:
        recent = cap.intraday_bars((STOCK,), recent_day, deadline)[STOCK]
        assert isinstance(recent, HistoricalIntraday)
        assert recent.series_kind == "ohlc"
        assert recent.previous_close == Decimal("10.01")
        assert [b.close for b in recent.bars] == [Decimal("10.06"), Decimal("10.09")]

        today = cap.intraday_bars((STOCK,), midday.date(), deadline)[STOCK]
        assert isinstance(today, HistoricalIntraday)
        assert today.series_kind == "ohlc"
        assert today.previous_close == Decimal("10.09")
        assert [(b.start.hour, b.start.minute, b.end.hour, b.end.minute) for b in today.bars] == [
            (11, 28, 11, 29),
            (11, 29, 11, 30),
        ]
        assert today.bars[-1].close == Decimal("10.12")

        client.bars.get.reset_mock()
        historical = cap.intraday_bars((STOCK,), old_day, deadline)[STOCK]
        assert isinstance(historical, HistoricalIntraday)
        assert historical.series_kind == "tick_series"
        assert len(historical.bars) == 240
        client.bars.get.assert_not_called()
        client.minutes.history.assert_called_once_with("sz000001", old_day)
    finally:
        plugin.close()


def test_intraday_bars_handles_afternoon_same_day_1300_alias_for_recent_and_today() -> None:
    afternoon = datetime(2026, 12, 31, 14, 56, tzinfo=BEIJING)
    deadline = afternoon + timedelta(minutes=1)
    prev_day = date(2026, 12, 28)
    recent_day = date(2026, 12, 29)
    today_day = afternoon.date()
    client = sdk()
    client.bars.get.side_effect = lambda code, **kwargs: record(
        bars=[
            _kline(
                datetime(prev_day.year, prev_day.month, prev_day.day, 15, 0, tzinfo=BEIJING),
                open_milli=10000,
                high_milli=10020,
                low_milli=9990,
                close_milli=10010,
            ),
            _kline(
                datetime(recent_day.year, recent_day.month, recent_day.day, 9, 31, tzinfo=BEIJING),
                open_milli=10050,
                high_milli=10080,
                low_milli=10030,
                close_milli=10060,
            ),
            _kline(
                datetime(recent_day.year, recent_day.month, recent_day.day, 15, 0, tzinfo=BEIJING),
                open_milli=10060,
                high_milli=10100,
                low_milli=10040,
                close_milli=10090,
            ),
            _kline(
                datetime(today_day.year, today_day.month, today_day.day, 11, 29, tzinfo=BEIJING),
                open_milli=10090,
                high_milli=10120,
                low_milli=10080,
                close_milli=10100,
            ),
            _kline(
                datetime(today_day.year, today_day.month, today_day.day, 13, 0, tzinfo=BEIJING),
                open_milli=10100,
                high_milli=10130,
                low_milli=10090,
                close_milli=10120,
            ),
            _kline(
                datetime(today_day.year, today_day.month, today_day.day, 13, 1, tzinfo=BEIJING),
                open_milli=10120,
                high_milli=10150,
                low_milli=10110,
                close_milli=10140,
            ),
        ]
        if kwargs["start"] == 0
        else []
    )
    plugin, cap = open_capability(Clock(afternoon), client)
    try:
        recent = cap.intraday_bars((STOCK,), recent_day, deadline)[STOCK]
        assert isinstance(recent, HistoricalIntraday)
        assert recent.series_kind == "ohlc"
        assert recent.previous_close == Decimal("10.01")
        assert [b.close for b in recent.bars] == [Decimal("10.06"), Decimal("10.09")]

        today = cap.intraday_bars((STOCK,), today_day, deadline)[STOCK]
        assert isinstance(today, HistoricalIntraday)
        assert today.series_kind == "ohlc"
        assert today.previous_close == Decimal("10.09")
        assert [(b.start.hour, b.start.minute, b.end.hour, b.end.minute, b.close) for b in today.bars] == [
            (11, 28, 11, 29, Decimal("10.10")),
            (11, 29, 11, 30, Decimal("10.12")),
            (13, 0, 13, 1, Decimal("10.14")),
        ]
    finally:
        plugin.close()


def test_intraday_bars_recent_matches_single_for_all_fields() -> None:
    other = Security("SH", "600000")
    client = sdk()

    def list_codes(market: str, start: int = 0, limit: int = 1600) -> list[Row]:
        if start:
            return []
        if market == "sz":
            return [Row(exchange="sz", code="000001", name="平安银行", category="a_share", multiple=100, decimal=2)]
        return [Row(exchange="sh", code="600000", name="浦发银行", category="a_share", multiple=100, decimal=2)]

    target_day = date(2026, 11, 19)
    prev_day = date(2026, 11, 18)
    next_day = date(2026, 11, 20)

    def day_bars(base_milli: int) -> list[Row]:
        return [
            _kline(
                datetime(prev_day.year, prev_day.month, prev_day.day, 15, 0, tzinfo=BEIJING),
                open_milli=base_milli,
                high_milli=base_milli + 50,
                low_milli=base_milli - 20,
                close_milli=base_milli + 20,
            ),
            _kline(
                datetime(target_day.year, target_day.month, target_day.day, 9, 31, tzinfo=BEIJING),
                open_milli=base_milli + 100,
                high_milli=base_milli + 180,
                low_milli=base_milli + 80,
                close_milli=base_milli + 150,
                volume_lots=25,
            ),
            _kline(
                datetime(next_day.year, next_day.month, next_day.day, 9, 31, tzinfo=BEIJING),
                open_milli=base_milli + 200,
                high_milli=base_milli + 250,
                low_milli=base_milli + 180,
                close_milli=base_milli + 220,
            ),
        ]

    series_by_symbol = {
        "sz000001": day_bars(10000),
        "sh600000": day_bars(20000),
    }

    def single_bars(code: str, **kwargs: object) -> Row:
        assert isinstance(code, str)
        bars = series_by_symbol[code] if kwargs["start"] == 0 else []
        return Row(exchange=code[:2], code=code[2:], market_id=int(code.startswith("sh")), bars=bars)

    def batch_bars(codes: list[str], **kwargs: object) -> dict[str, Row]:
        assert isinstance(codes, list)
        return {
            code: Row(
                exchange=code[:2],
                code=code[2:],
                market_id=int(code.startswith("sh")),
                bars=series_by_symbol.get(code, []) if kwargs["start"] == 0 else [],
            )
            for code in codes
        }

    client.codes.list.side_effect = list_codes
    client.bars.get.side_effect = single_bars
    plugin, cap = open_capability(Clock(), client)
    try:
        expected1 = cap.intraday_bars((STOCK,), target_day, END)[STOCK]
        expected2 = cap.intraday_bars((other,), target_day, END)[other]
        assert isinstance(expected1, HistoricalIntraday) and isinstance(expected2, HistoricalIntraday)
        client.bars.get.reset_mock()
        client.bars.get.side_effect = batch_bars
        got = cap.intraday_bars((STOCK, other), target_day, END)
        assert set(got) == {STOCK, other}
        got1 = got[STOCK]
        got2 = got[other]
        assert isinstance(got1, HistoricalIntraday) and isinstance(got2, HistoricalIntraday)
        assert replace(got1, stamp=expected1.stamp) == expected1
        assert replace(got2, stamp=expected2.stamp) == expected2
        client.minutes.history.assert_not_called()
    finally:
        plugin.close()


def test_intraday_bars_falls_back_to_minutes_history_for_old_dates_and_missing_members() -> None:
    other = Security("SZ", "000002")
    missing = Security("SZ", "000003")
    client = sdk()

    def minutes_series(code: str, trading_date: date) -> Row:
        return Row(
            exchange=code[:2],
            code=code[2:],
            market_id=int(code.startswith("sh")),
            trading_date=trading_date,
            prev_close=12.34,
            open_price=12.40,
            points=_minute_points(trading_date, base_milli=12400, step_milli=10, volume=7),
        )

    def minutes_single(code: str, trading_date: date) -> Row:
        assert isinstance(code, str)
        return minutes_series(code, trading_date)

    def minutes_batch(codes: list[str], trading_date: date) -> dict[str, Row | None]:
        return {code: (None if code == "sz000003" else minutes_series(code, trading_date)) for code in codes}

    old_day = date(2025, 5, 6)
    client.minutes.history.side_effect = minutes_single
    plugin, cap = open_capability(Clock(), client)
    try:
        expected = cap.intraday_bars((STOCK,), old_day, END)[STOCK]
        assert isinstance(expected, HistoricalIntraday)
        client.minutes.history.reset_mock()
        client.minutes.history.side_effect = minutes_batch
        got = cap.intraday_bars((STOCK, other, missing), old_day, END)
        got_stock = got[STOCK]
        assert isinstance(got_stock, HistoricalIntraday)
        assert replace(got_stock, stamp=expected.stamp) == expected
        miss_entry = got[missing]
        assert isinstance(miss_entry, Problem) and miss_entry.code == "read_failed"
        client.bars.get.assert_not_called()
    finally:
        plugin.close()


def test_intraday_bars_stops_early_on_exhausted_window_and_falls_back_to_minutes_history() -> None:
    target_day = START.date() - timedelta(days=90)
    bar_day = START.date() + timedelta(days=1)
    client = sdk()
    bar_calls: list[tuple[str | list[str], int]] = []

    def get_bars(code: str | list[str], **kwargs: object) -> Row:
        start = int(kwargs["start"]) if isinstance(kwargs["start"], int) else -1
        bar_calls.append((code, start))
        assert isinstance(code, str)
        return Row(
            exchange=code[:2],
            code=code[2:],
            market_id=0,
            bars=[
                _kline(
                    datetime(bar_day.year, bar_day.month, bar_day.day, 9, 31, tzinfo=BEIJING),
                    open_milli=10000,
                    high_milli=10050,
                    low_milli=9980,
                    close_milli=10020,
                )
            ]
            if start == 0
            else [],
        )

    minute_calls: list[tuple[str | list[str], date]] = []

    def get_minutes(code: str | list[str], trading_date: date) -> Row:
        minute_calls.append((code, trading_date))
        assert isinstance(code, str)
        return Row(
            exchange=code[:2],
            code=code[2:],
            market_id=0,
            trading_date=trading_date,
            prev_close=9.80,
            open_price=9.85,
            points=tuple(_minute_points(trading_date, base_milli=9850, step_milli=10, volume=6)),
        )

    client.bars.get.side_effect = get_bars
    client.minutes.history.side_effect = get_minutes
    plugin, cap = open_capability(Clock(), client)
    try:
        out = cap.intraday_bars((STOCK,), target_day, END)
        entry = out[STOCK]
        assert isinstance(entry, HistoricalIntraday)
        assert entry.series_kind == "tick_series"
        assert len(entry.bars) == 240
        assert bar_calls[-1] == ("sz000001", 0)
        assert minute_calls == [("sz000001", target_day)]
    finally:
        plugin.close()


def test_intraday_bars_isolates_directory_invalid_and_duplicate_1m_bar() -> None:
    other = Security("SH", "600000")
    target_day = date(2026, 11, 19)
    prev_day = date(2026, 11, 18)
    client = sdk()
    client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        []
        if start
        else [
            Row(exchange="sh", code="551000", name="错位ETF", category="etf", multiple=100, decimal=2),
            Row(exchange="sh", code="600000", name="浦发银行", category="a_share", multiple=100, decimal=2),
        ]
        if market == "sh"
        else [Row(exchange="sz", code="000001", name="平安银行", category="a_share", multiple=100, decimal=2)]
    )
    dup_at = datetime(target_day.year, target_day.month, target_day.day, 9, 31, tzinfo=BEIJING)

    def batch_bars(codes: str | list[str], **kwargs: object) -> dict[str, Row]:
        assert codes == ["sz000001", "sh600000"]
        if kwargs["start"] != 0:
            return {
                code: Row(exchange=code[:2], code=code[2:], market_id=int(code.startswith("sh")), bars=[])
                for code in codes
            }
        return {
            "sz000001": Row(
                exchange="sz",
                code="000001",
                market_id=0,
                bars=[
                    _kline(dup_at, open_milli=10000, high_milli=10100, low_milli=9950, close_milli=10050),
                    _kline(dup_at, open_milli=10000, high_milli=10100, low_milli=9950, close_milli=10050),
                ],
            ),
            "sh600000": Row(
                exchange="sh",
                code="600000",
                market_id=1,
                bars=[
                    _kline(
                        datetime(prev_day.year, prev_day.month, prev_day.day, 15, 0, tzinfo=BEIJING),
                        open_milli=9900,
                        high_milli=9950,
                        low_milli=9850,
                        close_milli=9920,
                    ),
                    _kline(dup_at, open_milli=10000, high_milli=10080, low_milli=9980, close_milli=10040),
                ],
            ),
        }

    client.bars.get.side_effect = batch_bars
    plugin, cap = open_capability(Clock(), client)
    try:
        out = cap.intraday_bars((ETF_551, STOCK, other), target_day, END)
        etf_entry = out[ETF_551]
        stock_entry = out[STOCK]
        other_entry = out[other]
        assert isinstance(etf_entry, Problem) and etf_entry.code == "read_failed" and etf_entry.subject == ETF_551
        assert isinstance(stock_entry, Problem) and stock_entry.code == "read_failed" and stock_entry.subject == STOCK
        assert isinstance(other_entry, HistoricalIntraday) and other_entry.series_kind == "ohlc"
        assert other_entry.previous_close == Decimal("9.92")
        assert [b.close for b in other_entry.bars] == [Decimal("10.04")]
        client.minutes.history.assert_not_called()
    finally:
        plugin.close()


def test_intraday_bars_single_fallback_passes_scalar_str() -> None:
    other = Security("SH", "600000")
    target_day = date(2026, 11, 19)
    prev_day = date(2026, 11, 18)
    old_day = date(2025, 5, 6)
    client = sdk()
    bar_calls: list[str | list[str]] = []
    minute_calls: list[str | list[str]] = []

    def fallback_bars(code: str | list[str], **kwargs: object) -> Row | dict[str, Row]:
        bar_calls.append(code)
        if isinstance(code, list):
            raise EltdxError("batch bars failed")
        if code == "sz000001":
            raise EltdxError("single bar failed")
        return Row(
            exchange="sh",
            code="600000",
            market_id=1,
            bars=[
                _kline(
                    datetime(prev_day.year, prev_day.month, prev_day.day, 15, 0, tzinfo=BEIJING),
                    open_milli=10000,
                    high_milli=10050,
                    low_milli=9950,
                    close_milli=10010,
                ),
                _kline(
                    datetime(target_day.year, target_day.month, target_day.day, 9, 31, tzinfo=BEIJING),
                    open_milli=10020,
                    high_milli=10080,
                    low_milli=10000,
                    close_milli=10050,
                ),
            ],
        )

    def fallback_minutes(code: str | list[str], trading_date: date) -> Row:
        minute_calls.append(code)
        if isinstance(code, list):
            raise EltdxError("batch minutes failed")
        return Row(
            exchange=code[:2],
            code=code[2:],
            market_id=int(code.startswith("sh")),
            trading_date=trading_date,
            prev_close=12.0,
            open_price=12.1,
            points=tuple(_minute_points(trading_date, base_milli=12100, step_milli=10, volume=5)),
        )

    client.bars.get.side_effect = fallback_bars
    client.minutes.history.side_effect = fallback_minutes
    plugin, cap = open_capability(Clock(), client)
    try:
        recent = cap.intraday_bars((STOCK, other), target_day, END)
        assert bar_calls == [["sz000001", "sh600000"], "sz000001", "sh600000"]
        assert minute_calls == ["sz000001"]
        recent_stock = recent[STOCK]
        recent_other = recent[other]
        assert isinstance(recent_stock, HistoricalIntraday) and recent_stock.series_kind == "tick_series"
        assert isinstance(recent_other, HistoricalIntraday) and recent_other.series_kind == "ohlc"

        minute_calls.clear()
        old = cap.intraday_bars((STOCK, other), old_day, END)
        assert minute_calls == [["sz000001", "sh600000"], "sz000001", "sh600000"]
        assert all(
            isinstance(entry, HistoricalIntraday) and entry.series_kind == "tick_series" for entry in old.values()
        )
    finally:
        plugin.close()


def test_daily_bars_range_batches_active_and_delisted_fallback_with_isolation() -> None:
    active = Security("SH", "600000")
    delisted_a = Security("SZ", "000018")
    delisted_b = Security("SH", "600018")
    soft_miss = Security("SZ", "000019")
    bad_member = Security("SH", "600019")
    start_d = date(2022, 6, 1)
    end_d = date(2022, 6, 5)
    client = sdk()
    bar_calls: list[tuple[str | list[str], int]] = []
    delisted_calls: list[tuple[str | list[str], int]] = []

    def batch_active(code: str | list[str], *, start: int = 0, **_kw: object) -> dict[str, Row]:
        bar_calls.append((code, start))
        assert isinstance(code, list)
        out: dict[str, Row] = {}
        for item in code:
            if item == "sh600000" and start == 0:
                bars = [
                    _kline(
                        datetime(2022, 6, 2, 9, 30, tzinfo=BEIJING),
                        open_milli=10000,
                        high_milli=10100,
                        low_milli=9900,
                        close_milli=10050,
                    ),
                    _kline(
                        datetime(2022, 5, 31, 9, 30, tzinfo=BEIJING),
                        open_milli=9900,
                        high_milli=10000,
                        low_milli=9850,
                        close_milli=9950,
                    ),
                ][::-1]
                out[item] = Row(exchange="sh", code="600000", market_id=1, bars=bars)
            elif item == "sh600019":
                out[item] = Row(exchange="sz", code="000001", market_id=0, bars=[])
            else:
                out[item] = Row(exchange=item[:2], code=item[2:], market_id=int(item.startswith("sh")), bars=[])
        return out

    def batch_delisted(code: str | list[str], *, start: int = 0, **_kw: object) -> Row | dict[str, Row]:
        delisted_calls.append((code, start))
        if isinstance(code, list):
            raise EltdxError("batch delisted failed")
        if code == "sz000019":
            raise EltdxError("not delisted")
        if start > 0:
            return Row(exchange=code[:2], code=code[2:], market_id=int(code.startswith("sh")), bars=[])
        return Row(
            exchange=code[:2],
            code=code[2:],
            market_id=int(code.startswith("sh")),
            bars=[
                _kline(
                    datetime(2022, 6, 3, 0, 0, tzinfo=BEIJING),
                    open_milli=2000,
                    high_milli=2100,
                    low_milli=1950,
                    close_milli=2050,
                )
            ],
        )

    client.bars.get.side_effect = batch_active
    client.delisted_bars.get.side_effect = batch_delisted
    plugin, cap = open_capability(Clock(), client)
    try:
        out = cap.daily_bars_range((active, delisted_a, delisted_b, soft_miss, bad_member), start_d, end_d, END)
        assert bar_calls == [(["sh600000", "sz000018", "sh600018", "sz000019", "sh600019"], 0)]
        assert delisted_calls == [
            (["sz000018", "sh600018", "sz000019"], 0),
            ("sz000018", 0),
            ("sh600018", 0),
            ("sz000019", 0),
            (["sz000018", "sh600018"], 1),
            ("sz000018", 1),
            ("sh600018", 1),
        ]
        res_active = out[active]
        res_da = out[delisted_a]
        res_db = out[delisted_b]
        res_soft = out[soft_miss]
        res_bad = out[bad_member]
        assert isinstance(res_active, HistoricalDailyBars) and res_active.delisted is False
        assert res_active.exhausted_start is False
        assert [b.close for b in res_active.bars] == [Decimal("9.95"), Decimal("10.05")]
        assert isinstance(res_da, HistoricalDailyBars) and res_da.delisted is True and res_da.exhausted_start is True
        assert isinstance(res_db, HistoricalDailyBars) and res_db.delisted is True and res_db.exhausted_start is True
        assert (
            isinstance(res_soft, HistoricalDailyBars)
            and res_soft.delisted is False
            and res_soft.exhausted_start is False
            and res_soft.bars == ()
        )
        assert isinstance(res_bad, Problem) and res_bad.code == "read_failed" and res_bad.subject == bad_member
    finally:
        plugin.close()


def test_capital_changes_chunks_at_75_skips_indices_and_isolates_failures() -> None:
    many = tuple(Security("SZ", f"{i:06d}") for i in range(1, 77))
    client = sdk()
    calls: list[str | list[str]] = []

    def cap_changes(code: str | list[str]) -> Row:
        calls.append(code)
        if isinstance(code, str):
            return Row(
                exchange=code[:2],
                code=code[2:],
                market_id=0,
                records=[
                    Row(
                        exchange=code[:2],
                        code=code[2:],
                        market_id=0,
                        date=date(2024, 5, 1),
                        category_raw=1,
                        c1_value=1.0,
                        c2_value=0.0,
                        c3_value=0.0,
                        c4_value=0.0,
                    )
                ],
            )
        return Row(
            blocks=tuple(
                Row(
                    exchange=item[:2],
                    code=item[2:],
                    full_code=item,
                    market_id=0,
                    records=[
                        Row(
                            exchange=item[:2],
                            code=item[2:],
                            market_id=0,
                            date=date(2024, 5, 1),
                            category_raw=1,
                            c1_value=1.0,
                            c2_value=0.0,
                            c3_value=0.0,
                            c4_value=0.0,
                        )
                    ],
                )
                for item in code
            )
        )

    client.corporate.capital_changes.side_effect = cap_changes
    plugin, cap = open_capability(Clock(), client)
    try:
        out = cap.capital_changes((HS300, *many), END)
        assert len(calls) == 2
        assert isinstance(calls[0], list) and len(calls[0]) == 75
        assert calls[1] == "sz000076"
        idx_res = out[HS300]
        assert isinstance(idx_res, CapitalChanges) and idx_res.actions == ()
        assert all(isinstance(out[sec], CapitalChanges) for sec in many)

        client.corporate.capital_changes.reset_mock()
        s_ok, s_bad = many[0], many[1]

        def failing_batch(code: str | list[str]) -> Row:
            if isinstance(code, list):
                raise EltdxError("batch failed")
            if code == "sz000002":
                raise EltdxError("single failed")
            return cap_changes(code)

        client.corporate.capital_changes.side_effect = failing_batch
        partial = cap.capital_changes((s_ok, s_bad), END)
        assert isinstance(partial[s_ok], CapitalChanges)
        bad_entry = partial[s_bad]
        assert isinstance(bad_entry, Problem) and bad_entry.code == "read_failed" and bad_entry.subject == s_bad
    finally:
        plugin.close()
