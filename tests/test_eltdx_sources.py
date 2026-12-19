"""
通过公开插件入口验证候选名单、分页完整性及读取失败语义。
"""

from datetime import timedelta
from struct import pack
from threading import Event
from types import SimpleNamespace as Row
from typing import Any
from unittest.mock import MagicMock, Mock, call

import pytest
from app.plugin_api import PluginContext, Security, load_plugin, normalize_config
from app.plugin_api.sources import SOURCES_CAPABILITY_ID, SourcesCapability, SourceStrategy
from helpers import END, PLUGIN_DIR, START, Clock


def _start(client: Mock, board_codes: str = "") -> tuple[Any, SourcesCapability]:
    plugin_type: Any = load_plugin(PLUGIN_DIR)
    config = normalize_config(plugin_type, {"board_codes": board_codes})
    plugin: Any = plugin_type(config, PluginContext(clock=Clock()), client=client)
    plugin.start()
    return plugin, plugin.capability(SOURCES_CAPABILITY_ID)


def test_all_market_returns_both_exchanges_and_only_supported_a_shares() -> None:
    client = Mock()
    client.codes.count.side_effect = [3, 2]
    client.codes.list.side_effect = [
        [Row(exchange="sh", code="688001", category="a_share", name=" 科创样本 ")],
        [
            Row(exchange="sh", code="510300", category="etf", name="ETF"),
            Row(exchange="sh", code="000001", category="index", name="上证指数"),
        ],
        [
            Row(exchange="sz", code="300001", category="a_share", name="创业样本"),
            Row(exchange="sz", code="000001", category="a_share", name="   "),
        ],
    ]
    star = Security("SH", "688001")
    growth = Security("SZ", "300001")
    plugin, reader = _start(client)
    try:
        result = reader.read("all_a_shares", START.date(), END)
        assert result.status == "complete"
        assert result.members == (star, growth, Security("SZ", "000001"))
        assert [member.name for member in result.members] == ["科创样本", "创业样本", None]
        assert result.received_at == START and result.replace
        assert client.codes.count.call_args_list == [call("sh"), call("sz")]
        assert client.codes.list.call_args_list == [
            call("sh", start=0, limit=1600),
            call("sh", start=1, limit=1600),
            call("sz", start=0, limit=1600),
        ]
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
        result = reader.read("all_a_shares", START.date(), END)
        assert result.status == "failed" and result.members == ()
        assert result.problem and result.problem.code == "read_failed"
        client.reset_mock()
        stop = Event()
        stop.set()
        cap = plugin.capability(SOURCES_CAPABILITY_ID)
        for day, deadline, signal in (
            (START.date(), END, stop),
            (START.date(), START, None),
            (START.date() - timedelta(days=1), END, None),
        ):
            assert cap.read("all_a_shares", day, deadline, stop=signal).status == "failed"
        assert client.mock_calls == []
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
            _board_packet(4, [(0, "000001", "深市样本"), (1, "000001", "上证指数")]),
            _board_packet(4, [] if missing_page else [(1, "600001", "沪市样本"), (2, "920001", "北交所样本")]),
        ]
    )
    connection.execute.side_effect = lambda cmd: cmd.parse_response(next(packets))
    client = Mock()
    plugin, reader = _start(client, "880472,880515")
    try:
        assert reader.strategies()[1:] == (
            SourceStrategy("board:880472", "通达信板块 880472"),
            SourceStrategy("board:880515", "通达信板块 880515"),
        )
        upstream.assert_not_called()
        result = reader.read("board:880472", START.date(), END)
        if missing_page:
            assert result.status == "failed" and result.members == ()
        else:
            assert result.status == "complete"
            assert result.members == (Security("SZ", "000001"), Security("SH", "600001"))
            assert [member.name for member in result.members] == ["深市样本", "沪市样本"]
        client.codes.list.assert_not_called()
        assert connection.execute.call_count == 2
    finally:
        plugin.close()
