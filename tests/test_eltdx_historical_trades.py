from datetime import date, datetime, timedelta
from decimal import Decimal
from threading import Event
from types import SimpleNamespace as Row

import pytest
from eltdx.exceptions import EltdxError, ResponseTimeoutError, TransportError
from eltdx.models import TradeBatch, TradePage, TradeTick
from helpers import BEIJING, END, START, STOCK, Clock, open_capability, sdk
from tradedag_sdk import HistoricalTradeTick, Rejected, Security

ETF = Security("SH", "510300")
ETF_551 = Security("SH", "551000")


def _raw_tick(
    time_minutes: int,
    *,
    price_acc_raw: int,
    volume: int = 10,
    status_raw: int = 0,
    event_kind: str = "trade",
    price_override: float | None = None,
    trading_date: date = date(2025, 3, 10),
    index: int = 0,
) -> TradeTick:
    hour, minute = divmod(time_minutes, 60)
    price = price_override if price_override is not None else price_acc_raw / 100.0
    side = "buy" if status_raw == 0 else "sell" if status_raw == 1 else "neutral"
    return TradeTick(
        index=index,
        absolute_index=index,
        time_minutes=time_minutes,
        time_label=f"{hour:02d}:{minute:02d}",
        trade_datetime=datetime(trading_date.year, trading_date.month, trading_date.day, hour, minute),
        price=price,
        price_milli=round(price * 1000),
        volume=volume,
        order_count=1,
        status_raw=status_raw,
        side=side,
        price_delta_raw=0,
        price_acc_raw=price_acc_raw,
        event_kind=event_kind,
    )


def _batch(
    exchange: str,
    code: str,
    trading_date: date | None,
    ticks: tuple[TradeTick, ...],
    *,
    start: int = 0,
    request_count: int = 1800,
    price_base_raw_f32: float | None = 10.0,
) -> TradeBatch:
    page = TradePage(
        exchange=exchange,
        market_id=1 if exchange == "sh" else 0,
        code=code,
        start=start,
        request_count=request_count,
        ticks=ticks,
        trading_date=trading_date,
        price_base_raw_f32=price_base_raw_f32,
    )
    return TradeBatch.from_page(page)


def test_historical_trades_decodes_ordinary_stock_opening_continuous_closing_and_after_hours() -> None:
    events: list[str] = []
    target_day = date(2025, 3, 10)
    client = sdk()

    def list_codes(market: str, start: int = 0, limit: int = 1600) -> list[Row]:
        if start:
            return []
        events.append(f"codes:{market}")
        return [Row(exchange="sz", code="000001", name="平安银行", category="a_share", multiple=100, decimal=2)]

    raw_ticks = (
        _raw_tick(
            564, price_acc_raw=1005, volume=0, status_raw=8, event_kind="auction_snapshot", trading_date=target_day
        ),
        _raw_tick(
            565, price_acc_raw=1005, volume=10, status_raw=8, event_kind="auction_snapshot", trading_date=target_day
        ),
        _raw_tick(
            565, price_acc_raw=1005, volume=50, status_raw=2, event_kind="opening_match", trading_date=target_day
        ),
        _raw_tick(
            570,
            price_acc_raw=1012,
            volume=20,
            status_raw=0,
            price_override=99.99,
            trading_date=target_day,
        ),
        _raw_tick(896, price_acc_raw=1008, volume=15, status_raw=1, trading_date=target_day),
        _raw_tick(
            898, price_acc_raw=1010, volume=30, status_raw=8, event_kind="auction_snapshot", trading_date=target_day
        ),
        _raw_tick(900, price_acc_raw=1010, volume=40, status_raw=2, trading_date=target_day),
        _raw_tick(905, price_acc_raw=1010, volume=12, status_raw=5, trading_date=target_day),
        _raw_tick(930, price_acc_raw=1010, volume=8, status_raw=2, trading_date=target_day),
    )

    def history_batch(code: str, trading_date: date, *, start: int = 0, count: int = 1800) -> TradeBatch:
        assert (code, trading_date, count) == ("sz000001", target_day, 1800)
        events.append(f"trades:{code}:{start}")
        if start == 0:
            return _batch("sz", "000001", target_day, raw_ticks, start=0, price_base_raw_f32=10.0000001)
        return _batch("sz", "000001", target_day, (), start=start, price_base_raw_f32=10.0000001)

    client.codes.list.side_effect = list_codes
    client.trades.history_batch.side_effect = history_batch
    plugin, cap = open_capability(Clock(), client)
    try:
        result = cap.historical_trades(STOCK, target_day, END)
        assert events == ["codes:sz", "trades:sz000001:0", f"trades:sz000001:{len(raw_ticks)}"]
        assert result.security == STOCK
        assert result.trading_date == target_day
        assert result.stamp.source == "eltdx"
        assert result.previous_close == Decimal("10.00")
        assert result.timestamp_precision == "minute"
        assert result.ticks == (
            HistoricalTradeTick(
                index=0,
                timestamp=datetime(2025, 3, 10, 9, 25, tzinfo=BEIJING),
                price=Decimal("10.05"),
                shares=5000,
                side="neutral",
                kind="opening_match",
            ),
            HistoricalTradeTick(
                index=1,
                timestamp=datetime(2025, 3, 10, 9, 30, tzinfo=BEIJING),
                price=Decimal("10.12"),
                shares=2000,
                side="buy",
                kind="continuous",
            ),
            HistoricalTradeTick(
                index=2,
                timestamp=datetime(2025, 3, 10, 14, 56, tzinfo=BEIJING),
                price=Decimal("10.08"),
                shares=1500,
                side="sell",
                kind="continuous",
            ),
            HistoricalTradeTick(
                index=3,
                timestamp=datetime(2025, 3, 10, 15, 0, tzinfo=BEIJING),
                price=Decimal("10.10"),
                shares=4000,
                side="neutral",
                kind="closing_match",
            ),
            HistoricalTradeTick(
                index=4,
                timestamp=datetime(2025, 3, 10, 15, 5, tzinfo=BEIJING),
                price=Decimal("10.10"),
                shares=1200,
                side="neutral",
                kind="after_hours_fixed",
            ),
            HistoricalTradeTick(
                index=5,
                timestamp=datetime(2025, 3, 10, 15, 30, tzinfo=BEIJING),
                price=Decimal("10.10"),
                shares=800,
                side="neutral",
                kind="after_hours_fixed",
            ),
        )
        assert all(tick.timestamp.utcoffset() == timedelta(hours=8) for tick in result.ticks)
    finally:
        plugin.close()


def test_historical_trades_decodes_etf_three_decimals_including_sh551_and_validates_directory() -> None:
    events: list[str] = []
    target_day = date(2025, 4, 15)
    client = sdk()

    def list_codes(market: str, start: int = 0, limit: int = 1600) -> list[Row]:
        if start:
            return []
        events.append(f"codes:{market}")
        return [
            Row(exchange="sh", code="551000", name="样本551ETF", category="etf", multiple=100, decimal=3),
            Row(exchange="sh", code="510300", name="沪深300ETF", category="etf", multiple=100, decimal=3),
        ]

    def history_batch(code: str, trading_date: date, *, start: int = 0, count: int = 1800) -> TradeBatch:
        events.append(f"trades:{code}:{start}")
        if start > 0:
            return _batch("sh", code[2:], trading_date, (), start=start, price_base_raw_f32=3.841)
        if code == "sh551000":
            ticks = (
                _raw_tick(
                    565,
                    price_acc_raw=3841,
                    volume=25,
                    status_raw=2,
                    event_kind="opening_match",
                    price_override=38.41,
                    trading_date=trading_date,
                ),
                _raw_tick(
                    570,
                    price_acc_raw=3846,
                    volume=10,
                    status_raw=0,
                    price_override=38.46,
                    trading_date=trading_date,
                ),
            )
            return _batch("sh", "551000", trading_date, ticks, start=0, price_base_raw_f32=3.8409999)
        ticks = (
            _raw_tick(
                570,
                price_acc_raw=4125,
                volume=3,
                status_raw=1,
                price_override=4.125,
                trading_date=trading_date,
            ),
        )
        return _batch("sh", "510300", trading_date, ticks, start=0, price_base_raw_f32=4.12)

    client.codes.list.side_effect = list_codes
    client.trades.history_batch.side_effect = history_batch
    plugin, cap = open_capability(Clock(), client)
    try:
        res_551 = cap.historical_trades(ETF_551, target_day, END)
        assert events[:2] == ["codes:sh", "trades:sh551000:0"]
        assert res_551.previous_close == Decimal("3.841")
        assert res_551.timestamp_precision == "minute"
        assert [t.price for t in res_551.ticks] == [Decimal("3.841"), Decimal("3.846")]
        assert [t.shares for t in res_551.ticks] == [2500, 1000]
        assert [t.kind for t in res_551.ticks] == ["opening_match", "continuous"]

        res_300 = cap.historical_trades(ETF, target_day, END)
        assert res_300.previous_close == Decimal("4.120")
        assert res_300.ticks[0].price == Decimal("4.125")
        assert res_300.ticks[0].shares == 300
        assert res_300.ticks[0].side == "sell"
    finally:
        plugin.close()

    bad_client = sdk()
    bad_client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        [] if start else [Row(exchange="sh", code="551000", name="错位ETF", category="etf", multiple=100, decimal=2)]
    )
    bad_plugin, bad_cap = open_capability(Clock(), bad_client)
    try:
        with pytest.raises(Rejected) as bad_precision:
            bad_cap.historical_trades(ETF_551, target_day, END)
        assert bad_precision.value.problem.code == "read_failed"
        bad_client.trades.history_batch.assert_not_called()
    finally:
        bad_plugin.close()


def test_historical_trades_stitches_multiple_pages_in_chronological_order() -> None:
    target_day = date(2025, 5, 20)
    client = sdk()

    oldest_page = (
        _raw_tick(
            564, price_acc_raw=1000, volume=1, status_raw=8, event_kind="auction_snapshot", trading_date=target_day
        ),
        _raw_tick(
            565, price_acc_raw=1000, volume=10, status_raw=2, event_kind="opening_match", trading_date=target_day
        ),
        _raw_tick(570, price_acc_raw=1001, volume=2, status_raw=0, trading_date=target_day),
        _raw_tick(570, price_acc_raw=1002, volume=3, status_raw=1, trading_date=target_day),
    )
    middle_page = (
        _raw_tick(630, price_acc_raw=1010, volume=5, status_raw=0, trading_date=target_day),
        _raw_tick(810, price_acc_raw=1009, volume=6, status_raw=1, trading_date=target_day),
    )
    newest_page = (
        _raw_tick(
            899, price_acc_raw=1015, volume=4, status_raw=8, event_kind="auction_snapshot", trading_date=target_day
        ),
        _raw_tick(900, price_acc_raw=1015, volume=20, status_raw=2, trading_date=target_day),
        _raw_tick(906, price_acc_raw=1015, volume=7, status_raw=5, trading_date=target_day),
    )
    calls: list[tuple[int, int]] = []

    def history_batch(code: str, trading_date: date, *, start: int = 0, count: int = 1800) -> TradeBatch:
        calls.append((start, count))
        if start == 0:
            return _batch("sz", "000001", trading_date, newest_page, start=0, price_base_raw_f32=9.98)
        if start == len(newest_page):
            return _batch("sz", "000001", trading_date, middle_page, start=start, price_base_raw_f32=9.98)
        if start == len(newest_page) + len(middle_page):
            return _batch("sz", "000001", trading_date, oldest_page, start=start, price_base_raw_f32=9.98)
        return _batch("sz", "000001", trading_date, (), start=start, price_base_raw_f32=9.98)

    client.trades.history_batch.side_effect = history_batch
    plugin, cap = open_capability(Clock(), client)
    try:
        result = cap.historical_trades(STOCK, target_day, END)
        assert calls == [
            (0, 1800),
            (3, 1800),
            (5, 1800),
            (9, 1800),
        ]
        assert result.previous_close == Decimal("9.98")
        assert result.timestamp_precision == "minute"
        assert [(t.index, t.timestamp.strftime("%H:%M"), t.price, t.shares, t.side, t.kind) for t in result.ticks] == [
            (0, "09:25", Decimal("10.00"), 1000, "neutral", "opening_match"),
            (1, "09:30", Decimal("10.01"), 200, "buy", "continuous"),
            (2, "09:30", Decimal("10.02"), 300, "sell", "continuous"),
            (3, "10:30", Decimal("10.10"), 500, "buy", "continuous"),
            (4, "13:30", Decimal("10.09"), 600, "sell", "continuous"),
            (5, "15:00", Decimal("10.15"), 2000, "neutral", "closing_match"),
            (6, "15:06", Decimal("10.15"), 700, "neutral", "after_hours_fixed"),
        ]
    finally:
        plugin.close()

    runaway_client = sdk()
    runaway_client.trades.history_batch.side_effect = lambda code, trading_date, start=0, count=1800: _batch(
        "sz",
        "000001",
        trading_date,
        (_raw_tick(570, price_acc_raw=1000, volume=1, status_raw=0, trading_date=trading_date),),
        start=start,
    )
    runaway_plugin, runaway_cap = open_capability(Clock(), runaway_client)
    try:
        with pytest.raises(Rejected) as capped:
            runaway_cap.historical_trades(STOCK, target_day, END)
        assert capped.value.problem.code == "read_failed"
    finally:
        runaway_plugin.close()


def test_historical_trades_raises_missing_input_on_empty_suspended_snapshot_only_or_date_mismatch() -> None:
    target_day = date(2021, 1, 4)
    client = sdk()
    plugin, cap = open_capability(Clock(), client)
    try:
        client.trades.history_batch.side_effect = lambda code, trading_date, start=0, count=1800: _batch(
            "sz", "000001", trading_date, (), start=start, price_base_raw_f32=None
        )
        with pytest.raises(Rejected) as empty_err:
            cap.historical_trades(STOCK, target_day, END)
        assert empty_err.value.problem.code == "missing_input"
        assert empty_err.value.problem.subject == STOCK

        snapshots_only = (
            _raw_tick(
                564, price_acc_raw=1000, volume=10, status_raw=8, event_kind="auction_snapshot", trading_date=target_day
            ),
            _raw_tick(
                565, price_acc_raw=1000, volume=20, status_raw=8, event_kind="auction_snapshot", trading_date=target_day
            ),
        )
        client.trades.history_batch.side_effect = lambda code, trading_date, start=0, count=1800: _batch(
            "sz", "000001", trading_date, snapshots_only if start == 0 else (), start=start
        )
        with pytest.raises(Rejected) as snapshot_only_err:
            cap.historical_trades(STOCK, target_day, END)
        assert snapshot_only_err.value.problem.code == "missing_input"
        assert snapshot_only_err.value.problem.subject == STOCK

        valid_tick = (_raw_tick(570, price_acc_raw=1000, volume=5, status_raw=0, trading_date=target_day),)
        client.trades.history_batch.side_effect = lambda code, trading_date, start=0, count=1800: _batch(
            "sz", "000001", None, valid_tick if start == 0 else (), start=start
        )
        with pytest.raises(Rejected) as missing_date_err:
            cap.historical_trades(STOCK, target_day, END)
        assert missing_date_err.value.problem.code == "missing_input"
        assert missing_date_err.value.problem.subject == STOCK

        wrong_day = date(2021, 1, 5)
        client.trades.history_batch.side_effect = lambda code, trading_date, start=0, count=1800: _batch(
            "sz", "000001", wrong_day, valid_tick if start == 0 else (), start=start
        )
        with pytest.raises(Rejected) as mismatch_err:
            cap.historical_trades(STOCK, target_day, END)
        assert mismatch_err.value.problem.code == "missing_input"
        assert mismatch_err.value.problem.subject == STOCK

        client.trades.history_batch.side_effect = lambda code, trading_date, start=0, count=1800: _batch(
            "sz", "000002", trading_date, valid_tick if start == 0 else (), start=start
        )
        with pytest.raises(Rejected) as wrong_id_err:
            cap.historical_trades(STOCK, target_day, END)
        assert wrong_id_err.value.problem.code == "read_failed"

        bad_price = (_raw_tick(570, price_acc_raw=0, volume=5, status_raw=0, trading_date=target_day),)
        client.trades.history_batch.side_effect = lambda code, trading_date, start=0, count=1800: _batch(
            "sz", "000001", trading_date, bad_price if start == 0 else (), start=start
        )
        with pytest.raises(Rejected) as bad_price_err:
            cap.historical_trades(STOCK, target_day, END)
        assert bad_price_err.value.problem.code == "read_failed"

        bad_volume = (_raw_tick(570, price_acc_raw=1000, volume=-1, status_raw=0, trading_date=target_day),)
        client.trades.history_batch.side_effect = lambda code, trading_date, start=0, count=1800: _batch(
            "sz", "000001", trading_date, bad_volume if start == 0 else (), start=start
        )
        with pytest.raises(Rejected) as bad_vol_err:
            cap.historical_trades(STOCK, target_day, END)
        assert bad_vol_err.value.problem.code == "read_failed"

        client.trades.history_batch.side_effect = lambda code, trading_date, start=0, count=1800: _batch(
            "sz", "000001", trading_date, valid_tick if start == 0 else (), start=start, price_base_raw_f32=0.0
        )
        no_prev = cap.historical_trades(STOCK, target_day, END)
        assert no_prev.previous_close is None

        with pytest.raises(Rejected) as unsupported:
            cap.historical_trades(Security("SH", "510301"), target_day, END)
        assert unsupported.value.problem.code == "unsupported"
    finally:
        plugin.close()


def test_historical_trades_preserves_transport_errors_timeouts_and_honors_stop_between_pages() -> None:
    target_day = date(2025, 6, 12)
    valid_tick = (_raw_tick(570, price_acc_raw=1050, volume=10, status_raw=0, trading_date=target_day),)

    client = sdk()
    plugin, cap = open_capability(Clock(), client)
    try:
        client.trades.history_batch.side_effect = TransportError("socket closed")
        with pytest.raises(Rejected) as transport_err:
            cap.historical_trades(STOCK, target_day, END)
        assert transport_err.value.problem.code == "read_failed"

        client.trades.history_batch.side_effect = ResponseTimeoutError("timed out")
        with pytest.raises(Rejected) as timeout_err:
            cap.historical_trades(STOCK, target_day, END)
        assert timeout_err.value.problem.code == "timeout"

        client.trades.history_batch.side_effect = EltdxError("protocol broken")
        with pytest.raises(Rejected) as protocol_err:
            cap.historical_trades(STOCK, target_day, END)
        assert protocol_err.value.problem.code == "read_failed"

        attempts = 0

        def flaky_then_ok(code: str, trading_date: date, *, start: int = 0, count: int = 1800) -> TradeBatch:
            nonlocal attempts
            if start == 0 and attempts == 0:
                attempts += 1
                raise OSError("transient reset")
            return _batch("sz", "000001", trading_date, valid_tick if start == 0 else (), start=start)

        client.trades.history_batch.side_effect = flaky_then_ok
        recovered = cap.historical_trades(STOCK, target_day, END)
        assert len(recovered.ticks) == 1
        assert recovered.ticks[0].price == Decimal("10.50")

        client.trades.history_batch.reset_mock()
        already_stopped = Event()
        already_stopped.set()
        with pytest.raises(Rejected) as pre_stopped:
            cap.historical_trades(STOCK, target_day, END, stop=already_stopped)
        assert pre_stopped.value.problem.code == "timeout"
        client.trades.history_batch.assert_not_called()

        stop_between = Event()
        seen_starts: list[int] = []

        def stop_after_first_page(code: str, trading_date: date, *, start: int = 0, count: int = 1800) -> TradeBatch:
            seen_starts.append(start)
            stop_between.set()
            return _batch("sz", "000001", trading_date, valid_tick, start=start)

        client.trades.history_batch.side_effect = stop_after_first_page
        with pytest.raises(Rejected) as mid_stopped:
            cap.historical_trades(STOCK, target_day, END, stop=stop_between)
        assert mid_stopped.value.problem.code == "timeout"
        assert seen_starts == [0]
    finally:
        plugin.close()

    clock = Clock()
    clock_client = sdk()
    deadline_starts: list[int] = []

    def advance_past_deadline(code: str, trading_date: date, *, start: int = 0, count: int = 1800) -> TradeBatch:
        deadline_starts.append(start)
        clock.at = START + timedelta(minutes=2)
        return _batch("sz", "000001", trading_date, valid_tick, start=start)

    clock_client.trades.history_batch.side_effect = advance_past_deadline
    clock_plugin, clock_cap = open_capability(clock, clock_client)
    try:
        with pytest.raises(Rejected) as expired:
            clock_cap.historical_trades(STOCK, target_day, END)
        assert expired.value.problem.code == "timeout"
        assert deadline_starts == [0]
    finally:
        clock_plugin.close()
