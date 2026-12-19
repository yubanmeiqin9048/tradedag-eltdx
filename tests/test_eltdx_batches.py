"""
验证 Eltdx 批量协议规则：80 股分批、成员缺失隔离、目录与盘口按需读取、截止控制及财务批量字段。
"""

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from app.plugin_api import Problem, Quote, Rejected, Security, SecurityFacts
from helpers import END, STOCK, Clock, open_capability, sdk


def _snapshot(code: str, **fields: object) -> SimpleNamespace:
    return SimpleNamespace(
        exchange=code[:2],
        market_id=int(code.startswith("sh")),
        code=code[2:],
        last_price=12,
        pre_close_price=10,
        open_price=11,
        **fields,
    )


def test_quotes_batch_chunks_at_80_deduplicates_and_avoids_directory_and_depth() -> None:
    clock, client = Clock(), sdk()
    client.quotes.get_snapshots.side_effect = lambda codes, **kw: [_snapshot(code) for code in reversed(codes)]
    plugin, cap = open_capability(clock, client)
    try:
        securities = tuple(Security("SZ", f"{i:06d}") for i in range(1, 162))
        result = cap.quote_many((*securities, securities[0]), END, fields=("last",))
        assert set(result) == set(securities)
        assert all(isinstance(value, Quote) and value.last == 12 and not value.bids for value in result.values())
        assert [len(call.args[0]) for call in client.quotes.get_snapshots.call_args_list] == [80, 80, 1]
        client.codes.list.assert_not_called()
        client.quotes.get_depth.assert_not_called()
    finally:
        plugin.close()


def test_missing_security_is_retained_without_discarding_valid_batch_members() -> None:
    client = sdk()
    other = Security("SZ", "000002")
    plugin, cap = open_capability(Clock(), client)
    try:
        result = cap.quote_many((STOCK, other), END, fields=("last",))
        assert isinstance(result[STOCK], Quote)
        missing = result[other]
        assert isinstance(missing, Problem) and (missing.code, missing.subject) == ("missing_input", other)
    finally:
        plugin.close()


def test_quote_batch_honors_original_deadline_and_does_not_return_prefix() -> None:
    clock, client = Clock(), sdk()
    calls = 0

    def snapshots(codes: list[str], **_kwargs: object) -> list[SimpleNamespace]:
        nonlocal calls
        calls += 1
        clock.at += timedelta(seconds=3)
        return [_snapshot(code) for code in codes]

    client.quotes.get_snapshots.side_effect = snapshots
    securities = tuple(Security("SZ", f"{i:06d}") for i in range(1, 82))
    plugin, cap = open_capability(clock, client)
    try:
        with pytest.raises(Rejected) as caught:
            cap.quote_many(securities, clock.at + timedelta(seconds=5), fields=("last",))
        assert caught.value.problem.code == "timeout" and calls == 2
    finally:
        plugin.close()


def test_each_quote_batch_records_its_own_receipt_timestamp_without_restamping() -> None:
    clock, client = Clock(), sdk()
    received = []

    def snapshots(codes: list[str], **_kwargs: object) -> list[SimpleNamespace]:
        clock.at += timedelta(seconds=3)
        received.append(clock.at)
        return [_snapshot(code) for code in codes]

    client.quotes.get_snapshots.side_effect = snapshots
    securities = tuple(Security("SZ", f"{i:06d}") for i in range(1, 162))
    plugin, cap = open_capability(clock, client)
    try:
        result = cap.quote_many(securities, END, fields=("last",))
        first_quote, last_quote = result[securities[0]], result[securities[-1]]
        assert isinstance(first_quote, Quote) and first_quote.stamp.received_at == received[0]
        assert isinstance(last_quote, Quote) and last_quote.stamp.received_at == received[-1]
    finally:
        plugin.close()


def test_quote_many_reads_limits_only_when_requested_and_attaches_directory_failure() -> None:
    client = sdk()
    plugin, cap = open_capability(Clock(), client)
    try:
        request = Security("SZ", "000001", name="旧名称")
        plain = cap.quote_many((request,), END, fields=("last",))[STOCK]
        assert isinstance(plain, Quote) and plain.upper_limit is None and plain.book_stamp is None
        assert plain.security.name is None
        client.codes.list.assert_not_called()

        with_limits = cap.quote_many((request,), END, fields=("upper_limit",))[STOCK]
        assert isinstance(with_limits, Quote) and with_limits.upper_limit == Decimal("8.80")
        assert with_limits.security.name == "普通股"
        client.quotes.get_depth.assert_not_called()
    finally:
        plugin.close()

    broken_client = sdk()
    broken_client.codes.list.side_effect = OSError("private")
    broken_plugin, broken_cap = open_capability(Clock(), broken_client)
    try:
        quote = broken_cap.quote_many((STOCK,), END, fields=("upper_limit",))[STOCK]
        assert isinstance(quote, Quote)
        assert {p.field for p in quote.problems} == {"upper_limit", "lower_limit"}
        assert all(p.code == "read_failed" for p in quote.problems)
        broken_client.quotes.get_depth.assert_not_called()
    finally:
        broken_plugin.close()


def test_facts_many_chunks_finance_at_80_and_only_fetches_requested_dependencies() -> None:
    clock, client = Clock(), sdk()
    plugin, cap = open_capability(clock, client)
    try:
        request = Security("SZ", "000001", name="旧名称")
        other = Security("SZ", "000002", name="旧名称")
        names = cap.facts_many((request, other), END, fields=("name",))
        named = names[STOCK]
        assert isinstance(named, SecurityFacts) and named.security.name == "普通股"
        missing = names[other]
        assert isinstance(missing, SecurityFacts) and missing.security.name is None
        client.quotes.legacy.assert_not_called()
        client.corporate.finance_batch.assert_not_called()

        securities = tuple(Security("SZ", f"{index:06d}", name="旧名称") for index in range(1, 83))
        client.corporate.finance_batch.side_effect = lambda codes, **kw: SimpleNamespace(
            records=[_snapshot(code, circulating_shares=100000, total_shares=200000) for code in codes]
        )
        capital = cap.facts_many(securities, END, fields=("circulating_shares",))
        assert all(
            isinstance(entry, SecurityFacts) and entry.circulating_shares == 100000 and entry.security.name is None
            for entry in capital.values()
        )
        assert [len(call.args[0]) for call in client.corporate.finance_batch.call_args_list] == [80, 2]
        assert all(call.kwargs == {"on_missing": "skip"} for call in client.corporate.finance_batch.call_args_list)
        client.quotes.legacy.assert_not_called()
    finally:
        plugin.close()
