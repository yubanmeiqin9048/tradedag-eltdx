from datetime import date, datetime, timedelta
from decimal import Decimal
from struct import pack, unpack_from
from types import SimpleNamespace as Row
from typing import Any, Self
from unittest.mock import DEFAULT, MagicMock, Mock

import pytest
from eltdx.models import TradePage, TradeTick
from helpers import BEIJING, END, START, STOCK, Clock, open_capability, record, sdk
from tradedag_sdk import History, InputSpec, Problem, Quote, Rejected, Security, SecurityFacts

SH_ETF = Security("SH", "510300")
SH_551_ETF = Security("SH", "551000")
SH_STAR_588_ETF = Security("SH", "588000")
SH_STAR_589_ETF = Security("SH", "589000")
SZ_158_ETF = Security("SZ", "158000")
SZ_159_ETF = Security("SZ", "159915")
SH_STOCK = Security("SH", "600000")
HS300 = Security("SH", "000300")


def _etf_dir_row(sec: Security, *, name: str = "场内ETF", multiple: int = 100, decimal: int = 3) -> Row:
    return Row(
        exchange=sec.market.lower(),
        market_id=int(sec.market == "SH"),
        code=sec.code,
        name=name,
        category="etf",
        multiple=multiple,
        decimal=decimal,
    )


def _etf_snapshot(sec: Security, *, last: float = 1.234, prev: float = 1.200, opening: float = 1.210) -> Row:
    return Row(
        exchange=sec.market.lower(),
        market_id=int(sec.market == "SH"),
        code=sec.code,
        last_price=last,
        pre_close_price=prev,
        open_price=opening,
        high_price=1.250,
        low_price=1.195,
        total_hand=200,
        amount=24680.0,
    )


def test_quotes_preloads_directory_before_snapshots_on_cold_start_for_etfs() -> None:
    events: list[str] = []
    client = sdk()

    def codes_list(market: str, start: int = 0, limit: int = 1600) -> list[Row]:
        events.append(f"codes:{market}:{start}")
        if start:
            return []
        if market == "sh":
            return [_etf_dir_row(SH_551_ETF, name="沪551ETF")]
        return [record(name="普通股", category="a_share", multiple=100, decimal=2)]

    def snapshots(codes: list[str], **_kwargs: Any) -> list[Row]:
        events.append(f"snapshots:{','.join(codes)}")
        return [_etf_snapshot(SH_551_ETF, last=1.234, prev=1.200, opening=1.210)]

    client.codes.list.side_effect = codes_list
    client.quotes.get_snapshots.side_effect = snapshots
    plugin, cap = open_capability(Clock(), client)
    try:
        result = cap.quotes((SH_551_ETF,), END, fields=("last",))
        quote = result[SH_551_ETF]
        assert isinstance(quote, Quote)
        assert quote.last == Decimal("1.234")
        assert events[:2] == ["codes:sh:0", "codes:sh:1"]
        assert events[2] == "snapshots:sh551000"
    finally:
        plugin.close()


@pytest.mark.parametrize("etf", [SH_ETF, SH_551_ETF, SZ_158_ETF, SZ_159_ETF])
def test_single_quote_and_history_preserve_three_decimal_etf_prices(etf: Security) -> None:
    client = sdk()
    client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        [] if start else [_etf_dir_row(etf, name="样本ETF")]
    )
    client.quotes.get_snapshots.return_value = [_etf_snapshot(etf, last=1.234, prev=1.200, opening=1.210)]
    client.quotes.get_depth.return_value = Row(
        records=[
            Row(
                exchange=etf.market.lower(),
                code=etf.code,
                buy_levels=[Row(price=1.233, volume=10)],
                sell_levels=[Row(price=1.235, volume=20)],
            )
        ]
    )
    clock = Clock(datetime(2026, 11, 20, 15, 30, tzinfo=BEIJING))
    client.bars.get.return_value = Row(
        exchange=etf.market.lower(),
        code=etf.code,
        bars=[
            Row(
                time=datetime(2026, 11, 19, 9, 30, tzinfo=BEIJING),
                open=1.201,
                high=1.245,
                low=1.198,
                close=1.234,
                volume_lots=15,
                amount=1851.0,
            )
        ],
    )
    mac_reader = Mock(return_value={etf: {"buy_price_limit": 1.32, "sell_price_limit": 1.08}})
    plugin, cap = open_capability(clock, client, mac_reader=mac_reader)
    try:
        quote = cap.quotes((etf,), clock.now() + timedelta(minutes=1), fields=("book", "upper_limit", "lower_limit"))[
            etf
        ]
        assert isinstance(quote, Quote)
        assert quote.security == etf and quote.security.name == "样本ETF"
        assert (quote.last, quote.open, quote.previous_close) == (Decimal("1.234"), Decimal("1.21"), Decimal("1.2"))
        assert (quote.upper_limit, quote.lower_limit) == (Decimal("1.320"), Decimal("1.080"))
        assert quote.volume_shares == Decimal(20000)
        assert quote.bids[0].price == Decimal("1.233") and quote.bids[0].shares == Decimal(1000)
        assert quote.asks[0].price == Decimal("1.235") and quote.asks[0].shares == Decimal(2000)
        assert quote.problems == ()

        history = cap.histories(
            (etf,), InputSpec("day", "none", False, 1), clock.now(), clock.now() + timedelta(minutes=1)
        )[etf]
        assert isinstance(history, History)
        assert history.security == etf and len(history.bars) == 1
        assert (history.bars[0].open, history.bars[0].close, history.bars[0].volume_shares) == (
            Decimal("1.201"),
            Decimal("1.234"),
            Decimal(1500),
        )
    finally:
        plugin.close()


@pytest.mark.parametrize(
    ("multiple", "decimal"),
    [
        (10, 3),
        (100, 2),
    ],
)
def test_invalid_directory_multiple_or_decimal_rejected_for_etf(multiple: int, decimal: int) -> None:
    client = sdk()
    client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        []
        if start
        else (
            [
                _etf_dir_row(SH_551_ETF, multiple=multiple, decimal=decimal),
                _etf_dir_row(SH_ETF, multiple=100, decimal=3),
            ]
            if market == "sh"
            else DEFAULT
        )
    )
    client.quotes.get_snapshots.return_value = [_etf_snapshot(SH_551_ETF), _etf_snapshot(SH_ETF)]
    plugin, cap = open_capability(Clock(), client)
    try:
        single_err = cap.quotes((SH_551_ETF,), END, fields=("book", "upper_limit", "lower_limit"))[SH_551_ETF]
        assert isinstance(single_err, Problem) and single_err.code == "read_failed"
        assert single_err.subject == SH_551_ETF

        batch = cap.quotes((SH_551_ETF, SH_ETF), END, fields=("last",))
        bad_entry = batch[SH_551_ETF]
        assert isinstance(bad_entry, Problem) and bad_entry.code == "read_failed" and bad_entry.subject == SH_551_ETF
        ok_entry = batch[SH_ETF]
        assert isinstance(ok_entry, Quote) and ok_entry.last == Decimal("1.234")
    finally:
        plugin.close()


def test_invalid_directory_decimal_rejected_for_ordinary_stock() -> None:
    client = sdk()
    client.codes.list.return_value = [record(name="普通股", category="a_share", multiple=100, decimal=3)]
    plugin, cap = open_capability(Clock(), client)
    try:
        single_err = cap.quotes((STOCK,), END, fields=("book", "upper_limit", "lower_limit"))[STOCK]
        assert isinstance(single_err, Problem) and single_err.code == "read_failed"
        assert single_err.subject == STOCK
    finally:
        plugin.close()


def _raw_trade_tick(minutes: int, *, price_acc_raw: int, lots: int = 83, kind: str = "opening_match") -> TradeTick:
    return TradeTick(
        0,
        0,
        minutes,
        f"{minutes // 60:02d}:{minutes % 60:02d}",
        None,
        price_acc_raw / 100.0,
        price_acc_raw * 10,
        lots,
        1,
        0,
        "",
        price_acc_raw,
        price_acc_raw,
        event_kind=kind,
    )


@pytest.mark.parametrize(
    ("security", "expected_price"),
    [
        (SH_ETF, Decimal("1.234")),
        (SH_551_ETF, Decimal("1.234")),
        (SZ_159_ETF, Decimal("1.234")),
        (SH_STOCK, Decimal("12.34")),
    ],
)
def test_auction_and_quotes_scale_0fc5_price_acc_raw_by_security_tick(
    security: Security, expected_price: Decimal
) -> None:
    client = sdk()
    day = START.date()
    is_etf = security != SH_STOCK
    dir_row = (
        _etf_dir_row(security, name="样本ETF")
        if is_etf
        else Row(
            exchange="sh", market_id=1, code="600000", name="浦发银行", category="a_share", multiple=100, decimal=2
        )
    )
    client.codes.list.side_effect = lambda market, start=0, limit=1600: [] if start else [dir_row]
    tick = _raw_trade_tick(565, price_acc_raw=1234, lots=83, kind="opening_match")
    client.trades.today.return_value = TradePage(
        security.market.lower(), int(security.market == "SH"), security.code, 0, 1800, (tick,)
    )
    client.quotes.get_snapshots.return_value = [
        Row(
            exchange=security.market.lower(),
            market_id=int(security.market == "SH"),
            code=security.code,
            last_price=float(expected_price),
            pre_close_price=float(expected_price),
            open_price=float(expected_price),
            open_amount_yuan=10242.2,
        )
    ]
    plugin, cap = open_capability(Clock(), client)
    try:
        auction = cap.auction(security, day, "open", END)
        assert auction.problem is None
        assert auction.price == expected_price
        assert auction.shares == 8300

        quote = cap.quotes((security,), END, fields=("auction_price", "auction_amount"))[security]
        assert isinstance(quote, Quote)
        assert quote.open == expected_price
        assert quote.auction_price == expected_price
        assert quote.auction_amount == Decimal("10242.2")
    finally:
        plugin.close()


@pytest.mark.parametrize(
    ("security", "raw_price", "expected"),
    [
        (SH_ETF, 1.234, Decimal("1.234")),
        (SH_ETF, 1.2345, None),
        (SH_STOCK, 12.34, Decimal("12.34")),
        (SH_STOCK, 12.345, None),
    ],
)
def test_auction_mock_tick_without_price_acc_raw_validates_against_price_tick(
    security: Security, raw_price: float, expected: Decimal | None
) -> None:
    client = sdk()
    day = START.date()
    client.codes.list.side_effect = lambda market, start=0, limit=1600: []
    tick = Row(time_minutes=565, trade_datetime=None, price=raw_price, volume=10)
    client.trades.today.return_value = Row(
        exchange=security.market.lower(),
        code=security.code,
        ticks=(tick,),
        opening_matches=(tick,),
        actual_trades=(tick,),
        trading_date=day,
        start=0,
        count=1,
        request_count=1800,
    )
    plugin, cap = open_capability(Clock(), client)
    try:
        result = cap.auction(security, day, "open", END)
        assert result.price == expected
        assert (result.problem is None) == (expected is not None)
    finally:
        plugin.close()


def test_auction_rejects_etf_with_invalid_directory_multiple_or_decimal() -> None:
    client = sdk()
    client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        [] if start else [_etf_dir_row(SH_551_ETF, multiple=10, decimal=3)]
    )
    tick = _raw_trade_tick(565, price_acc_raw=1234, lots=83, kind="opening_match")
    client.trades.today.return_value = TradePage("sh", 1, "551000", 0, 1800, (tick,))
    plugin, cap = open_capability(Clock(), client)
    try:
        with pytest.raises(Rejected) as err:
            cap.auction(SH_551_ETF, START.date(), "open", END)
        assert err.value.problem.code == "read_failed"
        assert err.value.problem.subject == SH_551_ETF
    finally:
        plugin.close()


def _mac_quotes_packet(
    rows: list[tuple[int, str, str, int | None, float | None]],
    *,
    include_flags: bool = False,
    include_limits: bool = False,
    include_iopv: bool = False,
    limits_by_code: dict[str, tuple[float, float]] | None = None,
) -> bytes:
    from eltdx.mac import FieldBit

    bitmap = bytearray(20)
    if include_flags:
        bitmap[FieldBit.STOCK_TAG_FLAGS // 8] |= 1 << (FieldBit.STOCK_TAG_FLAGS % 8)
    if include_limits:
        bitmap[FieldBit.BUY_PRICE_LIMIT // 8] |= 1 << (FieldBit.BUY_PRICE_LIMIT % 8)
        bitmap[FieldBit.SELL_PRICE_LIMIT // 8] |= 1 << (FieldBit.SELL_PRICE_LIMIT % 8)
    if include_iopv:
        bitmap[FieldBit.IOPV // 8] |= 1 << (FieldBit.IOPV % 8)
    parts = [bytes(bitmap), pack("<IH", len(rows), len(rows))]
    for market_id, code, name, flags, iopv in rows:
        parts.append(pack("<H22s44s", market_id, code.encode("ascii"), name.encode("gbk")))
        if include_flags:
            parts.append(pack("<I", flags or 0))
        if include_limits:
            up, down = (limits_by_code or {}).get(code, (0.0, 0.0))
            parts.append(pack("<ff", up, down))
        if include_iopv:
            parts.append(pack("<f", 0.0 if iopv is None else iopv))
    return b"".join(parts)


def test_facts_populates_identity_st_and_t_plus_zero_from_directory_and_mac_wire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from eltdx import mac

    sh_t0 = Security("SH", "513100")
    client = sdk()
    client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        []
        if start
        else (
            [
                _etf_dir_row(sh_t0, name="纳指ETF"),
                Row(exchange="sh", code="000300", name="沪深300", category="index"),
            ]
            if market == "sh"
            else [
                record(name="平安银行", category="a_share", multiple=100, decimal=2),
                _etf_dir_row(SZ_159_ETF, name="创业板ETF"),
            ]
        )
    )
    client.quotes.legacy.side_effect = lambda codes: [
        Row(exchange=codes[0][:2], code=codes[0][2:], trading_status_raw=0)
    ]

    executed_requests: list[bytes] = []
    packets = iter(
        [
            _mac_quotes_packet([(1, "513100", "纳指ETF", 0x80000, None)], include_flags=True),
            _mac_quotes_packet([(0, "159915", "创业板ETF", 0x0, None)], include_flags=True),
        ]
    )

    upstream = MagicMock()
    connection = upstream.return_value.__enter__.return_value = Mock()

    def execute_mac(command: Any) -> Any:
        executed_requests.append(command.build_request())
        return command.parse_response(next(packets))

    connection.execute.side_effect = execute_mac
    monkeypatch.setattr(mac, "MacConnection", upstream)

    plugin, cap = open_capability(Clock(), client)
    try:
        stock_facts = cap.facts(
            (STOCK,), END, fields=("name", "ordinary_a_share", "exchange_traded_etf", "st", "t_plus_zero", "suspended")
        )[STOCK]
        assert isinstance(stock_facts, SecurityFacts)
        assert (
            stock_facts.ordinary_a_share,
            stock_facts.exchange_traded_etf,
            stock_facts.st,
            stock_facts.t_plus_zero,
        ) == (True, False, False, False)
        assert len(executed_requests) == 0

        idx_facts = cap.facts(
            (HS300,), END, fields=("name", "ordinary_a_share", "exchange_traded_etf", "st", "t_plus_zero", "suspended")
        )[HS300]
        assert isinstance(idx_facts, SecurityFacts)
        assert (
            idx_facts.ordinary_a_share,
            idx_facts.exchange_traded_etf,
            idx_facts.st,
            idx_facts.t_plus_zero,
        ) == (False, False, False, None)
        assert len(executed_requests) == 0

        t0_facts = cap.facts(
            (sh_t0,),
            END,
            fields=(
                "name",
                "ordinary_a_share",
                "exchange_traded_etf",
                "st",
                "t_plus_zero",
                "suspended",
                "circulating_shares",
                "total_shares",
            ),
        )[sh_t0]
        assert isinstance(t0_facts, SecurityFacts)
        assert (
            t0_facts.security.name,
            t0_facts.ordinary_a_share,
            t0_facts.exchange_traded_etf,
            t0_facts.st,
            t0_facts.suspended,
            t0_facts.t_plus_zero,
            t0_facts.circulating_shares,
            t0_facts.total_shares,
            t0_facts.finance_stamp,
        ) == ("纳指ETF", False, True, False, False, True, None, None, None)
        client.corporate.finance_batch.assert_not_called()

        t1_facts = cap.facts(
            (SZ_159_ETF,),
            END,
            fields=("name", "ordinary_a_share", "exchange_traded_etf", "st", "t_plus_zero", "suspended"),
        )[SZ_159_ETF]
        assert isinstance(t1_facts, SecurityFacts)
        assert (
            t1_facts.ordinary_a_share,
            t1_facts.exchange_traded_etf,
            t1_facts.st,
            t1_facts.t_plus_zero,
        ) == (False, True, False, False)
        assert len(executed_requests) == 2

        connection.execute.side_effect = OSError("mac down")
        fallback_facts = cap.facts(
            (sh_t0,), END, fields=("name", "ordinary_a_share", "exchange_traded_etf", "st", "t_plus_zero", "suspended")
        )[sh_t0]
        assert isinstance(fallback_facts, SecurityFacts)
        assert (
            fallback_facts.ordinary_a_share,
            fallback_facts.exchange_traded_etf,
            fallback_facts.st,
            fallback_facts.t_plus_zero,
        ) == (False, True, False, None)
    finally:
        plugin.close()


def test_facts_distinguishes_unsupported_and_unknown_directory_categories() -> None:
    client = sdk()
    mac_reader = Mock(return_value={})
    client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        []
        if start
        else (
            [
                Row(
                    exchange="sh",
                    code="510300",
                    name="错配债券",
                    category="bond",
                    multiple=100,
                    decimal=3,
                ),
                Row(
                    exchange="sh",
                    code="551000",
                    name="未知分类",
                    category="unknown",
                    multiple=100,
                    decimal=3,
                ),
            ]
            if market == "sh"
            else []
        )
    )
    client.quotes.legacy.side_effect = lambda codes: [
        Row(exchange=codes[0][:2], code=codes[0][2:], trading_status_raw=0)
    ]
    plugin, cap = open_capability(Clock(), client, mac_reader=mac_reader)
    try:
        unsupported = cap.facts(
            (SH_ETF,), END, fields=("name", "ordinary_a_share", "exchange_traded_etf", "st", "t_plus_zero", "suspended")
        )[SH_ETF]
        assert isinstance(unsupported, SecurityFacts)
        assert (
            unsupported.ordinary_a_share,
            unsupported.exchange_traded_etf,
            unsupported.t_plus_zero,
        ) == (False, False, None)

        unknown = cap.facts(
            (SH_551_ETF,),
            END,
            fields=("name", "ordinary_a_share", "exchange_traded_etf", "st", "t_plus_zero", "suspended"),
        )[SH_551_ETF]
        assert isinstance(unknown, SecurityFacts)
        assert (
            unknown.ordinary_a_share,
            unknown.exchange_traded_etf,
            unknown.st,
            unknown.t_plus_zero,
        ) == (None, None, None, None)

        absent = cap.facts(
            (SZ_159_ETF,),
            END,
            fields=("name", "ordinary_a_share", "exchange_traded_etf", "st", "t_plus_zero", "suspended"),
        )[SZ_159_ETF]
        assert isinstance(absent, SecurityFacts)
        assert (
            absent.ordinary_a_share,
            absent.exchange_traded_etf,
            absent.st,
            absent.t_plus_zero,
        ) == (None, None, None, None)

        mac_reader.assert_not_called()
    finally:
        plugin.close()


def test_facts_non_matching_directory_category_with_non_stock_multiple_or_decimal_reports_unsupported_not_read_failed() -> (
    None
):
    client = sdk()
    mac_reader = Mock(return_value={})
    client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        []
        if start
        else (
            [
                Row(
                    exchange="sh",
                    code="510300",
                    name="错配债券ETF号段",
                    category="bond",
                    multiple=10,
                    decimal=2,
                ),
                _etf_dir_row(SH_551_ETF, name="异常倍率ETF", multiple=10, decimal=3),
                _etf_dir_row(SH_STAR_588_ETF, name="异常小数ETF", multiple=100, decimal=2),
            ]
            if market == "sh"
            else [
                record(name="错配债券A股号段", category="bond", multiple=10, decimal=2),
            ]
        )
    )
    client.quotes.legacy.side_effect = lambda codes: [
        Row(exchange=codes[0][:2], code=codes[0][2:], trading_status_raw=0)
    ]
    plugin, cap = open_capability(Clock(), client, mac_reader=mac_reader)
    try:
        etf_bond = cap.facts((SH_ETF,), END, fields=("name", "ordinary_a_share", "exchange_traded_etf", "t_plus_zero"))[
            SH_ETF
        ]
        assert isinstance(etf_bond, SecurityFacts)
        assert (
            etf_bond.security.name,
            etf_bond.ordinary_a_share,
            etf_bond.exchange_traded_etf,
            etf_bond.t_plus_zero,
        ) == ("错配债券ETF号段", False, False, None)

        stock_bond = cap.facts(
            (STOCK,), END, fields=("name", "ordinary_a_share", "exchange_traded_etf", "t_plus_zero")
        )[STOCK]
        assert isinstance(stock_bond, SecurityFacts)
        assert (
            stock_bond.security.name,
            stock_bond.ordinary_a_share,
            stock_bond.exchange_traded_etf,
            stock_bond.t_plus_zero,
        ) == ("错配债券A股号段", False, False, None)

        for bad_etf in (SH_551_ETF, SH_STAR_588_ETF):
            err = cap.facts((bad_etf,), END, fields=("name", "ordinary_a_share", "exchange_traded_etf", "t_plus_zero"))[
                bad_etf
            ]
            assert isinstance(err, Problem)
            assert err.code == "read_failed"
            assert err.subject == bad_etf

        batch = cap.facts(
            (SH_ETF, STOCK, SH_551_ETF, SH_STAR_588_ETF),
            END,
            fields=("name", "ordinary_a_share", "exchange_traded_etf", "t_plus_zero"),
        )
        batch_etf_bond = batch[SH_ETF]
        assert isinstance(batch_etf_bond, SecurityFacts)
        assert (batch_etf_bond.ordinary_a_share, batch_etf_bond.exchange_traded_etf, batch_etf_bond.t_plus_zero) == (
            False,
            False,
            None,
        )
        batch_stock_bond = batch[STOCK]
        assert isinstance(batch_stock_bond, SecurityFacts)
        assert (
            batch_stock_bond.ordinary_a_share,
            batch_stock_bond.exchange_traded_etf,
            batch_stock_bond.t_plus_zero,
        ) == (False, False, None)
        for bad_etf in (SH_551_ETF, SH_STAR_588_ETF):
            bad_entry = batch[bad_etf]
            assert isinstance(bad_entry, Problem)
            assert bad_entry.code == "read_failed" and bad_entry.subject == bad_etf

        mac_reader.assert_not_called()
    finally:
        plugin.close()


def test_facts_skips_finance_and_industry_for_etfs_and_batches_mac_t0() -> None:
    client = sdk()
    listed = date(1991, 4, 3)
    client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        []
        if start
        else (
            [
                _etf_dir_row(SH_ETF, name="沪深300ETF"),
                Row(exchange="sh", code="000300", name="沪深300", category="index"),
            ]
            if market == "sh"
            else [
                record(name="平安银行", category="a_share", multiple=100, decimal=2),
                _etf_dir_row(SZ_159_ETF, name="创业板ETF"),
            ]
        )
    )
    client.corporate.finance_batch.return_value = Row(
        records=[record(circulating_shares=120000, total_shares=200000, ipo_date=listed)]
    )
    client.f10.stock_industry_rank.side_effect = lambda code: (
        Row(ok=True, tables=[Row(rows=[{"hy_name": "银行"}])]) if code == "000001" else Row(ok=False, tables=[])
    )
    mac_calls: list[tuple[tuple[Security, ...], tuple[str, ...]]] = []

    def fake_mac(secs: tuple[Security, ...], fields: tuple[str, ...], _budget: Any) -> dict[Security, dict[str, Any]]:
        mac_calls.append((secs, fields))
        return {
            SH_ETF: {"stock_tag_flags": 0x80000},
            SZ_159_ETF: {"stock_tag_flags": 0},
        }

    plugin, cap = open_capability(Clock(), client, mac_reader=fake_mac)
    try:
        facts = cap.facts(
            (STOCK, SH_ETF, SZ_159_ETF, HS300),
            END,
            fields=("name", "exchange_traded_etf", "t_plus_zero", "circulating_shares", "listing_date", "industry"),
        )
        stock_entry = facts[STOCK]
        assert isinstance(stock_entry, SecurityFacts)
        assert (
            stock_entry.security.name,
            stock_entry.ordinary_a_share,
            stock_entry.exchange_traded_etf,
            stock_entry.t_plus_zero,
            stock_entry.circulating_shares,
            stock_entry.listing_date,
            stock_entry.industry,
        ) == ("平安银行", True, False, False, Decimal(120000), listed, "银行")

        sh_entry = facts[SH_ETF]
        assert isinstance(sh_entry, SecurityFacts)
        assert (
            sh_entry.security.name,
            sh_entry.ordinary_a_share,
            sh_entry.exchange_traded_etf,
            sh_entry.st,
            sh_entry.t_plus_zero,
            sh_entry.circulating_shares,
            sh_entry.listing_date,
            sh_entry.industry,
        ) == ("沪深300ETF", False, True, False, True, None, None, None)

        sz_entry = facts[SZ_159_ETF]
        assert isinstance(sz_entry, SecurityFacts)
        assert (
            sz_entry.security.name,
            sz_entry.ordinary_a_share,
            sz_entry.exchange_traded_etf,
            sz_entry.st,
            sz_entry.t_plus_zero,
            sz_entry.circulating_shares,
            sz_entry.industry,
        ) == ("创业板ETF", False, True, False, False, None, None)

        idx_entry = facts[HS300]
        assert isinstance(idx_entry, SecurityFacts)
        assert (
            idx_entry.security.name,
            idx_entry.ordinary_a_share,
            idx_entry.exchange_traded_etf,
            idx_entry.t_plus_zero,
            idx_entry.circulating_shares,
            idx_entry.industry,
        ) == ("沪深300", False, False, None, None, None)

        client.corporate.finance_batch.assert_called_once_with(["sz000001"], on_missing="skip")
        client.f10.stock_industry_rank.assert_called_once_with("000001")
        assert mac_calls == [((SH_ETF, SZ_159_ETF), ("t_plus_zero",))]
    finally:
        plugin.close()


def _requested_securities(command: Any) -> list[tuple[int, str]]:
    req = command.build_request()
    count = unpack_from("<H", req, 32)[0]
    return [
        (
            unpack_from("<H", req, 34 + idx * 24)[0],
            req[36 + idx * 24 : 58 + idx * 24].split(b"\x00", 1)[0].decode("ascii"),
        )
        for idx in range(count)
    ]


def test_native_mac_reader_chunks_t_plus_zero_batches_at_80(monkeypatch: pytest.MonkeyPatch) -> None:
    from eltdx import mac

    etfs = tuple(Security("SZ", f"159{i:03d}") for i in range(1, 83))
    client = sdk()
    client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        [] if start or market != "sz" else [_etf_dir_row(sec, name=f"ETF{sec.code}") for sec in etfs]
    )

    chunk_sizes: list[int] = []
    upstream = MagicMock()
    connection = upstream.return_value.__enter__.return_value = Mock()

    def execute_mac(command: Any) -> Any:
        requested = _requested_securities(command)
        chunk_sizes.append(len(requested))
        packet = _mac_quotes_packet(
            [
                (market_id, code, f"ETF{code}", 0x80000 if int(code[-1]) % 2 else 0, None)
                for market_id, code in requested
            ],
            include_flags=True,
        )
        return command.parse_response(packet)

    connection.execute.side_effect = execute_mac
    monkeypatch.setattr(mac, "MacConnection", upstream)

    plugin, cap = open_capability(Clock(), client)
    try:
        facts = cap.facts(etfs, END, fields=("t_plus_zero",))
        assert chunk_sizes == [80, 2]
        assert len(facts) == 82
        first = facts[etfs[0]]
        second = facts[etfs[1]]
        assert isinstance(first, SecurityFacts) and first.t_plus_zero is True
        assert isinstance(second, SecurityFacts) and second.t_plus_zero is False
    finally:
        plugin.close()


def test_quotes_reads_iopv_on_demand_via_mac_wire_and_nulls_non_positive_or_non_etf(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from eltdx import mac

    client = sdk()
    client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        []
        if start
        else (
            [
                _etf_dir_row(SH_ETF, name="沪深300ETF"),
                _etf_dir_row(SH_551_ETF, name="负值样本ETF"),
                Row(exchange="sh", code="000300", name="沪深300", category="index"),
            ]
            if market == "sh"
            else [
                record(name="平安银行", category="a_share", multiple=100, decimal=2),
                _etf_dir_row(SZ_159_ETF, name="货币ETF"),
            ]
        )
    )
    client.quotes.get_snapshots.return_value = [
        record(last_price=10.5, pre_close_price=10.0, open_price=10.2),
        Row(exchange="sh", code="000300", last_price=3900.0, pre_close_price=3850.0, open_price=3860.0),
        _etf_snapshot(SH_ETF, last=1.234),
        _etf_snapshot(SZ_159_ETF, last=100.001),
        _etf_snapshot(SH_551_ETF, last=1.050),
    ]

    wire_requested: list[list[tuple[int, str]]] = []
    upstream = MagicMock()
    connection = upstream.return_value.__enter__.return_value = Mock()

    def execute_mac(command: Any) -> Any:
        requested = _requested_securities(command)
        wire_requested.append(requested)
        packet = _mac_quotes_packet(
            [
                (1, "510300", "沪深300ETF", None, 1.2345),
                (0, "159915", "货币ETF", None, 0.0),
                (1, "551000", "负值样本ETF", None, -0.5),
            ],
            include_iopv=True,
        )
        return command.parse_response(packet)

    connection.execute.side_effect = execute_mac
    monkeypatch.setattr(mac, "MacConnection", upstream)

    plugin, cap = open_capability(Clock(), client)
    try:
        without_iopv = cap.quotes((STOCK, HS300, SH_ETF, SZ_159_ETF, SH_551_ETF), END, fields=("last",))
        assert wire_requested == []
        assert all(isinstance(q, Quote) and q.iopv is None for q in without_iopv.values())

        with_iopv = cap.quotes((STOCK, HS300, SH_ETF, SZ_159_ETF, SH_551_ETF), END, fields=("last", "iopv"))
        assert wire_requested == [[(1, "510300"), (0, "159915"), (1, "551000")]]
        sh_q = with_iopv[SH_ETF]
        sz_q = with_iopv[SZ_159_ETF]
        neg_q = with_iopv[SH_551_ETF]
        stock_q = with_iopv[STOCK]
        idx_q = with_iopv[HS300]
        assert isinstance(sh_q, Quote) and sh_q.iopv == Decimal("1.2345") and sh_q.problems == ()
        assert isinstance(sz_q, Quote) and sz_q.iopv is None and sz_q.problems == ()
        assert isinstance(neg_q, Quote) and neg_q.iopv is None and neg_q.problems == ()
        assert isinstance(stock_q, Quote) and stock_q.iopv is None and stock_q.problems == ()
        assert isinstance(idx_q, Quote) and idx_q.iopv is None and idx_q.problems == ()
    finally:
        plugin.close()


@pytest.mark.parametrize(
    ("raw_iopv", "expected"),
    [
        (float("nan"), None),
        (float("inf"), None),
        (float("-inf"), None),
        (0.0, None),
        (-1.2, None),
        (0.00001, None),
        (Decimal("1.23455"), Decimal("1.2346")),
    ],
)
def test_quotes_iopv_quantization_and_invalid_values(raw_iopv: Any, expected: Decimal | None) -> None:
    client = sdk()
    client.codes.list.side_effect = lambda market, start=0, limit=1600: [] if start else [_etf_dir_row(SH_ETF)]
    client.quotes.get_snapshots.return_value = [_etf_snapshot(SH_ETF)]
    mac_reader = Mock(return_value={SH_ETF: {"iopv": raw_iopv}})
    plugin, cap = open_capability(Clock(), client, mac_reader=mac_reader)
    try:
        quote = cap.quotes((SH_ETF,), END, fields=("last", "iopv"))[SH_ETF]
        assert isinstance(quote, Quote)
        assert quote.iopv == expected
    finally:
        plugin.close()


def test_quotes_iopv_mac_outage_attaches_field_problem_without_losing_last_price() -> None:
    client = sdk()
    client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        []
        if start
        else (
            [_etf_dir_row(SH_ETF)]
            if market == "sh"
            else [record(name="平安银行", category="a_share", multiple=100, decimal=2)]
        )
    )
    client.quotes.get_snapshots.return_value = [
        record(last_price=10.5, pre_close_price=10.0, open_price=10.2),
        _etf_snapshot(SH_ETF, last=1.234),
    ]
    mac_reader = Mock(side_effect=OSError("mac timeout"))
    plugin, cap = open_capability(Clock(), client, mac_reader=mac_reader)
    try:
        result = cap.quotes((STOCK, SH_ETF), END, fields=("last", "iopv"))
        stock_q = result[STOCK]
        etf_q = result[SH_ETF]
        assert isinstance(stock_q, Quote) and stock_q.last == Decimal("10.5") and stock_q.problems == ()
        assert isinstance(etf_q, Quote) and etf_q.last == Decimal("1.234") and etf_q.iopv is None
        assert len(etf_q.problems) == 1
        assert (etf_q.problems[0].code, etf_q.problems[0].field, etf_q.problems[0].subject) == (
            "read_failed",
            "iopv",
            SH_ETF,
        )
    finally:
        plugin.close()


def test_quotes_skips_mac_iopv_and_iopv_problem_when_directory_confirms_non_etf() -> None:
    client = sdk()
    client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        []
        if start
        else (
            [
                _etf_dir_row(SH_ETF, name="沪深300ETF"),
                Row(
                    exchange="sh",
                    code="551000",
                    name="错配债券",
                    category="bond",
                    multiple=10,
                    decimal=2,
                ),
            ]
            if market == "sh"
            else []
        )
    )
    client.quotes.get_snapshots.side_effect = lambda codes, **_kw: [
        _etf_snapshot(Security("SH", code[2:]), last=1.234) for code in codes
    ]
    mac_reader = Mock(return_value={SH_ETF: {"iopv": 1.2345}})
    plugin, cap = open_capability(Clock(), client, mac_reader=mac_reader)
    try:
        bond_only = cap.quotes((SH_551_ETF,), END, fields=("last", "iopv"))[SH_551_ETF]
        assert isinstance(bond_only, Quote)
        assert bond_only.iopv is None
        assert bond_only.problems == ()
        mac_reader.assert_not_called()

        mixed = cap.quotes((SH_ETF, SH_551_ETF), END, fields=("last", "iopv"))
        etf_q = mixed[SH_ETF]
        bond_q = mixed[SH_551_ETF]
        assert isinstance(etf_q, Quote) and etf_q.iopv == Decimal("1.2345") and etf_q.problems == ()
        assert isinstance(bond_q, Quote) and bond_q.iopv is None and bond_q.problems == ()
        assert mac_reader.call_count == 1
        assert mac_reader.call_args.args[0] == (SH_ETF,)

        mac_reader.reset_mock()
        mac_reader.side_effect = OSError("mac outage")
        failed = cap.quotes((SH_ETF, SH_551_ETF), END, fields=("last", "iopv"))
        failed_etf = failed[SH_ETF]
        failed_bond = failed[SH_551_ETF]
        assert isinstance(failed_etf, Quote) and failed_etf.iopv is None
        assert [(p.code, p.field, p.subject) for p in failed_etf.problems] == [("read_failed", "iopv", SH_ETF)]
        assert isinstance(failed_bond, Quote) and failed_bond.iopv is None
        assert failed_bond.problems == ()
        assert mac_reader.call_count == 1
        assert mac_reader.call_args.args[0] == (SH_ETF,)
    finally:
        plugin.close()


def test_etf_quote_reads_mac_limits_wire_and_coalesces_with_iopv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from eltdx import mac

    client = sdk()
    client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        []
        if start
        else (
            [_etf_dir_row(SH_STAR_588_ETF, name="科创50ETF")]
            if market == "sh"
            else [_etf_dir_row(SZ_159_ETF, name="创业板ETF"), _etf_dir_row(SZ_158_ETF, name="双创158ETF")]
        )
    )
    client.quotes.get_snapshots.side_effect = lambda codes, **_kw: [
        _etf_snapshot(Security("SH" if c.startswith("sh") else "SZ", c[2:]), last=2.050, prev=2.000, opening=2.010)
        for c in codes
    ]
    client.quotes.get_depth.side_effect = lambda codes: Row(
        records=[Row(exchange=code[:2], code=code[2:], buy_levels=[], sell_levels=[]) for code in codes]
    )

    executed_commands: list[Any] = []
    packets = iter(
        [
            _mac_quotes_packet(
                [(0, "159915", "创业板ETF", None, None)],
                include_limits=True,
                limits_by_code={"159915": (2.4000000953674316, 1.600000023841858)},
            ),
            _mac_quotes_packet(
                [
                    (0, "159915", "创业板ETF", None, 2.05126),
                    (0, "158000", "双创158ETF", None, 1.02344),
                ],
                include_limits=True,
                include_iopv=True,
                limits_by_code={
                    "159915": (2.4000000953674316, 1.600000023841858),
                    "158000": (1.2345000505447388, 0.8224999904632568),
                },
            ),
        ]
    )
    upstream = MagicMock()
    connection = upstream.return_value.__enter__.return_value = Mock()

    def execute_mac(command: Any) -> Any:
        executed_commands.append(command)
        return command.parse_response(next(packets))

    connection.execute.side_effect = execute_mac
    monkeypatch.setattr(mac, "MacConnection", upstream)

    plugin, cap = open_capability(Clock(), client)
    try:
        q1 = cap.quotes((SZ_159_ETF,), END, fields=("book", "upper_limit", "lower_limit"))[SZ_159_ETF]
        assert isinstance(q1, Quote) and (q1.upper_limit, q1.lower_limit) == (Decimal("2.400"), Decimal("1.600"))
        assert q1.problems == ()
        assert len(executed_commands) == 1

        batch = cap.quotes((SZ_159_ETF, SZ_158_ETF), END, fields=("last", "upper_limit", "lower_limit", "iopv"))
        b1 = batch[SZ_159_ETF]
        b2 = batch[SZ_158_ETF]
        assert isinstance(b1, Quote) and (b1.upper_limit, b1.lower_limit) == (Decimal("2.400"), Decimal("1.600"))
        assert b1.iopv == Decimal("2.0513")
        assert isinstance(b2, Quote) and (b2.upper_limit, b2.lower_limit) == (Decimal("1.235"), Decimal("0.822"))
        assert b2.iopv == Decimal("1.0234")
        assert len(executed_commands) == 2
        client.limits.scan_special.assert_not_called()
    finally:
        plugin.close()


@pytest.mark.parametrize(
    ("raw_up", "raw_down"),
    [
        (0.0, 0.0),
        (float("nan"), 1.6),
        (2.4, float("inf")),
        (-2.4, 1.6),
        (1.5, 2.5),
        (None, None),
    ],
)
def test_etf_mac_limit_invalid_prices_yield_none(raw_up: float | None, raw_down: float | None) -> None:
    client = sdk()
    client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        [] if start else [_etf_dir_row(SZ_159_ETF, name="创业板ETF")]
    )
    client.quotes.get_snapshots.return_value = [_etf_snapshot(SZ_159_ETF, last=2.0, prev=2.0, opening=2.0)]
    client.quotes.get_depth.return_value = Row(
        records=[Row(exchange="sz", code="159915", buy_levels=[], sell_levels=[])]
    )
    mac_reader = Mock(return_value={SZ_159_ETF: {"buy_price_limit": raw_up, "sell_price_limit": raw_down}})
    plugin, cap = open_capability(Clock(), client, mac_reader=mac_reader)
    try:
        quote = cap.quotes((SZ_159_ETF,), END, fields=("book", "upper_limit", "lower_limit"))[SZ_159_ETF]
        assert isinstance(quote, Quote)
        assert (quote.upper_limit, quote.lower_limit) == (None, None)
        assert quote.problems == ()
    finally:
        plugin.close()


def test_etf_quotes_reads_mac_limits_only_when_limit_fields_requested_and_skips_non_etf() -> None:
    client = sdk()
    client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        []
        if start
        else [
            _etf_dir_row(SH_STAR_588_ETF, name="科创50ETF"),
            Row(exchange="sh", code="551000", name="错配债券", category="bond", multiple=10, decimal=2),
        ]
    )
    client.quotes.get_snapshots.side_effect = lambda codes, **_kw: [
        _etf_snapshot(Security("SH", code[2:]), last=1.050, prev=1.000, opening=1.010) for code in codes
    ]
    mac_reader = Mock(return_value={SH_STAR_588_ETF: {"buy_price_limit": 1.2, "sell_price_limit": 0.8}})
    plugin, cap = open_capability(Clock(), client, mac_reader=mac_reader)
    try:
        plain = cap.quotes((SH_STAR_588_ETF,), END, fields=("last",))[SH_STAR_588_ETF]
        assert isinstance(plain, Quote)
        assert (plain.upper_limit, plain.lower_limit) == (None, None)
        mac_reader.assert_not_called()

        bond_only = cap.quotes((SH_551_ETF,), END, fields=("last", "upper_limit"))[SH_551_ETF]
        assert isinstance(bond_only, Quote)
        assert (bond_only.upper_limit, bond_only.lower_limit) == (None, None)
        assert bond_only.problems == ()
        mac_reader.assert_not_called()

        with_limits = cap.quotes((SH_STAR_588_ETF, SH_551_ETF), END, fields=("last", "upper_limit"))
        etf_q = with_limits[SH_STAR_588_ETF]
        bond_q = with_limits[SH_551_ETF]
        assert isinstance(etf_q, Quote)
        assert (etf_q.upper_limit, etf_q.lower_limit) == (Decimal("1.200"), Decimal("0.800"))
        assert isinstance(bond_q, Quote) and (bond_q.upper_limit, bond_q.lower_limit) == (None, None)
        assert mac_reader.call_count == 1
        assert mac_reader.call_args.args[:2] == ((SH_STAR_588_ETF,), ("limits",))
    finally:
        plugin.close()


def test_etf_mac_limits_outage_attaches_field_problems_without_blocking_quote_or_stock_limits() -> None:
    client = sdk()
    client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        []
        if start
        else (
            [
                _etf_dir_row(SH_ETF, name="沪深300ETF"),
                Row(exchange="sh", code="551000", name="错配债券", category="bond", multiple=10, decimal=2),
            ]
            if market == "sh"
            else [record(name="平安银行", category="a_share", multiple=100, decimal=2)]
        )
    )
    client.quotes.get_snapshots.side_effect = lambda codes, **_kw: [
        (
            record(last_price=8.4, pre_close_price=8.0, open_price=8.08)
            if code == "sz000001"
            else _etf_snapshot(Security("SH", code[2:]), last=1.234, prev=1.200, opening=1.210)
        )
        for code in codes
    ]
    client.quotes.get_depth.return_value = Row(
        records=[Row(exchange="sh", code="510300", buy_levels=[], sell_levels=[])]
    )
    mac_reader = Mock(side_effect=OSError("mac limits unavailable"))
    plugin, cap = open_capability(Clock(), client, mac_reader=mac_reader)
    try:
        single = cap.quotes((SH_ETF,), END, fields=("book", "upper_limit", "lower_limit"))[SH_ETF]
        assert isinstance(single, Quote)
        assert single.last == Decimal("1.234")
        assert single.security.name == "沪深300ETF"
        assert (single.upper_limit, single.lower_limit) == (None, None)
        assert {(p.code, p.field, p.subject) for p in single.problems} == {
            ("read_failed", "upper_limit", SH_ETF),
            ("read_failed", "lower_limit", SH_ETF),
        }

        batch = cap.quotes((STOCK, SH_ETF, SH_551_ETF), END, fields=("last", "upper_limit", "iopv"))
        stock_q = batch[STOCK]
        etf_q = batch[SH_ETF]
        bond_q = batch[SH_551_ETF]
        assert isinstance(stock_q, Quote) and (stock_q.upper_limit, stock_q.lower_limit) == (
            Decimal("8.80"),
            Decimal("7.20"),
        )
        assert stock_q.problems == ()
        assert isinstance(etf_q, Quote) and etf_q.last == Decimal("1.234")
        assert (etf_q.upper_limit, etf_q.lower_limit, etf_q.iopv) == (None, None, None)
        assert {(p.code, p.field, p.subject) for p in etf_q.problems} == {
            ("read_failed", "upper_limit", SH_ETF),
            ("read_failed", "lower_limit", SH_ETF),
            ("read_failed", "iopv", SH_ETF),
        }
        assert isinstance(bond_q, Quote) and bond_q.problems == ()
    finally:
        plugin.close()


def test_etf_mac_limits_timeout_raises_timeout_instead_of_swallowing() -> None:
    clock = Clock()
    client = sdk()
    client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        [] if start else [_etf_dir_row(SH_ETF, name="沪深300ETF")]
    )
    client.quotes.get_snapshots.return_value = [_etf_snapshot(SH_ETF, last=1.234, prev=1.200, opening=1.210)]
    client.quotes.get_depth.return_value = Row(
        records=[Row(exchange="sh", code="510300", buy_levels=[], sell_levels=[])]
    )

    def slow_mac(_securities: tuple[Security, ...], _fields: tuple[str, ...], _budget: Any) -> dict[Security, Any]:
        clock.at += timedelta(seconds=10)
        raise OSError("timed out")

    plugin, cap = open_capability(clock, client, mac_reader=slow_mac)
    try:
        with pytest.raises(Rejected) as caught:
            cap.quotes((SH_ETF,), START + timedelta(seconds=5), fields=("book", "upper_limit", "lower_limit"))
        assert caught.value.problem.code == "timeout"
        client.quotes.get_snapshots.assert_not_called()
    finally:
        plugin.close()


def test_native_mac_reader_sticks_to_healthy_host_and_rotates_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from eltdx import mac
    from eltdx.mac import hosts as mac_hosts

    client = sdk()
    client.codes.list.side_effect = lambda market, start=0, limit=1600: (
        [] if start else [_etf_dir_row(SZ_159_ETF, name="创业板ETF")]
    )
    client.quotes.get_snapshots.return_value = [_etf_snapshot(SZ_159_ETF, last=2.0, prev=2.0, opening=2.0)]
    seen_hosts: list[str] = []
    packet = _mac_quotes_packet(
        [(0, "159915", "创业板ETF", None, None)],
        include_limits=True,
        limits_by_code={"159915": (2.4, 1.6)},
    )

    class _FakeConn:
        def __init__(self, host: str, port: int, timeout: float) -> None:
            del port, timeout
            self._host = host
            seen_hosts.append(host)

        def __enter__(self) -> Self:
            if self._host == "bad.host":
                raise OSError("connect failed")
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def execute(self, command: Any) -> Any:
            return command.parse_response(packet)

    monkeypatch.setattr(mac_hosts, "MAC_HOSTS", ("bad.host", "good.host", "backup.host"))
    monkeypatch.setattr(mac, "MacConnection", _FakeConn)

    plugin, cap = open_capability(Clock(), client)
    try:
        q1 = cap.quotes((SZ_159_ETF,), END, fields=("last", "upper_limit"))[SZ_159_ETF]
        q2 = cap.quotes((SZ_159_ETF,), END, fields=("last", "upper_limit"))[SZ_159_ETF]
        assert isinstance(q1, Quote) and (q1.upper_limit, q1.lower_limit) == (Decimal("2.400"), Decimal("1.600"))
        assert isinstance(q2, Quote) and (q2.upper_limit, q2.lower_limit) == (Decimal("2.400"), Decimal("1.600"))
        assert seen_hosts == ["bad.host", "good.host", "good.host"]
    finally:
        plugin.close()


def test_facts_reads_general_blocks_skips_indices_and_merges_industry() -> None:
    client = sdk()
    client.f10.stock_industry_rank.return_value = Row(ok=True, tables=[Row(rows=[{"hy_name": "银行"}])])
    seen_targets: list[tuple[Security, ...]] = []

    def fake_belong(secs: tuple[Security, ...], _budget: Any) -> dict[Security, frozenset[str]]:
        seen_targets.append(secs)
        return {
            STOCK: frozenset({" 银行 ", "深股通", "人工智能", ""}),
            SH_ETF: frozenset({"沪ETF", "宽基ETF"}),
            SZ_159_ETF: frozenset(),
        }

    idx = Security("SH", "000300")
    plugin, cap = open_capability(Clock(), client, belong_board_reader=fake_belong)
    try:
        res = cap.facts(
            (STOCK, SH_ETF, SZ_159_ETF, idx),
            END,
            fields=("industry", "blocks"),
        )
        assert seen_targets == [(STOCK, SH_ETF, SZ_159_ETF)]
        stock_entry = res[STOCK]
        sh_etf_entry = res[SH_ETF]
        sz_etf_entry = res[SZ_159_ETF]
        idx_entry = res[idx]
        assert isinstance(stock_entry, SecurityFacts)
        assert stock_entry.industry == "银行"
        assert stock_entry.blocks == frozenset({"银行", "深股通", "人工智能"})
        assert isinstance(sh_etf_entry, SecurityFacts)
        assert sh_etf_entry.blocks == frozenset({"沪ETF", "宽基ETF"})
        assert isinstance(sz_etf_entry, SecurityFacts)
        assert sz_etf_entry.blocks is None
        assert isinstance(idx_entry, SecurityFacts)
        assert idx_entry.blocks is None
    finally:
        plugin.close()


def test_native_belong_board_reader_queries_symbol_belong_board_cmd(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib
    import sys
    import types

    from helpers import PLUGIN_DIR, load_transport_module
    from tradedag_sdk import load_plugin

    plugin_cls = load_plugin(PLUGIN_DIR).plugin_class
    reader_mod = importlib.import_module(f"{plugin_cls.__module__.rsplit('.', 1)[0]}.reader")
    transport_mod = load_transport_module()

    executed: list[tuple[int, str]] = []

    class FakeCmd:
        def __init__(self, market: int, code: str) -> None:
            self.market = market
            self.code = code

    class FakeConn:
        def __init__(self, _host: str, _port: int, _timeout: float) -> None:
            pass

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_exc: object) -> None:
            pass

        def execute(self, cmd: FakeCmd) -> list[Any]:
            executed.append((cmd.market, cmd.code))
            if cmd.code == "000001":
                return [Row(board_name="银行"), Row(board_name=" 人工智能 "), Row(board_name=" ")]
            return []

    fake_mac: Any = types.ModuleType("eltdx.mac")
    fake_mac.MacConnection = FakeConn
    fake_cmds: Any = types.ModuleType("eltdx.mac.commands")
    fake_cmds.SymbolBelongBoardCmd = FakeCmd
    fake_hosts: Any = types.ModuleType("eltdx.mac.hosts")
    fake_hosts.MAC_HOSTS = ("127.0.0.1",)
    fake_hosts.MAC_PORT = 7709
    fake_pkg: Any = types.ModuleType("eltdx")
    fake_pkg.mac = fake_mac

    monkeypatch.setitem(sys.modules, "eltdx", fake_pkg)
    monkeypatch.setitem(sys.modules, "eltdx.mac", fake_mac)
    monkeypatch.setitem(sys.modules, "eltdx.mac.commands", fake_cmds)
    monkeypatch.setitem(sys.modules, "eltdx.mac.hosts", fake_hosts)

    reader = reader_mod.native_belong_board_reader()
    budget = transport_mod.Budget(Clock(), END, errors=transport_mod.EltdxErrorTypes())
    result = reader((STOCK, SH_ETF), budget)
    assert executed == [(0, "000001"), (1, "510300")]
    assert result == {STOCK: frozenset({"银行", "人工智能"})}
