from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from threading import Event
from types import SimpleNamespace as Row

import pytest
from app.plugin_api import MarketBreadth, MarketBreadthHistory, Rejected
from helpers import BEIJING, END, START, Clock, open_capability, sdk


def _stat(**overrides: object) -> Row:
    data: dict[str, object] = {
        "up_count": 3000,
        "down_count": 1800,
        "neutral_count": 200,
        "suspended_count": 12,
        "total_count": 5012,
        "total_amount": 1_234_567_890.5,
        "total_volume": 800_000.0,
        "total_market_cap": 90_000_000_000_000.0,
        "limit_up_count": 60,
        "limit_down_count": 10,
    }
    data.update(overrides)
    return Row(**data)


def _ladder_row(
    trading_date: str,
    *,
    status: str = "limit_up",
    board_level: object = 1,
    highest_board_level: object = 5,
    code: str = "000001",
    market: str = "SZ",
) -> Row:
    return Row(
        trading_date=trading_date,
        trading_date_value=trading_date.replace("-", ""),
        status=status,
        board_level=board_level,
        highest_board_level=highest_board_level,
        code=code,
        market=market,
        seal_amount=100_000.0,
        broken_count=0,
    )


def _ladder(
    rows: tuple[Row, ...] = (),
    *,
    overview: tuple[dict[str, object], ...] = (),
    ok: bool = True,
) -> Row:
    return Row(ok=ok, rows=rows, market_overview=overview)


def test_market_breadth_maps_all_ten_fields_and_ratios() -> None:
    day = START.date()
    day_text = day.isoformat()
    client = sdk()
    client.helpers.market_stat.return_value = _stat()
    client.f10.limit_up_down_list.return_value = _ladder(
        rows=(
            _ladder_row(day_text, status="limit_up", board_level=5, highest_board_level=5, code="000001"),
            _ladder_row(day_text, status="limit_up", board_level=2, highest_board_level=5, code="000002"),
            *(
                _ladder_row(day_text, status="broken", board_level=None, highest_board_level=5, code=f"{i:06d}")
                for i in range(3, 23)
            ),
            _ladder_row(day_text, status="limit_down", board_level=None, highest_board_level=5, code="000023"),
        )
    )
    plugin, cap = open_capability(Clock(START), client)
    try:
        result = cap.market_breadth(END)
        assert isinstance(result, MarketBreadth)
        assert result.trading_date == day
        assert result.stamp.trading_date == day
        assert result.stamp.source == "eltdx"
        assert result.stamp.received_at == START
        assert result.up_count == 3000
        assert result.down_count == 1800
        assert result.flat_count == 200
        assert result.up_ratio == Decimal("0.6")
        assert result.limit_up_count == 60
        assert result.limit_down_count == 10
        assert result.broken_limit_count == 20
        assert result.seal_rate == Decimal("0.75")
        assert result.highest_board == 5
        assert result.total_amount == Decimal("1234567890.5")
        assert result.problems == ()
        client.helpers.market_stat.assert_called_once_with()
        client.f10.limit_up_down_list.assert_called_once_with(day.strftime("%Y%m%d"), day.strftime("%Y%m%d"))
    finally:
        plugin.close()


def test_market_breadth_stamps_received_at_after_ladder_finishes() -> None:
    clock = Clock(START)
    client = sdk()

    def slow_stat() -> Row:
        clock.at += timedelta(seconds=1)
        return _stat()

    def slow_ladder(*_args: object, **_kwargs: object) -> Row:
        clock.at += timedelta(seconds=4)
        return _ladder(rows=(_ladder_row(START.date().isoformat(), status="broken", highest_board_level=3),))

    client.helpers.market_stat.side_effect = slow_stat
    client.f10.limit_up_down_list.side_effect = slow_ladder
    plugin, cap = open_capability(clock, client)
    try:
        result = cap.market_breadth(END)
        assert result.stamp.received_at == START + timedelta(seconds=5)
        assert result.stamp.trading_date == START.date()
    finally:
        plugin.close()


@pytest.mark.parametrize("failure_mode", ["not_ok", "transport", "bad_rows"])
def test_market_breadth_degrades_only_ladder_fields_when_detail_fails(failure_mode: str) -> None:
    client = sdk()
    client.helpers.market_stat.return_value = _stat()
    if failure_mode == "not_ok":
        client.f10.limit_up_down_list.return_value = _ladder(ok=False)
    elif failure_mode == "transport":
        client.f10.limit_up_down_list.side_effect = OSError("network down")
    else:
        client.f10.limit_up_down_list.return_value = Row(ok=True, rows="invalid")
    plugin, cap = open_capability(Clock(START), client)
    try:
        result = cap.market_breadth(END)
        assert result.up_count == 3000
        assert result.down_count == 1800
        assert result.flat_count == 200
        assert result.up_ratio == Decimal("0.6")
        assert result.limit_up_count == 60
        assert result.limit_down_count == 10
        assert result.total_amount == Decimal("1234567890.5")
        assert result.broken_limit_count is None
        assert result.highest_board is None
        assert result.seal_rate is None
        by_field = {problem.field: problem.code for problem in result.problems}
        assert by_field == {
            "broken_limit_count": "read_failed",
            "highest_board": "read_failed",
            "seal_rate": "read_failed",
        }
    finally:
        plugin.close()


@pytest.mark.parametrize("rows_case", ["empty", "wrong_day"])
def test_market_breadth_missing_or_mismatched_ladder_never_zero_fills(rows_case: str) -> None:
    day = START.date()
    client = sdk()
    client.helpers.market_stat.return_value = _stat()
    rows = (
        ()
        if rows_case == "empty"
        else (_ladder_row((day - timedelta(days=1)).isoformat(), status="broken", highest_board_level=7),)
    )
    client.f10.limit_up_down_list.return_value = _ladder(rows=rows)
    plugin, cap = open_capability(Clock(START), client)
    try:
        result = cap.market_breadth(END)
        assert result.broken_limit_count is None
        assert result.highest_board is None
        assert result.seal_rate is None
        assert result.up_count == 3000
        assert result.up_ratio == Decimal("0.6")
        by_field = {problem.field: problem.code for problem in result.problems}
        assert by_field == {
            "broken_limit_count": "missing_input",
            "highest_board": "missing_input",
            "seal_rate": "missing_input",
        }
    finally:
        plugin.close()


@pytest.mark.parametrize(
    ("bad_field", "bad_value"),
    [
        ("highest_board_level", "--"),
        ("highest_board_level", -1),
        ("board_level", "N/A"),
        ("board_level", 1.5),
    ],
)
def test_market_breadth_degrades_only_highest_board_on_malformed_ladder_cell(bad_field: str, bad_value: object) -> None:
    day_text = START.date().isoformat()
    board_level: object = bad_value if bad_field == "board_level" else 3
    highest_board_level: object = bad_value if bad_field == "highest_board_level" else None
    client = sdk()
    client.helpers.market_stat.return_value = _stat()
    client.f10.limit_up_down_list.return_value = _ladder(
        rows=(
            _ladder_row(
                day_text,
                status="limit_up",
                board_level=board_level,
                highest_board_level=highest_board_level,
                code="000001",
            ),
            _ladder_row(day_text, status="broken", board_level=None, highest_board_level=None, code="000002"),
        )
    )
    plugin, cap = open_capability(Clock(START), client)
    try:
        result = cap.market_breadth(END)
        assert result.broken_limit_count == 1
        assert result.seal_rate == Decimal(60) / Decimal(61)
        assert result.highest_board is None
        by_field = {problem.field: problem.code for problem in result.problems}
        assert by_field == {"highest_board": "missing_input"}
    finally:
        plugin.close()


def test_market_breadth_prefers_valid_highest_board_level_over_malformed_board_level() -> None:
    day_text = START.date().isoformat()
    client = sdk()
    client.helpers.market_stat.return_value = _stat()
    client.f10.limit_up_down_list.return_value = _ladder(
        rows=(
            _ladder_row(day_text, status="limit_up", board_level="N/A", highest_board_level=None, code="000001"),
            _ladder_row(day_text, status="broken", board_level=None, highest_board_level=3, code="000002"),
        )
    )
    plugin, cap = open_capability(Clock(START), client)
    try:
        result = cap.market_breadth(END)
        assert result.broken_limit_count == 1
        assert result.highest_board == 3
        assert result.problems == ()
    finally:
        plugin.close()


def test_market_breadth_history_isolates_malformed_ladder_cell_to_single_day_field() -> None:
    day1 = date(2026, 11, 18)
    day2 = date(2026, 11, 19)
    client = sdk()
    client.f10.limit_up_down_list.return_value = _ladder(
        overview=(_overview_item("20261118"), _overview_item("20261119")),
        rows=(
            _ladder_row("2026-11-18", status="limit_up", board_level=4, highest_board_level=4, code="000001"),
            _ladder_row("2026-11-19", status="limit_up", board_level="--", highest_board_level=None, code="000002"),
            _ladder_row("2026-11-19", status="broken", board_level=None, highest_board_level=None, code="000003"),
        ),
    )
    plugin, cap = open_capability(Clock(START), client)
    try:
        history = cap.market_breadth_history((day1, day2), START, END)
        r1, r2 = history.records
        assert (r1.trading_date, r1.highest_board, r1.broken_limit_count, r1.problems) == (day1, 4, 0, ())
        assert r2.trading_date == day2
        assert r2.up_count == 3000
        assert r2.broken_limit_count == 1
        assert r2.highest_board is None
        by_field = {problem.field: problem.code for problem in r2.problems}
        assert by_field == {"highest_board": "missing_input"}
    finally:
        plugin.close()


def test_market_breadth_handles_unknown_status_and_board_level_fallback() -> None:
    day_text = START.date().isoformat()
    client = sdk()
    client.helpers.market_stat.return_value = _stat()
    client.f10.limit_up_down_list.return_value = _ladder(
        rows=(
            _ladder_row(day_text, status="limit_up", board_level=4, highest_board_level=None, code="000001"),
            _ladder_row(day_text, status="unknown", board_level=None, highest_board_level=None, code="000002"),
        )
    )
    plugin, cap = open_capability(Clock(START), client)
    try:
        result = cap.market_breadth(END)
        assert result.highest_board == 4
        assert result.broken_limit_count is None
        assert result.seal_rate is None
        by_field = {problem.field: problem.code for problem in result.problems}
        assert by_field == {"broken_limit_count": "missing_input", "seal_rate": "missing_input"}
    finally:
        plugin.close()


@pytest.mark.parametrize(
    ("up", "down", "flat", "limit_up", "statuses", "expected_up_ratio", "expected_seal_rate", "missing_fields"),
    [
        (0, 0, 0, 0, ("limit_down",), None, None, {"up_ratio", "seal_rate"}),
        (100, 100, 0, 5, ("limit_up",), Decimal("0.5"), Decimal(1), set()),
        (0, 200, 0, 0, ("broken", "broken", "broken"), Decimal(0), Decimal(0), set()),
    ],
)
def test_market_breadth_ratio_edge_cases(
    up: int,
    down: int,
    flat: int,
    limit_up: int,
    statuses: tuple[str, ...],
    expected_up_ratio: Decimal | None,
    expected_seal_rate: Decimal | None,
    missing_fields: set[str],
) -> None:
    day_text = START.date().isoformat()
    client = sdk()
    client.helpers.market_stat.return_value = _stat(
        up_count=up, down_count=down, neutral_count=flat, limit_up_count=limit_up
    )
    client.f10.limit_up_down_list.return_value = _ladder(
        rows=tuple(
            _ladder_row(day_text, status=st, board_level=1 if st == "limit_up" else None, highest_board_level=0)
            for st in statuses
        )
    )
    plugin, cap = open_capability(Clock(START), client)
    try:
        result = cap.market_breadth(END)
        assert result.up_ratio == expected_up_ratio
        assert result.seal_rate == expected_seal_rate
        assert {p.field for p in result.problems} == missing_fields
    finally:
        plugin.close()


def test_market_breadth_partial_none_in_stat_keeps_verifiable_fields() -> None:
    day_text = START.date().isoformat()
    client = sdk()
    client.helpers.market_stat.return_value = _stat(neutral_count=None)
    client.f10.limit_up_down_list.return_value = _ladder(
        rows=(_ladder_row(day_text, status="broken", highest_board_level=3),)
    )
    plugin, cap = open_capability(Clock(START), client)
    try:
        result = cap.market_breadth(END)
        assert result.flat_count is None
        assert result.up_ratio is None
        assert result.up_count == 3000
        assert result.highest_board == 3
        assert result.broken_limit_count == 1
        assert {p.field for p in result.problems} == {"flat_count", "up_ratio"}
    finally:
        plugin.close()


@pytest.mark.parametrize(
    "bad_stat",
    [
        None,
        _stat(up_count=-1),
        _stat(down_count=True),
        _stat(neutral_count=1.5),
        _stat(total_amount=-1.0),
        _stat(total_amount=float("nan")),
        _stat(total_amount=float("inf")),
    ],
)
def test_market_breadth_rejects_invalid_primary_stat(bad_stat: object) -> None:
    client = sdk()
    client.helpers.market_stat.return_value = bad_stat
    plugin, cap = open_capability(Clock(START), client)
    try:
        with pytest.raises(Rejected) as caught:
            cap.market_breadth(END)
        assert caught.value.problem.code == "read_failed"
        client.f10.limit_up_down_list.assert_not_called()
    finally:
        plugin.close()


def test_market_breadth_rejects_f10_wrapped_timeout_without_retry_or_degradation() -> None:
    from eltdx.exceptions import TransportError

    client = sdk()
    client.helpers.market_stat.return_value = _stat()
    plugin, cap = open_capability(Clock(START), client)
    try:
        plain = TransportError("TQLEX request timed out for CWServ.cfg_fx_lbtt")
        chained = TransportError("TQLEX request timed out for CWServ.cfg_fx_lbtt")
        chained.__cause__ = TimeoutError("timed out")
        for exc in (plain, chained):
            client.f10.limit_up_down_list.reset_mock()
            client.f10.limit_up_down_list.side_effect = exc
            with pytest.raises(Rejected) as timed_out:
                cap.market_breadth(END)
            assert timed_out.value.problem.code == "timeout"
            assert client.f10.limit_up_down_list.call_count == 1

            client.f10.limit_up_down_list.reset_mock()
            client.f10.limit_up_down_list.side_effect = exc
            with pytest.raises(Rejected) as hist_timed_out:
                cap.market_breadth_history((date(2026, 11, 18),), START, END)
            assert hist_timed_out.value.problem.code == "timeout"
            assert client.f10.limit_up_down_list.call_count == 1

        client.f10.limit_up_down_list.reset_mock()
        client.f10.limit_up_down_list.side_effect = TransportError("TQLEX HTTP error 502 for CWServ.cfg_fx_lbtt")
        degraded = cap.market_breadth(END)
        assert degraded.broken_limit_count is None
        assert {p.field: p.code for p in degraded.problems} == {
            "broken_limit_count": "read_failed",
            "highest_board": "read_failed",
            "seal_rate": "read_failed",
        }

        client.f10.limit_up_down_list.reset_mock()
        client.f10.limit_up_down_list.side_effect = TransportError("TQLEX HTTP error 502 for CWServ.cfg_fx_lbtt")
        with pytest.raises(Rejected) as http_failed:
            cap.market_breadth_history((date(2026, 11, 18),), START, END)
        assert http_failed.value.problem.code == "read_failed"
    finally:
        plugin.close()


def test_market_breadth_rejects_transport_and_timeout_failures() -> None:
    client = sdk()
    client.helpers.market_stat.side_effect = OSError("connection reset")
    plugin, cap = open_capability(Clock(START), client)
    try:
        with pytest.raises(Rejected) as caught:
            cap.market_breadth(END)
        assert caught.value.problem.code == "read_failed"
        client.f10.limit_up_down_list.assert_not_called()

        client.helpers.market_stat.side_effect = TimeoutError("timed out")
        with pytest.raises(Rejected) as timed_out:
            cap.market_breadth(END)
        assert timed_out.value.problem.code == "timeout"
    finally:
        plugin.close()


def test_market_breadth_honors_stop_signal_and_deadline() -> None:
    client = sdk()
    client.helpers.market_stat.return_value = _stat()
    client.f10.limit_up_down_list.return_value = _ladder()
    plugin, cap = open_capability(Clock(START), client)
    try:
        stop_before = Event()
        stop_before.set()
        with pytest.raises(Rejected) as stopped:
            cap.market_breadth(END, stop=stop_before)
        assert stopped.value.problem.code == "timeout"
        client.helpers.market_stat.assert_not_called()

        with pytest.raises(Rejected) as expired:
            cap.market_breadth(START)
        assert expired.value.problem.code == "timeout"
        client.helpers.market_stat.assert_not_called()

        stop_mid = Event()

        def stat_then_stop() -> Row:
            stop_mid.set()
            return _stat()

        client.helpers.market_stat.side_effect = stat_then_stop
        with pytest.raises(Rejected) as stopped_mid:
            cap.market_breadth(END, stop=stop_mid)
        assert stopped_mid.value.problem.code == "timeout"
        client.f10.limit_up_down_list.assert_not_called()
    finally:
        plugin.close()


def _overview_item(
    trade_date: object,
    *,
    advancing: object = 3000,
    declining: object = 1800,
    flat: object = 200,
    limit_up: object = 60,
    limit_down: object = 10,
    today_amount: object = 1_500_000_000_000.25,
) -> dict[str, object]:
    return {
        "trade_date": trade_date,
        "advancing_count": advancing,
        "declining_count": declining,
        "flat_count": flat,
        "limit_up_count": limit_up,
        "limit_down_count": limit_down,
        "today_amount": today_amount,
    }


def test_market_breadth_history_aligns_closed_days_and_filters_unclosed() -> None:
    day1 = date(2026, 11, 18)
    day2 = date(2026, 11, 19)
    today = START.date()
    tomorrow = today + timedelta(days=1)
    client = sdk()
    client.f10.limit_up_down_list.return_value = _ladder(
        overview=(
            _overview_item(
                "2026-11-19",
                advancing=1000,
                declining=4000,
                flat=0,
                limit_up=30,
                limit_down=20,
                today_amount=987_654_321_000.0,
            ),
            _overview_item(
                "20261118",
                advancing="3000",
                declining="1800",
                flat="200",
                limit_up="60",
                limit_down="10",
                today_amount="1500000000000.25",
            ),
            _overview_item(today.strftime("%Y%m%d"), advancing=9999),
        ),
        rows=(
            _ladder_row("2026-11-18", status="limit_up", board_level=5, highest_board_level=5, code="000001"),
            *(
                _ladder_row("2026-11-18", status="broken", board_level=None, highest_board_level=5, code=f"{i:06d}")
                for i in range(2, 22)
            ),
            _ladder_row(
                "2026-11-19", status="limit_up", board_level=3, highest_board_level=3, code="600001", market="SH"
            ),
            _ladder_row(today.isoformat(), status="broken", highest_board_level=9, code="600002", market="SH"),
        ),
    )
    plugin, cap = open_capability(Clock(START), client)
    try:
        history = cap.market_breadth_history((day2, today, day1, day1, tomorrow), START, END)
        assert isinstance(history, MarketBreadthHistory)
        assert history.stamp.received_at == START
        assert history.stamp.source == "eltdx"
        assert [rec.trading_date for rec in history.records] == [day1, day2]

        r1, r2 = history.records
        assert (r1.up_count, r1.down_count, r1.flat_count) == (3000, 1800, 200)
        assert r1.up_ratio == Decimal("0.6")
        assert (r1.limit_up_count, r1.limit_down_count, r1.broken_limit_count) == (60, 10, 20)
        assert r1.seal_rate == Decimal("0.75")
        assert r1.highest_board == 5
        assert r1.total_amount == Decimal("1500000000000.25")
        assert r1.problems == ()

        assert (r2.up_count, r2.down_count, r2.flat_count) == (1000, 4000, 0)
        assert r2.up_ratio == Decimal("0.2")
        assert (r2.limit_up_count, r2.limit_down_count, r2.broken_limit_count) == (30, 20, 0)
        assert r2.seal_rate == Decimal(1)
        assert r2.highest_board == 3
        assert r2.total_amount == Decimal("987654321000.0")
        assert r2.problems == ()

        client.f10.limit_up_down_list.assert_called_once_with("20261118", "20261119", include_summary=True)
    finally:
        plugin.close()


def test_market_breadth_history_retains_per_day_partial_missing_and_omits_absent_days() -> None:
    day1 = date(2026, 11, 17)
    day2 = date(2026, 11, 18)
    day3 = date(2026, 11, 19)
    client = sdk()
    client.f10.limit_up_down_list.return_value = _ladder(
        overview=(_overview_item("20261117", today_amount=""),),
        rows=(_ladder_row("2026-11-19", status="broken", highest_board_level=4, code="000001"),),
    )
    plugin, cap = open_capability(Clock(START), client)
    try:
        history = cap.market_breadth_history((day1, day2, day3), START, END)
        assert [rec.trading_date for rec in history.records] == [day1, day3]

        only_overview, only_rows = history.records
        assert only_overview.up_count == 3000
        assert only_overview.up_ratio == Decimal("0.6")
        assert only_overview.total_amount is None
        assert only_overview.broken_limit_count is None
        assert only_overview.highest_board is None
        assert only_overview.seal_rate is None
        assert {p.field for p in only_overview.problems} == {
            "total_amount",
            "broken_limit_count",
            "highest_board",
            "seal_rate",
        }

        assert only_rows.broken_limit_count == 1
        assert only_rows.highest_board == 4
        assert only_rows.up_count is None
        assert only_rows.up_ratio is None
        assert only_rows.seal_rate is None
        assert only_rows.total_amount is None
        assert {p.field for p in only_rows.problems} == {
            "up_count",
            "down_count",
            "flat_count",
            "up_ratio",
            "limit_up_count",
            "limit_down_count",
            "seal_rate",
            "total_amount",
        }
    finally:
        plugin.close()


def test_market_breadth_history_skips_request_when_no_closed_days_before_as_of() -> None:
    today = START.date()
    after_close = datetime(2026, 11, 20, 16, 0, tzinfo=BEIJING)
    before_close = datetime(2026, 11, 20, 14, 59, tzinfo=BEIJING)
    client = sdk()
    plugin, cap = open_capability(Clock(after_close), client)
    try:
        empty = cap.market_breadth_history((today,), before_close, after_close + timedelta(seconds=30))
        assert empty.records == ()
        client.f10.limit_up_down_list.assert_not_called()
    finally:
        plugin.close()


@pytest.mark.parametrize(
    "case",
    ["not_ok", "empty_window", "duplicate_day", "bad_overview", "bad_rows", "negative_count", "transport"],
)
def test_market_breadth_history_rejects_invalid_or_failed_responses(case: str) -> None:
    day1 = date(2026, 11, 18)
    day2 = date(2026, 11, 19)
    client = sdk()
    if case == "not_ok":
        client.f10.limit_up_down_list.return_value = _ladder(ok=False)
    elif case == "empty_window":
        client.f10.limit_up_down_list.return_value = _ladder(overview=(), rows=())
    elif case == "duplicate_day":
        client.f10.limit_up_down_list.return_value = _ladder(
            overview=(_overview_item("20261118"), _overview_item("2026-11-18"))
        )
    elif case == "bad_overview":
        client.f10.limit_up_down_list.return_value = Row(ok=True, market_overview=("bad",), rows=())
    elif case == "bad_rows":
        client.f10.limit_up_down_list.return_value = Row(ok=True, market_overview=(), rows="bad")
    elif case == "negative_count":
        client.f10.limit_up_down_list.return_value = _ladder(overview=(_overview_item("20261118", advancing=-1),))
    else:
        client.f10.limit_up_down_list.side_effect = OSError("upstream reset")
    plugin, cap = open_capability(Clock(START), client)
    try:
        with pytest.raises(Rejected) as caught:
            cap.market_breadth_history((day1, day2), START, END)
        assert caught.value.problem.code == "read_failed"
    finally:
        plugin.close()


def test_market_breadth_history_honors_stop_signal_and_deadline() -> None:
    day1 = date(2026, 11, 18)
    client = sdk()
    client.f10.limit_up_down_list.return_value = _ladder(overview=(_overview_item("20261118"),))
    plugin, cap = open_capability(Clock(START), client)
    try:
        stop = Event()
        stop.set()
        with pytest.raises(Rejected) as stopped:
            cap.market_breadth_history((day1,), START, END, stop=stop)
        assert stopped.value.problem.code == "timeout"
        client.f10.limit_up_down_list.assert_not_called()

        with pytest.raises(Rejected) as expired:
            cap.market_breadth_history((day1,), START, START)
        assert expired.value.problem.code == "timeout"
        client.f10.limit_up_down_list.assert_not_called()

        with pytest.raises(Rejected) as empty_stopped:
            cap.market_breadth_history((START.date(),), START, END, stop=stop)
        assert empty_stopped.value.problem.code == "timeout"
        client.f10.limit_up_down_list.assert_not_called()

        with pytest.raises(Rejected) as empty_expired:
            cap.market_breadth_history((START.date(),), START, START)
        assert empty_expired.value.problem.code == "timeout"
        client.f10.limit_up_down_list.assert_not_called()

        stop_mid = Event()

        def ladder_then_stop(*_args: object, **_kwargs: object) -> Row:
            stop_mid.set()
            return _ladder(overview=(_overview_item("20261118"),))

        client.f10.limit_up_down_list.side_effect = ladder_then_stop
        with pytest.raises(Rejected) as stopped_mid:
            cap.market_breadth_history((day1,), START, END, stop=stop_mid)
        assert stopped_mid.value.problem.code == "timeout"
    finally:
        plugin.close()


@pytest.mark.parametrize(
    "raw_date",
    [
        "2026/11/19",
        "2026-11-19 00:00:00",
        datetime(2026, 11, 18, 16, 0, tzinfo=UTC),
    ],
)
def test_market_breadth_history_parses_common_date_formats_and_utc_datetimes(raw_date: object) -> None:
    day = date(2026, 11, 19)
    client = sdk()
    client.f10.limit_up_down_list.return_value = _ladder(
        overview=(_overview_item(raw_date),),
        rows=(
            Row(
                trading_date=raw_date,
                trading_date_value=raw_date,
                status="broken",
                board_level=None,
                highest_board_level=4,
                code="000001",
                market="SZ",
            ),
        ),
    )
    plugin, cap = open_capability(Clock(START), client)
    try:
        history = cap.market_breadth_history((day,), START, END)
        (record_item,) = history.records
        assert record_item.trading_date == day
        assert record_item.up_count == 3000
        assert record_item.broken_limit_count == 1
        assert record_item.highest_board == 4
        assert record_item.problems == ()
    finally:
        plugin.close()


def test_market_breadth_history_parses_real_eltdx_ladder_models() -> None:
    from eltdx.f10.models import LimitBoardLadder, LimitBoardLadderRow

    day1 = date(2026, 11, 19)
    ladder = LimitBoardLadder(
        entry="CWServ.cfg_fx_lbtt",
        request_body={},
        error_code=0,
        start_date="20261119",
        end_date="20261119",
        rows=(
            LimitBoardLadderRow(
                trading_date="2026-11-19",
                trading_date_value="20261119",
                board_level=3,
                code="000001",
                market_id=0,
                limit_reason="",
                seal_amount=100_000.0,
                name="样例甲",
                limit_reason_extra="",
                limit_time="09:35",
                broken_count=0,
                industry="银行",
                limit_type=1,
                success_rate=None,
                highest_board_level=3,
                raw={},
            ),
            LimitBoardLadderRow(
                trading_date="2026-11-19",
                trading_date_value="20261119",
                board_level=None,
                code="600001",
                market_id=1,
                limit_reason="",
                seal_amount=None,
                name="样例乙",
                limit_reason_extra="",
                limit_time="",
                broken_count=1,
                industry="科技",
                limit_type=3,
                success_rate=None,
                highest_board_level=3,
                raw={},
            ),
            LimitBoardLadderRow(
                trading_date="2026-11-19",
                trading_date_value="20261119",
                board_level=None,
                code="000002",
                market_id=0,
                limit_reason="",
                seal_amount=None,
                name="样例丙",
                limit_reason_extra="",
                limit_time="",
                broken_count=0,
                industry="地产",
                limit_type=0,
                success_rate=None,
                highest_board_level=3,
                raw={},
            ),
        ),
        summary=(
            {
                "N001": "20261119",
                "N002": 3200,
                "N003": 1600,
                "N004": 200,
                "N005": 4,
                "N006": 2,
                "N007": 1_234_567_890_000.0,
                "N008": 1_100_000_000_000.0,
            },
        ),
        raw={},
    )
    client = sdk()
    client.f10.limit_up_down_list.return_value = ladder
    plugin, cap = open_capability(Clock(START), client)
    try:
        history = cap.market_breadth_history((day1,), START, END)
        (record_item,) = history.records
        assert record_item.trading_date == day1
        assert (record_item.up_count, record_item.down_count, record_item.flat_count) == (3200, 1600, 200)
        assert record_item.up_ratio == Decimal("0.64")
        assert (record_item.limit_up_count, record_item.limit_down_count, record_item.broken_limit_count) == (4, 2, 1)
        assert record_item.seal_rate == Decimal("0.8")
        assert record_item.highest_board == 3
        assert record_item.total_amount == Decimal("1234567890000.0")
        assert record_item.problems == ()
    finally:
        plugin.close()
