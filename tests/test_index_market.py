from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from helpers import BEIJING, END, START, STOCK, Clock, open_capability, sdk
from tradedag_sdk import History, InputSpec, Problem, Quote, Rejected, Security, SecurityFacts

HS300 = Security("SH", "000300")
SSEC = Security("SH", "000001")
SZCI = Security("SZ", "399001")
CHINEXT = Security("SZ", "399006")


def _snapshot(sec: Security, last: float = 3800.0, prev: float = 4000.0, opening: float = 3950.0) -> SimpleNamespace:
    return SimpleNamespace(
        exchange=sec.market.lower(),
        market_id=int(sec.market == "SH"),
        code=sec.code,
        last_price=last,
        pre_close_price=prev,
        open_price=opening,
        high_price=last + 20,
        low_price=last - 20,
        total_hand=50000,
        amount=1200000000,
    )


@pytest.mark.parametrize("index_sec", [HS300, SSEC, SZCI, CHINEXT])
def test_index_quote_skips_depth_and_facts_skips_limits(index_sec: Security) -> None:
    client = sdk()
    client.quotes.get_snapshots.return_value = [_snapshot(index_sec, last=3900.0, prev=4000.0)]
    client.codes.list.return_value = [
        SimpleNamespace(exchange=index_sec.market.lower(), code=index_sec.code, name="基准指数", category="index")
    ]
    mac_reader = Mock()
    plugin, cap = open_capability(Clock(), client, mac_reader=mac_reader)
    try:
        quote = cap.quotes((index_sec,), END, fields=("book",))[index_sec]
        assert isinstance(quote, Quote)
        assert quote.security == index_sec
        assert quote.security.name == "基准指数"
        assert quote.last == Decimal("3900.0")
        assert quote.previous_close == Decimal("4000.0")
        assert quote.change_rate == Decimal("-0.025")
        assert quote.bids == ()
        assert quote.asks == ()
        assert quote.problems == ()
        client.quotes.get_depth.assert_not_called()

        facts = cap.facts((index_sec,), END, fields=("upper_limit", "lower_limit"))[index_sec]
        assert isinstance(facts, SecurityFacts)
        assert facts.upper_limit is None
        assert facts.lower_limit is None
        assert facts.problems == ()
        mac_reader.assert_not_called()
    finally:
        plugin.close()


def test_quotes_and_facts_support_mixed_ordinary_stocks_and_indices() -> None:
    client = sdk()
    client.quotes.get_snapshots.side_effect = lambda codes, **_kw: [
        _snapshot(STOCK, last=10.5, prev=10.0),
        _snapshot(HS300, last=3800.0, prev=4000.0),
        _snapshot(CHINEXT, last=2100.0, prev=2000.0),
    ]
    mac_reader = Mock(return_value={STOCK: {"buy_price_limit": 11.0, "sell_price_limit": 9.0}})
    plugin, cap = open_capability(Clock(), client, mac_reader=mac_reader)
    try:
        result = cap.quotes((STOCK, HS300, CHINEXT), END, fields=("last", "change_rate"))
        stock_quote = result[STOCK]
        assert isinstance(stock_quote, Quote)
        assert stock_quote.last == Decimal("10.5")
        hs300_quote = result[HS300]
        assert isinstance(hs300_quote, Quote)
        assert hs300_quote.last == Decimal("3800.0")
        assert hs300_quote.problems == ()
        chinext_quote = result[CHINEXT]
        assert isinstance(chinext_quote, Quote)
        assert chinext_quote.change_rate == Decimal("0.05")

        facts_res = cap.facts((STOCK, HS300, CHINEXT), END, fields=("upper_limit", "lower_limit"))
        stock_facts = facts_res[STOCK]
        assert isinstance(stock_facts, SecurityFacts)
        assert (stock_facts.upper_limit, stock_facts.lower_limit) == (Decimal("11.00"), Decimal("9.00"))
        hs300_facts = facts_res[HS300]
        assert isinstance(hs300_facts, SecurityFacts)
        assert hs300_facts.upper_limit is None and hs300_facts.lower_limit is None
        assert hs300_facts.problems == ()
        mac_reader.assert_called_once()
        assert mac_reader.call_args.args[:2] == ((STOCK,), ("limits",))
    finally:
        plugin.close()


def test_index_history_reads_bars_cleanly() -> None:
    clock = Clock(datetime(2026, 11, 20, 15, 30, tzinfo=BEIJING))
    client = sdk()
    days = [datetime(2026, 11, 16 + i, 9, 30, tzinfo=BEIJING) for i in range(5)]
    client.bars.get.side_effect = lambda code, *_args, start=0, **_kw: SimpleNamespace(
        exchange="sh",
        code="000300",
        market_id=1,
        bars=[]
        if start
        else [
            SimpleNamespace(
                time=at,
                open=3800 + i * 10,
                high=3850 + i * 10,
                low=3750 + i * 10,
                close=3800 + i * 10,
                volume_lots=10000,
                amount=1e9,
                last_close_price_milli=3790000,
            )
            for i, at in enumerate(days)
        ],
    )
    plugin, cap = open_capability(clock, client)
    try:
        history = cap.histories(
            (HS300,), InputSpec("day", "none", False, 5), clock.now(), clock.now() + timedelta(seconds=30)
        )[HS300]
        assert isinstance(history, History)
        assert history.security == HS300
        assert len(history.bars) == 5
        assert history.bars[-1].close == Decimal(3840)
        assert client.bars.get.call_args.args[0] == "sh000300"
    finally:
        plugin.close()


def test_index_facts_skips_finance_and_returns_name() -> None:
    client = sdk()
    client.codes.list.return_value = [SimpleNamespace(exchange="sh", code="000300", name="沪深300", category="index")]
    plugin, cap = open_capability(Clock(), client)
    try:
        facts = cap.facts((HS300,), END, fields=("name", "circulating_shares"))
        entry = facts[HS300]
        assert isinstance(entry, SecurityFacts)
        assert entry.security.name == "沪深300"
        assert entry.circulating_shares is None
        client.corporate.finance_batch.assert_not_called()
    finally:
        plugin.close()


@pytest.mark.parametrize(
    "bad",
    [
        Security("SH", "399001"),
        Security("SZ", "880001"),
        Security("SH", "510301"),
        Security("SH", "510302"),
        Security("SH", "510303"),
        Security("SH", "510304"),
        Security("SH", "501000"),
        Security("SZ", "160119"),
        Security("SH", "508000"),
        Security("SZ", "510300"),
    ],
)
def test_unsupported_non_index_codes_still_rejected(bad: Security) -> None:
    plugin, cap = open_capability(Clock(), sdk())
    try:
        entry = cap.quotes((bad,), END, fields=("last",))[bad]
        assert isinstance(entry, Problem) and entry.code == "unsupported"
    finally:
        plugin.close()


def test_auction_and_closing_limits_still_reject_indices() -> None:
    clock = Clock(datetime(2026, 11, 20, 10, 0, tzinfo=BEIJING))
    plugin, cap = open_capability(clock, sdk())
    try:
        with pytest.raises(Rejected) as caught:
            cap.auction(HS300, START.date(), "open", clock.now() + timedelta(seconds=30))
        assert caught.value.problem.code == "unsupported"
        with pytest.raises(Rejected) as caught:
            cap.closing_limits(
                HS300,
                (START.date(),),
                (START.date(),),
                clock.now(),
                clock.now() + timedelta(seconds=30),
            )
        assert caught.value.problem.code == "unsupported"
    finally:
        plugin.close()
