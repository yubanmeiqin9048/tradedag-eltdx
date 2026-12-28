from datetime import UTC, datetime, timedelta
from struct import pack
from threading import Event
from types import SimpleNamespace as Row
from typing import Any
from unittest.mock import MagicMock, Mock, call

import pytest
from helpers import END, PLUGIN_DIR, START, Clock
from tradedag_sdk import PluginContext, Security, load_plugin, normalize_config
from tradedag_sdk.sources import SOURCES_CAPABILITY_ID, SourcesCapability, SourceStrategy


def _start(client: Mock, board_codes: str = "") -> tuple[Any, SourcesCapability]:
    plugin_type: Any = load_plugin(PLUGIN_DIR).plugin_class
    config = normalize_config(plugin_type, {"board_codes": board_codes})
    plugin: Any = plugin_type(config, PluginContext(clock=Clock()), client=client)
    plugin.start()
    return plugin, plugin.capability(SOURCES_CAPABILITY_ID)


def test_all_market_returns_both_exchanges_and_only_supported_a_shares() -> None:
    client = Mock()
    client.codes.count.side_effect = [4, 3]
    client.codes.list.side_effect = [
        [Row(exchange="sh", code="688001", category="a_share", name=" 科创样本 ")],
        [
            Row(exchange="sh", code="510300", category="etf", name="ETF"),
            Row(exchange="sh", code="551000", category="a_share", name="错标ETF"),
            Row(exchange="sh", code="000001", category="index", name="上证指数"),
        ],
        [
            Row(exchange="sz", code="300001", category="a_share", name="创业样本"),
            Row(exchange="sz", code="159915", category="etf", name="创业板ETF"),
            Row(exchange="sz", code="000001", category="a_share", name="   "),
        ],
    ]
    star = Security("SH", "688001")
    growth = Security("SZ", "300001")
    plugin, reader = _start(client)
    try:
        result = reader.read("all_a_shares", START.date(), START, END)
        assert result.status == "complete"
        assert result.members == (star, growth, Security("SZ", "000001"))
        assert [member.name for member in result.members] == ["科创样本", "创业样本", None]
        assert result.received_at == START and result.available_at == START and result.replace
        assert client.codes.count.call_args_list == [call("sh"), call("sz")]
        assert client.codes.list.call_args_list == [
            call("sh", start=0, limit=1600),
            call("sh", start=1, limit=1600),
            call("sz", start=0, limit=1600),
        ]
    finally:
        plugin.close()


def test_all_etfs_filters_by_directory_category_and_in_scope_etf_rules() -> None:
    client = Mock()
    client.codes.count.side_effect = [10, 6]
    client.codes.list.side_effect = [
        [
            Row(exchange="sh", code="510300", category="etf", name=" 沪深300ETF "),
            Row(exchange="sh", code="551000", category="etf", name="551样本ETF"),
            Row(exchange="sh", code="588000", category="etf", name="科创50ETF"),
            Row(exchange="sh", code="510301", category="etf", name="一级申赎1"),
            Row(exchange="sh", code="510302", category="etf", name="一级申赎2"),
            Row(exchange="sh", code="510303", category="etf", name="一级认购3"),
            Row(exchange="sh", code="510304", category="etf", name="一级认购4"),
            Row(exchange="sh", code="501000", category="etf", name="LOF"),
            Row(exchange="sh", code="600000", category="a_share", name="浦发银行"),
            Row(exchange="sh", code="159915", category="etf", name="错市深ETF"),
        ],
        [
            Row(exchange="sz", code="158000", category="etf", name="深158ETF"),
            Row(exchange="sz", code="159915", category="etf", name="   "),
            Row(exchange="sz", code="160119", category="etf", name="深LOF"),
            Row(exchange="sz", code="180101", category="etf", name="公募REIT"),
            Row(exchange="sz", code="000001", category="a_share", name="平安银行"),
            Row(exchange="sz", code="510300", category="etf", name="错市沪ETF"),
        ],
    ]
    plugin, reader = _start(client)
    try:
        assert reader.strategies() == (
            SourceStrategy("all_a_shares", "全市场（沪深普通 A 股）", point_in_time=False),
            SourceStrategy("all_etfs", "全市场（沪深场内 ETF）", point_in_time=False),
        )
        result = reader.read("all_etfs", START.date(), START - timedelta(hours=1), END)
        assert result.status == "complete"
        assert result.members == (
            Security("SH", "510300"),
            Security("SH", "551000"),
            Security("SH", "588000"),
            Security("SZ", "158000"),
            Security("SZ", "159915"),
        )
        assert [member.name for member in result.members] == [
            "沪深300ETF",
            "551样本ETF",
            "科创50ETF",
            "深158ETF",
            None,
        ]
        assert result.received_at == START - timedelta(hours=1) and result.replace
    finally:
        plugin.close()


def test_incomplete_market_and_stopped_request_return_no_members() -> None:
    client = Mock()
    client.codes.count.side_effect = [1, 2]
    client.codes.list.side_effect = [
        [Row(exchange="sh", code="600001", category="a_share", name="样本")],
        [Row(exchange="sz", code="000001", category="a_share", name="样本")],
        [],
    ]
    plugin, reader = _start(client)
    try:
        result = reader.read("all_a_shares", START.date(), START, END)
        assert result.status == "failed" and result.members == ()
        assert result.problem and result.problem.code == "read_failed"
        client.reset_mock()
        stop = Event()
        stop.set()
        cap = plugin.capability(SOURCES_CAPABILITY_ID)
        for day, as_of, deadline, signal, expected_code in (
            (START.date(), START, END, stop, "timeout"),
            (START.date(), START, START, None, "timeout"),
            (START.date() - timedelta(days=1), START, END, None, "invalid"),
            (START.date(), START - timedelta(days=1), END, None, "invalid"),
            (START.date() + timedelta(days=1), START + timedelta(days=1), END, None, "invalid"),
        ):
            failed = cap.read("all_a_shares", day, as_of, deadline, stop=signal)
            assert failed.status == "failed"
            assert failed.problem is not None and failed.problem.code == expected_code
        assert client.mock_calls == []
    finally:
        plugin.close()


def test_historical_trading_date_succeeds_with_matching_as_of_and_real_wall_clock_deadline() -> None:
    client = Mock()
    client.codes.count.side_effect = [1, 1]
    client.codes.list.side_effect = [
        [Row(exchange="sh", code="600519", category="a_share", name="贵州茅台")],
        [Row(exchange="sz", code="000001", category="a_share", name="平安银行")],
    ]
    historical_as_of_utc = datetime(2022, 5, 16, 1, 35, tzinfo=UTC)
    historical_as_of_bj = historical_as_of_utc.astimezone(START.tzinfo)
    historical_day = historical_as_of_bj.date()
    assert historical_day < START.date()

    plugin, reader = _start(client)
    try:
        result = reader.read("all_a_shares", historical_day, historical_as_of_utc, END)
        assert result.status == "complete"
        assert result.members == (Security("SH", "600519", name="贵州茅台"), Security("SZ", "000001", name="平安银行"))
        assert result.received_at == historical_as_of_bj
        assert result.available_at == historical_as_of_bj
        assert result.received_at is not None and result.received_at.utcoffset() == timedelta(hours=8)
        assert result.replace is True

        expired = reader.read("all_a_shares", historical_day, historical_as_of_utc, START)
        assert expired.status == "failed"
        assert expired.problem is not None and expired.problem.code == "timeout"
        assert client.codes.count.call_count == 2
    finally:
        plugin.close()


def _board_packet(total: int, rows: list[tuple[int, str, str]]) -> bytes:
    return (
        bytes(20)
        + pack("<IH", total, len(rows))
        + b"".join(pack("<H22s44s", market, code.encode("ascii"), name.encode("gbk")) for market, code, name in rows)
    )


@pytest.mark.parametrize("missing_page", [False, True])
def test_board_pages_use_declared_total_and_preserve_security_identity(
    monkeypatch: pytest.MonkeyPatch, missing_page: bool
) -> None:
    from eltdx import mac

    upstream = MagicMock()
    connection = upstream.return_value.__enter__.return_value = Mock()
    monkeypatch.setattr(mac, "MacConnection", upstream)
    packets = iter(
        [
            _board_packet(
                7,
                [
                    (0, "000001", "深市样本"),
                    (1, "000001", "上证指数"),
                    (1, "510300", "沪深300ETF"),
                    (1, "510301", "一级申赎"),
                ],
            ),
            _board_packet(
                7,
                []
                if missing_page
                else [
                    (1, "600001", "沪市样本"),
                    (0, "159915", "创业板ETF"),
                    (2, "920001", "北交所样本"),
                ],
            ),
        ]
    )
    connection.execute.side_effect = lambda cmd: cmd.parse_response(next(packets))
    client = Mock()
    plugin, reader = _start(client, "880472,880515")
    try:
        assert reader.strategies()[2:] == (
            SourceStrategy("board:880472", "通达信板块 880472", point_in_time=False),
            SourceStrategy("board:880515", "通达信板块 880515", point_in_time=False),
        )
        upstream.assert_not_called()
        result = reader.read("board:880472", START.date(), START, END)
        if missing_page:
            assert result.status == "failed" and result.members == ()
        else:
            assert result.status == "complete"
            assert result.members == (
                Security("SZ", "000001"),
                Security("SH", "510300"),
                Security("SH", "600001"),
                Security("SZ", "159915"),
            )
            assert [member.name for member in result.members] == ["深市样本", "沪深300ETF", "沪市样本", "创业板ETF"]
        client.codes.list.assert_not_called()
        assert connection.execute.call_count == 2
    finally:
        plugin.close()
