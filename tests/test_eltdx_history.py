from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace as Row
from typing import Any, Literal
from unittest.mock import Mock

import pytest
from helpers import START, STOCK, Clock, bar, open_capability, record
from tradedag_sdk import History, InputSpec, Problem, Rejected, Security


def _setup(
    period: Literal["day", "1m", "5m", "15m", "30m", "60m"],
    adjustment: Literal["none", "forward", "backward"] = "none",
    in_progress: bool = False,
    count: int = 2,
) -> tuple[Clock, Mock, list[Any], list[tuple[int, int, str]], Any, Any]:
    clock = Clock(START.replace(hour=10, minute=0))
    client = Mock()
    bars: list[Any] = []
    calls: list[tuple[int, int, str]] = []

    def page(
        code: str,
        *,
        period: str,
        adjust: str,
        start: int,
        count: int,
        all_pages: bool,
        bar_time: str,
    ) -> Any:
        assert (code, all_pages, bar_time) == ("sz000001", False, "start")
        calls.append((start, count, adjust))
        selected = list(reversed(bars))[start : start + count][::-1]
        return record(bars=selected)

    client.bars.get.side_effect = page
    plugin, cap = open_capability(clock, client)
    spec = InputSpec(period, adjustment, in_progress, count)

    def read() -> Any:
        entry = cap.histories((STOCK,), spec, clock.at, clock.at + timedelta(minutes=1))[STOCK]
        if isinstance(entry, Problem):
            raise Rejected(entry)
        return entry

    return clock, client, bars, calls, read, plugin


def test_daily_history_uses_actual_rows_only_and_converts_volume_lots_to_shares() -> None:
    clock, client, bars, calls, read, plugin = _setup("day")
    try:
        bars.extend(bar(clock.at - timedelta(days=n)) for n in [9, 2, 0])
        history = read()
        assert not client.trades.history.called and not client.quotes.get_snapshots.called
        assert [b.start.day for b in history.bars] == [11, 18]
        assert all(b.complete and b.end.hour == 15 for b in history.bars)
        assert history.bars[0].volume_shares == Decimal("12.34") and history.bars[0].amount == Decimal("520.01")
        assert calls == [(0, 2, "none"), (2, 1, "none")]
    finally:
        plugin.close()


@pytest.mark.parametrize(("adjust", "wire"), [("none", "none"), ("forward", "qfq"), ("backward", "hfq")])
def test_adjustment_wire_mapping(adjust: Literal["none", "forward", "backward"], wire: str) -> None:
    clock, _, bars, calls, read, plugin = _setup("5m", adjust, count=3)
    try:
        bars.extend(bar(clock.at - timedelta(minutes=n)) for n in [10, 5, 0])
        history = read()
        assert len(history.bars) == 3
        assert [(b.start.hour, b.start.minute, b.end.hour, b.end.minute) for b in history.bars] == [
            (9, 45, 9, 50),
            (9, 50, 9, 55),
            (9, 55, 10, 0),
        ]
        assert calls == [(0, 3, wire)]
    finally:
        plugin.close()


def test_paging_chunks_at_800_bars() -> None:
    clock, _, bars, calls, read, plugin = _setup("day", "none", count=850)
    try:
        bars.extend(bar(clock.at - timedelta(days=n)) for n in range(900, 0, -1))
        history = read()
        assert len(history.bars) == 850
        assert calls == [(0, 800, "none"), (800, 50, "none")]
    finally:
        plugin.close()


@pytest.mark.parametrize(("period", "minutes"), [("1m", 1), ("5m", 5), ("15m", 15), ("30m", 30), ("60m", 60)])
def test_session_end_is_inclusive_and_rejects_out_of_session_minute_bars(
    period: Literal["1m", "5m", "15m", "30m", "60m"], minutes: int
) -> None:
    clock, _, bars, _, read, plugin = _setup(period, "backward", count=1)
    try:
        clock.at = clock.at.replace(year=2027, hour=15, minute=0)
        for end_at in (
            clock.at.replace(hour=9, minute=30) + timedelta(minutes=minutes),
            clock.at.replace(hour=11, minute=30),
            clock.at.replace(hour=13, minute=0) + timedelta(minutes=minutes),
            clock.at.replace(hour=15, minute=0),
        ):
            bars.clear()
            bars.append(bar(end_at))
            item = read().bars[-1]
            assert item.complete and item.start == end_at - timedelta(minutes=minutes) and item.end == end_at

        for bad_at in (
            clock.at.replace(hour=9, minute=30),
            clock.at.replace(hour=12, minute=0),
            clock.at.replace(hour=13, minute=0),
            clock.at.replace(hour=15, minute=0) + timedelta(minutes=minutes),
        ):
            bars.clear()
            bars.append(bar(bad_at))
            with pytest.raises(Rejected) as invalid:
                read()
            assert invalid.value.problem.code == "read_failed"
    finally:
        plugin.close()


def test_history_short_differs_from_incomplete_page_transport_failure() -> None:
    clock, client, bars, _, read, plugin = _setup("day", "forward")
    try:
        bars.append(bar(clock.at - timedelta(days=1)))
        with pytest.raises(Rejected) as short:
            read()
        assert short.value.problem.code == "history_short"

        original = client.bars.get.side_effect

        def broken(*args: Any, **kwargs: Any) -> Any:
            if kwargs["start"]:
                raise ConnectionError("private")
            return original(*args, **kwargs)

        client.bars.get.side_effect = broken
        with pytest.raises(Rejected) as incomplete:
            read()
        assert incomplete.value.problem.code == "read_failed"
    finally:
        plugin.close()


def test_slow_second_page_preserves_first_page_live_bar_receipt_stamp() -> None:
    clock, client, bars, _, read, plugin = _setup("1m", "none", True, count=2)
    try:
        bars.extend([bar(clock.at), bar(clock.at + timedelta(minutes=1))])
        first_page_at = clock.at
        original = client.bars.get.side_effect

        def short_pages(*args: Any, **kwargs: Any) -> Any:
            page = original(*args, **kwargs)
            if not kwargs["start"]:
                page.bars = page.bars[-1:]
            else:
                clock.at += timedelta(seconds=6)
            return page

        client.bars.get.side_effect = short_pages
        history = read()
        assert history.bars[0].complete is True
        assert history.bars[0].start == first_page_at - timedelta(minutes=1)
        assert history.bars[0].end == first_page_at
        assert history.bars[-1].complete is False
        assert history.bars[-1].start == first_page_at
        assert history.bars[-1].end == first_page_at + timedelta(minutes=1)
        assert history.stamp.received_at == first_page_at
    finally:
        plugin.close()


@pytest.mark.parametrize(("period", "minutes"), [("1m", 1), ("5m", 5), ("15m", 15), ("30m", 30), ("60m", 60)])
def test_midday_break_normalizes_trailing_1300_morning_close_bar(
    period: Literal["1m", "5m", "15m", "30m", "60m"], minutes: int
) -> None:
    clock, _, bars, _, read, plugin = _setup(period, "none", count=2)
    try:
        clock.at = clock.at.replace(hour=11, minute=56)
        morning_close = clock.at.replace(hour=11, minute=30)
        prev_bar_end = morning_close - timedelta(minutes=minutes)
        midday_alias = clock.at.replace(hour=13, minute=0)
        bars.extend([bar(prev_bar_end, close=10.1), bar(midday_alias, close=10.2)])

        history = read()
        assert len(history.bars) == 2
        assert history.bars[0].end == prev_bar_end
        assert history.bars[1].complete is True
        assert history.bars[1].start == prev_bar_end
        assert history.bars[1].end == morning_close
        assert history.bars[1].close == Decimal("10.2")

        bars.clear()
        bars.extend([bar(morning_close, close=10.1), bar(midday_alias, close=10.2)])
        with pytest.raises(Rejected) as duplicate_midday:
            read()
        assert duplicate_midday.value.problem.code == "read_failed"

        bars.clear()
        bars.append(bar(midday_alias - timedelta(days=1), close=10.1))
        bars.append(bar(prev_bar_end, close=10.2))
        with pytest.raises(Rejected) as historical_1300:
            read()
        assert historical_1300.value.problem.code == "read_failed"
    finally:
        plugin.close()


@pytest.mark.parametrize(("period", "minutes"), [("1m", 1), ("5m", 5), ("15m", 15), ("30m", 30), ("60m", 60)])
def test_afternoon_session_normalizes_same_day_1300_morning_close_alias(
    period: Literal["1m", "5m", "15m", "30m", "60m"], minutes: int
) -> None:
    clock, _, bars, _, read, plugin = _setup(period, "none", count=3)
    try:
        clock.at = clock.at.replace(hour=14, minute=56)
        morning_close = clock.at.replace(hour=11, minute=30)
        prev_bar_end = morning_close - timedelta(minutes=minutes)
        midday_alias = clock.at.replace(hour=13, minute=0)
        first_afternoon_end = midday_alias + timedelta(minutes=minutes)
        bars.extend(
            [
                bar(prev_bar_end, close=10.1),
                bar(midday_alias, close=10.2),
                bar(first_afternoon_end, close=10.3),
            ]
        )

        history = read()
        assert [(b.start, b.end, b.close) for b in history.bars] == [
            (prev_bar_end - timedelta(minutes=minutes), prev_bar_end, Decimal("10.1")),
            (prev_bar_end, morning_close, Decimal("10.2")),
            (midday_alias, first_afternoon_end, Decimal("10.3")),
        ]

        bars.clear()
        bars.extend(
            [
                bar(morning_close, close=10.1),
                bar(midday_alias, close=10.2),
                bar(first_afternoon_end, close=10.3),
            ]
        )
        with pytest.raises(Rejected) as duplicate_midday:
            read()
        assert duplicate_midday.value.problem.code == "read_failed"

        bars.clear()
        bars.extend(
            [
                bar(prev_bar_end - timedelta(minutes=minutes), close=10.1),
                bar(midday_alias, close=10.2),
                bar(first_afternoon_end, close=10.3),
            ]
        )
        with pytest.raises(Rejected) as missing_prev_bar:
            read()
        assert missing_prev_bar.value.problem.code == "read_failed"
    finally:
        plugin.close()


def test_histories_batches_members_isolates_history_short_and_preserves_midday_alias() -> None:
    other = Security("SH", "600000")
    short_stock = Security("SZ", "000002")
    clock = Clock(START.replace(hour=11, minute=56))
    morning_close = clock.at.replace(hour=11, minute=30)
    prev_end = morning_close - timedelta(minutes=5)
    midday_alias = clock.at.replace(hour=13, minute=0)
    series = {
        "sz000001": [bar(prev_end, close=10.1), bar(midday_alias, close=10.2)],
        "sh600000": [bar(prev_end, close=20.1), bar(morning_close, close=20.5)],
        "sz000002": [],
    }
    calls: list[tuple[str | list[str], int, int, str]] = []

    def batch_bars(
        code: str | list[str],
        *,
        period: str,
        adjust: str,
        start: int,
        count: int,
        all_pages: bool,
        bar_time: str,
    ) -> Any:
        calls.append((code, start, count, adjust))
        assert isinstance(code, list)
        assert (period, all_pages, bar_time) == ("5m", False, "start")
        return {
            item: Row(
                exchange=item[:2],
                code=item[2:],
                market_id=int(item.startswith("sh")),
                bars=series[item] if start == 0 else [],
            )
            for item in code
        }

    client = Mock()
    client.bars.get.side_effect = batch_bars
    plugin, cap = open_capability(clock, client)
    try:
        spec = InputSpec("5m", "none", False, 2)
        out = cap.histories((STOCK, other, short_stock), spec, clock.at, clock.at + timedelta(minutes=1))
        assert calls == [(["sz000001", "sh600000", "sz000002"], 0, 2, "none")]
        stock_hist = out[STOCK]
        other_hist = out[other]
        short_entry = out[short_stock]
        assert isinstance(stock_hist, History)
        assert stock_hist.bars[-1].end == morning_close and stock_hist.bars[-1].close == Decimal("10.2")
        assert isinstance(other_hist, History)
        assert other_hist.bars[-1].close == Decimal("20.5")
        assert isinstance(short_entry, Problem)
        assert short_entry.code == "history_short" and short_entry.subject == short_stock
    finally:
        plugin.close()
