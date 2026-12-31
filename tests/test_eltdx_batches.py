from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from helpers import END, STOCK, Clock, open_capability, sdk
from tradedag_sdk import Problem, Quote, Rejected, Security, SecurityFacts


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
        result = cap.quotes((*securities, securities[0]), END, fields=("last",))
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
        result = cap.quotes((STOCK, other), END, fields=("last",))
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
            cap.quotes(securities, clock.at + timedelta(seconds=5), fields=("last",))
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
        result = cap.quotes(securities, END, fields=("last",))
        first_quote, last_quote = result[securities[0]], result[securities[-1]]
        assert isinstance(first_quote, Quote) and first_quote.stamp.received_at == received[0]
        assert isinstance(last_quote, Quote) and last_quote.stamp.received_at == received[-1]
    finally:
        plugin.close()


def test_quotes_skips_directory_and_facts_reads_mac_limits_only_when_requested() -> None:
    client = sdk()
    mac_calls: list[tuple[tuple[Security, ...], tuple[str, ...]]] = []

    def mac_reader(
        secs: tuple[Security, ...], fields: tuple[str, ...], _budget: object
    ) -> dict[Security, dict[str, float]]:
        mac_calls.append((secs, fields))
        return {sec: {"buy_price_limit": 8.8, "sell_price_limit": 7.2} for sec in secs}

    plugin, cap = open_capability(Clock(), client, mac_reader=mac_reader)
    try:
        request = Security("SZ", "000001", name="旧名称")
        plain = cap.quotes((request,), END, fields=("last",))[STOCK]
        assert isinstance(plain, Quote) and plain.book_stamp is None
        assert plain.security.name is None
        client.codes.list.assert_not_called()
        assert mac_calls == []

        with_limits = cap.facts((request,), END, fields=("upper_limit", "lower_limit"))[STOCK]
        assert isinstance(with_limits, SecurityFacts)
        assert (with_limits.upper_limit, with_limits.lower_limit) == (Decimal("8.80"), Decimal("7.20"))
        assert with_limits.problems == ()
        assert mac_calls == [((STOCK,), ("limits",))]
        client.codes.list.assert_not_called()
        client.quotes.get_depth.assert_not_called()
    finally:
        plugin.close()

    def failing_mac(
        _secs: tuple[Security, ...], _fields: tuple[str, ...], _budget: object
    ) -> dict[Security, dict[str, float]]:
        raise OSError("private")

    broken_client = sdk()
    broken_plugin, broken_cap = open_capability(Clock(), broken_client, mac_reader=failing_mac)
    try:
        facts = broken_cap.facts((STOCK,), END, fields=("name", "upper_limit", "lower_limit"))[STOCK]
        assert isinstance(facts, SecurityFacts)
        assert facts.security.name == "普通股"
        assert facts.upper_limit is None and facts.lower_limit is None
        assert {p.field for p in facts.problems} == {"upper_limit", "lower_limit"}
        assert all(p.code == "read_failed" for p in facts.problems)
        broken_client.quotes.get_depth.assert_not_called()
    finally:
        broken_plugin.close()


def test_facts_chunks_finance_at_80_and_only_fetches_requested_dependencies() -> None:
    clock, client = Clock(), sdk()
    plugin, cap = open_capability(clock, client)
    try:
        request = Security("SZ", "000001", name="旧名称")
        other = Security("SZ", "000002", name="旧名称")
        names = cap.facts((request, other), END, fields=("name",))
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
        capital = cap.facts(securities, END, fields=("circulating_shares",))
        assert all(
            isinstance(entry, SecurityFacts) and entry.circulating_shares == 100000 and entry.security.name is None
            for entry in capital.values()
        )
        assert [len(call.args[0]) for call in client.corporate.finance_batch.call_args_list] == [80, 2]
        assert all(call.kwargs == {"on_missing": "skip"} for call in client.corporate.finance_batch.call_args_list)
        client.quotes.legacy.assert_not_called()
    finally:
        plugin.close()
