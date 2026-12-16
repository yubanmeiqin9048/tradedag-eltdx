"""
验证 Eltdx 插件容器契约、两步生命周期、离线检查、零副作用导入与依赖边界。
"""

import ast
import json
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from app.plugin_api import (
    FRAMEWORK_VERSION,
    PluginContext,
    SystemClock,
    check_plugin,
    load_plugin,
    normalize_config,
)
from app.plugin_api.market import (
    MARKET_API_VERSION,
    MARKET_CAPABILITY_ID,
    MarketCapability,
)
from app.plugin_api.sources import SOURCES_API_VERSION, SOURCES_CAPABILITY_ID, SourcesCapability

PLUGIN_DIR = Path(__file__).resolve().parent.parent
CAPABILITY_VERSIONS = {MARKET_CAPABILITY_ID: MARKET_API_VERSION, SOURCES_CAPABILITY_ID: SOURCES_API_VERSION}
HOST_ROOT = next(
    (candidate for candidate in (Path(p) for p in sys.path) if (candidate / "app" / "plugin_api").is_dir()),
    PLUGIN_DIR.parent.parent,
)


def test_import_has_no_side_effects_and_defers_eltdx_dependency() -> None:
    code = (
        "import json, sys\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(HOST_ROOT)!r})\n"
        "from app.plugin_api import load_plugin\n"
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
    plugin_cls = load_plugin(PLUGIN_DIR)

    assert plugin_cls.plugin_id == "eltdx"
    assert plugin_cls.name == "Eltdx 行情与选股"
    assert plugin_cls.version == "1.3.0"
    assert plugin_cls.framework_version == FRAMEWORK_VERSION
    assert plugin_cls.capabilities == CAPABILITY_VERSIONS
    assert plugin_cls.dependencies == ("eltdx>=3.3.8,<4",)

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


def test_two_step_lifecycle_exposes_market_and_sources() -> None:
    plugin_cls: Any = load_plugin(PLUGIN_DIR)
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
    assert [strategy.strategy_id for strategy in sources.strategies()] == ["all_a_shares"]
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


def test_start_without_injected_client_lazily_imports_eltdx() -> None:
    code = (
        "import json, sys\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(HOST_ROOT)!r})\n"
        "from app.plugin_api import PluginContext, SystemClock, load_plugin\n"
        "from app.plugin_api.market import MARKET_CAPABILITY_ID, MarketCapability\n"
        f"Plugin = load_plugin(Path({str(PLUGIN_DIR)!r}))\n"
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


def test_source_modules_only_import_host_types_from_plugin_api_and_defer_eltdx() -> None:
    forbidden_roots = (
        "app",
        "contracts",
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
    for path in sorted(PLUGIN_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            modules: list[str] = []
            if isinstance(node, ast.Import):
                modules.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                modules.append(node.module)
            for mod in modules:
                if mod == "app.plugin_api" or mod.startswith("app.plugin_api."):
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
