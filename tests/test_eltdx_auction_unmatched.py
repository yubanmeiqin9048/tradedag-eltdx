from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace as Row

from eltdx.exceptions import EltdxError
from eltdx.models import AuctionPoint, AuctionSeries
from helpers import BEIJING, END, START, STOCK, Clock, open_capability, record, sdk
from tradedag_sdk import Quote, Security


def _point(
    *,
    time_seconds: int,
    matched_volume: int,
    unmatched_signed_raw: int,
    price: float = 8.15,
    index: int = 0,
) -> AuctionPoint:
    hour, rem = divmod(time_seconds, 3600)
    minute, second = divmod(rem, 60)
    direction = 1 if unmatched_signed_raw >= 0 else -1
    return AuctionPoint(
        index=index,
        minute_of_day_raw=hour * 60 + minute,
        second_raw=second,
        time_label=f"{hour:02d}:{minute:02d}:{second:02d}",
        time_seconds=time_seconds,
        price=price,
        price_milli=round(price * 1000),
        matched_volume=matched_volume,
        unmatched_signed_raw=unmatched_signed_raw,
        unmatched_volume=abs(unmatched_signed_raw),
        unmatched_direction_raw=direction,
        reserved_zero_0e=0,
    )


_DEFAULT_DAY = START.date()


def _series(
    security: Security,
    points: tuple[AuctionPoint, ...],
    *,
    trading_date: date | None = _DEFAULT_DAY,
) -> AuctionSeries:
    market_id = 1 if security.market == "SH" else 0
    return AuctionSeries(
        exchange=security.market.lower(),
        market_id=market_id,
        code=security.code,
        trading_date=trading_date,
        mode_or_selector_raw=0,
        start_raw=0,
        limit_or_count_raw=len(points),
        points=points,
    )


def test_open_auction_unmatched_reads_sell_buy_zero_and_zero_matched_without_requiring_open_price_match() -> None:
    s_sell = Security("SZ", "000001")
    s_buy = Security("SH", "600519")
    s_zero = Security("SZ", "000002")
    s_no_match = Security("SH", "600000")

    client = sdk()
    client.quotes.get_snapshots.return_value = [
        Row(exchange="sz", code="000001", market_id=0, last_price=8.40, pre_close_price=8.00, open_price=8.08),
        Row(exchange="sh", code="600519", market_id=1, last_price=1500.0, pre_close_price=1490.0, open_price=1505.0),
        Row(exchange="sz", code="000002", market_id=0, last_price=7.10, pre_close_price=7.00, open_price=7.05),
        Row(exchange="sh", code="600000", market_id=1, last_price=10.00, pre_close_price=10.00, open_price=0.0),
    ]
    series_map = {
        "sz000001": _series(
            s_sell,
            (
                _point(
                    time_seconds=9 * 3600 + 24 * 60 + 50, matched_volume=8000, unmatched_signed_raw=-100, price=8.12
                ),
                _point(
                    time_seconds=9 * 3600 + 25 * 60 + 1, matched_volume=10000, unmatched_signed_raw=-350, price=8.15
                ),
            ),
        ),
        "sh600519": _series(
            s_buy,
            (
                _point(
                    time_seconds=9 * 3600 + 24 * 60 + 58, matched_volume=5000, unmatched_signed_raw=200, price=1502.0
                ),
            ),
        ),
        "sz000002": _series(
            s_zero,
            (_point(time_seconds=9 * 3600 + 24 * 60 + 59, matched_volume=4000, unmatched_signed_raw=0, price=7.05),),
        ),
        "sh600000": _series(
            s_no_match,
            (_point(time_seconds=9 * 3600 + 24 * 60 + 57, matched_volume=0, unmatched_signed_raw=-120, price=10.00),),
        ),
    }
    client.auctions.series.side_effect = lambda code: series_map[code]

    clock = Clock(datetime(2026, 11, 20, 9, 25, 30, tzinfo=BEIJING))
    plugin, cap = open_capability(clock, client)
    try:
        out = cap.quotes(
            (s_sell, s_buy, s_zero, s_no_match),
            clock.now() + timedelta(seconds=30),
            fields=("last", "auction_unmatched_amount", "auction_unmatched_ratio"),
        )
        q_sell = out[s_sell]
        assert isinstance(q_sell, Quote)
        assert q_sell.open == Decimal("8.08")
        assert q_sell.auction_unmatched_amount == Decimal("-285250.00")
        assert q_sell.auction_unmatched_ratio == Decimal("-0.035")

        q_buy = out[s_buy]
        assert isinstance(q_buy, Quote)
        assert q_buy.auction_unmatched_amount == Decimal("30040000.00")
        assert q_buy.auction_unmatched_ratio == Decimal("0.04")

        q_zero = out[s_zero]
        assert isinstance(q_zero, Quote)
        assert q_zero.auction_unmatched_amount == Decimal(0)
        assert q_zero.auction_unmatched_ratio == Decimal(0)

        q_no_match = out[s_no_match]
        assert isinstance(q_no_match, Quote)
        assert q_no_match.open is None
        assert q_no_match.auction_unmatched_amount == Decimal("-120000.00")
        assert q_no_match.auction_unmatched_ratio is None
    finally:
        plugin.close()


def test_open_auction_unmatched_ignores_afternoon_points_and_handles_etf_and_index() -> None:
    etf = Security("SH", "510300")
    index = Security("SH", "000300")

    client = sdk()
    client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        []
        if start
        else [
            Row(exchange="sh", code="510300", name="沪深300ETF", category="etf", multiple=100, decimal=3),
            Row(exchange="sh", code="000300", name="沪深300", category="index"),
        ]
        if market == "sh"
        else []
    )
    client.quotes.get_snapshots.return_value = [
        Row(exchange="sh", code="510300", market_id=1, last_price=4.120, pre_close_price=4.100, open_price=4.115),
        Row(exchange="sh", code="000300", market_id=1, last_price=3900.0, pre_close_price=3880.0, open_price=3890.0),
    ]
    client.auctions.series.return_value = _series(
        etf,
        (
            _point(time_seconds=9 * 3600 + 24 * 60 + 58, matched_volume=20000, unmatched_signed_raw=-1000, price=4.112),
            _point(time_seconds=14 * 3600 + 59 * 60 + 59, matched_volume=50000, unmatched_signed_raw=5000, price=4.120),
        ),
        trading_date=None,
    )

    clock = Clock(datetime(2026, 11, 20, 15, 5, 0, tzinfo=BEIJING))
    plugin, cap = open_capability(clock, client)
    try:
        out = cap.quotes(
            (etf, index),
            clock.now() + timedelta(seconds=30),
            fields=("last", "auction_unmatched_amount", "auction_unmatched_ratio"),
        )
        client.auctions.series.assert_called_once_with("sh510300")
        q_etf = out[etf]
        assert isinstance(q_etf, Quote)
        assert q_etf.auction_unmatched_amount == Decimal("-411200.000")
        assert q_etf.auction_unmatched_ratio == Decimal("-0.05")

        q_index = out[index]
        assert isinstance(q_index, Quote)
        assert q_index.auction_unmatched_amount is None
        assert q_index.auction_unmatched_ratio is None
    finally:
        plugin.close()


def test_open_auction_unmatched_skips_before_0925_and_when_unrequested() -> None:
    client = sdk()
    early = Clock(datetime(2026, 11, 20, 9, 24, 59, tzinfo=BEIJING))
    plugin, cap = open_capability(early, client)
    try:
        res_early = cap.quotes(
            (STOCK,),
            early.now() + timedelta(seconds=30),
            fields=("last", "auction_amount", "auction_unmatched_amount", "auction_unmatched_ratio"),
        )
        q_early = res_early[STOCK]
        assert isinstance(q_early, Quote)
        assert q_early.auction_amount is None
        assert q_early.auction_unmatched_amount is None
        assert q_early.auction_unmatched_ratio is None
        client.auctions.series.assert_not_called()

        early.at = datetime(2026, 11, 20, 9, 26, 0, tzinfo=BEIJING)
        res_core = cap.quotes((STOCK,), early.now() + timedelta(seconds=30), fields=("last",))
        assert isinstance(res_core[STOCK], Quote)
        client.auctions.series.assert_not_called()
    finally:
        plugin.close()


def test_open_auction_unmatched_rejects_stale_day_or_future_points() -> None:
    client = sdk()
    clock = Clock(datetime(2026, 11, 20, 9, 26, 0, tzinfo=BEIJING))
    plugin, cap = open_capability(clock, client)
    try:
        client.auctions.series.return_value = _series(
            STOCK,
            (_point(time_seconds=9 * 3600 + 24 * 60 + 58, matched_volume=1000, unmatched_signed_raw=-50),),
            trading_date=date(2026, 11, 19),
        )
        q_wrong_day = cap.quotes((STOCK,), END, fields=("auction_unmatched_ratio",))[STOCK]
        assert isinstance(q_wrong_day, Quote)
        assert q_wrong_day.auction_unmatched_ratio is None
        assert q_wrong_day.problems == ()

        client.auctions.series.return_value = _series(
            STOCK,
            (
                _point(time_seconds=9 * 3600 + 24 * 60 + 58, matched_volume=1000, unmatched_signed_raw=-50),
                _point(time_seconds=14 * 3600 + 59 * 60 + 58, matched_volume=2000, unmatched_signed_raw=100),
            ),
            trading_date=START.date(),
        )
        q_future = cap.quotes((STOCK,), END, fields=("auction_unmatched_ratio",))[STOCK]
        assert isinstance(q_future, Quote)
        assert q_future.auction_unmatched_ratio is None
        assert q_future.problems == ()

        client.session.heartbeat.return_value = Row(server_date=date(2026, 11, 19))
        client.auctions.series.return_value = _series(
            STOCK,
            (_point(time_seconds=9 * 3600 + 24 * 60 + 58, matched_volume=1000, unmatched_signed_raw=-50),),
            trading_date=None,
        )
        q_old_session = cap.quotes((STOCK,), END, fields=("auction_unmatched_ratio",))[STOCK]
        assert isinstance(q_old_session, Quote)
        assert q_old_session.auction_unmatched_ratio is None
        assert q_old_session.problems == ()
    finally:
        plugin.close()


def test_open_auction_unmatched_soft_errors_attach_field_problems_without_breaking_core_quote() -> None:
    other = Security("SH", "600519")
    client = sdk()
    client.quotes.get_snapshots.return_value = [
        record(last_price=8.4, pre_close_price=8.0, open_price=8.08),
        Row(exchange="sh", code="600519", market_id=1, last_price=1500.0, pre_close_price=1490.0, open_price=1505.0),
    ]

    def series_side_effect(code: str) -> AuctionSeries:
        if code == "sz000001":
            raise EltdxError("auction series decode error")
        return _series(
            other,
            (_point(time_seconds=9 * 3600 + 24 * 60 + 58, matched_volume=5000, unmatched_signed_raw=-250),),
        )

    client.auctions.series.side_effect = series_side_effect
    plugin, cap = open_capability(Clock(), client)
    try:
        out = cap.quotes(
            (STOCK, other),
            END,
            fields=("last", "auction_unmatched_amount", "auction_unmatched_ratio"),
        )
        q_bad = out[STOCK]
        assert isinstance(q_bad, Quote)
        assert q_bad.last == Decimal("8.4")
        assert q_bad.auction_unmatched_amount is None
        assert q_bad.auction_unmatched_ratio is None
        assert {p.field for p in q_bad.problems if p.code == "read_failed"} == {
            "auction_unmatched_amount",
            "auction_unmatched_ratio",
        }

        q_ok = out[other]
        assert isinstance(q_ok, Quote)
        assert q_ok.auction_unmatched_amount == Decimal("-203750.00")
        assert q_ok.auction_unmatched_ratio == Decimal("-0.05")
        assert q_ok.problems == ()

        client.auctions.series.side_effect = lambda _code: _series(
            other,
            (_point(time_seconds=9 * 3600 + 24 * 60 + 58, matched_volume=5000, unmatched_signed_raw=-250),),
        )
        q_mismatch = cap.quotes((STOCK,), END, fields=("auction_unmatched_ratio",))[STOCK]
        assert isinstance(q_mismatch, Quote)
        assert {p.field for p in q_mismatch.problems if p.code == "read_failed"} == {"auction_unmatched_ratio"}

        client.auctions.series.side_effect = EltdxError("auction amount series error")
        q_amount_only = cap.quotes((STOCK,), END, fields=("last", "auction_amount"))[STOCK]
        assert isinstance(q_amount_only, Quote)
        assert q_amount_only.last == Decimal("8.4")
        assert q_amount_only.auction_amount is None
        assert q_amount_only.problems == ()
    finally:
        plugin.close()


def test_open_auction_amount_uses_single_series_packet_without_trades_today() -> None:
    s_snap_amt = Security("SZ", "000001")
    s_fallback = Security("SH", "600519")
    s_mismatch = Security("SZ", "000002")
    s_zero_price = Security("SH", "600000")

    client = sdk()
    client.quotes.get_snapshots.return_value = [
        Row(
            exchange="sz",
            code="000001",
            market_id=0,
            last_price=8.40,
            pre_close_price=8.00,
            open_price=8.08,
            open_amount_yuan=808000.0,
        ),
        Row(
            exchange="sh",
            code="600519",
            market_id=1,
            last_price=1500.0,
            pre_close_price=1490.0,
            open_price=1505.0,
        ),
        Row(
            exchange="sz",
            code="000002",
            market_id=0,
            last_price=7.10,
            pre_close_price=7.00,
            open_price=7.05,
            open_amount_yuan=999999.0,
        ),
        Row(
            exchange="sh",
            code="600000",
            market_id=1,
            last_price=10.00,
            pre_close_price=10.00,
            open_price=10.00,
        ),
    ]
    series_map = {
        "sz000001": _series(
            s_snap_amt,
            (_point(time_seconds=9 * 3600 + 25 * 60, matched_volume=1000, unmatched_signed_raw=-200, price=8.08),),
        ),
        "sh600519": _series(
            s_fallback,
            (_point(time_seconds=9 * 3600 + 25 * 60, matched_volume=50, unmatched_signed_raw=10, price=1505.0),),
        ),
        "sz000002": _series(
            s_mismatch,
            (_point(time_seconds=9 * 3600 + 25 * 60, matched_volume=500, unmatched_signed_raw=0, price=7.06),),
        ),
        "sh600000": _series(
            s_zero_price,
            (_point(time_seconds=9 * 3600 + 25 * 60, matched_volume=0, unmatched_signed_raw=-100, price=0.0),),
        ),
    }
    client.auctions.series.side_effect = lambda code: series_map[code]

    clock = Clock(datetime(2026, 11, 20, 9, 25, 30, tzinfo=BEIJING))
    plugin, cap = open_capability(clock, client)
    try:
        out = cap.quotes(
            (s_snap_amt, s_fallback, s_mismatch, s_zero_price),
            clock.now() + timedelta(seconds=30),
            fields=("auction_amount", "auction_unmatched_amount", "auction_unmatched_ratio"),
        )
        client.trades.today.assert_not_called()
        assert client.auctions.series.call_count == 4

        q_snap = out[s_snap_amt]
        assert isinstance(q_snap, Quote)
        assert q_snap.auction_amount == Decimal("808000.0")
        assert q_snap.auction_unmatched_amount == Decimal("-161600.00")
        assert q_snap.auction_unmatched_ratio == Decimal("-0.2")

        q_fb = out[s_fallback]
        assert isinstance(q_fb, Quote)
        assert q_fb.auction_amount == Decimal("7525000.00")
        assert q_fb.auction_unmatched_amount == Decimal("1505000.00")
        assert q_fb.auction_unmatched_ratio == Decimal("0.2")

        q_mis = out[s_mismatch]
        assert isinstance(q_mis, Quote)
        assert q_mis.auction_amount is None
        assert q_mis.auction_unmatched_amount == Decimal(0)
        assert q_mis.auction_unmatched_ratio == Decimal(0)

        q_zero_p = out[s_zero_price]
        assert isinstance(q_zero_p, Quote)
        assert q_zero_p.auction_amount is None
        assert q_zero_p.auction_unmatched_amount is None
        assert q_zero_p.auction_unmatched_ratio is None
    finally:
        plugin.close()
