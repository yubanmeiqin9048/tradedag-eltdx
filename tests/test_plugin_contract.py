import ast
import json
import subprocess
import sys
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from struct import pack
from threading import Event
from types import SimpleNamespace as Row
from typing import Any
from unittest.mock import MagicMock, Mock

import pytest
from helpers import END, START, STOCK, Clock, bar, record, sdk
from tradedag_sdk import (
    FRAMEWORK_VERSION,
    History,
    InputSpec,
    PluginContext,
    Problem,
    Quote,
    SystemClock,
    check_plugin,
    load_plugin,
    normalize_config,
)
from tradedag_sdk.loading import cleanup_plugin_modules
from tradedag_sdk.market import (
    MARKET_API_VERSION,
    MARKET_CAPABILITY_ID,
    MarketCapability,
)
from tradedag_sdk.sources import SOURCES_API_VERSION, SOURCES_CAPABILITY_ID, SourcesCapability, SourceStrategy

PLUGIN_DIR = Path(__file__).resolve().parent.parent
CAPABILITY_VERSIONS = {MARKET_CAPABILITY_ID: MARKET_API_VERSION, SOURCES_CAPABILITY_ID: SOURCES_API_VERSION}


def test_import_has_no_side_effects_and_defers_eltdx_dependency() -> None:
    code = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "from tradedag_sdk import load_plugin\n"
        f"load_plugin(Path({str(PLUGIN_DIR)!r}))\n"
        "loaded = [mod for mod in sys.modules if mod == 'eltdx' or mod.startswith('eltdx.')]\n"
        "print(json.dumps(loaded))\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(completed.stdout) == []


def test_check_plugin_passes_offline_without_calling_start(tmp_path: Path) -> None:
    ok_default, message_default = check_plugin(
        PLUGIN_DIR,
        capability_versions=CAPABILITY_VERSIONS,
    )
    assert ok_default, message_default
    assert "eltdx" in message_default
    assert "未调用 start()" in message_default

    config_file = tmp_path / "eltdx.json"
    config_file.write_text(json.dumps({"endpoint": "127.0.0.1:7709", "board_codes": "880472"}), encoding="utf-8")
    ok_cfg, message_cfg = check_plugin(
        PLUGIN_DIR,
        config_path=config_file,
        capability_versions=CAPABILITY_VERSIONS,
    )
    assert ok_cfg, message_cfg
    assert "配置校验通过" in message_cfg

    bad_config = tmp_path / "bad.json"
    bad_config.write_text(json.dumps({"endpoint": "secret-user@host:7709"}), encoding="utf-8")
    ok_bad, message_bad = check_plugin(
        PLUGIN_DIR,
        config_path=bad_config,
        capability_versions=CAPABILITY_VERSIONS,
    )
    assert not ok_bad
    assert "secret-user" not in message_bad


def test_plugin_metadata_and_config_validation() -> None:
    descriptor = load_plugin(PLUGIN_DIR)
    try:
        manifest = descriptor.manifest
        plugin_cls = descriptor.plugin_class

        assert manifest.plugin_id == "eltdx"
        assert manifest.name == "Eltdx 行情与选股"
        assert manifest.version == "6.0.0"
        assert manifest.framework_version == FRAMEWORK_VERSION == 3
        assert manifest.requires_python == ">=3.14"
        assert dict(manifest.capabilities) == CAPABILITY_VERSIONS
        assert manifest.dependencies == ("eltdx>=3.4.2,<4",)

        for legacy_attr in ("plugin_id", "name", "version", "framework_version", "capabilities", "dependencies"):
            assert not hasattr(plugin_cls, legacy_attr)

        fields = {field.key: field for field in plugin_cls.config_fields()}
        assert set(fields) == {"endpoint", "board_codes"}
        assert fields["endpoint"].kind == "text"
        assert fields["endpoint"].required is False
        assert fields["endpoint"].default == ""

        assert normalize_config(plugin_cls, {}) == {"endpoint": "", "board_codes": ""}
        assert normalize_config(plugin_cls, {"endpoint": ""}) == {"endpoint": "", "board_codes": ""}
        assert normalize_config(plugin_cls, {"endpoint": "quotes.example.invalid:7709"}) == {
            "endpoint": "quotes.example.invalid:7709",
            "board_codes": "",
        }
        assert normalize_config(plugin_cls, {"board_codes": " 880472，880515, 880472,000300 "}) == {
            "endpoint": "",
            "board_codes": "880472,880515,000300",
        }

        for bad in (
            {"endpoint": "quotes.example.invalid"},
            {"endpoint": "quotes.example.invalid:0"},
            {"endpoint": "quotes.example.invalid:65536"},
            {"endpoint": " 127.0.0.1:7709 "},
            {"endpoint": "user@127.0.0.1:7709"},
            {"endpoint": "https://127.0.0.1:7709"},
            {"endpoint": "127.0.0.1:7709?token=1"},
            {"endpoint": "127.0.0.1:7709\n"},
            {"board_codes": "880472,,880515"},
            {"board_codes": "sh880472"},
            {"board_codes": "８８０４７２"},
        ):
            with pytest.raises(ValueError):
                normalize_config(plugin_cls, bad)
    finally:
        cleanup_plugin_modules(descriptor.plugin_class.__module__.split(".")[0])


def test_two_step_lifecycle_exposes_market_and_sources() -> None:
    plugin_cls: Any = load_plugin(PLUGIN_DIR).plugin_class
    try:
        client = Mock()
        plugin = plugin_cls(
            {"endpoint": ""},
            PluginContext(clock=SystemClock()),
            client=client,
        )
        assert plugin.capability(MARKET_CAPABILITY_ID) is None
        assert plugin.capability(SOURCES_CAPABILITY_ID) is None
        assert plugin.capability("unknown") is None

        plugin.start()
        cap = plugin.capability(MARKET_CAPABILITY_ID)
        assert isinstance(cap, MarketCapability)
        sources = plugin.capability(SOURCES_CAPABILITY_ID)
        assert isinstance(sources, SourcesCapability)
        assert [strategy.strategy_id for strategy in sources.strategies()] == ["all_a_shares", "all_etfs"]
        assert client.mock_calls == []
        assert plugin.capability("unknown") is None

        plugin.start()
        assert plugin.capability(MARKET_CAPABILITY_ID) is cap
        assert plugin.capability(SOURCES_CAPABILITY_ID) is sources

        plugin.close()
        client.close.assert_called_once_with()
        assert plugin.capability(MARKET_CAPABILITY_ID) is None
        assert plugin.capability(SOURCES_CAPABILITY_ID) is None
        plugin.close()
        client.close.assert_called_once_with()
    finally:
        cleanup_plugin_modules(plugin_cls.__module__.split(".")[0])


def test_start_without_injected_client_lazily_imports_eltdx() -> None:
    code = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "from tradedag_sdk import PluginContext, SystemClock, load_plugin\n"
        "from tradedag_sdk.market import MARKET_CAPABILITY_ID, MarketCapability\n"
        f"Plugin = load_plugin(Path({str(PLUGIN_DIR)!r})).plugin_class\n"
        "plugin = Plugin({'endpoint': ''}, PluginContext(clock=SystemClock()))\n"
        "before_start = any(m == 'eltdx' or m.startswith('eltdx.') for m in sys.modules)\n"
        "plugin.start()\n"
        "after_start = any(m == 'eltdx' or m.startswith('eltdx.') for m in sys.modules)\n"
        "cap = plugin.capability(MARKET_CAPABILITY_ID)\n"
        "is_cap = isinstance(cap, MarketCapability)\n"
        "plugin.close()\n"
        "print(json.dumps({'before_start': before_start, 'after_start': after_start, 'is_cap': is_cap}))\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(completed.stdout) == {"before_start": False, "after_start": True, "is_cap": True}


def test_source_modules_only_import_sdk_and_defer_eltdx() -> None:
    forbidden_roots = (
        "app",
        "contracts",
        "diagnostics",
        "execution_rules",
        "factors",
        "management",
        "market",
        "portfolio",
        "scheduler",
        "storage",
    )
    host_violations: list[str] = []
    top_level_eltdx: list[str] = []
    for path in sorted((PLUGIN_DIR / "tradedag_eltdx").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            modules: list[str] = []
            if isinstance(node, ast.Import):
                modules.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                modules.append(node.module)
            for mod in modules:
                if mod == "tradedag_sdk" or mod.startswith("tradedag_sdk."):
                    continue
                if mod.split(".")[0] in forbidden_roots:
                    host_violations.append(f"{path.name} -> {mod}")
        for stmt in tree.body:
            if isinstance(stmt, ast.Import):
                top_level_eltdx.extend(
                    f"{path.name} -> {alias.name}"
                    for alias in stmt.names
                    if alias.name == "eltdx" or alias.name.startswith("eltdx.")
                )
            elif (
                isinstance(stmt, ast.ImportFrom)
                and stmt.level == 0
                and stmt.module
                and (stmt.module == "eltdx" or stmt.module.startswith("eltdx."))
            ):
                top_level_eltdx.append(f"{path.name} -> {stmt.module}")
    assert host_violations == []
    assert top_level_eltdx == []


def _make_reload_client(stock_name: str, price: float) -> Mock:
    client = sdk()
    rows = {
        "sh": [Row(exchange="sh", code="600001", category="a_share", name=f"{stock_name}-沪")],
        "sz": [Row(exchange="sz", code="000001", category="a_share", name=stock_name)],
    }
    client.codes.count.side_effect = lambda exchange: len(rows[exchange])
    client.codes.list.side_effect = lambda exchange, start=0, limit=1600: [] if start else rows[exchange]
    client.quotes.get_snapshots.return_value = [record(last_price=price, pre_close_price=10.0, open_price=10.0)]
    client.quotes.get_depth.return_value = Row(records=[record(buy_levels=[], sell_levels=[])])
    client.bars.get.return_value = record(bars=[bar(START - timedelta(days=1), close=price)])
    return client


def _board_packet(rows: list[tuple[int, str, str]]) -> bytes:
    return (
        bytes(20)
        + pack("<IH", len(rows), len(rows))
        + b"".join(pack("<H22s44s", market, code.encode("ascii"), name.encode("gbk")) for market, code, name in rows)
    )


def test_combined_market_and_sources_reload_isolates_instances_and_drains_old_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from eltdx import mac
    from eltdx.mac.commands import BoardMembersQuotesCmd

    def board_request(code: str) -> bytes:
        return BoardMembersQuotesCmd(
            mac.convert_board_code(code), mac.SortType.CODE, 0, 80, mac.SortOrder.ASC
        ).build_request()

    board_packets = {
        board_request("880472"): _board_packet([(0, "000001", "旧板块股")]),
        board_request("880515"): _board_packet([(1, "600001", "新板块股")]),
    }

    def fake_mac_connection(*_args: Any, **_kwargs: Any) -> MagicMock:
        manager = MagicMock()
        connection = manager.__enter__.return_value = Mock()
        connection.execute.side_effect = lambda command: command.parse_response(board_packets[command.build_request()])
        return manager

    monkeypatch.setattr(mac, "MacConnection", fake_mac_connection)

    plugin_cls: Any = load_plugin(PLUGIN_DIR).plugin_class
    try:
        clock = Clock()
        old_client = _make_reload_client("旧名称", 8.4)
        old_config = normalize_config(plugin_cls, {"endpoint": "127.0.0.1:7709", "board_codes": "880472"})
        old_plugin = plugin_cls(old_config, PluginContext(clock=clock), client=old_client)
        old_plugin.start()
        try:
            old_market = old_plugin.capability(MARKET_CAPABILITY_ID)
            old_sources = old_plugin.capability(SOURCES_CAPABILITY_ID)
            assert isinstance(old_market, MarketCapability)
            assert isinstance(old_sources, SourcesCapability)

            old_quote = old_market.quotes((STOCK,), END, fields=("book",))[STOCK]
            old_facts = old_market.facts((STOCK,), END, fields=("name",))[STOCK]
            old_history = old_market.histories((STOCK,), InputSpec("day", "none", False, 1), START, END)[STOCK]
            assert isinstance(old_quote, Quote) and isinstance(old_history, History)
            assert not isinstance(old_facts, Problem)
            old_all = old_sources.read("all_a_shares", START.date(), START, END)
            old_board = old_sources.read("board:880472", START.date(), START, END)
            assert (old_facts.security.name, old_quote.last, old_quote.stamp.source) == (
                "旧名称",
                Decimal("8.4"),
                "eltdx",
            )
            assert len(old_history.bars) == 1 and old_history.bars[0].close == Decimal("8.4")
            assert old_all.status == "complete" and [m.name for m in old_all.members] == ["旧名称-沪", "旧名称"]
            assert old_board.status == "complete" and [m.name for m in old_board.members] == ["旧板块股"]

            entered = Event()
            release = Event()

            def slow_snapshot(_codes: list[str], **_kwargs: object) -> list[Row]:
                entered.set()
                assert release.wait(2)
                return [record(last_price=9.1, pre_close_price=10.0, open_price=10.0)]

            old_client.quotes.get_snapshots.side_effect = slow_snapshot

            new_plugin: Any = None
            new_client: Mock | None = None
            with ThreadPoolExecutor(max_workers=2) as executor:
                reader = executor.submit(old_market.quotes, (STOCK,), END, fields=("book",))
                closer: Future[None] | None = None
                try:
                    assert entered.wait(2)
                    closer = executor.submit(old_plugin.close)
                    with pytest.raises(TimeoutError):
                        closer.result(timeout=0.05)
                    old_client.close.assert_not_called()

                    old_snap_calls = old_client.quotes.get_snapshots.call_count
                    old_bar_calls = old_client.bars.get.call_count
                    old_code_calls = old_client.codes.list.call_count

                    new_client = _make_reload_client("新名称", 12.5)
                    new_config = normalize_config(plugin_cls, {"endpoint": "127.0.0.2:7710", "board_codes": "880515"})
                    new_plugin = plugin_cls(new_config, PluginContext(clock=clock), client=new_client)
                    new_plugin.start()
                    assert new_plugin.config == {"endpoint": "127.0.0.2:7710", "board_codes": "880515"}

                    new_market = new_plugin.capability(MARKET_CAPABILITY_ID)
                    new_sources = new_plugin.capability(SOURCES_CAPABILITY_ID)
                    assert isinstance(new_market, MarketCapability)
                    assert isinstance(new_sources, SourcesCapability)
                    assert new_sources.strategies() == (
                        SourceStrategy("all_a_shares", "全市场（沪深普通 A 股）", point_in_time=False),
                        SourceStrategy("all_etfs", "全市场（沪深场内 ETF）", point_in_time=False),
                        SourceStrategy("board:880515", "通达信板块 880515", point_in_time=False),
                    )
                    assert new_sources.read("board:880472", START.date(), START, END).status == "failed"

                    new_quote = new_market.quotes((STOCK,), END, fields=("book",))[STOCK]
                    new_facts = new_market.facts((STOCK,), END, fields=("name",))[STOCK]
                    new_history = new_market.histories((STOCK,), InputSpec("day", "none", False, 1), START, END)[STOCK]
                    assert isinstance(new_quote, Quote) and isinstance(new_history, History)
                    assert not isinstance(new_facts, Problem)
                    new_all = new_sources.read("all_a_shares", START.date(), START, END)
                    new_board = new_sources.read("board:880515", START.date(), START, END)
                    assert (new_facts.security.name, new_quote.last, new_quote.stamp.source) == (
                        "新名称",
                        Decimal("12.5"),
                        "eltdx",
                    )
                    assert len(new_history.bars) == 1 and new_history.bars[0].close == Decimal("12.5")
                    assert new_all.status == "complete" and [m.name for m in new_all.members] == ["新名称-沪", "新名称"]
                    assert new_board.status == "complete" and [m.name for m in new_board.members] == ["新板块股"]

                    assert old_client.quotes.get_snapshots.call_count == old_snap_calls
                    assert old_client.bars.get.call_count == old_bar_calls
                    assert old_client.codes.list.call_count == old_code_calls
                finally:
                    release.set()
                    if new_plugin is not None:
                        new_plugin.close()
                late_quote = reader.result(timeout=2)[STOCK]
                assert isinstance(late_quote, Quote) and late_quote.last == Decimal("9.1")
                assert closer is not None
                closer.result(timeout=2)

            old_client.close.assert_called_once_with()
            assert old_plugin.capability(MARKET_CAPABILITY_ID) is None
            assert old_plugin.capability(SOURCES_CAPABILITY_ID) is None
            assert new_client is not None
            new_client.close.assert_called_once_with()
        finally:
            old_plugin.close()
    finally:
        cleanup_plugin_modules(plugin_cls.__module__.split(".")[0])
