import importlib
import time as pytime
from datetime import date, timedelta
from decimal import Decimal
from threading import Event, Thread, get_ident
from types import SimpleNamespace as Row
from unittest.mock import DEFAULT, Mock

import pytest
from eltdx.models import QuoteLevel, TradePage, TradeTick
from helpers import END, START, STOCK, Clock, bar, load_transport_module, open_capability, record, sdk
from tradedag_sdk import Problem, Quote, Rejected, Security, SecurityFacts, logger
from tradedag_sdk.market import AuctionSession


def test_dragon_board_date_coverage_and_duplicates() -> None:
    client = sdk()
    plugin, cap = open_capability(Clock(), client)
    day = START.date() - timedelta(days=1)
    try:
        assert cap.dragon_board(START.date(), START, END).members is None
        client.f10.call.assert_not_called()
        rows = [{"sc": 0, "code": "002685"}, {"sc": 1, "code": "688066"}] * 2 + [
            {"sc": 2, "code": "920001"},
            {"sc": 1, "code": "113060"},
        ]
        response = Row(ok=True, tables=[Row(rows=rows), Row(rows=[{"mxt": day.isoformat()}])])
        client.f10.call.return_value = response
        assert cap.dragon_board(day, START, END).members == {Security("SH", "688066"), Security("SZ", "002685")}
        client.f10.call.assert_called_once_with("CWServ.tdxsj_lhbd_lhbzl", params=["0", day.isoformat(), "1"])
        for partial in [rows[:1], []]:
            response.tables[0].rows = partial
            assert cap.dragon_board(day, START, END).members is None
        response.tables[1].rows = [{"mxt": "2020-01-02"}]
        with pytest.raises(Rejected):
            cap.dragon_board(day, START, END)
    finally:
        plugin.close()


def test_dragon_board_includes_in_scope_etfs_and_skips_out_of_scope_funds_and_bonds() -> None:
    client = sdk()
    plugin, cap = open_capability(Clock(), client)
    day = START.date() - timedelta(days=1)
    try:
        rows = [
            {"sc": 0, "code": "002685"},
            {"sc": 1, "code": "688066"},
            {"sc": 1, "code": "510300"},
            {"sc": 1, "code": "551000"},
            {"sc": 1, "code": "588000"},
            {"sc": 0, "code": "158000"},
            {"sc": 0, "code": "159915"},
            {"sc": 0, "code": "159915"},
            {"sc": 1, "code": "510301"},
            {"sc": 1, "code": "510302"},
            {"sc": 1, "code": "510304"},
            {"sc": 1, "code": "501000"},
            {"sc": 0, "code": "160119"},
            {"sc": 1, "code": "508000"},
            {"sc": 0, "code": "180101"},
            {"sc": 1, "code": "113060"},
            {"sc": 0, "code": "123001"},
            {"sc": 2, "code": "920001"},
        ]
        response = Row(ok=True, tables=[Row(rows=rows), Row(rows=[{"mxt": day.isoformat()}])])
        client.f10.call.return_value = response
        assert cap.dragon_board(day, START, END).members == {
            Security("SZ", "002685"),
            Security("SH", "688066"),
            Security("SH", "510300"),
            Security("SH", "551000"),
            Security("SH", "588000"),
            Security("SZ", "158000"),
            Security("SZ", "159915"),
        }

        response.tables[0].rows = [{"sc": 1, "code": "510300"}, {"sc": 0, "code": "159915"}]
        assert cap.dragon_board(day, START, END).members == {
            Security("SH", "510300"),
            Security("SZ", "159915"),
        }
    finally:
        plugin.close()


@pytest.mark.parametrize(
    ("sc", "code"),
    [
        (0, "600000"),
        (1, "000001"),
        (0, "510300"),
        (1, "159915"),
        (2, "000001"),
        (2, "510300"),
    ],
)
def test_dragon_board_rejects_market_mismatch_for_in_scope_stock_or_etf(sc: int, code: str) -> None:
    client = sdk()
    plugin, cap = open_capability(Clock(), client)
    day = START.date() - timedelta(days=1)
    try:
        response = Row(
            ok=True,
            tables=[Row(rows=[{"sc": sc, "code": code}]), Row(rows=[{"mxt": day.isoformat()}])],
        )
        client.f10.call.return_value = response
        with pytest.raises(Rejected) as caught:
            cap.dragon_board(day, START, END)
        assert caught.value.problem.code == "read_failed"
    finally:
        plugin.close()


def test_daily_events_exclude_unclosed_dates_and_do_not_certify_absence() -> None:
    client = sdk()
    day = START.date() - timedelta(days=1)
    client.f10.limit_up_down_list.return_value = Row(
        ok=True,
        rows=[
            Row(
                trading_date="11月19日",
                trading_date_value="20261119",
                market="sz",
                code="000001",
                status="limit_up",
                seal_amount=120000,
                broken_count=2,
            )
        ],
    )
    plugin, cap = open_capability(Clock(), client)
    try:
        window = cap.limit_events((day, START.date()), START, END)
        client.f10.limit_up_down_list.assert_called_once_with("20261119", "20261119")
        assert not window.complete_days
        (event,) = window.events
        assert (event.security, event.trading_date, event.seal_amount, event.broken_count) == (STOCK, day, 120000, 2)
    finally:
        plugin.close()


def _tick(minutes: int, kind: str, lots: int = 83) -> TradeTick:
    return TradeTick(
        0, 0, minutes, "", None, 10.0, 10000, lots, 1, 8 if kind == "auction_snapshot" else 0, "", 0, 0, event_kind=kind
    )


@pytest.mark.parametrize(("session", "minutes", "kind"), [("open", 565, "opening_match"), ("close", 900, "trade")])
def test_final_auction_uses_formal_trade_and_ignores_indicative_snapshots(
    session: AuctionSession, minutes: int, kind: str
) -> None:
    client = sdk()
    at = START.replace(hour=minutes // 60, minute=minutes % 60)
    ticks = (_tick(minutes, "auction_snapshot", 999), _tick(minutes, kind))
    client.trades.today.return_value = TradePage("sz", 0, "000001", 0, 1800, ticks)
    plugin, cap = open_capability(Clock(at), client)
    try:
        result = cap.auction(STOCK, at.date(), session, at + timedelta(seconds=5))
        assert (result.security, result.session, result.price, result.shares) == (STOCK, session, 10, 8300)
        assert result.problem is None and result.stamp.trading_date == at.date() and result.stamp.source_time == at
        client.session.heartbeat.assert_called_once_with()
    finally:
        plugin.close()


def test_opening_auction_reads_past_a_full_page_of_later_trades() -> None:
    client = sdk()
    day = START.date()
    client.trades.today.side_effect = [
        TradePage("sz", 0, "000001", 0, 2, (_tick(571, "trade"), _tick(572, "trade"))),
        TradePage("sz", 0, "000001", 2, 2, (_tick(565, "opening_match"),)),
    ]
    now = START + timedelta(minutes=5)
    plugin, cap = open_capability(Clock(now), client)
    try:
        result = cap.auction(STOCK, day, "open", now + timedelta(minutes=1))
        assert result.price == 10 and result.shares == 8300 and result.problem is None
        client.trades.today.assert_called_with("sz000001", start=2)
    finally:
        plugin.close()


def test_auction_verifies_session_date_refreshes_stale_connection_and_rejects_future_ticks() -> None:
    client = sdk()
    day = START.date()
    at = START.replace(hour=9, minute=25)
    tick = _tick(565, "opening_match", 0)
    plugin, cap = open_capability(Clock(at), client)
    try:
        client.session.heartbeat.return_value = Row(server_date=day - timedelta(days=1))
        client.trades.today.return_value = TradePage("sz", 0, "000001", 0, 1800, (tick,))
        stale_server = cap.auction(STOCK, day, "open", at + timedelta(minutes=1))
        assert stale_server.price is stale_server.shares is None and stale_server.problem is not None
        client.session.heartbeat.assert_called_once_with()

        client.session.heartbeat.reset_mock()
        client.session.heartbeat.return_value = Row(server_date=day)
        refreshed = cap.auction(STOCK, day, "open", at + timedelta(minutes=1))
        assert refreshed.price == 10 and refreshed.shares == 0 and refreshed.problem is None
        client.session.heartbeat.assert_called_once_with()

        client.session.heartbeat.reset_mock()
        client.trades.today.return_value = TradePage("sz", 0, "000001", 0, 1800, (tick, _tick(900, "trade")))
        leftover = cap.auction(STOCK, day, "open", at + timedelta(minutes=1))
        assert leftover.price is leftover.shares is None and leftover.problem is not None
        client.session.heartbeat.assert_not_called()

        client.trades.today.return_value = TradePage("sz", 0, "000001", 0, 1800, (_tick(565, "auction_snapshot"),))
        missing = cap.auction(STOCK, day, "open", at + timedelta(minutes=1))
        assert missing.shares is None and missing.problem is not None

        client.trades.today.return_value = TradePage("sz", 0, "000001", 0, 1800, (_tick(565, "opening_match", -1),))
        invalid = cap.auction(STOCK, day, "open", at + timedelta(minutes=1))
        assert invalid.price == 10 and invalid.shares is None and invalid.problem is not None
    finally:
        plugin.close()


@pytest.mark.parametrize("offset", [0, 1])
def test_auction_and_flow_require_same_day_records(offset: int) -> None:
    client = sdk()
    day = START.date() - timedelta(days=offset)
    client.session.heartbeat.return_value = Row(server_date=day)
    client.quotes.get_snapshots.return_value = [record(open_price=10, open_amount_yuan=83000)]
    client.auctions.series.return_value = Row(
        exchange="sz",
        code="000001",
        trading_date=None,
        points=(
            Row(
                time_seconds=9 * 3600 + 25 * 60,
                price=10.0,
                price_milli=10000,
                matched_volume=83,
                unmatched_signed_raw=0,
            ),
        ),
    )
    client.money_flow.daily.return_value = Row(full_code="sz000001", records=[Row(date=day, main_net=-2400)])
    plugin, cap = open_capability(Clock(), client)
    try:
        quote = cap.quotes((STOCK,), END, fields=("auction_amount", "main_net_inflow"))[STOCK]
        assert isinstance(quote, Quote)
        client.trades.today.assert_not_called()
        assert (quote.auction_amount, quote.main_net_inflow) == ((None, None) if offset else (83000, -2400))
        assert (quote.flow_stamp is None) == bool(offset)
    finally:
        plugin.close()


def test_formula_quote_fields_keep_shares_and_yuan_units() -> None:
    client = sdk()
    client.quotes.get_snapshots.return_value = [
        record(
            last_price=12,
            pre_close_price=10,
            open_price=10,
            high_price=15,
            low_price=9,
            total_hand=2000,
            amount=2400000,
        )
    ]
    plugin, cap = open_capability(Clock(), client)
    try:
        quote = cap.quotes((STOCK,), END, fields=("book", "upper_limit", "lower_limit"))[STOCK]
        assert isinstance(quote, Quote)
        assert (quote.high, quote.low, quote.volume_shares, quote.amount) == (15, 9, 200000, 2400000)
        assert quote.stamp.source == "eltdx"
    finally:
        plugin.close()


@pytest.mark.parametrize("financial", [False, True])
def test_empty_single_security_response_is_scoped_missing_data(financial: bool) -> None:
    client = sdk()
    client.quotes.get_snapshots.return_value = []
    client.quotes.legacy.return_value = [record(trading_status_raw=0)]
    client.corporate.finance_batch.return_value = Row(records=[])
    plugin, cap = open_capability(Clock(), client)
    try:
        if financial:
            entry = cap.facts((STOCK,), END, fields=("name", "ordinary_a_share", "suspended", "circulating_shares"))[
                STOCK
            ]
        else:
            entry = cap.quotes((STOCK,), END, fields=("book", "upper_limit", "lower_limit"))[STOCK]
        assert isinstance(entry, Problem) and (entry.code, entry.subject) == ("missing_input", STOCK)
    finally:
        plugin.close()


@pytest.mark.parametrize("value", [None, 0])
def test_missing_or_zero_low_price_is_missing(value: float | None) -> None:
    client = sdk()
    client.quotes.get_snapshots.return_value = [
        record(last_price=12, pre_close_price=10, open_price=10, low_price=value)
    ]
    plugin, cap = open_capability(Clock(), client)
    try:
        quote = cap.quotes((STOCK,), END, fields=("book", "upper_limit", "lower_limit"))[STOCK]
        assert isinstance(quote, Quote) and quote.low is None
    finally:
        plugin.close()


def test_financial_facts_are_opt_in_and_not_zero_filled() -> None:
    client = sdk()
    client.quotes.legacy.return_value = [record(trading_status_raw=0)]
    client.corporate.finance_batch.return_value = Row(records=[record(circulating_shares=120000, total_shares=200000)])
    clock = Clock()
    plugin, cap = open_capability(clock, client)
    try:
        plain_facts = cap.facts((STOCK,), END, fields=("name", "ordinary_a_share", "st", "suspended"))[STOCK]
        assert isinstance(plain_facts, SecurityFacts) and plain_facts.circulating_shares is None
        client.corporate.finance_batch.assert_not_called()
        first = cap.facts(
            (STOCK,),
            END,
            fields=("name", "ordinary_a_share", "st", "suspended", "circulating_shares", "total_shares"),
        )[STOCK]
        assert isinstance(first, SecurityFacts)
        assert (first.circulating_shares, first.total_shares) == (120000, 200000)
        assert first.finance_stamp is not None and first.finance_stamp != first.stamp
        client.corporate.finance_batch.assert_called_once_with(["sz000001"], on_missing="skip")
        client.corporate.finance_batch.return_value = Row(records=[record(circulating_shares=0, total_shares=0)])
        missing = cap.facts(
            (STOCK,),
            END,
            fields=("name", "ordinary_a_share", "st", "suspended", "circulating_shares", "total_shares"),
        )[STOCK]
        assert isinstance(missing, SecurityFacts)
        assert missing.circulating_shares is missing.total_shares is None
    finally:
        plugin.close()


def test_batch_facts_preserve_listing_date_and_evidence() -> None:
    client = sdk()
    listed = date(1991, 4, 3)
    client.corporate.finance_batch.return_value = Row(
        records=[record(ipo_date=listed, circulating_shares=120000, total_shares=200000)]
    )
    plugin, cap = open_capability(Clock(), client)
    try:
        entry = cap.facts((STOCK,), END, fields=("listing_date",))[STOCK]
        assert not isinstance(entry, Problem)
        assert entry.listing_date == listed
        assert entry.finance_stamp is not None and entry.finance_stamp.trading_date == START.date()
    finally:
        plugin.close()


def test_financial_response_identity_and_failures_are_checked() -> None:
    client = sdk()
    client.quotes.legacy.return_value = [record(trading_status_raw=0)]
    client.corporate.finance_batch.side_effect = OSError("credential-private")
    plugin, cap = open_capability(Clock(), client)
    try:
        with pytest.raises(Rejected) as caught:
            cap.facts((STOCK,), END, fields=("circulating_shares", "total_shares"))
        assert caught.value.problem.code == "read_failed"
        assert "credential-private" not in caught.value.problem.message

        client.corporate.finance_batch.side_effect = None
        client.corporate.finance_batch.return_value = Row(records=[Row(code="600000", exchange="sh", market_id=1)])
        mismatched = cap.facts((STOCK,), END, fields=("circulating_shares", "total_shares"))[STOCK]
        assert isinstance(mismatched, Problem) and mismatched.code == "missing_input"
    finally:
        plugin.close()


def test_depth_rejects_fractional_shares_without_truncation() -> None:
    client = sdk()
    depth = record(buy_levels=[Row(price=10, volume=0.015)], sell_levels=[])
    client.quotes.get_depth.return_value = Row(records=[depth])
    plugin, cap = open_capability(Clock(), client)
    try:
        quote = cap.quotes((STOCK,), END, fields=("book", "upper_limit", "lower_limit"))[STOCK]
        assert isinstance(quote, Quote)
        assert quote.book_stamp is None and not quote.bids
        assert any(problem.field == "bids" for problem in quote.problems)
    finally:
        plugin.close()


def test_five_levels_keep_rank_zero_shares_and_unverified_market_time() -> None:
    client = sdk()
    depth = record(
        buy_levels=[QuoteLevel(10 - rank / 100, rank, 0) for rank in range(1, 6)],
        sell_levels=[QuoteLevel(10 + rank / 100, lots, 0) for rank, lots in enumerate([10, 15, 0, 8, 20])],
        update_time_raw=9300000,
    )
    client.quotes.get_depth.return_value = Row(records=[depth])
    plugin, cap = open_capability(Clock(), client)
    try:
        quote = cap.quotes((STOCK,), END, fields=("book", "upper_limit", "lower_limit"))[STOCK]
        assert isinstance(quote, Quote)
        assert [row.shares for row in quote.bids] == [100, 200, 300, 400, 500]
        assert [row.shares for row in quote.asks] == [1000, 1500, 0, 800, 2000]
        assert quote.asks[3].rank == 4 and quote.asks[3].price == Decimal("10.03")
        assert quote.book_stamp and quote.book_stamp.source_time is None and quote.book_stamp.sequence is None
        assert quote.book_stamp.identity_problem
    finally:
        plugin.close()


def test_quote_native_responses_units_separate_stamps_and_single_retry() -> None:
    client = sdk()
    clock = Clock()
    plugin, cap = open_capability(clock, client)
    try:
        first = cap.quotes((STOCK,), END, fields=("book",))[STOCK]
        assert isinstance(first, Quote)
        assert (first.last, first.open, first.previous_close, first.change_rate) == (
            Decimal("8.4"),
            Decimal("8.08"),
            8,
            Decimal("0.05"),
        )
        assert [(b.rank, b.shares) for b in first.bids] == [(1, 112), (3, 100)]
        assert first.asks == () and first.book_stamp and first.stamp != first.book_stamp
        assert first.stamp.source_time is None and first.stamp.trading_date == START.date()

        client.quotes.get_snapshots.side_effect = OSError("private")
        with pytest.raises(Rejected) as exc:
            cap.quotes((STOCK,), END, fields=("book",))
        assert exc.value.problem.code == "read_failed" and "private" not in str(exc.value)
        assert client.quotes.get_snapshots.call_count == 3
    finally:
        plugin.close()


def test_auxiliary_facts_st_flag_and_legacy_suspension_bit() -> None:
    client = sdk()
    clock = Clock()
    client.codes.list.return_value = [record(name=" *ST样本", category="a_share")]
    client.quotes.legacy.return_value = [record(trading_status_raw=0x20)]
    plugin, cap = open_capability(clock, client)
    try:
        result = cap.facts(
            (Security("SZ", "000001", name="旧名称"),),
            END,
            fields=("name", "ordinary_a_share", "st", "suspended"),
        )[STOCK]
        assert isinstance(result, SecurityFacts)
        assert result.security.name == "*ST样本"
        assert (result.ordinary_a_share, result.st, result.suspended) == (True, True, True)

        for status_raw, expected in (
            (0x8020, True),
            (0xC020, True),
            (0x0E74, False),  # 深市非连续竞价间歇期低六位 0x34（虽含 0x20 位但不停牌）
            (0x13B4, False),  # 深市非连续竞价间歇期低六位 0x34
            (0x01F5, False),  # 深市非连续竞价间歇期低六位 0x35
            (0x0036, False),  # 深市非连续竞价间歇期低六位 0x36
            (0x0E4C, False),  # 连续竞价正常交易低六位 0x0c
            (0x164D, False),  # 连续竞价正常交易低六位 0x0d
            (0x8000, False),  # 非停牌位 0x00
        ):
            client.quotes.legacy.return_value = [record(trading_status_raw=status_raw)]
            entry = cap.facts((STOCK,), END, fields=("name", "ordinary_a_share", "st", "suspended"))[STOCK]
            assert isinstance(entry, SecurityFacts) and entry.suspended is expected

        client.quotes.legacy.return_value = []
        missing_legacy = cap.facts((STOCK,), END, fields=("name", "ordinary_a_share", "st", "suspended"))[STOCK]
        assert isinstance(missing_legacy, SecurityFacts) and missing_legacy.suspended is None
        assert client.codes.list.call_count == 2 and client.quotes.legacy.call_count == 11

        clock.at += timedelta(days=3)
        client.codes.list.return_value = []
        client.quotes.legacy.return_value = [record(trading_status_raw=0)]
        unknown = cap.facts(
            (result.security,),
            clock.at + timedelta(minutes=1),
            fields=("name", "ordinary_a_share", "st", "suspended"),
        )[STOCK]
        assert isinstance(unknown, SecurityFacts)
        assert unknown.security.name is None
        assert (unknown.ordinary_a_share, unknown.st, unknown.suspended) == (None, None, False)
    finally:
        plugin.close()


def test_depth_and_limit_outages_do_not_invent_levels_or_block_last_price() -> None:
    client = sdk()
    client.quotes.get_depth.side_effect = OSError("private")
    plugin, cap = open_capability(Clock(), client, mac_reader=Mock(side_effect=ConnectionError("private")))
    try:
        value = cap.quotes((STOCK,), END, fields=("book",))[STOCK]
        assert isinstance(value, Quote)
        assert value.last == Decimal("8.4")
        assert value.book_stamp is None and value.bids == value.asks == ()
        assert {p.field for p in value.problems} == {"bids", "asks"}

        facts = cap.facts((STOCK,), END, fields=("name", "upper_limit", "lower_limit"))[STOCK]
        assert isinstance(facts, SecurityFacts)
        assert facts.security.name == "普通股" and facts.upper_limit is facts.lower_limit is None
        assert {p.field for p in facts.problems} == {"upper_limit", "lower_limit"}
    finally:
        plugin.close()


def test_cold_etf_directory_read_does_not_expire_first_quote() -> None:
    client = sdk()
    clock = Clock()
    etf = Security("SH", "510300")

    def directory(market: str, start: int = 0, limit: int = 1600) -> list[Row]:
        clock.at += timedelta(seconds=3)
        return (
            []
            if start
            else [
                Row(
                    exchange="sh",
                    code="510300",
                    market_id=1,
                    name="沪深300ETF",
                    category="etf",
                    multiple=100,
                    decimal=3,
                )
            ]
        )

    client.codes.list.side_effect = directory
    client.quotes.get_snapshots.return_value = [
        Row(exchange="sh", code="510300", market_id=1, last_price=3.8, pre_close_price=3.7, open_price=3.75)
    ]
    client.quotes.get_depth.return_value = Row(
        records=[Row(exchange="sh", code="510300", market_id=1, buy_levels=[Row(price=3.8, volume=1)], sell_levels=[])]
    )
    plugin, cap = open_capability(clock, client)
    try:
        quote = cap.quotes((etf,), END, fields=("book",))[etf]
        assert isinstance(quote, Quote)
        assert quote.last == Decimal("3.8") and quote.bids
        assert quote.stamp.received_at == clock.now() == START + timedelta(seconds=6)
        assert quote.problems == ()
        assert client.codes.list.call_count == 2
        client.quotes.get_snapshots.assert_called_once()
    finally:
        plugin.close()


def test_directory_read_consumes_original_quote_deadline() -> None:
    client = sdk()
    clock = Clock()
    etf = Security("SH", "510300")

    def directory(market: str, start: int = 0, limit: int = 1600) -> list[Row]:
        clock.at += timedelta(seconds=3)
        return (
            []
            if start
            else [
                Row(
                    exchange="sh",
                    code="510300",
                    market_id=1,
                    name="沪深300ETF",
                    category="etf",
                    multiple=100,
                    decimal=3,
                )
            ]
        )

    client.codes.list.side_effect = directory
    plugin, cap = open_capability(clock, client)
    try:
        with pytest.raises(Rejected) as exc:
            cap.quotes((etf,), START + timedelta(seconds=5), fields=("book",))
        assert exc.value.problem.code == "timeout"
        client.quotes.get_snapshots.assert_not_called()
        client.quotes.get_depth.assert_not_called()
    finally:
        plugin.close()


def test_security_directory_is_read_once_per_market_and_day_and_partial_reads_are_not_kept() -> None:
    client = sdk()
    clock = Clock()
    other = Security("SZ", "000002")
    client.codes.list.return_value = [
        record(name="普通股", category="a_share"),
        Row(exchange="sz", code="000002", market_id=0, name="另一股", category="a_share"),
    ]
    plugin, cap = open_capability(clock, client)
    try:
        client.codes.list.side_effect = [DEFAULT, OSError("private"), OSError("private")]
        with pytest.raises(Rejected) as exc:
            cap.facts((STOCK,), END, fields=("name",))
        assert exc.value.problem.code == "read_failed"

        client.codes.list.side_effect = lambda market, start=0, limit=1600: [] if start else DEFAULT
        f_ok = cap.facts((STOCK,), END, fields=("name",))[STOCK]
        assert isinstance(f_ok, SecurityFacts) and f_ok.security.name == "普通股"
        calls = client.codes.list.call_count

        f_other = cap.facts((other,), END, fields=("name",))[other]
        assert isinstance(f_other, SecurityFacts) and f_other.security.name == "另一股"
        assert client.codes.list.call_count == calls
    finally:
        plugin.close()


@pytest.mark.parametrize(
    ("code", "raw_limits", "expected"),
    [
        ("300001", (9.6, 6.4), (Decimal("9.60"), Decimal("6.40"))),
        ("688001", (9.6, 6.4), (Decimal("9.60"), Decimal("6.40"))),
        ("000001", (8.8, 7.2), (Decimal("8.80"), Decimal("7.20"))),
        ("600182", (10.48, 9.48), (Decimal("10.48"), Decimal("9.48"))),
        ("301698", (0.0, 0.0), (None, None)),
        ("688815", (0.0, 0.0), (None, None)),
    ],
)
def test_ordinary_stock_facts_reads_mac_price_limits_with_cent_precision(
    code: str,
    raw_limits: tuple[float, float],
    expected: tuple[Decimal | None, Decimal | None],
) -> None:
    client = sdk()
    security = Security("SH" if code.startswith("6") else "SZ", code)
    mac_reader = Mock(return_value={security: {"buy_price_limit": raw_limits[0], "sell_price_limit": raw_limits[1]}})
    plugin, cap = open_capability(Clock(), client, mac_reader=mac_reader)
    try:
        facts = cap.facts((security,), END, fields=("upper_limit", "lower_limit"))[security]
        assert isinstance(facts, SecurityFacts)
        assert (facts.upper_limit, facts.lower_limit) == expected
        assert facts.problems == ()
        client.codes.list.assert_not_called()
    finally:
        plugin.close()


def test_pending_native_call_keeps_slot_across_endpoint_types_and_reuses_worker() -> None:
    client = sdk()
    clock = Clock()
    plugin, cap = open_capability(clock, client)
    release = Event()
    entered = Event()
    seen_threads: list[int] = []

    def delayed(_codes: list[str], **_kwargs: object) -> list[Row]:
        seen_threads.append(get_ident())
        entered.set()
        release.wait(2)
        clock.at += timedelta(seconds=1)
        return [record(last_price=88, pre_close_price=8, open_price=8)]

    client.quotes.get_snapshots.side_effect = delayed
    cutoff = START + timedelta(milliseconds=120)
    try:
        for call in (
            lambda sec, dl: cap.quotes((sec,), dl, fields=("book",)),
            lambda sec, dl: cap.facts((sec,), dl, fields=("name", "ordinary_a_share", "st", "suspended")),
        ):
            with pytest.raises(Rejected) as exc:
                call(STOCK, cutoff)
            assert exc.value.problem.code == "timeout"
        assert entered.is_set() and client.codes.list.call_count == 0
        assert not client.quotes.legacy.called and not client.quotes.get_depth.called
    finally:
        release.set()

    def quick(_codes: list[str], **_kwargs: object) -> list[Row]:
        seen_threads.append(get_ident())
        return [record(last_price=8.4, pre_close_price=8, open_price=8.08)]

    client.quotes.get_snapshots.side_effect = quick
    try:
        got = cap.quotes((STOCK,), END, fields=("book", "upper_limit", "lower_limit"))[STOCK]
        assert isinstance(got, Quote) and got.last == Decimal("8.4")
        assert len(seen_threads) == 2 and seen_threads[0] == seen_threads[1]
    finally:
        plugin.close()


def test_stop_signal_batch_vs_common_failure_and_no_calendar_methods() -> None:
    clock = Clock()
    client = sdk()
    client.quotes.legacy.return_value = [record(trading_status_raw=0)]
    client.corporate.finance_batch.return_value = Row(records=[record(circulating_shares=0, total_shares=200000)])
    plugin, cap = open_capability(clock, client)
    try:
        assert not hasattr(cap, "trading_day") and not hasattr(cap, "held_days")
        other = Security("SZ", "000002")
        batch = cap.quotes((STOCK, other), END, fields=("last",))
        assert isinstance(batch[STOCK], Quote)
        missing = batch[other]
        assert isinstance(missing, Problem) and (missing.code, missing.subject) == ("missing_input", other)

        client.quotes.get_snapshots.side_effect = OSError("private")
        with pytest.raises(Rejected) as failed:
            cap.quotes((STOCK, other), END, fields=("last",))
        assert failed.value.problem.code == "read_failed"

        client.quotes.get_snapshots.side_effect = None
        stop = Event()
        stop.set()
        with pytest.raises(Rejected) as stopped:
            cap.quotes((STOCK,), END, fields=("book", "upper_limit", "lower_limit"), stop=stop)
        assert stopped.value.problem.code == "timeout"
    finally:
        plugin.close()


def test_native_client_uses_upstream_native_transport_with_configured_hosts() -> None:
    transport = load_transport_module()
    eltdx_transport = importlib.import_module("eltdx.transport")

    for server, expected_hosts, expected_servers, expected_pool in (
        ("127.0.0.1:7709", ("127.0.0.1:7709",), 1, 2),
        ("", None, 2, 4),
    ):
        client = transport.native_client(server)
        try:
            assert type(client.transport) is eltdx_transport.PooledSocketTransport
            assert client.quotes._native_services is True
            assert client.transport.server_count == expected_servers
            assert client.transport.connections_per_server == 2
            assert client.transport.pool_size == expected_pool
            assert client.transport.diagnostics.max_connections_per_host == 2
            assert client.transport.heartbeat_interval == 30.0
            assert client.timeout == 8.0
            assert client.probe_hosts is False
            if expected_hosts is not None:
                assert client.transport.hosts == expected_hosts
        finally:
            client.close()


def test_budget_without_seconds_follows_caller_deadline_without_default_cap() -> None:
    transport = load_transport_module()
    clock = Clock()
    budget = transport.Budget(clock, clock.now() + timedelta(seconds=120))
    assert budget.remaining() == pytest.approx(120.0)
    clock.at += timedelta(seconds=119)
    assert budget.remaining() == pytest.approx(1.0)
    clock.at += timedelta(seconds=2)
    with pytest.raises(Rejected) as caught:
        budget.remaining()
    assert caught.value.problem.code == "timeout"


def test_request_slot_aborts_next_operation_once_budget_is_exhausted() -> None:
    transport = load_transport_module()
    clock = Clock()

    def slow_step() -> str:
        clock.at += timedelta(seconds=2)
        return "done"

    calls: list[int] = []

    def next_step() -> str:
        calls.append(1)
        return "next"

    slot = transport.RequestSlot(clock)
    try:
        with pytest.raises(Rejected) as caught:
            slot.run(
                START + timedelta(seconds=1),
                lambda budget: (slow_step(), budget.read(next_step)),
            )
        assert caught.value.problem.code == "timeout"
        assert calls == []
    finally:
        slot.drain()


def test_worker_thread_shuts_down_on_plugin_close() -> None:
    client = sdk()
    client.bars.get.return_value = Row(exchange="sz", code="000001", bars=[bar(START - timedelta(days=1))])
    plugin, cap = open_capability(Clock(), client)
    entered, release = Event(), Event()
    other = Security("SZ", "000002")

    def slow_snapshots(codes: list[str], **_kwargs: object) -> list[Row]:
        entered.set()
        assert release.wait(2)
        return [Row(exchange="sz", code=codes[0][2:], market_id=0, last_price=9, pre_close_price=8, open_price=8)]

    client.quotes.get_snapshots.side_effect = slow_snapshots
    holder = Thread(target=lambda: cap.quotes((other,), END, fields=("last",)))
    holder.start()
    try:
        assert entered.wait(2)
    finally:
        release.set()
        holder.join(timeout=2)
    plugin.close()
    client.close.assert_called_once_with()


def test_eltdx_sdk_exceptions_map_to_timeout_read_failed_and_field_problems(caplog: pytest.LogCaptureFixture) -> None:
    from eltdx.exceptions import EltdxError, ResponseTimeoutError, TransportError

    client = sdk()
    plugin, cap = open_capability(Clock(), client)
    try:
        client.quotes.get_snapshots.side_effect = ResponseTimeoutError("timed out")
        with logger.bind(run_id="first-run"), pytest.raises(Rejected) as timed_out:
            cap.quotes((STOCK,), END, fields=("book", "upper_limit", "lower_limit"))
        assert timed_out.value.problem.code == "timeout"
        assert client.quotes.get_snapshots.call_count == 2
        assert "eltdx.transport_failed" in caplog.text and "first-run" in caplog.text
        assert "timed out" not in caplog.text
        caplog.clear()

        client.quotes.get_snapshots.reset_mock()
        client.quotes.get_snapshots.side_effect = TransportError("socket closed")
        with pytest.raises(Rejected) as failed:
            cap.quotes((STOCK,), END, fields=("book", "upper_limit", "lower_limit"))
        assert failed.value.problem.code == "read_failed"
        assert client.quotes.get_snapshots.call_count == 2
        assert "TransportError" in caplog.text and "first-run" not in caplog.text
        assert "socket closed" not in caplog.text

        client.quotes.get_snapshots.side_effect = None
        client.quotes.get_depth.side_effect = EltdxError("depth failed")
        quote = cap.quotes((STOCK,), END, fields=("book", "upper_limit", "lower_limit"))[STOCK]
        assert isinstance(quote, Quote)
        assert quote.last == Decimal("8.4")
        assert {p.field for p in quote.problems} == {"bids", "asks"}
    finally:
        plugin.close()


def test_quotes_batches_money_flow_daily_for_multiple_securities() -> None:
    other = Security("SH", "600000")
    stale = Security("SZ", "000002")
    missing = Security("SZ", "000003")
    index = Security("SH", "000300")
    day = START.date()
    client = sdk()
    client.quotes.get_snapshots.return_value = [
        record(last_price=8.4, pre_close_price=8.0, open_price=8.1),
        Row(exchange="sh", code="600000", market_id=1, last_price=10.2, pre_close_price=10.0, open_price=10.0),
        Row(exchange="sz", code="000002", market_id=0, last_price=7.5, pre_close_price=7.4, open_price=7.4),
        Row(exchange="sh", code="000300", market_id=1, last_price=3900.0, pre_close_price=3880.0, open_price=3890.0),
    ]
    client.money_flow.daily.return_value = Row(
        blocks=(
            Row(full_code="sz000001", records=(Row(date=day, main_net=125000.5, source_time=START),)),
            Row(exchange="sh", code="600000", records=(Row(date=day, main_net=-45000.0, source_time=None),)),
            Row(full_code="sz000002", records=(Row(date=day - timedelta(days=1), main_net=9999.0),)),
        )
    )
    plugin, cap = open_capability(Clock(), client)
    try:
        out = cap.quotes((STOCK, other, stale, missing, index), END, fields=("last", "main_net_inflow"))
        client.money_flow.daily.assert_called_once_with(["sz000001", "sh600000", "sz000002"])
        q_stock = out[STOCK]
        q_other = out[other]
        q_stale = out[stale]
        q_missing = out[missing]
        q_index = out[index]
        assert isinstance(q_stock, Quote)
        assert q_stock.main_net_inflow == Decimal("125000.5")
        assert q_stock.flow_stamp is not None and q_stock.flow_stamp.source_time == START
        assert isinstance(q_other, Quote)
        assert q_other.main_net_inflow == Decimal("-45000.0")
        assert q_other.flow_stamp is not None
        assert isinstance(q_stale, Quote)
        assert q_stale.main_net_inflow is None and q_stale.flow_stamp is None
        assert isinstance(q_missing, Problem) and q_missing.code == "missing_input"
        assert isinstance(q_index, Quote)
        assert q_index.main_net_inflow is None and q_index.flow_stamp is None
    finally:
        plugin.close()


def test_quotes_batches_book_depth_skips_indices_and_isolates_invalid_levels() -> None:
    other = Security("SH", "600000")
    index = Security("SH", "000300")
    client = sdk()
    client.quotes.get_snapshots.return_value = [
        record(last_price=8.4, pre_close_price=8.0, open_price=8.1),
        Row(exchange="sh", code="600000", market_id=1, last_price=10.2, pre_close_price=10.0, open_price=10.0),
        Row(exchange="sh", code="000300", market_id=1, last_price=3900.0, pre_close_price=3880.0, open_price=3890.0),
    ]
    client.quotes.get_depth.return_value = Row(
        records=[
            record(buy_levels=[Row(price=8.39, volume=10)], sell_levels=[]),
            Row(
                exchange="sh",
                code="600000",
                market_id=1,
                buy_levels=[Row(price=10.19, volume=0.015)],
                sell_levels=[],
            ),
        ]
    )
    plugin, cap = open_capability(Clock(), client)
    try:
        out = cap.quotes((STOCK, other, index), END, fields=("last", "book"))
        client.quotes.get_depth.assert_called_once_with(["sz000001", "sh600000"])
        q_stock = out[STOCK]
        q_other = out[other]
        q_index = out[index]
        assert isinstance(q_stock, Quote)
        assert len(q_stock.bids) == 1 and q_stock.bids[0].shares == Decimal(1000)
        assert q_stock.book_stamp is not None and q_stock.book_stamp.identity_problem
        assert isinstance(q_other, Quote)
        assert q_other.last == Decimal("10.2") and q_other.book_stamp is None
        assert {p.field for p in q_other.problems if p.code == "read_failed"} == {"bids", "asks"}
        assert isinstance(q_index, Quote) and q_index.bids == () and q_index.book_stamp is None
    finally:
        plugin.close()


def test_facts_batches_st_and_suspended_only_when_requested() -> None:
    st_stock = Security("SZ", "000002")
    index = Security("SH", "000300")
    client = sdk()
    client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        []
        if start
        else [Row(exchange="sh", code="000300", name="沪深300", category="index")]
        if market == "sh"
        else [
            record(name="平安银行", category="a_share", multiple=100, decimal=2),
            Row(exchange="sz", code="000002", name="*ST万科", category="a_share", multiple=100, decimal=2),
        ]
    )
    client.quotes.legacy.return_value = [
        record(trading_status_raw=0x0E4C, source_time=START),
        Row(exchange="sz", code="000002", market_id=0, trading_status_raw=0x8020, source_time=None),
    ]
    plugin, cap = open_capability(Clock(), client)
    try:
        without_suspended = cap.facts((STOCK, st_stock, index), END, fields=("name", "st"))
        client.quotes.legacy.assert_not_called()
        w_stock = without_suspended[STOCK]
        w_st = without_suspended[st_stock]
        w_index = without_suspended[index]
        assert isinstance(w_stock, SecurityFacts) and w_stock.st is False
        assert isinstance(w_st, SecurityFacts) and w_st.st is True
        assert isinstance(w_index, SecurityFacts) and w_index.st is False

        with_both = cap.facts((STOCK, st_stock, index), END, fields=("st", "suspended"))
        client.quotes.legacy.assert_called_once_with(["sz000001", "sz000002"])
        f_stock = with_both[STOCK]
        f_st = with_both[st_stock]
        f_index = with_both[index]
        assert isinstance(f_stock, SecurityFacts)
        assert (f_stock.st, f_stock.suspended) == (False, False)
        assert f_stock.stamp.source_time == START
        assert isinstance(f_st, SecurityFacts)
        assert (f_st.st, f_st.suspended) == (True, True)
        assert isinstance(f_index, SecurityFacts)
        assert (f_index.st, f_index.suspended) == (False, None)
    finally:
        plugin.close()


def test_failed_main_pool_recycles_client_and_retries_successfully(caplog: pytest.LogCaptureFixture) -> None:
    from eltdx.exceptions import ConnectionClosedError, ResponseTimeoutError

    first = sdk()
    second = sdk()
    first.transport = Row(diagnostics=Row(state=Row(name="RUNNING")))
    second.transport = Row(diagnostics=Row(state=Row(name="RUNNING")))
    first.close.side_effect = ResponseTimeoutError("fatal timeout detail")

    def fail_and_poison(_codes: list[str], **_kwargs: object) -> object:
        first.transport.diagnostics.state = Row(name="FAILED")
        raise ConnectionClosedError("7709 Engine close has linearized")

    first.quotes.get_snapshots.side_effect = fail_and_poison
    created = iter([first, second])
    plugin, cap = open_capability(Clock(), client_factory=lambda: next(created))
    try:
        quotes = cap.quotes((STOCK,), END, fields=("last",))
        first_quote = quotes[STOCK]
        assert isinstance(first_quote, Quote)
        assert first_quote.last == Decimal("8.4")
        first.close.assert_called_once_with()
        first.money_flow.close.assert_called_once_with()
        first.auctions._close.assert_called_once_with()
        assert second.quotes.get_snapshots.call_count == 1
        assert "eltdx.pool_recycled" in caplog.text
        assert "eltdx.close_failed" in caplog.text
        assert "fatal timeout detail" not in caplog.text
        assert "7709 Engine close has linearized" not in caplog.text

        follow_up = cap.quotes((STOCK,), END, fields=("last",))
        assert isinstance(follow_up[STOCK], Quote)
        assert first.quotes.get_snapshots.call_count == 1
        assert second.quotes.get_snapshots.call_count == 2
    finally:
        plugin.close()
    second.close.assert_called_once_with()


def test_daily_price_limits_swallowing_failed_pool_recycles_and_retries() -> None:
    trading_day = date(2026, 11, 19)
    first = sdk()
    second = sdk()
    third = sdk()
    for client in (first, second, third):
        client.transport = Row(diagnostics=Row(state=Row(name="RUNNING")))
        client.trades.opening_match_history.return_value = None
        client.auctions.series.return_value = None
        client.money_flow.daily.return_value = None
        client.money_flow.history.return_value = None

    def poison_silently(_codes: list[str], *, trade_date: date) -> Row:
        first.transport.diagnostics.state = Row(name="FAILED")
        return Row(
            rows=(
                Row(
                    full_code="sz000001",
                    trade_date=trade_date,
                    name="平安银行",
                    limit_status="missing_pre_close",
                    limit_up_price=None,
                    limit_down_price=None,
                ),
            )
        )

    first.helpers.daily_price_limits.side_effect = poison_silently
    second.helpers.daily_price_limits.return_value = Row(
        rows=(
            Row(
                full_code="sz000001",
                trade_date=trading_day,
                name="平安银行",
                limit_status="normal",
                limit_up_price=11.0,
                limit_down_price=9.0,
            ),
        )
    )
    created = iter([first, second, third])
    plugin, cap = open_capability(Clock(), client_factory=lambda: next(created))
    try:
        facts = cap.historical_day_facts((STOCK,), trading_day, END)
        entry = facts[STOCK]
        assert not isinstance(entry, Problem)
        assert entry.upper_limit == Decimal("11.00")
        assert entry.lower_limit == Decimal("9.00")
        assert first.helpers.daily_price_limits.call_count == 1
        assert second.helpers.daily_price_limits.call_count == 1
        first.close.assert_called_once_with()

        def poison_twice(_codes: list[str], *, trade_date: date) -> Row:
            second.transport.diagnostics.state = Row(name="FAILED_CLOSED")
            return Row(rows=())

        def poison_third(_codes: list[str], *, trade_date: date) -> Row:
            third.transport.diagnostics.state = Row(name="FAILED_CLOSED")
            return Row(rows=())

        second.helpers.daily_price_limits.side_effect = poison_twice
        third.helpers.daily_price_limits.side_effect = poison_third
        with pytest.raises(Rejected) as rejected:
            cap.historical_day_facts((STOCK,), trading_day, END)
        assert rejected.value.problem.code == "read_failed"
    finally:
        plugin.close()


def test_failed_dedicated_subpool_resets_without_rebuilding_main_client() -> None:
    from eltdx.exceptions import ConnectionClosedError

    client = sdk()
    client.transport = Row(diagnostics=Row(state=Row(name="RUNNING")))
    client.auctions._dedicated_transport = Row(diagnostics=Row(state=Row(name="RUNNING")))
    client.money_flow._dedicated_transport = Row(diagnostics=Row(state=Row(name="RUNNING")))
    client.money_flow._preferred_transport = None
    factory_calls = 0

    def factory() -> object:
        nonlocal factory_calls
        factory_calls += 1
        return client

    attempts = 0

    def auction_side_effect(_code: str) -> Row:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            client.auctions._dedicated_transport.diagnostics.state = Row(name="FAILED")
            raise ConnectionClosedError("auction pool dead")
        return Row(
            exchange="sz",
            code="000001",
            trading_date=START.date(),
            points=(
                Row(
                    time_seconds=9 * 3600 + 25 * 60,
                    price=10.0,
                    price_milli=10000,
                    unmatched_signed_raw=10,
                    matched_volume=100,
                ),
            ),
        )

    def reset_auction() -> None:
        client.auctions._dedicated_transport = None

    def reset_money_flow() -> None:
        client.money_flow._dedicated_transport = None
        client.money_flow._preferred_transport = None

    client.auctions.series.side_effect = auction_side_effect
    client.auctions._close.side_effect = reset_auction
    client.money_flow.close.side_effect = reset_money_flow
    client.money_flow.daily.side_effect = lambda _code: (
        setattr(client.money_flow._dedicated_transport.diagnostics, "state", Row(name="FAILED_CLOSED")),
        Row(full_code="sz000001", records=(Row(date=START.date(), main_net=100.0, source_time=START),)),
    )[1]

    plugin, cap = open_capability(Clock(), client_factory=factory)
    try:
        quote = cap.quotes((STOCK,), END, fields=("last", "auction_unmatched_amount"))[STOCK]
        assert isinstance(quote, Quote)
        assert quote.auction_unmatched_amount == Decimal(10000)
        client.auctions._close.assert_called_once_with()
        assert factory_calls == 1

        client.money_flow._dedicated_transport = Row(diagnostics=Row(state=Row(name="RUNNING")))
        client.money_flow.daily.side_effect = None
        client.money_flow.daily.return_value = Row(
            full_code="sz000001",
            records=(Row(date=START.date(), main_net=200.0, source_time=START),),
        )
        client.money_flow._dedicated_transport.diagnostics.state = Row(name="FAILED_CLOSED")
        quote2 = cap.quotes((STOCK,), END, fields=("last", "main_net_inflow"))[STOCK]
        assert isinstance(quote2, Quote)
        assert quote2.main_net_inflow == Decimal("200.0")
        client.money_flow.close.assert_called_once_with()
        assert factory_calls == 1
    finally:
        plugin.close()


def test_plugin_close_tolerates_failed_pool_error_and_closes_subpools(caplog: pytest.LogCaptureFixture) -> None:
    from eltdx.exceptions import ResponseTimeoutError

    client = sdk()
    client.close.side_effect = ResponseTimeoutError("stored fatal timeout")
    plugin, _cap = open_capability(Clock(), client)
    plugin.close()
    client.close.assert_called_once_with()
    client.money_flow.close.assert_called_once_with()
    client.auctions._close.assert_called_once_with()
    assert "eltdx.close_failed" in caplog.text
    assert "stored fatal timeout" not in caplog.text


def test_request_slot_wakes_promptly_when_stop_signal_is_set() -> None:
    transport = load_transport_module()
    clock = Clock()
    slot = transport.RequestSlot(clock)
    entered, release, stop = Event(), Event(), Event()

    def slow_work(_budget: object) -> str:
        entered.set()
        release.wait(2)
        return "late"

    def trigger_stop() -> None:
        assert entered.wait(2)
        stop.set()

    stopper = Thread(target=trigger_stop)
    stopper.start()
    started = pytime.monotonic()
    try:
        with pytest.raises(Rejected) as caught:
            slot.run(START + timedelta(seconds=30), slow_work, stop=stop)
        elapsed = pytime.monotonic() - started
        assert caught.value.problem.code == "timeout"
        assert elapsed < 1.0
    finally:
        release.set()
        stopper.join(timeout=2)
        slot.drain()
